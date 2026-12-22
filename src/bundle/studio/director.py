# Copyright 2026 HorusElohim
#
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""The director: a project's ranked moments, its footage's analysis and a soundtrack's beats made into a timeline.

`direct` is deterministic: the same ranking, analyses, soundtrack analysis, target and configuration give the same
timeline, byte for byte, under the same key. Every choice is a local rule over measured facts, and each is written
into the timeline (`why` on each clip, `decisions` in its provenance):

1. **Music.** The montage plays one stretch of the soundtrack, starting on a beat: the beat that puts its strongest
   drop `drop_at` of the way in, or, without a drop, its first beat. A soundtrack shorter than the montage is refused.
2. **Rhythm.** Prefer cuts on beats: every `calm_beats` beats where quiet, `lively_beats` where lively,
   `peak_beats` at its loudest, and at a drop when the chronological sources can support it. Without a beat,
   prefer even cuts. A hold or an off-beat cut is better than replaying a shot.
3. **Story.** Source capture order comes first, with source offsets increasing within a video. When there is
   surplus picture, prefer clean openings, lively drops, expressive closes and the ranking's selections.
   Rejected and duplicate stills are never cast; a still appears once. With too little video, the edit is shorter.
4. **Range.** In a longer segment, a lively shot takes its most eventful stretch (the most residual motion)
   and a calm one its middle.
5. **Reframe.** The output's frame is cropped from the source's displayed picture at the output's aspect ratio. It
   follows the source's attention track (where detail and motion gather) when at least `tracked_share` of the samples
   in the shot are sure of it (`min_confidence`), smoothed and never panning faster than `max_pan`; otherwise, or for
   a file analysed before attention was measured, it stays centred: the conservative choice.
6. **Sound.** The music plays at full level, fading out over `fade_out_s`; each shot's own sound plays
   `original_gain_db` under it, and a silent or soundless source is muted.
7. **Motion.** Where the camera moves out of a shot, the next shot starts where its camera moves the same way, when
   its segment has such a stretch (a motion-matched cut). Effects (`effects.py`) then time speed ramps, camera moves,
   seamless zooms, photo parallax, flashes and the owner's title to the music.

