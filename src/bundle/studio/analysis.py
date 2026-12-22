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

"""Media analysis: what a verified original holds, on its own time axis, read only from files derived from it.

A source is known by the SHA-256 of its bytes, so the same file in two projects is analysed once. Each stage writes
one derived file, named by a key over everything that stage depends on (its own version, the configuration it reads,
the tools it runs and the keys of the stages it reads), and a stage whose file is there is not run again. A change
that reaches no stage's inputs (a project's name, a profile, a soundtrack) therefore reuses every file, and a run that
stopped resumes at the first stage without one.

The stages: `identity` (the digest), `probe` (ffprobe: streams, display size after rotation, duration), `proxy` (a
small H.264 file, already turned upright, on the source's own clock), `scenes` (FFmpeg's scdet on the proxy),
`signals` (sampled frames: exposure, clipping, sharpness, residual motion, camera motion and shake), `fingerprints`
(tiny colour thumbnails of the proxy, sampled, to tell whether two ranges show the same picture), `attention` (where
detail and motion gather in each sampled frame, and how surely: what a reframe keeps in view), `audio` (the
original's sound: loudness, peaks, spectral centroid), `keyframes` (one still per scene) and `semantics` (each
keyframe described, and that description embedded, by a local model through ComfyUI). Every time is in seconds from
the start of the source as a player presents it; `probe.start_s` maps it back to the container's timestamps. Nothing
here writes to the original: FFmpeg only reads it, and every output lands under the analysis root.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import math
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np

from bundle.core import logger
from bundle.core.data import Data, Field

from .assets import sha256
from .jobs import now
from .media import PICTURE_VERSION, Pictures, UndecodablePicture

log = logger.get_logger(__name__)

MANIFEST_VERSION = 1
# Bumped when what a stage derives changes, so its older files are not reused.
STAGE_VERSIONS = {
    "probe": 2,
    "proxy": 2,
    "scenes": 1,
    "signals": 3,
    "fingerprints": 2,
    "attention": 2,
    "audio": 2,
    "keyframes": 1,
    "semantics": 1,
}
SAMPLE_EDGE = 320  # sampled frames' longest side, in pixels
KEYFRAME_EDGE = 640
FINGERPRINT_SIZE = (16, 9)  # a fingerprint's width and height, in pixels (RGB); portrait pictures are squeezed too
DARK, BRIGHT = 16, 235  # luma at or below / at or above: crushed shadows, clipped highlights
SHAKE_FULL = 0.02  # camera jitter, as a fraction of the frame per sample, at which stability reaches 0
MIN_PEAK = 0.1  # phase correlation below this finds no camera move: flat frames, flashing light, a new picture
EVEN_SPREAD = math.sqrt(1 / 12)  # the spread of mass laid evenly across a frame, as a fraction of its width
MOTION_FLOOR = 0.5  # mean luma change (0-255) under which a frame's change is noise, not motion
PROBE_TIMEOUT_S = 60.0
Kind = Literal["video", "image", "audio", "file"]
Report = Callable[[str, int | None, int | None], None]


class AnalysisError(Exception):
    """A stage could not read the source; the message says which and why."""


class DescriberUnavailable(Exception):
    """The local model that describes keyframes cannot run here now; the message says why."""


# Configuration


class AnalysisConfig(Data):
    """How sources are analysed. Each stage's key covers only the fields it reads."""

    proxy_edge: int = Field(default=640, ge=64, le=1920)  # the proxy's longest side
    proxy_max_fps: float = Field(default=30.0, gt=0, le=120)
    sample_fps: float = Field(default=4.0, gt=0, le=30)  # frames per second sampled for the picture's signals
    fingerprint_fps: float = Field(default=2.0, gt=0, le=30)
    scene_threshold: float = Field(default=10.0, gt=0, le=100)  # scdet's score, in percent, at which a cut is called
    min_scene_s: float = Field(default=0.5, ge=0)  # a cut closer than this to the previous one is not a new scene
    audio_rate: int = Field(default=16000, ge=8000, le=48000)
    audio_window_s: float = Field(default=0.5, gt=0, le=10)
    silence_db: float = -50.0  # a window this quiet (RMS, dBFS) or quieter is silent
    describe: bool = True
    describer_model: str = "qwen3vl_8b_int8_convrot.safetensors"  # ComfyUI text encoder with a vision tower
    describer_type: str = "qwen_image"  # its CLIPLoader type
    describer_prompt: str = (
        "Describe this video frame in one or two plain sentences: who or what is in it, what they are doing, "
        "the setting, the light and the mood."
    )
    describer_tokens: int = Field(default=96, ge=8, le=1024)
    max_described: int = Field(default=48, ge=0)  # scenes beyond this many are not described
    threads: int = Field(default=4, ge=1, le=64)  # FFmpeg threads per process
    timeout_factor: float = Field(default=4.0, gt=0)  # a decode may take this many times the source's duration...
    timeout_floor_s: float = Field(default=120.0, gt=0)  # ...and never less than this


def _key(*parts: Any) -> str:
    text = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# What the manifest records


class PictureSeconds(Data):
    """The selected picture stream on the container-relative source clock."""

    start: float
    end: float


class VideoStream(Data):
    codec: str | None = None
    coded_width: int | None = None
    coded_height: int | None = None
    rotation: int = 0  # degrees the player turns the picture (the display matrix), 0/90/180/270
    width: int | None = None  # as displayed
    height: int | None = None
    fps: float | None = None
    frames: int | None = None
    bounds: PictureSeconds | None = None


class AudioStream(Data):
    codec: str | None = None
    channels: int | None = None
    sample_rate: int | None = None


class Probe(Data):
    kind: Kind = "file"
    format: str | None = None
    duration_s: float | None = None
    start_s: float = 0.0  # the container's first presentation time: source time t is container time t + start_s
    video: VideoStream | None = None
    audio: AudioStream | None = None

    @property
    def orientation(self) -> Literal["portrait", "landscape", "square"] | None:
        if not self.video or not self.video.width or not self.video.height:
            return None
        if self.video.width == self.video.height:
            return "square"
        return "portrait" if self.video.height > self.video.width else "landscape"


