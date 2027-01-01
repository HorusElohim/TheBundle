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

"""Best moments: a project's analysed footage cut into source-time segments, each scored from cues anyone can check,
and a diverse selection of them for the director. Nothing here orders an edit.

`rank` reads only what the analysis wrote (scenes, sampled signals, sound windows, fingerprints, descriptions); the
same manifests and configuration give the same ranking, byte for byte. Each segment gets a quality score (sharpness,
exposure, stability) and an interest score from five components: `action` (what moves in the picture), `sound`
(louder than the rest of its clip), `expression` (faces, people and emotional words in the local model's description:
an estimate, and said to be one), `moment` (a sound onset or a burst of motion) and `distinct` (unlike the rest of the
footage). A component with no evidence (no sound, no description) is left out rather than counted as zero, so a quiet,
still shot can win on what it does have. Unusable segments are rejected with the reason: too short, blurry or
featureless, too dark, overexposed, or a near-copy of a segment already selected.

`compare` scores a selection against a reference (an owner's annotated ranges, which `rank` never sees), and
`baseline` is the cue-free selection it is measured against.
"""

from __future__ import annotations

import itertools
import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import numpy as np

from bundle.core.data import Data, Field

from .analysis import Manifest, Scene, SceneMetrics, _key, scene_metrics

SCORER_VERSION = 5
# Stills this close in time and picture are one burst. Measured on real handheld phone photos: repeats of a subject
# correlated 0.86 or more, up to 5 s apart; different shots 0.81 or less.
BURST_S, BURST_ALIKE = 10.0, 0.84
STILL_S = 1.0  # how long a still counts for, wherever a duration is needed
COMPONENTS = ("action", "sound", "expression", "moment", "distinct")
# Words of the describer's answer (the analysis asks for who is there, what they do, the light and the mood).
EXPRESSION = re.compile(
    r"\b(smil\w*|laugh\w*|grin\w*|cry|crie[sd]|crying|tears|cheer\w*|celebrat\w*|hug\w*|kiss\w*|danc\w*|jump\w*|"
    r"surpris\w*|excite\w*|shout\w*|scream\w*|applau\w*|wav(e|es|ed|ing)|sing(s|ing)|joy\w*|happ(y|ily|iness))\b",
    re.IGNORECASE,
)
TONE = re.compile(r"\b(joyful|playful|festive|energetic|lively|tense|dramatic|romantic|cheerful|exciting|fun)\b", re.I)
PEOPLE = re.compile(
    r"\b(person|people|man|men|woman|women|child|children|kid|kids|boy|girl|baby|face|faces|friends|family|crowd|"
    r"couple|dog|cat)\b",
    re.IGNORECASE,
)


class MomentsConfig(Data):
    """How segments are cut, scored and selected; every field is part of the ranking's key."""

    segment_s: float = Field(default=4.0, gt=0)  # a long scene is cut into equal segments of about this length
    max_segment_s: float = Field(default=6.0, gt=0)  # a scene up to this long is one segment
    min_segment_s: float = Field(default=1.0, ge=0)  # a shorter one is too short to use
    max_selected: int = Field(default=12, ge=1)
    min_score: float = Field(default=0.35, ge=0, le=1)  # eligibility floor on the unpenalized score
    blur_sharpness: float = 20.0  # mean Laplacian variance of the sampled frames below which a segment is blurry
    crisp_sharpness: float = 400.0  # ...and at which sharpness scores full
    dark_exposure: float = 0.08  # mean luma (0-1) below which a segment is too dark
    dark_fraction: float = 0.85  # or this share of crushed shadows
    bright_exposure: float = 0.92
    clipped_fraction: float = 0.6  # this share of clipped highlights is overexposed
    motion_full: float = 15.0  # residual motion (mean luma change per sample, 0-255) at which action scores full
    onset_db: tuple[float, float] = (3.0, 12.0)  # a sound jump between windows: no moment at the first, full at the second
    similarity_scale: float = 48.0  # mean RGB difference (0-255) between fingerprints at which similarity reaches 0
    duplicate_similarity: float = Field(default=0.85, gt=0, le=1)  # this alike to a selected segment: a near-copy
    similarity_penalty: float = 0.3  # taken off, scaled, from a segment more than half alike a selected one
    source_penalty: float = 0.08  # taken off for each segment already selected from the same file
    quality_weight: float = Field(default=0.35, ge=0, le=1)  # score = quality x this + interest x the rest
    weights: dict[str, float] = Field(
        default_factory=lambda: {"action": 0.25, "sound": 0.2, "expression": 0.2, "moment": 0.2, "distinct": 0.15}
    )


