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

"""Montage rendering: a saved timeline made into a playable MP4 by FFmpeg, run as a Studio job.

**Units.** Each clip is encoded on its own into a render unit (H.264 and 48 kHz PCM in QuickTime) under `units/`,
named by the SHA-256 of everything that decides its frames and samples: the source's digest, the clip's range, reframe
and sound, the output size, grade, transition, encoder and FFmpeg build. A unit is written as `.part`, and published
with its record only once FFprobe counted exactly its frames and samples; a published unit is reused by every later
render that names it, after an interruption, a cancel or a re-run. An interrupted unit is encoded again from its start:
nothing resumes inside an encode.

**The montage** is the units joined in order (the picture copied, never encoded twice), the clips' own sound mixed with
the soundtrack and encoded AAC. It is written as `.part` in the job's folder and published, with a `render.json` of its
measured facts and every parameter, only once FFprobe confirmed its codec, size, frame count and sound.

**Effects** (timeline v3) are rendered in their clip's unit, in frames from its first: a speed effect remaps the
picture's timestamps before the frame rate is fixed (`setpts`, then `fps`); zooms scale the framing about its centre
with sub-pixel precision (`perspective`, eased per frame); a parallax still is its own blurred copy under it, the two
moving apart (`crop` and `overlay`); flashes lift the brightness (`eq`); the title's words are drawn with the host's
bold sans font (`drawtext`). The unit's key covers every effect over it. When the host has no such font or no
`drawtext`, the title is left out and the render's record names that fallback.

**Acceleration** is probed on the installed FFmpeg, once per Studio run: NVENC encoding and CUDA decoding are used only
after a real encode and decode succeeded here; otherwise, or when the request asks for the CPU, libx264 and software
decoding. The probe changes nothing on the machine. Sources are only read, at their verified paths.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import re
import tempfile
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from bundle.core import logger
from bundle.core.data import Data, Field, model_validator

from . import bridges
from .assets import inside, sha256
from .media import Pictures, UndecodablePicture
from .timeline import RENDERABLE_VERSIONS, TICKS, Asset, Clip, Flash, Output, Parallax, Speed, Timeline, Title, Zoom

log = logger.get_logger(__name__)

RENDERER = "renderer-5"  # checked render and delivery provenance
QC_VERSION = 1
UNIT_RENDERER = "renderer-3"  # ordinary shot encodes have not changed
SAMPLE_RATE = 48000
AUDIO_BITRATE = "192k"
DURATION_TOLERANCE_S = 0.05  # AAC frames round the container's duration up by a few milliseconds
ERROR_LINES = 12
TITLE_FONT = "DejaVu Sans:bold"  # fontconfig's pattern for the title's font
FONT_PATH = re.compile(r"[\w./+-]+")  # a font path safe to write into a filter graph

Report = Callable[[str, int, int, int | None, int | None], None]  # label, steps done, steps, frames done, frames
GenerateBridge = Callable[[str, bridges.GeneratedTransition, tuple[int, int], bytes, bytes, bool, dict], Awaitable[Path | None]]


class RenderError(Exception):
    """A render that cannot complete: a source gone, FFmpeg refusing, or an output that fails its checks."""


class Grade(Data):
    """One colour correction over the whole montage, as FFmpeg's `eq` filter; the neutral grade leaves every picture as
    it was shot."""

    brightness: float = Field(default=0.0, ge=-0.3, le=0.3)
    contrast: float = Field(default=1.0, ge=0.5, le=1.5)
    saturation: float = Field(default=1.0, ge=0.0, le=2.0)
    gamma: float = Field(default=1.0, ge=0.5, le=2.0)

    def filter(self) -> str | None:
        if self == Grade():
            return None
        return f"eq=brightness={self.brightness}:contrast={self.contrast}:saturation={self.saturation}:gamma={self.gamma}"


class Transition(Data):
    """How a clip gives way to the next: a cut, or a dip through black over `frames` frames each side of the cut (the
    picture and the clips' own sound fade out and back in; the soundtrack plays through). No cut moves."""

    kind: Literal["cut", "dip"] = "cut"
    frames: int = Field(default=0, ge=0, le=15)

    @model_validator(mode="after")
    def _sized(self) -> Transition:
        if (self.kind == "dip") != (self.frames > 0):
            raise ValueError("a dip lasts at least one frame and a cut none")
        return self


class Profile(Data):
    """What the encode trades: `divisor` shrinks the timeline's frame (a preview), the rest is encoder quality."""

    name: Literal["preview", "final"]
    divisor: int = Field(gt=0)
    x264_preset: str
    crf: int
    nvenc_preset: str
    cq: int

    def size(self, output: Output) -> tuple[int, int]:
        return output.width // self.divisor // 2 * 2, output.height // self.divisor // 2 * 2


PROFILES = {
    "preview": Profile(name="preview", divisor=3, x264_preset="veryfast", crf=28, nvenc_preset="p2", cq=30),
    "final": Profile(name="final", divisor=1, x264_preset="medium", crf=18, nvenc_preset="p6", cq=19),
}
DEFAULT_GRADE = Grade(contrast=1.05, saturation=1.1)  # restrained: a little more depth and colour than phone footage


class RenderRequest(Data):
    """A render of timeline revision `revision`: a light preview or the final export, on whatever acceleration this host
    proved (`auto`) or on the CPU, with a grade and a transition."""

    revision: int = Field(ge=1)
    profile: Literal["preview", "final"] = "preview"
    acceleration: Literal["auto", "cpu"] = "auto"
    grade: Grade = Field(default_factory=lambda: DEFAULT_GRADE)
    transition: Transition = Field(default_factory=Transition)
    generated: bridges.GeneratedTransition | None = None

    @model_validator(mode="after")
    def _conventional_fallback(self) -> RenderRequest:
        if self.generated is not None and self.transition.kind != "cut":
            raise ValueError("a local generated transition falls back to the original cut")
        return self


class Acceleration(Data):
    """What this host's FFmpeg encodes and decodes with, and what each probe found."""

    ffmpeg: str
    encoder: Literal["h264_nvenc", "libx264"] = "libx264"
    decoder: Literal["cuda"] | None = None
    checks: dict[str, str] = Field(default_factory=dict)


# FFmpeg


async def _ffmpeg(argv: list[str], on_time: Callable[[int], None] | None = None) -> None:
    """Run FFmpeg with `-progress` on stdout, telling `on_time` each output time it reports (microseconds). FFmpeg is
    killed if the caller is cancelled; a failure carries its last error lines."""
    process = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    errors: deque[str] = deque(maxlen=ERROR_LINES)

    async def drain() -> None:
        async for line in process.stderr:
            errors.append(line.decode(errors="replace").rstrip())

    reader = asyncio.create_task(drain())
    try:
        async for line in process.stdout:
            key, _, value = line.decode(errors="replace").strip().partition("=")
            if key == "out_time_us" and value.isdigit() and on_time is not None:
                on_time(int(value))
        await reader
        code = await process.wait()
    except BaseException:
        if process.returncode is None:
            process.kill()
        reader.cancel()
        with suppress(asyncio.CancelledError):  # reap it, even while Studio repeats its stop
            await asyncio.shield(process.wait())
        raise
    if code != 0:
        raise RenderError(f"FFmpeg exited with {code}: {' / '.join(errors) or 'no message'}")


async def _output(argv: list[str], cwd: Path | None = None) -> str:
    process = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=cwd
    )
    try:
        out, err = await process.communicate()
    except asyncio.CancelledError:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await process.communicate()
        raise
    if process.returncode != 0:
        lines = err.decode(errors="replace").strip().splitlines()
        raise RenderError(f"{argv[0]} exited with {process.returncode}: {lines[-1] if lines else 'no message'}")
    return out.decode(errors="replace")


