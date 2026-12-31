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

"""Where a track's cues go, which tracks are compatible with it, and how closely two decks are held together."""

from __future__ import annotations

from collections.abc import Iterable

from bundle.core.data import Data, Field

from .keys import Relation, relation, tempo_shift
from .model import Analysis, Cue, Phrase, Track

EASY_TEMPO = 6.0  # percent: the tempo fader's usual range, and about where a changed tempo starts to be heard
BLEND_BEATS = 64  # the least a mix out leaves to blend in: 16 bars, more than many an outro
_KEY_COST: dict[Relation, float] = {"same": 0, "relative": 0.5, "neighbour": 0.7, "unknown": 3, "clash": 6}
MIX_IN, DROP, BREAK, DROP_2, MIX_OUT = "#28E214", "#E62828", "#305AFF", "#E0641B", "#B432FF"


class Match(Data):
    track: str
    tempo_pct: float
    relation: Relation


def suggest_cues(analysis: Analysis) -> list[Cue]:
    """Hot cues where a mix happens, from the phrases: mix in, the drop, the break, the second drop, mix out."""
    sections: list[Phrase] = []
    for phrase in analysis.phrases:
        if sections and sections[-1].kind == phrase.kind:
            sections[-1] = sections[-1].model_copy(update={"last": phrase.last, "end": phrase.end})
        else:
            sections.append(phrase)
    if not sections:
        return []

    def after(t: float, *kinds: str) -> Phrase | None:
        return next((section for section in sections if section.kind in kinds and section.start > t), None)

    first = sections[0].start
    drop = after(first, "Chorus") or after(first, "Up", "Verse")
    calm = after(drop.start, "Down", "Bridge", "Verse") if drop else None
    second = after(calm.start, "Chorus") if calm else None
    downbeat = next(
        (beat for beat, number in zip(analysis.beats, analysis.numbers, strict=True) if number == 1 and beat >= first), first
    )
    last = analysis.phrases[-1].last
    ending = next((phrase for phrase in reversed(analysis.phrases) if last - phrase.first >= BLEND_BEATS), None)
    plan = [(sections[0], "Mix in", MIX_IN), (drop, "Drop", DROP), (calm, "Break", BREAK)]
    plan += [(second, "Drop 2", DROP_2), (ending, "Mix out", MIX_OUT)]
    cues: list[Cue] = []
    for pad, (section, name, color) in enumerate(plan):
        t = None if section is None else section.start if pad else downbeat
        if t is not None and all(cue.t != t for cue in cues) and (pad == 0 or t > downbeat):
            cues.append(Cue(t=t, hot=pad, name=name, color=color))
    return cues


def _cost(playing: Track, other: Track) -> tuple[float, Match] | None:
    shift = tempo_shift(playing.bpm or 0, other.bpm or 0)
    if shift is None or abs(shift) > EASY_TEMPO:
        return None
    related = relation(playing.camelot, other.camelot)
    return abs(shift) / 2 + _KEY_COST[related], Match(track=other.id, tempo_pct=shift, relation=related)


def matches(playing: Track, tracks: Iterable[Track], limit: int = 12) -> list[Match]:
    """The tracks that follow `playing` most easily: within the fader's range and in a key that blends, best first."""
    found = [cost for other in tracks if other.id != playing.id and (cost := _cost(playing, other)) is not None]
    blends = [cost for cost in found if cost[1].relation in ("same", "relative", "neighbour")]
    return [match for _, match in sorted(blends, key=lambda cost: cost[0])[:limit]]


# Beatmatching: what was measured between two decks


class PhaseSample(Data):
    """At `t` seconds of the check, the incoming deck's beat was `phase_ms` ahead (+) of the playing deck's."""

    t: float = Field(ge=0)
    phase_ms: float


class Check(Data):
    """What the decks measured while the owner asked for it, from their positions on the two beat grids."""

    origin: str
    target: str
    by_ear: bool = False  # the meters were hidden
    beat_offset: int | None = Field(default=None, ge=0, le=3)  # beats between the two bars; None: a grid has no known bars
    both_basses: bool = False  # both LOW EQs open with both decks heard
    samples: list[PhaseSample] = Field(min_length=8, max_length=2000)


class Reading(Data):
    """What a check shows. A value that was not steady enough to exist is None, never an average of something moving."""

    tempo_pct: float  # the incoming deck's tempo against the playing one's
    tempo_matched: bool
    moved_ms: float  # how far the offset travelled during the check
    offset_ms: float | None  # the incoming beat against the playing one, + is early
    aligned: bool
    beats_apart: int | None


# Studio's working limits, not a standard: two kicks this close are usually heard as one, and at this tempo difference
# they stay so for about 20 seconds.
ALIGNED_MS = 10.0
MATCHED_PCT = 0.05
STEADY_MS = 20.0  # an offset that travels further than this during a check has no single value


def read(check: Check) -> Reading:
    """The straight line through the samples: its slope is the tempo difference, its middle the offset."""
    count = len(check.samples)
    times, phases = [sample.t for sample in check.samples], [sample.phase_ms for sample in check.samples]
    mean_t, mean = sum(times) / count, sum(phases) / count
    spread = sum((t - mean_t) ** 2 for t in times)
    slope = sum((t - mean_t) * (p - mean) for t, p in zip(times, phases, strict=True)) / spread if spread else 0.0
    moved = abs(slope) * (max(times) - min(times))
    steady = moved <= STEADY_MS
    return Reading(
        tempo_pct=round(slope / 10, 2),  # 10 ms gained each second is 1%
        tempo_matched=abs(slope / 10) <= MATCHED_PCT,
        moved_ms=round(moved, 1),
        offset_ms=round(mean, 1) if steady else None,
        aligned=steady and abs(mean) <= ALIGNED_MS,
        beats_apart=check.beat_offset if steady else None,
    )
