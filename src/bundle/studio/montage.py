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

"""Montage projects: Portalis collections imported to this host, and the library of their verified media.

Portalis owns the transfer. Its receiver (the `portalis-peer` binding over the app's own Rust backend) admits an
invitation, fetches the file list, downloads the selected files, verifies every piece, and resumes after a restart
from what it keeps in its private folder, the invitation included. Studio owns only the records: one project per
collection, keyed by the identity the receiver gives that collection, so the same link, a fresh link to the same
collection, or both at once, open one project; and one media record per file, which joins the library only once the
receiver reports that file verified. Nothing here downloads, checks pieces or reads an invitation, and the link is
never stored, logged or sent back.

Analysis: on the owner's Analyze, each verified picture or sound file of the project gets an analysis job in Studio's
job runtime (`JobService.analyze`), which writes one manifest per source, cached by the source's bytes. A project's
analysis manifest gathers its sources' manifests under their media ids, each scene a range of that source's own time.

Moments: the project's analysed footage ranked into source-time segments (`moments.rank`), cached by the manifests it
read and the scorer's version and configuration, and compared with the owner's reference selection. The reference is
kept in its own table and never reaches the ranker.

Timelines: the director's edit plan of the ranked moments cut to one of the project's sound files, for a target frame
and duration (`director.direct`). The soundtrack is analysed on its own (`soundtrack.Soundtracks`), and every plan is
kept as a numbered revision; the same inputs find the revision they made before.

Renders: a saved revision made into a montage by a render job in Studio's job runtime (`JobService.render`), which
reads the revision's verified originals where the receiver put them and publishes the MP4 with its provenance.
"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, get_args

import numpy as np

from bundle.core import logger
from bundle.core.data import Data, Field, model_validator

from . import director, media, moments, youtube
from .analysis import MANIFEST_VERSION, AnalysisError, Manifest, Stages, probe_key
from .assets import inside
from .hub import StudioSettings
from .jobs import Job, now
from .production import Productions
from .render import RENDERER, RenderRequest
from .service import JobService, Meter, stop_tasks
from .soundtrack import Soundtracks
from .timeline import RENDERABLE_VERSIONS, TITLE_TEXT, Timeline

log = logger.get_logger(__name__)

Phase = Literal[
    "resolving_metadata",
    "waiting_for_sender",
    "retrying_metadata",
    "metadata_ready",
    "download_requested",
    "downloading",
    "checking",
    "available",
    "paused",
    "failed",
]
PHASES: tuple[str, ...] = get_args(Phase)
# The binding's `Phase` members, in the order of `PHASES`.
BINDING_PHASES = (
    "ResolvingMetadata",
    "WaitingForSender",
    "RetryingMetadata",
    "MetadataReady",
    "DownloadRequested",
    "Downloading",
    "Checking",
    "Available",
    "Paused",
    "Failed",
)
POLL_S = 0.5
RATE_PERIOD_S = 2.0  # verified bytes arrive a piece at a time: a rate needs a few pieces to mean anything
WATCHER_BACKLOG = 512
LINK_LENGTH, NAME_LENGTH = 4096, 120
NOT_CONFIGURED = "Montage is off: set BUNDLE_STUDIO_PORTALIS to the Portalis receiver's private folder."
NOT_INSTALLED = "The Portalis receiver (portalis-peer) is not installed in Studio's environment."
STARTING = "The Portalis receiver is starting; try again in a moment."
DETACHED = "The receiver no longer holds this collection: paste its link again to reopen it."
NO_JOBS = "Media analysis needs Studio's job runtime."
ANALYSABLE = frozenset({"video", "image", "audio"})
SOUND_ONLY = "a sound file is soundtrack material, not a shot"


class MontageError(Exception):
    """A Montage request Studio refuses; `status` is the HTTP status that says why."""

    status = 422


class InvalidLink(MontageError):
    status = 422


class NotFound(MontageError):
    status = 404


class ProjectDetached(MontageError):
    status = 409


class InvalidReference(MontageError):
    status = 422


class StaleReference(MontageError):
    status = 409


class TimelineRefused(MontageError):
    status = 422


class MediaNotVerified(MontageError):
    status = 409


class MediaRefused(MontageError):
    status = 403


class MediaGone(MontageError):
    status = 410


class ReceiverUnavailable(MontageError):
    status = 503


class ReceiverFailed(MontageError):
    status = 502


# What the receiver reports


class EntryFacts(Data):
    """One file of a collection as the receiver reports it."""

    id: int
    name: str
    bytes: int
    selected: bool
    verified_bytes: int  # bytes in pieces the receiver has verified
    verified_path: str | None  # set once every piece of this selected file is verified, inside its output folder


class CollectionFacts(Data):
    key: str  # the collection's durable identity in this receiver: the same for every invitation to it
    phase: Phase
    entries: list[EntryFacts]


class Receiver(Protocol):
    """The Portalis receiver Studio drives. Each call blocks: Studio makes them from a worker thread."""

    output: Path  # where verified files are
    version: str

    def resolve(self, invitation: str) -> int: ...
    def download(self, collection: int, entries: list[int]) -> None: ...
    def collections(self) -> list[int]: ...
    def snapshot(self, collection: int) -> CollectionFacts: ...
    def close(self) -> None: ...


class PortalisReceiver:
    """`portalis_peer.Peer` on `root`, its answers as Studio's types. One per process: the binding refuses a second."""

    def __init__(self, root: Path) -> None:
        import portalis_peer  # the optional binding, loaded only when Montage is on

        self._peer = portalis_peer.Peer(root)
        self._phases = [(getattr(portalis_peer.Phase, name), phase) for name, phase in zip(BINDING_PHASES, PHASES, strict=True)]
        self.output = root / "output"
        self.version = portalis_peer.BACKEND_VERSION

    def resolve(self, invitation: str) -> int:
        return self._peer.resolve(invitation)

    def download(self, collection: int, entries: list[int]) -> None:
        self._peer.download(collection, entries)

    def collections(self) -> list[int]:
        return self._peer.collections()

    def snapshot(self, collection: int) -> CollectionFacts:
        snapshot = self._peer.snapshot(collection)
        phase = next(phase for member, phase in self._phases if snapshot.phase == member)
        entries = [
            EntryFacts(
                id=entry.id,
                name=entry.name,
                bytes=entry.bytes,
                selected=entry.selected,
                verified_bytes=entry.verified_bytes,
                verified_path=entry.verified_path,
            )
            for entry in snapshot.entries
        ]
        return CollectionFacts(key=snapshot.key, phase=phase, entries=entries)

    def close(self) -> None:
        self._peer.close()


