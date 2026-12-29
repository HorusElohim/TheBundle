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

"""What can go to rekordbox in a file: the owner's playlists, wherever they keep them, and the name of the file."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal

from bundle.core.data import Data

from .model import SONG_S, Track

PREPARED = "prepared"  # the id of all music with cues set in Studio
FILE = "rekordbox"
FOLDER = 5  # files that make a folder a playlist: fewer are an album or a download
_REFUSED = re.compile(r'[\x00-\x1f/\\:*?"<>|]+')  # by one file system or another


class Listed(Data):
    """A playlist to choose for the export, with its tracks in order."""

    id: str
    name: str
    kind: Literal["prepared", "studio", "rekordbox", "folder"]
    tracks: list[str]
    notes: dict[str, str] = {}  # by track: why it is in the playlist


def folders(tracks: Iterable[Track]) -> list[Listed]:
    """The folders the owner sorts music into, as playlists."""
    found: dict[str, Listed] = {}
    for track in tracks:
        if track.source == "file" and track.path is not None and track.duration_s >= SONG_S:
            folder = track.path.parent
            listed = found.setdefault(str(folder), Listed(id=f"folder:{folder}", name=folder.name, kind="folder", tracks=[]))
            listed.tracks.append(track.id)
    return sorted((one for one in found.values() if len(one.tracks) >= FOLDER), key=lambda one: one.name.casefold())


def file_name(name: str) -> str:
    """The name the owner chose, as a file of the music folder and nowhere else; "" when nothing is left of it.

    >>> file_name("Friday / warm-up.xml"), file_name("../../etc"), file_name(" .. ")
    ('Friday warm-up.xml', 'etc.xml', '')
    """
    stem = re.sub(r"\s+", " ", _REFUSED.sub(" ", re.sub(r"\.xml\s*$", "", name, flags=re.I))).strip(" .")
    return f"{stem}.xml" if stem else ""


def by_unique_name(chosen: Iterable[Listed]) -> dict[str, list[str]]:
    """The tracks by playlist name; rekordbox tells playlists apart by name only."""
    named: dict[str, list[str]] = {}
    for listed in chosen:
        name, number = listed.name, 2
        while name in named:
            name, number = f"{listed.name} ({number})", number + 1
        named[name] = listed.tracks
    return named
