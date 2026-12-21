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

"""Montage rendering: a saved v2 timeline made into a playable MP4 by FFmpeg, run as a Studio job.

**Units.** Each clip is encoded on its own into a render unit (H.264 and 48 kHz PCM in QuickTime) under `units/`,
named by the SHA-256 of everything that decides its frames and samples: the source's digest, the clip's range, reframe
and sound, the output size, grade, transition, encoder and FFmpeg build. A unit is written as `.part`, and published
with its record only once FFprobe counted exactly its frames and samples; a published unit is reused by every later
render that names it, after an interruption, a cancel or a re-run. An interrupted unit is encoded again from its start:
nothing resumes inside an encode.

**The montage** is the units joined in order (the picture copied, never encoded twice), the clips' own sound mixed with
the soundtrack and encoded AAC. It is written as `.part` in the job's folder and published, with a `render.json` of its
measured facts and every parameter, only once FFprobe confirmed its codec, size, frame count and sound.

**Acceleration** is probed on the installed FFmpeg, once per Studio run: NVENC encoding and CUDA decoding are used only
after a real encode and decode succeeded here; otherwise, or when the request asks for the CPU, libx264 and software
decoding. The probe changes nothing on the machine. Sources are only read, at their verified paths.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import tempfile
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from bundle.core import logger
from bundle.core.data import Data, Field, model_validator

from .assets import inside
from .timeline import TICKS, TIMELINE_VERSION, Asset, Clip, Output, Timeline

log = logger.get_logger(__name__)

RENDERER = "renderer-2"  # 2: the sound is mixed on its own pass (renderer-1 ended it ~0.1 s early)
SAMPLE_RATE = 48000
AUDIO_BITRATE = "192k"
DURATION_TOLERANCE_S = 0.05  # AAC frames round the container's duration up by a few milliseconds
ERROR_LINES = 12

Report = Callable[[str, int, int, int | None, int | None], None]  # label, steps done, steps, frames done, frames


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


async def _output(argv: list[str]) -> str:
    process = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await process.communicate()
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


def plan_units(
    timeline: Timeline, profile: Profile, grade: Grade, transition: Transition, acceleration: Acceleration
) -> list[Unit]:
    assets = {asset.id: asset for asset in timeline.assets}
    out, units = timeline.output, []
    for clip in timeline.video:
        frames = (clip.end - clip.start) // out.frame
        asset = assets[clip.asset]
        spec = {
            "renderer": RENDERER,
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
        }
        key = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        units.append(Unit(key=key, index=clip.index, frames=frames, samples=_samples(frames, out.fps), spec=spec))
    return units


def _ramp(points: list[tuple[float, float]]) -> str:
    """An FFmpeg expression of `t` linear between (seconds, pixels) keyframes, held after the last."""
    expression = f"{points[-1][1]:.3f}"
    for (t0, v0), (t1, v1) in reversed(list(itertools.pairwise(points))):
        expression = f"if(lt(t,{t1:.6f}),{v0:.3f}+({v1 - v0:.3f})*(t-{t0:.6f})/{t1 - t0:.6f},{expression})"
    return expression


def _crop(clip: Clip, asset: Asset) -> str:
    frames = clip.reframe.keyframes
    if len({(crop.w, crop.h) for crop in frames}) > 1:
        raise RenderError(f"clip {clip.index} changes its crop's size; the renderer only pans")
    width, height = asset.width, asset.height
    w, h = round(frames[0].w * width), round(frames[0].h * height)
    x = _ramp([(k.t / TICKS, k.x * width) for k in frames])
    y = _ramp([(k.t / TICKS, k.y * height) for k in frames])
    return f"crop=w={w}:h={h}:x='{x}':y='{y}'"


def unit_argv(
    unit: Unit, clip: Clip, asset: Asset, source: Path, target: Path, grade: Grade, profile: Profile, acceleration: Acceleration
) -> list[str]:
    """FFmpeg's command for one unit: the clip's exact frames, cropped, scaled, graded and faded, with its own sound at
    its gain (or silence), both cut to exact lengths."""
    fps, (width, height) = unit.spec["fps"], unit.spec["size"]
    fade_in, fade_out = unit.spec["fades"]
    length = f"{unit.frames / fps:.6f}"
    argv = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-progress", "pipe:1", "-nostats"]
    if asset.kind == "image":
        argv += ["-loop", "1", "-framerate", str(fps), "-t", length, "-i", str(source)]
        picture = "[0:v:0]"
    else:
        decode = ["-hwaccel", acceleration.decoder] if acceleration.decoder else []
        argv += [*decode, "-ss", f"{clip.source_in / TICKS:.6f}", "-t", length, "-i", str(source)]
        picture = "[0:V:0]"
    sound = clip.audio_gain_db is not None
    if not sound:
        argv += ["-f", "lavfi", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=stereo"]
    chain = [f"fps={fps}", "setpts=PTS-STARTPTS", _crop(clip, asset), f"scale={width}:{height}:flags=lanczos", "setsar=1"]
    chain += [step for step in (grade.filter(),) if step]
    if fade_in:
        chain.append(f"fade=t=in:s=0:n={fade_in}")
    if fade_out:
        chain.append(f"fade=t=out:s={unit.frames - fade_out}:n={fade_out}")
    chain.append("format=yuv420p")
    audio = [f"aresample={SAMPLE_RATE}:first_pts=0", "aformat=sample_fmts=s16:channel_layouts=stereo"]
    if sound:
        audio.append(f"volume={clip.audio_gain_db}dB")
        if fade_in:
            audio.append(f"afade=t=in:st=0:d={fade_in / fps:.6f}")
        if fade_out:
            audio.append(f"afade=t=out:st={(unit.frames - fade_out) / fps:.6f}:d={fade_out / fps:.6f}")
    audio += ["apad", f"atrim=end_sample={unit.samples}"]
    graph = f"{picture}{','.join(chain)}[v];[{0 if sound else 1}:a:0]{','.join(audio)}[a]"
    encode = _encoder_args(acceleration.encoder, profile, fps)
    output = ["-map", "[v]", "-map", "[a]", "-frames:v", str(unit.frames), *encode, "-c:a", "pcm_s16le"]
    return [*argv, "-filter_complex", graph, *output, "-video_track_timescale", str(TICKS), "-f", "mov", str(target)]


def _streams(facts: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [stream for stream in facts.get("streams", []) if stream.get("codec_type") == kind]


class Renderer:
    """Render units and published montages under `root`; FFmpeg does the work, this decides what and checks it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.units = root / "units"
        self._acceleration: Acceleration | None = None
        self._probing = asyncio.Lock()

    async def acceleration(self) -> Acceleration:
        async with self._probing:
            if self._acceleration is None:
                self._acceleration = await probe_acceleration()
                log.info("render acceleration: %s", self._acceleration.model_dump(mode="json"))
            return self._acceleration

    async def render(self, job_id: str, prompt: dict[str, Any], sources: Path, report: Report) -> list[Path]:
        """Render the job's request into `<root>/<job_id>/`: the montage, then its `render.json`."""
        timeline = Timeline.model_validate(prompt["timeline"])
        if timeline.version != TIMELINE_VERSION:
            raise RenderError(f"timeline version {timeline.version} is not renderable: direct it again")
        profile, grade = PROFILES[prompt["profile"]], Grade.model_validate(prompt["grade"])
        transition = Transition.model_validate(prompt["transition"])
        found = await self.acceleration()
        acceleration = (
            found if prompt["acceleration"] == "auto" else Acceleration(ffmpeg=found.ffmpeg, checks={"cpu": "requested"})
        )
        paths = self._sources(prompt["sources"], sources)
        assets = {asset.id: asset for asset in timeline.assets}
        units = plan_units(timeline, profile, grade, transition, acceleration)
        steps, reused = len(units) + 1, 0
        self.units.mkdir(parents=True, exist_ok=True)
        for position, (unit, clip) in enumerate(zip(units, timeline.video, strict=True)):
            if self._published(unit):
                reused += 1
            else:
                label = f"Clip {position + 1} of {len(units)}"
                argv = unit_argv(
                    unit, clip, assets[clip.asset], paths[clip.asset], self._part(unit), grade, profile, acceleration
                )
                await self._encode_unit(
                    unit,
                    argv,
                    lambda value, label=label, done=position, unit=unit: report(label, done, steps, value, unit.frames),
                )
            report(f"Clip {position + 1} of {len(units)}", position + 1, steps, None, None)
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
            "output": facts,
        }
        partial = folder / "render.part.json"
        partial.write_text(json.dumps(provenance, indent=1, sort_keys=True))
        partial.replace(record)
        log.info("render %s: %s, %d units (%d reused), %s", job_id, video.name, len(units), reused, acceleration.encoder)
        return [video, record]

    def _sources(self, sources: dict[str, dict[str, Any]], root: Path) -> dict[str, Path]:
        """Each source where the receiver verified it, still of its verified size; never a path outside the root."""
        paths = {}
        for asset_id, source in sources.items():
            path = inside(root, source["path"])
            if path is None or not path.is_file() or path.stat().st_size != source["bytes"]:
                raise RenderError(f"{source['name']} is no longer where the receiver verified it")
            paths[asset_id] = path
        return paths

    def _unit_path(self, unit: Unit) -> Path:
        return self.units / f"{unit.key}.mov"

    def _part(self, unit: Unit) -> Path:
        return self.units / f"{unit.key}.part.mov"

    def _published(self, unit: Unit) -> bool:
        """Whether the unit is on disk as it was verified: its record names its frames, samples and size."""
        path, record = self._unit_path(unit), self.units / f"{unit.key}.json"
        try:
            saved = json.loads(record.read_text())
            return (saved["frames"], saved["samples"], saved["bytes"]) == (unit.frames, unit.samples, path.stat().st_size)
        except (OSError, ValueError, KeyError):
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
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        path = self._unit_path(unit)
        part.replace(path)
        record = {"frames": frames, "samples": samples, "bytes": path.stat().st_size, "spec": unit.spec}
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
            facts = self._checked(await _probe(part), profile.size(out), frames, frames / out.fps)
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
