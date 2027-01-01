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

"""Musical keys on the Camelot wheel, and how far apart two tempos are for a DJ.

rekordbox stores a key the way the file or its own analysis wrote it ("Gm", "Abm", "1A"); on the wheel they compare.
"""

from __future__ import annotations

import re
from typing import Literal

Relation = Literal["same", "relative", "neighbour", "clash", "unknown"]

_PITCH = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_CAMELOT = re.compile(r"(1[0-2]|[1-9])([AB])", re.IGNORECASE)
_NAME = re.compile(r"([A-G])([#b♯♭]?)\s*(m|min|minor|maj|major)?", re.IGNORECASE)


def camelot(name: str | None) -> str | None:
    """The key's place on the wheel: minor keys are A, major keys are B.

    >>> [camelot(name) for name in ("Am", "C", "Abm", "F#m", "Db", "12a", "", "H")]
    ['8A', '8B', '1A', '11A', '3B', '12A', None, None]
    """
    text = (name or "").strip()
    if found := _CAMELOT.fullmatch(text):
        return f"{int(found[1])}{found[2].upper()}"
    if (found := _NAME.fullmatch(text)) is None:
        return None
    pitch = _PITCH[found[1].upper()] + {"#": 1, "♯": 1, "b": -1, "♭": -1}.get(found[2], 0)
    minor = found[3] is not None and (found[3] == "m" or found[3].lower() in ("min", "minor"))
    major_pitch = pitch + 3 if minor else pitch  # a minor key sits beside its relative major
    return f"{(major_pitch * 7 + 7) % 12 + 1}{'A' if minor else 'B'}"


def relation(a: str | None, b: str | None) -> Relation:
    """How two wheel positions blend: the same key, its relative, one step round the wheel, or a clash.

    >>> relation("8A", "8A"), relation("8A", "8B"), relation("12A", "1A"), relation("8A", "9B"), relation("8A", None)
    ('same', 'relative', 'neighbour', 'clash', 'unknown')
    """
    if a is None or b is None:
        return "unknown"
    if a == b:
        return "same"
    steps = (int(a[:-1]) - int(b[:-1])) % 12
    if steps == 0:
        return "relative"
    return "neighbour" if steps in (1, 11) and a[-1] == b[-1] else "clash"


def tempo_shift(playing: float, incoming: float) -> float | None:
    """The tempo-fader change, in percent, that brings `incoming` to `playing`, counting half and double time as equal.

    >>> tempo_shift(128, 125), tempo_shift(150, 75), tempo_shift(0, 120)
    (2.4, 0.0, None)
    """
    if playing <= 0 or incoming <= 0:
        return None
    return round(min(((playing / (incoming * beat) - 1) * 100 for beat in (1, 2, 0.5)), key=abs), 2)
