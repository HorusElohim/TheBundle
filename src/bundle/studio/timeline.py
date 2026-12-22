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

"""The edit plan: a versioned, serializable timeline that a renderer turns into a montage, without touching a source.

**Timebase.** Every time is a whole number of ticks, `TICKS` (30 000) to the second. The output frame rate is a
positive integer divisor of `TICKS`, so cuts land exactly on frames and no rounding builds up.
Output times run from 0 at the montage's first frame; source times from the container start (`probe.start_s` in
analysis). Use FFmpeg input seeking relative to the container start, the first non-cover picture (`0:V:0`) and the
first audio stream (`0:a:0`). A delayed picture stream has a positive `picture.start`.

**What it names.** `assets` are the immutable sources, each by its project media id and the SHA-256 of its bytes,
with the displayed size (after rotation), measured picture bounds and, for the soundtrack, its decoded audio extent.
`video` is the ordered output: clips
that tile `[0, output.duration)` exactly, each cutting `[source_in, source_out)` of one asset at normal speed (a still
holds for its span), with a `reframe` (crop keyframes over the displayed picture, linear between keyframes, held after
the last) and the source's own sound, under the music or muted. `soundtrack` places a range of the music on the output.
`markers` are what the plan was cut to (beats, downbeats, drops, cuts); `provenance` names the director, its
configuration, the ranking, analyses and soundtrack analysis it read, the key over all of them, and each decision.

**Effects** (v3) are conventional, local motion over the cut picture, each timed on the output and, where it follows
the music, naming the `cue` (a beat, downbeat, drop or cut) it lands on: `speed` remaps a clip's source time (slow
motion and speed ramps; the clip's own sound is then muted), `zoom` scales its framing about the crop's centre
(camera moves, photo animation, seamless zooms across a cut, beat pulses), `parallax` lays a still over its own
blurred copy, moving at two depths, `flash` lifts the picture's brightness for a few frames, and `title` reveals
words one by one (kinetic typography). `fallbacks` name each effect the director chose not to apply, and why: the
conventional picture plays instead. A clip's `match` is how well the camera's move into it continues the move out
of the clip before (a motion-matched cut).

**Validation.** A `Timeline` refuses to load for an unsupported version or timebase, or when its spans, source
bounds, reframes, effects or audio placements fail validation. Version 1 remains readable for history; its container
duration is not proof of picture coverage. Renderers play v2 and v3 (re-direct a v1 revision before rendering).
"""

from __future__ import annotations

import itertools
import math
import re
from typing import Annotated, Literal

from bundle.core.data import Data, Field, model_validator

TIMELINE_VERSION = 3
RENDERABLE_VERSIONS = (2, 3)
TICKS = 30000  # ticks per second
ASPECT_TOLERANCE_PX = 1.0  # a crop's size may miss the output's aspect ratio by this many source pixels (rounding)
SHA256 = re.compile(r"[0-9a-f]{64}")
MIN_RATE, MAX_RATE = 0.25, 4.0  # a speed effect's slowest and fastest source seconds per output second
MAX_ZOOM = 1.5  # a zoom's largest scale over the clip's framing
MAX_FLASH = 0.6  # the brightest a flash lifts the picture (FFmpeg eq brightness)
MAX_EFFECT_FRAMES = 15
TITLE_TEXT = re.compile(r"[\w&!?.,·+-]{1,24}")  # one word of a title: no space, quote, colon, % or control character


def ticks(seconds: float) -> int:
    return round(seconds * TICKS)


def seconds(value: int) -> float:
    return value / TICKS


class Output(Data):
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    fps: int = Field(gt=0)  # whole frames per second; a frame is TICKS // fps ticks
    duration: int = Field(gt=0)  # ticks

    @property
    def frame(self) -> int:
        return TICKS // self.fps


class Asset(Data):
    """An immutable source: the project's file `id`, known by its bytes' digest."""

    id: str
    name: str
    sha256: str
    bytes: int = Field(ge=0)
    kind: Literal["video", "image", "audio"]
    duration: int | None = None  # v2: decoded soundtrack extent, in source ticks; v1: legacy source duration
    width: int | None = None  # the picture as displayed, after rotation
    height: int | None = None
    rotation: int = 0  # degrees a player turns the coded picture to display it
    audio: bool = False  # has a sound stream


