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

"""The Portalis page through the shipped site, with the stand-in receiver of `test_montage.py`; two real Studios exchange
files in `test_exchange_portalis.py`."""

import logging
from pathlib import Path

from test_montage import FRESH_LINK, LINK, ready, studio, until

from bundle.studio.exchange import BINDING_PHASES, NOT_CONFIGURED, RECEIVE_ONLY
from bundle.studio.jobs import Asset, Job, JobStore

KEY = "a" * 40


def collection(app, key: str = KEY) -> dict | None:
    return next((item for item in app.get("/api/portalis").json()["collections"] if item["id"] == key), None)


def finished_job(tmp_path: Path) -> tuple[Path, str]:
    """A finished job whose output is a video in ComfyUI's output folder."""
    output = tmp_path / "comfy"
    output.mkdir()
    (output / "final.mp4").write_bytes(b"finished video")
    assets = [
        Asset(path="final.mp4", media_type="video/mp4", size=14),
        Asset(path="facts.json", media_type="application/json", size=2),
    ]
    job = Job(workflow="video_test", state="succeeded", prompt={}, assets=assets)
    JobStore(tmp_path / "studio" / "jobs.sqlite3").put(job)
    return output, job.id


def test_the_page_is_in_the_navigation_and_says_why_it_is_off(tmp_path):
    with studio(tmp_path) as app:
        page, overview = app.get("/portalis"), app.get("/api/portalis").json()
        refused = app.post("/api/portalis/links", json={"link": LINK})
    assert page.status_code == 200 and 'aria-current="page">Portalis' in page.text
    assert not overview["available"] and overview["reason"] == NOT_CONFIGURED and overview["collections"] == []
    assert refused.status_code == 503 and refused.json()["detail"] == NOT_CONFIGURED


def test_chosen_files_are_received_and_served_only_as_verified_downloads(tmp_path, receiver, caplog):
    caplog.set_level(logging.DEBUG)
    receiver.offer(KEY, {"trip/page.html": b"<script>", "two.bin": b"22", "three.bin": b"333"}, LINK, FRESH_LINK)
    with studio(tmp_path, receiver.output.parent) as app:
        ready(app)
        invalid = app.post("/api/portalis/links", json={"link": "https://portalis.live/c#not-an-invitation"})
        missing = app.post("/api/portalis/links", json={"url": LINK})
        opened = app.post("/api/portalis/links", json={"link": LINK}).json()
        again = app.post("/api/portalis/links", json={"link": FRESH_LINK}).json()
        receiver.reveal(KEY)
        with app.websocket_connect("/ws/portalis") as events:
            listed = until(events.receive_json, lambda rows: rows[0]["phase"] == "metadata_ready")
            assert receiver.downloads == []  # nothing downloads before files are chosen
            nothing = app.post(f"/api/portalis/collections/{KEY}/download", json={"entries": []})
            app.post(f"/api/portalis/collections/{KEY}/download", json={"entries": [1, 0]})
            early = app.get(f"/api/portalis/collections/{KEY}/files/0")
            target = receiver.output / KEY / "page.html"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"<script>")
            receiver.complete(KEY, 0, target)
            until(events.receive_json, lambda rows: rows[0]["files"][0]["here"])
        saved = app.get(f"/api/portalis/collections/{KEY}/files/0")
        cross_site = app.get(f"/api/portalis/collections/{KEY}/files/0", headers={"Sec-Fetch-Site": "cross-site"})
        unknown = app.get(f"/api/portalis/collections/{'b' * 40}/files/0")
        removed = app.delete(f"/api/portalis/collections/{KEY}")
        after = app.get("/api/portalis").json()["collections"]
    assert invalid.status_code == 422 and "not-an-invitation" not in invalid.text
    assert missing.status_code == 422 and LINK not in missing.text
    assert opened["id"] == again["id"] == KEY and [file["name"] for file in listed[0]["files"]][1:] == ["two.bin", "three.bin"]
    assert nothing.status_code == 422 and receiver.downloads == [(KEY, [0, 1])]
    assert early.status_code == 409 and str(receiver.output) not in early.text
    assert saved.content == b"<script>" and saved.headers["content-type"] == "application/octet-stream"
    assert saved.headers["content-disposition"] == 'attachment; filename="page.html"'
    assert cross_site.status_code == 403 and unknown.status_code == 404
    assert removed.status_code == 200 and after == [] and target.is_file()  # forgotten, not deleted
    assert "collection-a" not in caplog.text


