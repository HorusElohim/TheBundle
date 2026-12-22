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

"""Bridge generation through the shipped render and job routes, with a loopback ComfyUI stand-in and real FFmpeg."""

import json
import subprocess
import time
import uuid
from itertools import pairwise
from pathlib import Path
from threading import Event

import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse, Response
from test_analysis import KEY, LINK, MODEL, FakeComfy
from test_montage import ffmpeg
from test_render import _finished, _project, _render_record, _sources

from bundle.studio import bridges
from bundle.studio.catalog import CATALOG
from bundle.studio.hub import StudioSettings
from bundle.website.core import create_app
from bundle.website.sites.studio.site import site_manifest


def _image(path, w, h):
    rgb = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-threads:v",
            "1",
            "-",
        ]
    )
    return np.frombuffer(rgb, np.uint8).reshape(h, w, 3).astype(float)


class BridgeComfy(FakeComfy):
    """Produce a generated asset with known properties and report it via the ordinary image-upload and job APIs."""

    async def _prompt(self, request):
        prompt = (await request.json())["prompt"]
        if "guide_first" not in prompt:
            return await super()._prompt(request)
        self.prompts.append(prompt)
        self.output.mkdir(exist_ok=True, parents=True)
        paths = []
        for side in ("first", "last"):
            path = self.output / f"{side}.png"
            path.write_bytes(self.uploads[prompt[f"{side}_frame"]["inputs"]["image"]])
            paths.append(path)
        width, height = (prompt[axis]["inputs"]["value"] for axis in ("width", "height"))
        a, b = [_image(p, width, height) for p in paths]
        ok = prompt["middle"]["inputs"]["strength"] > 0
        frames = bridges.FRAMES - int(prompt["noise"]["inputs"]["noise_seed"] == 5)
        share = np.linspace(0, 1, frames) if ok else np.array([0] * (frames // 2) + [1] * (frames - frames // 2))
        rgb = [(a * (1 - mix) + b * mix).astype(np.uint8).tobytes() for mix in share]
        file = Path(prompt["save"]["inputs"]["filename_prefix"] + "_00001_.mp4")
        path = self.output / file
        path.parent.mkdir(exist_ok=True)
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{width}x{height}",
                "-r",
                "30",
                "-i",
                "-",
                "-c:v",
                "libx264",
                "-threads:v",
                "2",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            input=b"".join(rgb),
            check=True,
        )
        prompt_id = uuid.uuid4().hex
        self.history[prompt_id] = {
            "status": {"status_str": "success", "completed": True},
            "outputs": {"save": {"images": [{"filename": file.name, "subfolder": file.parent.as_posix(), "type": "output"}]}},
        }
        return JSONResponse({"prompt_id": prompt_id})


def _settings(tmp_path, receiver, port):
    models, data = tmp_path / "models", tmp_path / "studio"
    catalog = json.loads(CATALOG.read_text())
    for entry in catalog["models"]:
        for file in entry["files"]:
            path = models / file["folder"] / file["name"]
            path.parent.mkdir(parents=True, exist_ok=True)
            blob = file["name"].encode()
            path.write_bytes(blob)
            file.update(size=len(blob), sha256=bridges.digest(blob))
    catalog_file = tmp_path / "catalog.json"
    catalog_file.write_text(json.dumps(catalog))
    return StudioSettings(
        comfy_port=port,
        data_dir=data,
        models_catalog=catalog_file,
        models_root=models,
        comfy_output=tmp_path / "comfy-output",
        portalis_root=receiver.output.parent,
    )


def _render(app, url, generated=None):
    body = {"revision": 1, "profile": "preview", "acceleration": "cpu"}
    if generated is not None:
        body["generated"] = generated
    response = app.post(f"{url}/renders", json=body)
    assert response.status_code == 202, response.text
    job = _finished(app, response.json()["id"])
    assert job["state"] == "succeeded", job
    mp4 = app.get(f"/api/jobs/{job['id']}/assets/0")
    assert mp4.status_code == 200 and mp4.headers["content-type"] == "video/mp4"
    return _render_record(app, job), mp4.content


@ffmpeg
def test_render_uses_a_checked_local_bridge_reuses_it_and_falls_back_to_the_exact_cut(tmp_path, receiver, monkeypatch):
    files = _sources(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = BridgeComfy(tmp_path / "comfy-output", [MODEL])
    settings = _settings(tmp_path, receiver, comfy.port)
    try:
        with TestClient(create_app(site_manifest(settings))) as app:
            _, url = _project(app, receiver, files, 3)
            saved = app.get(f"{url}/timeline").json()
            plain, plain_mp4 = _render(app, url)
            # Even a same-name library upload cannot substitute for the bundled workflow.
            (settings.data_dir / "workflows" / f"{bridges.WORKFLOW}.api.json").write_text("{}")
            guided, guided_mp4 = _render(app, url, {})
            accepted = guided["generated_transition"]
            assert accepted["status"] == "accepted", accepted
            assert accepted["seeds"] == {"noise/noise_seed": 1} and len(accepted["models"]) == 3
            assert len(accepted["endpoints"]) == 2 and accepted["endpoints"][0]["asset"] != accepted["endpoints"][1]["asset"]
            child = app.get(f"/api/jobs/{accepted['job']}").json()
            assert child["provider"] == "comfyui" and child["state"] == "succeeded"
            reused, reused_mp4 = _render(app, url, {})
            assert reused["generated_transition"]["reused"] and reused["generated_transition"]["job"] == child["id"]
            assert reused_mp4 == guided_mp4 and guided_mp4 != plain_mp4
            refused, fallback = _render(app, url, {"guidance": 0})
            assert refused["generated_transition"]["status"] == "fallback", refused["generated_transition"]
            assert "hard cut" in refused["fallbacks"][-1]["reason"] and fallback == plain_mp4
            short, fallback = _render(app, url, {"seed": 5})
            assert "not 25 silent H.264 frames" in short["fallbacks"][-1]["reason"] and fallback == plain_mp4
            assert guided["output"]["frames"] == plain["output"]["frames"] == refused["output"]["frames"] == 90
            assert guided["output"]["audio"] == plain["output"]["audio"]
            assert app.get(f"{url}/timeline").json() == saved
            calls = len(comfy.prompts)
            with monkeypatch.context() as missing:
                missing.setattr(bridges, "WORKFLOW_FILE", tmp_path / "missing.api.json")
                unavailable, fallback = _render(app, url, {})
            assert "missing local workflow" in unavailable["fallbacks"][-1]["reason"] and fallback == plain_mp4
            (settings.models_root / "checkpoints/ltx-2.3-22b-dev-fp8.safetensors").unlink()
            unavailable, fallback = _render(app, url, {})
            assert "Missing models: ltx-2.3-22b-dev-fp8.safetensors" in unavailable["fallbacks"][-1]["reason"]
            assert fallback == plain_mp4 and len(comfy.prompts) == calls
        assert sorted((p.name, p.read_bytes()) for p in receiver.output.rglob("*") if p.is_file()) == sorted(files.items())
    finally:
        comfy.stop()


@pytest.fixture
def bridge_project(tmp_path, receiver):
    def start(peer_class):
        files = _sources(tmp_path / "originals")
        receiver.offer(KEY, files, LINK)
        peer = peer_class(tmp_path / "comfy-output", [MODEL])
        peers.append(peer)
        settings = _settings(tmp_path, receiver, peer.port)
        return TestClient(create_app(site_manifest(settings))), files, peer

    peers = []
    yield start
    for peer in peers:
        peer.stop()


@ffmpeg
@pytest.mark.parametrize("bad_history", ["html", "wrong-entry", "null-messages", "list-message-name", "list-outputs"])
def test_unreadable_history_publishes_the_conventional_cut_and_allows_a_fresh_attempt(bridge_project, receiver, bad_history):
    class BadBridgeHistory(BridgeComfy):
        garble_bridge_history = True

        async def _history(self, request):
            job = request.path_params["prompt_id"]
            entry = self.history.get(job)
            if not self.garble_bridge_history or not entry or "save" not in entry["outputs"]:
                return await super()._history(request)
            if bad_history == "html":
                return Response("<html>bad gateway</html>", media_type="text/html")
            if bad_history == "wrong-entry":
                return JSONResponse({job: []})
            status = entry["status"]
            if bad_history == "null-messages":
                entry = {**entry, "status": {**status, "messages": None}}
            elif bad_history == "list-message-name":
                entry = {**entry, "status": {**status, "messages": [[[], {}]]}}
            else:
                entry = {**entry, "outputs": ["not node outputs"]}
            return JSONResponse({job: entry})

    client, files, peer = bridge_project(BadBridgeHistory)
    with client as app:
        _, url = _project(app, receiver, files, 3)
        _, plain_mp4 = _render(app, url)
        record, mp4 = _render(app, url, {})
        fallback = record["generated_transition"]
        assert fallback["status"] == "fallback" and mp4 == plain_mp4
        reason = fallback["reason"]
        assert "unreadable prompt history" in reason and record["fallbacks"][-1]["reason"] == reason
        child = app.get(f"/api/jobs/{fallback['job']}").json()
        assert child["state"] == "failed" and child["error"] == reason

        peer.garble_bridge_history = False
        record, mp4 = _render(app, url, {})
        accepted = record["generated_transition"]
        assert accepted["status"] == "accepted" and mp4 != plain_mp4
        assert accepted["key"] == fallback["key"] and accepted["job"] != fallback["job"]


@ffmpeg
@pytest.mark.parametrize(
    ("event", "timestamp", "child_state", "reason"),
    [
        ("execution_start", -62135596800001, "succeeded", None),
        ("execution_success", 253402300800000, "succeeded", None),
        ("execution_error", 10**400, "failed", "Provider could not generate the clip"),
        ("execution_interrupted", 1e300, "interrupted", "Interrupted in ComfyUI."),
    ],
    ids=["start", "success", "error", "interrupted"],
)
def test_bridge_ignores_invalid_event_timestamps(bridge_project, receiver, event, timestamp, child_state, reason):
    class BridgeHistoryWithInvalidTimestamp(BridgeComfy):
        async def _history(self, request):
            job = request.path_params["prompt_id"]
            entry = self.history.get(job)
            if not entry or "save" not in entry["outputs"]:
                return await super()._history(request)
            status = dict(entry["status"])
            if reason:
                status.update(status_str="error", completed=False)
            data = {"timestamp": timestamp}
            if event == "execution_error":
                data["exception_message"] = reason
            status["messages"] = [[event, data]]
            return JSONResponse({job: {**entry, "status": status}})

    client, files, _ = bridge_project(BridgeHistoryWithInvalidTimestamp)
    with client as app:
        _, url = _project(app, receiver, files, 3)
        _, plain_mp4 = _render(app, url)
        record, mp4 = _render(app, url, {})
        transition = record["generated_transition"]
        if reason:
            assert transition["status"] == "fallback" and mp4 == plain_mp4
            assert transition["reason"] == record["fallbacks"][-1]["reason"] == reason
        else:
            assert transition["status"] == "accepted" and mp4 != plain_mp4
        child = app.get(f"/api/jobs/{transition['job']}").json()
        assert child["state"] == child_state and child["error"] == reason


@ffmpeg
def test_bridge_paces_pending_history_until_success(bridge_project, receiver):
    polls = []

    class PendingBridgeHistory(BridgeComfy):
        async def _history(self, request):
            job = request.path_params["prompt_id"]
            if job in self.history and "save" in self.history[job]["outputs"]:
                polls.append(time.monotonic())
                if len(polls) <= 3:
                    return JSONResponse({job: {"status": {"completed": False}}})
            return await super()._history(request)

    client, files, _ = bridge_project(PendingBridgeHistory)
    with client as app:
        _, url = _project(app, receiver, files, 3)
        record, _ = _render(app, url, {})
        assert record["generated_transition"]["status"] == "accepted"
        assert len(polls) == 4
        assert min(later - earlier for earlier, later in pairwise(polls)) >= 0.45, polls


class QueuedBridgeComfy(BridgeComfy):
    pending = None
    deleted = None

    def __init__(self, *args):
        self.first_poll = Event()
        super().__init__(*args)

    async def _prompt(self, request):
        reply = await super()._prompt(request)
        if "guide_first" in self.prompts[-1]:
            self.pending = json.loads(reply.body)["prompt_id"]
        return reply

    async def _history(self, request):
        job = request.path_params["prompt_id"]
        if job == self.pending:
            self.first_poll.set()
            return JSONResponse({job: {"status": {"completed": False}}})
        return await super()._history(request)

    async def _queue(self, request):
        if request.method == "POST":
            body = await request.json()
            assert self.pending and body == {"delete": [self.pending]}
            self.deleted, self.pending = self.pending, None
            return JSONResponse({})
        return JSONResponse({"queue_running": [], "queue_pending": [[0, self.pending]] if self.pending else []})


@ffmpeg
def test_bridge_deadline_cancels_the_queued_child_and_keeps_the_cut(bridge_project, receiver, monkeypatch):
    monkeypatch.setattr(bridges, "TIMEOUT_S", 1.2)
    client, files, peer = bridge_project(QueuedBridgeComfy)
    with client as app:
        _, url = _project(app, receiver, files, 3)
        _, plain = _render(app, url)
        record, mp4 = _render(app, url, {})
        fallback = record["generated_transition"]
        assert fallback["status"] == "fallback" and "time limit" in fallback["reason"] and mp4 == plain
        child = app.get(f"/api/jobs/{fallback['job']}").json()
        assert child["state"] == "cancelled" and child["provider_job_id"] == peer.deleted


@ffmpeg
def test_cancelling_render_during_pending_history_cancels_the_parent_and_child(bridge_project, receiver):
    client, files, peer = bridge_project(QueuedBridgeComfy)
    with client as app:
        _, url = _project(app, receiver, files, 3)
        response = app.post(
            f"{url}/renders", json={"revision": 1, "profile": "preview", "acceleration": "cpu", "generated": {}}
        )
        assert response.status_code == 202
        parent_id = response.json()["id"]
        assert peer.first_poll.wait(20)
        cancelled = app.post(f"/api/jobs/{parent_id}/cancel")
        assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled"
        assert peer.deleted
        child = next(job for job in app.get("/api/jobs").json() if job["provider_job_id"] == peer.deleted)
        assert child["state"] == "cancelled" and cancelled.json()["assets"] == []


def test_bundled_graph_consumes_both_endpoint_guides_in_the_sampler():
    api, workflow_hash = bridges.workflow_prompt(bridges.GeneratedTransition(seed=7), (384, 672))
    assert api["guide_first"]["inputs"]["image"] == ["first_prepared", 0]
    assert api["guide_last"]["inputs"]["image"] == ["last_prepared", 0]
    assert api["guide_first"]["inputs"]["frame_idx"] == 0 and api["guide_last"]["inputs"]["frame_idx"] == -1
    assert api["guide_last"]["inputs"]["latent"] == ["guide_first", 2]
    assert api["middle"]["inputs"]["latent"] == ["guide_last", 2]
    assert api["av_latent"]["inputs"]["video_latent"] == ["middle", 2]
    assert api["noise"]["inputs"]["noise_seed"] == 7
    assert workflow_hash == bridges.identity(json.loads(bridges.WORKFLOW_FILE.read_text()))