async def _probe(path: Path) -> dict[str, Any]:
    """FFprobe's streams (with counted packets) and format of a file Studio wrote."""
    argv = ["ffprobe", "-v", "error", "-count_packets", "-show_streams", "-show_format", "-of", "json", str(path)]
    return json.loads(await _output(argv))


def _encoder_args(encoder: str, profile: Profile, fps: int) -> list[str]:
    common = ["-pix_fmt", "yuv420p", "-profile:v", "high", "-g", str(2 * fps)]
    if encoder == "h264_nvenc":
        quality = ["-preset", profile.nvenc_preset, "-tune", "hq", "-rc", "vbr", "-cq", str(profile.cq), "-b:v", "0"]
        return ["-c:v", "h264_nvenc", *quality, *common]
    return ["-c:v", "libx264", "-preset", profile.x264_preset, "-crf", str(profile.crf), *common]


async def probe_acceleration() -> Acceleration:
    """The encoder and decoder this host's FFmpeg can really use: each hardware path is tried on a few generated frames,
    exactly as a render would use it, and chosen only if that succeeded."""
    version = (await _output(["ffmpeg", "-hide_banner", "-version"])).splitlines()[0]
    encoders = await _output(["ffmpeg", "-hide_banner", "-encoders"])
    methods = (await _output(["ffmpeg", "-hide_banner", "-hwaccels"])).split()
    run = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
    pattern = ["-f", "lavfi", "-i", "testsrc2=s=256x256:r=30", "-frames:v", "8"]
    chosen: dict[str, Any] = {"ffmpeg": version, "checks": {}}
    checks = chosen["checks"]
    if " h264_nvenc " in encoders:
        try:
            await _ffmpeg([*run, *pattern, *_encoder_args("h264_nvenc", PROFILES["final"], 30), "-f", "null", "-"])
            chosen["encoder"], checks["h264_nvenc"] = "h264_nvenc", "encoded 8 frames"
        except RenderError as error:
            checks["h264_nvenc"] = f"unusable: {error}"
    else:
        checks["h264_nvenc"] = "not in this FFmpeg build"
    if "cuda" in methods:
        with tempfile.TemporaryDirectory(prefix="studio-render-probe-") as folder:
            sample = Path(folder) / "probe.mp4"
            try:
                await _ffmpeg([*run, *pattern, *_encoder_args("libx264", PROFILES["preview"], 30), str(sample)])
                await _ffmpeg([*run, "-hwaccel", "cuda", "-i", str(sample), "-vf", "format=yuv420p", "-f", "null", "-"])
                chosen["decoder"], checks["cuda"] = "cuda", "decoded 8 frames"
            except RenderError as error:
                checks["cuda"] = f"unusable: {error}"
    else:
        checks["cuda"] = "not in this FFmpeg build"
    return Acceleration.model_validate(chosen)


async def probe_font() -> tuple[str | None, str]:
    """The title's font file on this host, when FFmpeg can draw text with it; otherwise None. Both say why."""
    try:
        filters = await _output(["ffmpeg", "-hide_banner", "-filters"])
        found = (await _output(["fc-match", "-f", "%{file}", TITLE_FONT])).strip()
    except (RenderError, OSError) as error:
        return None, f"no font for the title: {error}"
    if " drawtext " not in filters:
        return None, "no title: this FFmpeg cannot draw text (drawtext)"
    if not FONT_PATH.fullmatch(found) or not Path(found).is_file():
        return None, f"no title: fontconfig has no usable file for {TITLE_FONT!r}"
    return found, f"{TITLE_FONT} is {found}"


# Units


class Unit(Data):
    """One clip's render unit: its key over `spec`, and the frames and samples it must hold."""

    key: str
    index: int
    frames: int
    samples: int
    spec: dict[str, Any]


def _samples(frames: int, fps: int) -> int:
    return frames * SAMPLE_RATE // fps


