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

"""Paid Higgsfield jobs through the shipped site: real store and budget, Higgsfield faked at its HTTP boundary."""

import hashlib
import logging
import socket
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path
from threading import Thread

import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from bundle.studio import StudioSettings, service
from bundle.website.core import create_app
from bundle.website.sites.studio import site_manifest

SOUL = "higgsfield-ai/soul/v2/standard"
WAN = "alibaba/wan-3.0/text-to-video"
KEY_ID, KEY_SECRET = "hf-key-id-7c1e", "hf-secret-93a0b6d2"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24


class FakeHiggsfield:
    """Higgsfield's API on a loopback port: estimate, submit with idempotency keys, status, cancel, and the files it
    serves outputs from. Every call is recorded with the headers it carried."""

    def __init__(self) -> None:
        self.price = "0.01"
        self.estimate_answer: dict | None = None  # answer this instead of a price
        self.estimates: list[tuple[str, dict]] = []
        self.submits: list[dict] = []  # every POST to a model endpoint
        self.requests: dict[str, dict] = {}
        self.keys: dict[str, str] = {}
        self.files: dict[str, bytes] = {}
        self.file_headers: list[dict] = []
        self.lose_next_answer = False  # accept the next submit but answer 500, as a lost response
        self.no_credits = False
        routes = [
            Route("/estimate/{model:path}", self._estimate, methods=["POST"]),
            Route("/requests/{request_id}/status", self._status),
            Route("/requests/{request_id}/cancel", self._cancel, methods=["POST"]),
            Route("/files/{name}", self._file),
            Route("/{model:path}", self._submit, methods=["POST"]),
        ]
        self.server = uvicorn.Server(uvicorn.Config(Starlette(routes=routes), log_level="warning"))
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        self.thread = Thread(target=self.server.run, kwargs={"sockets": [listener]}, daemon=True)
        self.thread.start()
        while not self.server.started:
            self.thread.join(0.01)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)

    @staticmethod
    def _authorized(request: Request) -> bool:
        return request.headers.get("authorization") == f"Key {KEY_ID}:{KEY_SECRET}"

    async def _estimate(self, request: Request) -> Response:
        if not self._authorized(request):
            return JSONResponse({"detail": "Invalid credentials"}, status_code=401)
        self.estimates.append((request.path_params["model"], await request.json()))
        return JSONResponse(self.estimate_answer or {"type": "estimate", "usd": self.price})

    async def _submit(self, request: Request) -> Response:
        if not self._authorized(request):
            return JSONResponse({"detail": "Invalid credentials"}, status_code=401)
        key, body = request.headers.get("idempotency-key"), await request.json()
        self.submits.append({"model": request.path_params["model"], "body": body, "key": key})
        if self.no_credits:
            return JSONResponse({"detail": "not_enough_credits"}, status_code=403)
        if key not in self.keys:
            request_id = str(uuid.uuid4())
            self.keys[key] = request_id
            self.requests[request_id] = {"status": "queued", "model": request.path_params["model"], "body": body}
        if self.lose_next_answer:
            self.lose_next_answer = False
            return JSONResponse({"detail": "Internal Server Error"}, status_code=500)
        request_id = self.keys[key]
        return JSONResponse({"status": "queued", "request_id": request_id, "status_url": f"{self.url}/x"})

    async def _status(self, request: Request) -> Response:
        if not self._authorized(request):
            return JSONResponse({"detail": "Invalid credentials"}, status_code=401)
        request_id = request.path_params["request_id"]
        if (entry := self.requests.get(request_id)) is None:
            return JSONResponse({"detail": "Not found"}, status_code=404)
        return JSONResponse({"request_id": request_id, **{k: v for k, v in entry.items() if k not in {"model", "body"}}})

    async def _cancel(self, request: Request) -> Response:
        entry = self.requests[request.path_params["request_id"]]
        if entry["status"] != "queued":
            return JSONResponse({"detail": "Request already started"}, status_code=400)
        entry["status"] = "canceled"
        return Response(status_code=202)

    async def _file(self, request: Request) -> Response:
        self.file_headers.append(dict(request.headers))
        return Response(self.files[request.path_params["name"]], media_type="image/png")

    def only_request(self) -> str:
        [request_id] = self.requests
        return request_id

    def end(self, request_id: str, status: str, **fields) -> None:
        self.requests[request_id] = {**self.requests[request_id], "status": status, **fields}

    def complete_with_image(self, request_id: str) -> None:
        self.files["out.png"] = PNG
        self.end(request_id, "completed", images=[{"url": f"{self.url}/files/out.png"}])


