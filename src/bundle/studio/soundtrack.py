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

"""Soundtrack analysis: a music file's tempo, beats, drops and energy, on its own time axis, for the director to cut on.

It is cached on its own, under `<root>/<sha256>/soundtrack-<key>.json`, apart from the footage's analysis: choosing
another soundtrack analyses only that file, and nothing of the video is read or run again. The key covers this
module's version, its configuration and the FFmpeg and NumPy versions.

Everything is measured from the decoded sound alone (FFmpeg decodes, NumPy measures):

- **onsets**: the spectral flux of a log-magnitude short-time spectrum (where new sound starts);
- **tempo**: the onset strength's autocorrelation over 60-200 BPM, weighted towards 120 BPM so a beat is not taken
  for half or twice itself;
- **beats**: dynamic programming over the onset strength (Ellis 2007): the beat times that sit on onsets while keeping
  close to the tempo, so a slowly drifting tempo is followed;
- **energy**: each beat's loudness (RMS dBFS from that beat to the next), scaled 0-1 between the track's quiet and
  loud ends (its 10th and 95th percentiles);
- **downbeats**: every fourth beat, on the phase whose beats carry the strongest onsets (an estimate: nothing here
  reads the music's bars);
- **drops**: beats where the next bar is much louder than the two bars before (by `drop_rise_db` or more), the
  strongest of any close together.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
from pathlib import Path

import numpy as np

from bundle.core import logger
from bundle.core.data import Data, Field

from .analysis import AnalysisError, Stages, _key, identify, read_probe, remove_partials, run_tool, tool_versions

log = logger.get_logger(__name__)

SOUNDTRACK_VERSION = 1
PROBE_TIMEOUT_S = 60.0
BANDS = 24  # log-spaced spectrum bands the onsets are measured in


class SoundtrackConfig(Data):
    """How a soundtrack is measured; every field is part of the analysis' key."""

    rate: int = Field(default=22050, ge=8000, le=48000)
    window: int = Field(default=1024, ge=256, le=8192)  # samples per spectrum
    hop: int = Field(default=256, ge=64, le=4096)  # samples between spectra: the onsets' and beats' resolution
    min_bpm: float = Field(default=60.0, gt=0)
    max_bpm: float = Field(default=200.0, gt=0)
    prior_bpm: float = Field(default=120.0, gt=0)  # the tempo prior's centre
    prior_octaves: float = Field(default=1.0, gt=0)  # ...and its width, in octaves
    tightness: float = Field(default=100.0, gt=0)  # how much a beat may stray from the tempo to sit on an onset
    drop_rise_db: float = Field(default=6.0, gt=0)  # a drop: the next bar this much louder than the two bars before
    min_drop_gap_beats: int = Field(default=8, ge=1)  # drops closer than this many beats: only the strongest counts
    energy_window_s: float = Field(default=0.5, gt=0)  # the energy curve's step
    timeout_factor: float = Field(default=4.0, gt=0)
    timeout_floor_s: float = Field(default=120.0, gt=0)


class Beat(Data):
    t: float  # seconds of the soundtrack's own time
    strength: float  # the onset strength there, 0-1 of the track's strongest
    energy: float  # the beat's loudness, 0 the track's quiet end to 1 its loud end
    loudness_db: float  # RMS dBFS from this beat to the next
    downbeat: bool = False  # the first beat of a bar (an estimate)


class Drop(Data):
    t: float  # the beat where it lands
    beat: int  # that beat's index
    rise_db: float  # how much louder the next bar is than the two bars before


class SoundtrackAnalysis(Data):
    """One soundtrack's measurements, versioned; every time is in seconds of the soundtrack's own time."""

    version: int = SOUNDTRACK_VERSION
    key: str
    sha256: str
    name: str
    duration_s: float
    tools: dict[str, str]
    config: SoundtrackConfig
    tempo_bpm: float | None  # None: no steady beat was found (no beats either)
    tempo_confidence: float  # the autocorrelation's peak against its mean, 0 (no pulse) to 1
    beats: list[Beat]
    drops: list[Drop]
    energy: list[float]  # RMS dBFS every `config.energy_window_s` from 0, for display
    silent: bool