class PictureRange(Data):
    start: int = Field(ge=0)
    end: int = Field(gt=0)  # exclusive, measured on the container-relative clock

    @model_validator(mode="after")
    def _nonempty(self) -> PictureRange:
        if self.end <= self.start:
            raise ValueError("picture bounds must describe a non-empty range")
        return self


class PictureAsset(Asset):
    kind: Literal["video"] = "video"
    picture: PictureRange


class Crop(Data):
    """Where the output's frame is on the source's displayed picture, `t` ticks into the clip; x, y, w, h are fractions
    of the picture's width and height, from its top left corner."""

    t: int = Field(ge=0)
    x: float
    y: float
    w: float
    h: float


class Reframe(Data):
    mode: Literal["tracked", "centered", "full"]  # full: the source already has the output's aspect ratio
    confidence: float | None = None  # the subject track's confidence over the clip, when one was read
    keyframes: list[Crop]
    reason: str


class Clip(Data):
    """One output span: `[start, end)` of the output plays `[source_in, source_out)` of `asset` at normal speed."""

    index: int
    asset: str
    source_in: int = Field(ge=0)
    source_out: int = Field(ge=0)  # equal to source_in for a still, which holds for the span
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    reframe: Reframe
    audio_gain_db: float | None = None  # the source's own sound, under the music; None: muted
    candidate: str | None = None  # the ranked segment it was cut from
    match: float | None = Field(default=None, ge=-1, le=1)  # the camera's move into it against the move out of the last
    why: str = ""


class Soundtrack(Data):
    """`[start, end)` of the output plays `[source_in, source_out)` of the music `asset`."""

    asset: str
    source_in: int = Field(ge=0)
    source_out: int = Field(ge=0)
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    gain_db: float = 0.0
    fade_in: int = Field(default=0, ge=0)  # ticks
    fade_out: int = Field(default=0, ge=0)
    tempo_bpm: float | None = None


class Marker(Data):
    t: int = Field(ge=0)  # output ticks
    kind: Literal["beat", "downbeat", "drop", "cut"]


class Cue(Data):
    """The moment of the music (or the cut) an effect is timed to, on the output."""

    kind: Literal["beat", "downbeat", "drop", "cut"]
    t: int = Field(ge=0)


class TimeKey(Data):
    """The output's tick `t` shows the source's tick `s`; a speed effect is linear between its keys."""

    t: int = Field(ge=0)
    s: int = Field(ge=0)


class ScaleKey(Data):
    """At the output's tick `t`, the framing is magnified `scale` times about its centre."""

    t: int = Field(ge=0)
    scale: float = Field(ge=1.0, le=MAX_ZOOM)


class Speed(Data):
    """Clip `clip` plays its source at the rates its keys give: from (its start, its source_in) to (its end, its
    source_out), each key later on both clocks."""

    kind: Literal["speed"] = "speed"
    clip: int
    keys: list[TimeKey]
    cue: Cue | None = None
    why: str = ""


class Zoom(Data):
    """Clip `clip`'s framing magnified between its keys, eased (smoothstep) from one to the next, held outside them."""

    kind: Literal["zoom"] = "zoom"
    clip: int
    keys: list[ScaleKey]
    cue: Cue | None = None
    why: str = ""


class Parallax(Data):
    """Still clip `clip` shown whole (`fill` of the frame) over its own blurred, enlarged copy; across the clip the copy
    drifts `depth` of the frame's width and the still, nearer, twice that the same way, as a camera passing sees them."""

    kind: Literal["parallax"] = "parallax"
    clip: int
    depth: float = Field(gt=0, le=0.1)
    fill: float = Field(default=0.9, gt=0, le=1)  # the share of the frame the still spans, whole
    cue: Cue | None = None
    why: str = ""


class Flash(Data):
    """The picture lifted by `strength` at the output's tick `t`, falling back over `frames` frames."""

    kind: Literal["flash"] = "flash"
    t: int = Field(ge=0)
    frames: int = Field(ge=1, le=MAX_EFFECT_FRAMES)
    strength: float = Field(gt=0, le=MAX_FLASH)
    cue: Cue | None = None
    why: str = ""


