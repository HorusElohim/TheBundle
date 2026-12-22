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

"""Job outputs referenced where ComfyUI wrote them, resolved strictly inside the output root."""

from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path, PurePosixPath
from typing import Any

from bundle.core import logger

from .jobs import Asset

log = logger.get_logger(__name__)

HASH_CHUNK_BYTES = 16 * 1024**2


def inside(root: Path, relative: str) -> Path | None:
    """`root/relative` with every link followed, or None if that leaves the root; the path need not exist."""
    if not relative or PurePosixPath(relative).is_absolute() or "\\" in relative:
        return None
    base = root.resolve()
    path = (base / relative).resolve()
    return path if path.is_relative_to(base) else None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def output_files(outputs: dict[str, Any]) -> list[str]:
    """The `output`-type files of a ComfyUI history entry, as paths relative to the output root, in node order."""
    files = []
    for node_outputs in outputs.values():
        for items in node_outputs.values() if isinstance(node_outputs, dict) else ():
            for item in items if isinstance(items, list) else ():
                if isinstance(item, dict) and item.get("type") == "output" and isinstance(item.get("filename"), str):
                    subfolder = item.get("subfolder") or ""
                    files.append(f"{subfolder}/{item['filename']}" if subfolder else item["filename"])
    return list(dict.fromkeys(files))


def reference(root: Path | None, relative: str) -> Asset | None:
    """An asset for one output file; a path outside the root is refused (None), a missing file keeps no size."""
    media_type = mimetypes.guess_type(relative)[0]
    if root is None:
        return Asset(path=relative, media_type=media_type)
    path = inside(root, relative)
    if path is None:
        log.warning("refused output outside %s: %s", root, relative)
        return None
    if not path.is_file():
        return Asset(path=relative, media_type=media_type)
    return Asset(path=relative, media_type=media_type, size=path.stat().st_size, sha256=sha256(path))


def reference_outputs(root: Path | None, outputs: dict[str, Any]) -> list[Asset]:
    return [asset for relative in output_files(outputs) if (asset := reference(root, relative))]
