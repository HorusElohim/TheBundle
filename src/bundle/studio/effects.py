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

"""The director's effects: conventional motion placed on a cut timeline by local rules over the analyses it already
read (the footage's camera moves and frame rate, the soundtrack's beats, downbeats and drops). Nothing here reads a
file or runs a tool, so the effects reuse every cached analysis and are the same for the same inputs.

Restrained by default, each rule applies only where its input fits, and otherwise names a `Fallback` (the
conventional picture plays):

- **Speed.** The shot on the drop opens in slow motion for `slow_beats` beats and ramps back to normal speed; only a
  source with the frames for it (its rate at least the output's over the slow rate, at most `max_slow_rate`) slows.
  The shot before the drop ramps up to `rush_rate` into it, when its segment has the source to spend. A shot that
  changes speed is muted under the music.
- **Camera moves.** The opening and closing shots push in slowly (`push_scale`).
- **Seamless zooms.** At up to `max_throughs` downbeat cuts in lively music, the outgoing shot zooms into its centre
  over its last `through_frames` frames and the incoming one zooms out of its own over its first: the cut hides in
  the motion.
- **Beat pulses.** On downbeats where the music is at its loudest, a short zoom pulse (`pulse_scale`): a punch-in on
  a shot that opens on the downbeat, a swell inside one.
- **Photos.** A still whose shape is far from the frame's is laid over its own blurred copy, the two drifting at
  different depths (parallax); a still that fills the frame pushes in instead.
- **Flash.** The strongest drop's cut flashes.
- **Title.** The owner's title appears one word per beat from the first beat, and holds `title_hold_beats` beats
  (before any drop): kinetic typography.

No effect magnifies its source beyond `max_upscale` output pixels per source pixel: a small or low-resolution source
keeps the conventional framing.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from bundle.core.data import Data, Field

from .soundtrack import SoundtrackAnalysis
from .timeline import (
    MAX_RATE,
    MAX_ZOOM,
    MIN_RATE,
    Asset,
    Clip,
    Cue,
    Effect,
    Fallback,
    Flash,
    Output,
    Parallax,
    ScaleKey,
    Title,
    Word,
    Zoom,
    seconds,
    ticks,
)


class EffectsConfig(Data):
    """Every effect rule's setting; all of it is part of the timeline's key."""

    enabled: bool = True
    slow_rate: float = Field(default=0.5, ge=MIN_RATE, lt=1)  # the slowest the drop's shot plays
    max_slow_rate: float = Field(default=0.8, gt=0, lt=1)  # a source too few frames to slow below this does not slow
    slow_beats: int = Field(default=2, ge=1)
    rush_rate: float = Field(default=1.5, gt=1, le=MAX_RATE)
    ramp_s: float = Field(default=0.4, gt=0)
    ramp_steps: int = Field(default=4, ge=1, le=12)
    push_scale: float = Field(default=1.06, ge=1, le=MAX_ZOOM)
    through_scale: float = Field(default=1.25, ge=1, le=MAX_ZOOM)
    through_frames: int = Field(default=6, ge=1, le=15)
    through_energy: float = Field(default=0.45, ge=0, le=1)  # the music at least this lively at the cut
    max_throughs: int = Field(default=2, ge=0)
    pulse_scale: float = Field(default=1.04, ge=1, le=MAX_ZOOM)
    pulse_frames: int = Field(default=5, ge=2, le=15)
    pulse_energy: float = Field(default=0.85, ge=0, le=1)  # only where the music is at its loudest
    max_pulses: int = Field(default=8, ge=0)
    flash_strength: float = Field(default=0.45, gt=0, le=0.6)
    flash_frames: int = Field(default=6, ge=1, le=15)
    parallax_depth: float = Field(default=0.03, gt=0, le=0.1)
    parallax_shape: float = Field(default=0.2, ge=0)  # a still this far from the frame's aspect ratio (relative) is layered
    parallax_fill: float = Field(default=0.9, gt=0, le=1)  # the share of the frame the layered still spans
    max_upscale: float = Field(default=4.0, gt=1)
    match_floor: float = Field(default=0.002, ge=0)  # a camera move under this (frame per sample) is no move to match
    match_min: float = Field(default=0.7, ge=-1, le=1)
    match_s: float = Field(default=0.5, gt=0)
    title_hold_beats: int = Field(default=4, ge=1)
    title_step_s: float = Field(default=0.5, gt=0)  # the words' pace without a beat


@dataclass(frozen=True)
class Place:
    """A clip's place as the director cast it: its role and the music's energy there."""

    role: str
    energy: float


# Speed


def speed_steps(
    role: str, length: int, frame: int, period: int | None, fps: float | None, out_fps: int, config: EffectsConfig
) -> tuple[list[tuple[int, float]], str]:
    """The rate steps (output ticks into the clip, rate) a clip of `role` plays at, and why; no steps: normal speed."""
    ramp = [round(ticks(config.ramp_s) * (i + 1) / config.ramp_steps / frame) * frame for i in range(config.ramp_steps)]
    if role == "drop":
        if not fps:
            return [], "no slow motion on the drop: the source's frame rate is unknown"
        rate = max(config.slow_rate, round(out_fps / fps, 4))
        if rate > config.max_slow_rate:
            return [], f"no slow motion on the drop: {fps:g} fps has no frames to play below {rate:.2f}x at {out_fps} fps"
        hold = round(min(config.slow_beats * (period or ticks(0.5)), length / 2) / frame) * frame
        if not hold or hold + ramp[-1] >= length:
            return [], "no slow motion on the drop: the shot is too short to slow and recover"
        rates = [rate + (1 - rate) * (i + 1) / (len(ramp) + 1) for i in range(len(ramp))]
        steps = [(0, rate), *zip([hold + edge for edge in [0, *ramp[:-1]]], rates, strict=True), (hold + ramp[-1], 1.0)]
        why = f"slow motion on the drop: {rate:.2f}x for {seconds(hold):.2f} s, ramping back to 1x"
    elif role == "rush":
        start = length - ramp[-1]
        if start <= 0:
            return [], "no speed ramp into the drop: the shot before it is too short"
        rates = [1 + (config.rush_rate - 1) * (i + 1) / len(ramp) for i in range(len(ramp))]
        steps = [(0, 1.0), *zip([start + edge for edge in [0, *ramp[:-1]]], rates, strict=True)]
        why = f"speeds up to {config.rush_rate:g}x over {seconds(ramp[-1]):.2f} s into the drop"
    else:
        return [], ""
    # Steps that rounding put on the same frame: the later one holds.
    kept = [step for step, after in zip(steps, [*steps[1:], (length, 0.0)], strict=True) if after[0] > step[0]]
    return kept, why


def source_length(steps: list[tuple[int, float]], length: int) -> int:
    """The source ticks a clip of `length` output ticks plays at `steps`."""
    return speed_keys(steps, 0, 0, length)[-1][1] if steps else length


def speed_keys(steps: list[tuple[int, float]], start: int, source_in: int, length: int) -> list[tuple[int, int]]:
    """The speed keys (output tick, source tick) of `steps` for a clip starting at `start` and `source_in`."""
    keys, played = [], 0.0
    for (at, rate), (until, _) in zip(steps, [*steps[1:], (length, 0.0)], strict=True):
        keys.append((start + at, source_in + round(played)))
        played += rate * (until - at)
    keys.append((start + length, source_in + round(played)))
    return keys


# Placement


def plan(
    clips: list[Clip],
    places: list[Place],
    assets: dict[str, Asset],
    music: SoundtrackAnalysis,
    music_in: int,
    out: Output,
    config: EffectsConfig,
    title: list[str] | None,
) -> tuple[list[Effect], list[Fallback]]:
    """The zooms, parallax, flash and title over the cut clips (speed is cut into the clips by the director)."""
    effects: list[Effect] = []
    fallbacks: list[Fallback] = []
    beats = _beats(music, music_in, out)
    for clip, place in zip(clips, places, strict=True):
        asset = assets[clip.asset]
        if asset.kind == "image":
            _photo(clip, asset, out, config, effects, fallbacks)
        elif place.role in ("open", "close"):
            _push(clip, asset, out, config, effects, fallbacks, f"a slow push-in on the {place.role} shot")
    _throughs(clips, places, assets, beats, out, config, effects, fallbacks)
    _flash(clips, places, out, config, effects, fallbacks)
    _pulses(clips, assets, beats, out, config, effects)
    if title:
        _title(title, beats, clips, places, out, config, effects, fallbacks)
    return effects, fallbacks


def _beats(music: SoundtrackAnalysis, music_in: int, out: Output) -> list[tuple[int, bool, float]]:
    """The soundtrack's beats on the output, snapped to frames: (tick, downbeat, energy)."""
    frame = out.frame
    found = []
    for beat in music.beats:
        at = round((ticks(beat.t) - music_in) / frame) * frame
        if 0 <= at < out.duration:
            found.append((at, beat.downbeat, beat.energy))
    return found