@pytest.fixture
def higgsfield():
    fake = FakeHiggsfield()
    yield fake
    fake.stop()


@pytest.fixture
def output(tmp_path) -> Path:
    root = tmp_path / "output"
    root.mkdir()
    return root


def studio(tmp_path: Path, higgsfield: FakeHiggsfield, output: Path, configured: bool = True) -> TestClient:
    """The Studio site as the CLI serves it; ComfyUI is absent (nothing answers its port)."""
    keys = {"higgsfield_key_id": SecretStr(KEY_ID), "higgsfield_key_secret": SecretStr(KEY_SECRET)}
    settings = StudioSettings(
        gpu_command=(sys.executable, "-c", "pass"),
        comfy_port=9,
        data_dir=tmp_path / "studio",
        comfy_output=output,
        workflow_seeds=None,
        higgsfield_url=higgsfield.url,
        higgsfield_poll_s=(0.02, 0.05),
        **(keys if configured else {}),
    )
    return TestClient(create_app(site_manifest(settings)))


def wait_for(app: TestClient, job_id: str, state: str, timeout_s: float = 10) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        job = app.get(f"/api/jobs/{job_id}").json()
        if job["state"] == state:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} stayed {job['state']}, expected {state}")


def switch_on(app: TestClient, **caps) -> None:
    budget = {"paid_enabled": True, "per_job_usd": "2", "daily_usd": "10", "monthly_usd": "50", **caps}
    assert app.put("/api/budget", json=budget).status_code == 200


def paid_job(app: TestClient, prompt: str = "a red fox at dawn") -> dict:
    answer = app.post("/api/jobs", json={"provider": "higgsfield", "model": SOUL, "values": {"prompt": prompt}})
    assert answer.status_code == 201, answer.text
    return answer.json()


def approve(app: TestClient, job: dict, usd: str | None = None):
    return app.post(f"/api/jobs/{job['id']}/approve", json={"usd": usd or job["approval"]["usd"]})


def approved(app: TestClient, higgsfield: FakeHiggsfield) -> dict:
    job = paid_job(app)
    assert approve(app, job).status_code == 200
    return wait_for(app, job["id"], "submitted")


def test_a_paid_job_waits_for_the_owners_approval_and_the_job_api_cannot_give_it(tmp_path, higgsfield, output):
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app)
        job = paid_job(app)
        self_approved = app.post(
            "/api/jobs", json={"provider": "higgsfield", "model": SOUL, "values": {"prompt": "x"}, "approve": True}
        )
        time.sleep(0.2)
        waiting = app.get(f"/api/jobs/{job['id']}").json()
    assert waiting["state"] == "awaiting_approval" and waiting["provider_job_id"] is None
    assert waiting["approval"]["usd"] == "0.01" and waiting["approval"]["fresh"] is True
    assert waiting["approval"]["refusal"] is None
    assert waiting["approval"]["remaining"] == {"per_job": "2", "today": "10", "month": "50"}
    assert waiting["prompt"] == {"prompt": "a red fox at dawn"} and waiting["charge"] is None
    assert self_approved.status_code == 422
    assert higgsfield.estimates == [(SOUL, {"prompt": "a red fox at dawn"})]  # estimating is free
    assert higgsfield.submits == []


