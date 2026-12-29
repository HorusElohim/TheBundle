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

"""Finding every track's place on the style tree: files are named and listened to, artists looked up, and the owner has the
last word.

What was heard and learned is kept, so each file and each artist costs its time once.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from bundle.core import logger
from bundle.core.data import Data

from ..analysis import AnalysisError
from . import artists, listen, names, similar, waves
from .discogs import Filed
from .model import SONG_S, Track
from .radio import key_of
from .styles import BY_ID, TREE, Place, by_artists, by_discogs, by_folder, by_title, inside

if TYPE_CHECKING:
    from .library import AudioStore

log = logger.get_logger(__name__)

KEPT_STYLES = 12
SAME_TEMPO = 1.03
LIKE_IT = 5  # songs of its tempo a guess needs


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
    def __init__(self, store: AudioStore, data: Path, artists_url: str, youtube_url: str, catalogue_url: str) -> None:
        self._store, self._data, self._url = store, data, artists_url
        self._name_urls = (youtube_url, catalogue_url)
        self._names = {name.id: name for name in map(names.Name.model_validate_json, store.records("names"))}
        self._filed = {filed.id: filed for filed in map(Filed.model_validate_json, store.records("filed"))}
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

    def grow(self, library: Callable[[], Awaitable[list[Track]]]) -> None:
        """Name the files, listen to those here and look up the artists of the rest, in the background."""
        if not self.growing:
            self.problem = None
            self._work = asyncio.create_task(self._grow(library))

    async def _grow(self, library: Callable[[], Awaitable[list[Track]]]) -> None:
        try:
            async for name in names.find(self._to_name(await library()), *self._name_urls):
                self._store.put("names", [(name.id, name)])
                self._names[name.id] = name
        except (httpx.HTTPError, KeyError, ValueError) as error:
            log.warning("files not named: %s", type(error).__name__)
            self.problem = "Some files could not be named: YouTube or Deezer did not answer. Try again later."
        tracks = await library()  # with the names just found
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

    def _to_name(self, tracks: list[Track]) -> list[Track]:
        """The songs without an artist whose file name nobody looked up yet."""

        def waits(track: Track) -> bool:
            known = self._names.get(track.id)
            return known is None or (track.path is not None and known.file != track.path.stem)

        return [track for track in tracks if names.nameless(track) and track.duration_s >= SONG_S and waits(track)]

    def named(self, track: Track) -> dict[str, str]:
        """The title and artist found for a file rekordbox knows only by its file name."""
        found = self._names.get(track.id)
        known = found is not None and found.artist and names.nameless(track) and track.path and found.file == track.path.stem
        return {"title": found.title, "artist": found.artist} if found and known else {}

    def file(self, found: list[Filed]) -> None:
        """Keep how Discogs files the songs."""
        self._store.put("filed", [(filed.id, filed) for filed in found])
        self._filed |= {filed.id: filed for filed in found}

    def _to_ask(self, tracks: list[Track]) -> list[str]:
        """The artists nobody asked about yet, of the tracks that cannot be listened to."""
        names = (name for track in tracks if track.id not in self._sounds and not track.available for name in track.artists)
        return [name for name in dict.fromkeys(names) if name not in self._artists]

    def place(self, track: Track) -> Place | None:
        if (style := self._choices.get(track.id)) in BY_ID:
            return Place(styles=[(style, 1.0)], basis="owner")
        folder = track.path.parent.name if track.path is not None and track.source == "file" else ""
        kept_in = by_folder(folder) if artists.plain(folder) != artists.plain(track.artist or "") else None
        said = [place for place in self._said(track) if place is not None]
        if kept_in is None:
            return said[0] if said else None
        closer = next((place for one in said if (place := inside(one, kept_in)) is not None), None)
        return Place(styles=closer.styles if closer else [(kept_in, 1.0)], basis="folder")

    def _said(self, track: Track) -> Iterator[Place | None]:
        """What everybody but the owner says about a track, the most reliable first."""
        yield by_title(track.title or "")
        filed = self._filed.get(track.id)
        if filed is not None and filed.song != (track.title, track.artist):  # it has another name by now
            filed = None
        if filed is not None:
            yield by_discogs(filed.styles, "release", track.bpm)
        if (sound := self._sounds.get(track.id)) is not None:
            yield by_discogs(sound.styles, "sound")
        if filed is not None:
            yield by_discogs(filed.artist, "artists", track.bpm)
        yield by_artists([self._artists.get(name, {}) for name in track.artists], track.bpm)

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

    def places(self, songs: list[Track]) -> dict[str, Place]:
        """Every song's place, by its key; the guesses too."""
        places = {key_of(track): place for track in songs if (place := self.place(track)) is not None}
        return places | guess([t for t in songs if key_of(t) not in places], [t for t in songs if key_of(t) in places], places)

    def profile(self, track: Track, place: Place | None) -> similar.Profile:
        """What is known about how a song sounds, to compare it with others."""
        filed, sound = self._filed.get(track.id), self._sounds.get(track.id)
        release = (
            by_discogs(filed.styles, "release", track.bpm) if filed and filed.song == (track.title, track.artist) else None
        )
        return similar.profile(place, release, by_discogs(sound.styles, "sound") if sound else None)

    def view(self, tracks: list[Track]) -> dict[str, Any]:
        """The tree and its songs (blocking: it looks for their files)."""
        songs = [track for track in tracks if track.duration_s >= SONG_S]
        places = self.places(songs)
        away = Counter(track.drive for track in songs if track.drive and track.id not in places)
        return {
            "styles": [style.model_dump(mode="json") for style in TREE],
            "places": {track_id: place.model_dump(mode="json") for track_id, place in places.items()},
            "songs": [track.id for track in songs],
            "away": dict(away),  # songs that wait for their drive, by its name
            "waiting": {
                "names": len(self._to_name(songs)),
                "files": len(self._to_hear(songs)),
                "artists": len(self._to_ask(songs)),
            },
            "grown": self.grown,
            "growing": self.growing,
            "problem": self.problem,
        }


def guess(lost: list[Track], placed: list[Track], places: dict[str, Place]) -> dict[str, Place]:
    """For songs nothing is known about: the usual style of the owner's songs from the same source at the same tempo."""
    found: dict[str, Place] = {}
    for track in lost:
        votes: Counter[str] = Counter()
        near = [
            other
            for other in placed
            if other.source == track.source and other.bpm and track.bpm and _apart(other.bpm, track.bpm) <= SAME_TEMPO
        ]
        for other in near:
            votes.update({places[key_of(other)].styles[0][0]: 1})
        if len(near) >= LIKE_IT:
            found[key_of(track)] = Place(styles=[(votes.most_common(1)[0][0], 1.0)], basis="guess")
    return found


def _apart(one: float, other: float) -> float:
    """How far two tempos are from each other, as a factor; half and double count as the same."""
    return min(max(one, close) / min(one, close) for close in (other, other * 2, other / 2))
