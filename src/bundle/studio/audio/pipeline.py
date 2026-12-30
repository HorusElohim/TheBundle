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

"""From songs to a rekordbox library with cues: get the files, know which song each is, find their beat, set their cues, and
write them out. By itself, every song goes on alone as soon as it can, and `workers.py` says how many at once; or the owner
runs a step at a time.

The songs come from links to videos the owner may download, added at any time, and from one of their Spotify playlists, which
only says what they are. Songs of a playlist are looked for among the owner's files and never fetched from elsewhere:
Spotify's terms forbid making copies from what it tells. Everything that changes goes to the pages as typed events.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import datetime
from pathlib import Path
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

Step = Literal["get", "files", "beat", "cues", "rekordbox"]
MY_SONGS = "My songs"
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
    video: str | None = None  # YouTube's id of it, where the owner gave a link
    mp4: bool = True  # whether the video itself is kept too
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
    spotify_id: str | None = None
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
    workers: int = 0  # how many can work at once, where that is limited
    busy: int = 0  # how many do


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
        self._flowing: asyncio.Task[None] | None = None  # everything by itself
        self._by_hand: asyncio.Task[None] | None = None  # the one step the owner started
        self._telling: asyncio.Task[None] | None = None
        self._news = asyncio.Event()  # a song was added or chosen
        self._running: Counter[Step] = Counter()
        self._problem: str | None = None
        self._looked: tuple[Any, ...] = ()  # the files and songs last compared
        self._said: dict[str, Data] = {}  # what the pages know, to tell them only what is new

    def close(self) -> None:
        for task in (self._flowing, self._by_hand, self._telling):
            if task is not None:
                task.cancel()
        self._flowing = self._by_hand = self._telling = None

    # What the owner asks for

    async def start(self, name: str, file: str, auto: bool, items: list[Item]) -> None:
        """Take a Spotify playlist; it replaces the list."""
        self.close()
        self._run = Run(source="spotify", name=name, file=file, auto=auto, items=items)
        self._problem = None
        self._go_on()
        if not auto:
            self._start_step("files")
        await self._tell_all()

    async def get(self, videos: list[str], mp4: bool, file: str) -> None:
        """Fetch videos and take them to rekordbox with the list there is, whatever else is under way."""
        if self._run is None:
            self._run = Run(source="links", name=MY_SONGS, file=file, auto=True, items=[])
        known = {item.key: item for item in self._run.items}
        for video in videos:
            if video in known:
                known[video].mp4 |= mp4
        self._run.items[:0] = [Item(key=video, title="", video=video, mp4=mp4) for video in videos if video not in known]
        self._service.downloads.add(videos, video=mp4, sound=True)
        self._go_on()
        await self._tell_all()

    async def do(self, step: Step) -> bool:
        """Run one step by hand; False while the owner's last one runs."""
        if self._run is None or (step != "get" and self._by_hand is not None and not self._by_hand.done()):
            return False
        if step == "get":
            self._fetch(self._run, again=True)
            self._go_on()
        else:
            self._start_step(step)
        await self._tell_all()
        return True

    async def set_auto(self, auto: bool) -> None:
        """Go on by itself from here, or stop; downloads under way finish."""
        if self._run is not None:
            self._run.auto = auto
            if not auto and self._flowing is not None:
                self._flowing.cancel()
                self._flowing = None
            self._go_on()
            await self._tell_all()

    async def choose(self, key: str, track: str | None) -> bool:
        """The owner's word on which file a song is; None: not the one found."""
        item = next((item for item in self._run.items if item.key == key), None) if self._run else None
        if item is None:
            return False
        if track is None and item.track:
            item.refused.append(item.track)
        item.track = track
        self._go_on()
        await self._tell_all()
        return True

    async def clear(self) -> None:
        """An empty list; files, cues and what was written stay."""
        self.close()
        self._run = None
        self._service.drop_record("runs", "run")
        await self._tell_all()

    async def forget_spotify(self) -> None:
        """Drop what came from Spotify, when the owner disconnects it."""
        if self._run is None or self._run.source != "spotify":
            return
        own, file, auto = [item for item in self._run.items if item.video], self._run.file, self._run.auto
        await self.clear()
        if own:
            self._run = Run(source="links", name=MY_SONGS, file=file, auto=auto, items=own)
            self._go_on()
            await self._tell_all()

    def resume(self) -> None:
        """Go on after a restart."""
        if self._run is not None and self._run.auto:
            self._go_on()

    # The work

    def _save(self) -> None:
        if self._run is not None:
            self._service.keep_record("runs", self._run.id, self._run)

    def _go_on(self) -> None:
        """After any change: keep it, wake or start the work, and tell the pages while there is some."""
        if self._run is None:
            return
        self._save()
        self._news.set()
        if self._run.auto and (self._flowing is None or self._flowing.done()):
            self._flowing = asyncio.create_task(self._reported(self._flow(self._run)))
        self._tell_along()

    def _start_step(self, step: Step) -> None:
        assert self._run is not None
        work = {"files": self._files, "beat": self._beat, "cues": self._cues, "rekordbox": self._rekordbox}[step]
        self._by_hand = asyncio.create_task(self._reported(work(self._run)))
        self._tell_along()

    async def _reported(self, work: Coroutine[Any, Any, None]) -> None:
        """`work`, and what went wrong in it in words for the owner, who can run the step again."""
        self._problem = None
        try:
            await work
        except Exception as error:
            log.warning("pipeline stopped: %s: %s", type(error).__name__, error)
            self._problem = str(error) if isinstance(error, self._service.REFUSALS) else "Something went wrong in this step."
        self._save()

    @contextmanager
    def _doing(self, step: Step) -> Iterator[None]:
        self._running[step] += 1
        try:
            yield
        finally:
            self._running[step] -= 1

    async def _flow(self, run: Run) -> None:
        """Every song as far as it gets, each on its own; the library once all are through; then wait for more."""
        under_way: dict[str, asyncio.Task[None]] = {}
        settled = False
        given_up: set[str] = set()
        self._service.added.folder.mkdir(parents=True, exist_ok=True)
        try:
            while True:
                self._news.clear()
                self._fetch(run)
                await self._files(run)
                for key in [key for key, task in under_way.items() if task.done()]:
                    if under_way.pop(key).exception() is not None:
                        given_up.add(key)
                for track in await self._mine(run):
                    if track.id not in under_way and track.id not in given_up and self._service.unfinished(track):
                        under_way[track.id] = asyncio.create_task(self._carry(track))
                busy = bool(under_way) or self._fetching(run)
                if busy:
                    settled = False
                    await self._tell()
                else:
                    await self._rekordbox(run)
                    if not settled:
                        settled = True
                        await self._tell_all()
                    if not self._news.is_set() and not await self._waits(run):
                        return
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._news.wait(), FOLLOW_S if busy else WATCH_S)
        finally:
            for task in under_way.values():
                task.cancel()

    async def _carry(self, track: Track) -> None:
        """One song through its beat and its cues."""
        with self._doing("beat"):
            await self._service.hear(track)
        with self._doing("cues"):
            await self._service.prepare({track.id})

    async def _waits(self, run: Run) -> bool:
        """Whether a song has no file yet, or one that is on a drive elsewhere and still needs its beat."""
        return any(view.state in ("missing", "found") for view in await self._songs(run))

    def _fetch(self, run: Run, again: bool = False) -> None:
        """Queue the videos that are not here; those that failed only when the owner asks `again`."""
        downloads = self._service.downloads
        for item in run.items:
            if item.video and item.track is None:
                one = downloads.get(item.video)
                if one is None or (again and one.state == "failed"):
                    downloads.add([item.video], video=item.mp4, sound=True)
        downloads.resume()

    def _fetching(self, run: Run) -> bool:
        found = (self._service.downloads.get(item.video) for item in run.items if item.video)
        return any(one is not None and one.state not in ENDED for one in found)

    async def _find(self, run: Run) -> None:
        """Look for the files of songs that have none. A file is one song's: a video the owner added stays its own."""
        tracks = await self._service.tracks()
        looked = (run.token, frozenset(tracks), tuple((item.key, item.track, len(item.refused)) for item in run.items))
        if looked == self._looked:  # nothing came since
            return
        files = None
        taken = {item.track for item in run.items if item.track} | {f"{PREFIX}{item.video}" for item in run.items if item.video}
        for item in run.items:
            if item.track in tracks:
                continue
            item.track = f"{PREFIX}{item.video}" if f"{PREFIX}{item.video}" in tracks else None
            if item.track is None and item.title:
                if files is None:
                    files = matching.Files(tracks.values())
                skip = taken.union(item.refused) if item.refused else taken
                match = files.find(item.title, item.artist, item.duration_s, skip)
                if match:
                    item.track = match.id
                    taken.add(item.track)
        self._looked = (run.token, frozenset(tracks), tuple((item.key, item.track, len(item.refused)) for item in run.items))

    async def _files(self, run: Run) -> None:
        with self._doing("files"):
            before = [item.track for item in run.items]
            await self._service.added.scan()
            await self._find(run)
            if before != [item.track for item in run.items]:
                self._save()

    async def _mine(self, run: Run) -> list[Track]:
        tracks = await self._service.tracks()
        return list({item.track: tracks[item.track] for item in run.items if item.track in tracks}.values())

    async def _beat(self, run: Run) -> None:
        with self._doing("beat"):
            await asyncio.gather(*(self._service.hear(track) for track in await self._mine(run)))

    async def _cues(self, run: Run) -> None:
        with self._doing("cues"):
            await self._service.prepare({track.id for track in await self._mine(run)})

    async def _rekordbox(self, run: Run) -> None:
        songs = {track.id: len(track.cues) for track in await self._mine(run)}
        known = run.written
        if not songs or (known and known.songs == songs and Path(known.result["path"]).is_file()):
            return
        with self._doing("rekordbox"):
            run.written = Written(result=await self._service.export_list(run.name, list(songs), run.file), songs=songs)
        self._save()
        await self._tell_all()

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
            busy=self._busy(run),
            folder=folder,
            problem=self._problem,
            written=run.written.result if run.written else None,
            songs=songs,
            steps=self._steps(run, songs),
        )

    def _busy(self, run: Run) -> bool:
        """Whether something is under way; looking for files by itself never ends, and does not count."""
        return self._fetching(run) or any(self._running[step] for step in self._running if step != "files" or not run.auto)

    def _tell_along(self) -> None:
        """Keep the pages informed for as long as something is under way."""
        if self._telling is not None:
            self._telling.cancel()  # it may be in its long pause
        self._telling = asyncio.create_task(self._tell_on())

    async def _tell_on(self) -> None:
        while (run := self._run) is not None and (self._busy(run) or self._works()):
            if not run.auto:
                await self._find(run)
            await self._tell()
            await asyncio.sleep(FOLLOW_S if self._busy(run) else WATCH_S)
        if self._run is not None:  # what the last download brought
            await self._find(self._run)
            self._save()
        await self._tell_all()

    def _works(self) -> bool:
        return any(task is not None and not task.done() for task in (self._flowing, self._by_hand))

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
        shared = {
            "key": item.key,
            "title": item.title,
            "artist": item.artist,
            "duration_s": item.duration_s,
            "spotify_id": item.spotify_id,
        }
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
        linked = [song for item, song in zip(run.items, songs, strict=True) if item.video]
        written = run.written.songs if run.written is not None else {}
        done: dict[Step, tuple[int, int]] = {
            "get": (sum(song.track is not None for song in linked), len(linked)),
            "files": (len(here), len(songs)),
            "beat": (sum(song.state in ("beat", "cued") for song in here), len(here)),
            "cues": (sum(song.state == "cued" for song in here), len(here)),
            "rekordbox": (sum(written.get(song.track or "") == song.cues for song in here), len(here)),
        }
        workers = {"get": self._service.workers.get, "beat": self._service.workers.beat}
        found = []
        for step, (ready, total) in done.items():
            full = total > 0 and ready == total
            # Looking for files goes on all the time; only a search the owner started shows as running.
            running = self._fetching(run) if step == "get" else self._running[step] > 0 and not (step == "files" and run.auto)
            state = "running" if running else "done" if full else "waiting" if ready else "idle"
            stage = workers.get(step)
            shown = {"workers": stage.size, "busy": stage.busy} if stage else {}
            found.append(StepView(step=step, state=state, done=ready, total=total, **shown))
        return found