class Word(Data):
    text: str
    t: int = Field(ge=0)  # the output tick it appears


class Title(Data):
    """Words appearing one by one, each at its tick, together until `end` (kinetic typography)."""

    kind: Literal["title"] = "title"
    words: list[Word] = Field(min_length=1, max_length=6)
    end: int = Field(gt=0)
    cue: Cue | None = None
    why: str = ""


Effect = Annotated[Speed | Zoom | Parallax | Flash | Title, Field(discriminator="kind")]


class Fallback(Data):
    """An effect the plan does not apply, and why: the conventional picture plays instead."""

    effect: str
    clip: int | None = None
    reason: str


class Provenance(Data):
    director: str  # its name and version, e.g. "director-1"
    key: str  # over everything below and the target: the same inputs give the same key and the same timeline
    config: dict
    ranking: dict[str, str]  # the ranking's key and scorer
    analyses: dict[str, str]  # media id -> the analysis manifest file read
    soundtrack: dict[str, str]  # the soundtrack's media id, digest and analysis key
    decisions: list[str]


class Timeline(Data):
    kind: Literal["bundle.studio.timeline"] = "bundle.studio.timeline"
    version: int = TIMELINE_VERSION
    ticks_per_second: int = TICKS
    output: Output
    assets: list[PictureAsset | Asset]
    video: list[Clip]
    soundtrack: Soundtrack | None = None
    markers: list[Marker] = Field(default_factory=list)
    effects: list[Effect] = Field(default_factory=list)
    fallbacks: list[Fallback] = Field(default_factory=list)
    provenance: Provenance

    @model_validator(mode="after")
    def _renderable(self) -> Timeline:
        if found := problems(self):
            raise ValueError("Not a renderable timeline: " + "; ".join(found))
        return self


def problems(timeline: Timeline) -> list[str]:
    """Every rule the timeline breaks; none means a renderer can play it as written."""
    found: list[str] = []
    out = timeline.output
    if timeline.version not in (1, *RENDERABLE_VERSIONS) or timeline.ticks_per_second != TICKS:
        return [f"unsupported timeline version {timeline.version} at {timeline.ticks_per_second} ticks/s"]
    if TICKS % out.fps:
        return [f"{out.fps} fps is not a whole number of ticks per frame"]
    if out.width % 2 or out.height % 2:
        found.append(f"output {out.width}x{out.height} is not of even size")
    if out.duration % out.frame:
        found.append(f"duration {out.duration} is not a whole number of frames")
    assets = {asset.id: asset for asset in timeline.assets}
    if len(assets) != len(timeline.assets):
        found.append("asset ids repeat")
    for asset in timeline.assets:
        if not SHA256.fullmatch(asset.sha256):
            found.append(f"asset {asset.id}: {asset.sha256!r} is not a SHA-256")
    if not timeline.video:
        found.append("no clips")
    speeds = {effect.clip: effect for effect in timeline.effects if isinstance(effect, Speed)}
    cursor = 0
    for position, clip in enumerate(timeline.video):
        found += _clip_problems(clip, position, cursor, assets.get(clip.asset), out, timeline.version, speeds.get(position))
        cursor = clip.end
    if timeline.video and cursor != out.duration:
        found.append(f"the clips end at {cursor}, not at the duration {out.duration}")
    if (music := timeline.soundtrack) is not None:
        found += _soundtrack_problems(music, assets.get(music.asset), out)
    found += [f"marker at {m.t} is past the end" for m in timeline.markers if m.t > out.duration]
    if timeline.effects and timeline.version < 3:
        found.append(f"a version {timeline.version} timeline has no effects")
    found += effect_problems(timeline.effects, timeline.video, assets, out)
    return found


