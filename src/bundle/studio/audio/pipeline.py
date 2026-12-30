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

"""From a list of songs to a rekordbox library with cues, step by step: find the files, their beat, their cues, and write
them out. The owner runs a step at a time, or lets it go through by itself and wait for the files still missing.

The songs come from one of the owner's Spotify playlists, which only says what they are, or from links to videos the owner
may download. Songs of a playlist are looked for among the owner's files and never fetched from elsewhere: Spotify's terms
forbid making copies from what it tells. Everything that changes goes to the pages as typed events.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote_plus

from bundle.core import logger
from bundle.core.data import Data, Field

from ..jobs import now
from . import matching
from .downloads import ENDED, PREFIX
from .downloads import SAYS as FETCHING

if TYPE_CHECKING:
    from .library import AudioService
    from .model import Track

log = logger.get_logger(__name__)

Step = Literal["files", "beat", "cues", "rekordbox"]
STEPS: tuple[Step, ...] = ("files", "beat", "cues", "rekordbox")
WATCH_S, FOLLOW_S = 3.0, 0.5
BACKLOG = 2000
STORES = {
    "Beatport": "https://www.beatport.com/search?q={}",
    "Bandcamp": "https://bandcamp.com/search?item_type=t&q={}",
}


class Item(Data):
    """A song of the list. `track` is the owner's file of it in the library."""

    key: str
    title: str
    artist: str = ""
    duration_s: float = 0
    spotify_id: str | None = None
    video: str | None = None
    track: str | None = None
    refused: list[str] = []  # files the owner said are not it


class Written(Data):
    """The file for rekordbox, and what was in it."""

    result: dict[str, Any]
    songs: dict[str, int]  # cues by track


class Run(Data):
    id: str = "run"  # one at a time; a new list replaces it
    token: str = Field(default_factory=lambda: uuid.uuid4().hex)
    source: Literal["spotify", "links"]
    name: str
    file: str
    auto: bool
    items: list[Item]
    written: Written | None = None
    created_at: datetime = Field(default_factory=now)


# What the pages hear


class SongView(Data):
    key: str
    title: str
    artist: str
    duration_s: float
    cover: str | None
    state: Literal["missing", "fetching", "failed", "found", "beat", "cued"]
    says: str = ""
    share: float | None = None
    track: str | None = None  # in the library
    file: str = ""
    other_length: bool = False
    bpm: float | None = None
    camelot: str | None = None
    cues: int = 0
    rough: bool = False  # Studio placed the cues without rekordbox's phrases
    stores: dict[str, str] = {}


class StepView(Data):
    step: Step
    state: Literal["idle", "running", "waiting", "done"]
    done: int
    total: int


class SongEvent(Data):
    type: Literal["song"] = "song"
    song: SongView


class StepEvent(Data):
    type: Literal["step"] = "step"
    step: StepView


class RunEvent(Data):
    """All of it: when a page connects, and whenever more than a song or a step changed."""

    type: Literal["run"] = "run"
    source: str | None = None
    name: str = ""
    file: str = ""
    auto: bool = True
    busy: bool = False
    folder: str
    problem: str | None = None
    written: dict[str, Any] | None = None
    songs: list[SongView] = []
    steps: list[StepView] = []


Event = SongEvent | StepEvent | RunEvent