WAN_RATES = (
    "Standard self-serve rates in USD per video second: 480p: $0.0375; 720p: $0.0750; 1080p: $0.1500. "
    "Total price = selected rate \u00d7 output duration in seconds."
)


def wan_job(app: TestClient, **values):
    values = {"prompt": "a lighthouse at dawn", "duration": 6, "resolution": "720p", **values}
    return app.post("/api/jobs", json={"provider": "higgsfield", "model": WAN, "values": values})


def test_a_wan_job_is_priced_at_its_resolutions_rate_per_second_and_approved_at_that_price(tmp_path, higgsfield, output):
    higgsfield.estimate_answer = {"type": "description", "pricing_description": WAN_RATES}
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app)
        job = wan_job(app)
        assert job.status_code == 201, job.text
        assert job.json()["approval"]["usd"] == "0.4500"  # $0.0750 x 6 s
        assert approve(app, job.json()).status_code == 200
        submitted = wait_for(app, job.json()["id"], "submitted")
    assert submitted["charge"]["usd"] == "0.4500"
    assert higgsfield.submits[0]["body"] == {"prompt": "a lighthouse at dawn", "duration": 6, "resolution": "720p"}


@pytest.mark.parametrize(
    "answer",
    [
        {"type": "description", "pricing_description": "Priced per token; see the model page."},
        {"type": "description", "pricing_description": WAN_RATES.replace("720p: $0.0750; ", "")},
        {"type": "estimate", "credits": "1.0"},
    ],
    ids=["unknown-form", "resolution-not-listed", "no-usd"],
)
def test_an_estimate_without_a_readable_price_creates_no_job(tmp_path, higgsfield, output, answer):
    higgsfield.estimate_answer = answer
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app)
        refused = wan_job(app)
        listed = app.get("/api/jobs").json()
    assert refused.status_code == 502 and "no readable price" in refused.json()["detail"]
    assert listed == [] and higgsfield.submits == []


def test_the_switch_off_refuses_every_paid_submit(tmp_path, higgsfield, output):
    with studio(tmp_path, higgsfield, output) as app:
        job = paid_job(app)
        refused = approve(app, job)
        budget = app.get("/api/budget").json()
        still = app.get(f"/api/jobs/{job['id']}").json()
    assert refused.status_code == 403 and "switched off" in refused.json()["detail"]
    assert still["state"] == "awaiting_approval" and "switched off" in still["approval"]["refusal"]
    assert budget["budget"]["paid_enabled"] is False and budget["ledger"] == []
    assert higgsfield.submits == []


def test_each_cap_admits_a_job_at_its_edge_and_refuses_one_past_it(tmp_path, higgsfield, output):
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app, per_job_usd="0.01", daily_usd="0.02", monthly_usd="50")
        higgsfield.price = "0.011"
        over_job = approve(app, paid_job(app))
        higgsfield.price = "0.01"
        at_job, at_day = approve(app, paid_job(app)), approve(app, paid_job(app))  # 0.01 + 0.01 = today's cap
        over_day = approve(app, paid_job(app))
        switch_on(app, per_job_usd="0.01", daily_usd="1", monthly_usd="0.03")
        at_month, over_month = approve(app, paid_job(app)), approve(app, paid_job(app))
        budget = app.get("/api/budget").json()
    assert over_job.status_code == 403 and "per-job cap" in over_job.json()["detail"]
    assert (at_job.status_code, at_day.status_code) == (200, 200)
    assert over_day.status_code == 403 and "today's cap" in over_day.json()["detail"]
    assert at_month.status_code == 200
    assert over_month.status_code == 403 and "this month's cap" in over_month.json()["detail"]
    assert budget["spend"] == {"today": "0.03", "month": "0.03"}
    assert [entry["state"] for entry in budget["ledger"]] == ["reserved"] * 3
    assert len(higgsfield.submits) == 3