# Pure measurements of mono PCM


def _db(value: float) -> float:
    return 20 * math.log10(value) if value > 1e-10 else -200.0


def onset_strength(pcm: np.ndarray, config: SoundtrackConfig) -> np.ndarray:
    """Spectral flux: per hop, the summed increase of log magnitude since the previous spectrum, its slow trend removed.
    The spectrum is pooled into BANDS log-spaced bands first, so each octave counts alike and a bright hi-hat on the
    off-beat does not outweigh the kick on the beat. Spectrum `i` is centred on sample `i * hop`, so onset `i` is at
    `i * hop / rate` seconds."""
    window, hop = config.window, config.hop
    padded = np.pad(pcm.astype(np.float32), (window // 2, window // 2))
    count = max(1, 1 + (len(padded) - window) // hop)
    frames = np.lib.stride_tricks.sliding_window_view(padded, window)[::hop][:count]
    magnitude = np.abs(np.fft.rfft(frames * np.hanning(window).astype(np.float32), axis=1))
    edges = np.unique(np.geomspace(1, magnitude.shape[1], BANDS + 1).astype(int))
    bands = np.add.reduceat(magnitude, edges[:-1], axis=1) / np.diff(edges)
    spectra = np.log1p(100 * bands)
    flux = np.clip(np.diff(spectra, axis=0, prepend=spectra[:1]), 0, None).sum(axis=1)
    kernel = np.ones(31) / 31  # about 0.36 s at the defaults
    middle = len(kernel) // 2
    # Centre on the flux, even when it is shorter than the smoothing kernel.
    trend = np.convolve(flux, kernel, mode="full")[middle : middle + len(flux)]
    return np.clip(flux - trend, 0, None)


def tempo(onsets: np.ndarray, config: SoundtrackConfig) -> tuple[float | None, float]:
    """The beat period's tempo in BPM, from the onsets' autocorrelation weighted by the prior, and its confidence."""
    frames_per_s = config.rate / config.hop
    centred = onsets - onsets.mean()
    if float(np.abs(centred).sum()) <= 1e-9:
        return None, 0.0
    spectrum = np.fft.rfft(centred, n=2 * len(centred))
    correlation = np.fft.irfft(np.abs(spectrum) ** 2)[: len(centred)]
    shortest = max(1, int(frames_per_s * 60 / config.max_bpm))
    longest = min(len(correlation) - 2, math.ceil(frames_per_s * 60 / config.min_bpm))
    if longest <= shortest:
        return None, 0.0
    lags = np.arange(shortest, longest + 1)
    bpm = 60 * frames_per_s / lags
    prior = np.exp(-0.5 * (np.log2(bpm / config.prior_bpm) / config.prior_octaves) ** 2)
    weighted = correlation[lags] * prior
    best = int(np.argmax(weighted))
    lag = float(lags[best])
    if 0 < best < len(lags) - 1:  # a parabola through the peak and its neighbours: the period between two lags
        a, b, c = weighted[best - 1], weighted[best], weighted[best + 1]
        if a - 2 * b + c < 0:
            lag += 0.5 * (a - c) / (a - 2 * b + c)
    confidence = float(np.clip(correlation[lags[best]] / max(float(correlation[0]), 1e-12), 0, 1))
    return 60 * frames_per_s / lag, confidence


def track_beats(onsets: np.ndarray, bpm: float, config: SoundtrackConfig) -> list[int]:
    """Beat frames by dynamic programming: each beat's score is its onset strength plus the best earlier beat's score,
    less a penalty for the gap's departure from the period (squared, in log), then the best path is traced back."""
    period = config.rate / config.hop * 60 / bpm
    strength = onsets / max(float(onsets.std()), 1e-9)
    score = strength.copy()
    back = np.full(len(onsets), -1)
    gaps = np.arange(round(period / 2), round(2 * period) + 1)
    penalty = -config.tightness * np.log(gaps / period) ** 2
    for i in range(len(onsets)):
        earlier = i - gaps
        valid = earlier >= 0
        if valid.any():
            candidates = score[earlier[valid]] + penalty[valid]
            j = int(np.argmax(candidates))
            if candidates[j] > 0:
                score[i] += candidates[j]
                back[i] = earlier[valid][j]
    # End on the best-scoring beat in the last period, then follow the links back.
    tail = max(0, len(onsets) - round(period))
    beat = tail + int(np.argmax(score[tail:]))
    path = []
    while beat >= 0:
        path.append(beat)
        beat = int(back[beat])
    return sorted(path)


def energy_curve(pcm: np.ndarray, rate: int, step_s: float) -> list[float]:
    size = max(1, round(rate * step_s))
    return [
        round(_db(math.sqrt(float(np.mean(np.square(pcm[i : i + size], dtype=np.float64))))), 2)
        for i in range(0, len(pcm), size)
    ]


def measure(pcm: np.ndarray, config: SoundtrackConfig) -> tuple[float | None, float, list[Beat], list[Drop]]:
    """Tempo, beats (with strength, energy and the estimated downbeats) and drops of mono PCM at `config.rate`."""
    onsets = onset_strength(pcm, config)
    bpm, confidence = tempo(onsets, config)
    if bpm is None:
        return None, 0.0, [], []
    frames = track_beats(onsets, bpm, config)
    times = [frame * config.hop / config.rate for frame in frames]
    starts = [round(t * config.rate) for t in times]
    gap = round(float(np.median(np.diff(starts)))) if len(starts) > 1 else len(pcm)
    kept = [i for i, start in enumerate(starts) if start + gap // 2 <= len(pcm)] or [0]  # a beat as the sound ends is not one
    frames, times, starts = [frames[i] for i in kept], [times[i] for i in kept], [starts[i] for i in kept]
    edges = [*starts, min(len(pcm), starts[-1] + gap)]  # the last beat lasts one typical beat
    loudness = [
        _db(math.sqrt(float(np.mean(np.square(pcm[a:b], dtype=np.float64))))) if b > a else -200.0
        for a, b in itertools.pairwise(edges)
    ]
    quiet, loud = np.percentile(loudness, 10), np.percentile(loudness, 95)
    peak = max(float(onsets.max()), 1e-9)
    phase = max(range(4), key=lambda p: (sum(onsets[f] for f in frames[p::4]), -p))
    beats = [
        Beat(
            t=round(t, 4),
            strength=round(float(onsets[frame]) / peak, 4),
            energy=round(float(np.clip((db - quiet) / max(loud - quiet, 1e-6), 0, 1)), 4),
            loudness_db=round(db, 2),
            downbeat=index % 4 == phase,
        )
        for index, (t, frame, db) in enumerate(zip(times, frames, loudness, strict=True))
    ]
    return round(bpm, 3), round(confidence, 4), beats, drops(beats, config)


def drops(beats: list[Beat], config: SoundtrackConfig) -> list[Drop]:
    """Beats where the next bar (4 beats) is `drop_rise_db` louder than the two bars (8 beats) before, keeping only the
    strongest of drops closer than `min_drop_gap_beats`."""

    def power(group: list[Beat]) -> float:
        return 10 * math.log10(sum(10 ** (b.loudness_db / 10) for b in group) / len(group))

    rises = [(power(beats[i : i + 4]) - power(beats[i - 8 : i]), i) for i in range(8, len(beats) - 3)]
    found: list[Drop] = []
    for rise, index in sorted(rises, key=lambda r: (-r[0], r[1])):
        if rise < config.drop_rise_db:
            break
        if all(abs(index - other.beat) >= config.min_drop_gap_beats for other in found):
            found.append(Drop(t=beats[index].t, beat=index, rise_db=round(rise, 2)))
    return sorted(found, key=lambda d: d.t)


# The analysis of one soundtrack


class Soundtracks:
    """Soundtrack analyses under `root/<sha256>/`, one file per configuration, each made once."""

    def __init__(self, root: Path, config: SoundtrackConfig | None = None) -> None:
        self.root, self.config = root, config or SoundtrackConfig()
        self._turn = asyncio.Lock()  # one decode at a time: two requests for one track make one file

    def identify(self, source: Path) -> str:
        """The soundtrack's digest, cached in this root: identifying it never writes into the footage's analysis."""
        return identify(source, self.root / "identities.json")

    def key(self, tools: dict[str, str]) -> str:
        return _key(
            "soundtrack", SOUNDTRACK_VERSION, tools.get("ffmpeg"), tools.get("numpy"), self.config.model_dump(mode="json")
        )

    async def analyze(self, source: Path, sha256: str, name: str) -> SoundtrackAnalysis:
        """`source`'s analysis (published as `name`, its bytes' digest `sha256`): read back when it was made before."""
        async with self._turn:
            tools = await tool_versions()
            if tools["ffmpeg"] == "missing" or tools["ffprobe"] == "missing":
                raise AnalysisError("FFmpeg is not installed on this host")
            stages, key = Stages(self.root / sha256), self.key(tools)
            if (found := stages.load("soundtrack", key, SoundtrackAnalysis)) is not None:
                return found
            remove_partials(stages.folder)
            try:
                analysis = await self._measure(source, sha256, name, key, tools)
            except AnalysisError as error:  # the tools name the file by its path on this host; the owner knows its name
                raise AnalysisError(str(error).replace(str(source), name)) from None
            stages.save("soundtrack", key, analysis)
            log.info(
                "soundtrack %s: %s BPM, %d beats, %d drops",
                sha256[:12],
                analysis.tempo_bpm,
                len(analysis.beats),
                len(analysis.drops),
            )
            return analysis

    async def _measure(self, source: Path, sha256: str, name: str, key: str, tools: dict[str, str]) -> SoundtrackAnalysis:
        config = self.config
        output, _ = await run_tool(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(source)], PROBE_TIMEOUT_S
        )
        probe = read_probe(json.loads(output or b"{}"))
        if probe.audio is None:
            raise AnalysisError(f"{name} has no sound stream")
        timeout = max(config.timeout_floor_s, (probe.duration_s or 0) * config.timeout_factor)
        # The same clock as the footage's sound: a delayed start or a gap is silence, from the first presented time.
        align = f"aresample={config.rate}:async=1:first_pts=0:min_hard_comp=0.002"
        argv = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-map", "0:a:0"]
        if probe.duration_s:
            argv += ["-t", str(probe.duration_s)]
        argv += ["-af", align, "-ac", "1", "-ar", str(config.rate), "-f", "f32le", "-"]
        pcm_bytes, _ = await run_tool(argv, timeout)
        pcm = np.frombuffer(pcm_bytes, dtype="<f4")
        if not len(pcm):
            raise AnalysisError(f"FFmpeg decoded no sound of {name}")
        bpm, confidence, beats, found = await asyncio.to_thread(measure, pcm, config)
        return SoundtrackAnalysis(
            key=key,
            sha256=sha256,
            name=name,
            duration_s=round(len(pcm) / config.rate, 4),
            tools=tools,
            config=config,
            tempo_bpm=bpm,
            tempo_confidence=confidence,
            beats=beats,
            drops=found,
            energy=energy_curve(pcm, config.rate, config.energy_window_s),
            silent=bool(np.max(np.abs(pcm)) < 1e-4),
        )