Nothing here reads a file or runs a tool: the analyses are read as they are, so a new soundtrack or target never
analyses the footage again.
"""

from __future__ import annotations

import itertools
import math
from bisect import bisect_right
from dataclasses import dataclass
from fractions import Fraction

import numpy as np

from bundle.core.data import Data, Field, model_validator

from . import effects as fx
from .analysis import _key
from .moments import Candidate, Footage, Ranking
from .soundtrack import SoundtrackAnalysis
from .timeline import (
    TICKS,
    Asset,
    Clip,
    Crop,
    Cue,
    Fallback,
    Marker,
    Output,
    PictureAsset,
    PictureRange,
    Provenance,
    Reframe,
    Soundtrack,
    Speed,
    TimeKey,
    Timeline,
    seconds,
    ticks,
)

DIRECTOR_VERSION = 7  # bumped whenever a rule changes, so a plan made under the old rules is not found again


SHORT_PICTURE = "Not enough distinct picture to fill the requested edit without replaying footage."


class DirectorError(Exception):
    """The montage cannot be planned from what the project has; the message says why."""


class Target(Data):
    """The montage asked for: its frame size, frame rate and duration."""

    width: int = Field(default=1080, ge=16, le=7680)
    height: int = Field(default=1920, ge=16, le=7680)
    fps: int = Field(default=30, ge=1, le=120)
    duration_s: float = Field(default=30.0, gt=0, le=600)

    @model_validator(mode="after")
    def _even(self) -> Target:
        if self.width % 2 or self.height % 2:
            raise ValueError("the frame size must be even")
        if TICKS % self.fps:
            raise ValueError(f"{self.fps} fps is not a whole number of {TICKS}ths of a second")
        return self


class DirectorConfig(Data):
    """Every rule's setting; all of it is part of the timeline's key."""

    min_shot_s: float = Field(default=0.8, gt=0)
    max_shot_s: float = Field(default=4.0, gt=0)
    calm_beats: int = Field(default=4, ge=1)
    lively_beats: int = Field(default=2, ge=1)
    peak_beats: int = Field(default=1, ge=1)
    lively_energy: float = Field(default=0.45, ge=0, le=1)
    peak_energy: float = Field(default=0.85, ge=0, le=1)
    fallback_shot_s: float = Field(default=2.0, gt=0)
    drop_at: float = Field(default=0.4, ge=0, lt=1)
    energy_weight: float = 0.5  # taken off a shot per unit of liveliness away from the music's energy
    neighbour_penalty: float = 0.3  # taken off a shot of the same file as the shot beside it
    passed_over_penalty: float = 0.1  # taken off a segment the ranking did not select
    min_confidence: float = Field(default=0.35, ge=0, le=1)
    tracked_share: float = Field(default=0.6, ge=0, le=1)
    max_pan: float = Field(default=0.25, gt=0)  # the crop's fastest move, in picture widths (or heights) per second
    keyframe_s: float = Field(default=0.5, gt=0)
    still_tolerance: float = Field(default=0.01, ge=0)  # a track moving less than this is one keyframe
    original_gain_db: float = -18.0
    fade_out_s: float = Field(default=1.0, ge=0)
    effects: fx.EffectsConfig = Field(default_factory=fx.EffectsConfig)


@dataclass(frozen=True)
class Shot:
    """A usable ranked segment, as the director casts it."""

    candidate: Candidate
    footage: Footage
    preference: int  # its place in the ranking: the selection first
    start: int  # source ticks
    end: int | None  # None: a still
    lively: float  # what moves in it, 0-1

    @property
    def length(self) -> float:
        return math.inf if self.end is None else self.end - self.start


@dataclass
class Slot:
    start: int
    end: int
    energy: float
    drop: bool = False
    role: str = ""

    @property
    def length(self) -> int:
        return self.end - self.start


def timeline_key(
    ranking: Ranking,
    music: SoundtrackAnalysis,
    music_id: str,
    target: Target,
    config: DirectorConfig,
    title: list[str] | None = None,
) -> str:
    return _key(
        "director",
        DIRECTOR_VERSION,
        config.model_dump(mode="json"),
        target.model_dump(mode="json"),
        ranking.key,
        music.key,
        music.sha256,
        music_id,
        title or [],
    )


def direct(
    footage: list[Footage],
    ranking: Ranking,
    music: SoundtrackAnalysis,
    music_asset: Asset,
    target: Target | None = None,
    config: DirectorConfig | None = None,
    title: list[str] | None = None,
) -> Timeline:
    """The timeline of the project's ranked moments cut to `music` for `target`, with the owner's `title` words."""
    target, config = target or Target(), config or DirectorConfig()
    frame = TICKS // target.fps
    duration = round(target.duration_s * target.fps) * frame
    if not duration:
        raise DirectorError(f"The montage must last at least one frame at {target.fps} fps.")
    by_id = {item.media_id: item for item in footage}
    decisions: list[str] = []
    sources = {item.media_id: asset for item in footage if (asset := _asset(item)) is not None}
    shots = _shots(ranking, by_id, sources)
    if not shots:
        raise DirectorError(
            "No usable segment with measured picture bounds and dimensions. Run Analyze to refresh older footage analysis."
        )
    shots = [shot for shot in shots if shot.length >= frame]
    if not shots:
        raise DirectorError("No usable segment can fill one output frame at the requested frame rate.")
    capacity = _capacity(shots, frame, duration)
    shortened = capacity[0] < duration
    duration = capacity[0]
    if shortened:
        decisions.append(f"Shorter edit ({seconds(duration):.2f} s): {SHORT_PICTURE}")
    try:
        music_in = _music_start(music, music_asset, duration, config, decisions)
    except DirectorError as error:
        if shortened:
            raise DirectorError(f"{SHORT_PICTURE} {error}") from None
        raise
    slots = _slots(music, music_in, duration, frame, config, decisions)
    cast = _cast(slots, shots, capacity, frame, config)
    clips, speeds, fallbacks = _cut(cast, music, target, config)
    out = Output(width=target.width, height=target.height, fps=target.fps, duration=duration)
    soundtrack = Soundtrack(
        asset=music_asset.id,
        source_in=music_in,
        source_out=music_in + duration,
        start=0,
        end=duration,
        fade_out=min(ticks(config.fade_out_s), duration),
        tempo_bpm=music.tempo_bpm,
    )
    used_ids = {clip.asset for clip in clips}
    assets = [sources[media_id] for media_id in sorted(used_ids)]
    if music_asset.id in used_ids:
        sources[music_asset.id].duration = music_asset.duration
    else:
        assets.append(music_asset)
    decisions.append(_casting_summary(clips, shots))
    effects: list = list(speeds)
    if config.effects.enabled:
        places = [fx.Place(slot.role, slot.energy) for slot, _, _ in cast]
        placed, skipped = fx.plan(clips, places, sources, music, music_in, out, config.effects, title)
        effects += placed
        fallbacks += skipped
    decisions.append(_effects_summary(clips, effects, fallbacks, config.effects.match_min))
    return Timeline(
        output=out,
        assets=assets,
        video=clips,
        soundtrack=soundtrack,
        markers=_markers(music, music_in, duration, clips),
        effects=effects,
        fallbacks=fallbacks,
        provenance=Provenance(
            director=f"director-{DIRECTOR_VERSION}",
            key=timeline_key(ranking, music, music_asset.id, target, config, title),
            config=config.model_dump(mode="json"),
            ranking={"key": ranking.key, "scorer": ranking.scorer},
            analyses={media_id: ranking.sources[media_id] for media_id in sorted(used_ids)},
            soundtrack={"media_id": music_asset.id, "sha256": music.sha256, "key": music.key},
            decisions=decisions,
        ),
    )


# Assets


def soundtrack_asset(media_id: str, name: str, size: int, kind: str, music: SoundtrackAnalysis) -> Asset:
    return Asset(
        id=media_id,
        name=name,
        sha256=music.sha256,
        bytes=size,
        kind=kind if kind in ("video", "audio") else "audio",
        duration=int(music.duration_s * TICKS),
        audio=True,
    )


def _asset(item: Footage) -> Asset | None:
    probe = item.manifest.probe
    video = probe.video
    if video is None or min(video.width or 0, video.height or 0) <= 0:
        return None
    asset = Asset(
        id=item.media_id,
        name=item.name,
        sha256=item.manifest.source.sha256,
        bytes=item.manifest.source.bytes,
        kind="image" if probe.kind == "image" else "video",
        width=video.width,
        height=video.height,
        rotation=video.rotation,
        audio=probe.audio is not None and probe.kind != "image",
    )
    if asset.kind == "image":
        return asset
    if video.bounds is None:
        return None
    # Round inwards, never extending the cuttable interval beyond the probe.
    low = math.ceil(Fraction(str(video.bounds.start)) * TICKS)
    high = math.floor(Fraction(str(video.bounds.end)) * TICKS)
    if high <= low:
        return None
    return PictureAsset(**asset.model_dump(), picture=PictureRange(start=low, end=high))


# 1. Music


def _music_start(music: SoundtrackAnalysis, asset: Asset, duration: int, config: DirectorConfig, decisions: list[str]) -> int:
    length = asset.duration or 0
    if length < duration:
        raise DirectorError(f"{asset.name} is {seconds(length):.1f} s long: shorter than the {seconds(duration):g} s montage.")
    latest = length - duration
    beats = [ticks(beat.t) for beat in music.beats if ticks(beat.t) <= latest]
    if not beats:
        decisions.append(f"Music: {asset.name} from its start; no beat was found to start on.")
        return 0
    if music.drops:
        drop = max(music.drops, key=lambda d: (d.rise_db, -d.t))
        wanted = ticks(drop.t) - round(config.drop_at * duration)
        start = min(beats, key=lambda beat: (abs(beat - wanted), beat))
        decisions.append(
            f"Music: {asset.name} from {seconds(start):.2f} s, a beat, so its strongest drop (+{drop.rise_db:.0f} dB at "
            f"{drop.t:.2f} s) lands {seconds(ticks(drop.t) - start):.2f} s into the montage."
        )
        return start
    decisions.append(f"Music: {asset.name} from its first beat, {seconds(beats[0]):.2f} s; it has no drop.")
    return beats[0]


# 2. Rhythm


def _slots(
    music: SoundtrackAnalysis, music_in: int, duration: int, frame: int, config: DirectorConfig, decisions: list[str]
) -> list[Slot]:
    """The shots' places on the output: cut on beats as the music's energy asks, always at a drop."""

    def snap(value: int) -> int:
        return round(value / frame) * frame

    beats = sorted(
        {snap(ticks(b.t) - music_in): b.energy for b in music.beats if 0 < snap(ticks(b.t) - music_in) < duration}.items()
    )
    energies = [(snap(ticks(b.t) - music_in), b.energy) for b in music.beats]
    drops = sorted({snap(ticks(d.t) - music_in) for d in music.drops} & {t for t, _ in beats})
    shortest, longest = ticks(config.min_shot_s), ticks(config.max_shot_s)

    def energy(at: int) -> float:
        return max(((t, e) for t, e in energies if t <= at), default=(0, energies[0][1] if energies else 0.5))[1]

    cuts, position = [0], 0
    times = [t for t, _ in beats]
    while times:
        level = energy(position)
        count = (
            config.peak_beats
            if level >= config.peak_energy
            else config.lively_beats
            if level >= config.lively_energy
            else config.calm_beats
        )
        after = [t for t in times if t > position]
        if not after:
            break
        cut = after[min(count, len(after)) - 1]
        cut = next((d for d in drops if position < d < cut), cut)  # a drop always opens a shot
        while cut - position < shortest and (later := [t for t in times if t > cut]):
            cut = later[0]
        # A drop just after this cut would open a shot too short to keep: end this one at the drop instead.
        cut = next((d for d in drops if cut < d < cut + shortest and d - position <= longest), cut)
        if cut - position > longest:
            cut = max((t for t in times if position < t <= position + longest), default=snap(position + longest))
        if cut - position < shortest or duration - cut < shortest:
            break
        cuts.append(cut)
        position = cut
    # What no beat cuts (no beat at all, or none near the end) is cut evenly, at most fallback_shot_s or max_shot_s long.
    rest, step = duration - cuts[-1], ticks(config.max_shot_s if times else config.fallback_shot_s)
    pieces = math.ceil(rest / step) if rest > longest or not times else 1
    cuts += [cuts[-1] + snap(rest * i / pieces) for i in range(1, pieces)]
    cuts.append(duration)
    slots = [Slot(a, b, energy(a), a in drops) for a, b in itertools.pairwise(cuts)]
    slots[0].role, slots[-1].role = "open", "close"
    if drops:
        strongest = snap(ticks(max(music.drops, key=lambda d: (d.rise_db, -d.t)).t) - music_in)
        landing = next((s for s in slots if s.start == strongest), None) or next((s for s in slots if s.drop), None)
        if landing is not None and not landing.role:
            landing.role = "drop"
    on_beat = sum(cut in set(times) for cut in cuts[1:-1])
    tempo = f"{music.tempo_bpm:.1f} BPM" if music.tempo_bpm else "no steady beat"
    decisions.append(
        f"Rhythm grid: {len(slots)} preferred slots; {on_beat} of {len(cuts) - 2} proposed cuts on a beat ({tempo})."
    )
    return slots


# 3. Story


def _shots(ranking: Ranking, footage: dict[str, Footage], sources: dict[str, Asset]) -> list[Shot]:
    shots = []
    for preference, candidate in enumerate(ranking.candidates):
        asset = sources.get(candidate.media_id)
        if candidate.rejected is not None or asset is None:
            continue
        item = footage[candidate.media_id]
        start, end = ticks(candidate.start_s), None
        if isinstance(asset, PictureAsset):
            if candidate.end_s is None:
                continue
            start = max(start, asset.picture.start)
            end = min(ticks(candidate.end_s), asset.picture.end)
            if end <= start:
                continue
        action, moment = candidate.components.get("action") or 0.0, candidate.components.get("moment") or 0.0
        shots.append(Shot(candidate, item, preference, start, end, round(0.7 * action + 0.3 * moment, 4)))
    return sorted(shots, key=_chronology)


def _chronology(shot: Shot) -> tuple:
    item = shot.footage
    return (
        item.captured_at is None,
        item.captured_at,
        item.name.casefold(),
        item.name,
        shot.candidate.sha256,
        item.media_id,
        shot.start,
    )


def _capacity(shots: list[Shot], frame: int, duration: int) -> list[int]:
    """Frame-aligned picture available from each suffix, capped at the requested length."""
    suffix = [0] * (len(shots) + 1)
    for i in reversed(range(len(shots))):
        length = shots[i].length
        suffix[i] = duration if length >= duration else min(duration, suffix[i + 1] + int(length) // frame * frame)
    return suffix


def _role_bonus(role: str, shot: Shot) -> float:
    candidate = shot.candidate
    if role == "open":  # calm and clean: an establishing shot
        return candidate.quality - shot.lively
    if role == "drop":  # the liveliest
        return 2 * shot.lively
    if role == "close":  # people and their expressions, by the description estimate
        return candidate.components.get("expression") or 0.0
    return 0.0


def _cast(
    slots: list[Slot], shots: list[Shot], capacity: list[int], frame: int, config: DirectorConfig
) -> list[tuple[Slot, Shot, str]]:
    """Walk forward through the source ranges; keep the musical cut grid where picture permits."""
    edges = [slot.end for slot in slots]
    drops = [slot.start for slot in slots if slot.drop]
    duration = edges[-1]
    result = []
    start, first = 0, 0
    while start < duration:
        slot_index = bisect_right(edges, start)
        slot = slots[slot_index]
        role = slot.role if slot.start == start else ""
        remaining = len(shots) - first
        musical_slots = len(slots) - slot_index
        # When shots are scarce, spread the remaining sources over the cut grid, holding each still once.
        edge_index = slot_index + max(0, round(musical_slots / remaining) - 1)
        preferred = edges[edge_index]
        next_drop = bisect_right(drops, start)
        if remaining > 1 and next_drop < len(drops):
            preferred = min(preferred, drops[next_drop])
        last_id = result[-1][1].footage.media_id if result else None

        def fit(i: int, role: str = role, slot: Slot = slot, last_id: str | None = last_id) -> float:
            shot = shots[i]
            return (
                shot.candidate.score
                + _role_bonus(role, shot)
                - config.energy_weight * abs(shot.lively - slot.energy)
                - config.neighbour_penalty * (shot.footage.media_id == last_id)
                - config.passed_over_penalty * (not shot.candidate.selected)
            )

        # Skip only surplus sources; never spend the tail picture needed to finish this edit.
        stop = first + max(1, remaining - musical_slots + 1)
        fitting = [
            i for i in range(first, stop) if shots[i].length >= preferred - start and capacity[i + 1] >= duration - preferred
        ]
        i = max(fitting, key=lambda i: (round(fit(i), 9), -shots[i].preference)) if fitting else first
        shot = shots[i]
        latest = duration if shot.length >= duration - start else start + int(shot.length) // frame * frame
        earliest = max(start + frame, duration - capacity[i + 1])
        end = min(latest, max(earliest, preferred))
        # If capacity moved the cut, prefer a nearby surviving beat over an invented cut.
        if end != preferred:
            on_grid = bisect_right(edges, end) - 1
            if on_grid >= 0 and edges[on_grid] >= earliest:
                end = edges[on_grid]
        if end == duration and not role:
            role = "close"
        placed = Slot(start, end, slot.energy, start == slot.start and slot.drop, role)
        reason = {"open": "opening", "drop": "on the drop", "close": "closing"}.get(role, "")
        why = f"{reason + '; ' if reason else ''}music energy {slot.energy:.0%}, shot liveliness {shot.lively:.0%}"
        why += f"; ranked {shot.candidate.rank} at {shot.candidate.score:.0%}" + (
            "" if shot.candidate.selected else " (not selected)"
        )
        result.append((placed, shot, why))
        start, first = end, i + 1
    return result


def _casting_summary(clips: list[Clip], shots: list[Shot]) -> str:
    files = len({clip.asset for clip in clips})
    return f"Story: {len(clips)} of {len(shots)} usable segments in capture order, from {files} files."


def _effects_summary(clips: list[Clip], effects: list, fallbacks: list[Fallback], match_min: float) -> str:
    kinds: dict[str, int] = {}
    for effect in effects:
        kinds[effect.kind] = kinds.get(effect.kind, 0) + 1
    matched = sum(clip.match is not None and clip.match >= match_min for clip in clips)
    placed = ", ".join(f"{count} {kind}" for kind, count in sorted(kinds.items())) or "none"
    return (
        f"Effects: {placed}; {len(fallbacks)} left conventional (see fallbacks); "
        f"{matched} of {len(clips) - 1} cuts motion-matched."
    )


# 4. Range, 5. reframe and 7. motion


def _cut(
    cast: list[tuple[Slot, Shot, str]], music: SoundtrackAnalysis, target: Target, config: DirectorConfig
) -> tuple[list[Clip], list[Speed], list[Fallback]]:
    """The clips of the cast, in order: each at the speed its role asks (when its source allows it), its range matched to
    the camera's move out of the clip before."""
    frame, effects = TICKS // target.fps, config.effects
    period = ticks(60 / music.tempo_bpm) if music.tempo_bpm else None
    clips: list[Clip] = []
    speeds: list[Speed] = []
    fallbacks: list[Fallback] = []
    for index, (slot, shot, why) in enumerate(cast):
        drop_next = index + 1 < len(cast) and cast[index + 1][0].role == "drop"
        role = "rush" if drop_next and slot.role != "drop" else slot.role
        steps, reason = [], ""
        if effects.enabled and shot.end is not None:
            fps = shot.footage.manifest.probe.video.fps
            steps, reason = fx.speed_steps(role, slot.length, frame, period, fps, target.fps, effects)
        length = fx.source_length(steps, slot.length)
        if steps and length > shot.length:
            reason = f"no speed ramp: its segment has {seconds(shot.length):.2f} s, the ramp needs {seconds(length):.2f} s"
            steps, length = [], slot.length
        if reason and not steps:
            fallbacks.append(Fallback(effect="speed", clip=index, reason=reason))
        previous = (cast[index - 1][1].footage, clips[-1].source_out) if clips and cast[index - 1][1].end is not None else None
        clip = _clip(index, slot, shot, why, target, config, length, previous, bool(steps))
        if steps:
            keys = [TimeKey(t=t, s=s) for t, s in fx.speed_keys(steps, slot.start, clip.source_in, slot.length)]
            cue = Cue(kind="drop", t=slot.start if role == "drop" else slot.end)
            speeds.append(Speed(clip=index, keys=keys, cue=cue, why=reason))
        clips.append(clip)
    return clips, speeds, fallbacks


