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
"""Montage rendering through the shipped site: originals made here with FFmpeg are imported, analysed and directed
through Montage, then rendered by the render job with the real FFmpeg, on the CPU so every host runs the same path."""

import json
import subprocess
import time
from pathlib import Path

import numpy as np
from test_analysis import KEY, LINK, MODEL, FakeComfy, analysed, imported, studio
from test_director import _make, music, planned
from test_montage import ffmpeg, until

from bundle.studio.director import Target
from bundle.studio.render import PROFILES, Acceleration, Grade, Transition, plan_units, probe_acceleration


def _sources(folder: Path) -> dict[str, bytes]:
    """Two 4 s clips with their own sound (a 440 Hz tone) and a 6 s AAC soundtrack (a 660 Hz tone)."""
    folder.mkdir(parents=True, exist_ok=True)
    tone = ["-f", "lavfi", "-i", "sine=f=440:r=48000:d=4", "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-c:a", "aac"]
    _make(folder / "pattern.mp4", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=4", *tone)
    _make(folder / "fractal.mp4", "-f", "lavfi", "-i", "mandelbrot=s=320x180:r=30,trim=0:4", *tone)
    _make(folder / "score.m4a", "-f", "lavfi", "-i", "sine=f=660:r=48000:d=6", "-c:a", "aac")
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir())}


def _project(app, receiver, files: dict[str, bytes], duration_s: float) -> tuple[str, str]:
    """The fixtures' project, analysed and directed for `duration_s` at 1080x1920: its id and its API root."""
    project = imported(app, receiver, files)
    view = analysed(app, project)
    score = next(item["id"] for item in view["media"] if item["name"] == "score.m4a")
    url = f"/api/montage/projects/{project}"
    directed = app.post(f"{url}/timeline", json={"soundtrack": score, "target": {"duration_s": duration_s}})
    assert directed.status_code == 201, directed.text
    return project, url


def _finished(app, job_id: str, timeout_s: float = 120) -> dict:
    return until(
        lambda: app.get(f"/api/jobs/{job_id}").json(),
        lambda job: job["state"] in {"succeeded", "failed", "cancelled"},
        timeout_s,
    )


def _render_record(app, job: dict) -> dict:
    return app.get(f"/api/jobs/{job['id']}/assets/1").json()


def _probe(path: Path) -> dict:
    argv = ["ffprobe", "-v", "error", "-count_packets", "-show_streams", "-show_format", "-of", "json", str(path)]
    return json.loads(subprocess.check_output(argv))


