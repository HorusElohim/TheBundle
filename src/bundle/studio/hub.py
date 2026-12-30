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

"""One set of sources shared by every viewer, running only while someone watches."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

from pydantic import SecretStr

import bundle.pods
from bundle.core import logger
from bundle.core.data import Data, Field

from .audio.artists import URL as MUSICBRAINZ_URL
from .audio.listenbrainz import URL as LISTENBRAINZ_URL
from .audio.names import CATALOGUE_URL, YOUTUBE_URL
from .audio.spotify import ACCOUNTS_URL as SPOTIFY_ACCOUNTS_URL
from .audio.spotify import API_URL as SPOTIFY_API_URL
from .audio.spotify import TITLES_URL as SPOTIFY_TITLES_URL
from .catalog import CATALOG
from .higgsfield import API_URL
from .sources import poll_comfy, poll_pods, sample_host, stream_gpus
from .telemetry import GPU_FIELDS, PodsState, StudioSnapshot

log = logger.get_logger(__name__)

GPU_PERIOD_MS = 1000
# The workflow library starts with the ComfyUI pod's benchmark templates.
SEED_WORKFLOWS = Path(bundle.pods.__file__).parent / "pods" / "ai" / "comfyui" / "bench" / "workflows"


class StudioSettings(Data):
    """Operator-owned configuration; nothing here ever comes from a web request."""

    node_name: str = Field(default_factory=socket.gethostname)
    gpu_command: tuple[str, ...] = (
        "nvidia-smi",
        f"--query-gpu={','.join(GPU_FIELDS)}",
        "--format=csv,noheader,nounits",
        f"--loop-ms={GPU_PERIOD_MS}",
    )
    comfy_port: int = Field(default=8188, ge=1, le=65535)
    disk_path: Path = Field(default_factory=Path.home)
    host_period_s: float = Field(default=2.0, gt=0)
    comfy_period_s: float = Field(default=2.0, gt=0)
    pods: tuple[str, ...] = ()  # bundle.pods names (e.g. ai/comfyui) whose lifecycle is shown
    pods_period_s: float = Field(default=5.0, gt=0)
    data_dir: Path = Field(default_factory=lambda: Path.home() / ".local" / "share" / "thebundle-studio")
    comfy_output: Path | None = None  # ComfyUI's output folder on this host; job assets are served from it
    workflow_seeds: Path | None = SEED_WORKFLOWS
    # The Higgsfield API key: read from the environment (the unit's EnvironmentFile), held only by the provider.
    higgsfield_key_id: SecretStr | None = None
    higgsfield_key_secret: SecretStr | None = None
    higgsfield_url: str = API_URL
    higgsfield_poll_s: tuple[float, float] = (2.0, 10.0)  # first status poll, then x1.5 up to the second
    models_root: Path | None = None  # ComfyUI's models folder on this host (the pod's data/models)
    models_catalog: Path = CATALOG
    # The Portalis receiver's private directory (mode 0700): Montage imports shared collections into it. None: off.
    # From the environment it defaults to `<data_dir>/portalis` once `bundle install portalis` has run.
    portalis_root: Path | None = None
    # Where received files go: a folder of the owner's choice, or the private directory's own `output`.
    portalis_output: Path | None = None
    portalis_share: bool = False  # whether this host may share too: its peer then listens on the local network
    # The audio section: rekordbox's library folder (read, never written) and where Studio puts new music files.
    rekordbox_dir: Path = Field(default_factory=lambda: Path.home() / "Library" / "Pioneer" / "rekordbox")
    music_dir: Path = Field(default_factory=lambda: Path.home() / "Music" / "TheBundle Studio")
    spotify_api_url: str = SPOTIFY_API_URL
    spotify_accounts_url: str = SPOTIFY_ACCOUNTS_URL
    spotify_titles_url: str = SPOTIFY_TITLES_URL
    musicbrainz_url: str = MUSICBRAINZ_URL
    listenbrainz_url: str = LISTENBRAINZ_URL
    youtube_url: str = YOUTUBE_URL
    deezer_url: str = CATALOGUE_URL
    # Optional download tokens, from the environment: each is sent only to its own host.
    hf_token: SecretStr | None = None
    civitai_token: SecretStr | None = None

    @property
    def fetched_dir(self) -> Path:
        """Where Montage keeps the soundtracks Studio fetched itself (a YouTube link's audio), apart from the
        receiver's files."""
        return self.data_dir / "montage" / "fetched"

    @property
    def received_dir(self) -> Path | None:
        """Where the Portalis receiver puts verified files; None without a receiver."""
        if self.portalis_root is None:
            return None
        return self.portalis_output or self.portalis_root / "output"

    @classmethod
    def from_env(cls) -> StudioSettings:
        overrides = {
            "node_name": os.getenv("BUNDLE_STUDIO_NODE_NAME"),
            "comfy_port": os.getenv("BUNDLE_STUDIO_COMFY_PORT"),
            "pods": tuple(name.strip() for name in os.getenv("BUNDLE_STUDIO_PODS", "").split(",") if name.strip()),
            "data_dir": os.getenv("BUNDLE_STUDIO_DATA"),
            "comfy_output": os.getenv("BUNDLE_STUDIO_COMFY_OUTPUT"),
            "higgsfield_key_id": os.getenv("HF_API_KEY_ID"),
            "higgsfield_key_secret": os.getenv("HF_API_KEY_SECRET"),
            "models_root": os.getenv("BUNDLE_STUDIO_MODELS"),
            "portalis_root": os.getenv("BUNDLE_STUDIO_PORTALIS"),
            "portalis_output": os.getenv("BUNDLE_STUDIO_PORTALIS_OUTPUT"),
            "portalis_share": os.getenv("BUNDLE_STUDIO_PORTALIS_SHARE"),
            "rekordbox_dir": os.getenv("BUNDLE_STUDIO_REKORDBOX"),
            "music_dir": os.getenv("BUNDLE_STUDIO_MUSIC"),
            "hf_token": os.getenv("HF_TOKEN"),
            "civitai_token": os.getenv("CIVITAI_TOKEN"),
        }
        settings = cls(**{key: value for key, value in overrides.items() if value})
        if settings.portalis_root is None and importlib.util.find_spec("portalis_peer"):
            settings.portalis_root = settings.data_dir / "portalis"
        return settings

    def snapshot(self) -> StudioSnapshot:
        """A snapshot in which nothing has been measured yet."""
        return StudioSnapshot(observed_at=_now(), pods=PodsState() if self.pods else None)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _offer(viewer: asyncio.Queue[StudioSnapshot], snapshot: StudioSnapshot) -> None:
    """Latest wins: a slow viewer skips stale snapshots instead of queueing them."""
    if viewer.full():
        viewer.get_nowait()
    viewer.put_nowait(snapshot)


async def _until_settled(viewer: asyncio.Queue[StudioSnapshot]) -> None:
    while not (await viewer.get()).settled:
        pass


class StudioHub:
    """Fans the latest snapshot out to every viewer; the sources run only while one is watching."""

    def __init__(self, settings: StudioSettings) -> None:
        self.settings = settings
        self.snapshot = settings.snapshot()
        self._viewers: set[asyncio.Queue[StudioSnapshot]] = set()
        # Running sources, and cancelled ones still killing their process: held until done.
        self._sources: set[asyncio.Task[None]] = set()

    def publish(self, **parts) -> None:
        self.snapshot = self.snapshot.model_copy(update={**parts, "observed_at": _now()})
        for viewer in self._viewers:
            _offer(viewer, self.snapshot)

    @asynccontextmanager
    async def watch(self) -> AsyncIterator[asyncio.Queue[StudioSnapshot]]:
        """Yield a queue of snapshots, starting with the current one."""
        viewer: asyncio.Queue[StudioSnapshot] = asyncio.Queue(maxsize=1)
        if not self._viewers:
            self._start()
        self._viewers.add(viewer)
        _offer(viewer, self.snapshot)
        try:
            yield viewer
        finally:
            self._viewers.discard(viewer)
            if not self._viewers:
                self._stop()

    async def settled_snapshot(self, timeout_s: float = 5.0) -> StudioSnapshot:
        """The first snapshot in which every source answered, or the latest one after `timeout_s`."""
        async with self.watch() as viewer:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(_until_settled(viewer), timeout_s)
            return self.snapshot

    def _start(self) -> None:
        settings = self.settings
        log.debug("starting Studio sources")
        sources = [
            stream_gpus(settings.gpu_command, self.publish),
            sample_host(settings.node_name, settings.disk_path, settings.host_period_s, self.publish),
            poll_comfy(settings.comfy_port, settings.comfy_period_s, self.publish),
        ]
        if settings.pods:
            sources.append(poll_pods(settings.pods, settings.pods_period_s, self.publish))
        for source in sources:
            task = asyncio.create_task(source)
            task.add_done_callback(self._sources.discard)
            self._sources.add(task)

    def _stop(self) -> None:
        """Cancel the sources without waiting (each kills its own process) and forget their state,
        so the last viewer leaves at once and a later one never sees stale values."""
        log.debug("stopping Studio sources")
        for source in self._sources:
            source.cancel()
        self.snapshot = self.settings.snapshot()