def _fades(index: int, count: int, transition: Transition, frames: int) -> tuple[int, int]:
    """The frames a clip fades in from black and out to black: none at the montage's ends, at most half the clip."""
    length = min(transition.frames, frames // 2)
    return (length if index > 0 else 0), (length if index < count - 1 else 0)


def effects_of(timeline: Timeline, clip: Clip, font: str | None) -> dict[str, Any]:
    """The effects over `clip` as its unit renders them, timed in frames from its first (a flash may start before it,
    in the clip before). A title needs a font: without one it is left out."""
    frame = timeline.output.frame

    def into(t: int) -> float:
        return round((t - clip.start) / frame, 4)

    found: dict[str, Any] = {}
    for effect in timeline.effects:
        mine = getattr(effect, "clip", None) == clip.index
        if isinstance(effect, Speed) and mine:
            found["speed"] = [[into(key.t), key.s - clip.source_in] for key in effect.keys]
        elif isinstance(effect, Zoom) and mine:
            found.setdefault("zoom", []).append([[into(key.t), key.scale] for key in effect.keys])
        elif isinstance(effect, Parallax) and mine:
            found["parallax"] = {"depth": effect.depth, "fill": effect.fill}
        elif isinstance(effect, Flash) and effect.t < clip.end and effect.t + effect.frames * frame > clip.start:
            found.setdefault("flash", []).append([into(effect.t), effect.frames, effect.strength])
        elif isinstance(effect, Title) and font and effect.words[0].t < clip.end and effect.end > clip.start:
            words = [[word.text, into(word.t)] for word in effect.words]
            found["title"] = {"words": words, "end": into(effect.end), "font": font}
    return found


def plan_units(
    timeline: Timeline,
    profile: Profile,
    grade: Grade,
    transition: Transition,
    acceleration: Acceleration,
    font: str | None = None,
) -> list[Unit]:
    assets = {asset.id: asset for asset in timeline.assets}
    out, units = timeline.output, []
    for clip in timeline.video:
        frames = (clip.end - clip.start) // out.frame
        asset = assets[clip.asset]
        spec = {
            "renderer": UNIT_RENDERER,
            "ffmpeg": acceleration.ffmpeg,
            "encoder": acceleration.encoder,
            "profile": profile.model_dump(mode="json"),
            "size": profile.size(out),
            "fps": out.fps,
            "source": {"sha256": asset.sha256, "kind": asset.kind, "width": asset.width, "height": asset.height},
            "clip": clip.model_dump(mode="json", include={"source_in", "source_out", "audio_gain_db"}),
            "frames": frames,
            "crop": [crop.model_dump(mode="json") for crop in clip.reframe.keyframes],
            "grade": grade.model_dump(mode="json"),
            "fades": _fades(clip.index, len(timeline.video), transition, frames),
            "effects": effects_of(timeline, clip, font),
        }
        key = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        units.append(Unit(key=key, index=clip.index, frames=frames, samples=_samples(frames, out.fps), spec=spec))
    return units


def _ramp(points: list[tuple[float, float]], var: str = "t", digits: int = 3) -> str:
    """An FFmpeg expression of `var`, linear between (var, value) points and held after the last."""
    expression = f"{points[-1][1]:.{digits}f}"
    for (x0, v0), (x1, v1) in reversed(list(itertools.pairwise(points))):
        slope = f"({v1 - v0:.{digits}f})*({var}-{x0:.6f})/{x1 - x0:.6f}"
        expression = f"if(lt({var},{x1:.6f}),{v0:.{digits}f}+{slope},{expression})"
    return expression


def _eased(points: list[tuple[float, float]], var: str) -> str:
    """An FFmpeg expression of `var` easing (smoothstep) between (var, value) points, held outside them."""
    expression = f"{points[-1][1]:.4f}"
    for (x0, v0), (x1, v1) in reversed(list(itertools.pairwise(points))):
        u = f"(({var}-{x0:.4f})/{x1 - x0:.4f})"
        expression = f"if(lt({var},{x1:.4f}),{v0:.4f}+({v1 - v0:.4f})*{u}*{u}*(3-2*{u}),{expression})"
    return f"if(lt({var},{points[0][0]:.4f}),{points[0][1]:.4f},{expression})"


def _crop(clip: Clip, asset: Asset) -> str:
    frames = clip.reframe.keyframes
    if len({(crop.w, crop.h) for crop in frames}) > 1:
        raise RenderError(f"clip {clip.index} changes its crop's size; the renderer only pans")
    width, height = asset.width, asset.height
    w, h = round(frames[0].w * width), round(frames[0].h * height)
    x = _ramp([(k.t / TICKS, k.x * width) for k in frames])
    y = _ramp([(k.t / TICKS, k.y * height) for k in frames])
    return f"crop=w={w}:h={h}:x='{x}':y='{y}'"


def _zoomed(clip: Clip, asset: Asset, zooms: list[list[list[float]]], fps: int) -> str:
    """The clip's framing magnified about its centre by every zoom over it, frame by frame, to sub-pixel precision:
    the framing's corners are sent to the picture's corners (`perspective`), which the scale after shrinks."""
    frames = clip.reframe.keyframes
    if len({(crop.w, crop.h) for crop in frames}) > 1:
        raise RenderError(f"clip {clip.index} changes its crop's size; the renderer only pans")
    width, height, frame = asset.width, asset.height, TICKS // fps
    half_w, half_h = frames[0].w * width / 2, frames[0].h * height / 2
    n = "(in-1)"  # perspective counts its frames from 1
    cx = _ramp([(k.t / frame, k.x * width + half_w) for k in frames], n)
    cy = _ramp([(k.t / frame, k.y * height + half_h) for k in frames], n)
    scale = "*".join(f"({_eased([(at, value) for at, value in keys], n)})" for keys in zooms)
    left, right = f"({cx})-{half_w:.3f}/({scale})", f"({cx})+{half_w:.3f}/({scale})"
    top, bottom = f"({cy})-{half_h:.3f}/({scale})", f"({cy})+{half_h:.3f}/({scale})"
    corners = f"x0='{left}':y0='{top}':x1='{right}':y1='{top}':x2='{left}':y2='{bottom}':x3='{right}':y3='{bottom}'"
    return f"perspective={corners}:interpolation=cubic:eval=frame"


def _even(value: float) -> int:
    return max(2, round(value / 2) * 2)


def _parallax(
    picture: str, timing: list[str], asset: Asset, layers: dict[str, float], size: tuple[int, int], frames: int
) -> str:
    """A still over its blurred, enlarged copy: across the clip the copy drifts `depth` of the frame's width and the
    still (`fill` of the frame), nearer, twice that the same way. Overlaid in 4:4:4, so it moves by whole pixels."""
    width, height = size
    depth, progress = layers["depth"], f"(n/{max(frames - 1, 1)}-0.5)"
    cover = 1 + 2 * depth
    fit = layers["fill"] * min(width / asset.width, height / asset.height)
    back = [
        f"scale={_even(width * cover)}:{_even(height * cover)}:force_original_aspect_ratio=increase",
        f"crop={width}:{height}:x='(iw-{width})/2+{depth * width:.3f}*{progress}':y='(ih-{height})/2'",
        f"gblur=sigma={max(4, width // 60)}",
        "eq=brightness=-0.08:saturation=0.85",
    ]
    front = f"scale={_even(asset.width * fit)}:{_even(asset.height * fit)}:flags=lanczos"
    layer = f"overlay=x='(W-w)/2-{2 * depth * width:.3f}*{progress}':y='(H-h)/2':format=yuv444"
    return f"{picture}{','.join(timing)},split[back][front];[back]{','.join(back)}[b];[front]{front}[f];[b][f]{layer}"


def _flash(flashes: list[list[float]]) -> str | None:
    """Each flash lifts the brightness by its strength at its frame, falling back linearly over its frames."""
    if not flashes:
        return None
    lift = "+".join(f"{strength}*gte(n,{at})*max(0,1-(n-{at})/{frames})" for at, frames, strength in flashes)
    return f"eq=brightness='{lift}':eval=frame"


def _title(title: dict[str, Any] | None, size: tuple[int, int]) -> list[str]:
    """Each word drawn from its frame on, popping in (larger, a little high, fading in over 3 frames) to its line of
    the centred block, the block fading out over the 6 frames before the title's end."""
    if not title:
        return []
    width, height = size
    words, end = title["words"], title["end"]
    longest = max(len(text) for text, _ in words)
    points = round(min(0.11 * width, 0.88 * width / (0.75 * 1.18 * longest)))
    line = round(1.2 * points)
    top = round(0.36 * height - line * len(words) / 2)
    drawn = []
    for row, (text, at) in enumerate(words):
        pop = f"max(0,1-(n-{at})/4)"
        drawn.append(
            f"drawtext=fontfile='{title['font']}':text='{text}':fontcolor=white"
            f":borderw={max(2, points // 24)}:bordercolor=black@0.45"
            f":fontsize='{points}*(1+0.18*{pop})':x=(w-text_w)/2:y='{top + row * line}-{0.25 * points:.1f}*{pop}'"
            f":alpha='min(1,max(0,(n-{at}+1)/3))*min(1,max(0,({end}-n)/6))':enable='gte(n,{at})*lt(n,{end})'"
        )
    return drawn


def unit_argv(
    unit: Unit, clip: Clip, asset: Asset, source: Path, target: Path, grade: Grade, profile: Profile, acceleration: Acceleration
) -> list[str]:
    """FFmpeg's command for one unit: the clip's exact frames at their speed, framed (cropped or zoomed, or layered),
    scaled, graded, flashed, titled and faded, with its own sound at its gain (or silence), both cut to exact lengths."""
    fps, size = unit.spec["fps"], unit.spec["size"]
    effects = unit.spec["effects"]
    fade_in, fade_out = unit.spec["fades"]
    length = f"{unit.frames / fps:.6f}"
    argv = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-progress", "pipe:1", "-nostats"]
    timing = [f"fps={fps}", "setpts=PTS-STARTPTS"]
    if asset.kind == "image":
        argv += ["-loop", "1", "-framerate", str(fps), "-t", length, "-i", str(source)]
        picture = "[0:v:0]"
    else:
        decode = ["-hwaccel", acceleration.decoder] if acceleration.decoder else []
        played = f"{(clip.source_out - clip.source_in) / TICKS:.6f}" if "speed" in effects else length
        argv += [*decode, "-ss", f"{clip.source_in / TICKS:.6f}", "-t", played, "-i", str(source)]
        picture = "[0:V:0]"
        if keys := effects.get("speed"):  # output time as a function of source time, then whole frames of it
            remap = _ramp([(s / TICKS, n / fps) for n, s in keys], "T", 6)
            timing = ["setpts=PTS-STARTPTS", f"setpts='({remap})/TB'", f"fps={fps}"]
    sound = clip.audio_gain_db is not None
    if not sound:
        argv += ["-f", "lavfi", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=stereo"]
    look = [step for step in (grade.filter(), _flash(effects.get("flash", []))) if step]
    look += _title(effects.get("title"), size)
    if fade_in:
        look.append(f"fade=t=in:s=0:n={fade_in}")
    if fade_out:
        look.append(f"fade=t=out:s={unit.frames - fade_out}:n={fade_out}")
    look.append("format=yuv420p")
    if (layers := effects.get("parallax")) is not None:
        video = f"{_parallax(picture, timing, asset, layers, size, unit.frames)},setsar=1,{','.join(look)}[v]"
    else:
        framing = _zoomed(clip, asset, effects["zoom"], fps) if effects.get("zoom") else _crop(clip, asset)
        chain = [*timing, framing, f"scale={size[0]}:{size[1]}:flags=lanczos", "setsar=1", *look]
        video = f"{picture}{','.join(chain)}[v]"
    audio = [f"aresample={SAMPLE_RATE}:first_pts=0", "aformat=sample_fmts=s16:channel_layouts=stereo"]
    if sound:
        audio.append(f"volume={clip.audio_gain_db}dB")
        if fade_in:
            audio.append(f"afade=t=in:st=0:d={fade_in / fps:.6f}")
        if fade_out:
            audio.append(f"afade=t=out:st={(unit.frames - fade_out) / fps:.6f}:d={fade_out / fps:.6f}")
    audio += ["apad", f"atrim=end_sample={unit.samples}"]
    graph = f"{video};[{0 if sound else 1}:a:0]{','.join(audio)}[a]"
    encode = _encoder_args(acceleration.encoder, profile, fps)
    output = ["-map", "[v]", "-map", "[a]", "-frames:v", str(unit.frames), *encode, "-c:a", "pcm_s16le"]
    return [*argv, "-filter_complex", graph, *output, "-video_track_timescale", str(TICKS), "-f", "mov", str(target)]


def _streams(facts: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [stream for stream in facts.get("streams", []) if stream.get("codec_type") == kind]


async def _decode(path: Path) -> None:
    await _ffmpeg(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-err_detect",
            "explode",
            "-threads",
            "2",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-f",
            "null",
            "-",
        ]
    )


def _section(clip: Clip, reason: str) -> dict[str, int | str]:
    return {"clip": clip.index, "start": clip.start, "end": clip.end, "reason": reason}


def _qc_error(code: str, start: int, end: int, action: str) -> RenderError:
    return RenderError(f"QC {code} [{start}, {end}) ticks: {action}")


async def _check_timing(path: Path, timeline: Timeline, probed: dict) -> None:
    """Check presentation timestamps, independently of packet/decode ordering (H.264 B-frames)."""
    picture, sound = (_streams(probed, kind)[0] for kind in ("video", "audio"))
    picture_id, audio_id = picture["index"], sound["index"]
    end, frame = timeline.video[-1].end, timeline.output.frame
    raw = await _output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "packet=stream_index,pts_time,duration_time",
            "-of",
            "json",
            str(path),
        ]
    )
    streams: dict[int, list[tuple[int, int]]] = {picture_id: [], audio_id: []}
    for packet in json.loads(raw)["packets"]:
        pts, duration = (round(float(packet[key]) * TICKS) for key in ("pts_time", "duration_time"))
        streams[packet["stream_index"]].append((pts, pts + duration))
    action = "The track timestamps are discontinuous or shifted. Re-render and check the source timing if it recurs."
    # The concat demuxer rounds each MOV segment's length; tolerate 2 ms, not a missing or repeated frame.
    tolerance = TICKS // 500
    for number, (start, stop) in enumerate(sorted(streams[picture_id])):
        expected = number * frame
        if abs(start - expected) > tolerance or abs(stop - expected - frame) > tolerance:
            raise _qc_error("av_timing", expected, min(end, expected + frame), action)
    audio = [(start, stop) for start, stop in sorted(streams[audio_id]) if start >= 0]  # exclude AAC priming
    cursor = 0
    for start, stop in audio:
        if abs(start - cursor) > tolerance:
            first = min(cursor, start, end - 1)
            raise _qc_error("av_timing", first, min(end, max(cursor, start, first + 1)), action)
        cursor = stop
    # The final AAC access unit can contain encoder padding, bounded by one 1024-sample block.
    if abs(cursor - end) > 1024 * TICKS / SAMPLE_RATE + tolerance:
        raise _qc_error("av_timing", min(end - frame, cursor), end, action)


