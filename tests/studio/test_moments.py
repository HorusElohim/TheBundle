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

"""Best moments through the shipped site: labeled footage made here with FFmpeg (nothing external), imported through
Montage, analysed by the real stages, ranked, and compared with a reference whose highlights, near-copies and unusable
shots were planted when the footage was made. That reference stands in for the owner's hand-made one."""

import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from starlette.requests import Request
from starlette.responses import Response
from test_analysis import KEY, LINK, MODEL, FakeComfy, analysed, imported, studio
from test_montage import ffmpeg

from bundle.studio.analysis import (
    AnalysisConfig,
    Fingerprints,
    Manifest,
    PictureSeconds,
    Probe,
    Sample,
    Scene,
    Signals,
    SourceRef,
    VideoStream,
)
from bundle.studio.moments import Annotation, Footage, MomentsConfig, Pick, Reference, compare, rank
from bundle.studio.montage import MontageStore, StaleReference

RUN = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
SIZE = "640x360"
# What the stand-in model says of each file's keyframes; only `smile.mp4` names an expression.
DESCRIPTIONS = {
    "party.mp4": "A small picture slides across colour bars in a studio.",
    "party-copy.mp4": "A small picture slides across colour bars in a studio.",
    "calm.mp4": "A still test card with circles and gradients; the light is even.",
    "smile.mp4": "A woman smiling and laughing at the camera; the mood is joyful.",
    "filler.mp4": "Grey cells flicker on a dark background.",
}


def _make(target: Path, *args: str) -> None:
    subprocess.run([*RUN, *args, str(target)], check=True)


def moment_fixtures(folder: Path) -> tuple[dict[str, bytes], list[dict]]:
    """Five files and the reference planted in them, as (file name, start, end, label, group):

    - `party.mp4`, 12 s: an action highlight with a cheer at 2-3 s (0-4 s), then a blurred shot (4-8 s) and a dark
      one (8-12 s), both unusable;
    - `party-copy.mp4`: the same first 4 s, encoded again, the same moment as the party highlight;
    - `calm.mp4`, 12 s: one still, sharp take with sensor noise and no sound: a low-motion highlight, repetitive;
    - `smile.mp4`, 5 s: another still shot, which the model describes as a smiling woman: a low-motion highlight;
    - `filler.mp4`, 6 s: usable, moving cells nobody marked.
    """
    folder.mkdir(parents=True, exist_ok=True)
    party, still = folder / "party.mp4", folder / "calm.png"
    action = f"smptehdbars=s={SIZE}:r=30[bg];testsrc=s=160x120:r=30[box];[bg][box]overlay=x='40+100*t':y=120:shortest=1"
    shots = [
        f"{action},trim=0:4,setpts=PTS-STARTPTS[s0]",
        f"mandelbrot=s={SIZE}:r=30,gblur=sigma=14,trim=0:4,setpts=PTS-STARTPTS[s1]",
        f"testsrc2=s={SIZE}:r=30,lutyuv=y=val*0.12,trim=0:4,setpts=PTS-STARTPTS[s2]",
    ]
    cheer = "sine=f=330:r=48000,volume='if(between(t,2,3),1,0.04)':eval=frame,atrim=0:12[a]"
    graph = ";".join([*shots, "[s0][s1][s2]concat=n=3:v=1:a=0,format=yuv420p[v]", cheer])
    _make(
        party, "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac"
    )
    _make(folder / "party-copy.mp4", "-i", str(party), "-t", "4", "-c:v", "libx264", "-crf", "30", "-c:a", "aac")
    _make(still, "-f", "lavfi", "-i", f"testsrc2=s={SIZE}", "-frames:v", "1")
    noisy = ["-vf", "noise=alls=3:allf=t,format=yuv420p", "-c:v", "libx264", "-preset", "veryfast"]
    _make(folder / "calm.mp4", "-loop", "1", "-framerate", "30", "-i", str(still), "-t", "12", *noisy)
    face = folder / "smile.png"
    _make(face, "-f", "lavfi", "-i", f"mandelbrot=s={SIZE}", "-frames:v", "1")
    tone = ["-f", "lavfi", "-i", "sine=f=220:r=48000,volume=0.2", "-t", "5", "-c:a", "aac"]
    _make(folder / "smile.mp4", "-loop", "1", "-framerate", "30", "-i", str(face), *tone, *noisy)
    cells = f"life=s={SIZE}:r=30:ratio=0.1:death_color=#505868:life_color=#e8e0c0"
    _make(folder / "filler.mp4", "-f", "lavfi", "-i", cells, "-t", "6", "-pix_fmt", "yuv420p", "-c:v", "libx264")
    names = ["party.mp4", "party-copy.mp4", "calm.mp4", "smile.mp4", "filler.mp4"]
    planted = [
        ("party.mp4", 0.0, 4.0, "highlight", "action"),
        ("party-copy.mp4", 0.0, 4.0, "highlight", "action"),
        ("party.mp4", 4.0, 8.0, "unusable", None),
        ("party.mp4", 8.0, 12.0, "unusable", None),
        ("calm.mp4", 0.0, 12.0, "highlight", "calm"),
        ("smile.mp4", 0.0, 5.0, "highlight", "smile"),
    ]
    return {name: (folder / name).read_bytes() for name in names}, planted


