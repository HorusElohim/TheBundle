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

"""Videos the owner fetches from YouTube, one after the other: the picture as MP4, the sound as MP3, named and with their
cover, in a folder of the owner's music. Their songs join the library.

Studio signs in nowhere and only asks once: where YouTube refuses, the owner reads why.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import sys
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from bundle.core import logger
from bundle.core.data import Data, Field

from ..analysis import AnalysisError, run_tool
from . import names
from .model import Track

if TYPE_CHECKING:
    from .library import AudioStore

log = logger.get_logger(__name__)

FOLDER = "YouTube"
PREFIX = "youtube-"  # of the tracks' ids in the library
MOST, MAX_DURATION_S = 50, 4 * 3600
KEEP_FREE = 2 * 1024**3  # bytes the disk keeps, whatever is downloaded
CONVERT_TIMEOUT_S = 1800
MP3 = ("-c:a", "libmp3lame", "-b:a", "320k", "-ar", "44100", "-id3v2_version", "3")
_VIDEO = re.compile(
    r"(?:https?://)?(?:(?:www|m|music)\.)?(?:youtube\.com/(?:watch\?(?:[^\s#]*&)?v=|shorts/|live/|embed/)|youtu\.be/)([\w-]{11})(?![\w-])"
)
_REFUSED = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_PREFIX = re.compile(r"^(ERROR:\s*)?(\[[^\]]+\]\s*)?([\w-]{11}:\s*)?")

State = Literal["waiting", "looking", "downloading", "converting", "done", "failed"]
ENDED = ("done", "failed")
SAYS = {
    "waiting": "Waiting for its turn",
    "looking": "Looking it up",
    "downloading": "Downloading",
    "converting": "Writing the file",
    "done": "",
    "failed": "",
}


class Refused(Exception):
    """Why a video is not downloaded, in words for the owner."""


class Stopped(Exception):
    """The owner took the download back."""


class Download(Data):
    id: str  # YouTube's own of the video
    video: bool  # what is asked for: the picture as MP4,
    sound: bool  # and the sound as MP3
    state: State = "waiting"
    share: float = 0  # of the download that is here
    title: str = ""
    artist: str = ""
    duration_s: float = 0
    height: int | None = None
    problem: str | None = None
    mp4: Path | None = None
    mp3: Path | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def files(self) -> list[Path]:
        return [file for file in (self.mp3, self.mp4) if file is not None and file.is_file()]


def videos(text: str) -> list[str]:
    """The ids of the videos linked in a text, each once.

    >>> videos("youtu.be/aqz-KE-bpKQ?si=x https://www.youtube.com/watch?list=PL1&v=aqz-KE-bpKQ and https://example.com/")
    ['aqz-KE-bpKQ']
    """
    return list(dict.fromkeys(_VIDEO.findall(text)))


def explain(error: Exception) -> str:
    """yt-dlp's error in words for the owner."""
    said = _PREFIX.sub("", str(error)).strip()
    if "not a bot" in said:
        return "YouTube asks for a sign-in before it gives this video, so it was not downloaded. Try again later."
    if "HTTP Error 403" in said:
        return "YouTube stopped this download. Try again later."
    return said.split(". ")[0].rstrip(".")[:200] + "."