def _frame_metadata(path: Path) -> Iterator[tuple[int, dict[str, float]]]:
    """FFmpeg metadata blocks are scoped to a decoded frame and use that stream's presentation clock."""
    tick, values = 0, {}
    with path.open() as stream:
        for line in stream:
            if line.startswith("frame:"):
                if values:
                    yield tick, values
                tick = round(float(line.split("pts_time:")[1]) * TICKS)
                values = {}
            elif "=" in line:
                key, value = line.split("=", 1)
                values[key] = float(value)
        if values:
            yield tick, values


def _creative_observations(timeline: Timeline, scenes: dict[int, float]) -> dict:
    """Measurable proxies for review, not a claim that the edit is engaging or artistically correct."""
    beats = [m.t for m in timeline.markers if m.kind in {"beat", "downbeat", "drop"}]
    opening = min(timeline.video[-1].end, 2 * TICKS)
    return {
        "assessment": "advisory proxies; creative judgment requires playback",
        "opening_hook": {
            "start": 0,
            "end": opening,
            "first_cut": timeline.video[0].end if len(timeline.video) > 1 else None,
            "max_scene_change": max((score for at, score in scenes.items() if at < opening), default=None),
        },
        "cuts": [
            {
                "start": clip.start,
                "end": clip.start + timeline.output.frame,
                "continuity_match": clip.match,
                "scene_change": scenes.get(clip.start),
                "beat_distance_ticks": min((abs(beat - clip.start) for beat in beats), default=None),
            }
            for clip in timeline.video[1:]
        ],
    }