@dataclass(frozen=True)
class Footage:
    """One analysed source as the ranker reads it."""

    media_id: str
    name: str  # the file's name in this project (a manifest names the source as it was first analysed)
    manifest: Manifest
    manifest_file: str  # names the manifest's key, so the ranking's key changes with the analysis
    fingerprints: np.ndarray | None = None  # frames x height x width x RGB, at manifest.fingerprints.fps
    captured_at: datetime | None = None


Rejection = Literal["too_short", "blurry", "dark", "overexposed", "duplicate"]


class Candidate(Data):
    """A segment of one source, `start_s` to `end_s` seconds of its own time (`end_s` None: a still)."""

    id: str  # stable and unique in the project: the file's media id and the segment's start
    media_id: str
    name: str
    sha256: str
    scene: int
    start_s: float
    end_s: float | None
    rank: int | None = None  # 1 is the first selected; rejected segments come last
    selected: bool = False
    score: float  # quality x quality_weight + interest x (1 - quality_weight)
    quality: float
    interest: float
    components: dict[str, float | None]  # None: no evidence for that component here
    cues: list[str]  # why, in words, each one a measured fact; descriptions' cues are marked as estimates
    rejected: Rejection | None = None
    rejection: str | None = None
    duplicate_of: str | None = None
    description: str | None = None


class Ranking(Data):
    """A project's candidates: the selection first, in the order it was picked, then the rest by score."""

    scorer: str = f"moments-{SCORER_VERSION}"
    key: str
    time_basis: str = "source seconds"
    config: MomentsConfig
    sources: dict[str, str]  # media id -> the analysis manifest it was ranked from
    candidates: list[Candidate]
    unavailable: list[str] = Field(default_factory=list)


# Segments


def segments(scene: Scene, config: MomentsConfig) -> list[tuple[float, float | None]]:
    """A scene as one segment, or, past `max_segment_s`, as equal segments of about `segment_s`."""
    if scene.end_s is None:
        return [(scene.start_s, None)]
    length = scene.end_s - scene.start_s
    count = 1 if length <= config.max_segment_s else max(1, round(length / config.segment_s))
    step = length / count
    return [(round(scene.start_s + i * step, 4), round(scene.start_s + (i + 1) * step, 4)) for i in range(count)]


def _clip(value: float) -> float:
    return min(1.0, max(0.0, value))


def _r(value: float | None) -> float | None:
    return None if value is None else round(float(value), 4)


# Scoring one segment