def _tone_levels(path: Path, frequencies: tuple[float, ...]) -> list[float]:
    """The montage's sound at each frequency, relative to its loudest bin (0 to 1)."""
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "48000", "-f", "s16le", "-"],
        check=True,
        capture_output=True,
    ).stdout
    spectrum = np.abs(np.fft.rfft(np.frombuffer(pcm, dtype=np.int16).astype(float)))
    bins = np.fft.rfftfreq(len(pcm) // 2, 1 / 48000)
    return [float(spectrum[np.abs(bins - f) < 3].max() / spectrum.max()) for f in frequencies]


def _chroma_spread(path: Path, frame: int) -> int:
    """How far frame `frame`'s chroma strays from neutral grey (0: no colour at all)."""
    argv = ["ffmpeg", "-v", "error", "-i", str(path), "-vf", f"select='eq(n,{frame})',format=yuv420p", "-frames:v", "1"]
    raw = np.frombuffer(subprocess.run([*argv, "-f", "rawvideo", "-"], check=True, capture_output=True).stdout, np.uint8)
    chroma = raw[360 * 640 :].astype(int)
    return int(np.abs(chroma - 128).max())


def _leftovers(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*.part*"))


@ffmpeg
def test_a_saved_timeline_renders_a_graded_preview_with_its_sound_live_progress_and_provenance(tmp_path, receiver):
    files = _sources(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            _, url = _project(app, receiver, files, 2)
            timeline = app.get(f"{url}/timeline").json()["timeline"]
            grey = {"brightness": 0.0, "contrast": 1.0, "saturation": 0.0, "gamma": 1.0}
            dip = {"kind": "dip", "frames": 2}
            body = {"revision": 1, "profile": "preview", "acceleration": "cpu", "grade": grey, "transition": dip}
            with app.websocket_connect("/ws/jobs", headers={"origin": "http://testserver"}) as events:
                accepted = app.post(f"{url}/renders", json=body)
                assert accepted.status_code == 202, accepted.text
                job_id = accepted.json()["id"]
                seen = []
                while not seen or seen[-1]["state"] not in {"succeeded", "failed"}:
                    event = events.receive_json()
                    if event["id"] == job_id:
                        seen.append(event)
            record = app.get(f"/api/jobs/{job_id}").json()
            assert record["state"] == "succeeded", record
            assert app.post(f"{url}/renders", json=body).json()["id"] != job_id  # a finished render is not joined
            listed = app.get(f"{url}/renders").json()
            asset = app.get(f"/api/jobs/{job_id}/assets/0")
            ranged = app.get(f"/api/jobs/{job_id}/assets/0", headers={"Range": "bytes=0-31"})
            provenance = _render_record(app, record)
        assert [job["id"] for job in listed][1] == job_id and listed[1]["parameters"]["profile"] == "preview"
        measured = [
            event["progress"]["value"] for event in seen if event["progress"] and event["progress"]["value"] is not None
        ]
        assert any(value > 0 for value in measured)  # FFmpeg's own -progress: frames into the step
        fractions = [event["progress"]["fraction"] for event in seen if event["progress"]]
        labels = {event["progress"]["label"] for event in seen if event["progress"]}
        clips = len(timeline["video"])
        assert fractions == sorted(fractions) and fractions[-1] == 1.0
        assert {f"Clip {n} of {clips}" for n in range(1, clips + 1)} | {"Montage"} <= labels
        assert asset.status_code == 200 and asset.headers["content-type"] == "video/mp4" and ranged.status_code == 206
        preview = tmp_path / "preview.mp4"
        preview.write_bytes(asset.content)
        facts = _probe(preview)
        video, audio = facts["streams"]
        assert (video["codec_name"], video["width"], video["height"], int(video["nb_read_packets"])) == ("h264", 360, 640, 60)
        assert (audio["codec_name"], int(audio["sample_rate"]), audio["channels"]) == ("aac", 48000, 2)
        assert abs(float(facts["format"]["duration"]) - 2.0) < 0.05 and abs(float(audio["duration"]) - 2.0) < 0.05
        clip_tone, music = _tone_levels(preview, (440.0, 660.0))
        assert music == 1.0 and 0.03 < clip_tone < 0.5  # the clips' own sound 18 dB under the soundtrack, both heard
        assert provenance["output"]["frames"] == 60 and provenance["revision"] == 1
        assert provenance["timeline"] == timeline["provenance"]["key"]
        assert provenance["acceleration"]["encoder"] == "libx264" and provenance["requested_acceleration"] == "cpu"
        assert provenance["grade"] == grey and _chroma_spread(preview, 30) <= 2  # the grade took every colour out
        assert provenance["transition"] == {"kind": "dip", "frames": 2}
        assert provenance["units"] == {**provenance["units"], "total": clips, "reused": 0, "rendered": clips}
        assert set(provenance["sources"]) == {asset["id"] for asset in timeline["assets"]}
        assert sorted((p.name, p.read_bytes()) for p in receiver.output.rglob("*") if p.is_file()) == sorted(files.items())
        assert _leftovers(tmp_path / "studio" / "renders") == []
    finally:
        comfy.stop()


@ffmpeg
def test_cancel_kills_the_encode_and_a_rerun_reuses_every_verified_unit_but_a_damaged_one(tmp_path, receiver):
    files = _sources(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    renders = tmp_path / "studio" / "renders"
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            _, url = _project(app, receiver, files, 5)
            body = {"revision": 1, "profile": "final", "acceleration": "cpu"}
            job_id = app.post(f"{url}/renders", json=body).json()["id"]
            joined = app.post(f"{url}/renders", json=body).json()["id"]  # the same request while it runs: the same job
            running = until(
                lambda: (app.get(f"/api/jobs/{job_id}").json(), _leftovers(renders)),
                lambda seen: seen[0]["state"] != "running" or ((seen[0]["progress"] or {}).get("done", 0) >= 1 and seen[1]),
                60,
            )
            assert running[0]["state"] == "running" and running[1], running  # cancelled inside a unit's encode
            cancelled = app.post(f"/api/jobs/{job_id}/cancel").json()
            kept = sorted(renders.glob("units/*.mov"))
            leftovers = _leftovers(renders)
            assert app.get(f"/api/jobs/{job_id}/assets/0").status_code == 409
            kept[0].write_bytes(kept[0].read_bytes()[:-100])  # a damaged unit is never trusted
            rerun = app.post(f"/api/jobs/{job_id}/rerun").json()
            finished = _finished(app, rerun["id"])
            provenance = _render_record(app, finished)
            again = _render_record(app, _finished(app, app.post(f"/api/jobs/{rerun['id']}/rerun").json()["id"]))
        assert joined == job_id
        assert (cancelled["state"], cancelled["assets"]) == ("cancelled", [])
        assert kept and leftovers == []  # FFmpeg was stopped and its partial unit removed; finished units stay
        assert finished["state"] == "succeeded", finished
        units = provenance["units"]
        assert (units["reused"], units["rendered"]) == (len(kept) - 1, units["total"] - len(kept) + 1)
        assert again["units"] == {**units, "reused": units["total"], "rendered": 0}  # every unit verified and reused
        output = provenance["output"]
        assert (output["width"], output["height"], output["frames"], output["codec"]) == (1080, 1920, 150, "h264")
    finally:
        comfy.stop()


@ffmpeg
def test_a_render_interrupted_by_a_studio_restart_resumes_and_publishes_only_its_checked_montage(tmp_path, receiver):
    files = _sources(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    renders = tmp_path / "studio" / "renders"
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            _, url = _project(app, receiver, files, 5)
            job_id = app.post(f"{url}/renders", json={"revision": 1, "profile": "final", "acceleration": "cpu"}).json()["id"]
            until(lambda: app.get(f"/api/jobs/{job_id}").json(), lambda job: job["state"] == "running", 60)
            time.sleep(0.3)  # inside the first unit's encode
        stopped = sorted(path.name for path in renders.rglob("*") if path.is_file())
        assert not any(name.endswith(".mp4") for name in stopped) and _leftovers(renders) == []
        with studio(tmp_path, comfy.port, receiver) as app:
            receiver.restart()
            finished = _finished(app, job_id)
            provenance = _render_record(app, finished)
        assert finished["state"] == "succeeded", finished
        assert provenance["units"]["reused"] == sum(name.endswith(".json") for name in stopped)
        assert [asset["path"] for asset in finished["assets"]] == [f"{job_id}/montage-final.mp4", f"{job_id}/render.json"]
        assert _leftovers(renders) == []
    finally:
        comfy.stop()


def test_units_are_keyed_by_what_decides_their_frames():
    timeline = planned(music(120.0, 60.0, drop=20.0), Target(duration_s=12))
    cpu = Acceleration(ffmpeg="ffmpeg version test")
    base = plan_units(timeline, PROFILES["final"], Grade(), Transition(), cpu)
    again = plan_units(timeline, PROFILES["final"], Grade(), Transition(), cpu)
    graded = plan_units(timeline, PROFILES["final"], Grade(contrast=1.1), Transition(), cpu)
    preview = plan_units(timeline, PROFILES["preview"], Grade(), Transition(), cpu)
    nvenc = plan_units(timeline, PROFILES["final"], Grade(), Transition(), cpu.model_copy(update={"encoder": "h264_nvenc"}))
    dipped = plan_units(timeline, PROFILES["final"], Grade(), Transition(kind="dip", frames=3), cpu)
    keys = [unit.key for unit in base]
    assert keys == [unit.key for unit in again]
    same = {json.dumps(unit.spec, sort_keys=True) for unit in base}
    assert len(same) == len(set(keys)) < len(keys)  # a shot planned twice is one unit, rendered once
    for other in (graded, preview, nvenc):
        assert not set(keys) & {unit.key for unit in other}
    assert dipped[0].spec["fades"] == (0, 3) and dipped[-1].spec["fades"] == (3, 0)


@ffmpeg
def test_the_acceleration_probe_names_what_it_tried_and_always_has_an_encoder():
    import asyncio

    found = asyncio.run(probe_acceleration())
    assert found.ffmpeg.startswith("ffmpeg version") and found.encoder in {"libx264", "h264_nvenc"}
    assert set(found.checks) == {"h264_nvenc", "cuda"}
    assert (found.encoder == "h264_nvenc") == (found.checks["h264_nvenc"] == "encoded 8 frames")
