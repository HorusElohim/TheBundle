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

"""One-click production through the shipped site: a pasted link made into a finished montage by one job, with the
real FFmpeg; an alternative reuses the analyses; a restart resumes after the last checkpoint without a second job."""

import asyncio
import hashlib
import io
import sqlite3
import subprocess
from pathlib import Path
from threading import Event

import pytest
from test_analysis import KEY, LINK, MODEL, FakeComfy, studio
from test_montage import FakeReceiver, ffmpeg, ready, until
from test_render import _probe, _sources

from bundle.studio import exchange, montage, production, youtube
from bundle.studio.service import JobService

STAGES = list(production.STAGES)


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(production, "POLL_S", 0.05)


def _files(folder) -> dict[str, bytes]:
    """Two clips with sound, a 6 s music file, an unreadable video and, with pillow-heif, an iPhone-style HEIC still."""
    files = {**_sources(folder), "broken.mp4": b"not a video at all " * 64}  # fails its analysis: left out
    try:
        import pillow_heif
        from PIL import Image
    except ImportError:
        return files
    encoded = io.BytesIO()
    pillow_heif.from_pillow(Image.new("RGB", (180, 320), (30, 90, 200))).save(encoded, quality=90)
    return {**files, "IMG_0001.HEIC": encoded.getvalue()}


def _produce(app, **body) -> dict:
    answer = app.post("/api/montage/productions", json=body)
    assert answer.status_code == 202, answer.text
    return answer.json()


def _delivered(app, receiver, job_id: str, count: int) -> None:
    """The receiver verifies each file once the production asked for the import."""
    project = until(lambda: app.get(f"/api/jobs/{job_id}").json(), lambda job: job["parameters"].get("project"))
    project_id = project["parameters"]["project"]
    until(lambda: app.get(f"/api/montage/projects/{project_id}").json(), lambda view: view["import_requested_at"])
    until(
        lambda: app.get(f"/api/montage/projects/{project_id}").json(),
        lambda view: view["phase"] in ("download_requested", "downloading"),
    )
    for entry in range(count):
        receiver.complete(KEY, entry)


def _finished(app, job_id: str, timeout_s: float = 240) -> dict:
    return until(lambda: app.get(f"/api/jobs/{job_id}").json(), lambda job: job["state"] in {"succeeded", "failed"}, timeout_s)


def _jobs(app, provider: str) -> list[dict]:
    return [job for job in app.get("/api/jobs").json() if job["provider"] == provider]