class Sample(Data):
    """One sampled frame of the picture, at `t` seconds of source time."""

    t: float
    luma: float  # mean luma, 0-255
    dark: float  # fraction of pixels at or below DARK
    bright: float  # fraction at or above BRIGHT
    sharpness: float  # variance of the Laplacian over the sampled frame
    motion: float | None = None  # mean absolute luma change since the previous sample, after following the camera
    pan: tuple[float, float] | None = None  # the camera's move since the previous sample, as fractions of the frame;
    # None when no single move explains the change (see MIN_PEAK)


class Signals(Data):
    width: int
    height: int
    fps: float
    samples: list[Sample]


class Fingerprints(Data):
    """Frame `i` of the .npy `file` (uint8, frames x height x width x RGB) is the proxy at `i / fps` s of source time."""

    file: str  # relative to the source's analysis folder
    fps: float
    count: int


class Glance(Data):
    """Where one sampled frame's attention is: the centre of the detail and motion that stand out from the rest of
    the picture, as fractions of its width and height (0 the left or top edge), and how gathered it is."""

    t: float
    x: float
    y: float
    spread: float  # the weighted spread of that mass across the width, as a fraction of it (0.29 is even everywhere)
    confidence: float  # 1 gathered on one spot, 0 nothing stands out (a flat, uniform or noisy picture)


class Attention(Data):
    fps: float
    samples: list[Glance]


class AudioWindow(Data):
    t: float
    end_s: float | None = None  # absent in manifests made before audio respected scene edges
    rms_db: float
    peak_db: float
    centroid_hz: float | None = None  # None for a silent window


class AudioSignals(Data):
    rate: int
    window_s: float
    windows: list[AudioWindow]
    silent: bool  # every window at or below the silence level
    rms_db: float | None = None  # over the whole source; None when it is digital silence


class SceneMetrics(Data):
    exposure: float | None = None  # mean luma, 0-1
    dark: float | None = None
    bright: float | None = None
    sharpness: float | None = None
    motion: float | None = None
    camera: float | None = None  # mean camera move per sample, fraction of the frame
    shake: float | None = None  # RMS change of that move between samples
    stability: float | None = None  # 1 still, 0 at SHAKE_FULL shake or more
    audio_rms_db: float | None = None
    audio_peak_db: float | None = None
    silent: bool | None = None


class Scene(Data):
    index: int
    start_s: float
    end_s: float | None  # None: a still, which has no duration
    keyframe_s: float | None = None
    cut_score: float | None = None  # scdet's score for the cut that starts this scene; None for the first
    metrics: SceneMetrics = Field(default_factory=SceneMetrics)
    keyframe: str | None = None  # the still's file, relative to the source's analysis folder
    description: str | None = None
    embedding: int | None = None  # its row in the embeddings file


class Semantics(Data):
    """Which model described the keyframes, and how."""

    model: str
    model_sha256: str | None = None  # the model catalog's digest for the file
    model_state: str | None = None  # what Studio's inventory found on disk: verified, unverified, mismatch, ...
    runtime: str  # e.g. "ComfyUI 0.49.3"
    loader_type: str
    prompt: str
    max_tokens: int
    sampling: str = "greedy"
    descriptions: list[str | None]
    embeddings: str | None = None  # .npy file, float32, one L2-normalized row per keyframe described, in scene order
    embedding_dims: int | None = None
    embedding_method: str | None = None
    failures: list[str] = Field(default_factory=list)


class Unavailable(Data):
    field: str
    reason: str


class StageRecord(Data):
    key: str
    file: str | None = None  # relative to the source's analysis folder
    computed_at: datetime | None = None


class SourceRef(Data):
    sha256: str
    bytes: int
    name: str


class Manifest(Data):
    """One source's analysis, versioned; every time is in seconds of source time."""

    version: int = MANIFEST_VERSION
    source: SourceRef
    tools: dict[str, str]
    config: AnalysisConfig
    probe: Probe
    orientation: str | None = None
    proxy: str | None = None  # relative to the source's analysis folder
    scenes: list[Scene] = Field(default_factory=list)
    signals: Signals | None = None
    fingerprints: Fingerprints | None = None
    attention: Attention | None = None
    audio: AudioSignals | None = None
    semantics: Semantics | None = None
    stages: dict[str, StageRecord] = Field(default_factory=dict)
    unavailable: list[Unavailable] = Field(default_factory=list)


class Description(Data):
    text: str
    embedding: list[float] | None = None
    embedding_method: str | None = None


class Describer(Protocol):
    """A local model that describes a keyframe; `identity` raises DescriberUnavailable when it cannot run now."""

    async def identity(self, config: AnalysisConfig) -> dict[str, str | None]: ...
    async def describe(self, keyframe: Path, config: AnalysisConfig) -> Description: ...


# Running the tools


def _lower_priority() -> None:  # pragma: no cover - runs in the child
    os.nice(10)


async def run_tool(argv: list[str], timeout_s: float) -> tuple[bytes, bytes]:
    """`argv`'s output and errors; AnalysisError when it is missing, fails or overruns (it is then killed). The
    tool runs at a lower CPU priority, so an analysis never starves Studio or ComfyUI."""
    extra = {"preexec_fn": _lower_priority} if hasattr(os, "nice") else {}
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **extra
        )
    except OSError as error:
        raise AnalysisError(f"{argv[0]} could not run: {error}") from None
    try:
        output, errors = await asyncio.wait_for(process.communicate(), timeout_s)
    except BaseException as error:
        if process.returncode is None:
            process.kill()
        await asyncio.shield(process.wait())
        if isinstance(error, asyncio.TimeoutError):
            raise AnalysisError(f"{argv[0]} took longer than {timeout_s:.0f} s") from None
        raise
    if process.returncode != 0:
        detail = errors.decode(errors="replace").strip().splitlines()[-1:] or ["no message"]
        raise AnalysisError(f"{argv[0]} failed: {detail[0][:300]}")
    return output, errors


async def _frames(
    argv: list[str], size: int, timeout_s: float, each: Callable[[np.ndarray], None], shape: tuple[int, int]
) -> None:
    """Stream raw gray frames of `size` bytes from `argv`, one call of `each` per frame, never holding more than one."""
    extra = {"preexec_fn": _lower_priority} if hasattr(os, "nice") else {}
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, **extra
        )
    except OSError as error:
        raise AnalysisError(f"{argv[0]} could not run: {error}") from None

    async def read() -> None:
        while True:
            try:
                chunk = await process.stdout.readexactly(size)
            except asyncio.IncompleteReadError:
                return
            each(np.frombuffer(chunk, dtype=np.uint8).reshape(shape))

    try:
        await asyncio.wait_for(read(), timeout_s)
        await asyncio.wait_for(process.wait(), timeout_s)
    except BaseException as error:
        if process.returncode is None:
            process.kill()
        await asyncio.shield(process.wait())
        if isinstance(error, asyncio.TimeoutError):
            raise AnalysisError(f"{argv[0]} took longer than {timeout_s:.0f} s") from None
        raise
    if process.returncode != 0:
        raise AnalysisError(f"{argv[0]} failed to decode the proxy")


