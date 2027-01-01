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

"""Two Studios started by their CLI, each with the installed `portalis-peer` binding: one shares a finished result, the
other receives it into a folder of its own. Runs where the binding is installed and the host has a local network."""

import hashlib
import importlib.util
import os

import pytest
from test_exchange import finished_job
from test_montage_portalis import Studio, until

pytestmark = pytest.mark.skipif(importlib.util.find_spec("portalis_peer") is None, reason="needs the portalis-peer binding")


def test_a_result_shared_by_one_studio_is_received_by_another_also_after_a_restart(tmp_path):
    sender, taker = tmp_path / "sender", tmp_path / "taker"
    sender.mkdir(), taker.mkdir()
    output, job_id = finished_job(sender)
    original = output / "final.mp4"
    original.write_bytes(os.urandom(5_000_000))
    before = (original.stat().st_ino, original.stat().st_mtime_ns, hashlib.sha256(original.read_bytes()).hexdigest())
    sharing, receiving = Studio(sender), Studio(taker)
    sharing.env |= {"BUNDLE_STUDIO_COMFY_OUTPUT": str(output), "BUNDLE_STUDIO_PORTALIS_SHARE": "1"}
    receiving.env |= {"BUNDLE_STUDIO_PORTALIS_OUTPUT": str(taker / "Received files")}
    try:
        app = sharing.start()
        body = {"name": "Final cut", "sources": [{"kind": "job", "id": job_id, "index": 0}]}
        key = app.post("/api/portalis/shares", json=body).raise_for_status().json()["id"]
        sharing.stop()
        app = sharing.start()  # a share outlives the process that made it

        def invitation():
            return app.post(f"/api/portalis/collections/{key}/invitation")

        link = until(invitation, lambda answer: answer.status_code == 200).json()["link"]
        other = receiving.start()
        taken = other.post("/api/portalis/links", json={"link": link}).raise_for_status().json()["id"]

        def row():
            return next(item for item in other.get("/api/portalis").json()["collections"] if item["id"] == taken)

        listed = until(row, lambda item: item["phase"] == "metadata_ready")
        assert not listed["owned"] and [file["name"] for file in listed["files"]] == ["final.mp4"]
        entry = listed["files"][0]["id"]
        other.post(f"/api/portalis/collections/{taken}/download", json={"entries": [entry]}).raise_for_status()
        until(row, lambda item: item["files"][0]["here"])
        saved = other.get(f"/api/portalis/collections/{taken}/files/{entry}")
        [received] = (taker / "Received files").rglob("final.mp4")
        assert hashlib.sha256(saved.content).hexdigest() == hashlib.sha256(received.read_bytes()).hexdigest() == before[2]
        [shared] = until(
            lambda: app.get("/api/portalis").json()["collections"], lambda rows: rows[0]["uploaded_bytes"] >= 5_000_000, 15
        )
        assert shared["owned"] and shared["phase"] == "seeding"
        app.delete(f"/api/portalis/collections/{key}").raise_for_status()
        assert app.get("/api/portalis").json()["collections"] == []
        after = (original.stat().st_ino, original.stat().st_mtime_ns, hashlib.sha256(original.read_bytes()).hexdigest())
        assert after == before
        logs = sharing.log.read_text() + receiving.log.read_text()
        assert link not in logs and link.split("#")[1] not in logs
    finally:
        for studio in (sharing, receiving):
            if studio.process is not None and studio.process.poll() is None:
                studio.stop()
