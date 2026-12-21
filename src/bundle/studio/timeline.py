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

**Validation.** A `Timeline` refuses to load for an unsupported version or timebase, or when its spans, source
bounds, reframes or audio placements fail validation. Version 1 remains readable for history; its container duration
is not proof of picture coverage. Renderers must use v2 (re-direct a v1 revision before rendering).
"""

from __future__ import annotations

import itertools
import math
import re
from typing import Literal

from bundle.core.data import Data, Field, model_validator

TIMELINE_VERSION = 2
TICKS = 30000  # ticks per second
ASPECT_TOLERANCE_PX = 1.0  # a crop's size may miss the output's aspect ratio by this many source pixels (rounding)
SHA256 = re.compile(r"[0-9a-f]{64}")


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
    if timeline.version not in (1, TIMELINE_VERSION) or timeline.ticks_per_second != TICKS:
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
    cursor = 0
    for position, clip in enumerate(timeline.video):
        found += _clip_problems(clip, position, cursor, assets.get(clip.asset), out, timeline.version)
        cursor = clip.end
    if timeline.video and cursor != out.duration:
        found.append(f"the clips end at {cursor}, not at the duration {out.duration}")
    if (music := timeline.soundtrack) is not None:
        found += _soundtrack_problems(music, assets.get(music.asset), out)
    found += [f"marker at {m.t} is past the end" for m in timeline.markers if m.t > out.duration]
    return found


def _clip_problems(clip: Clip, position: int, cursor: int, asset: Asset | None, out: Output, version: int) -> list[str]:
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
        if clip.source_out - clip.source_in != clip.end - clip.start:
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