async def _inspect_export(path: Path, timeline: Timeline, probed: dict) -> dict:
    end, frame = timeline.video[-1].end, timeline.output.frame
    await _check_timing(path, timeline, probed)
    with tempfile.TemporaryDirectory(prefix="montage-qc-") as temp:
        root = Path(temp)
        try:
            await _output(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-xerror",
                    "-err_detect",
                    "explode",
                    "-threads",
                    "2",
                    "-filter_threads",
                    "1",
                    "-i",
                    str(path.resolve()),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0",
                    "-vf",
                    "scale=96:96,scdet,blackframe=amount=98:threshold=24,metadata=print:file=video.txt",
                    "-af",
                    "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=Peak_level,"
                    "ametadata=print:key=lavfi.astats.Overall.Peak_level:file=audio.txt",
                    "-f",
                    "null",
                    "-",
                ],
                cwd=root,
            )
        except RenderError as error:
            raise _qc_error("decode", 0, end, str(error)) from None
        peaks = list(_frame_metadata(root / "audio.txt"))
        if not peaks:
            raise _qc_error("audio_measurement", 0, end, "Unable to verify decoded sound. Check the FFmpeg installation.")
        peak = max(values["lavfi.astats.Overall.Peak_level"] for _, values in peaks)
        for at, values in peaks:
            if (
                values["lavfi.astats.Overall.Peak_level"] > 0.1
            ):  # small AAC reconstruction overshoot is not evidence of clipping
                raise _qc_error(
                    "audio_clipping",
                    at,
                    min(end, at + round(1024 * TICKS / SAMPLE_RATE)),
                    "Decoded audio exceeds full scale. Lower the soundtrack or clip gain and re-render.",
                )
        scenes, black = {}, []
        for at, values in _frame_metadata(root / "video.txt"):
            start = round(at / frame) * frame
            scenes[start] = values["lavfi.scd.score"]
            if values.get("lavfi.blackframe.pblack", 0) >= 98:
                if black and black[-1]["end"] == start:
                    black[-1]["end"] = min(end, start + frame)
                else:
                    black.append({"start": start, "end": min(end, start + frame), "kind": "near_black"})
        if len(scenes) != end // frame:
            raise _qc_error("decode", 0, end, "Decoded frame count differs from the timeline. Re-render the export.")
    return {
        "technical": {"decoded_frames": len(scenes), "peak_dbfs": peak if peak != float("-inf") else None},
        "visual_advisories": black,
        "creative": _creative_observations(timeline, scenes),
    }