def _quality(metrics: SceneMetrics, config: MomentsConfig) -> tuple[float, list[str], tuple[Rejection, str] | None]:
    cues: list[str] = []
    sharp = metrics.sharpness or 0.0
    low, high = math.log10(config.blur_sharpness + 1), math.log10(config.crisp_sharpness + 1)
    sharpness = _clip((math.log10(sharp + 1) - low) / (high - low))
    exposure = metrics.exposure if metrics.exposure is not None else 0.5
    exposed = 1 - _clip((abs(exposure - 0.45) - 0.15) / 0.3)
    stability = 0.7 if metrics.stability is None else metrics.stability
    cues.append(f"sharpness {sharp:.0f}" + (" (crisp)" if sharpness >= 1 else ""))
    cues.append(f"exposure {exposure:.0%}")
    cues.append("camera steadiness unknown" if metrics.stability is None else f"camera steadiness {metrics.stability:.0%}")
    rejection: tuple[Rejection, str] | None = None
    if exposure < config.dark_exposure or (metrics.dark or 0) > config.dark_fraction:
        rejection = ("dark", f"Too dark: exposure {exposure:.0%}, {metrics.dark or 0:.0%} crushed shadows")
    elif exposure > config.bright_exposure or (metrics.bright or 0) > config.clipped_fraction:
        rejection = ("overexposed", f"Overexposed: exposure {exposure:.0%}, {metrics.bright or 0:.0%} clipped")
    elif sharp < config.blur_sharpness:
        rejection = ("blurry", f"Blurry or featureless: sharpness {sharp:.0f} is below {config.blur_sharpness:.0f}")
    return 0.5 * sharpness + 0.3 * exposed + 0.2 * stability, cues, rejection


def _expression(text: str | None) -> tuple[float | None, list[str]]:
    if not text:
        return None, []
    found = sorted({m.group(0).lower() for m in EXPRESSION.finditer(text)})
    tone = sorted({m.group(0).lower() for m in TONE.finditer(text)})
    people = sorted({m.group(0).lower() for m in PEOPLE.finditer(text)})
    cues = []
    if found:
        cues.append(f"description mentions {', '.join(found)} (estimate)")
    if tone:
        cues.append(f"described mood: {', '.join(tone)} (estimate)")
    if people:
        cues.append(f"description names {', '.join(people)} (estimate)")
    return _clip(0.4 * len(found) + 0.3 * len(tone) + 0.2 * bool(people)), cues


def _window_db(windows, start: float, end: float | None) -> list[tuple[float, float]]:
    return [(w.t, w.rms_db) for w in windows if w.end_s is not None and start <= w.t < (math.inf if end is None else end)]


def _score(footage: Footage, scene: Scene, start: float, end: float | None, config: MomentsConfig) -> Candidate:
    manifest = footage.manifest
    metrics = scene_metrics(start, end, manifest.signals, manifest.audio, manifest.config.silence_db)
    quality, quality_cues, rejection = _quality(metrics, config)
    components: dict[str, float | None] = dict.fromkeys(COMPONENTS)
    cues: list[str] = []
    samples = [s for s in (manifest.signals.samples if manifest.signals else []) if s.motion is not None]
    inside = [s.motion for s in samples if end is not None and start <= s.t - 1 / manifest.signals.fps and s.t < end]
    if end is not None:
        action = float(np.percentile(inside, 75)) if inside else 0.0
        components["action"] = _clip(action / config.motion_full)
        cues.append(f"motion {action:.1f}" + (" — something moves" if components["action"] >= 0.3 else " — calm"))
    audio = manifest.audio
    if audio is not None and not audio.silent and metrics.audio_rms_db is not None and not metrics.silent:
        median = float(np.median([w.rms_db for w in audio.windows]))
        louder = metrics.audio_rms_db - median
        components["sound"] = _clip((louder + 6) / 12)
        cues.append(f"sound {metrics.audio_rms_db:.0f} dB, {louder:+.0f} dB against its clip")
    elif audio is not None and metrics.silent:
        cues.append("silent")
    moment = []
    if audio is not None and end is not None:
        levels = [db for _, db in _window_db(audio.windows, start - audio.window_s, end)]
        jumps = [b - a for a, b in itertools.pairwise(levels)]
        if jumps and max(jumps) > config.onset_db[0]:
            low, high = config.onset_db
            moment.append(_clip((max(jumps) - low) / (high - low)))
            cues.append(f"sound onset +{max(jumps):.0f} dB")
    if inside and samples:
        typical = float(np.median([s.motion for s in samples]))
        burst = max(inside) - typical
        if burst > 0.2 * config.motion_full:
            moment.append(_clip(burst / config.motion_full))
            cues.append(f"motion burst {max(inside):.1f} against {typical:.1f} typical")
    if moment or end is not None:
        components["moment"] = max(moment, default=0.0)
    components["expression"], expression_cues = _expression(scene.description)
    cues += expression_cues
    candidate = Candidate(
        id=f"{footage.media_id}@{start:.3f}",
        media_id=footage.media_id,
        name=footage.name,
        sha256=manifest.source.sha256,
        scene=scene.index,
        start_s=start,
        end_s=end,
        score=0.0,
        quality=_r(quality),
        interest=0.0,
        components=components,
        cues=quality_cues + cues,
        description=scene.description,
    )
    if end is not None and end - start < config.min_segment_s:
        rejection = ("too_short", f"Too short: {end - start:.2f} s is under {config.min_segment_s:g} s")
    if rejection:
        candidate.rejected, candidate.rejection = rejection
    return candidate


