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

"""The sound itself: decoded by FFmpeg, measured and cut by NumPy on the beat grid, written as a new file.

rekordbox counts an MP3's time from its first frame, a player from its first sound, and how much the two differ depends
on the encoder that made the file. `align` measures it, so a beat drawn or cut is the beat that is heard.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import numpy as np

from bundle.core.data import Data, Field

from ..analysis import run_tool
from .model import WAVE_RATE, Analysis, Cue, Phrase

RATE = 44100
CHANNELS = 2
DECODE_TIMEOUT_S = 180.0
LEAD_S = 0.005  # a cut lands this much before its beat, so the beat's attack is whole
FADE_S = 0.005  # and blends with what played before it, so no cut clicks
SEARCH_S = 0.08
MIN_CONTRAST = 3.0  # how far the best offset must stand out before it is believed


class Alignment(Data):
    """Heard time = rekordbox time + `offset_s`. `measured` is False when the beats are too soft to tell (offset 0)."""

    offset_s: float = 0.0
    measured: bool = False


class Block(Data):
    """A stretch of the grid, from beat `first` up to `last`, played `repeat` times."""

    first: int = Field(ge=0)
    last: int = Field(ge=1)
    repeat: int = Field(default=1, ge=1, le=8)


async def decode(source: Path, channels: int = CHANNELS, filters: str = "anull", rate: int = RATE) -> np.ndarray:
    """`source` as float samples, one row per moment and one column per channel."""
    argv = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-map", "0:a:0", "-af", filters]
    raw, _ = await run_tool([*argv, "-ac", str(channels), "-ar", str(rate), "-f", "f32le", "-"], DECODE_TIMEOUT_S)
    return np.frombuffer(raw, dtype="<f4").reshape(-1, channels)


async def encode(pcm: np.ndarray, target: Path, title: str, artist: str) -> None:
    """Write `pcm` as a 16-bit AIFF (uncompressed, and unlike WAV it carries its name into rekordbox)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    raw, partial = (target.with_name(f".{uuid.uuid4().hex}.{kind}") for kind in ("f32", "aiff"))
    try:
        pcm.astype("<f4").tofile(raw)
        argv = ["ffmpeg", "-nostdin", "-v", "error", "-f", "f32le", "-ar", str(RATE), "-ac", str(pcm.shape[1])]
        argv += ["-i", str(raw), "-c:a", "pcm_s16be", "-write_id3v2", "1"]
        await run_tool([*argv, "-metadata", f"title={title}", "-metadata", f"artist={artist}", str(partial)], DECODE_TIMEOUT_S)
        os.replace(partial, target)
    finally:
        raw.unlink(missing_ok=True)
        partial.unlink(missing_ok=True)


def align(pcm: np.ndarray, beats: list[float]) -> Alignment:
    """Where the attacks of `pcm` (one channel, high-passed: attacks are sharpest there) sit around the grid's beats."""
    hop, window = RATE // 1000, RATE // 200
    total = np.concatenate([[0.0], np.cumsum(np.square(pcm, dtype=np.float64))])
    ends = np.arange(window, len(pcm) + 1, hop)
    if len(ends) < 2 or not beats:
        return Alignment()
    level = np.log(np.sqrt(np.maximum(total[ends] - total[ends - window], 0) / window) + 1e-3)
    attack = np.convolve(np.clip(np.diff(level, prepend=level[0]), 0, None), np.ones(5) / 5, "same")
    frames = np.rint((np.asarray(beats) * RATE - window) / hop).astype(int)
    reach = round(SEARCH_S * RATE / hop)
    frames = frames[(frames >= reach) & (frames < len(attack) - reach)]
    if not len(frames):
        return Alignment()
    strength = np.array([attack[frames + offset].mean() for offset in range(-reach, reach + 1)])
    best = int(strength.argmax())
    if strength[best] < MIN_CONTRAST * max(float(np.median(strength)), 1e-9):
        return Alignment()
    return Alignment(offset_s=round((best - reach) * hop / RATE, 4), measured=True)


async def measure_alignment(source: Path, beats: list[float]) -> Alignment:
    return align((await decode(source, 1, "highpass=f=3000,highpass=f=3000"))[:, 0], beats)


def _span(block: Block, beats: list[float]) -> tuple[float, float]:
    return beats[block.first], beats[block.last]


def splice(pcm: np.ndarray, blocks: list[Block], beats: list[float], offset_s: float) -> np.ndarray:
    """The blocks' sound one after the other, each starting on its beat, with what came before faded out over the cut."""
    fade = round(FADE_S * RATE)
    ramp = np.linspace(0, 1, fade, dtype=np.float32)[:, None]
    padded = np.concatenate([pcm, np.zeros((fade, pcm.shape[1]), dtype=pcm.dtype)])
    pieces: list[np.ndarray] = []
    tail: np.ndarray | None = None
    tail_at = -1
    for block in blocks:
        a, b = (min(max(round((t + offset_s - LEAD_S) * RATE), 0), len(pcm)) for t in _span(block, beats))
        for _ in range(block.repeat):
            piece = padded[a:b].copy()
            if tail is None:
                piece[:fade] *= ramp
            elif tail_at != a:  # a cut that continues where the last one stopped is no cut
                piece[:fade] = piece[:fade] * ramp + tail * (1 - ramp)
            pieces.append(piece)
            tail, tail_at = padded[b : b + fade], b
    joined = np.concatenate(pieces)
    joined[-fade:] *= ramp[::-1]
    return joined


def splice_analysis(analysis: Analysis, wave: bytes, blocks: list[Block], cues: list[Cue]) -> tuple[Analysis, bytes, list[Cue]]:
    """The grid, phrases, waveform and cues of the spliced sound, on its own clock."""
    beats: list[float] = []
    numbers: list[int] = []
    tempos: list[float] = []
    phrases: list[Phrase] = []
    kept: dict[int, Cue] = {}
    columns = bytearray()
    at = LEAD_S  # the first beat's attack comes this long after the file starts
    for block in blocks:
        start, end = _span(block, analysis.beats)
        for _ in range(block.repeat):
            shift, base = at - start, len(beats) - block.first
            beats += [round(t + shift, 4) for t in analysis.beats[block.first : block.last]]
            numbers += analysis.numbers[block.first : block.last]
            tempos += analysis.tempos[block.first : block.last]
            for phrase in analysis.phrases:
                first, last = max(phrase.first, block.first), min(phrase.last, block.last)
                if last > first:
                    begin, finish = (round(analysis.beats[i] + shift, 4) for i in (first, last))
                    phrases.append(Phrase(kind=phrase.kind, first=first + base, last=last + base, start=begin, end=finish))
            for index, cue in enumerate(cues):
                if start <= cue.t < end and index not in kept:
                    ends = None if cue.end is None or cue.end > end else round(cue.end + shift, 4)
                    kept[index] = cue.model_copy(update={"t": round(cue.t + shift, 4), "end": ends})
            at += end - start
            columns += wave[
                3 * round(start * WAVE_RATE) : 3 * (round(start * WAVE_RATE) + round(at * WAVE_RATE) - len(columns) // 3)
            ]
    beats.append(round(at, 4))  # the grid closes on the beat after the last
    numbers.append(numbers[-1] % 4 + 1)
    tempos += tempos[-1:]
    return (
        Analysis(beats=beats, numbers=numbers, tempos=tempos, phrases=phrases),
        bytes(columns),
        sorted(kept.values(), key=lambda cue: cue.t),
    )
