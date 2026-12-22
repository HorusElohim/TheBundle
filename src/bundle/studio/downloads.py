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

"""One catalogued model file, fetched into `<file>.part` with HTTP Range resume, verified, then renamed into place.

The file appears under its own name only once its SHA-256 matched the catalog, so ComfyUI never sees a partial or
wrong model. A token is sent only to its own host (`HF_TOKEN` to Hugging Face, `CIVITAI_TOKEN` to Civitai); the HTTP
client drops it on a redirect to any other host, such as a CDN.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from .catalog import ModelFile

TIMEOUT = httpx.Timeout(10.0, read=60.0)
CHUNK_BYTES = 1024**2
PARTIAL_SUFFIX = ".part"
TOKEN_HOSTS = {"huggingface.co": "huggingface", "civitai.com": "civitai"}


class DownloadUnavailable(Exception):
    """The source did not answer, answered 5xx or 429, or the connection ended early: asking again resumes."""


class DownloadRejected(Exception):
    """The source refused the file, or what it sent is not the declared file; asking again would not help."""


def partial_path(target: Path) -> Path:
    return target.with_name(target.name + PARTIAL_SUFFIX)


def credentials(url: str, tokens: dict[str, SecretStr]) -> dict[str, str]:
    """The Authorization header for `url`'s own host, if Studio holds that host's token."""
    host = (urlsplit(url).hostname or "").lower()
    source = next((source for suffix, source in TOKEN_HOSTS.items() if host == suffix or host.endswith(f".{suffix}")), None)
    token = tokens.get(source) if source else None
    return {"Authorization": f"Bearer {token.get_secret_value()}"} if token else {}


def _hash_existing(path: Path, digest: hashlib._Hash) -> int:
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(16 * CHUNK_BYTES):
            digest.update(chunk)
            size += len(chunk)
    return size


async def fetch(
    client: httpx.AsyncClient, file: ModelFile, target: Path, headers: dict[str, str], on_bytes: Callable[[int], None]
) -> str:
    """Bring `target` to the declared file and return its SHA-256. Bytes already in `<target>.part` are kept and
    resumed with a Range request; a mismatching result is deleted, never renamed."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial, digest, done = partial_path(target), hashlib.sha256(), 0
    if partial.is_file() and partial.stat().st_size > file.size:
        partial.unlink()
    if partial.is_file():
        done = await asyncio.to_thread(_hash_existing, partial, digest)
    on_bytes(done)
    if done < file.size:
        digest, done = await _transfer(client, file, partial, headers, digest, done, on_bytes)
    if done < file.size:
        raise DownloadUnavailable(f"{file.name}: the connection ended at {done} of {file.size} bytes")
    if (actual := digest.hexdigest()) != file.sha256:
        partial.unlink()
        raise DownloadRejected(f"{file.name}: SHA-256 {actual} is not the catalog's {file.sha256}; the download was deleted")
    partial.replace(target)
    return actual


async def _transfer(
    client: httpx.AsyncClient,
    file: ModelFile,
    partial: Path,
    headers: dict[str, str],
    digest: hashlib._Hash,
    done: int,
    on_bytes: Callable[[int], None],
) -> tuple[hashlib._Hash, int]:
    request_headers = {**headers, "Range": f"bytes={done}-"} if done else headers
    try:
        async with client.stream("GET", file.url, headers=request_headers) as response:
            status = response.status_code
            if status >= 500 or status == 429:
                raise DownloadUnavailable(f"{file.name}: the source answered {status}")
            resumed = status == 206 and response.headers.get("content-range", "").startswith(f"bytes {done}-")
            if status not in (200, 206) or (status == 206 and not resumed):
                raise DownloadRejected(f"{file.name}: the source answered {status}")
            if not resumed:  # the source sends the whole file: start over
                digest, done = hashlib.sha256(), 0
            oversized = False
            with partial.open("ab" if resumed else "wb") as out:
                async for chunk in response.aiter_bytes():  # as received, so an interruption loses nothing
                    if oversized := done + len(chunk) > file.size:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    on_bytes(done)
    except httpx.HTTPError as error:
        raise DownloadUnavailable(f"{file.name}: {type(error).__name__} after {done} bytes") from None
    if oversized:
        partial.unlink()
        raise DownloadRejected(f"{file.name}: the source sends more than the declared {file.size} bytes; deleted")
    return digest, done