# Likeness, from the fingerprints


def _signature(footage: Footage, start: float, end: float | None) -> np.ndarray | None:
    """The segment's picture: the mean fingerprint of each third of it."""
    frames, prints = footage.fingerprints, footage.manifest.fingerprints
    if frames is None or prints is None or not len(frames):
        return None
    if end is None:
        return np.repeat(frames[:1].astype(np.float32), 3, axis=0)
    first = min(len(frames) - 1, max(0, math.ceil(start * prints.fps - 1e-6)))
    last = max(first + 1, min(len(frames), math.ceil(end * prints.fps - 1e-6)))
    thirds = np.array_split(frames[first:last].astype(np.float32), 3) if last - first >= 3 else [frames[first:last]] * 3
    return np.stack([part.astype(np.float32).mean(axis=0) for part in thirds])


def likeness(signatures: list[np.ndarray | None], scale: float) -> np.ndarray:
    """Pairwise similarity, 1 for the same picture down to 0 at a mean RGB difference of `scale`; 0 when unknown."""
    count = len(signatures)
    known = [i for i, s in enumerate(signatures) if s is not None]
    alike = np.zeros((count, count), dtype=np.float64)
    if known:
        flat = np.stack([signatures[i].reshape(-1) for i in known])
        for row, i in enumerate(known):
            difference = np.abs(flat - flat[row]).mean(axis=1)
            alike[i, known] = np.clip(1 - difference / scale, 0, 1)
    np.fill_diagonal(alike, 1.0)
    return alike


# The ranking


def ranking_key(footage: list[Footage], config: MomentsConfig) -> str:
    sources = sorted(
        (f.media_id, f.name, f.manifest_file, f.captured_at.isoformat() if f.captured_at else None) for f in footage
    )
    return _key("moments", SCORER_VERSION, config.model_dump(mode="json"), sources)


def rank(footage: list[Footage], config: MomentsConfig | None = None) -> Ranking:
    """Score every segment of the footage and pick a diverse selection; the same input gives the same ranking."""
    config = config or MomentsConfig()
    footage = sorted(footage, key=lambda f: (f.manifest.source.sha256, f.media_id))
    unavailable = sorted({f"{f.name}: no fingerprints (re-run its analysis)" for f in footage if f.fingerprints is None})
    candidates: list[Candidate] = []
    signatures: list[np.ndarray | None] = []
    for item in footage:
        for scene in item.manifest.scenes:
            for start, end in segments(scene, config):
                candidates.append(_score(item, scene, start, end, config))
                signatures.append(_signature(item, start, end))
    alike = likeness(signatures, config.similarity_scale)
    _reject_still_copies(candidates, signatures, {f.media_id: f for f in footage})
    weights = config.weights
    for index, candidate in enumerate(candidates):
        others = np.delete(alike[index], index)
        if signatures[index] is not None and len(others):
            candidate.components["distinct"] = _clip(1 - float(others.mean()))
            candidate.cues.append(f"distinct {candidate.components['distinct']:.0%} from the rest of the footage")
        present = {name: value for name, value in candidate.components.items() if value is not None}
        total = sum(weights[name] for name in present)
        candidate.interest = _r(sum(weights[name] * value for name, value in present.items()) / total if total else 0.0)
        candidate.components = {name: _r(value) for name, value in candidate.components.items()}
        candidate.score = _r(config.quality_weight * candidate.quality + (1 - config.quality_weight) * candidate.interest)
    order = _select(candidates, alike, config)
    for position, index in enumerate(order, 1):
        candidates[index].rank = position
    return Ranking(
        key=ranking_key(footage, config),
        config=config,
        sources={f.media_id: f.manifest_file for f in footage},
        candidates=[candidates[i] for i in order],
        unavailable=unavailable,
    )


