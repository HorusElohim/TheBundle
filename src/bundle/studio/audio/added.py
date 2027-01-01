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

"""Songs the owner puts into one folder, bought or their own: they join the library without rekordbox."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bundle.core import logger
from bundle.core.data import Data

from ..analysis import AnalysisError, run_tool
from . import names
from .model import Track

if TYPE_CHECKING:
    from .library import AudioStore

log = logger.get_logger(__name__)

FOLDER = "New songs"
SOUND = {".mp3", ".m4a", ".aac", ".aif", ".aiff", ".wav", ".flac"}
SETTLED_S = 2.0  # a file changed more recently may still be arriving


class Song(Data):
    id: str
    path: Path
    modified_ns: int
    title: str
    artist: str = ""
    duration_s: float = 0


class Added:
    def __init__(self, store: AudioStore, music: Path) -> None:
        self._store, self.folder = store, music / FOLDER
        self._songs = {song.id: song for song in map(Song.model_validate_json, store.records("added"))}
        self._reading = asyncio.Lock()

    def tracks(self) -> list[Track]:
        return [
            Track(id=song.id, title=song.title, artist=song.artist or None, duration_s=song.duration_s, path=song.path)
            for song in self._songs.values()
            if song.duration_s
        ]

    async def scan(self) -> bool:
        """Look for files that came or went; whether there were any."""
        async with self._reading:
            here = await asyncio.to_thread(self._files)
            gone = self._songs.keys() - here.keys()
            for key in gone:
                self._store.drop("added", key)
                del self._songs[key]
            fresh = [key for key, (_, at) in here.items() if key not in self._songs or self._songs[key].modified_ns != at]
            for key in fresh:
                song = await self._read(key, *here[key])
                self._store.put("added", [(key, song)])
                self._songs[key] = song
            return bool(gone or fresh)

    def _files(self) -> dict[str, tuple[Path, int]]:
        found = {}
        for path in self.folder.rglob("*") if self.folder.is_dir() else ():
            if path.suffix.lower() in SOUND and not path.name.startswith(".") and path.is_file():
                changed = path.stat().st_mtime_ns
                if time.time() - path.stat().st_ctime >= SETTLED_S:
                    found[f"added-{hashlib.sha256(str(path).encode()).hexdigest()[:20]}"] = (path, changed)
        return found

    async def _read(self, key: str, path: Path, modified_ns: int) -> Song:
        """Its name from its tags, else from the file name; without a length it is no sound, and stays out."""
        known: dict[str, Any] = {}
        try:
            show = ["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags:stream_tags", "-of", "json"]
            answer = json.loads((await run_tool([*show, str(path)], 30))[0])
            known = answer.get("format", {})
        except (AnalysisError, ValueError) as error:
            log.warning("a file in %s is not read: %s", FOLDER, error)
        tags = {name.lower(): value for name, value in known.get("tags", {}).items()}
        title, artist = names.of_video({"id": path.stem, "title": path.stem})
        return Song(
            id=key,
            path=path,
            modified_ns=modified_ns,
            title=tags.get("title") or title,
            artist=tags.get("artist") or artist,
            duration_s=float(known.get("duration") or 0),
        )
