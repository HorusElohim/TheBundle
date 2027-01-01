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

"""Studio jobs through the shipped site: real store, real HTTP and WebSocket to a stand-in ComfyUI on loopback."""

import asyncio
import hashlib
import json
import socket
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path
from threading import Thread

import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from bundle.studio import StudioSettings
from bundle.studio.comfy import CLIENT_ID
from bundle.studio.hub import SEED_WORKFLOWS
from bundle.studio.jobs import Job, JobStore
from bundle.studio.service import stop_tasks
from bundle.website.core import create_app
from bundle.website.sites.studio import site_manifest

LTX = "video_ltx2_3_t2v"
PROMPT_KEY, SEED_KEY = "267:266/value", "267:237/noise_seed"


class FakeComfy:
    """ComfyUI's job API on a loopback port: queue, history, interrupt, userdata and the WebSocket. Its state lives
    in memory, as ComfyUI's does, so `restart()` forgets every prompt."""

    def __init__(self) -> None:
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        self.port = listener.getsockname()[1]
        listener.close()
        self.reject: dict | None = None
        self._serve()

    def _reset(self) -> None:
        self.submitted: dict[str, dict] = {}
        self.pending: list[str] = []
        self.running: list[str] = []
        self.history: dict[str, dict] = {}
        self.interrupted: list[str] = []
        self.queue_reads = 0
        self.userdata: dict[str, bytes] = {}
        self.sockets: dict[str, WebSocket] = {}

    def _serve(self) -> None:
        self._reset()
        routes = [
            Route("/prompt", self._prompt, methods=["POST"]),
            Route("/queue", self._queue, methods=["GET", "POST"]),
            Route("/interrupt", self._interrupt, methods=["POST"]),
            Route("/history/{prompt_id}", self._history),
            Route("/api/jobs", self._jobs),
            Route("/userdata", self._userdata_list),
            Route("/userdata/{path:path}", self._userdata, methods=["POST", "DELETE"]),
            WebSocketRoute("/ws", self._ws),
        ]
        config = uvicorn.Config(Starlette(routes=routes), log_level="warning", timeout_graceful_shutdown=1)
        self.server = uvicorn.Server(config)
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", self.port))
        self.thread = Thread(target=self.server.run, kwargs={"sockets": [listener]}, daemon=True)
        self.thread.start()
        while not self.server.started:
            self.thread.join(0.01)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)

    def restart(self) -> None:
        self.stop()
        self._serve()

    async def _prompt(self, request: Request) -> Response:
        body = await request.json()
        if self.reject:
            return JSONResponse(self.reject, status_code=400)
        prompt_id = str(uuid.uuid4())
        self.submitted[prompt_id] = body
        self.pending.append(prompt_id)
        for websocket in list(self.sockets.values()):  # ComfyUI tells every client its queue changed
            with suppress(WebSocketDisconnect, RuntimeError):
                await websocket.send_json({"type": "status", "data": {"status": {}}})
        return JSONResponse({"prompt_id": prompt_id, "number": len(self.submitted), "node_errors": {}})

    async def _queue(self, request: Request) -> Response:
        if request.method == "POST":
            for prompt_id in (await request.json()).get("delete", []):
                self.pending.remove(prompt_id)
            return Response()
        self.queue_reads += 1

        def entry(prompt_id: str) -> list:
            """As ComfyUI lists it: [number, prompt_id, prompt, extra_data, outputs to execute]."""
            body = self.submitted.get(prompt_id, {})
            extra = {**body.get("extra_data", {}), "client_id": body.get("client_id")}
            return [0, prompt_id, body.get("prompt", {}), extra, []]

        return JSONResponse(
            {"queue_running": [entry(p) for p in self.running], "queue_pending": [entry(p) for p in self.pending]}
        )

    async def _interrupt(self, request: Request) -> Response:
        self.interrupted.append((await request.json())["prompt_id"])
        return Response()

    async def _history(self, request: Request) -> Response:
        prompt_id = request.path_params["prompt_id"]
        return JSONResponse({prompt_id: self.history[prompt_id]} if prompt_id in self.history else {})

    async def _jobs(self, request: Request) -> Response:
        """ComfyUI's jobs API, finished prompts only, as Studio asks for them: newest first, with their create time."""
        finished = [
            {"id": prompt_id, "status": "completed", "create_time": entry["prompt"][3].get("create_time")}
            for prompt_id, entry in reversed(self.history.items())
            if entry["prompt"]
        ]
        return JSONResponse({"jobs": finished[: int(request.query_params["limit"])]})

    async def _userdata_list(self, request: Request) -> Response:
        prefix = request.query_params["dir"] + "/"
        names = [path[len(prefix) :] for path in self.userdata if path.startswith(prefix)]
        return JSONResponse(names) if names else Response(status_code=404)

    async def _userdata(self, request: Request) -> Response:
        path = request.path_params["path"]
        if request.method == "DELETE":
            self.userdata.pop(path)
        else:
            self.userdata[path] = await request.body()
        return Response()

    async def _ws(self, websocket: WebSocket) -> None:
        await websocket.accept()
        client = websocket.query_params["clientId"]
        self.sockets[client] = websocket
        self.loop = asyncio.get_running_loop()
        await websocket.send_json({"type": "status", "data": {"sid": client}})
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            if self.sockets.get(client) is websocket:
                del self.sockets[client]

    def wait_for_client(self, client: str, timeout_s: float = 10) -> None:
        deadline = time.monotonic() + timeout_s
        while client not in self.sockets:
            if time.monotonic() > deadline:
                raise AssertionError(f"{client} never connected to the ComfyUI WebSocket")
            time.sleep(0.01)

    def send(self, kind: str, to: str | None = None, **data) -> None:
        """Send to the connected clients, as ComfyUI does: to every client, or only to client `to` (the one that
        queued the prompt, for its progress); a client that is not connected misses the message."""
        for client, websocket in list(self.sockets.items()):
            if to is not None and client != to:
                continue
            sent = asyncio.run_coroutine_threadsafe(websocket.send_json({"type": kind, "data": data}), self.loop)
            with suppress(WebSocketDisconnect):
                sent.result(5)

    def queue_from(self, client: str, prompt: dict, graph: dict, announce: bool = True, created_ms: int | None = None) -> str:
        """Queue a prompt as another client does (ComfyUI's own page): with its client id and editor graph."""
        prompt_id = str(uuid.uuid4())
        created = created_ms if created_ms is not None else int(time.time() * 1000)
        extra_data = {"extra_pnginfo": {"workflow": graph}, "create_time": created}
        self.submitted[prompt_id] = {"prompt": prompt, "client_id": client, "extra_data": extra_data}
        self.pending.append(prompt_id)
        if announce:
            self.send("status", status={})
        return prompt_id

    def start(self, prompt_id: str, to: str | None = None, announce: bool = True) -> None:
        self.pending.remove(prompt_id)
        self.running.append(prompt_id)
        if announce:
            self.send("status", status={})
        self.send("execution_start", to, prompt_id=prompt_id, timestamp=1_797_700_000_000)
        self.send("progress", to, prompt_id=prompt_id, node="267:219", value=3, max=8)

    def finish(self, prompt_id: str, outputs: dict | None = None, error: dict | None = None, to: str | None = None) -> None:
        """End the running prompt as ComfyUI does: history first, then the WebSocket messages."""
        self.running.remove(prompt_id)
        start = ["execution_start", {"prompt_id": prompt_id, "timestamp": 1_797_700_000_000}]
        end = ["execution_error", {"prompt_id": prompt_id, "timestamp": 1_797_700_052_000, **(error or {})}]
        if error is None:
            end = ["execution_success", {"prompt_id": prompt_id, "timestamp": 1_797_700_052_000}]
        status = {"status_str": "error" if error else "success", "completed": error is None, "messages": [start, end]}
        body = self.submitted.get(prompt_id, {})
        queued = [0, prompt_id, body.get("prompt", {}), {**body.get("extra_data", {}), "client_id": body.get("client_id")}, []]
        self.history[prompt_id] = {"prompt": queued, "outputs": outputs or {}, "status": status}
        self.send(end[0], to, **end[1])
        self.send("status", status={})

    def interrupt_running(self, prompt_id: str) -> None:
        self.running.remove(prompt_id)
        messages = [["execution_interrupted", {"prompt_id": prompt_id, "timestamp": 1_797_700_010_000}]]
        self.history[prompt_id] = {"prompt": [], "outputs": {}, "status": {"status_str": "error", "messages": messages}}
        self.send("execution_interrupted", prompt_id=prompt_id)


