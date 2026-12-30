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

"""The Portalis exchange: this host's one Portalis peer, and the collections it receives and shares.

Portalis owns the transfer. Its peer (the `portalis-peer` binding over the app's own Rust backend) admits invitations,
downloads and verifies files, shares files in place and resumes after a restart from what it keeps in its private
folder. The binding allows one peer per process, so Studio opens it here once: the Portalis page and Montage use the
same one. Nothing here stores a collection, downloads, or keeps an invitation: an invitation holds the key to its
transfer, so it is never logged or stored, and one is built only when the owner asks for it.

What can be shared is what Studio already knows: the outputs of its jobs and the files it received, each named by its
id. No request names a path.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar, get_args

from bundle.core import logger
from bundle.core.data import Data

from .hub import StudioSettings
from .service import JobService, stop_tasks

log = logger.get_logger(__name__)
T = TypeVar("T")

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
    "draft",
    "preparing",
    "seeding",
    "unknown",  # a phase of a newer binding: shown as such, never an error
]
# The binding's `Phase` members: the same words, without underscores.
BINDING_PHASES = {phase.title().replace("_", ""): phase for phase in get_args(Phase) if phase != "unknown"}
POLL_S = 0.5
LINK_LENGTH, NAME_LENGTH = 4096, 120
SHAREABLE_JOBS = 200  # the newest jobs whose outputs the page offers
SHAREABLE_PROVIDERS = {"comfyui", "higgsfield", "render"}  # a production's output is its render's
NOT_CONFIGURED = "Portalis is off: set BUNDLE_STUDIO_PORTALIS to the Portalis receiver's private folder."
NOT_INSTALLED = "The Portalis receiver (portalis-peer) is not installed in Studio's environment."
TOO_OLD = "the installed portalis-peer is too old: Studio needs 0.2.0 or later"
STARTING = "The Portalis receiver is starting; try again in a moment."
RECEIVE_ONLY = "Sharing is off on this host: set BUNDLE_STUDIO_PORTALIS_SHARE=1 and restart Studio."
NOT_READY = "This collection cannot be shared yet: its files are still being prepared, or this host has no local network."


class ExchangeError(Exception):
    """An exchange request Studio refuses; `status` is the HTTP status that says why."""

    status = 422


class UnknownCollection(ExchangeError):
    status = 404


class NotVerified(ExchangeError):
    status = 409


class SharingOff(ExchangeError):
    status = 403


class NotShareable(ExchangeError):
    status = 409


class PeerUnavailable(ExchangeError):
    status = 503


class PeerFailed(ExchangeError):
    status = 502


# What the peer reports


class EntryFacts(Data):
    """One file of a collection as the peer reports it."""

    id: int
    name: str
    bytes: int
    selected: bool
    verified_bytes: int  # bytes in pieces the peer has verified
    verified_path: str | None  # set once every piece of this selected file is verified, inside the download folder


class CollectionFacts(Data):
    key: str  # the collection's durable identity in this peer: the same for every invitation to it
    phase: Phase
    entries: list[EntryFacts]
    name: str = ""
    owned: bool = False  # shared from this host, not received
    shareable: bool = False  # an invitation can be given right now
    down_rate: int = 0
    up_rate: int = 0
    peers: int = 0
    uploaded_bytes: int = 0  # since the peer was opened


class Receiver(Protocol):
    """The Portalis peer Studio drives. Each call blocks: Studio makes them from a worker thread."""

    output: Path  # where verified files are
    version: str

    def resolve(self, invitation: str) -> int: ...
    def download(self, collection: int, entries: list[int]) -> None: ...
    def collections(self) -> list[int]: ...
    def snapshot(self, collection: int) -> CollectionFacts: ...
    def share(self, name: str, files: list[Path]) -> int: ...
    def invitation(self, collection: int) -> str | None: ...
    def set_paused(self, collection: int, paused: bool) -> None: ...
    def remove(self, collection: int) -> None: ...
    def close(self) -> None: ...


class PortalisReceiver:
    """`portalis_peer.Peer` on `root`, its answers as Studio's types. One per process: the binding refuses a second."""

    def __init__(self, root: Path, output: Path, share: bool) -> None:
        import portalis_peer  # the optional binding, loaded only when the exchange is on

        if not hasattr(portalis_peer.Peer, "share"):
            raise RuntimeError(TOO_OLD)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        own = output == root / "output"
        if not own:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.mkdir(mode=0o755, exist_ok=True)
        self._peer = portalis_peer.Peer(root, output=None if own else output, share=share)
        self._phases = [(getattr(portalis_peer.Phase, name), phase) for name, phase in BINDING_PHASES.items()]
        self.output = output
        self.version = portalis_peer.BACKEND_VERSION
        self.resolve, self.download, self.collections = self._peer.resolve, self._peer.download, self._peer.collections
        self.share, self.invitation = self._peer.share, self._peer.invitation
        self.set_paused, self.remove, self.close = self._peer.set_paused, self._peer.remove, self._peer.close

    def snapshot(self, collection: int) -> CollectionFacts:
        snapshot = self._peer.snapshot(collection)
        return CollectionFacts(
            phase=next((phase for member, phase in self._phases if snapshot.phase == member), "unknown"),
            entries=[
                EntryFacts(**{name: getattr(entry, name) for name in EntryFacts.model_fields}) for entry in snapshot.entries
            ],
            **{name: getattr(snapshot, name) for name in CollectionFacts.model_fields if name not in ("phase", "entries")},
        )


