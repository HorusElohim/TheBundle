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

"""The model library through the shipped site: real catalog loading, inventory, job store and downloads, with the
model source faked at its HTTP boundary on loopback."""

import asyncio
import hashlib
import json
import os
import socket
import sys
import time
from pathlib import Path
from threading import Event, Thread

import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from bundle.studio import StudioSettings
from bundle.studio.catalog import CATALOG, CatalogError, load_catalog
from bundle.studio.downloads import credentials
from bundle.studio.hub import SEED_WORKFLOWS
from bundle.website.core import create_app
from bundle.website.sites.studio import site_manifest

TINY = bytes(range(256)) * 12_288  # 3 MiB: several download chunks
WRONG = b"\x01" * 1024
QWEN = "image_qwen_image_2_1_seedvr2_2x"


class FakeSource:
    """A model host on a loopback port that honours Range requests. It can drop the connection after a number of
    bytes, or hold the transfer at one until released; every request is recorded with its Range and Authorization."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.drop_at: dict[str, int] = {}  # the next transfer of the file ends abruptly at this offset
        self.hold_at: dict[str, int] = {}  # the next transfer of the file waits at this offset until `release`
        self.release = Event()
        self.requests: list[dict] = []
        self.sent = 0
        self.server = uvicorn.Server(uvicorn.Config(Starlette(routes=[Route("/{name}", self._file)]), log_level="critical"))
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        self.thread = Thread(target=self.server.run, kwargs={"sockets": [listener]}, daemon=True)
        self.thread.start()
        while not self.server.started:
            self.thread.join(0.01)

    def stop(self) -> None:
        self.release.set()
        self.server.should_exit = True
        self.thread.join(10)

    async def _file(self, request: Request) -> Response:
        name = request.path_params["name"]
        span = request.headers.get("range")
        self.requests.append({"name": name, "range": span, "authorization": request.headers.get("authorization")})
        if name not in self.files:
            return Response(status_code=404)
        content = self.files[name]
        start = int(span.removeprefix("bytes=").split("-")[0]) if span else 0
        headers = {"content-length": str(len(content) - start)}
        if span:
            headers["content-range"] = f"bytes {start}-{len(content) - 1}/{len(content)}"
        drop, hold = self.drop_at.pop(name, None), self.hold_at.pop(name, None)

        async def body():
            for offset in range(start, len(content), 256 * 1024):
                if drop is not None and offset >= drop:
                    raise ConnectionResetError("dropped by the fake source")
                if hold is not None and offset >= hold:
                    while not self.release.is_set():
                        await asyncio.sleep(0.02)
                    raise ConnectionResetError("the client left while held")
                chunk = content[offset : offset + 256 * 1024]
                self.sent += len(chunk)
                yield chunk

        return StreamingResponse(body(), status_code=206 if span else 200, headers=headers)


@pytest.fixture
def source():
    fake = FakeSource()
    yield fake
    fake.stop()


def entry(entry_id: str, url: str, content: bytes, *, name: str | None = None, sha256: str | None = None, size=None):
    name = name or f"{entry_id}.safetensors"
    file = {
        "folder": "vae_approx",
        "name": name,
        "url": f"{url}/{name}",
        "sha256": sha256 or hashlib.sha256(content).hexdigest(),
        "size": size or len(content),
    }
    return {
        "id": entry_id,
        "name": f"{entry_id} model",
        "purpose": "A test model.",
        "files": [file],
        "license": {"name": "MIT License", "url": "https://opensource.org/license/mit", "commercial": True},
        "source": {"kind": "huggingface", "page": url},
    }


@pytest.fixture
def catalog(tmp_path, source) -> Path:
    source.files.update({"tiny.safetensors": TINY, "bad.safetensors": WRONG})
    models = [
        entry("tiny", source.url, TINY),
        entry("bad", source.url, WRONG, sha256="0" * 64),
        entry("huge", source.url, b"", sha256="1" * 64, size=10**15),  # a petabyte: no disk takes it
    ]
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"version": 1, "models": models}), encoding="utf-8")
    return path


@pytest.fixture
def models(tmp_path) -> Path:
    root = tmp_path / "models"
    root.mkdir()
    return root


def closed_port() -> int:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    return port


def studio(tmp_path: Path, models: Path, catalog: Path, **settings) -> TestClient:
    """The Studio site as the CLI serves it, with its data and models under `tmp_path`; ComfyUI is down."""
    settings = StudioSettings(
        gpu_command=(sys.executable, "-c", "pass"),
        comfy_port=closed_port(),
        data_dir=tmp_path / "studio",
        workflow_seeds=SEED_WORKFLOWS,
        models_root=models,
        models_catalog=catalog,
        **settings,
    )
    return TestClient(create_app(site_manifest(settings)))


def install(app: TestClient, entry_id: str) -> dict:
    answer = app.post("/api/jobs", json={"provider": "download", "model": entry_id})
    assert answer.status_code == 201, answer.text
    return answer.json()


def wait_for(app: TestClient, job_id: str, state: str, timeout_s: float = 20) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        job = app.get(f"/api/jobs/{job_id}").json()
        if job["state"] == state:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} stayed {job['state']} ({job['error']}), expected {state}")


def catalog_entry(app: TestClient, entry_id: str) -> dict:
    return next(item for item in app.get("/api/catalog").json()["entries"] if item["id"] == entry_id)


def wait_until(condition, timeout_s: float = 20) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition never held")
        time.sleep(0.02)


def test_install_is_a_job_that_streams_bytes_and_places_the_verified_file(tmp_path, models, catalog, source):
    target = models / "vae_approx" / "tiny.safetensors"
    with studio(tmp_path, models, catalog, hf_token=SecretStr("hf_secret")) as app, app.websocket_connect("/ws/jobs") as ws:
        assert catalog_entry(app, "tiny")["state"] == "missing"
        job = install(app, "tiny")
        events = []
        while (event := json.loads(ws.receive_text()))["state"] != "succeeded":
            events.append(event)
        listed = catalog_entry(app, "tiny")
        again = app.post("/api/jobs", json={"provider": "download", "model": "tiny"})
    assert job["provider"] == "download" and job["model"] == "tiny"
    assert list(dict.fromkeys(event["state"] for event in events)) == ["queued", "submitted", "running"]
    last = [event["progress"] for event in events if event["progress"]][-1]
    assert (last["label"], last["value"], last["max"]) == ("tiny.safetensors", len(TINY), len(TINY))
    assert last["rate"] > 0  # bytes per second, measured even when the file arrives within one interval
    assert event["progress"] is None and event["error"] is None
    assert target.read_bytes() == TINY and not (models / "vae_approx" / "tiny.safetensors.part").exists()
    assert listed["state"] == "verified" and listed["install_job"] is None
    assert again.status_code == 409 and "already installed" in again.json()["detail"]
    assert [request["authorization"] for request in source.requests] == [None]  # the HF token stays with huggingface.co


def test_tokens_go_only_to_their_own_host():
    tokens = {"huggingface": SecretStr("hf_secret"), "civitai": SecretStr("civ_secret")}
    assert credentials("https://huggingface.co/a/b/resolve/main/x.safetensors", tokens) == {"Authorization": "Bearer hf_secret"}
    assert credentials("https://civitai.com/api/download/models/1", tokens) == {"Authorization": "Bearer civ_secret"}
    assert credentials("https://huggingface.co.evil.example/x.safetensors", tokens) == {}
    assert credentials("https://cdn.example/x.safetensors", tokens) == {}


def test_a_dropped_connection_resumes_with_a_range_request(tmp_path, models, catalog, source):
    source.drop_at["tiny.safetensors"] = 5 * 256 * 1024
    with studio(tmp_path, models, catalog) as app:
        done = wait_for(app, install(app, "tiny")["id"], "succeeded")
    first, second = source.requests
    assert first["range"] is None and second["range"] == f"bytes={5 * 256 * 1024}-"
    assert source.sent == len(TINY)  # nothing fetched twice
    assert (models / "vae_approx" / "tiny.safetensors").read_bytes() == TINY
    assert done["error"] is None


def test_a_hash_mismatch_fails_the_job_and_leaves_no_file(tmp_path, models, catalog, source):
    with studio(tmp_path, models, catalog) as app:
        failed = wait_for(app, install(app, "bad")["id"], "failed")
        listed = catalog_entry(app, "bad")
    assert "SHA-256" in failed["error"] and "deleted" in failed["error"]
    assert list((models / "vae_approx").iterdir()) == []
    assert listed["state"] == "missing"


def test_an_install_the_disk_cannot_take_fails_before_any_download(tmp_path, models, catalog, source):
    with studio(tmp_path, models, catalog) as app:
        failed = wait_for(app, install(app, "huge")["id"], "failed")
    assert failed["error"].startswith("Not enough disk space for huge model")
    assert source.requests == [] and not (models / "vae_approx").exists()


def test_an_install_interrupted_by_a_studio_restart_resumes_where_it_stopped(tmp_path, models, catalog, source):
    partial = models / "vae_approx" / "tiny.safetensors.part"
    source.hold_at["tiny.safetensors"] = 6 * 256 * 1024
    with studio(tmp_path, models, catalog) as app:
        job = install(app, "tiny")
        wait_until(lambda: partial.is_file() and partial.stat().st_size >= 6 * 256 * 1024 - 8192)  # less what is buffered
        assert app.get(f"/api/jobs/{job['id']}").json()["state"] == "running"
    assert partial.stat().st_size == 6 * 256 * 1024  # Studio stopped with every received byte on disk
    source.release.set()
    with studio(tmp_path, models, catalog) as app:
        done = wait_for(app, job["id"], "succeeded")
    assert [request["range"] for request in source.requests] == [None, f"bytes={6 * 256 * 1024}-"]
    assert (models / "vae_approx" / "tiny.safetensors").read_bytes() == TINY and not partial.exists()
    assert done["started_at"] is not None


def test_cancel_stops_the_download_and_keeps_the_part_for_a_resume(tmp_path, models, catalog, source):
    partial = models / "vae_approx" / "tiny.safetensors.part"
    source.hold_at["tiny.safetensors"] = 4 * 256 * 1024
    with studio(tmp_path, models, catalog) as app:
        job = install(app, "tiny")
        wait_until(lambda: partial.is_file() and partial.stat().st_size >= 4 * 256 * 1024 - 8192)
        cancelled = app.post(f"/api/jobs/{job['id']}/cancel").json()
        kept = partial.stat().st_size
        source.release.set()
        resumed = wait_for(app, install(app, "tiny")["id"], "succeeded")
    assert cancelled["state"] == "cancelled" and kept == 4 * 256 * 1024
    assert source.requests[-1]["range"] == f"bytes={4 * 256 * 1024}-"
    assert resumed["error"] is None and (models / "vae_approx" / "tiny.safetensors").read_bytes() == TINY


def test_a_catalog_with_a_file_other_than_safetensors_is_refused_at_load(tmp_path, models, catalog, source):
    document = json.loads(catalog.read_text(encoding="utf-8"))
    document["models"][0]["files"][0]["name"] = "tiny.ckpt"
    catalog.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(CatalogError, match=r"tiny\.ckpt is not a \.safetensors file"), studio(tmp_path, models, catalog):
        pass


def test_the_shipped_catalog_loads_and_declares_each_file_once():
    shipped = load_catalog(CATALOG)
    paths = [file.path for item in shipped.models for file in item.files]
    assert len(paths) == len(set(paths)) and all(path.endswith(".safetensors") for path in paths)
    assert shipped.entry("qwen-image-2.1-int8").license.commercial is False


def test_run_is_refused_while_a_model_it_loads_is_missing(tmp_path, models, catalog, source):
    api = {
        "1": {"class_type": "VAELoader", "inputs": {"vae_name": "tiny.safetensors"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "elsewhere.safetensors", "type": "sd"}},
        "3": {"class_type": "SaveImage", "inputs": {"filename_prefix": "x", "images": ["1", 0]}},
    }
    (models / "text_encoders").mkdir()
    with studio(tmp_path, models, catalog) as app:
        app.put("/api/workflows/needs-tiny", json={"api": api})
        before = app.get("/api/workflows/needs-tiny").json()["requirements"]
        refused = app.post("/api/jobs", json={"workflow": "needs-tiny"})
        listed_jobs = app.get("/api/jobs").json()
        wait_for(app, install(app, "tiny")["id"], "succeeded")
        (models / "text_encoders" / "elsewhere.safetensors").write_bytes(b"not catalogued, but here")
        after = app.get("/api/workflows/needs-tiny").json()["requirements"]
        accepted = app.post("/api/jobs", json={"workflow": "needs-tiny"})
        used_by = catalog_entry(app, "tiny")["workflows"]
    assert [(item["name"], item["state"], item["entry"]) for item in before] == [
        ("tiny.safetensors", "missing", "tiny"),
        ("elsewhere.safetensors", "not_in_catalog", None),
    ]
    assert refused.status_code == 409
    assert refused.json()["detail"] == (
        "Missing models: tiny.safetensors (install it on the Models page); elsewhere.safetensors (not in the model catalog)."
    )
    assert listed_jobs == []  # nothing was stored or sent
    assert [item["state"] for item in after] == ["installed", "installed"]
    assert accepted.status_code == 201  # handed to ComfyUI (down here, so the job then fails)
    assert used_by == ["needs-tiny"]


def test_the_seeded_qwen_workflow_requires_catalogued_models_and_is_flagged_non_commercial(tmp_path, models):
    with studio(tmp_path, models, CATALOG) as app:
        names = [workflow["name"] for workflow in app.get("/api/workflows").json()]
        requirements = app.get(f"/api/workflows/{QWEN}").json()["requirements"]
        page = app.get(f"/workflows/{QWEN}")
    assert QWEN in names and page.status_code == 200
    assert {item["entry"] for item in requirements} == {
        "qwen-image-2.1-int8",
        "qwen3-vl-8b-int8",
        "qwen3.5-9b-pe-int8",
        "seedvr2-7b-int8",
    }
    assert all(item["state"] == "missing" and item["folder"] for item in requirements)
    assert {item["commercial"] for item in requirements if item["entry"].startswith("qwen")} == {False}


def test_the_inventory_hashes_each_file_once_and_lists_unknown_files(tmp_path, models, catalog, source):
    target = models / "vae_approx" / "tiny.safetensors"
    target.parent.mkdir()
    target.write_bytes(TINY)
    (models / "loras").mkdir()
    (models / "loras" / "mine.safetensors").write_bytes(b"\x00" * 10)
    (models / "configs").mkdir()
    (models / "configs" / "v1-inference.yaml").write_text("model: {}\n", encoding="utf-8")
    with studio(tmp_path, models, catalog) as app:
        wait_until(lambda: catalog_entry(app, "tiny")["state"] == "verified")  # hashed once, at start
        unknown = app.get("/api/catalog").json()["unknown"]
        # The same size and mtime with other bytes: a page load trusts the cached hash instead of reading 100 GB.
        stat = target.stat()
        target.write_bytes(bytes(reversed(TINY)))
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        cached = catalog_entry(app, "tiny")["state"]
        # A changed mtime forgets the cached hash: the file is unverified until it is hashed again.
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))
        forgotten = catalog_entry(app, "tiny")["state"]
        app.post("/api/catalog/verify")
        wait_until(lambda: catalog_entry(app, "tiny")["state"] != "unverified")
        rehashed = catalog_entry(app, "tiny")["state"]
    assert unknown == [
        {"path": "loras/mine.safetensors", "folder": "loras", "name": "mine.safetensors", "size": 10, "state": "unknown"}
    ]
    assert (cached, forgotten, rehashed) == ("verified", "unverified", "mismatch")


def test_models_page_is_in_the_navigation(tmp_path, models, catalog):
    with studio(tmp_path, models, catalog) as app:
        page = app.get("/models")
        dashboard = app.get("/")
        refused = app.get("/api/catalog", headers={"sec-fetch-site": "cross-site"})
    assert page.status_code == 200 and 'href="/models" aria-current="page"' in page.text
    assert 'href="/models"' in dashboard.text
    assert refused.status_code == 403