def open_receiver(root: Path) -> Receiver:
    """The receiver kept in `root`, created private (mode 0700) when missing; its downloads resume."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return PortalisReceiver(root)


# Studio's records


def _new_id() -> str:
    return uuid.uuid4().hex


class Project(Data):
    id: str = Field(default_factory=_new_id)
    name: str = ""
    created_at: datetime = Field(default_factory=now)
    import_requested_at: datetime | None = None  # the owner pressed Import: every file of the collection is wanted


class Media(Data):
    """One file of a project's collection. `path` (inside the receiver's output folder) is set only once the
    receiver reported the file verified; `info` and `preview` are derived from that file, never from the sender."""

    id: str = Field(default_factory=_new_id)
    project_id: str
    entry: int
    name: str
    bytes: int
    path: str | None = None
    verified_at: datetime | None = None
    info: media.MediaInfo | None = None
    preview: bool | None = None  # None: not derived yet; False: nothing on this host can draw one
    analysis_job: str | None = None  # the latest analysis asked for this file
    origin: Literal["portalis", "youtube"] = "portalis"  # youtube: a soundtrack Studio fetched, under `fetched_dir`
    link: str | None = None  # the YouTube link it was fetched from


class DirectRequest(Data):
    """A montage to plan: the project's sound file to cut it to, the frame, rate and duration it should have, and an
    optional title of up to six words, each shown on a beat."""

    soundtrack: str  # media id
    target: director.Target = Field(default_factory=director.Target)
    title: str | None = Field(default=None, max_length=80)
    config: director.DirectorConfig = Field(default_factory=director.DirectorConfig)  # a production's profile sets it

    @model_validator(mode="after")
    def _title_words(self) -> DirectRequest:
        if self.title is not None and not (1 <= len(self.words) <= 6 and all(TITLE_TEXT.fullmatch(w) for w in self.words)):
            raise ValueError("a title is one to six words of letters, digits and simple punctuation, each at most 24 long")
        return self

    @property
    def words(self) -> list[str]:
        return (self.title or "").split()


class SavedTimeline(Data):
    revision: int  # counted per project from 1; a saved timeline is never changed
    created_at: datetime
    timeline: Timeline


class MontageStore:
    """Projects and their media in one SQLite file. A collection's identity is unique, and so is each of its files
    within its project, so no request, repeated or concurrent, can make a second record of either."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, collection_key TEXT NOT NULL UNIQUE,"
            " created_at TEXT NOT NULL, record TEXT NOT NULL)"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS media (id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects (id),"
            " entry INTEGER NOT NULL, record TEXT NOT NULL, UNIQUE (project_id, entry))"
        )
        self._db.execute(  # the owner's reference selection: compared with the ranking, never read by the ranker
            "CREATE TABLE IF NOT EXISTS reference_selections (project_id TEXT PRIMARY KEY REFERENCES projects (id),"
            " record TEXT NOT NULL)"
        )
        self._db.execute(  # the director's plans, each a revision kept as it was made
            "CREATE TABLE IF NOT EXISTS timelines (project_id TEXT NOT NULL REFERENCES projects (id), revision INTEGER NOT NULL,"
            " key TEXT NOT NULL, created_at TEXT NOT NULL, record TEXT NOT NULL, PRIMARY KEY (project_id, revision))"
        )

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def open(self, key: str, name: str) -> tuple[Project, bool]:
        """The project of collection `key`, created (True) if it has none yet."""
        with self._transaction() as db:
            row = db.execute("SELECT record FROM projects WHERE collection_key = ?", (key,)).fetchone()
            if row:
                return Project.model_validate_json(row[0]), False
            project = Project(name=name)
            db.execute(
                "INSERT INTO projects (id, collection_key, created_at, record) VALUES (?, ?, ?, ?)",
                (project.id, key, project.created_at.isoformat(), project.model_dump_json()),
            )
            return project, True

    def project(self, project_id: str) -> Project | None:
        row = self._db.execute("SELECT record FROM projects WHERE id = ?", (project_id,)).fetchone()
        return Project.model_validate_json(row[0]) if row else None

    def project_of(self, key: str) -> Project | None:
        row = self._db.execute("SELECT record FROM projects WHERE collection_key = ?", (key,)).fetchone()
        return Project.model_validate_json(row[0]) if row else None

    def projects(self) -> list[Project]:
        """Newest first."""
        rows = self._db.execute("SELECT record FROM projects ORDER BY created_at DESC").fetchall()
        return [Project.model_validate_json(row[0]) for row in rows]

    def request_import(self, project_id: str) -> Project:
        with self._transaction() as db:
            row = db.execute("SELECT record FROM projects WHERE id = ?", (project_id,)).fetchone()
            project = Project.model_validate_json(row[0])
            if project.import_requested_at is None:
                project = project.model_copy(update={"import_requested_at": now()})
                db.execute("UPDATE projects SET record = ? WHERE id = ?", (project.model_dump_json(), project_id))
            return project

    def add_entries(self, project_id: str, entries: list[EntryFacts]) -> None:
        """Record each file the receiver lists that the project has no record of yet."""
        with self._transaction() as db:
            for entry in entries:
                item = Media(project_id=project_id, entry=entry.id, name=entry.name, bytes=entry.bytes)
                db.execute(
                    "INSERT INTO media (id, project_id, entry, record) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT (project_id, entry) DO NOTHING",
                    (item.id, project_id, entry.id, item.model_dump_json()),
                )

    def add_fetched(self, project_id: str, name: str, path: str, size: int, link: str) -> Media:
        """Record a file Studio fetched for the project itself, verified as it landed, after the collection's own."""
        with self._transaction() as db:
            (lowest,) = db.execute("SELECT MIN(entry) FROM media WHERE project_id = ?", (project_id,)).fetchone()
            entry = min(lowest or 0, 0) - 1
            item = Media(
                project_id=project_id,
                entry=entry,
                name=name,
                bytes=size,
                path=path,
                verified_at=now(),
                origin="youtube",
                link=link,
            )
            db.execute(
                "INSERT INTO media (id, project_id, entry, record) VALUES (?, ?, ?, ?)",
                (item.id, project_id, entry, item.model_dump_json()),
            )
        return item

    def media(self, project_id: str | None = None) -> list[Media]:
        """A project's files in the collection's order; every project's without `project_id`."""
        query, parameters = "SELECT record FROM media", ()
        if project_id is not None:
            query, parameters = query + " WHERE project_id = ?", (project_id,)
        rows = self._db.execute(query + " ORDER BY project_id, entry", parameters).fetchall()
        return [Media.model_validate_json(row[0]) for row in rows]

    def medium(self, media_id: str) -> Media | None:
        row = self._db.execute("SELECT record FROM media WHERE id = ?", (media_id,)).fetchone()
        return Media.model_validate_json(row[0]) if row else None

    def change_media(self, media_id: str, **changes: Any) -> Media:
        with self._transaction() as db:
            row = db.execute("SELECT record FROM media WHERE id = ?", (media_id,)).fetchone()
            item = Media.model_validate_json(row[0]).model_copy(update=changes)
            db.execute("UPDATE media SET record = ? WHERE id = ?", (item.model_dump_json(), media_id))
            return item

    def reference(self, project_id: str) -> moments.Reference:
        return self._saved_reference(self._db, project_id)

    @staticmethod
    def _saved_reference(db: sqlite3.Connection, project_id: str) -> moments.Reference:
        """Revision 0 only while nothing is saved: a record kept before revisions were counted reads as revision 1,
        so a write that names no revision can never replace it."""
        row = db.execute("SELECT record FROM reference_selections WHERE project_id = ?", (project_id,)).fetchone()
        if row is None:
            return moments.Reference()
        saved = moments.Reference.model_validate_json(row[0])
        return saved.model_copy(update={"revision": max(saved.revision, 1)})

    def set_reference(self, project_id: str, reference: moments.Reference) -> moments.Reference:
        """Replace the reference only if it is still at the revision the edit was made from: a write from a stale or
        unloaded copy can never drop the ranges saved since."""
        with self._transaction() as db:
            current = self._saved_reference(db, project_id).revision
            if reference.revision != current:
                raise StaleReference(f"The reference changed since revision {reference.revision}: it is at {current}")
            saved = reference.model_copy(update={"revision": current + 1})
            db.execute(
                "INSERT INTO reference_selections (project_id, record) VALUES (?, ?)"
                " ON CONFLICT (project_id) DO UPDATE SET record = excluded.record",
                (project_id, saved.model_dump_json()),
            )
            return saved

    def add_timeline(self, project_id: str, timeline: Timeline) -> tuple[SavedTimeline, bool]:
        """Keep the plan as the project's next revision (True), or find the revision the same inputs made before."""
        with self._transaction() as db:
            key = timeline.provenance.key
            row = db.execute(
                "SELECT revision, created_at, record FROM timelines WHERE project_id = ? AND key = ?", (project_id, key)
            ).fetchone()
            if row:
                return self._saved(row), False
            revision = db.execute("SELECT COALESCE(MAX(revision), 0) + 1 FROM timelines WHERE project_id = ?", (project_id,))
            saved = SavedTimeline(revision=revision.fetchone()[0], created_at=now(), timeline=timeline)
            db.execute(
                "INSERT INTO timelines (project_id, revision, key, created_at, record) VALUES (?, ?, ?, ?, ?)",
                (project_id, saved.revision, key, saved.created_at.isoformat(), timeline.model_dump_json()),
            )
            return saved, True

    def timeline(self, project_id: str, revision: int | None = None) -> SavedTimeline | None:
        """Revision `revision` of the project's plans; the latest without one."""
        query = "SELECT revision, created_at, record FROM timelines WHERE project_id = ?"
        if revision is None:
            row = self._db.execute(query + " ORDER BY revision DESC LIMIT 1", (project_id,)).fetchone()
        else:
            row = self._db.execute(query + " AND revision = ?", (project_id, revision)).fetchone()
        return self._saved(row) if row else None

    def timeline_revisions(self, project_id: str) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT revision, created_at, key FROM timelines WHERE project_id = ? ORDER BY revision", (project_id,)
        ).fetchall()
        return [{"revision": revision, "created_at": created, "key": key} for revision, created, key in rows]

    @staticmethod
    def _saved(row: tuple) -> SavedTimeline:
        return SavedTimeline(
            revision=row[0], created_at=datetime.fromisoformat(row[1]), timeline=Timeline.model_validate_json(row[2])
        )


