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

"""Bounded local LTX-2.3 bridges over a saved edit, with fail-closed output checks."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

from bundle.core.data import Data, Field

from .timeline import Flash, Speed, Timeline, Title, Zoom
from .workflows import parse_api

VERSION = "bridge-2"
WORKFLOW = "video_ltx2_3_bridge"
WORKFLOW_FILE = Path(__file__).with_name(f"{WORKFLOW}.api.json")
FOLDER = "studio-bridges"
FRAMES = 25  # 8n+1; fixed 30 fps (~0.83 s)
FPS = 30
MIN_KEPT = 6
MAX_BYTES = 16 * 1024**2
TIMEOUT_S = 120
CONTINUITY_MAX = 12.0
EXPOSURE_MARGIN = 24.0
CUT_SHARE = 0.4
MAX_STEP = 22.0  # one large discontinuity is a cut even when moving footage dilutes its share
SAME_SCENE = 0.8
IDENTITY_MIN = 0.6


class GeneratedTransition(Data):
    """One short local transition. Guidance zero leaves the in-between frames unguided."""

    seed: int = Field(default=1, ge=0, lt=2**53)
    guidance: float = Field(default=0.5, ge=0.0, le=1.0)


class Choice(Data):
    clip: int  # cut before this clip
    at: int  # output ticks
    head: int  # frames replaced at the end of clip - 1
    tail: int  # frames replaced at the start of clip
    why: str


class Verdict(Data):
    passed: bool
    reason: str
    checks: dict[str, Any] = Field(default_factory=dict)


class BridgeError(Exception):
    """Generation cannot replace the conventional edit."""


def workflow_prompt(request: GeneratedTransition, size: tuple[int, int]) -> tuple[dict, str]:
    """Use only the private, bundled graph; a library upload of the same name is never executed for a render."""
    try:
        prompt = parse_api(json.loads(WORKFLOW_FILE.read_text(encoding="utf-8")))
        workflow_hash = identity(prompt)
        prompt["width"]["inputs"]["value"], prompt["height"]["inputs"]["value"] = size
        prompt["frames"]["inputs"]["value"] = FRAMES
        prompt["fps_value"]["inputs"]["value"] = FPS
        prompt["noise"]["inputs"]["noise_seed"] = request.seed
        prompt["middle"]["inputs"]["strength"] = request.guidance
    except FileNotFoundError:
        raise BridgeError(f"missing local workflow {WORKFLOW}; no model or workflow downloaded") from None
    except (OSError, ValueError, TypeError, KeyError):
        raise BridgeError(f"local endpoint workflow {WORKFLOW} could not be read") from None
    return prompt, workflow_hash


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def identity(material: dict) -> str:
    return digest(json.dumps(material, sort_keys=True).encode())


def generated_size(width: int, height: int) -> tuple[int, int]:
    """Fit one of the tested axes, rounded to the model's 32 px grid; do not generate arbitrary resolutions."""
    scale = min(672 / max(width, height), (384 * 672 / (width * height)) ** 0.5)
    return tuple(max(64, round(side * scale / 32) * 32) for side in (width, height))