def _clip(
    index: int,
    slot: Slot,
    shot: Shot,
    why: str,
    target: Target,
    config: DirectorConfig,
    length: int,
    previous: tuple[Footage, int] | None,
    remapped: bool,
) -> Clip:
    """Slot `slot` cut from `shot`: `length` source ticks (the slot's own length at normal speed)."""
    media_id = shot.footage.media_id
    match = None
    if shot.end is None:
        source_in = source_out = 0
    else:
        source_in, match = _range(shot, slot, length, config, previous)
        source_out = source_in + length
    audio = shot.footage.manifest.audio
    gain = config.original_gain_db if audio is not None and not audio.silent and not remapped else None
    reframe = _reframe(shot.footage, source_in, source_out, slot.length, target, config, hold=remapped)
    if match is not None and match >= config.effects.match_min:
        why += f"; a motion-matched cut: its camera move continues the last shot's ({match:.0%})"
    return Clip(
        index=index,
        asset=media_id,
        source_in=source_in,
        source_out=source_out,
        start=slot.start,
        end=slot.end,
        reframe=reframe,
        audio_gain_db=gain,
        candidate=shot.candidate.id,
        match=match,
        why=why,
    )


def _move(item: Footage, start: int, end: int, floor: float) -> np.ndarray | None:
    """The camera's mean move (frame fractions per sample) over source ticks [start, end), if it moves at all."""
    signals = item.manifest.signals
    pans = [s.pan for s in (signals.samples if signals else []) if s.pan is not None and start <= ticks(s.t) < end]
    if not pans:
        return None
    move = np.mean(np.array(pans, dtype=float), axis=0)
    return move if float(np.hypot(*move)) >= floor else None