async def tool_versions() -> dict[str, str]:
    """The versions every stage key covers: FFmpeg's (its first line, as `-version` prints it) and NumPy's."""
    versions = {"numpy": np.__version__, "analysis": str(MANIFEST_VERSION)}
    for tool in ("ffmpeg", "ffprobe"):
        try:
            output, _ = await run_tool([tool, "-hide_banner", "-version"], 15)
            versions[tool] = output.decode(errors="replace").splitlines()[0].strip()
        except AnalysisError:
            versions[tool] = "missing"
    return versions


# Pure readers of what the tools print


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _rate(text: Any) -> float | None:
    if not isinstance(text, str) or "/" not in text:
        return _number(text)
    top, bottom = (_number(part) for part in text.split("/", 1))
    return top / bottom if top and bottom else None


def _rotation(stream: dict[str, Any]) -> int:
    for side in stream.get("side_data_list") or ():
        if isinstance(side, dict) and isinstance(side.get("rotation"), (int, float)):
            return round(side["rotation"]) % 360
    return int(_number(stream.get("tags", {}).get("rotate")) or 0) % 360


def probe_key(ffprobe_version: str) -> str:
    return _key("probe", STAGE_VERSIONS["probe"], ffprobe_version)


def _picture_bounds(stream: dict[str, Any], origin: float) -> PictureSeconds | None:
    # Prefer the demuxer's integer timestamps. ffprobe prints the corresponding seconds to only six places.
    try:
        scale = Fraction(stream["time_base"])
        start = int(stream["start_pts"]) * scale
        duration = int(stream["duration_ts"]) * scale
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        start_s, duration_s = _number(stream.get("start_time")), _number(stream.get("duration"))
        if start_s is None or duration_s is None:
            return None
        start, duration = Fraction(str(start_s)), Fraction(str(duration_s))
    start -= Fraction(str(origin))
    end = start + duration
    if duration <= 0 or end <= 0:
        return None
    return PictureSeconds(start=float(max(start, 0)), end=float(end))