def choose(timeline: Timeline) -> Choice:
    """Prefer unrelated video shots with room and without effects at the seam. Never move a cut or its sound."""
    out, clips = timeline.output, timeline.video
    if out.fps != FPS or not 0.5 <= out.width / out.height <= 2:
        raise BridgeError("local generation supports 30 fps and aspect ratios between 1:2 and 2:1")
    frame, head = out.frame, FRAMES // 2
    tail = FRAMES - head
    assets = {asset.id: asset for asset in timeline.assets}
    downbeats = {marker.t for marker in timeline.markers if marker.kind == "downbeat"}
    occupied = {effect.clip for effect in timeline.effects if isinstance(effect, Speed)}
    spans = []
    for effect in timeline.effects:
        if isinstance(effect, Zoom) and effect.cue is not None:
            spans.append((effect.keys[0].t, effect.keys[-1].t + frame))
        elif isinstance(effect, Flash):
            spans.append((effect.t, effect.t + effect.frames * frame))
        elif isinstance(effect, Title):
            spans.append((effect.words[0].t, effect.end))
    ranked = []
    for before, after in itertools.pairwise(clips):
        at = after.start
        room = min((before.end - before.start) // frame - head, (after.end - after.start) // frame - tail)
        if room < MIN_KEPT or occupied & {before.index, after.index}:
            continue
        if assets[before.asset].kind != "video" or assets[after.asset].kind != "video":
            continue
        if any(lo < at + (tail + 1) * frame and hi > at - (head + 1) * frame for lo, hi in spans):
            continue
        ranked.append((assets[before.asset].sha256 == assets[after.asset].sha256, at not in downbeats, -room, after.index, at))
    if not ranked:
        raise BridgeError(f"no cut between two video shots has room for {FRAMES} frames without covering effects")
    same, offbeat, _, clip, at = min(ranked)
    why = "same source" if same else "different sources"
    if not offbeat:
        why += " on a downbeat"
    return Choice(clip=clip, at=at, head=head, tail=tail, why=f"cut into shot {clip + 1}: {why}, with room on both sides")


async def ffmpeg_bytes(*args: str, data: bytes | None = None) -> bytes:
    """Read bounded output from local FFmpeg; reap the child even if Studio stops."""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-v",
        "error",
        "-threads",
        "2",
        "-filter_threads",
        "1",
        *args,
        stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), timeout=30)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        await asyncio.shield(proc.wait())
        raise
    if proc.returncode or err:
        raise BridgeError(f"FFmpeg could not decode the bridge or endpoints: {err.decode(errors='replace')[-240:].strip()}")
    return out


async def endpoint(unit: Path, frame: int, size: tuple[int, int]) -> bytes:
    """The exact rendered frame at one edge of the replacement, already reframed and graded."""
    png = await ffmpeg_bytes(
        "-i",
        str(unit),
        "-vf",
        f"select=eq(n\\,{frame}),scale={size[0]}:{size[1]}:flags=lanczos",
        "-frames:v",
        "1",
        "-c:v",
        "png",
        "-threads:v",
        "1",
        "-f",
        "image2pipe",
        "-",
    )
    if not png:
        raise BridgeError(f"render unit did not yield endpoint frame {frame}")
    return png


async def _decoded(source: Path | bytes) -> np.ndarray:
    piped = isinstance(source, bytes)
    data = await ffmpeg_bytes(
        *(["-f", "png_pipe", "-i", "pipe:0"] if piped else ["-i", str(source)]),
        "-map",
        "0:v:0",
        "-an",
        "-vf",
        "scale=96:96:flags=area",
        "-frames:v",
        str(FRAMES + 1),
        "-fps_mode",
        "passthrough",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-threads:v",
        "1",
        "-",
        data=source if piped else None,
    )
    return np.frombuffer(data, np.uint8).reshape(-1, 96, 96, 3).astype(np.float32)


def _luma(frames: np.ndarray) -> np.ndarray:
    return frames @ np.array([0.299, 0.587, 0.114], np.float32)


def _histogram(frame: np.ndarray) -> np.ndarray:
    """Colour/appearance signature, not a biometric or a claim that two people are the same person."""
    counts, _ = np.histogramdd(frame.reshape(-1, 3), bins=(8, 8, 8), range=((0, 256),) * 3)
    flat = counts.ravel()
    return (flat - flat.mean()) / (flat.std() or 1.0)


def _correlation(a: np.ndarray, b: np.ndarray) -> float:
    return round(float((a * b).mean()), 3)


