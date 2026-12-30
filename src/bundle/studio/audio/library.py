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

"""The audio section's service: rekordbox's library as read, with what the owner prepared in Studio beside it.

rekordbox stays the owner of the library: Studio reads a copy, keeps its own cues, edits and practice in
`<data>/audio/audio.sqlite3`, and writes only new files, in the owner's Studio music folder.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import random
import re
import sqlite3
import statistics
import sys
import unicodedata
import uuid
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx

from bundle.core import logger
from bundle.core.data import Data, Field

from ..analysis import AnalysisError, run_tool
from ..jobs import now
from . import coach, exports, grid, keys, matching, sections, similar, waves
from .added import Added
from .downloads import PREFIX, Downloads
from .listenbrainz import ListenBrainz
from .model import SONG_S, Analysis, Collection, Cue, Track
from .pipeline import Pipeline
from .placing import Placing
from .radio import Map, Mix, Radio, key_of
from .rekordbox import RekordboxUnavailable, library_xml, read_analysis, read_collection, read_wave, stamp
from .spotify import Spotify, SpotifyError
from .styles import BY_ID
from .workers import Workers

if TYPE_CHECKING:
    from ..hub import StudioSettings

log = logger.get_logger(__name__)

MAX_EDIT_S = 20 * 60
LIKE_IT = 4  # library songs that stand in for one whose artist nobody knows
NOT_HERE = "The file is not on this computer right now. Plug in the drive that holds it and try again."


class AudioError(Exception):
    """An audio request Studio refuses; `status` is the HTTP status that says why."""

    status = 422


class AudioNotFound(AudioError):
    status = 404


class AudioConflict(AudioError):
    status = 409


def _analysed(track: Track) -> bool:
    """Whether rekordbox has analysed it."""
    return track.analysis_file is not None and track.analysis_file.is_file()


class CueSheet(Data):
    """The cues of one track as the owner wants them, in place of rekordbox's until exported and imported there."""

    track: str
    cues: list[Cue] = Field(max_length=64)
    updated_at: datetime = Field(default_factory=now)


class Edit(Data):
    """A new version of a track, cut on its grid; its waveform is the file `<id>.wave` beside the store."""

    id: str
    origin: str
    title: str
    artist: str | None
    bpm: float | None
    key: str | None
    camelot: str | None
    duration_s: float
    path: Path
    analysis: Analysis
    cues: list[Cue]
    created_at: datetime = Field(default_factory=now)

    def track(self) -> Track:
        described = {"Name": self.title, "Artist": self.artist, "Tonality": self.key}
        shared = self.model_dump(include={"id", "title", "artist", "bpm", "key", "camelot", "duration_s", "path"})
        details = {name: value for name, value in described.items() if value}
        return Track(**shared, cues=self.cues, source="edit", details=details)


class Heard(Data):
    """Studio's own analysis of a file rekordbox has not analysed; its waveform is the file `<id>.wave` beside the store."""

    id: str
    path: Path
    modified_ns: int
    analysis: Analysis

    @property
    def bpm(self) -> float | None:
        return round(statistics.median(self.analysis.tempos), 2) if self.analysis.tempos else None


class Attempt(Data):
    id: str
    at: datetime
    check: coach.Check
    grade: coach.Grade


class Seed(Data):
    """A song to find similar ones for: one of the library by its id, or one of Spotify's catalogue."""

    track: str | None = Field(default=None, max_length=80)
    spotify_id: str | None = Field(default=None, pattern=r"^[0-9A-Za-z]{22}$")
    title: str = Field(default="", max_length=300)
    artist: str = Field(default="", max_length=300)
    duration_s: float = Field(default=0, ge=0)


class Chosen(Seed):
    note: str = Field(default="", max_length=300)  # why it is in the playlist, for rekordbox's comments


class Crate(Data):
    """A playlist made in Studio. Its files go to rekordbox with each export."""

    id: str  # its name: making it again replaces it
    songs: list[Chosen]
    created_at: datetime = Field(default_factory=now)


class AudioStore:
    """What the audio section keeps: one SQLite table each, the typed record as JSON."""

    TABLES = (
        "sheets",
        "edits",
        "attempts",
        "heard",
        "sounds",
        "artists",
        "choices",
        "identities",
        "company",
        "names",
        "filed",
        "crates",
        "started",
        "downloads",
        "added",
        "runs",
    )

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        for table in self.TABLES:
            self._db.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, record TEXT NOT NULL)")

    def close(self) -> None:
        self._db.close()

    def put(self, table: str, records: Iterable[tuple[str, Data]]) -> None:
        self._db.execute("BEGIN IMMEDIATE")
        self._db.executemany(
            f"INSERT INTO {table} VALUES (?, ?) ON CONFLICT (id) DO UPDATE SET record = excluded.record",
            [(key, record.model_dump_json()) for key, record in records],
        )
        self._db.execute("COMMIT")

    def drop(self, table: str, key: str) -> None:
        self._db.execute(f"DELETE FROM {table} WHERE id = ?", (key,))

    def records(self, table: str) -> list[str]:
        """Oldest first."""
        return [row[0] for row in self._db.execute(f"SELECT record FROM {table} ORDER BY rowid")]