@pytest.fixture
def comfy():
    fake = FakeComfy()
    yield fake
    fake.stop()


@pytest.fixture
def output(tmp_path) -> Path:
    root = tmp_path / "output"
    (root / "video").mkdir(parents=True)
    return root


def studio(tmp_path: Path, comfy: FakeComfy, output: Path) -> TestClient:
    """The Studio site as the CLI serves it, with its data under `tmp_path`; enter it to start, leave it to stop."""
    settings = StudioSettings(
        gpu_command=(sys.executable, "-c", "pass"),
        comfy_port=comfy.port,
        data_dir=tmp_path / "studio",
        comfy_output=output,
        workflow_seeds=SEED_WORKFLOWS,
    )
    return TestClient(create_app(site_manifest(settings)))


def test_the_qwen_form_reaches_comfy_through_the_workflow_routes(tmp_path, comfy, output):
    """The seeded Qwen workflow, saved back through the API, runs its form: one prompt for both arms of the
    enhancer switch, the output resolution; seeds and prefixes sent unchanged, internal literals untouched."""
    qwen = "image_qwen_image_2_1_seedvr2_2x"
    with studio(tmp_path, comfy, output) as app:
        seed = app.get(f"/api/workflows/{qwen}").json()
        assert app.put("/api/workflows/qwen-copy", json={"api": seed["api"], "based_on": qwen}).status_code == 200
        controls = {control["key"]: control for control in app.get("/api/workflows/qwen-copy").json()["controls"]}
        assert {key: control["kind"] for key, control in controls.items()} == {
            "459:474/on_false": "text",
            "459:458/seed": "seed",
            "66:54/seed": "seed",
            "13/aspect_ratio": "string",
            "13/megapixels": "float",
            "9/filename_prefix": "string",
            "461/filename_prefix": "string",
        }
        changed = {"459:474/on_false": "a lighthouse in a storm", "13/aspect_ratio": "3:2 (Photo)", "13/megapixels": 0.5}
        values = {key: control["default"] for key, control in controls.items()} | changed  # what the form sends
        answer = app.post("/api/jobs", json={"workflow": "qwen-copy", "values": values})
        assert answer.status_code == 201, answer.text
        job = wait_for(app, answer.json()["id"], "submitted")
    sent = comfy.submitted[job["provider_job_id"]]
    prompt, api = sent["prompt"], seed["api"]
    for key, value in values.items():
        node, _, field = key.rpartition("/")
        assert prompt[node]["inputs"][field] == value
    assert prompt["459:471"]["inputs"]["prompt"] == "a lighthouse in a storm"
    assert prompt["459:458"]["inputs"]["seed"] == api["459:458"]["inputs"]["seed"]
    assert prompt["461"]["inputs"]["filename_prefix"] == "studio/qwen21/base"
    assert {node: prompt[node] for node in ("459:475", "500")} == {node: api[node] for node in ("459:475", "500")}
    assert job["parameters"] == values
    graph = json.dumps(sent["extra_data"]["extra_pnginfo"]["workflow"])
    assert "a lighthouse in a storm" in graph and json.dumps(api["459:471"]["inputs"]["prompt"]) not in graph