class MontageService:
    """The receiver's one owner in Studio: it opens it with Studio, follows each project's collection while there is
    something to follow, records what it reports and publishes each change. Only this service calls the receiver,
    and only its follower asks it to download, once per collection, so no request can start a second transfer."""

    def __init__(
        self,
        store: MontageStore,
        root: Path | None,
        derived: Path,
        opener: Callable[[Path], Receiver] | None = None,
        poll_s: float = POLL_S,
        jobs: JobService | None = None,
        fetched: Path | None = None,
    ) -> None:
        self.store, self.root, self.poll_s, self.jobs = store, root, poll_s, jobs
        self.fetched = fetched or derived / "fetched"  # soundtracks fetched from a YouTube link
        self._manifests: dict[str, Manifest] = {}  # analysis job id -> the manifest it wrote
        self._opener = opener or open_receiver
        self._thumbnails = derived / "thumbnails"
        self._rankings = derived / "moments"
        self.soundtracks = Soundtracks(derived / "soundtracks")
        self.receiver: Receiver | None = None
        self.unavailable: str | None = NOT_CONFIGURED if root is None else STARTING
        self._handles: dict[str, int] = {}  # project id -> its collection's handle in this receiver session
        self._facts: dict[str, CollectionFacts] = {}
        self._meters: dict[str, Meter] = {}
        self._downloading: set[str] = set()  # projects whose download this session asked for or found asked
        self._unreadable: set[str] = set()  # projects whose last receiver call failed, logged once
        self._reading = asyncio.Lock()  # one snapshot applied at a time, so an older one never follows a newer one
        self._derive: asyncio.Queue[str] = asyncio.Queue()
        self._wake = asyncio.Event()
        self._watchers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._tasks: list[asyncio.Task[None]] = []
        self.productions = Productions(self)

    @classmethod
    def from_settings(cls, settings: StudioSettings, jobs: JobService | None = None) -> MontageService:
        data = settings.data_dir
        store = MontageStore(data / "montage.sqlite3")
        return cls(store, settings.portalis_root, data / "montage", jobs=jobs, fetched=settings.fetched_dir)

    @property
    def output(self) -> Path | None:
        return self.root / "output" if self.root else None

    # Lifecycle

    @asynccontextmanager
    async def running(self) -> AsyncIterator[MontageService]:
        """Open the receiver in the background, so Studio serves at once, then reconcile and follow every project;
        verified files not described yet are described. Leaving closes the receiver, which keeps its state."""
        self._tasks = [asyncio.create_task(self._open()), asyncio.create_task(self._derive_all())]
        if self.jobs is not None:
            self._tasks.append(asyncio.create_task(self._follow_analyses()))
            self.productions.resume()
        try:
            yield self
        finally:
            await stop_tasks(*self._tasks)
            if self.receiver is not None:
                await asyncio.to_thread(self.receiver.close)
            self.store.close()

    async def _open(self) -> None:
        if self.root is None:
            return
        try:
            self.receiver = await asyncio.to_thread(self._opener, self.root)
        except ImportError:
            self.unavailable = NOT_INSTALLED
            log.warning("Montage is off: %s", NOT_INSTALLED)
            return
        except Exception as error:  # the binding's own refusal (a shared or public folder, a held lease)
            self.unavailable = f"The Portalis receiver did not open: {error}"
            log.warning("Montage is off: the Portalis receiver did not open: %s", error)
            return
        log.info("Portalis receiver %s open", self.receiver.version)
        try:
            await self._attach_known()
        except Exception:
            self.unavailable = "The Portalis receiver could not read its retained collections. Restart Studio to reconnect it."
            log.exception("Portalis startup reconciliation failed")
        else:
            self.unavailable = None
        for item in self.store.media():
            if item.path is not None and not self._derived(item):
                self._derive.put_nowait(item.id)
        await self._follow()

    async def _attach_known(self) -> None:
        """Find each project's collection among those the receiver kept, and record where each one stands."""
        for handle in await asyncio.to_thread(self.receiver.collections):
            facts = await asyncio.to_thread(self.receiver.snapshot, handle)
            if (project := self.store.project_of(facts.key)) is not None:
                self._handles[project.id] = handle
                async with self._reading:
                    await self._apply(project, facts)

    async def _follow(self) -> None:
        """Every `poll_s`, read each project with something left to follow; with none, wait until one has."""
        while True:
            self._wake.clear()
            active = [project_id for project_id in list(self._handles) if not self._settled(project_id)]
            for project_id in active:
                try:
                    await self._refresh(project_id)
                except Exception as error:  # an answer Studio cannot read must not stop following the others
                    self._failed(project_id, "following the collection failed", error)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.poll_s if active else None)

    def _settled(self, project_id: str) -> bool:
        """Nothing will change until the owner acts: the file list awaits Import, or every file is verified."""
        facts, project = self._facts.get(project_id), self.store.project(project_id)
        if facts is None or project is None:
            return False
        if project.import_requested_at is None:
            return facts.phase == "metadata_ready"
        wanted = [item for item in self.store.media(project_id) if item.bytes > 0]
        return facts.phase == "available" and all(item.path is not None for item in wanted)

    async def _refresh(self, project_id: str) -> None:
        handle, project = self._handles[project_id], self.store.project(project_id)
        async with self._reading:
            try:
                facts = await asyncio.to_thread(self.receiver.snapshot, handle)
            except ValueError:  # the receiver no longer knows the handle
                self._handles.pop(project_id, None)
                log.warning("project %s: the receiver no longer holds its collection", project_id)
                self._publish(project)
                return
            except RuntimeError as error:
                self._failed(project_id, "the receiver did not answer", error)
                return
            await self._apply(project, facts)

    def _failed(self, project_id: str, what: str, error: Exception) -> None:
        """Log a failing receiver call once, not on every look."""
        if project_id not in self._unreadable:
            log.warning("project %s: %s: %s", project_id, what, error)
        self._unreadable.add(project_id)

    async def _apply(self, project: Project, facts: CollectionFacts) -> None:
        """Record what the receiver reports: the file list, the download once Import asked for it, and each file it
        verified; then publish the change. A verified file stays in the library: while the receiver re-checks its
        pieces after a restart it reports none verified, and a file is only served where and as long as it was
        verified (`media_file`)."""
        previous = self._facts.get(project.id)
        self._facts[project.id] = facts
        if facts.entries and (previous is None or len(previous.entries) != len(facts.entries)):
            self.store.add_entries(project.id, facts.entries)
        await self._download_if_asked(project, facts)
        changed = facts != previous
        records = {item.entry: item for item in self.store.media(project.id)}
        for entry in facts.entries:
            item = records.get(entry.id)
            if entry.verified_path and item.path is None and (relative := self._contained(entry)):
                self.store.change_media(item.id, path=relative, verified_at=now(), info=None, preview=None)
                self._derive.put_nowait(item.id)
                log.info("project %s: %s verified", project.id, item.id)
                changed = True
        meter = self._meters.setdefault(project.id, Meter(RATE_PERIOD_S))
        meter.due(sum(entry.verified_bytes for entry in facts.entries if entry.selected))
        if changed:
            self._publish(project)

    async def _download_if_asked(self, project: Project, facts: CollectionFacts) -> None:
        """Once Import was pressed, ask the receiver, while its file list waits, for every non-empty file. Once asked
        the receiver holds the download in its own state: after a restart, or for a link pasted again, it is already
        past waiting and resumes on its own, so it is never asked twice."""
        if project.import_requested_at is None or project.id in self._downloading or facts.phase != "metadata_ready":
            return
        wanted = [entry.id for entry in facts.entries if entry.bytes > 0]  # an empty file has nothing to transfer
        self._downloading.add(project.id)
        try:
            await asyncio.to_thread(self.receiver.download, self._handles[project.id], wanted)
        except (RuntimeError, ValueError) as error:
            self._downloading.discard(project.id)  # asked again on the next look
            self._failed(project.id, "the receiver refused the download", error)
            return
        self._unreadable.discard(project.id)
        log.info("project %s: import of %d files started", project.id, len(wanted))

    def _contained(self, entry: EntryFacts) -> str | None:
        """The verified file's path relative to the output folder, once it is a file of the reported length there."""
        output = self.output.resolve()
        path = Path(entry.verified_path).resolve()
        if not path.is_relative_to(output) or not path.is_file() or path.stat().st_size != entry.bytes:
            log.warning("refused a verified file outside the receiver's output folder or of another length")
            return None
        return path.relative_to(output).as_posix()

    # Derived facts and previews

    @staticmethod
    def _derived(item: Media) -> bool:
        return item.info is not None and item.info.version == media.DERIVATION_VERSION and item.preview is not None

    def thumbnail_path(self, media_id: str) -> Path:
        return self._thumbnails / f"{media_id}.jpg"

    async def _derive_all(self) -> None:
        """Describe each newly verified file and draw its preview, one at a time."""
        while True:
            media_id = await self._derive.get()
            item = self.store.medium(media_id)
            if item is None or item.path is None or self._derived(item):
                continue
            source = self._located(item)
            if source is None or not source.is_file():
                continue
            info = await media.describe(source, item.name)
            drawn = await media.preview(source, info, self.thumbnail_path(item.id))
            current = self.store.medium(media_id)
            if current.path == item.path:
                self.store.change_media(media_id, info=info, preview=drawn)
                self._publish(self.store.project(item.project_id))

    # Analysis

    async def _follow_analyses(self) -> None:
        """Publish a project again whenever the analysis job of one of its files changes. A newer analysis of the
        file (a Re-run from its job page) becomes the file's analysis."""
        async with self.jobs.watch() as events:
            while True:
                event = await events.get()
                media_id = (event.get("parameters") or {}).get("media") if event.get("provider") == "analysis" else None
                if not media_id or (item := self.store.medium(media_id)) is None:
                    continue
                if item.analysis_job != event["id"]:
                    current = self.jobs.store.get(item.analysis_job) if item.analysis_job else None
                    if current is not None and current.created_at >= datetime.fromisoformat(event["created_at"]):
                        continue
                    self.store.change_media(item.id, analysis_job=event["id"])
                self._publish(self.store.project(item.project_id))

    @staticmethod
    def _needs_picture_reprobe(manifest: Manifest) -> bool:
        record = manifest.stages.get("probe")
        return manifest.probe.kind == "video" and (
            record is None or record.key != probe_key(manifest.tools.get("ffprobe", "missing"))
        )

    async def analyze(self, project_id: str, retry_failed: bool = True) -> Project:
        """The owner's Analyze: an analysis job for every verified picture or sound file of the project that has
        none running or finished, or whose video analysis predates stream bounds. A file whose analysis was
        cancelled or interrupted is analysed again; one that failed, only when `retry_failed`."""
        project = self.project(project_id)
        if self.jobs is None:
            raise ReceiverUnavailable(NO_JOBS)
        for item in self.store.media(project_id):
            if item.path is None or item.info is None or item.info.kind not in ANALYSABLE or item.origin != "portalis":
                continue  # a fetched soundtrack is analysed as music only, when it is directed
            current = self.jobs.store.get(item.analysis_job) if item.analysis_job else None
            again = ("failed", "interrupted", "cancelled") if retry_failed else ("interrupted", "cancelled")
            if current is not None and current.state not in again:
                manifest = self._manifest(current)
                if manifest is None or not self._needs_picture_reprobe(manifest):
                    continue
            job = await self.jobs.analyze(item.id, item.path, item.name)
            self.store.change_media(item.id, analysis_job=job.id)
        self._publish(project)
        return project

    def _manifest(self, job: Job) -> Manifest | None:
        if job.id not in self._manifests and (manifest := self.jobs.manifest(job)) is not None:
            self._manifests[job.id] = manifest
        return self._manifests.get(job.id)

    def _analysis_view(self, item: Media) -> dict[str, Any] | None:
        """Where the file's analysis stands, and once it succeeded its scenes, each a range of source time."""
        if item.path is not None and item.info is not None and item.info.kind not in ANALYSABLE:
            return {"state": "unsupported", "error": "No picture or sound stream to analyse."}
        if self.jobs is None or item.analysis_job is None or (job := self.jobs.store.get(item.analysis_job)) is None:
            return None
        view = self.jobs.view(job)
        analysis: dict[str, Any] = {"job": job.id, "state": job.state, "error": job.error, "progress": view["progress"]}
        if (manifest := self._manifest(job)) is not None:
            analysis.update(
                orientation=manifest.orientation,
                needs_picture_reprobe=self._needs_picture_reprobe(manifest),
                duration_s=manifest.probe.duration_s,
                rotation=manifest.probe.video.rotation if manifest.probe.video else None,
                silent=manifest.audio.silent if manifest.audio else None,
                manifest=f"/api/jobs/{job.id}/assets/0",
                proxy=f"/api/jobs/{job.id}/assets/1" if manifest.proxy else None,
                semantics=manifest.semantics.model_dump(mode="json", include={"model", "runtime", "embedding_dims"})
                if manifest.semantics
                else None,
                unavailable=[entry.model_dump(mode="json") for entry in manifest.unavailable],
                scenes=[
                    {
                        **scene.model_dump(mode="json", exclude={"keyframe", "embedding"}),
                        "keyframe": f"/api/montage/media/{item.id}/keyframes/{scene.index}" if scene.keyframe else None,
                    }
                    for scene in manifest.scenes
                ],
            )
        return analysis

    def keyframe(self, media_id: str, index: int) -> Path:
        """Scene `index`'s still of a verified file's finished analysis."""
        _, item = self.media_file(media_id)
        job = self.jobs.store.get(item.analysis_job) if self.jobs and item.analysis_job else None
        manifest = self._manifest(job) if job else None
        scene = manifest.scenes[index] if manifest and 0 <= index < len(manifest.scenes) else None
        if scene is None or scene.keyframe is None:
            raise NotFound(f"{item.name} has no keyframe {index}")
        path = inside(self.jobs.analyzer.folder(manifest.source.sha256), scene.keyframe)
        if path is None or not path.is_file():
            raise NotFound(f"{item.name} has no keyframe {index}")
        return path

    def analysis_manifest(self, project_id: str) -> dict[str, Any]:
        """The project's one versioned analysis manifest: each verified source by its media id and digest, with its
        scenes as ranges of its own time, its measurements, descriptions and what could not be derived. Sampled
        signals and embeddings stay in each source's manifest file, named here."""
        project = self.project(project_id)
        sources = []
        for item in self.store.media(project_id):
            if item.path is None:
                continue
            job = self.jobs.store.get(item.analysis_job) if self.jobs and item.analysis_job else None
            manifest = self._manifest(job) if job else None
            entry: dict[str, Any] = {
                "media_id": item.id,
                "name": item.name,
                "bytes": item.bytes,
                "analysis_job": job.id if job else None,
                "state": job.state if job else ("unsupported" if item.info and item.info.kind not in ANALYSABLE else None),
                "error": job.error if job else None,
            }
            if manifest is not None:
                folder = manifest.source.sha256
                entry.update(
                    sha256=manifest.source.sha256,
                    manifest=job.assets[0].path,
                    kind=manifest.probe.kind,
                    orientation=manifest.orientation,
                    duration_s=manifest.probe.duration_s,
                    start_s=manifest.probe.start_s,
                    video=manifest.probe.video.model_dump(mode="json") if manifest.probe.video else None,
                    audio=manifest.probe.audio.model_dump(mode="json") if manifest.probe.audio else None,
                    silent=manifest.audio.silent if manifest.audio else None,
                    tools=manifest.tools,
                    semantics=manifest.semantics.model_dump(mode="json", exclude={"descriptions"})
                    if manifest.semantics
                    else None,
                    embeddings=f"{folder}/{manifest.semantics.embeddings}"
                    if manifest.semantics and manifest.semantics.embeddings
                    else None,
                    stages={name: record.key for name, record in manifest.stages.items()},
                    unavailable=[u.model_dump(mode="json") for u in manifest.unavailable],
                    scenes=[scene.model_dump(mode="json", exclude={"keyframe"}) for scene in manifest.scenes],
                )
            sources.append(entry)
        return {"version": MANIFEST_VERSION, "project_id": project.id, "time_basis": "source seconds", "sources": sources}

    # Moments

    async def _footage_inputs(self, project_id: str) -> list[tuple[Media, Job | None]]:
        """Snapshot verified media and their job records on the SQLite-owning event loop."""
        inputs = []
        for item in self.store.media(project_id):
            if item.path is None:
                continue
            job = self.jobs.store.get(item.analysis_job) if item.analysis_job else None
            # Existing imports can be directed before the preview worker refreshes their old media facts.
            if (
                job
                and job.state == "succeeded"
                and (item.info is None or item.info.version != media.DERIVATION_VERSION)
                and (source := self._located(item))
            ):
                item = item.model_copy(update={"info": await media.describe(source, item.name)})
            inputs.append((item, job))
        return inputs

    def _footage(self, inputs: list[tuple[Media, Job | None]]) -> tuple[list[moments.Footage], list[dict[str, Any]]]:
        """Load footage artifacts off-thread, with no reads from the job or Montage stores."""
        footage, skipped = [], []
        for item, job in inputs:
            manifest = self._manifest(job) if job else None
            if manifest is None or manifest.probe.video is None:
                if item.info is not None and item.info.kind not in ANALYSABLE:
                    reason = "no picture or sound to analyse"
                else:
                    reason = SOUND_ONLY if manifest else f"analysis {job.state}" if job else "not analysed"
                skipped.append({"media_id": item.id, "name": item.name, "reason": reason})
                continue
            folder = self.jobs.analyzer.folder(manifest.source.sha256)
            prints = inside(folder, manifest.fingerprints.file) if manifest.fingerprints else None
            frames = np.load(prints) if prints is not None and prints.is_file() else None
            captured = item.info.captured_at if item.info else None
            footage.append(moments.Footage(item.id, item.name, manifest, Path(job.assets[0].path).name, frames, captured))
        return footage, skipped

    def _ranking(self, project_id: str, footage: list[moments.Footage]) -> moments.Ranking:
        """The ranking of this footage, read back when the same manifests were ranked by the same scorer before."""
        config = moments.MomentsConfig()
        stages, key = Stages(self._rankings / project_id), moments.ranking_key(footage, config)
        if (found := stages.load("ranking", key, moments.Ranking)) is not None:
            return found
        ranking = moments.rank(footage, config)
        stages.save("ranking", key, ranking)
        log.info(
            "project %s: %d moments ranked, %d selected",
            project_id,
            len(ranking.candidates),
            sum(c.selected for c in ranking.candidates),
        )
        return ranking

    async def moments(self, project_id: str) -> dict[str, Any]:
        """The project's ranked moments, its reference selection, and how the ranked selection and the cue-free
        baseline compare with that reference."""
        self.project(project_id)
        if self.jobs is None:
            raise ReceiverUnavailable(NO_JOBS)
        footage, skipped = await asyncio.to_thread(self._footage, await self._footage_inputs(project_id))
        ranking = await asyncio.to_thread(self._ranking, project_id, footage)
        reference = self.store.reference(project_id)
        picks = [moments.Pick(media_id=c.media_id, start_s=c.start_s, end_s=c.end_s) for c in ranking.candidates if c.selected]
        comparison = None
        if any(a.label == "highlight" for a in reference.annotations):
            even = moments.baseline(footage, len(picks), ranking.config.segment_s)
            comparison = {
                "auto": moments.compare(picks, reference).model_dump(mode="json"),
                "baseline": {
                    **moments.compare(even, reference).model_dump(mode="json"),
                    "picks": [p.model_dump() for p in even],
                },
            }
        return {
            "ranking": ranking.model_dump(mode="json"),
            "skipped": skipped,
            "reference": reference.model_dump(mode="json"),
            "comparison": comparison,
        }

    def reference(self, project_id: str) -> moments.Reference:
        """The owner's reference selection, readable before (and without) any ranking."""
        self.project(project_id)
        return self.store.reference(project_id)

    def set_reference(self, project_id: str, reference: moments.Reference) -> moments.Reference:
        """Keep the owner's reference selection: every range must be of a verified file of this project, and the edit
        must be of the current revision (`409` otherwise)."""
        self.project(project_id)
        known = {item.id: item for item in self.store.media(project_id) if item.path is not None}
        for annotation in reference.annotations:
            if annotation.media_id not in known:
                raise InvalidReference(f"No verified file {annotation.media_id} in this project")
            if annotation.end_s is not None and annotation.end_s <= annotation.start_s:
                raise InvalidReference(f"A range of {known[annotation.media_id].name} ends before it starts")
        return self.store.set_reference(project_id, reference)

    # Timelines

    async def direct(self, project_id: str, request: DirectRequest) -> tuple[SavedTimeline, bool]:
        """Plan the montage of the project's ranked moments, cut to `request.soundtrack`, for `request.target`: a new
        revision (True), or the one the same ranking, soundtrack analysis, target and director made before. The
        footage's analyses are only read; only the soundtrack is analysed, once."""
        self.project(project_id)
        if self.jobs is None:
            raise ReceiverUnavailable(NO_JOBS)
        item = self.store.medium(request.soundtrack)
        if item is None or item.project_id != project_id or item.path is None:
            raise TimelineRefused(f"No verified file {request.soundtrack} in this project to use as the soundtrack")
        path, item = self.media_file(item.id)
        footage, _ = await asyncio.to_thread(self._footage, await self._footage_inputs(project_id))
        ranking = await asyncio.to_thread(self._ranking, project_id, footage)
        digest = await asyncio.to_thread(self.soundtracks.identify, path)
        try:
            music = await self.soundtracks.analyze(path, digest, item.name)
        except AnalysisError as error:
            raise TimelineRefused(f"The soundtrack could not be analysed: {error}") from None
        kind = item.info.kind if item.info else "audio"
        asset = director.soundtrack_asset(item.id, item.name, item.bytes, kind, music)
        try:
            timeline = await asyncio.to_thread(
                director.direct, footage, ranking, music, asset, request.target, request.config, request.words or None
            )
        except director.DirectorError as error:
            raise TimelineRefused(str(error)) from None
        saved, created = self.store.add_timeline(project_id, timeline)
        log.info(
            "project %s: timeline revision %d %s (%d clips)",
            project_id,
            saved.revision,
            "planned" if created else "found",
            len(timeline.video),
        )
        return saved, created

    def timeline(self, project_id: str, revision: int | None = None) -> SavedTimeline:
        self.project(project_id)
        if (saved := self.store.timeline(project_id, revision)) is None:
            raise NotFound(f"No timeline {'yet' if revision is None else revision} in this project")
        return saved

    def timeline_revisions(self, project_id: str) -> list[dict[str, Any]]:
        self.project(project_id)
        return self.store.timeline_revisions(project_id)

    # Renders

    async def render(self, project_id: str, request: RenderRequest) -> Job:
        """A render job of timeline revision `request.revision`, naming exactly what it renders: the revision, every
        source by its verified path, size and digest, and each render parameter. Refused for a v1 revision (direct it
        again) and while a source it plays is not where the receiver verified it."""
        project = self.project(project_id)
        if self.jobs is None:
            raise ReceiverUnavailable(NO_JOBS)
        saved = self.timeline(project_id, request.revision)
        timeline = saved.timeline
        if timeline.version not in RENDERABLE_VERSIONS:
            raise TimelineRefused(f"Revision {saved.revision} is a version {timeline.version} plan: direct it again to render")
        sources = {}
        for asset in timeline.assets:
            _, item = self.media_file(asset.id)
            if item.project_id != project_id:
                raise TimelineRefused(f"{item.name} is not a file of this project")
            sources[asset.id] = {"name": item.name, "path": item.path, "bytes": item.bytes, "sha256": asset.sha256}
            if item.origin != "portalis":
                sources[asset.id]["origin"] = item.origin
        prompt = {
            "renderer": RENDERER,
            "project": project_id,
            "revision": saved.revision,
            "timeline": timeline.model_dump(mode="json"),
            **request.model_dump(mode="json", exclude={"revision"}),
            "sources": sources,
        }
        name = f"{project.name or 'Montage'} · revision {saved.revision} · {request.profile}"
        return await self.jobs.render(prompt, name)

    def renders(self, project_id: str) -> list[dict[str, Any]]:
        """The project's render jobs, newest first, as the job API shows them."""
        self.project(project_id)
        if self.jobs is None:
            return []
        return [self.jobs.view(job) for job in self.jobs.store.renders(project_id)]

    # Watchers

    def _publish(self, project: Project | None) -> None:
        if project is None:
            return
        event = self.view(project)
        for watcher in self._watchers:
            if watcher.full():
                watcher.get_nowait()
            watcher.put_nowait(event)

    @asynccontextmanager
    async def watch(self) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
        """A queue of project views, one per change, from now on."""
        watcher: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=WATCHER_BACKLOG)
        self._watchers.add(watcher)
        try:
            yield watcher
        finally:
            self._watchers.discard(watcher)

    # Views

    def status(self) -> dict[str, Any]:
        return {
            "available": self.unavailable is None,
            "reason": self.unavailable,
            "backend": self.receiver.version if self.receiver else None,
        }

    def view(self, project: Project) -> dict[str, Any]:
        """The project as the pages show it: its collection's phase, the transfer's verified bytes and rate, and each
        file with what is known of it. The collection's identity stays on this host."""
        facts = self._facts.get(project.id)
        entries = {entry.id: entry for entry in facts.entries} if facts else {}
        items = [self._media_view(item, entries.get(item.entry)) for item in self.store.media(project.id)]
        wanted = [item for item in items if item["bytes"] > 0]
        total = sum(item["bytes"] for item in wanted)
        verified = sum(item["verified_bytes"] or 0 for item in wanted)
        meter = self._meters.get(project.id)
        return {
            **project.model_dump(mode="json"),
            "attached": project.id in self._handles,
            "phase": facts.phase if facts else None,
            "state": self._state(project, facts, wanted),
            "progress": {
                "verified_bytes": verified if facts else None,
                "total_bytes": total if items else None,
                "fraction": verified / total if facts and total else None,
                "rate": meter.rate if meter and facts and facts.phase == "downloading" else None,
            },
            "media": items,
        }

    def _state(self, project: Project, facts: CollectionFacts | None, wanted: list[dict[str, Any]]) -> str:
        """One word for where the project stands: the receiver's phase, `detached` without the receiver, `ready`
        while the file list awaits Import, `complete` once every file is in the library."""
        if project.import_requested_at is not None and wanted and all(item["state"] == "verified" for item in wanted):
            return "complete"
        if project.id not in self._handles or facts is None:
            return "detached" if self.unavailable is None else "unavailable"
        if project.import_requested_at is None and facts.phase == "metadata_ready":
            return "ready"
        return facts.phase

    def _media_view(self, item: Media, entry: EntryFacts | None) -> dict[str, Any]:
        state = "verified" if item.path else "empty" if item.bytes == 0 else "waiting"
        verified = item.bytes if item.path else entry.verified_bytes if entry else None
        info = item.info.model_dump(mode="json", exclude={"version"}) if item.info else None
        return {
            "id": item.id,
            "name": item.name,
            "bytes": item.bytes,
            "verified_bytes": verified,
            "state": state,
            "selected": entry.selected if entry else None,
            "info": info,
            "preview": item.preview,
            "origin": item.origin,
            "url": f"/api/montage/media/{item.id}" if item.path else None,
            "thumbnail": f"/api/montage/media/{item.id}/thumbnail" if item.path and item.preview else None,
            "analysis": self._analysis_view(item),
        }

    # Commands

    @property
    def receiver_starting(self) -> bool:
        """The receiver has not yet finished opening and reattaching retained collections."""
        return self.unavailable == STARTING

    def _receiver(self) -> Receiver:
        if self.receiver is None or self.unavailable is not None:
            raise ReceiverUnavailable(self.unavailable or STARTING)
        return self.receiver

    def project(self, project_id: str) -> Project:
        if (project := self.store.project(project_id)) is None:
            raise NotFound(f"No project {project_id}")
        return project

    async def open_link(self, link: str, name: str = "") -> tuple[Project, bool]:
        """The project of the collection `link` invites to, created (True) on its first link. The receiver admits
        the link and keeps it to resume; Studio never stores it, and its refusal never quotes it."""
        receiver, text, name = self._receiver(), link.strip(), name.strip()
        if not 0 < len(text) <= LINK_LENGTH:
            raise InvalidLink("Paste a Portalis share link.")
        if len(name) > NAME_LENGTH:
            raise InvalidLink(f"A project name has at most {NAME_LENGTH} characters.")
        async with self._reading:
            try:
                handle = await asyncio.to_thread(receiver.resolve, text)
                facts = await asyncio.to_thread(receiver.snapshot, handle)
            except ValueError as error:
                raise InvalidLink(f"This is not a Portalis share link Studio can open: {error}.") from None
            except RuntimeError as error:
                raise ReceiverFailed(f"The Portalis receiver could not open the link: {error}.") from None
            project, created = self.store.open(facts.key, name)
            self._handles[project.id] = handle
            log.info("project %s %s from a share link", project.id, "created" if created else "reopened")
            await self._apply(project, facts)
        self._publish(project)
        self._wake.set()
        return project, created

    def request_import(self, project_id: str) -> Project:
        """The owner's Import: every non-empty file of the collection is wanted. Asked once; the follower asks the
        receiver as soon as the file list is known."""
        self._receiver()
        if self.project(project_id).id not in self._handles:
            raise ProjectDetached(DETACHED)
        project = self.store.request_import(project_id)
        self._publish(project)
        self._wake.set()
        return project

    def media_file(self, media_id: str) -> tuple[Path, Media]:
        """A verified file where the receiver put it: 404 unknown, 409 not verified, 410 gone or changed in size;
        never a path outside the receiver's output folder."""
        if (item := self.store.medium(media_id)) is None:
            raise NotFound(f"No media {media_id}")
        if item.path is None:
            raise MediaNotVerified(f"{item.name} is not verified yet")
        if (path := self._located(item)) is None:
            raise MediaRefused(f"{item.name} resolves outside the receiver's output folder")
        if not path.is_file() or path.stat().st_size != item.bytes:
            raise MediaGone(f"{item.name} is no longer where the receiver verified it")
        return path, item

    def _located(self, item: Media) -> Path | None:
        """Where a verified file is: inside the receiver's output folder, or for a fetched one inside `fetched`."""
        root = self.fetched if item.origin == "youtube" else self.output
        return inside(root, item.path) if root else None

    async def fetch_soundtrack(self, project_id: str, link: str) -> Media:
        """The audio of a YouTube video as a sound file of the project, fetched once: the same video again is the same
        file. Only the link leaves this host."""
        self.project(project_id)
        try:
            video = youtube.video_id(link)
            for item in self.store.media(project_id):
                same = item.origin == "youtube" and item.link and youtube.video_id(item.link) == video
                if same and (path := self._located(item)) is not None and path.is_file():
                    return item
            fetched = await youtube.fetch(link, self.fetched / project_id)
        except youtube.FetchRefused as error:
            raise MediaRefused(str(error)) from None
        relative = fetched.path.relative_to(self.fetched).as_posix()
        name = f"{fetched.title[:100]}.m4a"
        item = self.store.add_fetched(project_id, name, relative, fetched.path.stat().st_size, link.strip())
        log.info("project %s: soundtrack %s fetched from YouTube", project_id, item.id)
        self._derive.put_nowait(item.id)
        self._publish(self.project(project_id))
        return item

    def thumbnail(self, media_id: str) -> Path:
        _, item = self.media_file(media_id)
        if not item.preview or not (thumbnail := self.thumbnail_path(item.id)).is_file():
            raise NotFound(f"{item.name} has no preview")
        return thumbnail