def open_receiver(root: Path, output: Path, share: bool) -> Receiver:
    """The peer kept in `root` (created private, mode 0700, when missing); its downloads and shares resume."""
    return PortalisReceiver(root, output, share)


class Source(Data):
    """A file Studio knows: output `index` of job `id`, or file `index` of received collection `id`."""

    kind: Literal["job", "received"]
    id: str
    index: int


class ExchangeService:
    """Opens the peer while Studio serves, and gives the Portalis page its collections and commands."""

    def __init__(
        self,
        root: Path | None,
        output: Path | None,
        share: bool = False,
        jobs: JobService | None = None,
        poll_s: float = POLL_S,
    ) -> None:
        self.root, self.output, self.sharing, self.jobs, self.poll_s = root, output, share, jobs, poll_s
        self.receiver: Receiver | None = None
        self.unavailable: str | None = NOT_CONFIGURED if root is None else STARTING
        self.opened = asyncio.Event()  # the peer is open, or could not be: `unavailable` says which
        self._handles: dict[str, int] = {}  # collection key -> its handle in this session
        self._watchers: set[asyncio.Queue[list[dict[str, Any]]]] = set()
        self._watched = asyncio.Event()

    @classmethod
    def from_settings(cls, settings: StudioSettings, jobs: JobService | None = None) -> ExchangeService:
        return cls(settings.portalis_root, settings.received_dir, settings.portalis_share, jobs)

    # Lifecycle

    @asynccontextmanager
    async def running(self) -> AsyncIterator[ExchangeService]:
        """Open the peer in the background, so Studio serves at once. Leaving closes it; it keeps its state."""
        opening, following = asyncio.create_task(self._open()), asyncio.create_task(self._follow())
        try:
            yield self
        finally:
            await stop_tasks(following)
            await opening  # a peer half open must be closed too
            if self.receiver is not None:
                await asyncio.to_thread(self.receiver.close)

    async def _open(self) -> None:
        try:
            if self.root is not None:
                self.receiver = await asyncio.to_thread(open_receiver, self.root, self.output, self.sharing)
                self.unavailable = None
                log.info("Portalis receiver %s open%s", self.receiver.version, ", sharing" if self.sharing else "")
        except ImportError:
            self.unavailable = NOT_INSTALLED
            log.warning("Portalis is off: %s", NOT_INSTALLED)
        except Exception as error:  # the binding's own refusal (a shared or public folder, a held lease)
            self.unavailable = f"The Portalis receiver did not open: {error}"
            log.warning("Portalis is off: the receiver did not open: %s", error)
        finally:
            self.opened.set()

    # Reading

    def status(self) -> dict[str, Any]:
        return {
            "available": self.unavailable is None,
            "reason": self.unavailable,
            "backend": self.receiver.version if self.receiver else None,
            "sharing": self.sharing,
            "folder": str(self.output) if self.output else None,
        }

    async def _ask(self, call: Callable[..., T], *arguments: Any) -> T:
        """A peer call from a worker thread, its refusal as Studio's."""
        try:
            return await asyncio.to_thread(call, *arguments)
        except ValueError as error:
            raise ExchangeError(f"Portalis refused: {error}.") from None
        except RuntimeError as error:
            raise PeerFailed(f"The Portalis receiver failed: {error}.") from None

    def _peer(self) -> Receiver:
        if self.receiver is None:
            raise PeerUnavailable(self.unavailable or STARTING)
        return self.receiver

    def _read(self) -> list[CollectionFacts]:
        """Every collection, newest first, in one worker thread. One removed meanwhile is left out."""
        found: dict[str, tuple[int, CollectionFacts]] = {}
        for handle in self.receiver.collections():
            try:
                facts = self.receiver.snapshot(handle)
            except ValueError:
                continue
            found[facts.key] = (handle, facts)
        self._handles = {key: handle for key, (handle, _) in found.items()}
        return [facts for _, (_, facts) in sorted(found.items(), reverse=True)]  # a key starts with its creation time

    async def collections(self) -> list[CollectionFacts]:
        self._peer()
        return await self._ask(self._read)

    async def find(self, key: str) -> tuple[int, CollectionFacts]:
        peer = self._peer()
        if key not in self._handles:
            await self.collections()
        if (handle := self._handles.get(key)) is None:
            raise UnknownCollection("This collection is no longer in Portalis on this host.")
        return handle, await self._ask(peer.snapshot, handle)

    async def file(self, key: str, entry_id: int) -> tuple[Path, EntryFacts]:
        """A verified file of a received collection, where the peer put it."""
        _, facts = await self.find(key)
        entry = next((entry for entry in facts.entries if entry.id == entry_id), None)
        if entry is None or facts.owned:
            raise UnknownCollection("This collection has no such received file.")
        if entry.verified_path is None:
            raise NotVerified(f"{entry.name} is not here yet, or was received into another folder.")
        return Path(entry.verified_path), entry

    @staticmethod
    def view(facts: CollectionFacts) -> dict[str, Any]:
        wanted = [entry for entry in facts.entries if entry.selected]
        return {
            **facts.model_dump(mode="json", exclude={"key", "entries"}),
            "id": facts.key,
            "bytes": sum(entry.bytes for entry in wanted),
            "verified_bytes": sum(entry.verified_bytes for entry in wanted),
            "files": [
                {**entry.model_dump(mode="json", exclude={"verified_path"}), "here": entry.verified_path is not None}
                for entry in facts.entries
            ],
        }

    # Live

    @asynccontextmanager
    async def watch(self) -> AsyncIterator[asyncio.Queue[list[dict[str, Any]]]]:
        """A queue of the whole list, now and at each change; only the latest is kept for a slow page."""
        watcher: asyncio.Queue[list[dict[str, Any]]] = asyncio.Queue(maxsize=1)
        self._watchers.add(watcher)
        self._watched.set()
        try:
            yield watcher
        finally:
            self._watchers.discard(watcher)
            if not self._watchers:
                self._watched.clear()

    async def _follow(self) -> None:
        """Read the peer every `poll_s`, only while a page is open."""
        await self.opened.wait()
        shown: dict[asyncio.Queue, list[dict[str, Any]]] = {}
        failing = False
        while self.receiver is not None:
            await self._watched.wait()
            try:
                views = [self.view(facts) for facts in await self.collections()]
                failing = False
            except Exception as error:  # one bad answer must not end the live page
                if not failing:
                    log.warning("reading the Portalis collections failed: %s", error)
                failing = True
            else:
                shown = {watcher: shown.get(watcher) for watcher in self._watchers}
                for watcher in shown:
                    if shown[watcher] != views:
                        if watcher.full():
                            watcher.get_nowait()
                        watcher.put_nowait(views)
                        shown[watcher] = views
            await asyncio.sleep(self.poll_s)

    # Commands

    async def open_link(self, link: str) -> CollectionFacts:
        """The collection `link` invites to. Nothing downloads until its files are chosen."""
        peer, text = self._peer(), link.strip()
        if not 0 < len(text) <= LINK_LENGTH:
            raise ExchangeError("Paste a Portalis share link.")
        handle = await self._ask(peer.resolve, text)
        return await self._ask(peer.snapshot, handle)

    async def download(self, key: str, entries: list[int]) -> None:
        handle, facts = await self.find(key)
        if facts.owned:
            raise ExchangeError("This collection is shared from this host: its files are already here.")
        if not entries:
            raise ExchangeError("Choose at least one file.")
        await self._ask(self._peer().download, handle, sorted(set(entries)))

    async def set_paused(self, key: str, paused: bool) -> None:
        handle, _ = await self.find(key)
        await self._ask(self._peer().set_paused, handle, paused)

    async def remove(self, key: str) -> None:
        """Forget the collection. Its files, shared or received, stay where they are."""
        handle, _ = await self.find(key)
        await self._ask(self._peer().remove, handle)

    # Sharing

    def _sharer(self) -> Receiver:
        peer = self._peer()
        if not self.sharing:
            raise SharingOff(RECEIVE_ONLY)
        return peer

    async def sources(self) -> list[dict[str, Any]]:
        """The files that can be shared now: finished job outputs, then received files."""
        found = []
        jobs = self.jobs.store.recent({"succeeded"}, SHAREABLE_JOBS, SHAREABLE_PROVIDERS) if self.jobs else []
        for job in jobs:
            for index, asset in enumerate(job.assets):
                if asset.size and (asset.media_type or "").split("/")[0] in ("video", "image", "audio"):
                    source = Source(kind="job", id=job.id, index=index)
                    group = f"{job.workflow or job.model or job.provider}"
                    found.append(self._offer(source, Path(asset.path).name, asset.size, group, job.created_at.isoformat()))
        for facts in await self.collections():
            for entry in facts.entries:
                if entry.verified_path and not facts.owned:
                    source = Source(kind="received", id=facts.key, index=entry.id)
                    found.append(self._offer(source, entry.name, entry.bytes, facts.name))
        return found

    @staticmethod
    def _offer(source: Source, name: str, size: int, group: str, at: str | None = None) -> dict[str, Any]:
        return {"source": source.model_dump(mode="json"), "name": name, "bytes": size, "group": group, "at": at}

    async def _path(self, source: Source) -> Path:
        if source.kind == "received":
            return (await self.file(source.id, source.index))[0]
        if self.jobs is None:
            raise UnknownCollection("Studio has no such job.")
        return self.jobs.asset(source.id, source.index)[0]

    async def share(self, name: str, sources: list[Source]) -> CollectionFacts:
        """Share these files, read where they are, as one new collection."""
        peer, name = self._sharer(), name.strip()
        if not sources:
            raise ExchangeError("Choose at least one file to share.")
        if not 0 < len(name) <= NAME_LENGTH:
            raise ExchangeError(f"Give the collection a name of at most {NAME_LENGTH} characters.")
        files = [await self._path(source) for source in sources]
        handle = await self._ask(peer.share, name, files)
        log.info("sharing a collection of %d files", len(files))
        return await self._ask(peer.snapshot, handle)

    async def invitation(self, key: str) -> str:
        """A fresh invitation, with this host's addresses of this moment. Never logged or stored."""
        peer = self._sharer()
        handle, _ = await self.find(key)
        if (link := await self._ask(peer.invitation, handle)) is None:
            raise NotShareable(NOT_READY)
        return link