def _upscale(clip: Clip, asset: Asset, out: Output) -> float:
    """Output pixels per source pixel of the clip's framing."""
    crop = clip.reframe.keyframes[0]
    return out.width / max(crop.w * (asset.width or 1), 1e-9)


def _zoomable(clip: Clip, asset: Asset, out: Output, scale: float, config: EffectsConfig) -> str | None:
    """Why the clip cannot zoom to `scale`, or None."""
    magnified = _upscale(clip, asset, out) * scale
    if magnified > config.max_upscale:
        return f"{asset.name} would show {magnified:.1f} output pixels per source pixel (at most {config.max_upscale:g})"
    return None


def _push(
    clip: Clip,
    asset: Asset,
    out: Output,
    config: EffectsConfig,
    effects: list[Effect],
    fallbacks: list[Fallback],
    why: str,
) -> None:
    if (reason := _zoomable(clip, asset, out, config.push_scale, config)) is not None:
        fallbacks.append(Fallback(effect="zoom", clip=clip.index, reason=f"no push-in: {reason}"))
        return
    keys = [ScaleKey(t=clip.start, scale=1.0), ScaleKey(t=clip.end, scale=config.push_scale)]
    effects.append(Zoom(clip=clip.index, keys=keys, why=why))


def _photo(
    clip: Clip, asset: Asset, out: Output, config: EffectsConfig, effects: list[Effect], fallbacks: list[Fallback]
) -> None:
    """A still: layered at two depths when its shape is far from the frame's, pushed in when it fills it."""
    width, height = asset.width or 0, asset.height or 0
    shape = (width / height) / (out.width / out.height)
    if abs(math.log(shape)) <= math.log(1 + config.parallax_shape):
        _push(clip, asset, out, config, effects, fallbacks, "photo animation: the still pushes in slowly")
        return
    fit = config.parallax_fill * min(out.width / width, out.height / height)
    if fit > config.max_upscale:
        reason = f"no parallax: {asset.name} ({width}x{height}) would show {fit:.1f} output pixels per source pixel"
        fallbacks.append(Fallback(effect="parallax", clip=clip.index, reason=reason + "; it holds as framed"))
        return
    why = f"photo parallax: {asset.name} is {'wider' if shape > 1 else 'taller'} than the frame, layered at two depths"
    effects.append(Parallax(clip=clip.index, depth=config.parallax_depth, fill=config.parallax_fill, why=why))