class AudioService:
    REFUSALS = (AudioError, AudioConflict, AudioNotFound)  # whose words are for the owner

    def __init__(
        self,
        rekordbox: Path,
        data: Path,
        music: Path,
        spotify: Spotify,
        artists_url: str,
        listenbrainz: ListenBrainz,
        name_urls: tuple[str, str],
    ) -> None:
        self.rekordbox, self.data, self.music, self.spotify = rekordbox, data, music, spotify
        self._store = AudioStore(data / "audio.sqlite3")
        self.placing = Placing(self._store, data, artists_url, *name_urls)
        self.radio = Radio(self._store, spotify, listenbrainz)
        self.workers = Workers()
        self.downloads, self.added = Downloads(self._store, data, music, self.workers), Added(self._store, music)
        self._sheets = {sheet.track: sheet for sheet in map(CueSheet.model_validate_json, self._store.records("sheets"))}
        self._edits = {edit.id: edit for edit in map(Edit.model_validate_json, self._store.records("edits"))}
        self._crates = {crate.id: crate for crate in map(Crate.model_validate_json, self._store.records("crates"))}
        self._heard = {heard.id: heard for heard in map(Heard.model_validate_json, self._store.records("heard"))}
        self._unheard: set[str] = set()  # could not be decoded; not tried again until a restart
        self._hearing: dict[str, asyncio.Lock] = {}  # by track: heard once, whoever asks
        self._listener = None
        self._collection, self._stamp = Collection(), None
        self._phraseless: set[str] = set()  # tried by prepare_all, with nothing to suggest
        self._analyses: dict[tuple[Path, int], Analysis] = {}
        self._alignments: dict[tuple[Path, int], waves.Alignment] = {}
        self._reading, self._decoding = asyncio.Lock(), asyncio.Semaphore(2)
        self.pipeline = Pipeline(self)

    @classmethod
    def from_settings(cls, settings: StudioSettings) -> AudioService:
        data = settings.data_dir / "audio"
        urls = (settings.spotify_api_url, settings.spotify_accounts_url, settings.spotify_titles_url)
        spotify = Spotify(data / "spotify.json", *urls)
        return cls(
            settings.rekordbox_dir,
            data,
            settings.music_dir,
            spotify,
            settings.musicbrainz_url,
            ListenBrainz(settings.listenbrainz_url),
            (settings.youtube_url, settings.deezer_url),
        )

    def records(self, table: str) -> list[str]:
        return self._store.records(table)

    def keep_record(self, table: str, key: str, record: Data) -> None:
        self._store.put(table, [(key, record)])

    def drop_record(self, table: str, key: str) -> None:
        self._store.drop(table, key)

    def close(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
        self.pipeline.close()
        self.downloads.close()
        self.placing.close()
        self.radio.close()
        self._store.close()

    # The library

    async def collection(self) -> Collection:
        """rekordbox's library, read again only after rekordbox saved it."""
        async with self._reading:
            current = await asyncio.to_thread(stamp, self.rekordbox)
            if current != self._stamp or not current:
                self._collection = await asyncio.to_thread(read_collection, self.rekordbox)
                self._stamp = current
        return self._collection

    async def tracks(self) -> dict[str, Track]:
        """Every track with its name and the owner's own cues: rekordbox's, then Studio's edits, downloads and the
        songs put into its folder."""
        try:
            read = (await self.collection()).tracks
        except RekordboxUnavailable:
            read = {}
        known = {unicodedata.normalize("NFC", str(track.path)) for track in read.values() if track.path is not None}
        fetched = [
            track
            for track in [*self.downloads.tracks(), *self.added.tracks()]
            if unicodedata.normalize("NFC", str(track.path)) not in known
        ]  # one imported in rekordbox is rekordbox's
        edits = [edit.track() for edit in self._edits.values()]
        return {track.id: self._named(track) for track in [*read.values(), *edits, *fetched]}

    def _named(self, track: Track) -> Track:
        changes: dict[str, Any] = dict(self.placing.named(track))
        if track.spotify_id and (name := self.spotify.account.names.get(track.spotify_id)):
            changes["title"], changes["artist"] = name[0], name[1] or None
        if (sheet := self._sheets.get(track.id)) is not None:
            changes["cues"] = sheet.cues
        if track.bpm is None and (heard := self._heard.get(track.id)) is not None and heard.path == track.path:
            changes["bpm"], changes["estimated"] = heard.bpm, True
        return track.model_copy(update=changes) if changes else track

    async def track(self, track_id: str) -> Track:
        if (track := (await self.tracks()).get(track_id)) is None:
            raise AudioNotFound(f"No track {track_id} in the library.")
        return track

    def view(self, track: Track) -> dict[str, Any]:
        return {
            **track.model_dump(mode="json", exclude={"cues"}),
            "cues": len(track.cues),
            "available": track.available,
            "drive": track.drive,  # where to look for a file not here
            "prepared": track.id in self._sheets,
            "cover": self._cover_address(track),
        }

    @staticmethod
    def _cover_address(track: Track) -> str | None:
        """Where a page finds the track's cover; Spotify's show only by its own address (`Spotify.cover`)."""
        if track.cover_file is not None and track.cover_file.is_file():
            return f"/api/audio/tracks/{quote(track.id, safe='')}/cover"
        return f"/api/audio/covers/{track.spotify_id}" if track.spotify_id else None

    def cover(self, track: Track, large: bool) -> Path:
        if track.cover_file is None or not track.cover_file.is_file():
            raise AudioNotFound("This track has no cover.")
        small = track.cover_file.with_name(f"{track.cover_file.stem}_m{track.cover_file.suffix}")  # rekordbox keeps both
        return track.cover_file if large or not small.is_file() else small

    async def overview(self) -> dict[str, Any]:
        problem = None
        try:
            await self.collection()
        except RekordboxUnavailable as error:
            problem = str(error)
        tracks = await self.tracks()
        views = await asyncio.to_thread(lambda: [self.view(track) for track in tracks.values()])
        return {
            "rekordbox": {"connected": problem is None, "problem": problem},
            "spotify": {
                "connected": self.spotify.connected,
                "problem": self.spotify.problem,
                "client_id": self.spotify.account.client_id,
                "reads_playlists": self.spotify.reads_playlists,
                "makes_playlists": self.spotify.makes_playlists,
                "playlists": [playlist.model_dump() for playlist in self.spotify.account.playlists],
            },
            "tracks": views,
            "listening": len(self._to_hear(tracks)),
            "to_prepare": len(self._unprepared(tracks)),
            "prepared": sum(view["prepared"] or view["source"] == "edit" for view in views),
        }

    async def learn_names(self) -> None:
        tracks = await self.tracks()
        await self.spotify.learn_names([track.spotify_id for track in tracks.values() if track.spotify_id])

    async def playlist(self, playlist_id: str) -> list[dict[str, Any]]:
        """A Spotify playlist in its order: with rekordbox's tempo and key where it has the track, by name where not."""
        try:
            entries = await self.spotify.playlist(playlist_id)
        except SpotifyError as error:
            raise AudioConflict(str(error)) from error
        except httpx.HTTPError as error:
            raise AudioConflict("Spotify did not answer. Try again in a moment.") from error
        known = {track.spotify_id: track for track in (await self.tracks()).values() if track.spotify_id}

        def named(spotify_id: str, seconds: float) -> Track:
            """A track rekordbox has never loaded: it has a name, and no id, tempo or key here."""
            title, artist = self.spotify.account.names[spotify_id]
            return Track(id="", title=title, artist=artist, duration_s=seconds, source="spotify", spotify_id=spotify_id)

        return [self.view(known.get(key) or named(key, seconds)) for key, seconds in entries]

    async def preview(self, track_id: str) -> dict[str, Any]:
        """Resolve an offline row on demand. A Spotify reference never makes a file available to a deck."""
        track = await self.track(track_id)
        if track.available or track.spotify_id:
            return self.view(track)
        await self.added.scan()
        tracks = await self.tracks()
        match = await asyncio.to_thread(
            lambda: matching.Files(tracks.values()).find(track.title or "", track.artist or "", track.duration_s)
        )
        if match and match.available:
            return self.view(match)
        try:
            spotify_id = await self.radio.on_spotify(track)
        except (SpotifyError, httpx.HTTPError) as error:
            raise AudioConflict("Spotify could not look up this track. Check the connection on Music.") from error
        if not spotify_id:
            reason = f"Connect {track.drive}" if track.drive else "Restore the missing file"
            raise AudioConflict(f"{reason} to play this track. No Spotify match is available.")
        return {**self.view(track), "spotify_id": spotify_id}

    async def playlist_files(self, playlist_id: str) -> list[dict[str, Any]]:
        """Keep the playlist intact and offer the owner's file beside each song, without starting an export."""
        songs = await self.playlist(playlist_id)
        await self.added.scan()
        tracks = await self.tracks()

        def recover() -> list[dict[str, Any]]:
            files = matching.Files(tracks.values())
            for song in songs:
                track = files.find(song["title"] or "", song["artist"] or "", song["duration_s"])
                song["local"] = self.view(track) if track else None
            return songs

        return await asyncio.to_thread(recover)

    async def disconnect_spotify(self) -> None:
        """Forget the account and all it gave, and what was looked up with it."""
        await self.pipeline.forget_spotify()
        self.spotify.disconnect()
        self.placing.forget_artists()
        self.radio.forget()

    # The radio

    async def _all_music(self) -> list[Track]:
        """The library and the Liked Songs rekordbox never loaded, each song once."""
        tracks = list((await self.tracks()).values())
        known = {track.spotify_id for track in tracks}
        names = self.spotify.account.names
        liked = [
            Track(id="", title=names[key][0], artist=names[key][1], duration_s=seconds, source="spotify", spotify_id=key)
            for key, seconds in self.spotify.account.liked
            if key not in known and key in names
        ]
        return [track for track in tracks if track.source != "edit"] + liked

    async def radio_map(self) -> dict[str, Any]:
        """The map. Once the owner has asked for it, new songs join by themselves."""
        tracks = await self._all_music()
        view = self.radio.view(tracks)
        if view["started"] and not view["problem"] and view["waiting"]:
            self.radio.learn(tracks)
        songs = await asyncio.to_thread(lambda: {key_of(track): self.view(track) for track in tracks})
        account = {"makes_playlists": self.spotify.makes_playlists, "problem": self.spotify.problem}
        return {**view, "learning": self.radio.learning, "songs": songs, "spotify": account}

    async def learn_radio(self) -> None:
        self.radio.learn(await self._all_music())

    async def mix(self, seeds: list[str], new: float, count: int, first: str | None) -> Mix:
        try:
            return await self.radio.mix(await self._all_music(), seeds, new, count, first)
        except SpotifyError as error:
            raise AudioConflict(str(error)) from error
        except httpx.HTTPError as error:
            raise AudioConflict("The radio got no answer. Try again in a moment.") from error

    async def make_playlist(self, name: str, tracks: list[str]) -> str:
        try:
            return await self.spotify.make_playlist(name, tracks, "Made with the radio of TheBundle Studio.")
        except SpotifyError as error:
            raise AudioConflict(str(error)) from error
        except httpx.HTTPError as error:
            raise AudioConflict(
                "Spotify did not answer. Look in Spotify whether the playlist is there, then try again."
            ) from error

    # Similar songs, and playlists of them

    async def find_songs(self, words: str) -> list[dict[str, Any]]:
        """Songs in Spotify's catalogue, for a search that goes beyond the library."""
        if not self.spotify.connected:
            return []
        try:
            songs = await self.spotify.search(words)
        except SpotifyError as error:
            raise AudioConflict(str(error)) from error
        except httpx.HTTPError as error:
            raise AudioConflict("Spotify did not answer. Try again in a moment.") from error
        return [
            {"spotify_id": song.id, "title": song.title, "artist": ", ".join(song.artists), "duration_s": song.duration_s}
            for song in songs
        ]

    def _seed(self, seed: Seed, library: dict[str, Track]) -> Track:
        if seed.track is not None:
            if seed.track not in library:
                raise AudioNotFound(f"No track {seed.track} in the library.")
            return library[seed.track]
        if seed.spotify_id is None or not seed.title:
            raise AudioError("Choose a song first.")
        owned = (track for track in library.values() if track.spotify_id == seed.spotify_id)
        named = {"title": seed.title, "artist": seed.artist, "duration_s": seed.duration_s}
        return next(owned, None) or Track(id="", source="spotify", spotify_id=seed.spotify_id, **named)

    async def similar(self, seeds: list[Seed], count: int, new: float) -> similar.Cluster:
        """`count` songs like the seeds, about `new` (0 to 1) of them not in the library."""
        music = [track for track in await self._all_music() if track.title and (track.duration_s >= SONG_S or not track.id)]
        library = {key_of(track): track for track in music}
        picked = list({key_of(track): track for track in (self._seed(seed, library) for seed in seeds)}.values())
        problem = await self._meet(picked)
        known = self.radio.map([*music, *(track for track in picked if key_of(track) not in library)])
        places = self.placing.places(music)
        for track in picked:
            if key_of(track) not in places and (place := similar.borrowed(known, similar.people(known, track), places)):
                places[key_of(track)] = place
        profiles = {key_of(track): self.placing.profile(track, places.get(key_of(track))) for track in [*music, *picked]}
        own = await asyncio.to_thread(similar.own_songs, picked, music, known, places, profiles, count)
        found: list[similar.Near] = []
        if wanted := round(count * new):
            known, circles = await self._circles(picked, own, library)
            try:
                picks = await self.radio.around(known, [circle.close for circle in circles], wanted)
                found = similar.new_songs(picks, picked, circles, known, places)
            except SpotifyError as error:
                problem = str(error)
            except httpx.HTTPError:
                problem = "Spotify did not answer, so this is only your own music. Try again in a moment."
        head = [similar.near(track, places.get(key_of(track)), []) for track in picked]
        return similar.Cluster(picked=head, songs=[*own[: count - len(found)], *found], problem=problem)

    async def _meet(self, tracks: list[Track]) -> str | None:
        """Learn who the artists are played next to; returns what went wrong."""
        try:
            await self.radio.meet(tracks)
        except (httpx.HTTPError, KeyError, ValueError) as error:
            log.warning("artists not learned: %s", type(error).__name__)
            return "ListenBrainz did not answer, so new music may be missing. Try again in a moment."
        return None

    async def _circles(
        self, picked: list[Track], own: list[similar.Near], library: dict[str, Track]
    ) -> tuple[Map, list[similar.Circle]]:
        """The artists to look for new songs by, for each picked song. Where nobody knows whom its artists are played next
        to, those of the library songs most like it stand in."""
        everything = list(({key_of(track): track for track in picked} | library).values())
        known = self.radio.map(everything)
        company = [
            {other: known.names[artist] for artist in similar.people(known, track) for other in self.radio.company(artist)}
            for track in picked
        ]
        stand_ins: list[list[Track]] = [[] for _ in picked]
        for at, others in enumerate(company):
            if not others:
                closest = sorted((song for song in own if song.track), key=lambda song, at=at: -song.close[at])[:LIKE_IT]
                stand_ins[at] = [library[song.track] for song in closest if song.track and library[song.track].artist]
        if lookup := list(itertools.chain(*stand_ins)):
            await self._meet(lookup)
            known = self.radio.map(everything)
        circles = [
            similar.circle(known, similar.people(known, track), others, [similar.people(known, song)[0] for song in songs])
            for track, others, songs in zip(picked, company, stand_ins, strict=True)
        ]
        return known, circles

    async def make_crate(self, name: str, about: str, songs: list[Chosen], file: str) -> dict[str, Any]:
        """A playlist twice, because rekordbox takes notes and cues for files only: all songs in the owner's Spotify, which
        rekordbox shows too, and the files with cues, style and notes in the XML library `file`."""
        library = await self.tracks()
        files = [song for song in songs if song.track in library and library[song.track].source != "spotify"]
        answer: dict[str, Any] = {"spotify": None, "rekordbox": None, "problem": None}
        if files:
            self._crates[name] = Crate(id=name, songs=songs)
            self._store.put("crates", [(name, self._crates[name])])
            answer["rekordbox"] = await self.export([f"studio:{name}"], file)
        try:
            known = [song for song in songs if song.spotify_id or song.track in library]
            ids = [song.spotify_id or await self.radio.on_spotify(library[song.track or ""]) for song in known]
            if found := list(dict.fromkeys(filter(None, ids))):
                url = await self.spotify.make_playlist(name, found, about)
                answer["spotify"] = {"url": url, "songs": len(found), "missing": len(songs) - len(found)}
        except SpotifyError as error:
            answer["problem"] = str(error)
        except httpx.HTTPError:
            answer["problem"] = "Spotify did not answer. Look there whether the playlist exists before trying again."
        return answer

    # The style tree

    async def styles(self) -> dict[str, Any]:
        """The tree with the library on it. Once the owner has grown it, new songs join by themselves."""
        tracks = list((await self.tracks()).values())
        view = await asyncio.to_thread(self.placing.view, tracks)
        if view["grown"] and not view["problem"] and any(view["waiting"].values()):
            self.placing.grow(self._library)
        return {**view, "growing": self.placing.growing}

    async def grow_styles(self) -> None:
        self.placing.grow(self._library)

    async def _library(self) -> list[Track]:
        return list((await self.tracks()).values())

    async def choose_style(self, track_id: str, style: str | None) -> None:
        await self.track(track_id)
        if style is not None and style not in BY_ID:
            raise AudioError(f"The tree has no style {style}.")
        self.placing.choose(track_id, style)

    # One track

    def analysis(self, track: Track) -> Analysis:
        """The grid and phrases (blocking: it reads rekordbox's analysis files)."""
        if (edit := self._edits.get(track.id)) is not None:
            return edit.analysis
        if track.analysis_file is None or not track.analysis_file.is_file():
            return self._sectioned(track) if track.id in self._heard else Analysis()
        key = (track.analysis_file, track.analysis_file.stat().st_mtime_ns)
        if key not in self._analyses:
            self._analyses[key] = read_analysis(track)
        return self._analyses[key]

    def _sectioned(self, track: Track) -> Analysis:
        """Studio's own grid, with the sections it finds in the waveform."""
        heard = self._heard[track.id]
        key = (heard.path, heard.modified_ns)
        if key not in self._analyses:
            found = sections.phrases(self.wave(track), heard.analysis)
            self._analyses[key] = heard.analysis.model_copy(update={"phrases": found})
        return self._analyses[key]

    def analysed(self, track: Track) -> bool:
        """Whether rekordbox knows its beat and phrases."""
        return _analysed(track)

    def wave(self, track: Track) -> bytes:
        if track.id in self._edits or (track.id in self._heard and not _analysed(track)):
            file = self.data / f"{track.id}.wave"
            return file.read_bytes() if file.is_file() else b""
        return read_wave(track)

    async def detail(self, track_id: str) -> dict[str, Any]:
        """Everything a track's page and a practice deck draw, but the waveform and the sound."""
        await self.hear(await self.track(track_id))
        tracks = await self.tracks()
        track = await self.track(track_id)
        analysis = await asyncio.to_thread(self.analysis, track)
        return {
            **self.view(track),
            "cues": [cue.model_dump(mode="json") for cue in track.cues],
            "analysis": analysis.model_dump(mode="json"),
            "suggested": [cue.model_dump(mode="json") for cue in coach.suggest_cues(analysis)],
            "matches": [
                {**match.model_dump(mode="json"), "track": self.view(tracks[match.track])}
                for match in coach.matches(track, tracks.values())
            ],
        }

    def file(self, track: Track) -> Path:
        if track.source == "spotify":
            raise AudioConflict("Spotify does not let other apps mix its music, so it cannot go on a deck here.")
        if track.path is None or not track.path.is_file():
            raise AudioConflict(NOT_HERE)
        return track.path

    async def alignment(self, track: Track) -> waves.Alignment:
        """How far the heard beats sit from the grid, measured once per file."""
        file = self.file(track)
        await self.hear(track)
        key = (file, file.stat().st_mtime_ns)
        if key not in self._alignments:
            beats = (await asyncio.to_thread(self.analysis, track)).beats
            async with self._decoding:
                try:
                    self._alignments[key] = await waves.measure_alignment(file, beats)
                except AnalysisError as error:
                    log.warning("track %s not decoded: %s", track.id, error)
                    raise AudioError("This file cannot be decoded. It may be damaged.") from error
        return self._alignments[key]

    # Files rekordbox has not analysed

    def _to_hear(self, tracks: dict[str, Track]) -> list[Track]:
        return [track for track in tracks.values() if self._needs_hearing(track)]

    def _needs_hearing(self, track: Track) -> bool:
        if track.source != "file" or track.duration_s < SONG_S or track.id in self._unheard or _analysed(track):
            return False
        if track.path is None or not track.path.is_file():
            return False
        heard = self._heard.get(track.id)
        return heard is None or (heard.path, heard.modified_ns) != (track.path, track.path.stat().st_mtime_ns)

    async def hear(self, track: Track) -> None:
        """Find the beats and waveform of a file rekordbox has not analysed, once; some seconds."""
        if not self._needs_hearing(track):
            return
        async with self._hearing.setdefault(track.id, asyncio.Lock()), self.workers.beat:
            if track.path is None or not self._needs_hearing(track):  # heard while this waited
                return
            modified = track.path.stat().st_mtime_ns
            try:
                pcm = await grid.listen(track.path)
            except AnalysisError as error:
                log.warning("track %s not decoded: %s", track.id, error)
                self._unheard.add(track.id)
                return
            analysis, wave = await asyncio.to_thread(lambda: (grid.beat_grid(pcm), grid.waveform(pcm)))
            (self.data / f"{track.id}.wave").write_bytes(wave)
            heard = Heard(id=track.id, path=track.path, modified_ns=modified, analysis=analysis)
            self._store.put("heard", [(heard.id, heard)])
            self._heard[heard.id] = heard

    def start_hearing(self) -> None:
        """Hear every file that waits for it, one after the other, while the owner goes on."""
        if self._listener is None or self._listener.done():
            self._listener = asyncio.create_task(self._hear_all())

    async def _hear_all(self) -> None:
        for track in await asyncio.to_thread(self._to_hear, await self.tracks()):
            await self.hear(track)

    # Preparing

    async def set_cues(self, track_id: str, cues: list[Cue]) -> None:
        track = await self.track(track_id)
        if track.source == "spotify":
            raise AudioConflict("rekordbox takes no cues back for Spotify tracks. Set them there.")
        pads = [cue.hot for cue in cues if cue.hot is not None]
        if len(pads) != len(set(pads)):
            raise AudioError("Two cues share a pad.")
        if any(cue.t > track.duration_s + 1 or (cue.end is not None and cue.end <= cue.t) for cue in cues):
            raise AudioError("A cue lies outside the track.")
        self._keep([CueSheet(track=track_id, cues=sorted(cues, key=lambda cue: cue.t))])

    def _keep(self, sheets: list[CueSheet]) -> None:
        self._store.put("sheets", [(sheet.track, sheet) for sheet in sheets])
        self._sheets |= {sheet.track: sheet for sheet in sheets}

    async def forget_cues(self, track_id: str) -> None:
        """Back to rekordbox's own cues."""
        self._store.drop("sheets", track_id)
        self._sheets.pop(track_id, None)

    def _unprepared(self, tracks: dict[str, Track]) -> list[Track]:
        """Files with a beat that nobody has set a cue in yet, here or in rekordbox."""
        return [
            track
            for track in tracks.values()
            if track.source == "file"
            and not track.cues
            and (track.analysis_file is not None or track.id in self._heard)
            and track.id not in self._sheets
            and track.id not in self._phraseless
        ]

    async def prepare_all(self) -> int:
        """Suggested cues for every track that has none; a track with any cue is left as it is."""
        return await self._prepare(self._unprepared(await self.tracks()))

    async def prepare(self, wanted: set[str]) -> int:
        """The same for some tracks."""
        return await self._prepare([track for track in self._unprepared(await self.tracks()) if track.id in wanted])

    def unfinished(self, track: Track) -> bool:
        """Whether Studio can still find its beat or its cues."""
        return self._needs_hearing(track) or bool(self._unprepared({track.id: track}))

    def phraseless(self, track: Track) -> bool:
        """Whether cues were looked for in it and none found."""
        return track.id in self._phraseless

    async def _prepare(self, waiting: list[Track]) -> int:
        suggested = await asyncio.to_thread(lambda: [(track, coach.suggest_cues(self.analysis(track))) for track in waiting])
        self._keep([CueSheet(track=track.id, cues=cues) for track, cues in suggested if cues and track.id not in self._sheets])
        self._phraseless |= {track.id for track, cues in suggested if not cues}
        return sum(bool(cues) for _, cues in suggested)

    async def exportable(self) -> list[exports.Listed]:
        """Everything that can go to rekordbox in a file, by where the owner keeps it. rekordbox takes files only."""
        tracks = await self.tracks()
        prepared = [track.id for track in tracks.values() if track.id in self._sheets or track.source == "edit"]
        found = [exports.Listed(id=exports.PREPARED, name="All music with cues", kind="prepared", tracks=prepared)]
        for crate in sorted(self._crates.values(), key=lambda crate: crate.created_at, reverse=True):
            notes = {song.track: song.note for song in crate.songs if song.track is not None}
            found.append(exports.Listed(id=f"studio:{crate.id}", name=crate.id, kind="studio", tracks=list(notes), notes=notes))
        try:
            own = (await self.collection()).playlists
        except RekordboxUnavailable:
            own = []
        found += [exports.Listed(id=f"rekordbox:{one.id}", name=one.name, kind="rekordbox", tracks=one.tracks) for one in own]
        fetched = [key for key in tracks if key.startswith(PREFIX)]
        found.append(exports.Listed(id="youtube", name="From YouTube", kind="studio", tracks=fetched))
        found += exports.folders(track for track in tracks.values() if not track.id.startswith(PREFIX))
        files = {track.id for track in tracks.values() if track.source != "spotify" and track.path is not None}
        kept = (one.model_copy(update={"tracks": [track for track in one.tracks if track in files]}) for one in found)
        return [one for one in kept if one.tracks]

    async def export(self, playlists: list[str], file: str) -> dict[str, Any]:
        """Write the playlists, chosen by id, as the XML library `file`, which the owner imports in rekordbox: each track
        with its cues, grid, style and notes. Tracks without cues get Studio's suggestions first."""
        if not (name := exports.file_name(file)):
            raise AudioError("Give the file a name with letters or numbers.")
        listed = {one.id: one for one in await self.exportable()}
        if unknown := [key for key in playlists if key not in listed]:
            if unknown == [exports.PREPARED]:
                raise AudioConflict("Nothing to export yet: prepare cues or make an edit first.")
            raise AudioNotFound("One of these playlists is gone, or holds no files. Reload the page.")
        chosen = [listed[key] for key in dict.fromkeys(playlists)]
        wanted = set(itertools.chain.from_iterable(one.tracks for one in chosen))
        await self.prepare(wanted)
        tracks = [track for track in (await self.tracks()).values() if track.id in wanted]
        notes: dict[str, list[str]] = {}
        for one in chosen:
            for key, note in one.notes.items():
                notes.setdefault(key, []).append(note)
        lists = [place for one in chosen for place in (self._by_place(tracks, one) if one.id == exports.PREPARED else [one])]
        described = [self._described(track, notes.get(track.id, [])) for track in tracks]

        def write() -> Path:
            self.music.mkdir(parents=True, exist_ok=True)
            target = self.music / name
            partial = target.with_suffix(".partial")
            # Studio's own grid stays here: rekordbox counts time its own way and will make its own.
            grids = (
                (track.model_copy(update={"bpm": None}), Analysis()) if track.estimated else (track, self.analysis(track))
                for track in described
            )
            prepared = ((track, track.cues, analysis) for track, analysis in grids)
            partial.write_bytes(library_xml(prepared, exports.by_unique_name(lists)))
            os.replace(partial, target)
            return target

        return {
            "path": str(await asyncio.to_thread(write)),
            "tracks": len(tracks),
            "cued": sum(bool(track.cues) for track in tracks),
            "drives": dict(Counter(track.drive for track in tracks if track.drive)),
            "playlists": [one.name for one in lists],
        }

    async def show_folder(self) -> bool:
        """Open the folder for new songs in the Finder of the computer Studio runs on."""
        self.added.folder.mkdir(parents=True, exist_ok=True)
        if sys.platform == "darwin":
            await run_tool(["open", str(self.added.folder)], 10)
        return sys.platform == "darwin"

    async def export_list(self, name: str, tracks: list[str], file: str) -> dict[str, Any]:
        """Export these tracks as the playlist `name`, which Studio keeps."""
        self._crates[name] = Crate(id=name, songs=[Chosen(track=track) for track in tracks])
        self._store.put("crates", [(name, self._crates[name])])
        return {**await self.export([f"studio:{name}"], file), "file": file}

    @staticmethod
    def _by_place(tracks: list[Track], everything: exports.Listed) -> list[exports.Listed]:
        """All prepared music as one playlist per place its files are: rekordbox lists a track whose drive is unplugged
        like any other, and only fails when it is loaded."""
        places: dict[str, list[str]] = {}
        inside = set(everything.tracks)
        for track in tracks:
            if track.id in inside:
                places.setdefault(track.drive or "", []).append(track.id)
        return [
            everything.model_copy(update={"name": f"Studio: on {drive or 'this computer'}", "tracks": keys})
            for drive, keys in sorted(places.items())
        ]

    def _described(self, track: Track, notes: list[str]) -> Track:
        """The track with what Studio knows about it in rekordbox's own fields; the owner's genre and comments stay, and
        a style that is only what the artist usually makes is not written: half of those are wrong."""
        names = {field: name for field, name in (("Name", track.title), ("Artist", track.artist)) if name}
        details = {**track.details, **names}
        place = self.placing.place(track)
        if place is not None and place.basis != "artists" and "Genre" not in details:
            details["Genre"] = BY_ID[place.styles[0][0]].name
        comments = details.get("Comments", "")
        parts = [*(note for note in dict.fromkeys(notes) if note and note not in comments), comments]
        if text := " / ".join(filter(None, parts)):
            details["Comments"] = text
        return track.model_copy(update={"details": details})

    # Edits

    async def edit(self, track_id: str, blocks: list[waves.Block], name: str) -> str:
        """Render `blocks` of the track as a new file and add it to the library. The original is only read."""
        track = await self.track(track_id)
        source = self.file(track)
        analysis = await asyncio.to_thread(self.analysis, track)
        if not blocks or any(not block.first < block.last < len(analysis.beats) for block in blocks):
            raise AudioError("Choose at least one part of the track.")
        seconds = sum((analysis.beats[block.last] - analysis.beats[block.first]) * block.repeat for block in blocks)
        if seconds > MAX_EDIT_S:
            raise AudioError("An edit is at most 20 minutes long.")
        alignment = await self.alignment(track)
        title = name.strip()[:120] or f"{track.title or source.stem} (Studio edit)"
        async with self._decoding:
            pcm = await waves.decode(source)
            joined = await asyncio.to_thread(waves.splice, pcm, blocks, analysis.beats, alignment.offset_s)
            target = self._free_name(title)
            await waves.encode(joined, target, title, track.artist or "")
        wave = await asyncio.to_thread(self.wave, track)
        grid, columns, cues = waves.splice_analysis(analysis, wave, blocks, track.cues)
        edit = Edit(
            id=f"edit-{uuid.uuid4().hex}",
            origin=track.id,
            title=title,
            artist=track.artist,
            bpm=track.bpm,
            key=track.key,
            camelot=track.camelot,
            duration_s=round(len(joined) / waves.RATE, 3),
            path=target,
            analysis=grid,
            cues=cues,
        )
        (self.data / f"{edit.id}.wave").write_bytes(columns)
        self._store.put("edits", [(edit.id, edit)])
        self._edits[edit.id] = edit
        log.info("edit %s: %d blocks, %.1f s", edit.id, len(blocks), edit.duration_s)
        return edit.id

    def _free_name(self, title: str) -> Path:
        stem = " ".join(re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", title).split()).strip(".")[:100] or "Studio edit"
        folder = self.music / "Edits"
        names = (f"{stem}.aiff" if n == 1 else f"{stem} {n}.aiff" for n in range(1, 10_000))
        return next(folder / name for name in names if not (folder / name).exists())

    # Sets and practice

    async def sets(self) -> list[dict[str, Any]]:
        collection = await self.collection()
        tracks = await self.tracks()
        return [
            {
                "id": recorded.id,
                "name": recorded.name,
                "at": recorded.plays[0].at.isoformat(),
                "tracks": len(recorded.plays),
                "verdicts": [transition.verdict for transition in coach.review(recorded, tracks)],
            }
            for recorded in collection.sets
        ]

    async def recorded_set(self, set_id: str) -> dict[str, Any]:
        collection = await self.collection()
        if (recorded := next((found for found in collection.sets if found.id == set_id), None)) is None:
            raise AudioNotFound(f"No recorded set {set_id}.")
        tracks = await self.tracks()
        transitions = await asyncio.to_thread(coach.review, recorded, tracks)
        used = {play.track for play in recorded.plays} | {step.bridge for step in transitions if step.bridge}
        return {
            "id": recorded.id,
            "name": recorded.name,
            "at": recorded.plays[0].at.isoformat(),
            "plays": [play.model_dump(mode="json") for play in recorded.plays],
            "transitions": [step.model_dump(mode="json") for step in transitions],
            "tracks": {track_id: self.view(tracks[track_id]) for track_id in used},
        }

    async def pair(self) -> list[dict[str, Any]]:
        """Two tracks on this computer to beatmatch: steady, and a tempo apart that the fader can close."""
        songs = [
            track for track in (await self.tracks()).values() if track.duration_s > 90 and track.path and track.path.is_file()
        ]
        random.shuffle(songs)

        def steady(track: Track) -> bool:
            tempos = self.analysis(track).tempos
            return bool(tempos) and max(tempos) - min(tempos) < 0.5

        def find() -> list[Track]:
            for one, two in itertools.combinations(songs, 2):
                shift = keys.tempo_shift(one.bpm or 0, two.bpm or 0)
                if shift is not None and 0.4 < abs(shift) < coach.EASY_TEMPO - 0.5 and steady(one) and steady(two):
                    return [one, two]
            return []

        if not (found := await asyncio.to_thread(find)):
            raise AudioConflict(
                "No two steady tracks on this computer are close enough in tempo. Plug in the drive with your music."
            )
        return [self.view(track) for track in found]

    def practise(self, check: coach.Check) -> Attempt:
        attempt = Attempt(id=uuid.uuid4().hex, at=now(), check=check, grade=coach.grade(check))
        self._store.put("attempts", [(attempt.id, attempt)])
        return attempt

    def attempts(self) -> list[dict[str, Any]]:
        """Every check, oldest first, without its samples."""
        found = map(Attempt.model_validate_json, self._store.records("attempts"))
        return [attempt.model_dump(mode="json", exclude={"check": {"samples"}}) for attempt in found]
