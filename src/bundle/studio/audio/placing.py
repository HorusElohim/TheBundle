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

"""Finding every track's place on the style tree: files are listened to, artists looked up, and the owner has the last word.

What was heard and learned is kept, so each file and each artist costs its time once.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from bundle.core import logger
from bundle.core.data import Data

from ..analysis import AnalysisError
from . import artists, listen, waves
from .model import SONG_S, Track
from .styles import BY_ID, TREE, Place, by_artists, by_sound, by_title

if TYPE_CHECKING:
    from .library import AudioStore

log = logger.get_logger(__name__)

KEPT_STYLES = 12


class Sound(Data):
    """How strongly each style sounds in a file."""

    id: str
    path: Path
    modified_ns: int
    styles: dict[str, float]


class Artist(Data):
    id: str  # the name, as the library writes it
    genres: dict[str, int]


class Choice(Data):
    """The style the owner says a track is."""

    id: str
    style: str


class Placing:
    def __init__(self, store: AudioStore, data: Path, artists_url: str) -> None:
        self._store, self._data, self._url = store, data, artists_url
        self._sounds = {sound.id: sound for sound in map(Sound.model_validate_json, store.records("sounds"))}
        self._artists = {artist.id: artist.genres for artist in map(Artist.model_validate_json, store.records("artists"))}
        self._choices = {choice.id: choice.style for choice in map(Choice.model_validate_json, store.records("choices"))}
        self._listener: listen.Listener | None = None
        self._work: asyncio.Task[None] | None = None
        self._undecodable: set[str] = set()
        self.problem: str | None = None

    @property
    def grown(self) -> bool:
        """Whether the owner has let Studio listen and look up before."""
        return bool(self._sounds or self._artists)

    @property
    def growing(self) -> bool:
        return self._work is not None and not self._work.done()

    def close(self) -> None:
        if self._work is not None:
            self._work.cancel()

    def grow(self, tracks: list[Track]) -> None:
        """Listen to the files here and look up the artists of the rest, in the background."""
        if not self.growing:
            self.problem = None
            self._work = asyncio.create_task(self._grow(tracks))

    async def _grow(self, tracks: list[Track]) -> None:
        silent = await asyncio.to_thread(self._to_hear, tracks)
        results = await asyncio.gather(self._look_up(self._to_ask(tracks)), self._listen(silent), return_exceptions=True)
        for error in results:
            if isinstance(error, listen.ListenerUnavailable):
                self.problem = str(error)
            elif isinstance(error, httpx.HTTPError):
                log.warning("artists not looked up: %s", type(error).__name__)
                self.problem = "MusicBrainz is busy, so some artists are still missing. Try again later."
            elif isinstance(error, BaseException):
                raise error

    async def _listen(self, tracks: list[Track]) -> None:
        if tracks and self._listener is None:
            self._listener = await asyncio.to_thread(listen.Listener, self._data / "models")
        for track in tracks:
            if track.path is None or self._listener is None or not track.path.is_file():  # its drive was unplugged meanwhile
                continue
            modified = track.path.stat().st_mtime_ns
            try:
                pcm = (await waves.decode(track.path, 1, rate=listen.RATE))[:, 0]
            except AnalysisError as error:
                log.warning("track %s not decoded: %s", track.id, error)
                self._undecodable.add(track.id)
                continue
            heard = await asyncio.to_thread(self._listener.hear, pcm)
            styles = dict(sorted(heard.items(), key=lambda entry: -entry[1])[:KEPT_STYLES])
            sound = Sound(id=track.id, path=track.path, modified_ns=modified, styles=styles)
            self._store.put("sounds", [(sound.id, sound)])
            self._sounds[sound.id] = sound

    async def _look_up(self, names: list[str]) -> None:
        async for found in artists.genres(names, self._url):
            self._store.put("artists", [(name, Artist(id=name, genres=given)) for name, given in found.items()])
            self._artists |= found

    def _to_hear(self, tracks: list[Track]) -> list[Track]:
        """The songs here whose file was not listened to yet, or has changed."""

        def waits(track: Track) -> bool:
            if track.duration_s < SONG_S or track.id in self._undecodable or track.path is None or not track.path.is_file():
                return False
            sound = self._sounds.get(track.id)
            return sound is None or (sound.path, sound.modified_ns) != (track.path, track.path.stat().st_mtime_ns)

        return [track for track in tracks if waits(track)]

    def _to_ask(self, tracks: list[Track]) -> list[str]:
        """The artists nobody asked about yet, of the tracks that cannot be listened to."""
        names = (name for track in tracks if track.id not in self._sounds and not track.available for name in track.artists)
        return [name for name in dict.fromkeys(names) if name not in self._artists]

    def place(self, track: Track) -> Place | None:
        if (style := self._choices.get(track.id)) in BY_ID:
            return Place(styles=[(style, 1.0)], basis="owner")
        if track.title and (place := by_title(track.title)) is not None:
            return place
        if (sound := self._sounds.get(track.id)) is not None and (place := by_sound(sound.styles)) is not None:
            return place
        return by_artists([self._artists.get(name, {}) for name in track.artists], track.bpm)

    def choose(self, track_id: str, style: str | None) -> None:
        """The owner's word on a track; None goes back to what Studio found."""
        if style is None:
            self._store.drop("choices", track_id)
            self._choices.pop(track_id, None)
        else:
            self._store.put("choices", [(track_id, Choice(id=track_id, style=style))])
            self._choices[track_id] = style

    def forget_artists(self) -> None:
        for name in self._artists:
            self._store.drop("artists", name)
        self._artists = {}

    def view(self, tracks: list[Track]) -> dict[str, Any]:
        """The tree and its songs (blocking: it looks for their files)."""
        songs = [track for track in tracks if track.duration_s >= SONG_S]
        places = {track.id: place for track in songs if (place := self.place(track)) is not None}
        away = Counter(track.drive for track in songs if track.drive and track.id not in places)
        return {
            "styles": [style.model_dump(mode="json") for style in TREE],
            "places": {track_id: place.model_dump(mode="json") for track_id, place in places.items()},
            "songs": [track.id for track in songs],
            "away": dict(away),  # songs that wait for their drive, by its name
            "waiting": {"files": len(self._to_hear(songs)), "artists": len(self._to_ask(songs))},
            "grown": self.grown,
            "growing": self.growing,
            "problem": self.problem,
        }
