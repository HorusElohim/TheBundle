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

"""Storyboards through the shipped site: real stores, real HTTP to the pages and API, shots submitted through the job
service to a stand-in ComfyUI on loopback."""

from pathlib import Path

import pytest
from test_jobs import LTX, PROMPT_KEY, SEED_KEY, FakeComfy, studio, video_output, wait_for

FOX, BOAT = "a red fox at dawn", "a boat in the fog"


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


def board_with_two_shots(app) -> dict:
    board = app.post("/api/storyboards", json={"name": "  Opening  "})
    assert board.status_code == 201, board.text
    board_id = board.json()["id"]
    for title, prompt in (("Fox", FOX), ("Boat", BOAT)):
        shot = {"title": title, "notes": "", "workflow": LTX, "values": {PROMPT_KEY: prompt, SEED_KEY: -1}}
        answer = app.post(f"/api/storyboards/{board_id}/shots", json=shot)
        assert answer.status_code == 201, answer.text
    return answer.json()


def test_a_board_keeps_its_name_shots_and_explicit_order_across_a_studio_restart(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app:
        board = board_with_two_shots(app)
        fox, boat = (shot["id"] for shot in board["shots"])
        reordered = app.put(f"/api/storyboards/{board['id']}/order", json={"shots": [boat, fox]})
        renamed = app.patch(f"/api/storyboards/{board['id']}", json={"name": "Opening sequence"})
        edited = app.put(
            f"/api/storyboards/{board['id']}/shots/{fox}",
            json={"title": "Fox, closer", "notes": "push in", "workflow": LTX, "values": {PROMPT_KEY: FOX + ", close"}},
        )
        page = app.get("/storyboards")
    assert reordered.status_code == 200 and [shot["id"] for shot in reordered.json()["shots"]] == [boat, fox]
    assert renamed.json()["name"] == "Opening sequence" and edited.status_code == 200
    assert page.status_code == 200 and 'href="/storyboards"' in page.text  # reachable from Studio's navigation

    with studio(tmp_path, comfy, output) as app:
        listed = app.get("/api/storyboards").json()
        reopened = app.get(f"/api/storyboards/{board['id']}").json()
        editor = app.get(f"/storyboards/{board['id']}")
    assert [(item["id"], item["name"], item["shots"]) for item in listed] == [(board["id"], "Opening sequence", 2)]
    assert [shot["title"] for shot in reopened["shots"]] == ["Boat", "Fox, closer"]
    assert reopened["shots"][1]["values"] == {PROMPT_KEY: FOX + ", close"} and reopened["shots"][1]["notes"] == "push in"
    assert editor.status_code == 200
    assert comfy.submitted == {}  # planning a board submits nothing


def test_a_shot_is_submitted_and_retried_through_the_job_service_and_keeps_every_attempts_output(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app:
        board = board_with_two_shots(app)
        shot = board["shots"][0]
        submit = f"/api/storyboards/{board['id']}/shots/{shot['id']}/jobs"
        first = app.post(submit)
        assert first.status_code == 201, first.text
        first = first.json()
        comfy.start(first["provider_job_id"])
        comfy.finish(first["provider_job_id"], video_output(output, "LTX_00001_.mp4", b"first"))
        wait_for(app, first["id"], "succeeded")
        retry = app.post(submit).json()  # a retry is the shot submitted again
        comfy.start(retry["provider_job_id"])
        comfy.finish(retry["provider_job_id"], video_output(output, "LTX_00002_.mp4", b"second"))
        wait_for(app, retry["id"], "succeeded")
        rerun = app.post(f"/api/jobs/{first['id']}/rerun").json()  # Re-run from the job page stays with the shot

    with studio(tmp_path, comfy, output) as app:
        attempts = app.get(f"/api/storyboards/{board['id']}").json()["shots"][0]["attempts"]
        outputs = [app.get(f"/api/jobs/{attempt['id']}/assets/0").content for attempt in attempts[:2]]
        other = app.get(f"/api/storyboards/{board['id']}").json()["shots"][1]["attempts"]
    assert [attempt["id"] for attempt in attempts] == [first["id"], retry["id"], rerun["id"]]  # oldest first
    assert [attempt["shot"] for attempt in attempts] == [shot["id"]] * 3 and other == []
    assert [attempt["state"] for attempt in attempts[:2]] == ["succeeded", "succeeded"]
    assert outputs == [b"first", b"second"]  # the retry kept the earlier result
    assert attempts[0]["assets"][0]["path"] == "video/LTX_00001_.mp4" and attempts[0]["assets"][0]["sha256"]
    sent = [body["prompt"] for body in comfy.submitted.values()]
    assert [prompt["267:266"]["inputs"]["value"] for prompt in sent] == [FOX] * 3
    assert len({prompt["267:237"]["inputs"]["noise_seed"] for prompt in sent}) == 3  # each attempt draws its seed


def test_refusals_say_what_is_wrong(tmp_path, comfy, output):
    with studio(tmp_path, comfy, output) as app:
        board = board_with_two_shots(app)
        base, [fox, boat] = f"/api/storyboards/{board['id']}", [shot["id"] for shot in board["shots"]]
        blank = app.post(f"{base}/shots", json={"title": "Later"}).json()["shots"][-1]["id"]
        answers = {
            "unnamed board": app.post("/api/storyboards", json={"name": "   "}),
            "unknown board": app.get("/api/storyboards/nope"),
            "unknown shot": app.post(f"{base}/shots/nope/jobs"),
            "unknown workflow": app.put(f"{base}/shots/{fox}", json={"title": "x", "workflow": "nope"}),
            "unknown input": app.put(f"{base}/shots/{fox}", json={"title": "x", "workflow": LTX, "values": {"1/x": 2}}),
            "bad seed": app.put(f"{base}/shots/{fox}", json={"title": "x", "workflow": LTX, "values": {SEED_KEY: "a"}}),
            "partial order": app.put(f"{base}/order", json={"shots": [fox]}),
            "repeated order": app.put(f"{base}/order", json={"shots": [fox, fox, boat]}),
            "no workflow": app.post(f"{base}/shots/{blank}/jobs"),
            "cross-site": app.post(f"{base}/shots/{fox}/jobs", headers={"origin": "https://attacker.example"}),
        }
        removed = app.delete(f"{base}/shots/{blank}")
        kept = app.get(base).json()
    status = {reason: answer.status_code for reason, answer in answers.items()}
    assert status == {
        "unnamed board": 422,
        "unknown board": 404,
        "unknown shot": 404,
        "unknown workflow": 404,
        "unknown input": 422,
        "bad seed": 422,
        "partial order": 409,
        "repeated order": 409,
        "no workflow": 409,
        "cross-site": 403,
    }
    assert "Unknown inputs for this workflow: 1/x" in answers["unknown input"].json()["detail"]
    assert "Choose a workflow" in answers["no workflow"].json()["detail"]
    assert removed.status_code == 200 and [shot["id"] for shot in kept["shots"]] == [fox, boat]
    assert kept["shots"][0]["title"] == "Fox"  # a refused edit changes nothing
    assert comfy.submitted == {}