def _burst_similarity(a: Footage, b: Footage, left: np.ndarray, right: np.ndarray) -> float | None:
    """How alike two stills of one burst are: tiny upright RGB pictures, correlated so that exposure does not count,
    at the best of the small shifts a hand makes. None when they are not repeats of each other."""
    av, bv = a.manifest.probe.video, b.manifest.probe.video
    if not all((av.width, av.height, bv.width, bv.height)):
        return None
    if abs(math.log((av.width * bv.height) / (av.height * bv.width))) > 0.08:
        return None
    # Without time evidence, accept only a much closer, unshifted match (e.g. another JPEG encode).
    if a.captured_at is None or b.captured_at is None:
        error = float(np.abs(left - right).mean())
        return 1 - error / 255 if error <= 3 else None
    if abs((a.captured_at - b.captured_at).total_seconds()) > BURST_S:
        return None
    height, width = left.shape[:2]
    centre = left[1:-1, 1:-1]
    if float(centre.std(axis=(0, 1)).mean()) < 12:  # no reliable spatial evidence
        return None
    shifted = [right[y : y + height - 2, x : x + width - 2] for y, x in itertools.product(range(3), repeat=2)]
    alike = max((float(np.corrcoef(centre.ravel(), view.ravel())[0, 1]) for view in shifted if view.std() > 0), default=0.0)
    return alike if alike >= BURST_ALIKE else None


def _reject_still_copies(candidates: list[Candidate], signatures: list[np.ndarray | None], footage: dict[str, Footage]) -> None:
    """Filter every usable still, including never-selected fallbacks. Compare to the best retained representatives."""
    stills = sorted(
        (i for i, c in enumerate(candidates) if c.end_s is None and c.rejected is None),
        key=lambda i: (-candidates[i].quality, candidates[i].name.casefold(), candidates[i].name, candidates[i].media_id),
    )
    kept: list[int] = []
    exact: dict[str, int] = {}
    for i in stills:
        candidate = candidates[i]
        if (j := exact.get(candidate.sha256)) is not None:
            _duplicate(candidate, candidates[j], 1.0)
            continue
        for j in kept:
            left, right = signatures[i], signatures[j]
            if left is None or right is None:
                continue
            alike = _burst_similarity(footage[candidate.media_id], footage[candidates[j].media_id], left[0], right[0])
            if alike is not None:
                exact[candidate.sha256] = j
                _duplicate(candidate, candidates[j], alike)
                break
        else:
            exact[candidate.sha256] = i
            kept.append(i)


