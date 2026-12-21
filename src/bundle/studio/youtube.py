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

"""A soundtrack fetched from a YouTube link with `yt-dlp` (the `studio` extra): the audio only, bounded in length and
size, through yt-dlp's own FFmpeg post-processing.

Only the link goes out; no media of a project ever does. The file lands whole (through yt-dlp's own temporary name)
in the folder given, named by the video's id, so the same link is fetched once. A distribution's yt-dlp is usually too
old for YouTube, so Studio uses the library in its own environment, kept current with it.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from bundle.core.data import Data

LINK = re.compile(r"https://(?:(?:www|m|music)\.)?(?:youtube\.com/(?:watch\?v=|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})\S*")
MAX_DURATION_S, MAX_BYTES, SOCKET_TIMEOUT_S = 900, 50 * 1024**2, 30


class FetchRefused(Exception):
    """A link that is not a YouTube video, an environment without yt-dlp, or a track it would not fetch within bounds."""


class Fetched(Data):
    video: str  # YouTube's 11-character video id
    title: str
    path: Path


def video_id(link: str) -> str:
    """The video id of a YouTube link (`watch?v=`, `shorts/` or `youtu.be/`); anything else is refused."""
    if (match := LINK.fullmatch(link.strip())) is None:
        raise FetchRefused("Paste a YouTube video link (youtube.com/watch?v=…, youtu.be/… or a short).")
    return match.group(1)


def _download(video: str, folder: Path) -> str:
    """Fetch the audio of `video` as `<folder>/<video>.m4a` (blocking: run it in a thread); its title."""
    try:
        import yt_dlp
    except ImportError:
        raise FetchRefused("yt-dlp is not installed in Studio's environment.") from None
    options = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": SOCKET_TIMEOUT_S,
        "format": "bestaudio[ext=m4a]/bestaudio",
        "outtmpl": str(folder / f"{video}.%(ext)s"),
        "match_filter": yt_dlp.utils.match_filter_func(f"duration <= {MAX_DURATION_S}"),
        "max_filesize": MAX_BYTES,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}],
    }
    try:
        with yt_dlp.YoutubeDL(options) as client:
            info = client.extract_info(f"https://www.youtube.com/watch?v={video}", download=True)
    except yt_dlp.utils.YoutubeDLError as error:
        raise FetchRefused(f"yt-dlp did not fetch this video's audio: {error}") from None
    return (info or {}).get("title") or video


async def fetch(link: str, folder: Path) -> Fetched:
    """The audio of the video `link` names, as `<folder>/<id>.m4a`; an earlier fetch of the same video is reused."""
    video = video_id(link)
    target, titled = folder / f"{video}.m4a", folder / f"{video}.title"
    if not (target.is_file() and titled.is_file()):
        folder.mkdir(parents=True, exist_ok=True)
        title = await asyncio.to_thread(_download, video, folder)
        if not target.is_file():
            limits = f"{MAX_DURATION_S // 60} min and {MAX_BYTES // 1024**2} MB"
            raise FetchRefused(f"yt-dlp fetched no audio of this video within {limits}")
        titled.write_text(title)
    return Fetched(video=video, title=titled.read_text().strip(), path=target)
