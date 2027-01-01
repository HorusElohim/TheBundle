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

"""The model catalog: the one reviewed declaration of the models Studio may install, and what each is for.

`catalog.json` beside this module lists every entry with its files (ComfyUI folder, file name, URL, SHA-256, size),
its license and its source. Only `.safetensors` files are installable: a pickle-based checkpoint can run code when
ComfyUI loads it, so any other file in the catalog makes it fail to load.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from bundle.core.data import Data, Field, field_validator, model_validator

CATALOG = Path(__file__).parent / "catalog.json"
CATALOG_VERSION = 1
INSTALLABLE_SUFFIX = ".safetensors"
FOLDER = re.compile(r"^[a-z0-9_]{1,64}$")
FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,199}$")
ENTRY_ID = re.compile(r"^[a-z0-9][a-z0-9.-]{0,79}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")


class CatalogError(ValueError):
    """The catalog file is not a valid catalog; the message names the entry and the reason."""


class License(Data):
    """Recorded and flagged, never enforced: the owner decides what a license allows for them."""

    name: str
    url: str
    commercial: bool
    excluded_regions: list[str] = Field(default_factory=list)
    notes: str | None = None


class Source(Data):
    kind: Literal["huggingface", "civitai"]
    page: str


class ModelFile(Data):
    """One file as ComfyUI loads it: `<models root>/<folder>/<name>`."""

    folder: str
    name: str
    url: str
    sha256: str
    size: int = Field(gt=0)

    @field_validator("folder")
    @classmethod
    def _folder(cls, folder: str) -> str:
        if not FOLDER.match(folder):
            raise ValueError(f"{folder!r} is not a ComfyUI models folder name")
        return folder

    @field_validator("name")
    @classmethod
    def _name(cls, name: str) -> str:
        if not FILE_NAME.match(name):
            raise ValueError(f"{name!r} is not a plain file name")
        if not name.endswith(INSTALLABLE_SUFFIX):
            raise ValueError(f"{name} is not a {INSTALLABLE_SUFFIX} file; only {INSTALLABLE_SUFFIX} is installable")
        return name

    @field_validator("url")
    @classmethod
    def _url(cls, url: str) -> str:
        if not url.startswith(("https://", "http://")):
            raise ValueError(f"{url!r} is not an HTTP(S) URL")
        return url

    @field_validator("sha256")
    @classmethod
    def _sha256(cls, sha256: str) -> str:
        if not SHA256.match(sha256):
            raise ValueError(f"{sha256!r} is not a lowercase hex SHA-256")
        return sha256

    @property
    def path(self) -> str:
        return f"{self.folder}/{self.name}"


class CatalogEntry(Data):
    id: str
    name: str
    purpose: str
    files: list[ModelFile] = Field(min_length=1)
    license: License
    source: Source

    @field_validator("id")
    @classmethod
    def _id(cls, entry_id: str) -> str:
        if not ENTRY_ID.match(entry_id):
            raise ValueError(f"{entry_id!r} is not an entry id (lowercase letters, digits, '.' and '-')")
        return entry_id

    @property
    def size(self) -> int:
        return sum(file.size for file in self.files)


class Catalog(Data):
    version: Literal[1]
    models: list[CatalogEntry]

    @model_validator(mode="after")
    def _unique(self) -> Catalog:
        for label, keys in (("id", [m.id for m in self.models]), ("file", [f.path for m in self.models for f in m.files])):
            if duplicates := sorted({key for key in keys if keys.count(key) > 1}):
                raise ValueError(f"duplicate {label}: {', '.join(duplicates)}")
        return self

    def entry(self, entry_id: str) -> CatalogEntry | None:
        return next((entry for entry in self.models if entry.id == entry_id), None)

    def file(self, path: str) -> tuple[CatalogEntry, ModelFile] | None:
        """The entry and file declared at `<folder>/<name>`."""
        return next(((entry, file) for entry in self.models for file in entry.files if file.path == path), None)

    def named(self, name: str) -> list[tuple[CatalogEntry, ModelFile]]:
        """Every declared file called `name`, in any folder."""
        return [(entry, file) for entry in self.models for file in entry.files if file.name == name]


def load_catalog(path: Path = CATALOG) -> Catalog:
    """The catalog at `path`, or `CatalogError` saying which entry is wrong and why."""
    try:
        return Catalog.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as error:  # pydantic's ValidationError is a ValueError
        raise CatalogError(f"Model catalog {path} refused: {error}") from None