def _clip_problems(
    clip: Clip, position: int, cursor: int, asset: Asset | None, out: Output, version: int, speed: Speed | None = None
) -> list[str]:
    name = f"clip {position}"
    found = []
    if clip.index != position:
        found.append(f"{name} is numbered {clip.index}")
    if clip.start != cursor:
        found.append(f"{name} starts at {clip.start}, not where the one before ends ({cursor})")
    if clip.end <= clip.start or clip.start % out.frame or clip.end % out.frame:
        found.append(f"{name} [{clip.start}, {clip.end}) is not a whole, non-empty number of frames")
    if asset is None:
        return [*found, f"{name} plays unknown asset {clip.asset}"]
    if asset.kind == "image":
        if clip.source_in != clip.source_out:
            found.append(f"{name} plays a range of a still")
    elif asset.kind != "video":
        found.append(f"{name} plays {asset.kind} {asset.name} as a picture")
    else:
        if speed is None and clip.source_out - clip.source_in != clip.end - clip.start:  # a speed checks its own keys
            found.append(f"{name} plays {clip.source_out - clip.source_in} source ticks in {clip.end - clip.start}")
        if isinstance(asset, PictureAsset):
            picture = asset.picture
            if clip.source_in < picture.start or clip.source_out > picture.end:
                found.append(f"{name} cuts outside {asset.name}'s picture range [{picture.start}, {picture.end})")
        elif version == 1:  # inspection of historical revisions only
            found += _source_end_problems(name, clip.source_out, asset)
        else:
            found.append(f"{name} source {asset.name} has no measured picture range")
    if clip.audio_gain_db is not None:
        if not math.isfinite(clip.audio_gain_db):
            found.append(f"{name} must have finite audio gain")
        if not asset.audio:
            found.append(f"{name} plays the sound of {asset.name}, which has none")
    return found + _reframe_problems(clip, asset, out)


def _reframe_problems(clip: Clip, asset: Asset, out: Output) -> list[str]:
    name, frames = f"clip {clip.index}", clip.reframe.keyframes
    if not frames:
        return [f"{name} has no reframe keyframe"]
    found = []
    has_geometry = (asset.width or 0) > 0 and (asset.height or 0) > 0
    if not has_geometry:
        found.append(f"{name} source {asset.name} has no positive display dimensions")
    if clip.reframe.confidence is not None and not math.isfinite(clip.reframe.confidence):
        found.append(f"{name} must have finite reframe confidence")
    if frames[0].t != 0 or any(b.t <= a.t for a, b in itertools.pairwise(frames)):
        found.append(f"{name}'s keyframes do not start at 0 and rise")
    if frames[-1].t > clip.end - clip.start:
        found.append(f"{name}'s last keyframe is past its end")
    for crop in frames:
        inside = crop.w > 0 and crop.h > 0 and crop.x >= -1e-6 and crop.y >= -1e-6
        if not inside or crop.x + crop.w > 1 + 1e-6 or crop.y + crop.h > 1 + 1e-6:
            found.append(f"{name}'s crop at {crop.t} leaves the picture")
        elif has_geometry:
            width, height = crop.w * asset.width, crop.h * asset.height
            if abs(width - height * out.width / out.height) > ASPECT_TOLERANCE_PX:
                found.append(f"{name}'s crop at {crop.t} is {width:.1f}x{height:.1f}, not {out.width}:{out.height}")
    return found


def _soundtrack_problems(music: Soundtrack, asset: Asset | None, out: Output) -> list[str]:
    if asset is None:
        return [f"the soundtrack plays unknown asset {music.asset}"]
    found = []
    if not asset.audio:
        found.append(f"the soundtrack {asset.name} has no sound")
    if music.end <= music.start or music.end > out.duration:
        found.append(f"the soundtrack [{music.start}, {music.end}) is not inside the output")
    if music.source_out - music.source_in != music.end - music.start:
        found.append("the soundtrack's source range and its place differ in length")
    found += _source_end_problems("the soundtrack", music.source_out, asset)
    if not math.isfinite(music.gain_db):
        found.append("the soundtrack must have finite gain")
    if music.tempo_bpm is not None and not math.isfinite(music.tempo_bpm):
        found.append("the soundtrack must have finite tempo")
    if music.fade_in + music.fade_out > music.end - music.start:
        found.append("the soundtrack's fades are longer than it")
    return found


