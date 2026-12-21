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

"""What a verified media file is, and its preview: read from the file itself with FFmpeg's tools, never changing it.

`describe` probes the file (`ffprobe`) for its kind, media type, display size and duration; `preview` writes a small
JPEG thumbnail beside Studio's other derived data. HEIF/HEIC stills, which this FFmpeg cannot decode, are previewed
with libheif's `heif-thumbnailer` when the host has it. A fact no tool reported stays None; a file no tool can read is
still a file, described by its name alone.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import shutil
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from bundle.core import logger
from bundle.core.data import Data

log = logger.get_logger(__name__)

# Bumped whenever what `describe` or `preview` derive changes, so older derivations are made again.
DERIVATION_VERSION = 1
PREVIEW_EDGE = 320  # a thumbnail's longest side, in pixels
PROBE_TIMEOUT_S, PREVIEW_TIMEOUT_S = 30.0, 60.0

Kind = Literal["video", "image", "audio", "file"]
HEIF_BRANDS = frozenset({"heic", "heix", "heim", "heis", "mif1", "msf1", "avif"})
HEIF_SUFFIXES = {".heic": "image/heic", ".heif": "image/heif", ".avif": "image/avif"}
# ffprobe's format names for what the file name does not say (a `.bin` from a sender, say).
FORMAT_TYPES = {
    "mov,mp4,m4a,3gp,3g2,mj2": "video/mp4",
    "matroska,webm": "video/webm",
    "png_pipe": "image/png",
    "jpeg_pipe": "image/jpeg",
    "webp_pipe": "image/webp",
    "gif": "image/gif",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
}


class MediaInfo(Data):
    """A verified file's facts, as its own bytes say."""

    version: int = DERIVATION_VERSION
    kind: Kind = "file"
    media_type: str | None = None
    width: int | None = None  # as displayed: a rotated video's sides are swapped
    height: int | None = None
    duration_s: float | None = None
    codec: str | None = None


def _guess_type(name: str) -> str | None:
    suffix = Path(name).suffix.lower()
    return HEIF_SUFFIXES.get(suffix) or mimetypes.guess_type(name)[0]


def _kind_of(media_type: str | None) -> Kind:
    top = (media_type or "").split("/")[0]
    return top if top in ("video", "image", "audio") else "file"


async def _run(argv: list[str], timeout_s: float) -> bytes | None:
    """`argv`'s standard output, or None if the tool is missing, fails or overruns `timeout_s` (then it is killed)."""
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except OSError:
        return None
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout_s)
    except BaseException as error:  # overran, or Studio is stopping: the tool never outlives the call
        with suppress(ProcessLookupError):
            process.kill()
        await asyncio.shield(process.wait())
        if isinstance(error, asyncio.TimeoutError):
            return None
        raise
    return output if process.returncode == 0 else None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _rotation(stream: dict[str, Any]) -> int:
    for side in stream.get("side_data_list") or ():
        if isinstance(side, dict) and isinstance(side.get("rotation"), (int, float)):
            return int(abs(side["rotation"])) % 360
    return int(_number(stream.get("tags", {}).get("rotate")) or 0) % 360


def read_probe(name: str, probe: dict[str, Any] | None) -> MediaInfo:
    """The facts of ffprobe's JSON answer for file `name`; with no answer, what the name alone says."""
    named = _guess_type(name)
    if not probe:
        return MediaInfo(kind=_kind_of(named), media_type=named)
    fmt = probe.get("format") if isinstance(probe.get("format"), dict) else {}
    streams = [stream for stream in probe.get("streams") or () if isinstance(stream, dict)]
    brand = str(fmt.get("tags", {}).get("major_brand", "")).strip().lower()
    if brand in HEIF_BRANDS:  # a HEIF still: this FFmpeg sees its coded tiles, not the picture's size
        return MediaInfo(kind="image", media_type=named or f"image/{'avif' if brand == 'avif' else 'heic'}")
    format_name = str(fmt.get("format_name", ""))
    media_type = named if _kind_of(named) != "file" else FORMAT_TYPES.get(format_name, named)  # the name, or the bytes
    video = next(
        (s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")), None
    )
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    still = format_name.endswith("_pipe") or format_name in ("image2", "gif")
    duration = _number(fmt.get("duration"))
    if video is not None:
        width, height = (int(video[side]) if isinstance(video.get(side), int) else None for side in ("width", "height"))
        if _rotation(video) in (90, 270):
            width, height = height, width
        kind: Kind = "image" if still else "video"
        return MediaInfo(
            kind=kind,
            media_type=media_type,
            width=width,
            height=height,
            duration_s=None if kind == "image" else duration,
            codec=video.get("codec_name"),
        )
    if audio is not None:
        return MediaInfo(kind="audio", media_type=media_type, duration_s=duration, codec=audio.get("codec_name"))
    return MediaInfo(kind=_kind_of(named), media_type=named)


async def describe(path: Path, name: str) -> MediaInfo:
    """Probe `path`, the verified file published as `name`."""
    argv = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]
    output = await _run(argv, PROBE_TIMEOUT_S)
    try:
        probe = json.loads(output) if output else None
    except ValueError:
        probe = None
    return read_probe(name, probe if isinstance(probe, dict) else None)


def _scale() -> str:
    return f"scale=w={PREVIEW_EDGE}:h={PREVIEW_EDGE}:force_original_aspect_ratio=decrease"


async def _ffmpeg_still(source: Path, target: Path, at_s: float | None) -> bool:
    seek = ["-ss", f"{at_s:.3f}"] if at_s else []
    argv = ["ffmpeg", "-nostdin", "-v", "error", *seek, "-i", str(source), "-frames:v", "1", "-vf", _scale()]
    return await _run([*argv, "-c:v", "mjpeg", "-q:v", "5", "-f", "image2", "-y", str(target)], PREVIEW_TIMEOUT_S) is not None


async def preview(source: Path, info: MediaInfo, target: Path) -> bool:
    """Write `source`'s thumbnail to `target` (a JPEG, at most `PREVIEW_EDGE` pixels a side); False when nothing
    on this host can draw it. The file appears only complete, through a rename."""
    if info.kind not in ("video", "image"):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    try:
        if info.media_type in HEIF_SUFFIXES.values():
            made = await _heif_still(source, partial)
        elif info.kind == "video":
            at = min(1.0, info.duration_s / 4) if info.duration_s else None
            made = await _ffmpeg_still(source, partial, at) or await _ffmpeg_still(source, partial, None)
        else:
            made = await _ffmpeg_still(source, partial, None)
        made = made and partial.is_file() and partial.stat().st_size > 0
        if made:
            partial.replace(target)
        return made
    finally:
        partial.unlink(missing_ok=True)


async def _heif_still(source: Path, target: Path) -> bool:
    if shutil.which("heif-thumbnailer") is None:
        return False
    drawn = target.with_name(target.name + ".png")
    try:
        if await _run(["heif-thumbnailer", "-s", str(PREVIEW_EDGE), str(source), str(drawn)], PREVIEW_TIMEOUT_S) is None:
            return False
        return await _ffmpeg_still(drawn, target, None)
    finally:
        drawn.unlink(missing_ok=True)