@pytest.mark.parametrize("failure", ["missing-collection", "receiver-open", "inventory", "snapshot"])
def test_production_explains_why_an_import_cannot_resume(tmp_path, receiver, monkeypatch, failure):
    receiver.offer(KEY, {"clip.mp4": b"still waiting for the sender"}, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            ready(app)
            job = _produce(app, link=LINK, engine="conventional")
            receiver.reveal(KEY)
            project_url = f"/api/montage/projects/{job['parameters']['project']}"
            before = until(lambda: app.get(project_url).json(), lambda row: row["state"] == "download_requested")
            assert before["import_requested_at"]
        receiver.restart()
        assert len(receiver.collections()) == 1
        reopened = FakeReceiver(receiver.output.parent) if failure == "missing-collection" else receiver

        def reopen(root, output, share):
            if failure == "receiver-open":
                raise RuntimeError("receiver lease unavailable")
            return reopened

        def unreadable_inventory():
            raise RuntimeError("inventory temporarily unreadable")

        def unreadable_snapshot(handle):
            raise ValueError("retained collection could not be read")

        monkeypatch.setattr(exchange, "open_receiver", reopen)
        if failure == "inventory":
            monkeypatch.setattr(receiver, "collections", unreadable_inventory)
        elif failure == "snapshot":
            monkeypatch.setattr(receiver, "snapshot", unreadable_snapshot)
        with studio(tmp_path, comfy.port, reopened) as app:
            result = _finished(app, job["id"], timeout_s=3)
            view = app.get(project_url).json()
            status = app.get("/api/montage").json()
            assert view["import_requested_at"] == before["import_requested_at"]
            assert result["state"] == "failed", result
            if failure == "missing-collection":
                assert "paste its link again" in result["error"]
                assert status["available"] and view["state"] == "detached"
            else:
                assert "Check its status in Montage" in result["error"]
                assert not status["available"] and view["state"] == "unavailable"
                reason = "did not open" if failure == "receiver-open" else "could not read its retained collections"
                assert reason in status["reason"]
        with studio(tmp_path, comfy.port, reopened) as app:
            persisted = app.get(f"/api/jobs/{job['id']}").json()
            assert (persisted["state"], persisted["error"]) == ("failed", result["error"])
    finally:
        comfy.stop()


@ffmpeg
@pytest.mark.parametrize("import_requested", [False, True], ids=["before-import-intent", "during-transfer"])
def test_production_waits_for_reattachment_and_finishes_the_same_job(tmp_path, receiver, monkeypatch, import_requested):
    files = _sources(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    allow_attach = Event()
    attach_entered = Event()
    collections = receiver.collections

    def starting_collections():
        attach_entered.set()
        assert allow_attach.wait(timeout=10), "test did not release receiver startup"
        return collections()

    async def hold_before_import(*args):
        await asyncio.Future()  # Studio shutdown cancels this simulated crash window.

    try:
        with monkeypatch.context() as first_boot:
            if not import_requested:
                first_boot.setattr(production.Productions, "_import", hold_before_import)
            with studio(tmp_path, comfy.port, receiver) as app:
                ready(app)
                job = _produce(app, link=LINK, engine="conventional", duration_s=5)
                receiver.reveal(KEY)
                project_url = f"/api/montage/projects/{job['parameters']['project']}"
                state = "download_requested" if import_requested else "ready"
                before = until(lambda: app.get(project_url).json(), lambda row: row["state"] == state)
                assert bool(before["import_requested_at"]) == import_requested
        receiver.restart()
        monkeypatch.setattr(receiver, "collections", starting_collections)
        with studio(tmp_path, comfy.port, receiver) as app:
            try:
                assert attach_entered.wait(timeout=3)
                waiting = until(
                    lambda: app.get(f"/api/jobs/{job['id']}").json(),
                    lambda row: row["state"] == "failed" or row["progress"]["label"] == "Waiting for the Portalis receiver",
                    timeout_s=3,
                )
                assert waiting["state"] == "running", waiting["error"]
                assert app.get(project_url).json()["state"] == "unavailable"
            finally:
                allow_attach.set()
            ready(app)
            receiving = until(lambda: app.get(project_url).json(), lambda row: row["state"] == "download_requested")
            if import_requested:
                assert receiving["import_requested_at"] == before["import_requested_at"]
            assert app.get(f"/api/jobs/{job['id']}").json()["state"] == "running"
            _delivered(app, receiver, job["id"], len(files))
            finished = _finished(app, job["id"], timeout_s=60)
            assert finished["state"] == "succeeded", finished["error"]
            assert [row["id"] for row in _jobs(app, "production")] == [job["id"]]
            assert len(_jobs(app, "render")) == len(receiver.downloads) == 1
    finally:
        comfy.stop()


@pytest.fixture
def owner_thread_sqlite(monkeypatch):
    """Keep the job and Montage stores on their owning thread during production and job polling."""
    connect = sqlite3.connect

    def connect_on_owner(database, *args, **kwargs):
        if Path(database).name in {"jobs.sqlite3", "montage.sqlite3"}:
            kwargs["check_same_thread"] = True
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_on_owner)


@ffmpeg
def test_one_link_makes_a_playable_montage_and_an_alternative_reuses_every_analysis(tmp_path, receiver, owner_thread_sqlite):
    files = _files(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            ready(app)
            options = app.get("/api/montage/production").json()
            assert set(options["profiles"]) == {"cinematic", "festival", "travel", "emotional", "commercial"}
            assert options["defaults"]["engine"] == "local" and options["stages"] == STAGES
            job = _produce(app, link=LINK, name="Fixtures", profile="festival", duration_s=15, aspect="9:16")
            receiver.reveal(KEY)
            _delivered(app, receiver, job["id"], len(files))
            first = _finished(app, job["id"])
            project_id = first["parameters"]["project"]
            analyses = {j["id"] for j in _jobs(app, "analysis")}
            again = _produce(app, project=project_id, profile="festival", duration_s=15, aspect="9:16")
            repeated = _finished(app, again["id"])
            other = _produce(app, project=project_id, profile="cinematic", duration_s=5, aspect="1:1", engine="local")
            alternative = _finished(app, other["id"])
            after = {j["id"] for j in _jobs(app, "analysis")}
            renders = _jobs(app, "render")
            listed = app.get(f"/api/montage/projects/{project_id}/productions").json()
            video = app.get(f"/api/jobs/{first['id']}/assets/0")
    finally:
        comfy.stop()
    assert first["state"] == "succeeded", first["error"]
    assert first["parameters"]["summary"] == "Festival · 15s · 9:16"
    stages = {entry["stage"]: entry for entry in first["checkpoints"]}
    assert list(stages) == STAGES and all(entry["state"] == "done" and entry["key"] for entry in stages.values())
    assert stages["soundtrack"]["result"]["name"] == "score.m4a"
    fallback = stages["direction"]["result"]["fallback"]  # a 6 s soundtrack cannot carry 15 s: the montage is shorter
    assert fallback["duration_s"] == 5
    assert "without replaying" in fallback["reason"] and "shorter than the 8 s montage" in fallback["reason"]
    generated = stages["render"]["result"]["generated"]  # no local model here: the plain cut, with why
    assert generated["status"] == "fallback" and generated["reason"]
    assert video.status_code == 200 and first["assets"][0]["sha256"] == stages["render"]["result"]["sha256"]
    report = stages["render"]["result"]["qc"]
    assert report == {"status": "passed", "repaired_sections": 0}
    out = tmp_path / "studio" / "renders" / first["assets"][0]["path"]
    facts = _probe(out)
    picture = next(s for s in facts["streams"] if s["codec_type"] == "video")
    assert (picture["codec_name"], picture["width"], picture["height"]) == ("h264", 1080, 1920)
    assert abs(float(facts["format"]["duration"]) - 5) < 0.1
    assert [entry["name"] for entry in stages["analysis"]["result"]["left_out"]] == ["broken.mp4"]
    if "IMG_0001.HEIC" in files:  # the HEIC still was analysed, so the director could cast it
        assert all(entry["name"] != "IMG_0001.HEIC" for entry in stages["analysis"]["result"]["left_out"])
    assert (
        repeated["state"] == "succeeded" and repeated["checkpoints"][-1]["result"]["job"] == stages["render"]["result"]["job"]
    )
    assert alternative["state"] == "succeeded", alternative["error"]
    assert after == analyses  # neither the repeat nor the alternative analysed anything again
    assert alternative["checkpoints"][1]["result"]["jobs"] == stages["analysis"]["result"]["jobs"]
    assert alternative["checkpoints"][3]["result"]["revision"] != stages["direction"]["result"]["revision"]
    assert len(renders) == 2 and alternative["checkpoints"][4]["result"]["generated"]["status"] == "not used"
    assert [job["id"] for job in listed] == [other["id"], again["id"], job["id"]]


def _chronology_files(folder):
    import pillow_heif
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter
    from test_director import _make

    folder.mkdir()

    def scene(moved):  # a handheld burst: the subject moves within the scene between two shots
        picture = Image.new("RGB", (320, 480), "#467a99")
        draw = ImageDraw.Draw(picture)
        draw.rectangle((30, 55, 180, 230), fill="#fcd35f")
        draw.ellipse((75 - moved, 120 + moved, 295 - moved, 430 + moved), fill="#873835")
        for x in range(82 - moved, 280 - moved, 12):
            draw.line((x, 205 + moved, x, 280 + moved), fill="#f6e8ac", width=3)
        return picture

    burst = scene(0)
    near = ImageEnhance.Brightness(scene(24).crop((3, 5, 317, 475)).resize(burst.size)).enhance(1.05)
    near = near.filter(ImageFilter.GaussianBlur(1.1))
    other = Image.new("RGB", burst.size, "#ccccaa")
    draw = ImageDraw.Draw(other)
    for y in range(0, 480, 28):
        draw.rectangle((0, y, 320, y + 9), fill="#235c31")

    def still(image, date=None, offset="+02:00", fraction="2", heic=False):
        exif = Image.Exif()
        if date:
            exif[36867], exif[36881], exif[37521] = date, offset, fraction
        buffer = io.BytesIO()
        if heic:
            pillow_heif.from_pillow(image).save(buffer, exif=exif.tobytes())
        else:
            image.save(buffer, "JPEG", quality=95, exif=exif)
        return buffer.getvalue()

    date = "2025:07:08 12:00:00"
    winner = still(burst, date)
    video, score = folder / "a-landscape.mov", folder / "score.m4a"
    _make(
        video,
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=320x180:r=30",
        "-t",
        "8",
        "-c:v",
        "libx264",
        "-movflags",
        "use_metadata_tags",
        "-metadata",
        "com.apple.quicktime.creationdate=2025-07-08T06:00:00.900-04:00",
    )
    _make(score, "-f", "lavfi", "-i", "sine=f=330:r=48000:d=24", "-c:a", "aac")
    return {
        "AAA-undated.jpg": still(other.transpose(Image.Transpose.ROTATE_90)),
        "b-burst.jpg": still(near, "2025:07:08 12:00:05"),
        "a-landscape.mov": video.read_bytes(),
        "c-control.HEIC": still(other, "2025:07:08 06:00:00", "-04:00", heic=True),
        "z-best.jpg": winner,
        "z2-exact.jpg": winner,
        "score.m4a": score.read_bytes(),
    }


@ffmpeg
def test_one_click_preserves_capture_order_and_only_casts_the_best_still_of_a_burst(tmp_path, receiver, monkeypatch):
    import asyncio
    import hashlib
    import json
    import os
    import sqlite3
    import subprocess
    from contextlib import closing

    files = _chronology_files(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            ready(app)
            job = _produce(app, link=LINK, profile="cinematic", duration_s=18, aspect="1:1")
            receiver.reveal(KEY)
            _delivered(app, receiver, job["id"], len(files))
            first = _finished(app, job["id"])
            assert first["state"] == "succeeded", first["error"]
            project = first["parameters"]["project"]
            url = f"/api/montage/projects/{project}"
            media = app.get(url).json()["media"]
            names = {item["id"]: item["name"] for item in media}
            capture = {item["name"]: item["info"]["captured_at"] for item in media}
            assert capture["c-control.HEIC"] == capture["z-best.jpg"] == "2025-07-08T10:00:00.200000Z"
            assert capture["a-landscape.mov"] == "2025-07-08T10:00:00.900000Z"
            assert capture["AAA-undated.jpg"] is None
            direction = first["checkpoints"][3]["result"]
            revision_url = f"{url}/timelines/{direction['revision']}"
            saved = app.get(revision_url).json()
            clips = saved["timeline"]["video"]
            assert [names[clip["asset"]] for clip in clips] == [
                "c-control.HEIC",
                "z-best.jpg",
                "a-landscape.mov",
                "a-landscape.mov",
                "AAA-undated.jpg",
            ]
            assert clips[2]["source_out"] <= clips[3]["source_in"]
            ranking = app.get(f"{url}/moments").json()["ranking"]
            stills = {candidate["name"]: candidate for candidate in ranking["candidates"] if candidate["end_s"] is None}
            assert stills["z-best.jpg"]["quality"] > stills["b-burst.jpg"]["quality"]
            for name in ("b-burst.jpg", "z2-exact.jpg"):
                assert stills[name]["duplicate_of"] == stills["z-best.jpg"]["id"]
            export = tmp_path / "studio" / "renders" / first["assets"][0]["path"]
            provenance = app.get(f"/api/jobs/{first['id']}/assets/1")
            assert provenance.status_code == 200
            record = json.loads(provenance.content)
            assert record["timeline"] == direction["key"]
            assert float(_probe(export)["format"]["duration"]) == pytest.approx(18, abs=0.1)
            subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(export), "-f", "null", "-"], check=True)
            export_stat = export.stat()
            assert set(names.values()) == set(files)
            assert all(
                hashlib.sha256((receiver.output / KEY / name).read_bytes()).digest() == hashlib.sha256(body).digest()
                for name, body in files.items()
            )

        # Simulate the persisted facts from the previous release, and direct before the preview refresh catches up.
        async def hold_previews(_service):
            await asyncio.Event().wait()

        with closing(sqlite3.connect(tmp_path / "studio" / "montage.sqlite3")) as db, db:
            for media_id, text in db.execute("SELECT id, record FROM media WHERE project_id=?", (project,)).fetchall():
                row = json.loads(text)
                row["info"].pop("captured_at")
                row["info"]["version"] = 2
                db.execute("UPDATE media SET record=? WHERE id=?", (json.dumps(row), media_id))
        monkeypatch.setattr(montage.MontageService, "_derive_all", hold_previews)
        os.utime(receiver.output / KEY / "AAA-undated.jpg", (86400, 86400))
        with studio(tmp_path, comfy.port, receiver) as app:
            ready(app)
            again = _produce(app, project=project, profile="cinematic", duration_s=18, aspect="1:1")
            repeated = _finished(app, again["id"])
            assert repeated["state"] == "succeeded", repeated["error"]
            assert repeated["checkpoints"][1]["result"]["jobs"] == first["checkpoints"][1]["result"]["jobs"]
            for before, after in zip(first["checkpoints"][3:5], repeated["checkpoints"][3:5], strict=True):
                assert (after["key"], after["result"]) == (before["key"], before["result"])
            assert app.get(revision_url).json() == saved
            assert export.stat().st_mtime_ns == export_stat.st_mtime_ns
    finally:
        comfy.stop()


@ffmpeg
def test_one_click_shortens_a_video_only_edit_to_its_distinct_picture(tmp_path, receiver):
    files = _chronology_files(tmp_path / "originals")
    files = {name: files[name] for name in ("a-landscape.mov", "score.m4a")}
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            ready(app)
            job = _produce(app, link=LINK, profile="cinematic", duration_s=18, aspect="1:1")
            receiver.reveal(KEY)
            _delivered(app, receiver, job["id"], len(files))
            finished = _finished(app, job["id"])
            assert finished["state"] == "succeeded", finished["error"]
            project = finished["parameters"]["project"]
            direction = finished["checkpoints"][3]["result"]
            assert direction["fallback"]["duration_s"] == 8
            assert "without replaying" in direction["fallback"]["reason"]
            saved = app.get(f"/api/montage/projects/{project}/timelines/{direction['revision']}").json()["timeline"]
            assert [(clip["source_in"], clip["source_out"]) for clip in saved["video"]] == [(0, 120000), (120000, 240000)]
            export = tmp_path / "studio" / "renders" / finished["assets"][0]["path"]
            assert float(_probe(export)["format"]["duration"]) == pytest.approx(8, abs=0.1)
    finally:
        comfy.stop()


@ffmpeg
@pytest.mark.parametrize("asset_index", [0, 1], ids=["video", "provenance"])
def test_an_identical_production_recovers_a_changed_export(tmp_path, receiver, asset_index):
    files = _sources(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    settings = dict(profile="travel", duration_s=5, engine="conventional")
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            ready(app)
            job = _produce(app, link=LINK, **settings)
            receiver.reveal(KEY)
            _delivered(app, receiver, job["id"], len(files))
            first = _finished(app, job["id"])
            assert first["state"] == "succeeded", first["error"]
            root = tmp_path / "studio" / "renders"
            asset = first["assets"][asset_index]
            path = root / asset["path"]
            original = path.read_bytes()
            changed = b"\x00" * 4096 + original[4096:] if asset_index == 0 else original.replace(b'"reused": 0', b'"reused": 9')
            assert len(changed) == len(original) and changed != original
            path.write_bytes(changed)

            project = first["parameters"]["project"]
            recovered = _finished(app, _produce(app, project=project, **settings)["id"])
            assert recovered["state"] == "succeeded", recovered["error"]
            first_render, new_render = (entry["checkpoints"][-1]["result"] for entry in (first, recovered))
            assert first_render["job"] != new_render["job"]
            assert recovered["checkpoints"][1]["result"]["jobs"] == first["checkpoints"][1]["result"]["jobs"]
            assert new_render["units"]["reused"] == new_render["units"]["total"]
            for index, output in enumerate(recovered["assets"]):
                served = app.get(f"/api/jobs/{recovered['id']}/assets/{index}")
                assert served.status_code == 200 and hashlib.sha256(served.content).hexdigest() == output["sha256"]
            assert _probe(root / recovered["assets"][0]["path"])["streams"][0]["codec_name"] == "h264"
    finally:
        comfy.stop()


@ffmpeg
def test_a_restart_resumes_after_the_last_checkpoint_without_a_second_job_or_export(tmp_path, receiver):
    files = _sources(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            ready(app)
            job = _produce(app, link=LINK, profile="travel", duration_s=5, engine="conventional")
            receiver.reveal(KEY)
            _delivered(app, receiver, job["id"], len(files))
            started = until(
                lambda: app.get(f"/api/jobs/{job['id']}").json(),
                lambda j: any(c["stage"] == "render" for c in j["checkpoints"]),
                120,
            )
            render_id = started["checkpoints"][-1]["result"]["job"]
            stopped_while = app.get(f"/api/jobs/{render_id}").json()["state"]
        before = {c["stage"]: c for c in started["checkpoints"]}
        with studio(tmp_path, comfy.port, receiver) as app:  # Studio restarted mid-render
            receiver.restart()
            ready(app)
            resumed = _finished(app, job["id"])
            renders = _jobs(app, "render")
            productions = _jobs(app, "production")
    finally:
        comfy.stop()
    assert stopped_while in {"queued", "submitted", "running"}  # interrupted after direction, inside the render stage
    assert resumed["state"] == "succeeded", resumed["error"]
    after = {c["stage"]: c for c in resumed["checkpoints"]}
    for stage in ("import", "analysis", "soundtrack", "direction"):  # no valid stage ran again
        assert after[stage] == before[stage]
    assert after["render"]["result"]["job"] == render_id and [r["id"] for r in renders] == [render_id]
    assert len(productions) == 1 and len(_jobs_of(tmp_path)) == 1


@ffmpeg
def test_a_restart_refuses_a_changed_completed_render(tmp_path, receiver, monkeypatch):
    files = _sources(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    move = JobService.move

    async def stop_before_success(self, job, state, **changes):
        if job.provider == "production" and state == "succeeded":
            raise asyncio.CancelledError
        return await move(self, job, state, **changes)

    try:
        with monkeypatch.context() as crash:
            crash.setattr(JobService, "move", stop_before_success)
            with studio(tmp_path, comfy.port, receiver) as app:
                ready(app)
                job = _produce(app, link=LINK, profile="travel", duration_s=5, engine="conventional")
                receiver.reveal(KEY)
                _delivered(app, receiver, job["id"], len(files))
                stopped = until(
                    lambda: app.get(f"/api/jobs/{job['id']}").json(),
                    lambda j: any(c["stage"] == "render" and c["state"] == "done" for c in j["checkpoints"]),
                    120,
                )
                assert stopped["state"] == "running"
        render = stopped["checkpoints"][-1]["result"]
        video = tmp_path / "studio" / "renders" / render["file"]
        with video.open("r+b") as stream:
            stream.write(b"\x00" * 4096)
        assert video.stat().st_size == render["bytes"]
        with studio(tmp_path, comfy.port, receiver) as app:
            receiver.restart()
            ready(app)
            failed = _finished(app, job["id"])
            assert failed["state"] == "failed" and "video" in failed["error"]
            assert not failed["assets"]
            assert failed["checkpoints"][:4] == stopped["checkpoints"][:4]
            assert [r["id"] for r in _jobs(app, "render")] == [render["job"]]
    finally:
        comfy.stop()


@ffmpeg
def test_a_production_analyses_again_a_file_whose_analysis_was_cancelled(tmp_path, receiver):
    files = _sources(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            ready(app)
            job = _produce(app, link=LINK, profile="travel", duration_s=5, engine="conventional")
            receiver.reveal(KEY)
            _delivered(app, receiver, job["id"], len(files))
            first = _finished(app, job["id"])
            project_id = first["parameters"]["project"]
            analysed = first["checkpoints"][1]["result"]["jobs"]
            media_id, analysis_id = next(iter(analysed.items()))
            rerun = app.post(f"/api/jobs/{analysis_id}/rerun")
            assert rerun.status_code == 201, rerun.text
            cancelled = app.post(f"/api/jobs/{rerun.json()['id']}/cancel")
            assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled", cancelled.text
            view = app.get(f"/api/montage/projects/{project_id}").json()
            assert next(m for m in view["media"] if m["id"] == media_id)["analysis"]["state"] == "cancelled"
            again = _produce(app, project=project_id, profile="cinematic", duration_s=5, engine="conventional")
            second = _finished(app, again["id"], 120)
    finally:
        comfy.stop()
    assert first["state"] == "succeeded", first["error"]
    assert second["state"] == "succeeded", second["error"]
    result = second["checkpoints"][1]["result"]
    assert result["jobs"][media_id] not in (analysis_id, rerun.json()["id"])  # analysed once more, to the end
    assert result["left_out"] == []


def _jobs_of(tmp_path) -> list:
    """The published montages on disk: one per render job."""
    return sorted((tmp_path / "studio" / "renders").glob("*/montage-*.mp4"))


@ffmpeg
def test_a_collection_without_sound_fails_readably_after_its_analysis(tmp_path, receiver):
    files = {name: data for name, data in _sources(tmp_path / "originals").items() if name != "score.m4a"}
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            ready(app)
            job = _produce(app, link=LINK, profile="emotional", duration_s=30, soundtrack="nothing-here")
            receiver.reveal(KEY)
            _delivered(app, receiver, job["id"], len(files))
            failed = _finished(app, job["id"])
    finally:
        comfy.stop()
    assert failed["state"] == "failed" and "No verified file nothing-here" in failed["error"]
    assert [c["stage"] for c in failed["checkpoints"]] == ["import", "analysis"]


@ffmpeg
def test_a_youtube_link_is_fetched_once_as_the_soundtrack_of_a_collection_without_music(tmp_path, receiver, monkeypatch):
    files = {name: data for name, data in _sources(tmp_path / "originals").items() if name != "score.m4a"}
    calls = []

    def download(video, folder):  # yt-dlp at YouTube's end: the audio of one video, where it is asked for
        calls.append(video)
        tone = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=550:r=48000:d=8", "-c:a", "aac", "-y"]
        subprocess.run([*tone, str(folder / f"{video}.m4a")], check=True)
        return "Festival Anthem"

    monkeypatch.setattr(youtube, "_download", download)
    link = "https://youtu.be/dQw4w9WgXcQ?si=shared"
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            ready(app)
            job = _produce(app, link=LINK, duration_s=5, engine="conventional", soundtrack_link=link)
            receiver.reveal(KEY)
            _delivered(app, receiver, job["id"], len(files))
            first = _finished(app, job["id"])
            project_id = first["parameters"]["project"]
            again = _finished(
                app, _produce(app, project=project_id, profile="travel", duration_s=5, soundtrack_link=link)["id"]
            )
            refused = app.post(
                "/api/montage/productions", json={"project": project_id, "soundtrack_link": "https://example.com/x"}
            )
            library = app.get(f"/api/montage/projects/{project_id}").json()["media"]
    finally:
        comfy.stop()
    assert first["state"] == "succeeded", first["error"]
    sound = first["checkpoints"][2]["result"]
    assert sound["name"] == "Festival Anthem.m4a" and sound["reason"] == "fetched from its YouTube link"
    assert again["state"] == "succeeded" and again["checkpoints"][2]["result"]["media"] == sound["media"]
    assert calls == ["dQw4w9WgXcQ"]  # fetched once: the second production found the same file
    fetched = next(item for item in library if item["id"] == sound["media"])
    assert fetched["state"] == "verified" and fetched["info"]["kind"] == "audio"
    assert (tmp_path / "studio" / "montage" / "fetched" / project_id / "dQw4w9WgXcQ.m4a").is_file()
    assert refused.status_code == 422 and "YouTube video link" in refused.text