def _source_end_problems(placement: str, end: int, asset: Asset) -> list[str]:
    if asset.duration is None or asset.duration <= 0:
        return [f"{placement} source {asset.name} has no positive source duration"]
    if end > asset.duration:
        return [f"{placement} ends at {end}, past {asset.name}'s end ({asset.duration})"]
    return []


def effect_problems(effects: list[Effect], clips: list[Clip], assets: dict[str, Asset], out: Output) -> list[str]:
    """Every rule the effects break against the clips they play over."""
    found: list[str] = []
    seen: set[tuple[str, int | None]] = set()
    for position, effect in enumerate(effects):
        name = f"effect {position} ({effect.kind})"
        if effect.cue is not None and effect.cue.t > out.duration:
            found.append(f"{name} is cued past the end")
        clip_index = getattr(effect, "clip", None)
        once = (effect.kind, clip_index)
        if effect.kind in ("speed", "parallax", "title") and once in seen:
            found.append(f"{name} repeats: one per {'clip' if clip_index is not None else 'timeline'}")
        seen.add(once)
        if clip_index is not None:
            if not 0 <= clip_index < len(clips):
                found.append(f"{name} names no clip {clip_index}")
                continue
            clip = clips[clip_index]
            asset = assets.get(clip.asset)
            kind = asset.kind if asset else None
            if isinstance(effect, Speed):
                found += _speed_problems(name, effect, clip, kind, out)
            elif isinstance(effect, Zoom):
                found += _zoom_problems(name, effect, clip)
            elif kind != "image":
                found.append(f"{name} plays over {kind}, not a still")
        elif isinstance(effect, Flash):
            if effect.t >= out.duration or effect.t % out.frame:
                found.append(f"{name} at {effect.t} is not a frame of the output")
        elif isinstance(effect, Title):
            times = [word.t for word in effect.words]
            if any(b <= a for a, b in itertools.pairwise(times)) or any(t % out.frame for t in times):
                found.append(f"{name}'s words do not appear on rising frames")
            if times[-1] >= effect.end or effect.end > out.duration:
                found.append(f"{name} ends at {effect.end}, not after its last word and inside the output")
            found += [
                f"{name}: {word.text!r} is not one printable word"
                for word in effect.words
                if not TITLE_TEXT.fullmatch(word.text)
            ]
    layered = {effect.clip for effect in effects if isinstance(effect, Parallax)}
    found += [
        f"clip {e.clip} is zoomed and layered: a parallax still has no framing to zoom"
        for e in effects
        if isinstance(e, Zoom) and e.clip in layered
    ]
    return found


def _speed_problems(name: str, speed: Speed, clip: Clip, kind: str | None, out: Output) -> list[str]:
    keys = speed.keys
    found = [] if kind == "video" else [f"{name} plays a {kind}, which has no time to remap"]
    if clip.audio_gain_db is not None:
        found.append(f"{name} plays clip {clip.index}'s own sound, which a speed change would desynchronise")
    if len(keys) < 2 or (keys[0].t, keys[0].s, keys[-1].t, keys[-1].s) != (
        clip.start,
        clip.source_in,
        clip.end,
        clip.source_out,
    ):
        return [*found, f"{name} does not run from the clip's start and source_in to its end and source_out"]
    if any(key.t % out.frame for key in keys):
        found.append(f"{name}'s keys are not on output frames")
    for a, b in itertools.pairwise(keys):
        if b.t <= a.t or b.s <= a.s:
            found.append(f"{name}'s keys do not rise on both clocks at {b.t}")
        elif not MIN_RATE <= (b.s - a.s) / (b.t - a.t) <= MAX_RATE:
            found.append(f"{name} plays {(b.s - a.s) / (b.t - a.t):.2f}x at {a.t}, outside {MIN_RATE}-{MAX_RATE}x")
    return found


def _zoom_problems(name: str, zoom: Zoom, clip: Clip) -> list[str]:
    times = [key.t for key in zoom.keys]
    if len(times) < 2 or any(b <= a for a, b in itertools.pairwise(times)):
        return [f"{name}'s keys do not rise"]
    if times[0] < clip.start or times[-1] > clip.end:
        return [f"{name} [{times[0]}, {times[-1]}] leaves clip {clip.index} [{clip.start}, {clip.end}]"]
    return []