def planted_reference(planted: list[tuple], ids: dict[str, str]) -> dict:
    """The planted labels as the owner's reference request: ranges of the project's media ids."""
    annotations = [
        {"media_id": ids[name], "start_s": start, "end_s": end, "label": label, "group": group}
        for name, start, end, label, group in planted
    ]
    return {"annotations": annotations, "author": "labeled fixture (proxy for the owner)"}


class DescribingComfy(FakeComfy):
    """The stand-in model, describing each keyframe by the file it was taken from."""

    def __init__(self, output: Path, files: dict[str, bytes]) -> None:
        super().__init__(output, [MODEL])
        self.by_digest = {hashlib.sha256(data).hexdigest()[:16]: DESCRIPTIONS[name] for name, data in files.items()}

    async def _prompt(self, request: Request) -> Response:
        answer = await super()._prompt(request)
        image = self.prompts[-1]["keyframe"]["inputs"]["image"].rsplit("/", 1)[-1]  # named after the source's digest
        self.history[json.loads(answer.body)["prompt_id"]]["outputs"]["words"]["text"] = [self.by_digest[image[:16]]]
        return answer


def by_name(candidates: list[dict]) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {}
    for candidate in candidates:
        found.setdefault(candidate["name"], []).append(candidate)
    return found


@ffmpeg
def test_moments_reject_unusable_and_repeated_footage_keep_still_highlights_and_beat_the_baseline(tmp_path, receiver):
    files, planted = moment_fixtures(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = DescribingComfy(tmp_path / "comfy-output", files)
    rankings = tmp_path / "studio" / "montage" / "moments"
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            # The reference is read and edited apart from any ranking, even while the analyses still run; an edit
            # from a copy that is not the saved revision (an unloaded page's mark) is refused and drops nothing.
            reference_url = f"/api/montage/projects/{project_id}/reference"
            running = app.post(f"/api/montage/projects/{project_id}/analyze").json()["media"]
            unloaded = app.get(reference_url).json()
            first_id = running[0]["id"]
            marked = app.put(
                reference_url, json={"annotations": [{"media_id": first_id, "start_s": 0, "end_s": 2}], "revision": 0}
            ).json()
            blind = app.put(reference_url, json={"annotations": [{"media_id": first_id, "start_s": 4, "end_s": 6}]})
            kept = app.get(reference_url).json()
            ranked_early = list(rankings.rglob("ranking-*.json"))
            view = analysed(app, project_id)
            assert all(item["analysis"]["state"] == "succeeded" for item in view["media"]), view
            ids = {item["name"]: item["id"] for item in view["media"]}
            url = f"/api/montage/projects/{project_id}/moments"
            first = app.get(url).json()
            written = {path.name: path.read_bytes() for path in rankings.rglob("ranking-*.json")}
            again = app.get(url).json()
            refused = app.put(
                f"/api/montage/projects/{project_id}/reference",
                json={"annotations": [{"media_id": "elsewhere", "start_s": 0, "end_s": 1}]},
            )
            saved = app.put(reference_url, json={**planted_reference(planted, ids), "revision": kept["revision"]}).json()
            compared = app.get(url).json()
        with studio(tmp_path, comfy.port, receiver) as app:  # a restart reads the same ranking back
            receiver.restart()
            restarted = app.get(url).json()
    finally:
        comfy.stop()

    ranking = first["ranking"]
    candidates = ranking["candidates"]
    selected = [c for c in candidates if c["selected"]]
    names = by_name(candidates)
    # Deterministic and persisted: the same ranking on every read, after a restart, with or without a reference.
    assert again["ranking"] == ranking and restarted["ranking"] == ranking and compared["ranking"] == ranking
    assert len(written) == 1 and {p.name: p.read_bytes() for p in rankings.rglob("ranking-*.json")} == written
    assert ranking["scorer"] == "moments-3" and ranking["time_basis"] == "source seconds"
    assert set(ranking["sources"]) == set(ids.values()) and first["skipped"] == []
    for candidate in candidates:  # stable references and explainable scores
        assert candidate["sha256"] == hashlib.sha256(files[candidate["name"]]).hexdigest()
        assert candidate["id"] == f"{candidate['media_id']}@{candidate['start_s']:.3f}"
        assert set(candidate["components"]) == {"action", "sound", "expression", "moment", "distinct"} and candidate["cues"]
    assert [c["rank"] for c in candidates] == list(range(1, len(candidates) + 1))
    # Segments, not files: the 12 s takes are cut into three; each party shot is its own.
    assert [(c["start_s"], c["end_s"]) for c in sorted(names["calm.mp4"], key=lambda c: c["start_s"])] == [
        (0.0, 4.0),
        (4.0, 8.0),
        (8.0, 12.0),
    ]
    party = {round(c["start_s"]): c for c in names["party.mp4"]}
    # Quality: the blurred and the dark shots are rejected, with the measurement that rejected them.
    assert party[4]["rejected"] == "blurry" and "sharpness" in party[4]["rejection"] and not party[4]["selected"]
    assert party[8]["rejected"] == "dark" and "exposure" in party[8]["rejection"] and not party[8]["selected"]
    # The highlight is chosen for its action and its cheer, and its copy in another file is a duplicate of it.
    highlight = party[0] if party[0]["selected"] else names["party-copy.mp4"][0]
    copy = names["party-copy.mp4"][0] if highlight is party[0] else party[0]
    assert highlight["selected"] and highlight["components"]["action"] > 0.3 and highlight["components"]["moment"] > 0.5
    assert any(cue.startswith("sound onset") for cue in highlight["cues"])
    assert copy["rejected"] == "duplicate" and copy["duplicate_of"] == highlight["id"]
    # Repetition: one segment of the long still take is kept, the others are near-copies of it.
    calm = names["calm.mp4"]
    assert sum(c["selected"] for c in calm) == 1 and sum(c["rejected"] == "duplicate" for c in calm) == 2
    # Low motion is not uninteresting: both still highlights are selected, with calm action.
    smile = names["smile.mp4"][0]
    assert smile["selected"] and smile["components"]["action"] < 0.1
    assert smile["components"]["expression"] > 0.5 and any("smiling" in cue and "estimate" in cue for cue in smile["cues"])
    assert next(c for c in calm if c["selected"])["components"]["action"] < 0.1
    # Diversity: the selection spans every file that has a usable, distinct moment.
    assert {c["name"] for c in selected} >= {"calm.mp4", "smile.mp4", highlight["name"]}
    assert len({c["sha256"] for c in selected}) == len(selected) or len(selected) > 4
    assert any(item["analysis"]["state"] in {"queued", "submitted", "running"} for item in running), running
    assert unloaded == {"annotations": [], "author": "owner", "revision": 0} and ranked_early == []
    assert marked["revision"] == 1 and [a["start_s"] for a in marked["annotations"]] == [0]
    assert blind.status_code == 409 and "revision 0" in blind.json()["detail"] and kept == marked
    assert saved["revision"] == 2 and compared["reference"] == saved
    # The reference is checked, kept apart, and compared: the ranked selection hits every planted highlight with no
    # duplicate or unusable pick; the cue-free baseline does worse.
    assert refused.status_code == 422 and "elsewhere" in refused.json()["detail"]
    assert compared["reference"]["author"].startswith("labeled fixture")
    auto, even = compared["comparison"]["auto"], compared["comparison"]["baseline"]
    assert auto["selected"] == len(selected) == even["selected"]
    assert (auto["highlights"], auto["hits"], auto["duplicates"], auto["unusable"]) == (3, 3, 0, 0), auto
    assert even["hits"] < 3 or even["duplicates"] > 0 or even["unusable"] > 0, even
    assert (auto["hits"], -auto["duplicates"], -auto["unusable"]) > (even["hits"], -even["duplicates"], -even["unusable"])
    # Originals: never changed.
    for name, data in files.items():
        assert (receiver.output / KEY / name).read_bytes() == data


@ffmpeg
def test_moments_keep_distinct_quiet_highlights_after_other_picks_from_the_same_file(tmp_path, receiver):
    # Fix the editorial reference before the first ranking. This synthetic reel mixes a busy establishing shot,
    # two quiet inserts, a dark tail and a portrait cutaway after a blurred lead-in. No semantic model is needed.
    planted = [
        ("landscape.mp4", 0, 4, "highlight", "action"),
        ("landscape.mp4", 4, 8, "highlight", "quiet-insert-1"),
        ("landscape.mp4", 8, 12, "highlight", "quiet-insert-2"),
        ("landscape.mp4", 12, 16, "unusable", None),
        ("portrait.mp4", 0, 4, "unusable", None),
        ("portrait.mp4", 4, 8, "highlight", "portrait-cutaway"),
    ]
    landscape, portrait = tmp_path / "landscape.mp4", tmp_path / "portrait.mp4"
    _make(
        landscape,
        "-filter_complex_threads",
        "1",
        "-filter_complex",
        "testsrc2=s=640x360:r=24:d=4[a];"
        "mandelbrot=s=640x360:r=24,trim=end_frame=1,tpad=stop_mode=clone:stop=95[b];"
        "testsrc=s=640x360:r=24,trim=end_frame=1,format=yuv420p,tpad=stop_mode=clone:stop=95[c];"
        "color=c=black:s=640x360:r=24:d=4[d];[a][b][c][d]concat=n=4:v=1:a=0[v];"
        "sine=f=330:r=48000,volume='if(between(t,1,2),1,0)':eval=frame,atrim=0:16[s]",
        "-map",
        "[v]",
        "-map",
        "[s]",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-c:a",
        "aac",
    )
    _make(
        portrait,
        "-filter_complex_threads",
        "1",
        "-filter_complex",
        "color=c=gray:s=360x640:r=24:d=4[a];smptehdbars=s=360x640:r=24:d=4[b];[a][b]concat=n=2:v=1:a=0",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
    )
    files = {path.name: path.read_bytes() for path in (landscape, portrait)}
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            url = f"/api/montage/projects/{project_id}"
            view = analysed(app, project_id)
            assert all(item["analysis"]["state"] == "succeeded" for item in view["media"]), view
            ids = {item["name"]: item["id"] for item in view["media"]}
            saved = app.put(f"{url}/reference", json=planted_reference(planted, ids))
            assert saved.status_code == 200, saved.text
            result = app.get(f"{url}/moments").json()
    finally:
        comfy.stop()
    assert result["reference"] == saved.json() and result["skipped"] == []
    auto, even = (result["comparison"][key] for key in ("auto", "baseline"))
    assert (auto["selected"], auto["hits"], auto["highlights"], auto["duplicates"], auto["unusable"]) == (4, 4, 4, 0, 0), auto
    assert auto["precision"] == 1 and auto["coverage"] == pytest.approx(1, abs=0.01)
    assert auto["selected"] == even["selected"] and auto["coverage"] > even["coverage"]


def footage(media_id: str, scenes: list[tuple[float, float, int, float]]) -> Footage:
    """A source analysed as `scenes` of (start, end, picture, motion), each picture a distinct pattern; its manifest
    names it as another project first published it, as a manifest shared by content does."""
    duration = scenes[-1][1]
    samples = [
        Sample(t=i / 4, luma=120, dark=0, bright=0, sharpness=900, motion=next(m for s, e, _, m in scenes if s <= i / 4 < e))
        for i in range(int(duration * 4))
    ]
    rng = np.random.default_rng(7)
    patterns = {picture: rng.integers(0, 255, (9, 16, 3), dtype=np.uint8) for _, _, picture, _ in scenes}
    frames = np.stack([patterns[next(p for s, e, p, _ in scenes if s <= i / 2 < e)] for i in range(int(duration * 2))])
    manifest = Manifest(
        source=SourceRef(sha256=hashlib.sha256(media_id.encode()).hexdigest(), bytes=1, name="as-first-analysed.bin"),
        tools={},
        config=AnalysisConfig(),
        probe=Probe(
            kind="video",
            duration_s=duration,
            video=VideoStream(width=640, height=360, bounds=PictureSeconds(start=0, end=duration)),
        ),
        scenes=[Scene(index=i, start_s=s, end_s=e) for i, (s, e, _, _) in enumerate(scenes)],
        signals=Signals(width=320, height=180, fps=4, samples=samples),
        fingerprints=Fingerprints(file="prints.npy", fps=2, count=len(frames)),
    )
    return Footage(media_id, f"{media_id}.mp4", manifest, f"manifest-{media_id}.json", frames)


def test_selection_spreads_over_sources_and_is_the_same_for_the_same_input():
    busy = footage("busy", [(0, 4, 1, 15.0), (4, 8, 2, 14.0), (8, 12, 3, 13.0)])  # three distinct, lively shots
    other = footage("other", [(0, 4, 4, 12.0)])  # one shot, a little less lively
    config = MomentsConfig(max_selected=2)
    ranking = rank([busy, other], config)
    picked = [(c.name, c.start_s) for c in ranking.candidates if c.selected]
    assert [name for name, _ in picked] == ["busy.mp4", "other.mp4"]
    passed_over = max((c for c in ranking.candidates if c.name == "busy.mp4" and not c.selected), key=lambda c: c.score)
    assert passed_over.score > next(c for c in ranking.candidates if c.name == "other.mp4").score  # diversity won
    again = rank([other, busy], config)  # the same footage, listed the other way round
    assert again.model_dump_json() == ranking.model_dump_json() and again.key == ranking.key
    assert rank([busy, other], MomentsConfig(max_selected=3)).key != ranking.key  # the key covers the configuration


def test_the_same_bytes_imported_twice_rank_as_two_sources_with_unique_ids_one_the_copy_of_the_other():
    take = footage("take", [(0, 4, 1, 15.0), (4, 8, 2, 14.0)])  # two lively, distinct shots
    again = replace(take, media_id="take-again", name="take-again.mp4")  # the same manifest: byte-identical
    ranking = rank([take, again])
    ids = [c.id for c in ranking.candidates]
    assert len(set(ids)) == len(ids) == 4
    by_id = {c.id: c for c in ranking.candidates}
    copies = [c for c in ranking.candidates if c.rejected == "duplicate"]
    assert len(copies) == 2 and all(c.media_id == "take-again" for c in copies)
    for copy in copies:  # each copy points at the other import's segment of the same range
        twin = by_id[copy.duplicate_of]
        assert twin.selected and twin.media_id == "take" and twin.start_s == copy.start_s
    assert rank([again, take]).model_dump_json() == ranking.model_dump_json()


def test_a_saved_reference_is_never_at_revision_0_so_a_write_naming_no_revision_cannot_replace_it(tmp_path):
    store = MontageStore(tmp_path / "montage.db")
    project, _ = store.open("collection", "Footage")
    kept = Reference(annotations=[Annotation(media_id="m", start_s=0, end_s=2)], author="owner")
    store._db.execute(  # a record saved before revisions were counted
        "INSERT INTO reference_selections (project_id, record) VALUES (?, ?)",
        (project.id, kept.model_dump_json(exclude={"revision"})),
    )
    assert store.reference(project.id).revision == 1
    with pytest.raises(StaleReference):
        store.set_reference(project.id, Reference(annotations=[]))
    assert store.reference(project.id).annotations == kept.annotations
    assert store.set_reference(project.id, Reference(annotations=[], revision=1)).revision == 2


def test_comparison_counts_hits_coverage_duplicates_and_unusable_picks():
    reference = Reference(
        annotations=[
            Annotation(media_id="a", start_s=0, end_s=4, group="g"),
            Annotation(media_id="b", start_s=10, end_s=14, group="g"),  # the same moment in another file
            Annotation(media_id="a", start_s=20, end_s=30),
            Annotation(media_id="a", start_s=40, end_s=50, label="unusable"),
            Annotation(media_id="c", start_s=0, end_s=None),  # a still
        ]
    )
    picks = [
        Pick(media_id="a", start_s=1, end_s=5),  # 3 s on the group's first range: a hit
        Pick(media_id="b", start_s=11, end_s=13),  # the same group again: a duplicate
        Pick(media_id="a", start_s=29.5, end_s=33.5),  # 0.5 s on a 10 s highlight: not a hit, not on a highlight
        Pick(media_id="a", start_s=41, end_s=45),  # unusable
    ]
    found = compare(picks, reference)
    assert (found.selected, found.highlights, found.hits, found.duplicates, found.unusable) == (4, 3, 1, 1, 1)
    assert found.precision == 0.5  # the first two picks overlap a highlight by half their length or 1 s
    assert found.coverage == pytest.approx((0.75 + 0.05 + 0.0) / 3, abs=1e-4)  # g: 3 of a's 4 s; 0.5 of 10 s; the still
    kinds = sorted((f.kind, f.media_id, f.start_s) for f in found.findings)
    assert kinds == [
        ("duplicate", "b", 11),
        ("missed", "a", 20),
        ("missed", "c", 0),
        ("unmatched", "a", 29.5),
        ("unusable", "a", 41),
    ]
    assert compare([Pick(media_id="c", start_s=0, end_s=None)], reference).hits == 1


if __name__ == "__main__":  # pragma: no cover - make the fixture for a live run: python test_moments.py <folder>
    made, labels = moment_fixtures(Path(sys.argv[1]))
    print({name: len(data) for name, data in made.items()}, labels)