def wait_for(app: TestClient, job_id: str, state: str, timeout_s: float = 15) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        job = app.get(f"/api/jobs/{job_id}").json()
        if job["state"] == state:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} stayed {job['state']}, expected {state}")


def run_ltx(app: TestClient, **values) -> dict:
    answer = app.post("/api/jobs", json={"workflow": LTX, "values": {PROMPT_KEY: "a red fox at dawn", **values}})
    assert answer.status_code == 201, answer.text
    return answer.json()


def video_output(output: Path, name: str = "LTX_00001_.mp4", content: bytes = b"\x00\x00\x00\x18ftypmp42") -> dict:
    (output / "video" / name).write_bytes(content)
    return {"75": {"images": [{"filename": name, "subfolder": "video", "type": "output"}], "animated": [True]}}


def test_submitted_job_survives_a_studio_restart_and_takes_comfys_final_state(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app:
        job = run_ltx(app, **{SEED_KEY: -1})
    assert job["state"] == "submitted" and job["provider"] == "comfyui"
    [(prompt_id, sent)] = comfy.submitted.items()
    assert job["provider_job_id"] == prompt_id
    assert sent["prompt"]["267:266"]["inputs"]["value"] == "a red fox at dawn"
    seed = sent["prompt"]["267:237"]["inputs"]["noise_seed"]
    assert seed >= 0 and job["seeds"][SEED_KEY] == seed and job["parameters"][SEED_KEY] == -1
    graph = json.dumps(sent["extra_data"]["extra_pnginfo"]["workflow"])
    assert "a red fox at dawn" in graph and str(seed) in graph  # the editor graph shows what ran

    comfy.start(prompt_id)  # Studio is down while ComfyUI runs and finishes the job
    comfy.finish(prompt_id, video_output(output))

    with studio(tmp_path, comfy, output) as app:
        done = wait_for(app, job["id"], "succeeded")
        video = app.get(f"/api/jobs/{job['id']}/assets/0")
        part = app.get(f"/api/jobs/{job['id']}/assets/0", headers={"range": "bytes=4-7"})
    content = (output / "video" / "LTX_00001_.mp4").read_bytes()
    assert done["assets"] == [
        {
            "path": "video/LTX_00001_.mp4",
            "media_type": "video/mp4",
            "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    ]
    assert (done["started_at"], done["finished_at"]) == ("2026-12-19T17:06:40Z", "2026-12-19T17:07:32Z")
    assert (video.status_code, video.content, video.headers["content-type"]) == (200, content, "video/mp4")
    assert (part.status_code, part.content) == (206, b"ftyp")
    assert len(comfy.submitted) == 1  # reconciling never resubmits


def test_live_progress_and_success_arrive_over_comfys_websocket(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app, app.websocket_connect("/ws/jobs") as events:
        job = run_ltx(app)
        prompt_id = job["provider_job_id"]
        comfy.wait_for_client(CLIENT_ID)  # ComfyUI drops messages for a client that is not connected yet
        comfy.start(prompt_id)
        states = []
        while not (event := json.loads(events.receive_text()))["progress"]:
            states.append(event["state"])
        running = event
        comfy.finish(prompt_id, video_output(output))
        done = wait_for(app, job["id"], "succeeded")
    assert list(dict.fromkeys(states)) == ["queued", "submitted", "running"]  # the queue may report running first
    assert running["state"] == "running" and running["started_at"] == "2026-12-19T17:06:40Z"
    total = len(comfy.submitted[prompt_id]["prompt"])
    assert running["progress"] == {
        "node": "267:219",
        "label": "SamplerCustomAdvanced",
        "value": 3,
        "max": 8,
        "rate": None,
        "done": 0,
        "total": total,
        "fraction": 3 / 8 / total,
    }
    assert done["progress"] is None and done["assets"][0]["path"] == "video/LTX_00001_.mp4"


def test_a_prompt_queued_from_comfyuis_own_page_runs_as_a_studio_job_with_its_progress(tmp_path, comfy, output):
    """ComfyUI tells only the page that queued a prompt how it progresses; that page talks to ComfyUI through
    Studio's `/comfy/` relay, which is where Studio reads the progress, while the queue says the job exists. The page
    can hear of its prompt running before Studio's next look at the queue: what it heard is not lost."""
    page = "comfyui-page"
    with studio(tmp_path, comfy, output) as app, app.websocket_connect(f"/comfy/ws?clientId={page}") as relay:
        api = app.get(f"/api/workflows/{LTX}").json()["api"]
        comfy.wait_for_client(CLIENT_ID)
        comfy.wait_for_client(page)
        while comfy.queue_reads < 2:  # Studio looks at the queue once connected, and again on ComfyUI's hello status
            time.sleep(0.01)
        prompt_id = comfy.queue_from(page, api, {"id": "page-graph", "nodes": []}, False, created_ms=1_797_699_990_000)
        comfy.start(prompt_id, to=page, announce=False)  # its sampler 267:219 reports steps first
        first, second = [node for node in api if node != "267:219"][:2]
        comfy.send("execution_cached", page, prompt_id=prompt_id, nodes=[first])
        comfy.send("executing", page, prompt_id=prompt_id, node=second)
        comfy.send("progress", page, prompt_id=prompt_id, node=second, value=2, max=4)
        while (message := json.loads(relay.receive_text()))["type"] != "progress" or message["data"]["value"] != 2:
            pass  # the page gets every message it would get from ComfyUI directly
        assert app.get("/api/jobs").json() == []  # Studio has not looked at the queue yet
        comfy.send("status", status={})
        deadline = time.monotonic() + 10
        while not (adopted := app.get("/api/jobs").json()) or (adopted[0]["progress"] or {}).get("value") != 2:
            assert time.monotonic() < deadline, f"Studio never took in the page's prompt and its progress: {adopted}"
            time.sleep(0.05)
        [job] = adopted
        running = app.get(f"/api/jobs/{job['id']}").json()
        comfy.finish(prompt_id, video_output(output), to=page)
        done = wait_for(app, job["id"], "succeeded")
    total = len(api)
    assert (job["origin"], job["provider_job_id"], job["workflow"]) == ("comfyui", prompt_id, None)
    assert job["submitted_at"] == "2026-12-19T17:06:30Z"
    assert running["state"] == "running" and running["started_at"] == "2026-12-19T17:06:40Z"
    assert running["has_graph"] is True and running["prompt"] == api
    # The cached node and the sampler that ran before this node are done; this node is halfway through its steps.
    assert (running["progress"]["node"], running["progress"]["done"], running["progress"]["total"]) == (second, 2, total)
    assert running["progress"]["fraction"] == (2 + 2 / 4) / total
    assert done["assets"][0]["path"] == "video/LTX_00001_.mp4"
    assert list(comfy.submitted) == [prompt_id]  # Studio took the job in; it never queued it again


def test_a_run_comfyui_answers_from_its_cache_shows_in_studio_though_it_never_showed_queued(tmp_path, comfy, output):
    """With every node cached, ComfyUI finishes a prompt within milliseconds, before Studio looks at its queue. A
    prompt that ended before Studio started is ComfyUI's past, not taken in."""
    page = "comfyui-page"
    graph = {"id": "page-graph", "nodes": []}
    api = json.loads((SEED_WORKFLOWS / f"{LTX}.api.json").read_text(encoding="utf-8"))
    earlier = comfy.queue_from(page, api, graph, announce=False, created_ms=int(time.time() * 1000) - 60_000)
    comfy.start(earlier, announce=False)
    comfy.finish(earlier, video_output(output, "LTX_00001_.mp4"))
    with studio(tmp_path, comfy, output) as app:
        comfy.wait_for_client(CLIENT_ID)
        while comfy.queue_reads < 2:  # Studio looks at the queue once connected, and again on ComfyUI's hello status
            time.sleep(0.01)
        cached = comfy.queue_from(page, api, graph, announce=False)
        comfy.start(cached, to=page, announce=False)
        comfy.finish(cached, video_output(output, "LTX_00001_.mp4"), to=page)  # tells every client the queue changed
        deadline = time.monotonic() + 10
        while not (jobs := app.get("/api/jobs").json()) or jobs[0]["state"] != "succeeded":
            assert time.monotonic() < deadline, f"the cached run never showed in Studio: {jobs}"
            time.sleep(0.05)
        comfy.send("status", status={})  # a later queue change takes nothing in twice
        time.sleep(0.3)
        jobs = app.get("/api/jobs").json()
    assert [(job["provider_job_id"], job["origin"], job["state"]) for job in jobs] == [(cached, "comfyui", "succeeded")]
    assert jobs[0]["assets"][0]["path"] == "video/LTX_00001_.mp4"
    assert jobs[0]["started_at"] == "2026-12-19T17:06:40Z" and jobs[0]["finished_at"] == "2026-12-19T17:07:32Z"


def test_comfy_restart_mid_job_ends_it_interrupted_without_resubmitting(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app:
        job = run_ltx(app)
        comfy.start(job["provider_job_id"])
        wait_for(app, job["id"], "running")
        comfy.restart()
        interrupted = wait_for(app, job["id"], "interrupted")
    assert "restarted" in interrupted["error"]
    assert comfy.submitted == {}


def test_assets_answer_404_409_410_and_never_leave_the_output_root(tmp_path, comfy, output):
    outside = tmp_path / "secret.mp4"
    outside.write_bytes(b"secret")
    (output / "video" / "link.mp4").symlink_to(outside)
    with studio(tmp_path, comfy, output) as app:
        assert app.get("/api/jobs/nope/assets/0").status_code == 404
        job = run_ltx(app)
        prompt_id = job["provider_job_id"]
        assert app.get(f"/api/jobs/{job['id']}/assets/0").status_code == 409
        comfy.start(prompt_id)
        outputs = video_output(output)
        outputs["76"] = {"images": [{"filename": "secret.mp4", "subfolder": "..", "type": "output"}]}
        outputs["77"] = {"images": [{"filename": "link.mp4", "subfolder": "video", "type": "output"}]}
        comfy.finish(prompt_id, outputs)
        done = wait_for(app, job["id"], "succeeded")
        assert [asset["path"] for asset in done["assets"]] == ["video/LTX_00001_.mp4"]  # both escapes refused
        assert app.get(f"/api/jobs/{job['id']}/assets/0").status_code == 200
        assert app.get(f"/api/jobs/{job['id']}/assets/1").status_code == 404
        (output / "video" / "LTX_00001_.mp4").unlink()
        assert app.get(f"/api/jobs/{job['id']}/assets/0").status_code == 410


def test_cancel_drops_a_queued_job_and_interrupts_a_running_one(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app:
        queued, running = run_ltx(app), run_ltx(app)
        comfy.pending.reverse()  # the second job runs first
        comfy.start(running["provider_job_id"])
        wait_for(app, running["id"], "running")
        assert app.post(f"/api/jobs/{queued['id']}/cancel").json()["state"] == "cancelled"
        assert app.post(f"/api/jobs/{running['id']}/cancel").json()["cancel_requested"] is True
        comfy.interrupt_running(running["provider_job_id"])
        cancelled = wait_for(app, running["id"], "cancelled")
        assert app.post(f"/api/jobs/{queued['id']}/cancel").status_code == 409
    assert comfy.pending == [] and comfy.interrupted == [running["provider_job_id"]]
    assert cancelled["error"] is None and cancelled["finished_at"] == "2026-12-19T17:06:50Z"


def test_failures_keep_comfys_own_explanation(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app:
        job = run_ltx(app)
        comfy.start(job["provider_job_id"])
        comfy.finish(
            job["provider_job_id"],
            error={"node_id": "267:215", "node_type": "SamplerCustomAdvanced", "exception_message": "CUDA out of memory"},
        )
        failed = wait_for(app, job["id"], "failed")
        comfy.reject = {
            "error": {"message": "Prompt outputs failed validation"},
            "node_errors": {
                "75": {"class_type": "SaveVideo", "errors": [{"message": "Required input is missing", "details": "video"}]}
            },
        }
        rejected = run_ltx(app)
    assert failed["error"] == "SamplerCustomAdvanced 267:215: CUDA out of memory"
    assert rejected["state"] == "failed"
    assert rejected["error"] == "Prompt outputs failed validation; SaveVideo 75: Required input is missing (video)"


def test_rerun_submits_the_same_request_with_fresh_random_seeds(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app:
        first = run_ltx(app, **{SEED_KEY: -1})
        again = app.post(f"/api/jobs/{first['id']}/rerun")
    assert again.status_code == 201
    second = again.json()
    assert second["id"] != first["id"] and second["parameters"] == first["parameters"]
    assert second["prompt"]["267:266"]["inputs"]["value"] == "a red fox at dawn"
    assert second["seeds"][SEED_KEY] != first["seeds"][SEED_KEY]
    assert second["seeds"]["267:216/noise_seed"] == first["seeds"]["267:216/noise_seed"] == 42
    assert len(comfy.submitted) == 2


def test_open_in_comfy_stores_the_jobs_graph_where_comfyui_opens_it(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app:
        job = run_ltx(app)
        answer = app.post(f"/api/jobs/{job['id']}/open-in-comfy")
        raw = app.post("/api/jobs", json={"prompt": {"1": {"class_type": "SaveImage", "inputs": {"filename_prefix": "x"}}}})
        no_graph = app.post(f"/api/jobs/{raw.json()['id']}/open-in-comfy")
    assert answer.json() == {"url": "/comfy/?workflows=studio-open"}
    [(path, content)] = comfy.userdata.items()
    assert path == f"workflows/studio-open/{LTX}-{job['id'][:8]}.json"
    assert "a red fox at dawn" in content.decode()
    assert raw.json()["workflow"] is None and no_graph.status_code == 409


def test_workflow_library_lists_seeds_and_refuses_editor_only_uploads(tmp_path, comfy, output):
    editor_only = json.loads((SEED_WORKFLOWS / f"{LTX}.json").read_text(encoding="utf-8"))
    api = {"1": {"class_type": "SaveImage", "inputs": {"filename_prefix": "mine", "images": ["2", 0]}}}
    with studio(tmp_path, comfy, output) as app:
        names = [workflow["name"] for workflow in app.get("/api/workflows").json()]
        refused = app.put("/api/workflows/mine", json={"api": editor_only})
        saved = app.put("/api/workflows/mine", json={"api": api})
        derived = app.put("/api/workflows/fox", json={"api": run_ltx(app)["prompt"], "based_on": LTX})
        page = app.get(f"/workflows/{LTX}")
    assert names == ["image_qwen_image_2_1_seedvr2_2x", "video_ltx2_3_t2v", "video_wan2_2_14B_t2v"]
    assert refused.status_code == 422 and "Workflow → Export (API)" in refused.json()["detail"]
    assert saved.status_code == 200 and saved.json()["controls"][0]["key"] == "1/filename_prefix"
    assert derived.json()["has_graph"] is True  # a prompt edited from a library workflow keeps its graph
    assert page.status_code == 200


def test_a_montage_is_listed_however_many_file_analyses_ran_after_it(tmp_path, comfy, output):
    store = JobStore(tmp_path / "studio" / "jobs.sqlite3")
    montage = store.put(Job(provider="production", state="succeeded", prompt={}))
    failed = store.put(Job(provider="render", state="failed", prompt={}))
    for _ in range(3):
        store.put(Job(provider="analysis", state="succeeded", prompt={}))
    store.close()
    with studio(tmp_path, comfy, output) as app:

        def listed(query: str) -> list[str]:
            return [job["id"] for job in app.get(f"/api/jobs?{query}").json()]

        assert montage.id not in listed("limit=3")
        assert listed("limit=3&provider=production") == [montage.id]
        assert listed("provider=production&provider=render") == [failed.id, montage.id]
        assert listed("provider=production&provider=render&state=succeeded") == [montage.id]


def test_job_api_refuses_other_sites(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app:
        answer = app.post("/api/jobs", json={"workflow": LTX}, headers={"origin": "https://attacker.example"})
        listing = app.get("/api/jobs", headers={"sec-fetch-site": "cross-site"})
    assert (answer.status_code, listing.status_code) == (403, 403)
    assert comfy.submitted == {}


def test_stopping_outlasts_a_task_that_absorbs_one_cancel():
    """Before Python 3.11, httpx (through anyio) can absorb a cancel; Studio's shutdown then waited forever on a job
    monitor that carried on, which hung the suite on Python 3.10."""

    async def absorbs_the_first_cancel() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass  # what such a library does to the caller's cancel
        await asyncio.sleep(3600)

    async def scenario() -> asyncio.Task:
        task = asyncio.create_task(absorbs_the_first_cancel())
        await asyncio.sleep(0)
        await stop_tasks(task, None)
        return task

    assert asyncio.run(asyncio.wait_for(scenario(), 5)).cancelled()