@pytest.mark.parametrize(
    ("ending", "state", "ledger", "error"),
    [
        ("completed", "succeeded", "settled", None),
        ("failed", "failed", "released", "Higgsfield reported the generation failed."),
        ("nsfw", "failed", "released", service.MODERATED),
        ("canceled", "cancelled", "released", None),
        ("gone", "interrupted", "released", service.LOST_BY_HIGGSFIELD),
    ],
)
def test_the_reservation_settles_on_success_and_is_released_on_every_other_end(
    tmp_path, higgsfield, output, ending, state, ledger, error
):
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app)
        job = approved(app, higgsfield)
        reserved = app.get("/api/budget").json()
        request_id = higgsfield.only_request()
        higgsfield.end(request_id, "in_progress")
        wait_for(app, job["id"], "running")
        if ending == "completed":
            higgsfield.complete_with_image(request_id)
        elif ending == "gone":
            del higgsfield.requests[request_id]
        else:
            higgsfield.end(request_id, ending)
        done = wait_for(app, job["id"], state)
        after = app.get("/api/budget").json()
        asset = app.get(f"/api/jobs/{job['id']}/assets/0")
    assert reserved["ledger"][0]["state"] == "reserved" and reserved["spend"]["today"] == "0.01"
    assert done["provider_job_id"] == request_id and done["error"] == error
    assert done["charge"]["state"] == after["ledger"][0]["state"] == ledger
    assert after["spend"]["today"] == ("0.01" if ledger == "settled" else "0")
    assert [submit["key"] for submit in higgsfield.submits] == [job["id"]]  # the idempotency key is the job id
    if ending == "completed":
        relative = f"higgsfield/{job['id']}/0.png"
        assert done["assets"] == [
            {"path": relative, "media_type": "image/png", "size": len(PNG), "sha256": hashlib.sha256(PNG).hexdigest()}
        ]
        assert (output / relative).read_bytes() == PNG
        assert (asset.status_code, asset.content) == (200, PNG)
        assert "authorization" not in higgsfield.file_headers[0]  # the key never goes to the file host
    else:
        assert done["assets"] == [] and asset.status_code == 409


def test_a_restart_mid_job_follows_the_request_without_resubmitting(tmp_path, higgsfield, output):
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app)
        job = approved(app, higgsfield)
    request_id = higgsfield.only_request()
    higgsfield.complete_with_image(request_id)  # Studio is down while Higgsfield finishes the job
    with studio(tmp_path, higgsfield, output) as app:
        done = wait_for(app, job["id"], "succeeded")
        charge = app.get("/api/budget").json()["ledger"]
    assert done["provider_job_id"] == request_id and done["assets"][0]["size"] == len(PNG)
    assert [entry["state"] for entry in charge] == ["settled"]
    assert len(higgsfield.submits) == 1


def test_an_unanswered_submit_is_repeated_under_the_job_id_and_starts_nothing_new(tmp_path, higgsfield, output):
    higgsfield.lose_next_answer = True
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app)
        job = paid_job(app)
        assert approve(app, job).status_code == 200
        submitted = wait_for(app, job["id"], "submitted")
    assert [submit["key"] for submit in higgsfield.submits] == [job["id"], job["id"]]
    assert submitted["provider_job_id"] == higgsfield.only_request()  # one request, the original


def test_a_request_higgsfield_lost_while_studio_was_down_is_interrupted_and_released(tmp_path, higgsfield, output):
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app)
        job = approved(app, higgsfield)
    higgsfield.requests.clear()  # expired or deleted at Higgsfield
    with studio(tmp_path, higgsfield, output) as app:
        lost = wait_for(app, job["id"], "interrupted")
    assert lost["error"] == service.LOST_BY_HIGGSFIELD and lost["charge"]["state"] == "released"
    assert len(higgsfield.submits) == 1


