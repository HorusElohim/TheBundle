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

"""What a DJ friend would say about the library: where the cues go, what mixes next, how last night's set moved."""

from __future__ import annotations

import itertools
from collections.abc import Iterable
from datetime import datetime
from typing import Literal

from bundle.core.data import Data, Field

from .keys import Relation, relation, tempo_shift
from .model import Analysis, Cue, Phrase, RecordedSet, Track

EASY_TEMPO = 6.0  # percent: the tempo fader's usual range, and about where a changed tempo starts to be heard
BLEND_BEATS = 64  # the least a mix out leaves to blend in: 16 bars, more than many an outro
SKIP_S = 40.0  # a track followed by another this soon was tried, not played
_KEY_COST: dict[Relation, float] = {"same": 0, "relative": 0.5, "neighbour": 0.7, "unknown": 3, "clash": 6}
MIX_IN, DROP, BREAK, DROP_2, MIX_OUT = "#28E214", "#E62828", "#305AFF", "#E0641B", "#B432FF"

Verdict = Literal["smooth", "tempo", "key", "both", "unknown", "skipped"]


class Match(Data):
    track: str
    tempo_pct: float
    relation: Relation


class Transition(Data):
    origin: str
    target: str
    at: datetime
    played_s: float  # how long the origin had been the latest track
    tempo_pct: float | None
    relation: Relation
    verdict: Verdict
    bridge: str | None = None  # a track of the library that would sit well between the two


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


def _bridge(origin: Track, target: Track, tracks: Iterable[Track]) -> str | None:
    """The library's track that blends with both sides, if there is one."""
    best: tuple[float, str] | None = None
    for middle in tracks:
        if middle.id in (origin.id, target.id):
            continue
        into, out = _cost(origin, middle), _cost(middle, target)
        if into is None or out is None or "clash" in (into[1].relation, out[1].relation):
            continue
        if "unknown" not in (into[1].relation, out[1].relation) and (best is None or into[0] + out[0] < best[0]):
            best = (into[0] + out[0], middle.id)
    return best[1] if best else None


def review(recorded: RecordedSet, tracks: dict[str, Track]) -> list[Transition]:
    """Each step of the set from one track to the next, judged on tempo and key alone: the mix itself is not recorded."""
    transitions = []
    for play, following in itertools.pairwise(recorded.plays):
        origin, target = tracks[play.track], tracks[following.track]
        shift, related = tempo_shift(origin.bpm or 0, target.bpm or 0), relation(origin.camelot, target.camelot)
        played = (following.at - play.at).total_seconds()
        jump, clash = shift is not None and abs(shift) > EASY_TEMPO, related == "clash"
        verdict: Verdict
        if played < SKIP_S or origin.id == target.id:
            verdict = "skipped"
        elif jump or clash:
            verdict = "both" if jump and clash else "tempo" if jump else "key"
        else:
            verdict = "unknown" if shift is None or related == "unknown" else "smooth"
        rough = verdict in ("tempo", "key", "both")
        transitions.append(
            Transition(
                origin=origin.id,
                target=target.id,
                at=following.at,
                played_s=played,
                tempo_pct=shift,
                relation=related,
                verdict=verdict,
                bridge=_bridge(origin, target, tracks.values()) if rough else None,
            )
        )
    return transitions


# Practice: how well two decks were held together


class PhaseSample(Data):
    """At `t` seconds of the check, the incoming deck's beat was `phase_ms` ahead (+) of the playing deck's."""

    t: float = Field(ge=0)
    phase_ms: float


class Check(Data):
    """What the practice decks measured while the owner asked for a check."""

    origin: str
    target: str
    by_ear: bool = False  # the helpers were hidden
    beat_offset: int = Field(default=0, ge=0, le=3)  # how many beats the two bars are apart
    both_basses: bool = False  # both LOW EQs open with both decks heard
    samples: list[PhaseSample] = Field(min_length=8, max_length=2000)


class Grade(Data):
    score: int  # 0 to 100
    phase_ms: float  # the typical gap, signed as the samples
    drift_ms_per_min: float
    advice: list[str]  # the most useful first; empty when there is nothing to fix


TIGHT_MS = 10.0  # closer than this, two kicks sound as one
STEADY_MS_PER_MIN = 30.0


def grade(check: Check) -> Grade:
    """Judge a check: the gap between the kicks, how fast it grows, and whether the bars and basses agree."""
    count = len(check.samples)
    times, phases = [sample.t for sample in check.samples], [sample.phase_ms for sample in check.samples]
    mean_t, mean = sum(times) / count, sum(phases) / count
    spread = sum((t - mean_t) ** 2 for t in times)
    slope = sum((t - mean_t) * (p - mean) for t, p in zip(times, phases, strict=True)) / spread if spread else 0.0
    drift, gap = slope * 60, abs(mean)
    advice = []
    if abs(drift) > STEADY_MS_PER_MIN:
        way = "faster" if drift > 0 else "slower"
        fix = "down" if drift > 0 else "up"
        advice.append(f"The incoming deck runs {way}: bring its tempo {fix} by about {abs(drift) / 600:.2f}%.")
    if gap > TIGHT_MS:
        where, push = ("ahead", "hold the jog back") if mean > 0 else ("behind", "push the jog forward")
        advice.append(f"The incoming kick is {gap:.0f} ms {where}: {push} a touch.")
    if check.beat_offset:
        beats = "1 beat" if check.beat_offset == 1 else f"{check.beat_offset} beats"
        advice.append(f"The bars are {beats} apart: start the incoming track on the playing track's 1.")
    if check.both_basses:
        advice.append("Both basses are open: turn one LOW down before the other comes up.")
    lost = min(55.0, max(0.0, gap - 4) * 1.6) + min(30.0, abs(drift) / 8)
    lost += (10 if check.beat_offset else 0) + (5 if check.both_basses else 0)
    return Grade(score=round(100 - lost), phase_ms=round(mean, 1), drift_ms_per_min=round(drift, 1), advice=advice)