def _select(candidates: list[Candidate], alike: np.ndarray, config: MomentsConfig) -> list[int]:
    """Greedy: the best segment after penalties for likeness to, and sharing a file with, what is already picked; a
    near-copy of a picked segment is rejected as a duplicate. Returns every index: picked first, then by score."""

    def tie(i: int) -> tuple:
        return (-candidates[i].score, candidates[i].sha256, candidates[i].media_id, candidates[i].start_s)

    pool = sorted((i for i, c in enumerate(candidates) if c.rejected is None), key=tie)
    chosen: list[int] = []

    def video_twin(i: int) -> int | None:
        if candidates[i].end_s is None:
            return None  # stills have already gone through the stricter burst gate
        return max((j for j in chosen if candidates[j].end_s is not None), key=lambda j: alike[i, j], default=None)

    while pool and len(chosen) < config.max_selected:

        def adjusted(i: int) -> float:
            closest = max((alike[i, j] for j in chosen), default=0.0)
            same = sum(candidates[j].sha256 == candidates[i].sha256 for j in chosen)
            return candidates[i].score - config.similarity_penalty * _clip((closest - 0.5) / 0.5) - config.source_penalty * same

        # Diversity changes the order, not whether an otherwise usable shot clears the score floor.
        eligible = (i for i in pool if candidates[i].score >= config.min_score)
        best = max(eligible, key=adjusted, default=None)  # the first of equals in `pool`'s order: deterministic
        if best is None:
            break
        pool.remove(best)
        twin = video_twin(best)
        if twin is not None and alike[best, twin] >= config.duplicate_similarity:
            _duplicate(candidates[best], candidates[twin], alike[best, twin])
            continue
        candidates[best].selected = True
        chosen.append(best)
    for i in pool:
        twin = video_twin(i)
        if twin is not None and alike[i, twin] >= config.duplicate_similarity:
            _duplicate(candidates[i], candidates[twin], alike[i, twin])
    rest = sorted(
        (i for i in range(len(candidates)) if i not in chosen), key=lambda i: (candidates[i].rejected is not None, *tie(i))
    )
    return chosen + rest


def _duplicate(candidate: Candidate, twin: Candidate, similarity: float) -> None:
    candidate.rejected, candidate.duplicate_of = "duplicate", twin.id
    where = f"{twin.name} {twin.start_s:.1f} s"
    candidate.rejection = f"Near-copy ({similarity:.0%} alike) of the segment at {where}"


# Comparison against a reference


class Annotation(Data):
    """An owner's range of one source's time: a highlight to select, or footage that must not be selected. Ranges
    sharing a `group` are one moment (the same shot in two files, one long repetitive take)."""

    media_id: str
    start_s: float = Field(ge=0)
    end_s: float | None = None  # None: a still
    label: Literal["highlight", "unusable"] = "highlight"
    group: str | None = Field(default=None, max_length=80)
    note: str = Field(default="", max_length=500)


class Reference(Data):
    annotations: list[Annotation] = Field(default_factory=list, max_length=2000)
    author: str = Field(default="owner", max_length=80)  # who annotated: the owner, or a labeled fixture's generator
    revision: int = Field(default=0, ge=0)  # saves so far; an edit names the revision it was made from


class Pick(Data):
    media_id: str
    start_s: float
    end_s: float | None


class Finding(Data):
    kind: Literal["missed", "duplicate", "unusable", "unmatched"]
    media_id: str
    start_s: float
    end_s: float | None
    detail: str


class Agreement(Data):
    """How a selection measures up to a reference, in the dimensions fixed before tuning."""

    selected: int
    highlights: int  # highlight groups in the reference
    hits: int
    coverage: float | None
    precision: float | None
    duplicates: int
    unusable: int
    findings: list[Finding]


def _span(start: float, end: float | None) -> tuple[float, float]:
    return start, start + STILL_S if end is None else end


def _overlap(a: tuple[float, float], b: tuple[float, float]) -> float:
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def _union(spans: list[tuple[float, float]], within: tuple[float, float]) -> float:
    covered, cursor = 0.0, within[0]
    for start, end in sorted(spans):
        start, end = max(start, cursor), min(end, within[1])
        if end > start:
            covered, cursor = covered + end - start, end
    return covered


def _length(span: tuple[float, float]) -> float:
    return span[1] - span[0]