def _range(
    shot: Shot,
    slot: Slot,
    length: int,
    config: DirectorConfig,
    previous: tuple[Footage, int] | None,
) -> tuple[int, float | None]:
    """Where the shot starts in its segment, and how its camera move continues the last shot's: a lively place takes
    the most eventful stretch, a calm one the middle; where the last shot ends on a camera move,
    stretches moving the same way come first."""
    first, last = shot.start, shot.end - length
    step = max(1, min(TICKS // 10, last - first)) if last > first else 1
    starts = sorted({*range(first, last + 1, step), last})
    signals = shot.footage.manifest.signals
    samples = [(ticks(s.t), s.motion) for s in (signals.samples if signals else []) if s.motion is not None]
    middle = (first + last) / 2
    effects = config.effects

    def eventful(start: int) -> float:
        inside = [m for t, m in samples if start <= t < start + length]
        return float(np.mean(inside)) if inside else 0.0

    matches: dict[int, float] = {}
    span = ticks(effects.match_s)
    out = _move(previous[0], previous[1] - span, previous[1], effects.match_floor) if effects.enabled and previous else None
    for start in starts if out is not None else []:
        if (into := _move(shot.footage, start, start + span, effects.match_floor)) is not None:
            matches[start] = round(float(np.dot(out, into) / (np.linalg.norm(out) * np.linalg.norm(into))), 4)
    lively = slot.energy >= config.lively_energy
    chosen = min(
        starts,
        key=lambda s: (
            matches.get(s, -1) < effects.match_min,
            -eventful(s) if lively else abs(s - middle),
            s,
        ),
    )
    return chosen, matches.get(chosen)


def _reframe(
    item: Footage, source_in: int, source_out: int, length: int, target: Target, config: DirectorConfig, hold: bool = False
) -> Reframe:
    """The output's frame on the source picture: follow its attention when it is sure, else stay centred; `hold` (a clip
    whose speed changes) keeps the subject's mean place."""
    video = item.manifest.probe.video
    width, height = video.width, video.height  # _shots admits only measured picture sources
    wanted, shown = target.width / target.height, width / height
    if abs(shown - wanted) * height < 1:
        return Reframe(
            mode="full", keyframes=[Crop(t=0, x=0, y=0, w=1, h=1)], reason="the source already has the output's shape"
        )
    across = shown > wanted  # a wider source is cropped across, a taller one down
    size = wanted / shown if across else shown / wanted

    def crop(t: int, centre: float) -> Crop:
        start = round(min(max(centre - size / 2, 0.0), 1 - size), 6)
        return (
            Crop(t=t, x=start, y=0.0, w=round(size, 6), h=1.0) if across else Crop(t=t, x=0.0, y=start, w=1.0, h=round(size, 6))
        )

    attention = item.manifest.attention
    if attention is None or not attention.samples:
        reason = "centred: this file has no attention track (re-run its analysis)"
        return Reframe(mode="centered", keyframes=[crop(0, 0.5)], reason=reason)
    still = source_out == source_in
    lo, hi = seconds(source_in), seconds(source_out)
    samples = attention.samples[:1] if still else [g for g in attention.samples if lo <= g.t < hi]
    samples = samples or [min(attention.samples, key=lambda g: abs(g.t - lo))]
    sure = [g for g in samples if g.confidence >= config.min_confidence]
    confidence = round(float(np.mean([g.confidence for g in samples])), 4)
    if len(sure) < config.tracked_share * len(samples):
        reason = f"centred: the subject is uncertain ({len(sure)} of {len(samples)} samples sure, confidence {confidence:.0%})"
        return Reframe(mode="centered", confidence=confidence, keyframes=[crop(0, 0.5)], reason=reason)
    # Hold the last sure position through an unsure sample, smooth over about a second, and limit the pan's speed.
    held, last = [], (sure[0].x if across else sure[0].y)
    for g in samples:
        if g.confidence >= config.min_confidence:
            last = g.x if across else g.y
        held.append(last)
    width_ = min(len(held), 5)
    smooth = np.convolve(np.pad(held, (width_ // 2, width_ - 1 - width_ // 2), mode="edge"), np.ones(width_) / width_, "valid")
    times = [0.0] if still else [g.t - lo for g in samples]
    track = [float(np.clip(smooth[0], size / 2, 1 - size / 2))]
    for (a, b), value in zip(itertools.pairwise(times), smooth[1:], strict=False):
        reach = config.max_pan * (b - a)
        track.append(float(np.clip(np.clip(value, track[-1] - reach, track[-1] + reach), size / 2, 1 - size / 2)))
    reason = f"follows the subject: {len(sure)} of {len(samples)} samples sure (confidence {confidence:.0%})"
    if hold:
        reason += "; held through the speed change"
    if max(track) - min(track) <= config.still_tolerance or still or hold:
        return Reframe(mode="tracked", confidence=confidence, keyframes=[crop(0, float(np.mean(track)))], reason=reason)
    keys = sorted({*range(0, length, max(1, ticks(config.keyframe_s))), length})
    keyframes = [crop(t, float(np.interp(seconds(t), times, track))) for t in keys]
    return Reframe(mode="tracked", confidence=confidence, keyframes=keyframes, reason=reason)


def _markers(music: SoundtrackAnalysis, music_in: int, duration: int, clips: list[Clip]) -> list[Marker]:
    markers = [Marker(t=clip.start, kind="cut") for clip in clips[1:]]
    for beat in music.beats:
        if 0 <= (at := ticks(beat.t) - music_in) <= duration:
            markers.append(Marker(t=at, kind="downbeat" if beat.downbeat else "beat"))
    markers += [Marker(t=at, kind="drop") for d in music.drops if 0 <= (at := ticks(d.t) - music_in) <= duration]
    return sorted(markers, key=lambda m: (m.t, m.kind))