def read_probe(probe: dict[str, Any]) -> Probe:
    """ffprobe's JSON answer as a Probe: the first picture stream that is not cover art, the first sound stream."""
    fmt = probe.get("format") if isinstance(probe.get("format"), dict) else {}
    streams = [stream for stream in probe.get("streams") or () if isinstance(stream, dict)]
    picture = next(
        (s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None
    )
    sound = next((s for s in streams if s.get("codec_type") == "audio"), None)
    format_name = str(fmt.get("format_name", ""))
    still = format_name.endswith("_pipe") or format_name in ("image2", "gif")
    video = audio = None
    origin = _number(fmt.get("start_time")) or 0.0
    if picture is not None:
        coded = [picture.get(side) if isinstance(picture.get(side), int) else None for side in ("width", "height")]
        rotation = _rotation(picture)
        shown = coded[::-1] if rotation in (90, 270) else coded
        frames = picture.get("nb_frames")
        video = VideoStream(
            codec=picture.get("codec_name"),
            coded_width=coded[0],
            coded_height=coded[1],
            rotation=rotation,
            width=shown[0],
            height=shown[1],
            fps=None if still else _rate(picture.get("avg_frame_rate")) or _rate(picture.get("r_frame_rate")),
            frames=int(frames) if isinstance(frames, str) and frames.isdigit() else None,
            bounds=None if still else _picture_bounds(picture, origin),
        )
    if sound is not None:
        rate = sound.get("sample_rate")
        audio = AudioStream(
            codec=sound.get("codec_name"),
            channels=sound.get("channels") if isinstance(sound.get("channels"), int) else None,
            sample_rate=int(rate) if isinstance(rate, str) and rate.isdigit() else None,
        )
    kind: Kind = "image" if video and still else "video" if video else "audio" if audio else "file"
    return Probe(
        kind=kind,
        format=format_name or None,
        duration_s=None if kind == "image" else _number(fmt.get("duration")),
        start_s=origin,
        video=video,
        audio=audio,
    )


def read_cuts(log_text: str) -> list[tuple[float, float]]:
    """The cuts scdet logged, as (time, score), in order."""
    cuts = []
    for line in log_text.splitlines():
        if "lavfi.scd.score:" in line and "lavfi.scd.time:" in line:
            score = _number(line.split("lavfi.scd.score:", 1)[1].split(",", 1)[0])
            time = _number(line.split("lavfi.scd.time:", 1)[1].strip().split()[0])
            if score is not None and time is not None:
                cuts.append((time, score))
    return cuts


def scene_ranges(
    cuts: list[tuple[float, float]], duration: float, min_scene_s: float, *, start_s: float = 0.0
) -> list[tuple[float, float, float | None]]:
    """Scenes as (start, end, score of the cut that opens it): a cut within `min_scene_s` of the previous scene's
    start, or of the end, does not open a new scene."""
    scenes: list[tuple[float, float, float | None]] = []
    start, score = start_s, None
    for time, cut_score in sorted(cuts):
        if time - start < min_scene_s or duration - time < min_scene_s:
            continue
        scenes.append((start, time, score))
        start, score = time, cut_score
    scenes.append((start, duration, score))
    return scenes


# Picture and sound measurements


def _phase_shift(previous: np.ndarray, current: np.ndarray, window: np.ndarray) -> tuple[int, int, float]:
    """The (dy, dx) whole-pixel move that best maps `previous` onto `current`, by phase correlation, and the height
    of the correlation peak: near 1 when the whole picture moved together, near 0 when no move explains it."""
    a = np.fft.rfft2((previous - previous.mean()) * window)
    b = np.fft.rfft2((current - current.mean()) * window)
    cross = b * np.conj(a)
    cross /= np.abs(cross) + 1e-9
    surface = np.fft.irfft2(cross, s=previous.shape)
    index = int(np.argmax(surface))
    dy, dx = np.unravel_index(index, surface.shape)
    height, width = previous.shape
    return (dy - height if dy > height // 2 else dy), (dx - width if dx > width // 2 else dx), float(surface.flat[index])


def _residual(previous: np.ndarray, current: np.ndarray, dy: int, dx: int) -> float:
    """Mean absolute change between the frames over the area both show once the camera's move is undone."""
    height, width = current.shape
    if abs(dy) >= height // 2 or abs(dx) >= width // 2:
        return float(np.abs(current - previous).mean())
    a = previous[max(0, -dy) : height - max(0, dy), max(0, -dx) : width - max(0, dx)]
    b = current[max(0, dy) : height - max(0, -dy), max(0, dx) : width - max(0, -dx)]
    return float(np.abs(b - a).mean())


class FrameMeter:
    """Measures each sampled frame as it arrives, keeping only the previous one."""

    def __init__(self, shape: tuple[int, int], fps: float) -> None:
        self.shape, self.fps = shape, fps
        self.samples: list[Sample] = []
        self._previous: np.ndarray | None = None
        self._window = np.outer(np.hanning(shape[0]), np.hanning(shape[1]))

    def __call__(self, raw: np.ndarray) -> None:
        frame = raw.astype(np.float32)
        lap = 4 * frame[1:-1, 1:-1] - frame[:-2, 1:-1] - frame[2:, 1:-1] - frame[1:-1, :-2] - frame[1:-1, 2:]
        motion = pan = None
        if self._previous is not None:
            dy, dx, peak = _phase_shift(self._previous, frame, self._window)
            if peak < MIN_PEAK:  # no move explains the change: the camera's move is unknown, not still
                dy = dx = 0
            else:
                pan = (round(dx / self.shape[1], 5), round(dy / self.shape[0], 5))
            motion = round(_residual(self._previous, frame, dy, dx), 4)
        self.samples.append(
            Sample(
                t=round(len(self.samples) / self.fps, 4),
                luma=round(float(frame.mean()), 3),
                dark=round(float((raw <= DARK).mean()), 5),
                bright=round(float((raw >= BRIGHT).mean()), 5),
                sharpness=round(float(lap.var()), 3),
                motion=motion,
                pan=pan,
            )
        )
        self._previous = frame


def _gathered(profile: np.ndarray) -> tuple[float, float, float]:
    """Where the part of a column (or row) profile that stands out above its median lies: its centre and spread, as
    fractions of the frame, and its share of the whole profile. An even profile has nothing standing out."""
    excess = np.clip(profile - np.median(profile), 0, None)
    total, whole = float(excess.sum()), float(profile.sum())
    if whole <= 1e-9 or total <= 1e-6 * whole:
        return 0.5, EVEN_SPREAD, 0.0
    positions = (np.arange(len(profile)) + 0.5) / len(profile)
    centre = float((excess * positions).sum() / total)
    return centre, math.sqrt(float((excess * (positions - centre) ** 2).sum() / total)), total / whole


def glance(frame: np.ndarray, previous: np.ndarray | None, t: float) -> Glance:
    """Where a frame's attention is: its detail (gradient magnitude) and, with a previous frame that changed enough,
    its change since then (weighted more: what moves draws the eye), each as a share of its own total. Confidence is
    high only when much of that mass stands out from the median column, gathered on one spot; a flat, evenly textured
    or noisy frame, or a camera move that changes everything, scores near 0."""
    detail = np.abs(np.diff(frame, axis=1))[:-1, :] + np.abs(np.diff(frame, axis=0))[:, :-1]
    mass = detail / max(float(detail.sum()), 1e-9)
    if previous is not None and float(np.abs(frame - previous).mean()) >= MOTION_FLOOR:
        change = np.abs(frame - previous)[:-1, :-1]
        mass = 0.35 * mass + 0.65 * change / float(change.sum())
    x, spread, share = _gathered(mass.sum(axis=0))
    y, _, _ = _gathered(mass.sum(axis=1))
    confidence = max(0.0, 1 - spread / EVEN_SPREAD) * min(1.0, 2 * share)
    return Glance(t=round(t, 4), x=round(x, 4), y=round(y, 4), spread=round(spread, 4), confidence=round(confidence, 4))


def _db(value: float) -> float:
    return round(20 * math.log10(value), 2) if value > 1e-10 else -200.0


def audio_windows(pcm: np.ndarray, rate: int, window_s: float, silence_db: float, scene_edges: list[float]) -> AudioSignals:
    """Measure source-aligned mono PCM without letting a window straddle a shot boundary."""
    size = max(1, round(rate * window_s))
    edges = sorted({0, len(pcm), *(min(len(pcm), round(t * rate)) for t in scene_edges)})
    spans = (
        (start, min(start + size, stop)) for first, stop in itertools.pairwise(edges) for start in range(first, stop, size)
    )
    windows = []
    total_energy = 0.0
    for start, stop in spans:
        chunk = pcm[start:stop]
        energy = float(np.square(chunk, dtype=np.float64).sum())
        total_energy += energy
        rms = math.sqrt(energy / len(chunk))
        peak = float(np.max(np.abs(chunk)))
        centroid = None
        if _db(rms) > silence_db:
            spectrum = np.abs(np.fft.rfft(chunk * np.hanning(len(chunk))))
            frequencies = np.fft.rfftfreq(len(chunk), 1 / rate)
            centroid = round(float((spectrum * frequencies).sum() / (spectrum.sum() + 1e-12)), 1)
        windows.append(AudioWindow(t=start / rate, end_s=stop / rate, rms_db=_db(rms), peak_db=_db(peak), centroid_hz=centroid))
    overall = math.sqrt(total_energy / len(pcm)) if len(pcm) else 0.0
    return AudioSignals(
        rate=rate,
        window_s=window_s,
        windows=windows,
        silent=all(window.rms_db <= silence_db for window in windows),
        rms_db=_db(overall) if overall > 1e-10 else None,
    )


def _mean(values: list[float]) -> float | None:
    return round(float(np.mean(values)), 5) if values else None


def scene_metrics(
    start: float, end: float | None, signals: Signals | None, audio: AudioSignals | None, silence_db: float
) -> SceneMetrics:
    """Each measurement averaged over the samples and windows that fall inside [start, end)."""
    metrics: dict[str, Any] = {}
    if signals is not None:
        inside = [s for s in signals.samples if end is None or start <= s.t < end] or signals.samples[:1]
        # A sample's change is since the previous sample: the first one after the cut measures the cut itself.
        within = [s for s in inside if s.motion is not None and s.t - 1 / signals.fps >= start - 1e-6]
        moves = [s.pan for s in within if s.pan is not None]
        jerks = [math.dist(a, b) for a, b in itertools.pairwise(moves)]
        shake = round(math.sqrt(sum(j * j for j in jerks) / len(jerks)), 5) if jerks else None
        metrics.update(
            exposure=round(_mean([s.luma for s in inside]) / 255, 4) if inside else None,
            dark=_mean([s.dark for s in inside]),
            bright=_mean([s.bright for s in inside]),
            sharpness=_mean([s.sharpness for s in inside]),
            motion=_mean([s.motion for s in within]),
            camera=_mean([math.hypot(*m) for m in moves]),
            shake=shake,
            stability=None if shake is None else round(max(0.0, 1 - shake / SHAKE_FULL), 4),
        )
    if audio is not None:
        # The audio stage splits at these same boundaries, snapped to the nearest sample.
        lo = round(start * audio.rate) / audio.rate
        hi = round(end * audio.rate) / audio.rate if end is not None else math.inf
        inside_audio = [w for w in audio.windows if lo <= w.t < hi and w.end_s is not None]
        if inside_audio:
            weights = [round((w.end_s - w.t) * audio.rate) for w in inside_audio]
            energy = sum(n * 10 ** (w.rms_db / 10) for w, n in zip(inside_audio, weights, strict=True))
            metrics.update(
                audio_rms_db=round(10 * math.log10(energy / sum(weights)), 2),
                audio_peak_db=max(w.peak_db for w in inside_audio),
                silent=all(w.rms_db <= silence_db for w in inside_audio),
            )
    return SceneMetrics(**metrics)


# The analysis of one source


def identify(source: Path, identities: Path) -> str:
    """The SHA-256 of `source`'s bytes, cached in the `identities` file by where the file is and how it looks on disk
    (size, mtime, inode): a file that was touched is read again."""
    stat = source.stat()
    mark = f"{source.resolve()}|{stat.st_size}|{stat.st_mtime_ns}|{stat.st_ino}"
    known = {}
    if identities.is_file():
        try:
            known = json.loads(identities.read_text())
        except ValueError:
            known = {}
    if mark in known:
        return known[mark]
    digest = sha256(source)
    known[mark] = digest
    identities.parent.mkdir(parents=True, exist_ok=True)
    partial = identities.with_name(f"identities.{uuid.uuid4().hex[:8]}.part")
    partial.write_text(json.dumps(known, sort_keys=True))
    partial.replace(identities)
    return digest


class Stages:
    """One source's analysis folder: each stage's file, written whole (via rename), and found again by its key."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)

    def path(self, stage: str, key: str, suffix: str = ".json") -> Path:
        return self.folder / f"{stage}-{key}{suffix}"

    def load(self, stage: str, key: str, model: type[Data]) -> Data | None:
        path = self.path(stage, key)
        if not path.is_file():
            return None
        try:
            return model.model_validate_json(path.read_text())
        except ValueError:
            log.warning("discarding an unreadable %s file: %s", stage, path.name)
            path.unlink(missing_ok=True)
            return None

    def save(self, stage: str, key: str, value: Data) -> Path:
        path = self.path(stage, key)
        partial = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.part")
        partial.write_text(value.model_dump_json())
        partial.replace(path)
        return path


class Analyzer:
    """Runs the stages of one source at a time, under `root/<sha256>/`, reading the original only through FFmpeg."""

    def __init__(
        self,
        root: Path,
        describer: Describer | None = None,
        config: AnalysisConfig | None = None,
        pictures: Pictures | None = None,
    ) -> None:
        self.root, self.describer = root, describer
        self.config = config or AnalysisConfig()
        self.pictures = pictures or Pictures(root.parent / "pictures")  # HEIF stills, decoded for FFmpeg
        self._identities = root / "identities.json"

    def folder(self, digest: str) -> Path:
        return self.root / digest

    def identify(self, source: Path) -> str:
        return identify(source, self._identities)

    def _timeout(self, probe: Probe | None) -> float:
        duration = probe.duration_s if probe and probe.duration_s else 0.0
        return max(self.config.timeout_floor_s, duration * self.config.timeout_factor)

    async def analyze(self, source: Path, name: str, report: Report | None = None) -> tuple[Manifest, Path]:
        """Analyse `source` (published as `name`) and write its manifest; reuse every stage file already there."""
        try:
            return await self._analyze(source, name, report or (lambda stage, value, maximum: None))
        except AnalysisError as error:  # the tools name the file by its path on this host; the owner knows its name
            raise AnalysisError(str(error).replace(str(source), name)) from None

    async def _analyze(self, source: Path, name: str, report: Report) -> tuple[Manifest, Path]:
        config = self.config
        report("identity", None, None)
        digest = await asyncio.to_thread(self.identify, source)
        size = source.stat().st_size
        stages = Stages(self.folder(digest))
        remove_partials(stages.folder)  # one analysis runs at a time: what a stopped run half-wrote is garbage
        tools = await tool_versions()
        if tools["ffmpeg"] == "missing" or tools["ffprobe"] == "missing":
            raise AnalysisError("FFmpeg is not installed on this host")
        records: dict[str, StageRecord] = {}
        unavailable: list[Unavailable] = []

        async def stage(name_: str, key: str, model: type[Data], compute: Callable[[], Awaitable[Data]]) -> Data:
            if (found := stages.load(name_, key, model)) is not None:
                records[name_] = StageRecord(
                    key=key, file=stages.path(name_, key).name, computed_at=_mtime(stages.path(name_, key))
                )
                return found
            report(name_, None, None)
            value = await compute()
            path = stages.save(name_, key, value)
            records[name_] = StageRecord(key=key, file=path.name, computed_at=_mtime(path))
            log.info("analysis %s: %s computed", digest[:12], name_)
            return value

        try:  # FFmpeg reads a HEIF still's decoded picture; its digest, sound and identity stay the original's
            picture = await self.pictures.readable(source, digest)
        except UndecodablePicture as error:
            raise AnalysisError(str(error)) from None
        decoded = [_key("picture", PICTURE_VERSION)] if picture != source else []
        probe_stage = _key(probe_key(tools["ffprobe"]), *decoded) if decoded else probe_key(tools["ffprobe"])
        probe: Probe = await stage("probe", probe_stage, Probe, lambda: self._probe(picture))
        manifest = Manifest(
            source=SourceRef(sha256=digest, bytes=size, name=name),
            tools=tools,
            config=config,
            probe=probe,
            orientation=probe.orientation,
        )
        if probe.kind == "file":
            unavailable.append(Unavailable(field="all", reason="FFmpeg found no picture or sound in this file"))
            return self._finish(stages, manifest, records, unavailable)

        proxy_key = scenes = signals = audio = None
        if probe.video is not None:
            proxy_key = _key(
                "proxy", STAGE_VERSIONS["proxy"], tools["ffmpeg"], config.proxy_edge, config.proxy_max_fps, *decoded
            )
            proxy = stages.path("proxy", proxy_key, ".mp4" if probe.kind == "video" else ".jpg")
            if not proxy.is_file():
                report("proxy", None, None)
                await self._proxy(picture, probe, proxy)
            records["proxy"] = StageRecord(key=proxy_key, file=proxy.name, computed_at=_mtime(proxy))
            manifest.proxy = proxy.name

            signals_key = _key(
                "signals", STAGE_VERSIONS["signals"], tools["ffmpeg"], tools["numpy"], proxy_key, config.sample_fps
            )
            signals = await stage("signals", signals_key, Signals, lambda: self._signals(proxy, probe))
            prints_key = _key(
                "fingerprints",
                STAGE_VERSIONS["fingerprints"],
                tools["ffmpeg"],
                tools["numpy"],
                proxy_key,
                config.fingerprint_fps,
            )
            prints = stages.path("fingerprints", prints_key, ".npy")
            if not prints.is_file():
                report("fingerprints", None, None)
                await self._fingerprints(proxy, probe, prints)
            records["fingerprints"] = StageRecord(key=prints_key, file=prints.name, computed_at=_mtime(prints))
            fps = config.fingerprint_fps if probe.kind == "video" else 1.0
            manifest.fingerprints = Fingerprints(file=prints.name, fps=fps, count=len(np.load(prints, mmap_mode="r")))
            attention_key = _key(
                "attention", STAGE_VERSIONS["attention"], tools["ffmpeg"], tools["numpy"], proxy_key, config.sample_fps
            )
            manifest.attention = await stage("attention", attention_key, Attention, lambda: self._attention(proxy, probe))
            if probe.kind == "video":
                scenes_key = _key(
                    "scenes", STAGE_VERSIONS["scenes"], tools["ffmpeg"], proxy_key, config.scene_threshold, config.min_scene_s
                )
                scenes = await stage("scenes", scenes_key, SceneCuts, lambda: self._scenes(proxy, probe))
        else:
            unavailable.append(Unavailable(field="picture", reason="no picture stream"))
        duration = probe.duration_s or (signals.samples[-1].t + 1 / signals.fps if signals else None)
        picture = probe.video.bounds if probe.video else None
        if probe.kind == "video" and picture is None:
            unavailable.append(Unavailable(field="picture.bounds", reason="FFprobe did not report the picture stream bounds"))
        start = picture.start if picture else 0.0
        end = picture.end if picture else duration
        ranges = (
            [(0.0, None, None)]
            if probe.kind == "image" or end is None
            else scene_ranges(scenes.cuts if scenes else [], end, config.min_scene_s, start_s=start)
        )
        if probe.audio is not None and probe.kind != "image":
            scene_edges = [end for _, end, _ in ranges if end is not None]
            audio_key = _key(
                "audio",
                STAGE_VERSIONS["audio"],
                tools["ffmpeg"],
                tools["numpy"],
                config.audio_rate,
                config.audio_window_s,
                config.silence_db,
                scene_edges,
            )
            try:
                audio = await stage("audio", audio_key, AudioSignals, lambda: self._audio(source, probe, scene_edges))
            except AnalysisError as error:  # a picture with unreadable sound is still a picture
                unavailable.append(Unavailable(field="audio", reason=str(error)))
        elif probe.kind != "image":
            unavailable.append(Unavailable(field="audio", reason="no sound stream"))

        manifest.signals, manifest.audio = signals, audio
        manifest.scenes = self._scene_list(probe, ranges, signals, audio)
        if probe.video is not None and manifest.scenes:
            keyframes_key = _key(
                "keyframes", STAGE_VERSIONS["keyframes"], tools["ffmpeg"], proxy_key, [s.keyframe_s for s in manifest.scenes]
            )
            report("keyframes", None, None)
            await self._keyframes(
                stages.path("proxy", proxy_key, ".mp4" if probe.kind == "video" else ".jpg"),
                probe,
                manifest.scenes,
                stages,
                keyframes_key,
            )
            records["keyframes"] = StageRecord(key=keyframes_key)
            await self._semantics(manifest, stages, keyframes_key, records, unavailable, report)
        return self._finish(stages, manifest, records, unavailable)

    def _finish(
        self, stages: Stages, manifest: Manifest, records: dict[str, StageRecord], unavailable: list[Unavailable]
    ) -> tuple[Manifest, Path]:
        manifest.stages, manifest.unavailable = records, unavailable
        key = _key(
            "manifest",
            MANIFEST_VERSION,
            {name: record.key for name, record in records.items()},
            [u.reason for u in unavailable],
        )
        path = stages.path("manifest", key)
        if not path.is_file():
            stages.save("manifest", key, manifest)
        return manifest, path

    # Stages

    async def _probe(self, source: Path) -> Probe:
        """What ffprobe reads of the source; a file it cannot read at all fails the analysis with its words."""
        argv = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(source)]
        output, _ = await run_tool(argv, PROBE_TIMEOUT_S)
        try:
            answer = json.loads(output)
        except ValueError:
            raise AnalysisError("ffprobe answered something that is not JSON") from None
        return read_probe(answer if isinstance(answer, dict) else {})

    def _proxy_size(self, probe: Probe, edge: int) -> tuple[int, int]:
        width, height = probe.video.width or edge, probe.video.height or edge
        scale = min(1.0, edge / max(width, height))
        return max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)

    async def _proxy(self, source: Path, probe: Probe, target: Path) -> None:
        """A small, upright copy of the picture (FFmpeg applies the display rotation) on the source's clock; a still
        becomes a JPEG. Written whole, through a rename."""
        config = self.config
        width, height = self._proxy_size(probe, config.proxy_edge)
        partial = target.with_name(f"{target.stem}.{uuid.uuid4().hex[:8]}.part{target.suffix}")
        base = ["ffmpeg", "-nostdin", "-v", "error", "-threads", str(config.threads), "-i", str(source)]
        scale = f"scale={width}:{height}:flags=area,setsar=1"
        if probe.kind == "image":
            argv = [*base, "-frames:v", "1", "-vf", scale, "-q:v", "3", "-f", "image2", "-y", str(partial)]
        else:
            fps = min(probe.video.fps or config.proxy_max_fps, config.proxy_max_fps)
            argv = [
                *base,
                "-map",
                "0:V:0",
                "-vf",
                f"{scale},fps={fps:.6g},format=yuv420p",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
            ]
            argv += ["-crf", "28", "-g", str(max(1, int(fps))), "-threads", str(config.threads)]
            if probe.audio is not None:
                argv += ["-map", "0:a:0?", "-c:a", "aac", "-ac", "1", "-b:a", "64k"]
            argv += ["-movflags", "+faststart", "-f", "mp4", "-y", str(partial)]
        try:
            await run_tool(argv, self._timeout(probe))
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)

    @staticmethod
    def _video_sampling_filter(probe: Probe, fps: float) -> str:
        # Keep the last partial interval: with round=down alone a short clip can yield zero samples.
        return f"fps={fps:.6g}:round=down:eof_action=pass," if probe.kind == "video" else ""

    async def _signals(self, proxy: Path, probe: Probe) -> Signals:
        config = self.config
        width, height = self._proxy_size(probe, SAMPLE_EDGE)
        fps = config.sample_fps if probe.kind == "video" else 1.0
        meter = FrameMeter((height, width), fps)
        sampled = self._video_sampling_filter(probe, fps)
        vf = f"{sampled}scale={width}:{height}:flags=area,format=gray"
        argv = ["ffmpeg", "-nostdin", "-v", "error", "-threads", str(config.threads), "-i", str(proxy), "-vf", vf]
        argv += ["-f", "rawvideo", "-pix_fmt", "gray", "-"]
        await _frames(argv, width * height, self._timeout(probe), meter, (height, width))
        if not meter.samples:
            raise AnalysisError("FFmpeg decoded no frame of the proxy")
        return Signals(width=width, height=height, fps=fps, samples=meter.samples)

    async def _attention(self, proxy: Path, probe: Probe) -> Attention:
        """Where each sampled frame's attention is (`glance`), on the signals' clock and frames."""
        config = self.config
        width, height = self._proxy_size(probe, SAMPLE_EDGE)
        fps = config.sample_fps if probe.kind == "video" else 1.0
        samples: list[Glance] = []
        previous: list[np.ndarray] = []

        def each(raw: np.ndarray) -> None:
            frame = raw.astype(np.float32)
            samples.append(glance(frame, previous[0] if previous else None, len(samples) / fps))
            previous[:] = [frame]

        sampled = self._video_sampling_filter(probe, fps)
        argv = ["ffmpeg", "-nostdin", "-v", "error", "-threads", str(config.threads), "-i", str(proxy)]
        argv += ["-vf", f"{sampled}scale={width}:{height}:flags=area,format=gray", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
        await _frames(argv, width * height, self._timeout(probe), each, (height, width))
        if not samples:
            raise AnalysisError("FFmpeg decoded no frame of the proxy")
        return Attention(fps=fps, samples=samples)

    async def _fingerprints(self, proxy: Path, probe: Probe, target: Path) -> None:
        """The proxy as RGB thumbnails of FINGERPRINT_SIZE, sampled on the signals' clock; written whole, via rename."""
        config, (width, height) = self.config, FINGERPRINT_SIZE
        frames: list[np.ndarray] = []
        sampled = self._video_sampling_filter(probe, config.fingerprint_fps)
        argv = ["ffmpeg", "-nostdin", "-v", "error", "-threads", str(config.threads), "-i", str(proxy)]
        argv += ["-vf", f"{sampled}scale={width}:{height}:flags=area", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        await _frames(
            argv, width * height * 3, self._timeout(probe), lambda frame: frames.append(frame.copy()), (height, width, 3)
        )
        if not frames:
            raise AnalysisError("FFmpeg decoded no frame of the proxy")
        partial = target.with_name(f"{target.stem}.{uuid.uuid4().hex[:8]}.part.npy")
        np.save(partial, np.stack(frames))
        partial.replace(target)

    async def _scenes(self, proxy: Path, probe: Probe) -> SceneCuts:
        config = self.config
        vf = f"scdet=threshold={config.scene_threshold:g}:sc_pass=1"
        argv = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "info", "-threads", str(config.threads), "-i", str(proxy)]
        argv += ["-map", "0:v:0", "-vf", vf, "-f", "null", "-"]
        _, errors = await run_tool(argv, self._timeout(probe))
        return SceneCuts(cuts=read_cuts(errors.decode(errors="replace")))

    async def _audio(self, source: Path, probe: Probe, scene_edges: list[float]) -> AudioSignals:
        config = self.config
        argv = ["ffmpeg", "-nostdin", "-v", "error", "-threads", str(config.threads), "-i", str(source), "-map", "0:a:0"]
        # FFmpeg shifts the input by the container start. Before writing timestamp-free PCM,
        # fill the delayed start and internal discontinuities with silence on that clock.
        align = f"aresample={config.audio_rate}:async=1:first_pts=0:min_hard_comp=0.002"
        if probe.duration_s and probe.duration_s > 0:
            argv += ["-t", str(probe.duration_s)]
        argv += ["-af", align, "-ac", "1", "-ar", str(config.audio_rate), "-f", "f32le", "-"]
        output, _ = await run_tool(argv, self._timeout(probe))
        pcm = np.frombuffer(output, dtype="<f4")
        return audio_windows(pcm, config.audio_rate, config.audio_window_s, config.silence_db, scene_edges)

    def _scene_list(
        self,
        probe: Probe,
        ranges: list[tuple[float, float | None, float | None]],
        signals: Signals | None,
        audio: AudioSignals | None,
    ) -> list[Scene]:
        silence = self.config.silence_db
        return [
            Scene(
                index=index,
                start_s=round(start, 4),
                end_s=round(end, 4) if end is not None else None,
                keyframe_s=round((start + (end if end is not None else start)) / 2, 4) if probe.video else None,
                cut_score=score,
                metrics=scene_metrics(start, end, signals, audio, silence),
            )
            for index, (start, end, score) in enumerate(ranges)
        ]

    async def _keyframes(self, proxy: Path, probe: Probe, scenes: list[Scene], stages: Stages, key: str) -> None:
        """One JPEG per scene, from the proxy, at the scene's middle."""
        folder = stages.folder / f"keyframes-{key}"
        folder.mkdir(exist_ok=True)
        for scene in scenes:
            target = folder / f"{scene.index:04d}.jpg"
            scene.keyframe = f"{folder.name}/{target.name}"
            if target.is_file():
                continue
            partial = target.with_name(f"{target.stem}.part.jpg")
            seek = ["-ss", f"{scene.keyframe_s:.3f}"] if probe.kind == "video" and scene.keyframe_s else []
            argv = ["ffmpeg", "-nostdin", "-v", "error", *seek, "-i", str(proxy), "-frames:v", "1", "-q:v", "3"]
            try:
                await run_tool([*argv, "-f", "image2", "-y", str(partial)], 60)
                if not partial.is_file() or partial.stat().st_size == 0:  # a seek past the last frame
                    await run_tool(
                        [
                            "ffmpeg",
                            "-nostdin",
                            "-v",
                            "error",
                            "-sseof",
                            "-0.5",
                            "-i",
                            str(proxy),
                            "-frames:v",
                            "1",
                            "-q:v",
                            "3",
                            "-f",
                            "image2",
                            "-y",
                            str(partial),
                        ],
                        60,
                    )
                partial.replace(target)
            except AnalysisError as error:
                log.warning("analysis: no keyframe for scene %d: %s", scene.index, error)
                scene.keyframe = None
            finally:
                partial.unlink(missing_ok=True)

    async def _semantics(
        self,
        manifest: Manifest,
        stages: Stages,
        keyframes_key: str,
        records: dict[str, StageRecord],
        unavailable: list[Unavailable],
        report: Report,
    ) -> None:
        """Describe each keyframe with the local model; reuse a finished description set. A failure leaves the
        descriptions unavailable, with the reason, and is tried again on the next run."""
        config, scenes = self.config, manifest.scenes
        if not config.describe:
            unavailable.append(Unavailable(field="description", reason="descriptions are turned off"))
            return
        if self.describer is None:
            unavailable.append(Unavailable(field="description", reason="no local describer is configured"))
            return
        try:
            identity = await self.describer.identity(config)
        except DescriberUnavailable as error:
            unavailable.append(Unavailable(field="description", reason=str(error)))
            return
        key = _key(
            "semantics",
            STAGE_VERSIONS["semantics"],
            identity,
            config.describer_prompt,
            config.describer_tokens,
            config.max_described,
            keyframes_key,
        )
        semantics = stages.load("semantics", key, Semantics)
        if semantics is None:
            semantics = await self._describe(scenes, stages, identity, key, report)
            if semantics.failures and all(text is None for text in semantics.descriptions):
                unavailable.append(Unavailable(field="description", reason=semantics.failures[0]))
                return
            if not semantics.failures:
                stages.save("semantics", key, semantics)
            log.info("analysis %s: semantics computed", manifest.source.sha256[:12])
        path = stages.path("semantics", key)
        records["semantics"] = StageRecord(key=key, file=path.name if path.is_file() else None, computed_at=_mtime(path))
        row = 0
        for scene, text in zip(scenes, semantics.descriptions, strict=False):
            scene.description = text
            if text is not None and semantics.embeddings:
                scene.embedding, row = row, row + 1
        if semantics.failures:
            unavailable.append(
                Unavailable(field="description", reason=f"{len(semantics.failures)} keyframes failed: {semantics.failures[0]}")
            )
        if len(scenes) > config.max_described:
            unavailable.append(
                Unavailable(field="description", reason=f"only the first {config.max_described} scenes are described")
            )
        manifest.semantics = semantics

    async def _describe(
        self, scenes: list[Scene], stages: Stages, identity: dict[str, str | None], key: str, report: Report
    ) -> Semantics:
        config = self.config
        descriptions: list[str | None] = []
        rows: list[list[float]] = []
        failures: list[str] = []
        method = None
        chosen = {scene.index for scene in scenes if scene.keyframe}
        chosen = set(sorted(chosen)[: config.max_described])
        for scene in scenes:
            if scene.index not in chosen:
                descriptions.append(None)
                continue
            report("semantics", len(failures) + sum(text is not None for text in descriptions), len(chosen))
            try:
                found = await self.describer.describe(stages.folder / scene.keyframe, config)
            except DescriberUnavailable as error:
                failures.append(str(error))
                descriptions.append(None)
                continue
            descriptions.append(found.text)
            if found.embedding is not None:
                rows.append(found.embedding)
                method = found.embedding_method
        embeddings = None
        if rows and len(rows) == sum(text is not None for text in descriptions):
            path = stages.path("embeddings", key, ".npy")
            partial = path.with_name(f"{path.stem}.{uuid.uuid4().hex[:8]}.part.npy")
            np.save(partial, np.asarray(rows, dtype=np.float32))
            partial.replace(path)
            embeddings = path.name
        return Semantics(
            model=config.describer_model,
            model_sha256=identity.get("model_sha256"),
            model_state=identity.get("model_state"),
            runtime=identity.get("runtime") or "unknown",
            loader_type=config.describer_type,
            prompt=config.describer_prompt,
            max_tokens=config.describer_tokens,
            descriptions=descriptions,
            embeddings=embeddings,
            embedding_dims=len(rows[0]) if embeddings else None,
            embedding_method=method if embeddings else None,
            failures=failures,
        )


class SceneCuts(Data):
    cuts: list[tuple[float, float]]  # (time, scdet score)


def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, now().tzinfo)
    except OSError:
        return None


def remove_partials(root: Path) -> int:
    """Drop the half-written files a stopped run left behind; whole stage files stay."""
    count = 0
    if root.is_dir():
        for partial in root.rglob("*.part*"):
            if partial.is_file():
                partial.unlink(missing_ok=True)
                count += 1
    return count