def _throughs(
    clips: list[Clip],
    places: list[Place],
    assets: dict[str, Asset],
    beats: list[tuple[int, bool, float]],
    out: Output,
    config: EffectsConfig,
    effects: list[Effect],
    fallbacks: list[Fallback],
) -> None:
    """Seamless zooms across the liveliest downbeat cuts (never the drop's, which flashes)."""
    downbeats = {at: energy for at, down, energy in beats if down}
    span = config.through_frames * out.frame
    cuts = []
    for before, after, place in zip(clips, clips[1:], places[1:], strict=False):
        lively = after.start in downbeats and place.role != "drop" and place.energy >= config.through_energy
        if lively and min(before.end - before.start, after.end - after.start) >= 2 * span:
            cuts.append((-downbeats[after.start], after.start, before, after))
    for _, cut, before, after in sorted(cuts, key=lambda c: (c[0], c[1]))[: config.max_throughs]:
        if blocked := [why for clip in (before, after) if (why := _no_through(clip, assets[clip.asset], out, config))]:
            reason = f"a plain cut at {seconds(cut):.2f} s: {'; '.join(blocked)}"
            fallbacks.append(Fallback(effect="zoom", clip=after.index, reason=reason))
            continue
        cue = Cue(kind="downbeat", t=cut)
        why = f"seamless zoom through the downbeat cut at {seconds(cut):.2f} s"
        out_keys = [ScaleKey(t=cut - span, scale=1.0), ScaleKey(t=cut, scale=config.through_scale)]
        in_keys = [ScaleKey(t=cut, scale=config.through_scale), ScaleKey(t=cut + span, scale=1.0)]
        effects += [
            Zoom(clip=before.index, keys=out_keys, cue=cue, why=why),
            Zoom(clip=after.index, keys=in_keys, cue=cue, why=why),
        ]


