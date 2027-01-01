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
JPEG thumbnail beside Studio's other derived data. HEIF/HEIC stills, which this FFmpeg cannot decode, are read with
`pillow-heif` (a recent libheif) when Studio's environment has it: their displayed size, their preview, and `Pictures`,
the upright JPEG that analysis and rendering read in their place. A fact no tool reported stays None; a file no tool can
read is still a file, described by its name alone.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import re
import struct
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from bundle.core import logger
from bundle.core.data import Data

log = logger.get_logger(__name__)

# Bumped whenever what `describe` or `preview` derive changes, so older derivations are made again.
DERIVATION_VERSION = 3
PREVIEW_EDGE = 320  # a thumbnail's longest side, in pixels
PICTURE_VERSION = 1  # bumped whenever how a HEIF still is decoded for analysis and rendering changes
PICTURE_EDGE, PICTURE_QUALITY = 4096, 95  # a decoded HEIF still: its longest side, its JPEG quality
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
    captured_at: datetime | None = None  # UTC, from the original; no filesystem-date fallback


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
            captured_at=_video_capture(fmt.get("tags", {}), video.get("tags", {})) if not still else None,
        )
    if audio is not None:
        return MediaInfo(kind="audio", media_type=media_type, duration_s=duration, codec=audio.get("codec_name"))
    return MediaInfo(kind=_kind_of(named), media_type=named)


def _utc(value: str) -> datetime | None:
    """An ISO 8601 time in UTC, normalized first: Python 3.10 refuses `-0400` and fractions of one or two digits."""
    value = re.sub(r"\.(\d+)", lambda digits: f".{digits[1][:6]:0<6}", value.strip().replace("Z", "+00:00"))
    value = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", value)
    try:
        stamp = datetime.fromisoformat(value)
        return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _video_capture(*tag_sets: dict[str, Any]) -> datetime | None:
    tags = [{key.lower(): value for key, value in group.items()} for group in tag_sets]
    for key in ("com.apple.quicktime.creationdate", "creation_time"):
        for group in tags:
            if isinstance(value := group.get(key), str) and (stamp := _utc(value)) is not None:
                return stamp
    return None


def _photo_exif(path: Path) -> Any:
    from PIL import Image, JpegImagePlugin

    try:
        with Image.open(path) as original:
            return original.getexif()
    except Image.DecompressionBombError:  # Pillow's limit guards decoding; only the header of a 200 MP photo is read here
        with JpegImagePlugin.JpegImageFile(path) as original:
            return original.getexif()


def _photo_capture(path: Path) -> datetime | None:
    from PIL import Image

    try:
        if is_heif(path):
            heif = _open_heif(path)
            if heif is None or not (raw := heif.info.get("exif")):
                return None
            exif = Image.Exif()
            exif.load(raw)
        else:
            exif = _photo_exif(path)
        original_tags = exif.get_ifd(34665)  # Exif IFD; some encoders put the tags in IFD0 instead
        date = original_tags.get(36867, exif.get(36867))  # DateTimeOriginal, not the modification date
        if not isinstance(date, str):
            return None
        stamp = datetime.strptime(date.strip(" \0"), "%Y:%m:%d %H:%M:%S").isoformat()
        fraction = str(original_tags.get(37521, exif.get(37521, ""))).strip(" \0")
        offset = str(original_tags.get(36881, exif.get(36881, ""))).strip(" \0")
        stamp += f".{fraction}" if fraction.isascii() and fraction.isdecimal() else ""
        return _utc(stamp + offset) or _utc(stamp)
    except (OSError, ValueError, TypeError, SyntaxError, OverflowError, struct.error):
        return None


async def describe(path: Path, name: str) -> MediaInfo:
    """Probe `path`, the verified file published as `name`."""
    argv = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]
    output = await _run(argv, PROBE_TIMEOUT_S)
    try:
        probe = json.loads(output) if output else None
    except ValueError:
        probe = None
    info = read_probe(name, probe if isinstance(probe, dict) else None)
    if info.kind == "image":
        info.captured_at = await asyncio.to_thread(_photo_capture, path)
        if info.width is None and (size := await asyncio.to_thread(heif_size, path)):
            info.width, info.height = size
    return info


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
        if await asyncio.to_thread(is_heif, source):
            made = await asyncio.to_thread(decode_heif, source, partial, PREVIEW_EDGE, 85)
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


class UndecodablePicture(Exception):
    """A HEIF still nothing on this host decodes."""


def is_heif(path: Path) -> bool:
    """Whether `path`'s own bytes say it is a HEIF still: its `ftyp` box names a HEIF brand, whatever the file's name."""
    try:
        with path.open("rb") as file:
            head = file.read(64)
    except OSError:
        return False
    if head[4:8] != b"ftyp":
        return False
    end = min(int.from_bytes(head[:4], "big"), len(head))
    brands = [head[8:12], *(head[at : at + 4] for at in range(16, end - 3, 4))]
    return any(brand.decode("latin-1").strip().lower() in HEIF_BRANDS for brand in brands)


def _open_heif(path: Path) -> Any | None:
    try:
        import pillow_heif
    except ImportError:
        return None
    try:
        return pillow_heif.open_heif(path, convert_hdr_to_8bit=True)
    except (OSError, ValueError, RuntimeError) as error:
        log.warning("a HEIF still did not decode: %s", error)
        return None


def heif_size(path: Path) -> tuple[int, int] | None:
    """A HEIF still's displayed size (its rotation applied), or None for any other file or without a decoder."""
    heif = _open_heif(path) if is_heif(path) else None
    return tuple(heif.size) if heif is not None else None


def decode_heif(source: Path, target: Path, edge: int, quality: int) -> bool:
    """Decode `source`'s primary picture upright (libheif applies its rotation and mirror), at most `edge` pixels a
    side, into the JPEG `target`, which appears only whole; False when nothing here decodes it."""
    if (heif := _open_heif(source)) is None:
        return False
    partial = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.part")
    try:
        picture = heif.to_pillow().convert("RGB")
        picture.thumbnail((edge, edge))
        picture.save(partial, "JPEG", quality=quality)
        partial.replace(target)
        return True
    except (OSError, ValueError, RuntimeError) as error:
        log.warning("a HEIF still did not decode: %s", error)
        return False
    finally:
        partial.unlink(missing_ok=True)


class Pictures:
    """The upright JPEG of each HEIF still, by the original's digest, that FFmpeg reads in its place. Derived once,
    like a proxy: the original is only read."""

    def __init__(self, root: Path) -> None:
        self.root = root

    async def readable(self, source: Path, digest: str) -> Path:
        """What FFmpeg should read for `source`: the file itself, or its decoded picture for a HEIF still."""
        if not await asyncio.to_thread(is_heif, source):
            return source
        target = self.root / f"{digest}-v{PICTURE_VERSION}.jpg"
        if not target.is_file():
            self.root.mkdir(parents=True, exist_ok=True)
            if not await asyncio.to_thread(decode_heif, source, target, PICTURE_EDGE, PICTURE_QUALITY):
                raise UndecodablePicture("this HEIF still does not decode on this host (pillow-heif is missing or refused it)")
        return target
