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

"""Which file of the owner's is a song they named: the same title and artist, and the same remix."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable

from .artists import plain
from .model import Track
from .radio import core

SAME_LENGTH_S = 4
_VERSION = re.compile(
    r"(?:[(\[]|\s-\s)([^()\[\]]*?\b(?:remix|edit|mix|bootleg|rework|flip|vip|live|version)\b[^()\[\]]*)", re.I
)
_USUAL = {"originalmix", "original", "extendedmix", "extended", "extendedversion", "radioedit", "radiomix", "edit", "clubmix"}
_SPLIT = re.compile(r"\s*(?:,|&|\bfeat\.?|\bft\.?|\bvs\.?|\bx\b)\s*", re.I)


def version(title: str) -> str:
    """Whose remix it is; "" for the song itself, in any length.

    >>> version("Broken - Original Mix"), version("Pump (Somebody Remix)"), version("Bla Bla")
    ('', 'somebodyremix', '')
    """
    found = (plain(name) for name in _VERSION.findall(title))
    return next((name for name in found if name not in _USUAL), "")


def _artists(names: str) -> set[str]:
    return {plain(name) for name in _SPLIT.split(names) if plain(name)}


class Files:
    """Index a library once per playlist, not once per song."""

    def __init__(self, tracks: Iterable[Track]) -> None:
        self._tagged: dict[tuple[str, str], list[Track]] = defaultdict(list)
        self._untagged: list[tuple[str, str, Track]] = []
        for track in tracks:
            if track.source != "file" or track.path is None:
                continue
            if track.artist:
                title = track.title or ""
                self._tagged[core(title), version(title)].append(track)
            else:
                stem = track.path.stem
                self._untagged.append((plain(stem), version(stem), track))

    def find(self, title: str, artist: str, duration_s: float, skip: set[str] | None = None) -> Track | None:
        """Prefer a file here, then the closest length. Without tags both names must be in the filename."""
        wanted, mix, artists = core(title), version(title), _artists(artist)
        if not wanted or not artists:
            return None
        found = [track for track in self._tagged.get((wanted, mix), ()) if _artists(track.artist or "") & artists]
        if len(wanted) > 3:
            found.extend(
                track
                for name, remix, track in self._untagged
                if mix == remix and wanted in name and any(one in name for one in artists)
            )
        free = (track for track in found if not skip or track.id not in skip)
        return min(free, key=lambda track: (not track.available, abs(track.duration_s - duration_s)), default=None)
