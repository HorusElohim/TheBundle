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


def _is(track: Track, title: str, artist: str) -> bool:
    wanted = core(title)
    if track.artist:
        same = core(track.title or "") == wanted and bool(_artists(track.artist) & _artists(artist))
        return same and version(track.title or "") == version(title)
    name = plain(track.path.stem if track.path else track.title or "")  # nameless: both must be in its file name
    return len(wanted) > 3 and wanted in name and any(one in name for one in _artists(artist)) and version(title) in name


def find(title: str, artist: str, duration_s: float, tracks: Iterable[Track]) -> Track | None:
    """The owner's file of a song: one that is here before one on a drive, then the one closest in length."""
    found = [track for track in tracks if track.source == "file" and track.path is not None and _is(track, title, artist)]
    return min(found, key=lambda track: (not track.available, abs(track.duration_s - duration_s)), default=None)
