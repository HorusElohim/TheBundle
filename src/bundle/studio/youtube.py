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

"""A soundtrack fetched from a YouTube link with the host's `yt-dlp`: the audio only, bounded in length and size.

Only the link goes out; no media of a project ever does. The file lands whole (through yt-dlp's own temporary name)
in the folder given, named by the video's id, so the same link is fetched once.
"""

from __future__ import annotations

import asyncio
import re
import shutil
from contextlib import suppress
from pathlib import Path

from bundle.core.data import Data

LINK = re.compile(r"https://(?:(?:www|m|music)\.)?(?:youtube\.com/(?:watch\?v=|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})\S*")
MAX_DURATION_S, MAX_BYTES, TIMEOUT_S = 900, 50 * 1024**2, 300.0


class FetchRefused(Exception):
    """A link that is not a YouTube video, a host without yt-dlp, or a track it would not fetch within bounds."""


class Fetched(Data):
    video: str  # YouTube's 11-character video id
    title: str
    path: Path


def video_id(link: str) -> str:
    """The video id of a YouTube link (`watch?v=`, `shorts/` or `youtu.be/`); anything else is refused."""
    if (match := LINK.fullmatch(link.strip())) is None:
        raise FetchRefused("Paste a YouTube video link (youtube.com/watch?v=…, youtu.be/… or a short).")
    return match.group(1)


async def fetch(link: str, folder: Path) -> Fetched:
    """The audio of the video `link` names, as `<folder>/<id>.m4a`; an earlier fetch of the same video is reused."""
    video = video_id(link)
    target = folder / f"{video}.m4a"
    titled = folder / f"{video}.title"
    if target.is_file() and titled.is_file():
        return Fetched(video=video, title=titled.read_text().strip(), path=target)
    if shutil.which("yt-dlp") is None:
        raise FetchRefused("yt-dlp is not installed on this host.")
    folder.mkdir(parents=True, exist_ok=True)
    argv = [
        "yt-dlp", "--no-playlist", "--no-progress", "--quiet", "--no-warnings",
        "-f", "bestaudio[ext=m4a]/bestaudio", "-x", "--audio-format", "m4a",
        "--match-filter", f"duration <= {MAX_DURATION_S}", "--max-filesize", str(MAX_BYTES),
        "-o", str(folder / f"{video}.%(ext)s"), "--print", "after_move:%(title)s",
        f"https://www.youtube.com/watch?v={video}",
    ]  # fmt: skip
    process = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        output, errors = await asyncio.wait_for(process.communicate(), TIMEOUT_S)
    except BaseException:  # overran, or Studio is stopping: yt-dlp never outlives the call
        with suppress(ProcessLookupError):
            process.kill()
        await asyncio.shield(process.wait())
        raise
    if process.returncode != 0 or not target.is_file():
        reason = errors.decode(errors="replace").strip().splitlines()
        detail = reason[-1] if reason else f"no audio within {MAX_DURATION_S // 60} min and {MAX_BYTES // 1024**2} MB"
        raise FetchRefused(f"yt-dlp did not fetch this video's audio: {detail}")
    title = output.decode(errors="replace").strip().splitlines()[-1:] or [video]
    titled.write_text(title[0])
    return Fetched(video=video, title=title[0], path=target)