async def evaluate(video: Path, first: bytes, last: bytes, same_source: bool) -> Verdict:
    """Decode every frame and judge continuity, exposure, motion and persistent scene appearance."""
    (start,) = await _decoded(first)
    (end,) = await _decoded(last)
    pictures = await _decoded(video)
    checks: dict[str, Any] = {"decoded_frames": len(pictures)}
    if len(pictures) != FRAMES:
        return Verdict(passed=False, reason=f"the model made {len(pictures)} frames, not {FRAMES}", checks=checks)
    luma, ends = _luma(pictures), _luma(np.stack([start, end]))
    steps = np.abs(np.diff(luma, axis=0)).mean(axis=(1, 2))
    brightness = luma.mean(axis=(1, 2))
    low = float(ends.mean(axis=(1, 2)).min()) - EXPOSURE_MARGIN
    high = float(ends.mean(axis=(1, 2)).max()) + EXPOSURE_MARGIN
    start_histogram, end_histogram = _histogram(start), _histogram(end)
    similarity = _correlation(start_histogram, end_histogram)
    checks |= {
        "endpoint_gap": [round(float(np.abs(a - b).mean()), 2) for a, b in zip(pictures[[0, -1]], (start, end), strict=True)],
        "largest_step": round(float(steps.max()), 2),
        "largest_step_share": round(float(steps.max() / (steps.sum() or 1.0)), 3),
        "brightness": [round(float(brightness.min()), 1), round(float(brightness.max()), 1)],
        "brightness_allowed": [round(low, 1), round(high, 1)],
        "endpoint_appearance": similarity,
    }
    if same_source or similarity >= SAME_SCENE:
        # Include the central subject's appearance as well as the whole image, which can be dominated by background.
        region = np.s_[24:72, 24:72]
        left, right = _histogram(start[region]), _histogram(end[region])
        checks["subject_appearance"] = min(
            max(_correlation(h, left), _correlation(h, right)) for h in (_histogram(frame[region]) for frame in pictures)
        )
    if max(checks["endpoint_gap"]) > CONTINUITY_MAX:
        reason = f"endpoint discontinuity: RGB gaps {checks['endpoint_gap']} (limit {CONTINUITY_MAX})"
    elif not (low <= brightness.min() and brightness.max() <= high):
        reason = f"exposure {checks['brightness']} leaves {checks['brightness_allowed']}"
    elif checks["largest_step"] > MAX_STEP or (checks["largest_step"] > 6 and checks["largest_step_share"] > CUT_SHARE):
        reason = f"hard cut: one frame step jumps {checks['largest_step']} luma levels ({checks['largest_step_share']:.0%} of motion)"
    elif checks.get("subject_appearance", 1.0) < IDENTITY_MIN:
        reason = f"persistent subject appearance changed ({checks['subject_appearance']} < {IDENTITY_MIN})"
    else:
        identity_check = (
            "persistent appearance stayed consistent (colour proxy)"
            if "subject_appearance" in checks
            else "distinct endpoint scenes"
        )
        return Verdict(passed=True, reason=f"Endpoints, exposure and motion passed; {identity_check}", checks=checks)
    return Verdict(passed=False, reason=reason, checks=checks)


def read_verdict(path: Path, expected_digest: str) -> Verdict | None:
    """Reuse a measured verdict only while it names the actual, unchanged provider asset."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved["video_sha256"] == expected_digest:
            return Verdict.model_validate(saved["verdict"])
    except (OSError, KeyError, ValueError, TypeError):
        return None
    return None


async def check_timing(video: Path, size: tuple[int, int]) -> None:
    """The local provider must return one silent video with this exact CFR. Do not repair a bad result."""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "error",
        "-show_streams",
        "-show_packets",
        "-show_entries",
        "stream=codec_name,codec_type,width,height,time_base:packet=pts,duration",
        "-of",
        "json",
        str(video),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=15)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        await asyncio.shield(proc.wait())
        raise
    if proc.returncode or err:
        raise BridgeError("the generated MP4 failed its timing probe")
    try:
        facts = json.loads(out)
        (stream,) = facts["streams"]
        tick = Fraction(stream["time_base"])
        starts = sorted(packet["pts"] * tick for packet in facts["packets"])
        durations = {packet["duration"] * tick for packet in facts["packets"]}
        if (
            (stream["codec_name"], stream["codec_type"], stream["width"], stream["height"]) == ("h264", "video", *size)
            and starts == [Fraction(n, FPS) for n in range(FRAMES)]
            and durations == {Fraction(1, FPS)}
        ):
            return
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        pass
    raise BridgeError(f"the generated MP4 is not {FRAMES} silent H.264 frames at {FPS} fps and {size[0]}x{size[1]}")
