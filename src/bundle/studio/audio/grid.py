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

"""A file's beat grid and waveform when rekordbox has not analysed it: Studio's soundtrack analysis finds the beats, and
where they keep one tempo, as produced music does, they become an even grid.

It is an estimate: the first beat of the bar is a guess, and there are no phrases and no key. rekordbox's own analysis
takes its place as soon as there is one.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from ..soundtrack import SoundtrackConfig, onset_strength, tempo, track_beats
from .model import WAVE_RATE, Analysis
from .waves import RATE, decode

CONFIG = SoundtrackConfig(rate=RATE, window=2048, hop=512)
FRAMES_PER_S = CONFIG.rate / CONFIG.hop
KICK_HZ = 150
TEMPOS = (78.0, 180.0)  # where a DJ counts: half and double time are brought in here
RATIOS = (1, 2, 1 / 2, 4 / 3, 3 / 4, 3 / 2, 2 / 3)  # what a tempo is commonly mistaken for
USUAL_BPM, SPREAD_OCTAVES = 125.0, 0.6
STEADY = 0.55  # how much of the pulse keeps one tempo through the track, 0 to 1
WHOLE_BPM = 0.06  # a tempo this near a whole number is that number
PART_S = 20.0
SPECTRUM = 1024
BANDS_HZ = (200, 2500)  # where the low band ends and the high band starts
CHUNK = 4096


def _pulse(onsets: np.ndarray, bpm: np.ndarray) -> np.ndarray:
    """The onsets' pulse at each tempo, as complex numbers per PART_S of the track: (tempos, parts)."""
    size = round(PART_S * FRAMES_PER_S)
    turns = np.arange(len(onsets)) / FRAMES_PER_S / 60
    starts = np.arange(0, len(onsets), size)
    return np.stack([np.add.reduceat(onsets * np.exp(-2j * np.pi * beat * turns), starts) for beat in bpm])


def _steady_tempo(onsets: np.ndarray, near: float) -> tuple[float, float, float]:
    """The one tempo within 2% of `near` that the whole track keeps best: (BPM, strength, how steadily it is kept)."""
    bpm = np.arange(near * 0.98, near * 1.02, 0.02)
    parts = _pulse(onsets, bpm)
    whole = np.abs(parts.sum(axis=1))
    best = int(whole.argmax())
    return float(bpm[best]), float(whole[best]), float(whole[best] / max(np.abs(parts[best]).sum(), 1e-9))


def _kicks(pcm: np.ndarray) -> np.ndarray:
    """The onsets below KICK_HZ."""
    spectrum = np.fft.rfft(pcm)
    spectrum[round(KICK_HZ * len(pcm) / RATE) :] = 0
    return onset_strength(np.fft.irfft(spectrum, len(pcm)), CONFIG)


def beat_grid(pcm: np.ndarray) -> Analysis:
    """The beats of mono sound at RATE; empty where there is no pulse."""
    onsets = onset_strength(pcm, CONFIG)
    rough, _ = tempo(onsets, CONFIG)
    if rough is None or len(pcm) < 10 * RATE:
        return Analysis()
    onsets, kicks = onsets / max(float(onsets.mean()), 1e-9), _kicks(pcm)
    onsets = onsets + kicks / max(float(kicks.mean()), 1e-9)

    def liking(found: tuple[float, float, float]) -> float:
        return found[1] * float(np.exp(-0.5 * (np.log2(found[0] / USUAL_BPM) / SPREAD_OCTAVES) ** 2))

    candidates = [rough * ratio for ratio in RATIOS if TEMPOS[0] <= rough * ratio <= TEMPOS[1]]
    bpm, _, steadiness = max((_steady_tempo(onsets, candidate) for candidate in candidates), key=liking)
    if steadiness < STEADY:  # played by hand, or a tempo that moves: each beat where it was found
        times = np.array(track_beats(onsets, bpm, CONFIG)) / FRAMES_PER_S
        around = np.convolve(np.pad(np.diff(times), (4, 5), "edge"), np.ones(9) / 9, "valid")
        return _analysis(times, 0, 60 / around)
    if abs(bpm - round(bpm)) < WHOLE_BPM:
        bpm = float(round(bpm))
    period = 60 / bpm
    count = int(len(pcm) / RATE / period)
    even = np.arange(count) * period
    starts = np.arange(0, period, 1 / FRAMES_PER_S / 2)
    at = np.arange(len(onsets)) / FRAMES_PER_S
    hits = np.array([np.interp(even + start, at, onsets) for start in starts])
    best = int(hits.mean(axis=1).argmax())
    bar = max(range(4), key=lambda place: float(hits[best][place::4].sum()))
    return _analysis(even + starts[best], bar, np.full(count, bpm))


def _analysis(times: np.ndarray, first: int, tempos: np.ndarray) -> Analysis:
    return Analysis(
        beats=[round(float(t), 4) for t in times],
        numbers=[(index - first) % 4 + 1 for index in range(len(times))],
        tempos=[round(float(bpm), 2) for bpm in tempos],
    )


def waveform(pcm: np.ndarray) -> bytes:
    """The waveform as rekordbox keeps it: `WAVE_RATE` columns a second, a byte each for the low, mid and high band."""
    hop = RATE // WAVE_RATE
    count = len(pcm) // hop
    if not count:
        return b""
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(pcm, SPECTRUM // 2), SPECTRUM)[::hop][:count]
    window = np.hanning(SPECTRUM).astype(np.float32)
    edges = [1, *(round(hertz * SPECTRUM / RATE) for hertz in BANDS_HZ)]
    levels = np.concatenate(
        [
            np.sqrt(np.add.reduceat(np.abs(np.fft.rfft(frames[at : at + CHUNK] * window, axis=1)) ** 2, edges, axis=1))
            for at in range(0, count, CHUNK)
        ]
    )
    loudest = np.maximum(np.percentile(levels, 99.8, axis=0), 1e-6)
    return np.clip(levels / loudest * 255, 0, 255).astype(np.uint8).tobytes()


async def listen(source: Path) -> np.ndarray:
    return (await decode(source, 1))[:, 0]