def compare(picks: list[Pick], reference: Reference) -> Agreement:
    """A highlight group is hit by a pick overlapping one of its ranges by at least min(1 s, half that range); a pick
    is on a highlight when it overlaps one by min(1 s, half the pick), and unusable when half of it is in an unusable
    range. Picks after the first on one group are duplicates."""
    groups: dict[str, list[Annotation]] = {}
    for number, annotation in enumerate(a for a in reference.annotations if a.label == "highlight"):
        groups.setdefault(annotation.group or f"#{number + 1}", []).append(annotation)
    unusable = [a for a in reference.annotations if a.label == "unusable"]

    def shared(pick: Pick, annotation: Annotation) -> float:
        same = annotation.media_id == pick.media_id
        return _overlap(_span(pick.start_s, pick.end_s), _span(annotation.start_s, annotation.end_s)) if same else 0.0

    findings: list[Finding] = []
    hits: dict[str, int] = {}
    on_highlight = duplicates = bad = 0
    for pick in picks:
        length = _length(_span(pick.start_s, pick.end_s))
        matched = [
            name
            for name, members in groups.items()
            if any(shared(pick, m) >= min(1.0, 0.5 * _length(_span(m.start_s, m.end_s))) for m in members)
        ]
        on_highlight += any(shared(pick, m) >= min(1.0, 0.5 * length) for members in groups.values() for m in members)
        for name in matched:
            hits[name] = hits.get(name, 0) + 1
            if hits[name] > 1:
                duplicates += 1
                findings.append(Finding(kind="duplicate", detail=f"another pick of highlight {name}", **pick.model_dump()))
        if any(shared(pick, a) >= 0.5 * length for a in unusable):
            bad += 1
            findings.append(Finding(kind="unusable", detail="inside a range marked unusable", **pick.model_dump()))
        elif not matched:
            findings.append(Finding(kind="unmatched", detail="selected, on no highlight", **pick.model_dump()))
    coverage = []
    for name, members in groups.items():
        spans = [(m, _span(m.start_s, m.end_s)) for m in members]
        coverage.append(
            max(
                _union([_span(p.start_s, p.end_s) for p in picks if p.media_id == m.media_id], span) / _length(span)
                for m, span in spans
            )
        )
        if name not in hits:
            first = members[0]
            detail = f"highlight {name} not selected"
            findings.append(
                Finding(kind="missed", media_id=first.media_id, start_s=first.start_s, end_s=first.end_s, detail=detail)
            )
    return Agreement(
        selected=len(picks),
        highlights=len(groups),
        hits=len(hits),
        coverage=_r(sum(coverage) / len(coverage)) if coverage else None,
        precision=_r(on_highlight / len(picks)) if picks else None,
        duplicates=duplicates,
        unusable=bad,
        findings=findings,
    )


def baseline(footage: list[Footage], count: int, segment_s: float) -> list[Pick]:
    """The cue-free selection: `count` segments of `segment_s`, evenly spaced over all footage end to end."""
    spans = []
    for item in footage:
        duration = item.manifest.probe.duration_s
        if item.manifest.probe.kind == "image" or not duration:
            spans.append((item.media_id, None, STILL_S))
        else:
            spans.append((item.media_id, duration, duration))
    total = sum(length for _, _, length in spans)
    picks: list[Pick] = []
    for i in range(count if total else 0):
        at = (i + 0.5) * total / count
        for media_id, duration, length in spans:
            if at < length or (media_id, duration, length) == spans[-1]:
                if duration is None:
                    picks.append(Pick(media_id=media_id, start_s=0.0, end_s=None))
                else:
                    start = min(max(0.0, at - segment_s / 2), max(0.0, duration - segment_s))
                    picks.append(Pick(media_id=media_id, start_s=_r(start), end_s=_r(min(duration, start + segment_s))))
                break
            at -= length
    return picks