class Pipeline:
    def __init__(self, service: AudioService) -> None:
        self._service = service
        self._run: Run | None = next(map(Run.model_validate_json, service.records("runs")), None)
        self._watchers: set[asyncio.Queue[Event]] = set()
        self._work: asyncio.Task[None] | None = None
        self._step: Step | None = None
        self._problem: str | None = None
        self._said: dict[str, Data] = {}  # what the pages know, to tell them only what is new

    def close(self) -> None:
        if self._work is not None:
            self._work.cancel()

    # What the owner asks for

    async def start(self, source: Literal["spotify", "links"], name: str, file: str, auto: bool, items: list[Item]) -> None:
        self.close()
        self._run = Run(source=source, name=name, file=file, auto=auto, items=items)
        self._problem = None
        self._service.added.folder.mkdir(parents=True, exist_ok=True)
        self._save()
        self._begin(STEPS if auto else ("files",))
        await self._tell_all()

    async def do(self, step: Step) -> bool:
        """Run one step by hand; False while another one runs."""
        if self._run is None or self._step is not None:
            return False
        self._begin((step,))
        await self._tell_all()
        return True

    async def set_auto(self, auto: bool) -> None:
        """Go on by itself from here, or stop after the song at hand."""
        if self._run is not None:
            self._run.auto = auto
            self._save()
            self.close()
            if auto:
                self._begin(STEPS)
            await self._tell_all()

    async def choose(self, key: str, track: str | None) -> bool:
        """The owner's word on which file a song is; None: not the one found."""
        item = next((item for item in self._run.items if item.key == key), None) if self._run else None
        if item is None:
            return False
        if track is None and item.track:
            item.refused.append(item.track)
        item.track = track
        self._save()
        if self._run is not None and self._run.auto and self._step is None:
            self.close()
            self._begin(STEPS)
        await self._tell_all()
        return True

    async def forget(self) -> None:
        """Drop a list that came from Spotify, when the owner disconnects it."""
        if self._run is not None and self._run.source == "spotify":
            self.close()
            self._run = None
            self._service.drop_record("runs", "run")
            await self._tell_all()

    def resume(self) -> None:
        """Go on after a restart."""
        if self._run is not None and self._run.auto and (self._work is None or self._work.done()):
            self._begin(STEPS)

    # The work

    def _save(self) -> None:
        if self._run is not None:
            self._service.keep_record("runs", self._run.id, self._run)

    def _begin(self, steps: tuple[Step, ...]) -> None:
        self._work = asyncio.create_task(self._go(steps))

    async def _go(self, steps: tuple[Step, ...]) -> None:
        """The steps in order; by itself, again whenever a missing file turns up."""
        run = self._run
        assert run is not None
        try:
            self._problem = None
            await self._through(run, steps)
            while run.auto and await self._waits(run):
                await self._tell()
                await asyncio.sleep(WATCH_S)
                if await self._service.added.scan() or await self._find(run):
                    await self._through(run, STEPS)
        except Exception as error:  # the owner reads it, and can run the step again
            log.warning("pipeline stopped: %s: %s", type(error).__name__, error)
            self._problem = str(error) if isinstance(error, self._service.REFUSALS) else "Something went wrong in this step."
        finally:
            if self._work is asyncio.current_task():
                self._step = None
                await self._tell_all()

    async def _through(self, run: Run, steps: tuple[Step, ...]) -> None:
        work = {"files": self._files, "beat": self._beat, "cues": self._cues, "rekordbox": self._rekordbox}
        for step in steps:
            self._step = step
            await self._tell()
            await work[step](run)
            self._save()
        self._step = None
        await self._tell_all()

    async def _waits(self, run: Run) -> bool:
        """Whether a song has no file yet, or one that is on a drive elsewhere and still needs its beat."""
        return any(view.state in ("missing", "found") for view in await self._songs(run))

    async def _find(self, run: Run) -> bool:
        """Look for the files of songs that have none; whether one turned up."""
        tracks = await self._service.tracks()
        found = False
        for item in run.items:
            if item.track in tracks:
                continue
            item.track = f"{PREFIX}{item.video}" if f"{PREFIX}{item.video}" in tracks else None
            if item.track is None and item.title:
                free = (track for track in tracks.values() if track.id not in item.refused)
                match = matching.find(item.title, item.artist, item.duration_s, free)
                item.track = match.id if match else None
            found |= item.track is not None
        return found

    async def _files(self, run: Run) -> None:
        await self._service.added.scan()
        await self._find(run)
        downloads = self._service.downloads
        wanted = [item.video for item in run.items if item.video and item.track is None]
        if wanted:
            downloads.add(wanted, video=False, sound=True)
            while any((one := downloads.get(key)) is not None and one.state not in ENDED for key in wanted):
                await self._find(run)
                await self._tell()
                await asyncio.sleep(FOLLOW_S)
            await self._find(run)

    async def _mine(self, run: Run) -> list[Track]:
        tracks = await self._service.tracks()
        return [tracks[item.track] for item in run.items if item.track in tracks]

    async def _beat(self, run: Run) -> None:
        for track in await self._mine(run):
            await self._service.hear(track)
            await self._tell()

    async def _cues(self, run: Run) -> None:
        await self._service.prepare({track.id for track in await self._mine(run)})

    async def _rekordbox(self, run: Run) -> None:
        songs = {track.id: len(track.cues) for track in await self._mine(run)}
        if not songs or (run.written is not None and run.written.songs == songs and run.written.result["file"] == run.file):
            return
        run.written = Written(result=await self._service.export_list(run.name, list(songs), run.file), songs=songs)

    # What the pages hear

    @asynccontextmanager
    async def watch(self) -> AsyncIterator[asyncio.Queue[Event]]:
        """Everything there is now, then each change."""
        watcher: asyncio.Queue[Event] = asyncio.Queue(maxsize=BACKLOG)
        watcher.put_nowait(await self._all())
        self._watchers.add(watcher)
        try:
            yield watcher
        finally:
            self._watchers.discard(watcher)

    def _publish(self, event: Event) -> None:
        for watcher in list(self._watchers):
            if watcher.full():  # a page that stopped listening: it reconnects and asks for everything
                self._watchers.discard(watcher)
            else:
                watcher.put_nowait(event)

    async def _all(self) -> RunEvent:
        run, folder = self._run, str(self._service.added.folder)
        if run is None:
            return RunEvent(folder=folder)
        songs = await self._songs(run)
        return RunEvent(
            source=run.source,
            name=run.name,
            file=run.file,
            auto=run.auto,
            busy=self._step is not None,
            folder=folder,
            problem=self._problem,
            written=run.written.result if run.written else None,
            songs=songs,
            steps=self._steps(run, songs),
        )

    async def _tell_all(self) -> None:
        event = await self._all()
        self._said = {song.key: song for song in event.songs} | {step.step: step for step in event.steps}
        self._publish(event)

    async def _tell(self) -> None:
        """Only the songs and steps that changed."""
        if self._run is None:
            return
        songs = await self._songs(self._run)
        for song in songs:
            if self._said.get(song.key) != song:
                self._said[song.key] = song
                self._publish(SongEvent(song=song))
        for step in self._steps(self._run, songs):
            if self._said.get(step.step) != step:
                self._said[step.step] = step
                self._publish(StepEvent(step=step))

    async def _songs(self, run: Run) -> list[SongView]:
        tracks = await self._service.tracks()
        return [self._song(item, tracks.get(item.track or "")) for item in run.items]

    def _song(self, item: Item, track: Track | None) -> SongView:
        shared = {"key": item.key, "title": item.title, "artist": item.artist, "duration_s": item.duration_s}
        cover = f"/api/audio/covers/{item.spotify_id}" if item.spotify_id else None
        if track is not None:
            rekordbox = self._service.analysed(track)
            state = "cued" if track.cues else "beat" if track.bpm else "found"
            says = ""
            if state == "found":
                says = f"Plug in {track.drive}" if track.drive else "" if track.available else "The file was moved or deleted"
            elif state == "beat" and self._service.phraseless(track):
                says = "Too short or irregular for cues; set them by hand"
            return SongView(
                **{**shared, "title": item.title or track.title or "", "artist": item.artist or track.artist or ""},
                cover=cover or self._service.view(track)["cover"],
                state=state,
                says=says,
                track=track.id,
                file=track.path.name if track.path else "",
                other_length=bool(item.duration_s) and abs(track.duration_s - item.duration_s) > matching.SAME_LENGTH_S,
                bpm=track.bpm,
                camelot=track.camelot,
                cues=len(track.cues),
                rough=bool(track.cues) and not rekordbox,
            )
        if item.video and (one := self._service.downloads.get(item.video)) is not None:
            named = {**shared, "title": one.title or f"youtu.be/{item.video}", "artist": one.artist}
            if one.state == "failed":
                return SongView(**named, cover=None, state="failed", says=one.problem or "")
            return SongView(**named, cover=None, state="fetching", says=FETCHING[one.state], share=one.share)
        words = quote_plus(" ".join(filter(None, (item.artist.split(",")[0], item.title))))
        stores = {name: address.format(words) for name, address in STORES.items()} if item.title else {}
        return SongView(**shared, cover=cover, state="missing", stores=stores)

    def _steps(self, run: Run, songs: list[SongView]) -> list[StepView]:
        here = [song for song in songs if song.track]
        done = {
            "files": (len(here), len(songs)),
            "beat": (sum(song.state in ("beat", "cued") for song in here), len(here)),
            "cues": (sum(song.state == "cued" for song in here), len(here)),
            "rekordbox": (0, len(here)),
        }
        if run.written is not None:
            done["rekordbox"] = (sum(run.written.songs.get(song.track or "") == song.cues for song in here), len(here))
        found = []
        for step, (ready, total) in done.items():
            state = "running" if step == self._step else "done" if total and ready == total else "waiting" if ready else "idle"
            found.append(StepView(step=step, state=state, done=ready, total=total))
        return found