class Renderer:
    """Render units and published montages under `root`; FFmpeg does the work, this decides what and checks it."""

    def __init__(self, root: Path, pictures: Pictures | None = None, fetched: Path | None = None) -> None:
        self.root, self.fetched = root, fetched  # fetched: the soundtracks Montage fetched itself, if any
        self.units = root / "units"
        self.pictures = pictures or Pictures(root.parent / "pictures")  # HEIF stills, decoded for FFmpeg
        self._acceleration: Acceleration | None = None
        self._font: tuple[str | None, str] | None = None
        self._probing = asyncio.Lock()

    async def acceleration(self) -> Acceleration:
        async with self._probing:
            if self._acceleration is None:
                self._acceleration = await probe_acceleration()
                log.info("render acceleration: %s", self._acceleration.model_dump(mode="json"))
            return self._acceleration

    async def font(self) -> tuple[str | None, str]:
        async with self._probing:
            if self._font is None:
                self._font = await probe_font()
                log.info("render title font: %s", self._font[1])
            return self._font

    async def render(
        self, job_id: str, prompt: dict[str, Any], sources: Path, report: Report, generate: GenerateBridge | None = None
    ) -> list[Path]:
        """Render the job's request into `<root>/<job_id>/`: the montage, then its `render.json`."""
        timeline = Timeline.model_validate(prompt["timeline"])
        if timeline.version not in RENDERABLE_VERSIONS:
            raise RenderError(f"timeline version {timeline.version} is not renderable: direct it again")
        profile, grade = PROFILES[prompt["profile"]], Grade.model_validate(prompt["grade"])
        transition = Transition.model_validate(prompt["transition"])
        found = await self.acceleration()
        acceleration = (
            found if prompt["acceleration"] == "auto" else Acceleration(ffmpeg=found.ffmpeg, checks={"cpu": "requested"})
        )
        paths = await self._sources(prompt["sources"], sources)
        assets = {asset.id: asset for asset in timeline.assets}
        fallbacks = [fallback.model_dump(mode="json") for fallback in timeline.fallbacks]
        font = None
        if any(isinstance(effect, Title) for effect in timeline.effects):
            font, found = await self.font()
            if font is None:
                fallbacks.append({"effect": "title", "clip": None, "reason": found})
        units = plan_units(timeline, profile, grade, transition, acceleration, font)
        generated = bridges.GeneratedTransition.model_validate(prompt["generated"]) if prompt.get("generated") else None
        steps, reused = len(units) + 1 + int(generated is not None), 0
        repairs = []
        repaired: dict[str, str] = {}
        self.units.mkdir(parents=True, exist_ok=True)
        for position, (unit, clip) in enumerate(zip(units, timeline.video, strict=True)):
            if await self._published(unit):
                reused += 1
            else:
                if self._unit_path(unit).exists():
                    repaired[unit.key] = "cache_integrity"
                label = f"Clip {position + 1} of {len(units)}"
                argv = unit_argv(
                    unit, clip, assets[clip.asset], paths[clip.asset], self._part(unit), grade, profile, acceleration
                )
                high_water = 0

                def progress(value: int, step=label, done=position, maximum=unit.frames) -> None:
                    nonlocal high_water
                    high_water = max(high_water, value)
                    report(step, done, steps, high_water, maximum)

                try:
                    await self._encode_unit(unit, argv, progress)
                except RenderError:
                    repaired.setdefault(unit.key, "unit_validation")
                    try:
                        await self._encode_unit(unit, argv, progress)
                    except RenderError as error:
                        raise RenderError(
                            f"QC: clip {clip.index} [{clip.start}, {clip.end}) failed twice. Check the source or encoder: {error}"
                        ) from None
            if reason := repaired.get(unit.key):
                repairs.append(_section(clip, reason))
            report(f"Clip {position + 1} of {len(units)}", position + 1, steps, None, None)
        bridge_record = None
        if generated is not None:
            report("Local transition", len(units), steps, None, None)
            units, bridge_record = await self._bridge(job_id, timeline, units, profile, acceleration, generated, generate)
            if bridge_record["status"] == "fallback":
                fallbacks.append(
                    {
                        "effect": "local transition",
                        "clip": bridge_record.get("choice", {}).get("clip"),
                        "reason": bridge_record["reason"],
                    }
                )

        folder = self.root / job_id
        folder.mkdir(parents=True, exist_ok=True)
        video = folder / f"montage-{profile.name}.mp4"
        facts = await self._assemble(
            timeline,
            units,
            paths,
            video,
            profile,
            lambda value: report("Montage", steps - 1, steps, value, sum(u.frames for u in units)),
        )
        inspection = facts.pop("qc")
        report("Montage", steps, steps, None, None)
        record = folder / "render.json"
        provenance = {
            "renderer": RENDERER,
            "project": prompt["project"],
            "revision": prompt["revision"],
            "timeline": timeline.provenance.key,
            "profile": profile.model_dump(mode="json"),
            "grade": grade.model_dump(mode="json"),
            "transition": transition.model_dump(mode="json"),
            "requested_acceleration": prompt["acceleration"],
            "acceleration": acceleration.model_dump(mode="json"),
            "sources": prompt["sources"],
            "units": {"total": len(units), "reused": reused, "rendered": len(units) - reused, "keys": [u.key for u in units]},
            "effects": [effect.model_dump(mode="json") for effect in timeline.effects if font or not isinstance(effect, Title)],
            "fallbacks": fallbacks,
            "generated_transition": bridge_record,
            "output": facts,
            "qc": {"version": QC_VERSION, "status": "passed", "timebase": TICKS, "repairs": repairs, **inspection},
        }
        partial = folder / "render.part.json"
        partial.write_text(json.dumps(provenance, indent=1, sort_keys=True))
        partial.replace(record)
        log.info("render %s: %s, %d units (%d reused), %s", job_id, video.name, len(units), reused, acceleration.encoder)
        return [video, record]

    async def _bridge(
        self,
        job_id: str,
        timeline: Timeline,
        units: list[Unit],
        profile: Profile,
        acceleration: Acceleration,
        request: bridges.GeneratedTransition,
        generate: GenerateBridge | None,
    ) -> tuple[list[Unit], dict]:
        """Overlay only the chosen span, using the checked transition in two normal-length render units."""
        record = {"status": "fallback", "request": request.model_dump(mode="json")}
        try:
            if generate is None:
                raise bridges.BridgeError("the local generation runtime is not configured")
            cut = bridges.choose(timeline)
            before, after = units[cut.clip - 1 : cut.clip + 1]
            out = timeline.output
            size = bridges.generated_size(out.width, out.height)
            left_frame, right_frame = before.frames - cut.head, cut.tail - 1
            first = await bridges.endpoint(self._unit_path(before), left_frame, size)
            last = await bridges.endpoint(self._unit_path(after), right_frame, size)
            left, right = timeline.video[cut.clip - 1 : cut.clip + 1]
            record.update(
                choice=cut.model_dump(mode="json"),
                endpoints=[
                    {"clip": left.index, "asset": left.asset, "frame": left_frame, "tick": cut.at - cut.head * out.frame},
                    {"clip": right.index, "asset": right.asset, "frame": right_frame, "tick": cut.at + right_frame * out.frame},
                ],
            )
            record["prior_decisions"] = [
                {
                    "clip": clip.index,
                    "range": [clip.source_in, clip.source_out],
                    "selection": clip.why,
                    "reframe": clip.reframe.reason,
                    "unit": unit.key,
                }
                for clip, unit in ((left, before), (right, after))
            ]
            assets = {asset.id: asset.sha256 for asset in timeline.assets}
            video = await generate(job_id, request, size, first, last, assets[left.asset] == assets[right.asset], record)
            if video is not None:
                a = await self._bridge_unit(
                    before, video, record["video"]["sha256"], profile, acceleration, left_frame, 0, cut.head
                )
                b = await self._bridge_unit(
                    after, video, record["video"]["sha256"], profile, acceleration, 0, cut.head, cut.tail
                )
                return [*units[: cut.clip - 1], a, b, *units[cut.clip + 1 :]], record
        except (bridges.BridgeError, RenderError, OSError, asyncio.TimeoutError) as error:
            record.update(status="fallback", reason=str(error) or "the local transition exceeded its time limit")
        return units, record

    async def _bridge_unit(
        self,
        unit: Unit,
        video: Path,
        digest: str,
        profile: Profile,
        acceleration: Acceleration,
        offset: int,
        start: int,
        count: int,
    ) -> Unit:
        """Replace a leading or trailing strip of video only; copy that unit's entire PCM stream unchanged."""
        key = bridges.identity({"base": unit.key, "video": digest, "offset": offset, "start": start, "count": count})
        derived = unit.model_copy(update={"key": key, "spec": {**unit.spec, "bridge": digest}})
        if await self._published(derived):
            return derived
        width, height = unit.spec["size"]
        fps = unit.spec["fps"]
        kept = f"end_frame={offset}" if offset else f"start_frame={count}"
        order = "[source][extra]" if offset else "[extra][source]"
        graph = (
            f"[0:v]trim={kept},setpts=PTS-STARTPTS[source];"
            f"[1:v]trim=start_frame={start}:end_frame={start + count},setpts=PTS-STARTPTS,"
            f"scale={width}:{height}:flags=lanczos,setsar=1,format=yuv420p[extra];"
            f"{order}concat=n=2:v=1:a=0[v]"
        )
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-progress",
            "pipe:1",
            "-nostats",
            "-filter_complex_threads",
            "2",
            "-i",
            str(self._unit_path(unit)),
            "-i",
            str(video),
            "-filter_complex",
            graph,
            "-map",
            "[v]",
            "-map",
            "0:a:0",
            "-r",
            str(fps),
            *_encoder_args(acceleration.encoder, profile, fps),
            "-c:a",
            "copy",
            "-video_track_timescale",
            str(TICKS),
            "-f",
            "mov",
            str(self._part(derived)),
        ]
        await self._encode_unit(derived, cmd, lambda _: None)
        return derived

    async def _sources(self, sources: dict[str, dict[str, Any]], root: Path) -> dict[str, Path]:
        """What FFmpeg reads for each source: the original where the receiver verified it (or a fetched soundtrack where
        Montage fetched it), still of its verified size and never outside its root, or for a HEIF still its decoded
        picture."""
        paths = {}
        for asset_id, source in sources.items():
            base = root if source.get("origin", "portalis") == "portalis" else self.fetched
            path = inside(base, source["path"]) if base else None
            if path is None or not path.is_file() or path.stat().st_size != source["bytes"]:
                raise RenderError(f"{source['name']} is no longer where the receiver verified it")
            try:
                paths[asset_id] = await self.pictures.readable(path, source["sha256"])
            except UndecodablePicture as error:
                raise RenderError(f"{source['name']}: {error}") from None
        return paths

    def _unit_path(self, unit: Unit) -> Path:
        return self.units / f"{unit.key}.mov"

    def _part(self, unit: Unit) -> Path:
        return self.units / f"{unit.key}.part.mov"

    async def _published(self, unit: Unit) -> bool:
        """Verify the bytes against the digest saved after decoding the unit, not just its length."""
        path, record = self._unit_path(unit), self.units / f"{unit.key}.json"
        try:
            saved = json.loads(record.read_text())
            return (saved["frames"], saved["samples"], saved["bytes"]) == (
                unit.frames,
                unit.samples,
                path.stat().st_size,
            ) and saved["sha256"] == await asyncio.to_thread(sha256, path)
        except (OSError, ValueError, KeyError, TypeError):
            return False

    async def _encode_unit(self, unit: Unit, argv: list[str], progress: Callable[[int], None]) -> None:
        part, fps = self._part(unit), unit.spec["fps"]
        try:
            await _ffmpeg(argv, lambda us: progress(min(unit.frames, us * fps // 1_000_000)))
            facts = await _probe(part)
            pictures, sounds = _streams(facts, "video"), _streams(facts, "audio")
            frames = int(pictures[0].get("nb_read_packets", 0)) if pictures else 0
            samples = int(sounds[0].get("duration_ts", 0)) if sounds else 0
            if (frames, samples) != (unit.frames, unit.samples):
                raise RenderError(
                    f"clip {unit.index} came out with {frames} of {unit.frames} frames and {samples} of {unit.samples} samples"
                )
            await _decode(part)
            digest = await asyncio.to_thread(sha256, part)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        path = self._unit_path(unit)
        part.replace(path)
        record = {"frames": frames, "samples": samples, "bytes": path.stat().st_size, "sha256": digest, "spec": unit.spec}
        partial = self.units / f"{unit.key}.part.json"
        partial.write_text(json.dumps(record, sort_keys=True))
        partial.replace(self.units / f"{unit.key}.json")

    async def _assemble(
        self,
        timeline: Timeline,
        units: list[Unit],
        paths: dict[str, Path],
        video: Path,
        profile: Profile,
        progress: Callable[[int], None],
    ) -> dict[str, Any]:
        """Join the units, mix in the soundtrack, encode the sound, check the result, then publish it as `video`. The sound
        is mixed and encoded on its own, then muxed with the copied picture: mixed in the same pass as a picture copy,
        FFmpeg 6.1 ends the sound about 0.1 s early."""
        out, part, sound = timeline.output, video.with_suffix(".part.mp4"), video.with_suffix(".part.m4a")
        frames = sum(unit.frames for unit in units)
        listing = video.with_suffix(".units.txt")
        listing.write_text("".join(f"file '{self._unit_path(unit)}'\n" for unit in units))
        argv = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-progress", "pipe:1", "-nostats"]
        argv += ["-f", "concat", "-safe", "0", "-i", str(listing)]
        total = _samples(frames, out.fps)
        if (music := timeline.soundtrack) is not None:
            length = music.end - music.start
            argv += ["-ss", f"{music.source_in / TICKS:.6f}", "-t", f"{length / TICKS:.6f}", "-i", str(paths[music.asset])]
            chain = [
                f"aresample={SAMPLE_RATE}:first_pts=0",
                "aformat=sample_fmts=s16:channel_layouts=stereo",
                f"volume={music.gain_db}dB",
            ]
            if music.fade_in:
                chain.append(f"afade=t=in:st=0:d={music.fade_in / TICKS:.6f}")
            if music.fade_out:
                chain.append(f"afade=t=out:st={(length - music.fade_out) / TICKS:.6f}:d={music.fade_out / TICKS:.6f}")
            chain += ["apad", f"atrim=end_sample={length * SAMPLE_RATE // TICKS}"]
            if music.start:
                chain.append(f"adelay=delays={music.start * SAMPLE_RATE // TICKS}S:all=1")
            mix = "amix=inputs=2:duration=first:dropout_transition=0:normalize=0"
            graph = f"[1:a:0]{','.join(chain)}[music];[0:a:0][music]{mix},atrim=end_sample={total}[a]"
        else:
            graph = f"[0:a:0]atrim=end_sample={total}[a]"
        argv += ["-filter_complex", graph, "-map", "[a]", "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", str(SAMPLE_RATE)]
        mux = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing), "-i", str(sound)]
        mux += ["-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart"]
        mux += ["-video_track_timescale", str(TICKS), "-f", "mp4", str(part)]
        try:
            await _ffmpeg([*argv, "-f", "mp4", str(sound)], lambda us: progress(min(frames, us * out.fps // 1_000_000)))
            await _ffmpeg(mux)
            try:
                probed = await _probe(part)
                facts = self._checked(probed, profile.size(out), frames, frames / out.fps)
            except RenderError as error:
                raise _qc_error("container", 0, frames * out.frame, str(error)) from None
            facts["qc"] = await _inspect_export(part, timeline, probed)
            facts["sha256"] = await asyncio.to_thread(sha256, part)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        finally:
            listing.unlink(missing_ok=True)
            sound.unlink(missing_ok=True)
        part.replace(video)
        return {**facts, "path": video.name, "bytes": video.stat().st_size}

    @staticmethod
    def _checked(facts: dict[str, Any], size: tuple[int, int], frames: int, duration_s: float) -> dict[str, Any]:
        """The montage's measured facts, or why it is not the montage asked for."""
        pictures, sounds = _streams(facts, "video"), _streams(facts, "audio")
        if len(pictures) != 1 or len(sounds) != 1:
            raise RenderError(f"the montage has {len(pictures)} picture and {len(sounds)} sound streams, not one of each")
        picture, sound = pictures[0], sounds[0]
        measured = {
            "codec": picture.get("codec_name"),
            "width": picture.get("width"),
            "height": picture.get("height"),
            "frames": int(picture.get("nb_read_packets", 0)),
            "frame_rate": picture.get("avg_frame_rate"),
            "pixel_format": picture.get("pix_fmt"),
            "duration_s": round(float(facts.get("format", {}).get("duration", 0)), 4),
            "audio": {
                "codec": sound.get("codec_name"),
                "sample_rate": int(sound.get("sample_rate", 0)),
                "channels": sound.get("channels"),
                "duration_s": round(float(sound.get("duration", 0)), 4),
            },
        }
        wanted = {"codec": "h264", "width": size[0], "height": size[1], "frames": frames}
        if wrong := [f"{name} {measured[name]} (not {value})" for name, value in wanted.items() if measured[name] != value]:
            raise RenderError(f"the montage came out with {', '.join(wrong)}")
        if (measured["audio"]["codec"], measured["audio"]["sample_rate"]) != ("aac", SAMPLE_RATE):
            raise RenderError(f"the montage's sound is {measured['audio']['codec']} at {measured['audio']['sample_rate']} Hz")
        for what, seconds in (("montage", measured["duration_s"]), ("sound", measured["audio"]["duration_s"])):
            if abs(seconds - duration_s) > DURATION_TOLERANCE_S:
                raise RenderError(f"the {what} lasts {seconds} s, not {duration_s:.3f} s")
        return measured