def test_cancel_refunds_a_queued_request_and_is_a_conflict_once_higgsfield_started(tmp_path, higgsfield, output):
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app)
        waiting = paid_job(app)
        never_sent = app.post(f"/api/jobs/{waiting['id']}/cancel").json()
        queued = approved(app, higgsfield)
        cancelled = app.post(f"/api/jobs/{queued['id']}/cancel").json()
        started = approved(app, higgsfield)
        higgsfield.end(started["provider_job_id"], "in_progress")
        wait_for(app, started["id"], "running")
        conflict = app.post(f"/api/jobs/{started['id']}/cancel")
        running = app.get(f"/api/jobs/{started['id']}").json()
    assert never_sent["state"] == "cancelled" and never_sent["charge"] is None
    assert cancelled["state"] == "cancelled" and cancelled["charge"]["state"] == "released"
    assert higgsfield.requests[queued["provider_job_id"]]["status"] == "canceled"
    assert conflict.status_code == 409 and "can no longer be cancelled" in conflict.json()["detail"]
    assert running["state"] == "running" and running["charge"]["state"] == "reserved"


def test_a_stale_estimate_is_asked_again_and_a_changed_price_needs_a_new_approval(tmp_path, higgsfield, output, monkeypatch):
    monkeypatch.setattr(service, "QUOTE_TTL", timedelta(0))
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app)
        job = paid_job(app)
        higgsfield.price = "0.02"
        changed = approve(app, job, "0.01")
        accepted = approve(app, job, "0.02")
    assert changed.status_code == 409 and "now $0.02" in changed.json()["detail"]
    assert accepted.status_code == 200 and accepted.json()["charge"]["usd"] == "0.02"
    assert len(higgsfield.submits) == 1


def test_no_credit_left_fails_the_job_and_releases_its_reservation(tmp_path, higgsfield, output):
    higgsfield.no_credits = True
    with studio(tmp_path, higgsfield, output) as app:
        switch_on(app)
        job = paid_job(app)
        approve(app, job)
        failed = wait_for(app, job["id"], "failed")
    assert "not_enough_credits" in failed["error"] and failed["charge"]["state"] == "released"


def test_without_a_key_higgsfield_is_not_configured_and_nothing_is_sent(tmp_path, higgsfield, output):
    with studio(tmp_path, higgsfield, output, configured=False) as app:
        models = app.get("/api/models").json()["higgsfield"]
        refused = app.post("/api/jobs", json={"provider": "higgsfield", "model": SOUL, "values": {"prompt": "x"}})
        budget = app.get("/api/budget").json()
    assert models["configured"] is False and models["models"][0]["slug"] == SOUL
    assert refused.status_code == 503 and "Higgsfield not configured" in refused.json()["detail"]
    assert budget["configured"] is False
    assert higgsfield.estimates == [] and higgsfield.submits == []


class Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def test_credentials_never_appear_in_logs_pages_or_api_answers(tmp_path, higgsfield, output):
    collect = Collect()
    loggers = [logging.getLogger(name) for name in ("", "bundle", "httpx", "httpcore", "uvicorn")]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.addHandler(collect)
        logger.setLevel(logging.DEBUG)
    answers = []
    try:
        with studio(tmp_path, higgsfield, output) as app:
            switch_on(app)
            job = approved(app, higgsfield)
            higgsfield.complete_with_image(job["provider_job_id"])
            wait_for(app, job["id"], "succeeded")
            failing = paid_job(app)
            higgsfield.no_credits = True
            approve(app, failing)
            wait_for(app, failing["id"], "failed")
            for path in ["/", "/jobs", "/budget", "/workflows", f"/models/{SOUL}", f"/jobs/{job['id']}"]:
                answers.append(app.get(path))
            for path in ["/api/jobs", f"/api/jobs/{job['id']}", f"/api/jobs/{failing['id']}", "/api/budget"]:
                answers.append(app.get(path))
            answers.append(app.get("/api/models"))
    finally:
        for logger, level in zip(loggers, levels, strict=True):
            logger.removeHandler(collect)
            logger.setLevel(level)
    seen = "\n".join([answer.text for answer in answers] + collect.lines)
    assert collect.lines and [answer.status_code for answer in answers] == [200] * 11
    assert KEY_ID not in seen and KEY_SECRET not in seen