def _no_through(clip: Clip, asset: Asset, out: Output, config: EffectsConfig) -> str | None:
    if asset.kind == "image":
        return f"{asset.name} is a still, with no motion to carry the zoom"
    return _zoomable(clip, asset, out, config.through_scale, config)


def _pulses(
    clips: list[Clip],
    assets: dict[str, Asset],
    beats: list[tuple[int, bool, float]],
    out: Output,
    config: EffectsConfig,
    effects: list[Effect],
) -> None:
    """A short zoom pulse on each downbeat where the music is at its loudest: a punch-in settling from the downbeat
    when a shot opens on it, a swell and back inside a shot (never on a moment another effect already marks)."""
    span, count = config.pulse_frames * out.frame, 0
    marked = {effect.cue.t for effect in effects if effect.cue is not None}
    for at, down, energy in beats:
        clip = next((c for c in clips if c.start <= at and at + span <= c.end), None)
        if not down or energy < config.pulse_energy or clip is None or at in marked or count >= config.max_pulses:
            continue
        if _no_through(clip, assets[clip.asset], out, config) is not None:
            continue  # a pulse only where a seamless zoom could play
        if at == clip.start:
            keys = [ScaleKey(t=at, scale=config.pulse_scale), ScaleKey(t=at + span, scale=1.0)]
        else:
            peak = at + round(span * 0.4 / out.frame) * out.frame
            keys = [ScaleKey(t=at, scale=1.0), ScaleKey(t=peak, scale=config.pulse_scale), ScaleKey(t=at + span, scale=1.0)]
        effects.append(Zoom(clip=clip.index, keys=keys, cue=Cue(kind="downbeat", t=at), why="a pulse on the downbeat"))
        count += 1


def _flash(
    clips: list[Clip],
    places: list[Place],
    out: Output,
    config: EffectsConfig,
    effects: list[Effect],
    fallbacks: list[Fallback],
) -> None:
    landing = next((clip for clip, place in zip(clips, places, strict=True) if place.role == "drop"), None)
    if landing is None:
        fallbacks.append(Fallback(effect="flash", reason="no drop in the music: no flash"))
        return
    cue = Cue(kind="drop", t=landing.start)
    why = f"a flash on the drop at {seconds(landing.start):.2f} s"
    effects.append(Flash(t=landing.start, frames=config.flash_frames, strength=config.flash_strength, cue=cue, why=why))


def _title(
    words: list[str],
    beats: list[tuple[int, bool, float]],
    clips: list[Clip],
    places: list[Place],
    out: Output,
    config: EffectsConfig,
    effects: list[Effect],
    fallbacks: list[Fallback],
) -> None:
    """One word per beat from the first beat at least a frame in, held `title_hold_beats` beats and off before a drop."""
    drop = next((clip.start for clip, place in zip(clips, places, strict=True) if place.role == "drop"), out.duration)
    times = [at for at, _, _ in beats if at >= out.frame]
    if times:
        period = (times[-1] - times[0]) // max(len(times) - 1, 1)
        times += [times[-1] + period * (i + 1) for i in range(len(words) + config.title_hold_beats)]
        cue = Cue(kind="beat", t=times[0])
        pace = "one word per beat"
    else:
        step = round(ticks(config.title_step_s) / out.frame) * out.frame
        times = [step * (i + 1) for i in range(len(words) + config.title_hold_beats)]
        cue = None
        fallbacks.append(Fallback(effect="title", reason=f"no beat: the words appear every {config.title_step_s:g} s"))
        pace = f"a word every {config.title_step_s:g} s"
    end = min(times[len(words) - 1 + config.title_hold_beats], drop, out.duration)
    if times[len(words) - 1] >= end:
        fallbacks.append(Fallback(effect="title", reason="no room for the title's words before the drop"))
        return
    placed = [Word(text=text, t=at) for text, at in zip(words, times, strict=False)]
    why = f"kinetic title: {pace}, held to {seconds(end):.2f} s"
    effects.append(Title(words=placed, end=end, cue=cue, why=why))
