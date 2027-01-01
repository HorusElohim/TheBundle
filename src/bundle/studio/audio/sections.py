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

"""The sections of a song rekordbox has not analysed, from its beats and waveform: where the bass is in, and where it is out.

Measured on 230 songs these numbers were not chosen on: 6 of 10 cues made from them sit exactly where rekordbox starts a
section, against 1 of 10 by chance. rekordbox's own phrases replace them as soon as there are some.
"""

from __future__ import annotations

import numpy as np

from .model import WAVE_RATE, Analysis, Phrase

BAR, SECTION = 4, 8  # beats in a bar, bars in a section
LEAST_BARS = 24  # a shorter piece has no sections worth a cue
BASS_IN = 0.65  # of the song's loud bars: below it the bass is out
RISE = 0.1  # how much louder than the bars before it the first drop is
WEIGHTS = np.array([0.5, 0.3, 0.2])  # of the low, mid and high band


def _change(levels: np.ndarray, reach: int) -> np.ndarray:
    """For each bar, how the `reach` bars from it differ from those before it, by band."""
    count = len(levels)
    total = np.vstack([np.zeros(levels.shape[1]), np.cumsum(levels, axis=0)])
    at = np.arange(count)
    after, before = np.minimum(at + reach, count), np.maximum(at - reach, 0)
    ahead = (total[after] - total[at]) / (after - at)[:, None]
    return ahead - (total[at] - total[before]) / np.maximum(at - before, 1)[:, None]


def phrases(wave: bytes, analysis: Analysis) -> list[Phrase]:
    """Sections in rekordbox's words: Intro up to the first drop, then Chorus with the bass and Down without."""
    beats = np.array(analysis.beats)
    first = analysis.numbers.index(1) if 1 in analysis.numbers else 0
    starts = np.arange(first, len(beats) - BAR, BAR)
    if len(starts) < LEAST_BARS or not wave:
        return []
    columns = np.frombuffer(wave, np.uint8).reshape(-1, 3).astype(float)
    power = np.vstack([np.zeros(3), np.cumsum(columns**2, axis=0)])
    begin, end = (np.clip((beats[at] * WAVE_RATE).astype(int), 0, len(columns)) for at in (starts, starts + BAR))
    levels = np.sqrt((power[end] - power[begin]) / np.maximum(end - begin, 1)[:, None])
    levels = np.minimum(levels / np.maximum(np.percentile(levels, 90, axis=0), 1e-9), 1.3)

    count = len(starts)
    sudden = np.abs(_change(levels, 4)).sum(axis=1)
    sudden[[0, 1, -1]] = 0
    # Dance music changes every eight bars: count them from where the clearest changes are.
    offset = max(range(SECTION), key=lambda place: float(np.sort(sudden[place::SECTION])[-6:].sum()))
    marks = list(range(offset, count, SECTION))
    bass, rise = levels[:, 0], _change(levels, SECTION) @ WEIGHTS
    drops = [at for at in marks if BAR <= at < 0.7 * count and rise[at] > RISE and bass[at : at + BAR].mean() >= BASS_IN]
    drop = next(iter(drops), next((at for at in marks if at >= BAR and bass[at : at + SECTION].mean() >= 0.8), count))

    edges = sorted({0, *marks})
    found = []
    for at, until in zip(edges, [*edges[1:], count], strict=True):
        kind = "Intro" if at < drop else "Chorus" if bass[at:until].mean() >= BASS_IN else "Down"
        one, last = int(starts[at]), int(starts[until]) if until < count else len(beats) - 1
        found.append(Phrase(kind=kind, first=one, last=last, start=float(beats[one]), end=float(beats[last])))
    return found