class Downloads:
    def __init__(self, store: AudioStore, data: Path, music: Path) -> None:
        self._store, self._data, self.folder = store, data / "youtube", music / FOLDER
        self._all = {one.id: one for one in map(Download.model_validate_json, store.records("downloads"))}
        self._stopped: set[str] = set()
        self._work: asyncio.Task[None] | None = None

    def close(self) -> None:
        self._stopped |= self._all.keys()  # yt-dlp works in a thread, which only this ends
        if self._work is not None:
            self._work.cancel()

    # What the owner sees

    def view(self) -> dict[str, Any]:
        found = sorted(self._all.values(), key=lambda one: one.created_at, reverse=True)
        return {
            "downloads": [
                {
                    **one.model_dump(mode="json", exclude={"mp4", "mp3", "video", "sound"}),
                    "files": [file.name for file in one.files],
                    "track": f"{PREFIX}{one.id}" if one.state == "done" and one.files else None,
                    "cover": f"/api/audio/downloads/{one.id}/cover" if self.cover(one.id).is_file() else None,
                }
                for one in found
            ],
            "folder": str(self.folder),
            "shows": sys.platform == "darwin",
        }

    def get(self, video: str) -> Download | None:
        return self._all.get(video)

    def cover(self, video: str) -> Path:
        return self._data / f"{video}.jpg"

    def tracks(self) -> list[Track]:
        """The songs that are here, for the library."""
        return [
            Track(
                id=f"{PREFIX}{one.id}",
                title=one.title,
                artist=one.artist or None,
                duration_s=one.duration_s,
                path=files[0],
                cover_file=self.cover(one.id),
            )
            for one in self._all.values()
            if one.state == "done" and (files := one.files)
        ]

    async def show(self, video: str) -> bool:
        """Show the files in the Finder of the computer Studio runs on."""
        one = self._all.get(video)
        if sys.platform != "darwin" or one is None or not one.files:
            return False
        await run_tool(["open", "-R", str(one.files[0])], 10)
        return True

    # What the owner asks for

    def add(self, found: Iterable[str], video: bool, sound: bool) -> None:
        """Queue videos by id. One that is here already only gets what it lacks."""
        for key in found:
            known = self._all.get(key)
            if known is None or known.state == "failed":
                self._keep(Download(id=key, video=video, sound=sound))
            elif known.state == "done" and ((video and not _here(known.mp4)) or (sound and not _here(known.mp3))):
                self._keep(known.model_copy(update={"video": video, "sound": sound, "state": "waiting", "share": 0}))
        self.resume()

    def remove(self, video: str) -> None:
        """Stop a download, or take it off the list. Finished files stay where they are."""
        if video in self._all:
            if self._all[video].state not in (*ENDED, "waiting"):
                self._stopped.add(video)
            self._drop(video)

    def resume(self) -> None:
        """Work through the queue, also what a restart left in it."""
        waits = any(one.state not in ENDED for one in self._all.values())
        if waits and (self._work is None or self._work.done()):
            self._work = asyncio.create_task(self._run())

    # The work

    def _keep(self, one: Download) -> None:
        self._all[one.id] = one
        self._store.put("downloads", [(one.id, one)])

    def _drop(self, video: str) -> None:
        self._all.pop(video, None)
        self._store.drop("downloads", video)

    def _change(self, video: str, **changes: Any) -> None:
        """What only matters while it runs; also called from yt-dlp's thread, so the store is left out."""
        if video in self._all:
            self._all[video] = self._all[video].model_copy(update=changes)

    async def _run(self) -> None:
        while waiting := [one for one in self._all.values() if one.state not in ENDED]:
            one = min(waiting, key=lambda download: download.created_at)
            self._stopped.discard(one.id)
            try:
                finished = await self._make(one)
            except Stopped:
                continue
            except Exception as error:  # whatever it was, the next in the queue has its turn
                log.warning("video %s not downloaded: %s: %s", one.id, type(error).__name__, error)
                said = str(error) if isinstance(error, Refused) else "The file could not be written or converted."
                finished = self._all.get(one.id, one).model_copy(update={"state": "failed", "problem": said})
            if one.id in self._all:
                self._keep(finished)
            else:  # taken back while it was converted
                for file in set(finished.files) - set(one.files):
                    file.unlink(missing_ok=True)

    async def _make(self, one: Download) -> Download:
        """Download what is missing and write the files."""
        work = self._data / one.id
        work.mkdir(parents=True, exist_ok=True)
        try:
            source = one.mp4 if _here(one.mp4) else None
            wants_video = one.video and source is None
            if source is None:
                self._change(one.id, state="looking")
                info, source = await asyncio.to_thread(self._fetch, one, work)
                title, artist = names.of_video(info)
                known = {"title": title, "artist": artist, "duration_s": float(info.get("duration") or 0)}
                one = one.model_copy(update={**known, "height": info.get("height") if one.video else None})
                await self._save_cover(one.id, work / "media.jpg")
            self._change(one.id, state="converting", share=1)
            self.folder.mkdir(parents=True, exist_ok=True)
            made: dict[str, Path] = {}
            if wants_video:
                made["mp4"] = await self._write(one, source, work, "mp4")
            if one.sound and not _here(one.mp3):
                made["mp3"] = await self._write(one, source, work, "mp3")
            return one.model_copy(update={**made, "state": "done", "share": 1, "problem": None})
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _fetch(self, one: Download, work: Path) -> tuple[dict[str, Any], Path]:
        """Ask YouTube for the video (blocking)."""
        try:
            from yt_dlp.utils import YoutubeDLError

            from bundle.youtube import ytdlp
        except ImportError:
            raise Refused("yt-dlp is missing. Install Studio again with its dj extra.") from None

        def check(info: dict[str, Any]) -> None:
            if one.id in self._stopped:
                raise Stopped
            seconds = info.get("duration") or 0
            if info.get("is_live") or not seconds:
                raise Refused("This is a live stream. Try again when it is over.")
            if seconds > MAX_DURATION_S:
                raise Refused(f"This is longer than {MAX_DURATION_S // 3600} hours.")
            size = info.get("filesize") or info.get("filesize_approx") or (info.get("tbr") or 0) * 125 * seconds
            if shutil.disk_usage(work).free - 2 * size < KEEP_FREE:  # it is written twice before the first copy goes
                raise Refused(f"The disk is too full for this: it needs about {2 * size / 1024**3:.1f} GB more.")
            title, artist = names.of_video(info)
            height = info.get("height") if one.video else None
            self._change(one.id, state="downloading", title=title, artist=artist, duration_s=seconds, height=height)

        def report(progress: dict[str, Any]) -> None:
            if one.id in self._stopped:
                raise Stopped
            total = progress.get("total_bytes") or progress.get("total_bytes_estimate")
            if total and progress.get("downloaded_bytes"):
                self._change(one.id, share=round(min(1.0, progress["downloaded_bytes"] / total), 3))

        url = f"https://www.youtube.com/watch?v={one.id}"
        try:
            return ytdlp.fetch(url, work, sound_only=not one.video, check=check, report=report)
        except YoutubeDLError as error:
            raise Refused(explain(error)) from error

    async def _save_cover(self, video: str, picture: Path) -> None:
        """The square in the middle: YouTube puts bars beside a song's cover."""
        if picture.is_file():
            square = "crop='min(iw,ih)':'min(iw,ih)',scale=600:600"
            await _ffmpeg("-i", str(picture), "-vf", square, "-frames:v", "1", "-y", str(self.cover(video)))

    async def _write(self, one: Download, source: Path, work: Path, kind: Literal["mp4", "mp3"]) -> Path:
        """`source` as the finished file, with its name and cover inside."""
        partial, cover = work / f"finished.{kind}", self.cover(one.id)
        inputs, picture = ["-i", str(source)], []
        if cover.is_file():
            inputs += ["-i", str(cover)]
            place = "v:1" if kind == "mp4" else "v:0"
            picture = ["-map", "1:v:0", f"-c:{place}", "mjpeg", f"-disposition:{place}", "attached_pic"]
        if kind == "mp4":
            streams = ["-map", "0:v:0", "-map", "0:a:0", *picture, "-c:v:0", "copy", "-c:a", "copy", "-movflags", "+faststart"]
        else:
            streams = ["-map", "0:a:0", *picture, *MP3]
        described = ["-metadata", f"title={one.title}", "-metadata", f"artist={one.artist}"]
        await _ffmpeg(*inputs, *streams, *described, "-y", str(partial))
        target = self._target(one, kind)
        shutil.move(partial, target)  # the music may be on another disk
        return target

    def _target(self, one: Download, kind: str) -> Path:
        name = " - ".join(filter(None, (one.artist, one.title)))
        stem = " ".join(_REFUSED.sub(" ", name).split()).strip(".")[:120].strip() or one.id
        plain = self.folder / f"{stem}.{kind}"
        return self.folder / f"{stem} [{one.id}].{kind}" if plain.exists() else plain


def _here(file: Path | None) -> bool:
    return file is not None and file.is_file()


async def _ffmpeg(*arguments: str) -> None:
    await run_tool(["ffmpeg", "-nostdin", "-v", "error", *arguments], CONVERT_TIMEOUT_S)