def test_only_files_studio_knows_are_shared_in_place_and_their_link_is_never_logged(tmp_path, receiver, caplog):
    caplog.set_level(logging.DEBUG)
    output, job_id = finished_job(tmp_path)
    receiver.offer(KEY, {"photo.jpg": b"photo"}, LINK)
    with studio(tmp_path, receiver.output.parent, comfy_output=output, portalis_share=True) as app:
        ready(app)
        app.post("/api/portalis/links", json={"link": LINK})
        receiver.reveal(KEY)
        app.post(f"/api/portalis/collections/{KEY}/download", json={"entries": [0]})
        receiver.complete(KEY, 0)
        sources = [item["source"] for item in app.get("/api/portalis/sources").json()]
        by_path = app.post("/api/portalis/shares", json={"name": "x", "sources": [{"kind": "job", "path": "/etc/passwd"}]})
        unknown = app.post("/api/portalis/shares", json={"name": "x", "sources": [{"kind": "job", "id": "no", "index": 0}]})
        unnamed = app.post("/api/portalis/shares", json={"name": " ", "sources": sources})
        shared = app.post("/api/portalis/shares", json={"name": "Final", "sources": sources})
        key = shared.json()["id"]
        early = app.post(f"/api/portalis/collections/{key}/invitation")
        receiver.collections_by_key[key].phase = "seeding"
        invited = app.post(f"/api/portalis/collections/{key}/invitation")
        own = app.post(f"/api/portalis/collections/{key}/montage")
        app.post(f"/api/portalis/collections/{key}/pause", json={"paused": True})
        paused = collection(app, key)
        app.delete(f"/api/portalis/collections/{key}")
    assert sources == [{"kind": "job", "id": job_id, "index": 0}, {"kind": "received", "id": KEY, "index": 0}]
    assert by_path.status_code == 422 and unknown.status_code == 404 and unnamed.status_code == 422
    assert shared.status_code == 201 and shared.json()["owned"] and shared.json()["phase"] == "preparing"
    [(name, files)] = receiver.shares.values()
    assert name == "Final" and files == [output / "final.mp4", receiver.output / KEY / "photo.jpg"]
    assert early.status_code == 409 and own.status_code == 422 and paused["phase"] == "paused"
    assert "#secret-of-" in invited.json()["link"] and invited.json()["qr"].startswith("data:image/svg+xml")
    assert invited.headers["cache-control"] == "no-store" and "secret-of" not in caplog.text
    assert all(path.is_file() for path in files)


def test_a_host_that_only_receives_neither_shares_nor_invites(tmp_path, receiver):
    output, job_id = finished_job(tmp_path)
    with studio(tmp_path, receiver.output.parent, comfy_output=output) as app:
        ready(app)
        body = {"name": "x", "sources": [{"kind": "job", "id": job_id, "index": 0}]}
        shared = app.post("/api/portalis/shares", json=body)
        invited = app.post(f"/api/portalis/collections/{KEY}/invitation")
    assert shared.status_code == invited.status_code == 403 and shared.json()["detail"] == RECEIVE_ONLY
    assert receiver.shares == {}


def test_a_received_collection_becomes_one_montage_project_with_every_file_wanted(tmp_path, receiver):
    receiver.offer(KEY, {"one.bin": b"1", "two.bin": b"22"}, LINK)
    with studio(tmp_path, receiver.output.parent, portalis_share=True) as app:
        ready(app)
        app.post("/api/portalis/links", json={"link": LINK})
        receiver.reveal(KEY)
        app.post(f"/api/portalis/collections/{KEY}/download", json={"entries": [0]})
        receiver.complete(KEY, 0)
        project = app.post(f"/api/portalis/collections/{KEY}/montage").json()["project"]
        again = app.post(f"/api/portalis/collections/{KEY}/montage").json()["project"]
        receiver.complete(KEY, 1)
        address = f"/api/montage/projects/{project}"
        done = until(lambda: app.get(address).json(), lambda view: view["state"] == "complete")
    assert project == again and done["name"] == "Shared aaaa" and len(done["media"]) == 2
    assert receiver.downloads[0] == (KEY, [0]) and receiver.downloads[1] == (KEY, [0, 1])


def test_montage_opens_beside_collections_this_host_shares(tmp_path, receiver):
    source = tmp_path / "mine.bin"
    source.write_bytes(b"mine")
    receiver.share("Mine", [source])
    with studio(tmp_path, receiver.output.parent, portalis_share=True) as app:
        ready(app)
        assert app.get("/api/montage").json()["projects"] == []
        assert app.get("/api/portalis").json()["collections"][0]["name"] == "Mine"


def test_the_phases_are_the_binding_members():
    assert BINDING_PHASES["ResolvingMetadata"] == "resolving_metadata" and BINDING_PHASES["Seeding"] == "seeding"
