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

"""The model inventory: what the ComfyUI models tree holds, measured against the catalog, and what a workflow needs.

A scan only stats files. A file the catalog declares is `verified` once its SHA-256 matched, `unverified` while its
size matches but it was not hashed yet, and `mismatch` when its size or hash differ; a model file the catalog does not
declare is `unknown`. Hashes are kept by (path, size, mtime), so each file is hashed once, never on a page load.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from bundle.core import logger
from bundle.core.data import Data

from .catalog import Catalog, CatalogEntry

log = logger.get_logger(__name__)

# The file types ComfyUI loads as models (folder_paths.supported_pt_extensions, plus GGUF); other files are not models.
MODEL_SUFFIXES = frozenset({".safetensors", ".sft", ".ckpt", ".pt", ".pt2", ".pth", ".bin", ".pkl", ".gguf"})
PARTIAL_SUFFIX = ".part"
HASH_CHUNK_BYTES = 16 * 1024**2

FileState = Literal["verified", "unverified", "mismatch", "missing", "unknown"]
EntryState = Literal["verified", "unverified", "partial", "missing", "mismatch"]
RequirementState = Literal["installed", "missing", "mismatch", "not_in_catalog"]


class ModelOnDisk(Data):
    path: str  # "<folder>/<name>", relative to the models root
    folder: str
    name: str  # relative to the folder, as ComfyUI lists it
    size: int | None  # None: missing
    state: FileState


class Requirement(Data):
    """One model file a workflow loads, and whether this host can run it."""

    name: str
    folder: str | None  # None: the workflow does not say which folder
    state: RequirementState
    entry: str | None = None  # the catalog entry that installs it
    license: str | None = None
    commercial: bool | None = None  # None: not in the catalog, so its license is unknown


def _split(path: str) -> tuple[str, str]:
    folder, _, name = path.partition("/")
    return folder, name


def model_references(api: dict[str, Any], graph: dict[str, Any] | None = None) -> list[tuple[str | None, str]]:
    """The model files a workflow loads: every model-file input of its API prompt, with the folder its editor graph
    declares in `properties.models` (ComfyUI's own download hints) when it does, in prompt order."""
    folders: dict[str, str] = {}
    for node in _graph_nodes(graph):
        for model in (node.get("properties") or {}).get("models") or []:
            if isinstance(model, dict) and isinstance(model.get("name"), str) and isinstance(model.get("directory"), str):
                folders.setdefault(model["name"], model["directory"])
    names = [
        value
        for node in api.values()
        for value in node["inputs"].values()
        if isinstance(value, str) and PurePosixPath(value).suffix.lower() in MODEL_SUFFIXES
    ]
    return [(folders.get(name), name) for name in dict.fromkeys(names)]


def _graph_nodes(graph: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not graph:
        return []
    subgraphs = (graph.get("definitions") or {}).get("subgraphs") or []
    nodes = [*graph.get("nodes", []), *(node for subgraph in subgraphs for node in subgraph.get("nodes", []))]
    return [node for node in nodes if isinstance(node, dict)]


class Inventory:
    """The models tree under `root`, classified against `catalog`; hashes cached in the JSON file `cache`."""

    def __init__(self, root: Path, catalog: Catalog, cache: Path) -> None:
        self.root, self.catalog, self._cache_path = root, catalog, cache
        self._lock = threading.Lock()
        self._verifying = threading.Lock()
        self._stop = threading.Event()
        self._cache: dict[str, dict[str, Any]] = self._read_cache()

    # Hash cache

    def _read_cache(self) -> dict[str, dict[str, Any]]:
        try:
            cache = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            log.warning("model hash cache %s unreadable (%s); files are hashed again", self._cache_path, error)
            return {}
        return cache if isinstance(cache, dict) else {}

    def _cached(self, path: str, stat: os.stat_result) -> str | None:
        with self._lock:
            entry = self._cache.get(path)
        if entry and entry.get("size") == stat.st_size and entry.get("mtime_ns") == stat.st_mtime_ns:
            return entry.get("sha256")
        return None

    def record(self, path: str, digest: str) -> None:
        """Remember `digest` for the file at `path` as it is now; any later change of size or mtime forgets it."""
        stat = (self.root / path).stat()
        with self._lock:
            self._cache[path] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sha256": digest}
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            partial = self._cache_path.with_name(self._cache_path.name + PARTIAL_SUFFIX)
            partial.write_text(json.dumps(self._cache, indent=1, sort_keys=True) + "\n", encoding="utf-8")
            partial.replace(self._cache_path)

    # Scan

    def _model_files(self) -> dict[str, os.stat_result]:
        found: dict[str, os.stat_result] = {}
        if not self.root.is_dir():
            return found
        for directory, folders, files in os.walk(self.root):
            folders[:] = sorted(folder for folder in folders if not folder.startswith("."))
            for name in files:
                path = Path(directory) / name
                if name.startswith(".") or path.suffix.lower() not in MODEL_SUFFIXES or not path.is_file():
                    continue
                relative = path.relative_to(self.root).as_posix()
                if "/" in relative:  # a file directly in the root is in no folder ComfyUI reads
                    found[relative] = path.stat()
        return found

    def scan(self) -> list[ModelOnDisk]:
        """Every catalogued file (present or missing) and every unknown model file, catalogued first; stats only."""
        on_disk = self._model_files()
        models = []
        for entry in self.catalog.models:
            for file in entry.files:
                stat = on_disk.pop(file.path, None)
                if stat is None:
                    state: FileState = "missing"
                elif stat.st_size != file.size:
                    state = "mismatch"
                elif (digest := self._cached(file.path, stat)) is None:
                    state = "unverified"
                else:
                    state = "verified" if digest == file.sha256 else "mismatch"
                size = stat.st_size if stat else None
                models.append(ModelOnDisk(path=file.path, folder=file.folder, name=file.name, size=size, state=state))
        for path, stat in sorted(on_disk.items()):
            folder, name = _split(path)
            models.append(ModelOnDisk(path=path, folder=folder, name=name, size=stat.st_size, state="unknown"))
        return models

    def digest(self, path: str) -> str | None:
        """The SHA-256 of the file at `path`, from the cache or hashed now (and cached); None once `close()` was called."""
        stat = (self.root / path).stat()
        if (cached := self._cached(path, stat)) is not None:
            return cached
        digest = hashlib.sha256()
        with (self.root / path).open("rb") as stream:
            while chunk := stream.read(HASH_CHUNK_BYTES):
                if self._stop.is_set():
                    return None
                digest.update(chunk)
        self.record(path, digest.hexdigest())
        return digest.hexdigest()

    def verify(self) -> int:
        """Hash every catalogued file still unverified, once; returns how many were hashed. One verification runs at
        a time: a second caller returns at once."""
        if not self._verifying.acquire(blocking=False):
            return 0
        try:
            pending = [model for model in self.scan() if model.state == "unverified"]
            for model in pending:
                log.info("verifying %s (%s bytes)", model.path, model.size)
                if self.digest(model.path) is None:
                    break
            return len(pending)
        finally:
            self._verifying.release()

    def close(self) -> None:
        """Stop a running verification at its next chunk; its file stays unverified."""
        self._stop.set()

    @property
    def verifying(self) -> bool:
        return self._verifying.locked()

    # Entries and workflows

    @staticmethod
    def entry_state(entry: CatalogEntry, models: dict[str, ModelOnDisk]) -> EntryState:
        states = {models[file.path].state for file in entry.files}
        if "mismatch" in states:
            return "mismatch"
        if states == {"missing"}:
            return "missing"
        if "missing" in states:
            return "partial"
        return "verified" if states == {"verified"} else "unverified"

    def requirements(self, api: dict[str, Any], graph: dict[str, Any] | None, models: list[ModelOnDisk]) -> list[Requirement]:
        """Each model file the workflow loads: installed (on disk and not known to be wrong), mismatch, missing (the
        catalog installs it) or not in the catalog."""
        requirements = []
        for folder, name in model_references(api, graph):
            present = [m for m in models if m.name == name and m.size is not None and folder in (None, m.folder)]
            declared = [entry for entry, file in self.catalog.named(name) if folder in (None, file.folder)]
            if any(model.state != "mismatch" for model in present):
                state: RequirementState = "installed"
            elif present:
                state = "mismatch"
            else:
                state = "missing" if declared else "not_in_catalog"
            entry = declared[0] if declared else None
            requirements.append(
                Requirement(
                    name=name,
                    folder=folder,
                    state=state,
                    entry=entry.id if entry else None,
                    license=entry.license.name if entry else None,
                    commercial=entry.license.commercial if entry else None,
                )
            )
        return requirements
