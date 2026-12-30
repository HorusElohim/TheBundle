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

"""Montage through the shipped site: real routes, real stores and the real derivation tools, with a stand-in for the
Portalis receiver that keeps the binding's contract (its durable state outlives a Studio restart, and its handles are
only valid for one session). The real receiver is exercised in `test_montage_portalis.py`."""

import hashlib
import logging
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bundle.studio import StudioSettings
from bundle.studio.exchange import NOT_CONFIGURED, CollectionFacts, EntryFacts
from bundle.website.core import create_app
from bundle.website.sites.studio import site_manifest

LINK = "https://portalis.live/c#collection-a-first-invitation"
FRESH_LINK = "https://portalis.live/c#collection-a-second-invitation"  # a refreshed link to the same collection
OTHER_LINK = "https://portalis.live/c#collection-b"
ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs FFmpeg")


class FakeCollection:
    def __init__(self, key: str, files: dict[str, bytes]) -> None:
        self.key, self.files, self.phase = key, files, "resolving_metadata"
        self.selected: set[int] = set()
        self.verified: dict[int, int] = {}
        self.paths: dict[int, str] = {}


class FakeReceiver:
    """The receiver's contract: links name collections, the same collection keeps its record, the file list arrives
    later, a download selects files, verified bytes grow and a file's path appears once it is whole and inside the
    output folder. Its state survives `restart`; its handles do not."""

    def __init__(self, root: Path) -> None:
        self.output = root / "output"
        self.output.mkdir(parents=True, exist_ok=True)
        self.version = "fake"
        self.links: dict[str, str] = {}
        self.collections_by_key: dict[str, FakeCollection] = {}
        self.handles: dict[int, str] = {}
        self.downloads: list[tuple[str, list[int]]] = []
        self.shares: dict[str, tuple[str, list[Path]]] = {}  # key -> its name and originals, for shared collections
        self.closed = False
        self._next = 1
        self._lock = threading.Lock()

    # The test's side: what the sender offers and how the transfer goes.

    def offer(self, key: str, files: dict[str, bytes], *links: str) -> None:
        with self._lock:
            self.collections_by_key.setdefault(key, FakeCollection(key, files))
            self.links.update(dict.fromkeys(links, key))

    def reveal(self, key: str) -> None:
        """The file list arrived: as in the app, every file starts selected, and nothing downloads yet."""
        with self._lock:
            collection = self.collections_by_key[key]
            collection.phase = "metadata_ready"
            collection.selected = set(range(len(collection.files)))

    def transfer(self, key: str, entry: int, count: int) -> None:
        with self._lock:
            collection = self.collections_by_key[key]
            collection.phase = "downloading"
            collection.verified[entry] = count

    def complete(self, key: str, entry: int, path: Path | None = None) -> None:
        """Every piece of `entry` verified: written into the output folder (or reported at `path`)."""
        with self._lock:
            collection = self.collections_by_key[key]
            name, data = list(collection.files.items())[entry]
            target = path or self.output / key / name
            if path is None:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            collection.verified[entry] = len(data)
            collection.paths[entry] = str(target)
            if all(
                collection.verified.get(index) == len(collection.files[n])
                for index, n in enumerate(collection.files)
                if index in collection.selected
            ):
                collection.phase = "available"

    def restart(self) -> None:
        """A new receiver session on the same state: every handle changes."""
        with self._lock:
            self.closed = False
            self.handles = {self._next + index + 100: key for index, key in enumerate(self.handles.values())}
            self._next += 1000

    # The receiver's side.

    def resolve(self, invitation: str) -> int:
        with self._lock:
            if invitation not in self.links:
                raise ValueError("expected a Portalis invitation link")
            key = self.links[invitation]
            if (handle := next((h for h, k in self.handles.items() if k == key), None)) is None:
                handle, self._next = self._next, self._next + 1
                self.handles[handle] = key
            return handle

    def download(self, collection: int, entries: list[int]) -> None:
        with self._lock:
            key = self.handles[collection]
            self.downloads.append((key, entries))
            self.collections_by_key[key].selected = set(entries)
            self.collections_by_key[key].phase = "download_requested"

    def collections(self) -> list[int]:
        with self._lock:
            return list(self.handles)

    def share(self, name: str, files: list[Path]) -> int:
        with self._lock:
            key = f"{len(self.shares):040x}"
            self.shares[key] = (name, files)
            collection = FakeCollection(key, {path.name: path.read_bytes() for path in files})
            collection.phase, collection.selected = "preparing", set(range(len(files)))
            self.collections_by_key[key] = collection
            handle, self._next = self._next, self._next + 1
            self.handles[handle] = key
            return handle

    def invitation(self, collection: int) -> str | None:
        with self._lock:
            key = self.handles[collection]
            ready = self.collections_by_key[key].phase == "seeding"
            return f"https://portalis.live/c#secret-of-{key}" if ready else None

    def set_paused(self, collection: int, paused: bool) -> None:
        with self._lock:
            item = self.collections_by_key[self.handles[collection]]
            item.phase = "paused" if paused else "seeding" if item.key in self.shares else "downloading"

    def remove(self, collection: int) -> None:
        with self._lock:
            del self.handles[collection]

    def snapshot(self, collection: int) -> CollectionFacts:
        with self._lock:
            if collection not in self.handles:
                raise ValueError("unknown collection handle")
            item = self.collections_by_key[self.handles[collection]]
            entries = []
            if item.phase != "resolving_metadata":
                entries = [
                    EntryFacts(
                        id=index,
                        name=name,
                        bytes=len(data),
                        selected=index in item.selected,
                        verified_bytes=item.verified.get(index, 0),
                        verified_path=item.paths.get(index) if index in item.selected else None,
                    )
                    for index, (name, data) in enumerate(item.files.items())
                ]
            owned = item.key in self.shares
            name = self.shares[item.key][0] if owned else f"Shared {item.key[:4]}"
            return CollectionFacts(
                key=item.key, phase=item.phase, entries=entries, name=name, owned=owned, shareable=item.phase == "seeding"
            )

    def close(self) -> None:
        self.closed = True


def studio(tmp_path: Path, receiver_root: Path | None = None, **settings) -> TestClient:
    """The Studio site as the CLI serves it, with its data under `tmp_path`; enter it to start, leave it to stop."""
    settings = StudioSettings(
        gpu_command=(sys.executable, "-c", "pass"),
        comfy_port=9,  # nothing listens: ComfyUI is unavailable, as it may be
        data_dir=tmp_path / "studio",
        workflow_seeds=None,
        portalis_root=receiver_root,
        **settings,
    )
    return TestClient(create_app(site_manifest(settings)))


def until(read, predicate, timeout_s: float = 15):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate(value := read()):
            return value
        time.sleep(0.05)
    raise AssertionError(f"not reached: {value}")


def ready(app: TestClient) -> None:
    until(lambda: app.get("/api/montage").json(), lambda overview: overview["available"])


def project(app: TestClient, project_id: str, predicate, timeout_s: float = 15) -> dict:
    return until(lambda: app.get(f"/api/montage/projects/{project_id}").json(), predicate, timeout_s)


def media_files(tmp_path: Path) -> dict[str, bytes]:
    """A one-second video, a still and a file no tool reads, made with FFmpeg."""
    folder = tmp_path / "originals"
    folder.mkdir(exist_ok=True)
    video, still = folder / "clip.mp4", folder / "still.png"
    run = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i"]
    subprocess.run([*run, "testsrc=size=96x64:rate=10", "-t", "1", "-pix_fmt", "yuv420p", str(video)], check=True)
    subprocess.run([*run, "color=c=red:size=40x30", "-frames:v", "1", str(still)], check=True)
    return {"clip.mp4": video.read_bytes(), "still.png": still.read_bytes(), "notes.bin": b"\x00\x01 not media"}


def test_montage_is_in_the_navigation_and_off_without_a_receiver_folder(tmp_path):
    with studio(tmp_path) as app:
        page = app.get("/montage")
        overview = app.get("/api/montage").json()
        refused = app.post("/api/montage/links", json={"link": LINK})
    assert page.status_code == 200 and 'href="/montage"' in page.text and 'aria-current="page">Montage' in page.text
    assert overview == {"available": False, "reason": NOT_CONFIGURED, "backend": None, "projects": []}
    assert refused.status_code == 503 and refused.json()["detail"] == NOT_CONFIGURED


def test_a_link_opens_one_project_per_collection_and_nothing_downloads_until_import(tmp_path, receiver, caplog):
    caplog.set_level(logging.DEBUG)
    receiver.offer("a" * 40, {"one.bin": b"1" * 100, "two.bin": b"2" * 50, "empty.txt": b""}, LINK, FRESH_LINK)
    with studio(tmp_path, receiver.output.parent) as app:
        ready(app)
        invalid = app.post("/api/montage/links", json={"link": "https://portalis.live/c#not-an-invitation"})
        empty = app.post("/api/montage/links", json={"link": "   "})
        missing = app.post("/api/montage/links", json={"url": LINK})
        with ThreadPoolExecutor(6) as pool:  # the same link, and a fresh one to the same collection, all at once
            answers = list(
                pool.map(
                    lambda link: app.post("/api/montage/links", json={"link": link, "name": "Trip"}), [LINK, FRESH_LINK] * 3
                )
            )
        ids = {answer.json()["id"] for answer in answers}
        [project_id] = ids
        assert sorted(answer.status_code for answer in answers) == [200] * 5 + [201]
        waiting = app.get(f"/api/montage/projects/{project_id}").json()
        receiver.reveal("a" * 40)
        listed = project(app, project_id, lambda view: view["state"] == "ready")
        assert receiver.downloads == []  # nothing downloads before Import
        imported = app.post(f"/api/montage/projects/{project_id}/import")
        project(app, project_id, lambda view: view["phase"] == "download_requested")
        again = app.post(f"/api/montage/projects/{project_id}/import")
        repasted = app.post("/api/montage/links", json={"link": FRESH_LINK, "name": "Other name"})
        time.sleep(0.3)
    assert invalid.status_code == 422 and "not-an-invitation" not in invalid.text
    assert "expected a Portalis invitation link" in invalid.json()["detail"]
    assert empty.status_code == 422 and missing.status_code == 422 and LINK not in missing.text
    assert waiting["state"] == "resolving_metadata" and waiting["media"] == [] and waiting["name"] == "Trip"
    assert [(item["name"], item["state"]) for item in listed["media"]] == [
        ("one.bin", "waiting"),
        ("two.bin", "waiting"),
        ("empty.txt", "empty"),
    ]
    assert imported.status_code == 200 and imported.json()["import_requested_at"] and again.status_code == 200
    assert repasted.status_code == 200 and repasted.json()["id"] == project_id and repasted.json()["name"] == "Trip"
    assert receiver.downloads == [("a" * 40, [0, 1])]  # once, every non-empty file
    assert all(key not in answer.text for answer in answers for key in ("a" * 40,))  # the identity stays on the host
    logged = caplog.text + (tmp_path / "studio" / "montage.sqlite3").read_bytes().decode("latin-1")
    assert "collection-a" not in logged and "not-an-invitation" not in logged  # no link reaches a log or the store


@ffmpeg
def test_progress_then_each_verified_file_joins_the_library_with_its_facts_and_preview(tmp_path, receiver):
    files = media_files(tmp_path)
    key = "b" * 40
    receiver.offer(key, files, LINK)
    with studio(tmp_path, receiver.output.parent) as app:
        ready(app)
        project_id = app.post("/api/montage/links", json={"link": LINK}).json()["id"]
        receiver.reveal(key)
        project(app, project_id, lambda view: view["state"] == "ready")
        with app.websocket_connect("/ws/montage") as events:
            app.post(f"/api/montage/projects/{project_id}/import")
            until(events.receive_json, lambda view: view["phase"] == "download_requested")
            receiver.transfer(key, 0, 10)
            seen = until(events.receive_json, lambda view: view["phase"] == "downloading")
            receiver.complete(key, 0)
            receiver.complete(key, 1)
            receiver.complete(key, 2)
            done = until(events.receive_json, lambda view: all(item["preview"] is not None for item in view["media"]))
        clip, still, notes = done["media"]
        video = app.get(clip["url"])
        ranged = app.get(clip["url"], headers={"Range": "bytes=0-9"})
        thumbnail = app.get(clip["thumbnail"])
        still_thumbnail = app.get(still["thumbnail"])
        cross_site = app.get(clip["url"], headers={"Sec-Fetch-Site": "cross-site"})
        unverified = app.get("/api/montage/media/nope")
    assert seen["progress"]["verified_bytes"] == 10 and seen["media"][0]["verified_bytes"] == 10
    assert seen["media"][0]["state"] == "waiting" and seen["media"][0]["url"] is None  # not in the library yet
    assert done["state"] == "complete" and done["progress"]["fraction"] == 1
    assert clip["info"]["kind"] == "video" and clip["info"]["media_type"] == "video/mp4"
    assert (clip["info"]["width"], clip["info"]["height"], clip["info"]["codec"]) == (96, 64, "h264")
    assert 0.9 <= clip["info"]["duration_s"] <= 1.1
    assert still["info"] == {
        "kind": "image",
        "media_type": "image/png",
        "width": 40,
        "height": 30,
        "duration_s": None,
        "codec": "png",
        "captured_at": None,
    }
    assert notes["state"] == "verified" and notes["preview"] is False and notes["thumbnail"] is None  # kept, no preview
    assert video.status_code == 200 and video.content == files["clip.mp4"] and video.headers["content-type"] == "video/mp4"
    assert ranged.status_code == 206 and ranged.content == files["clip.mp4"][:10]
    assert (
        thumbnail.status_code == 200
        and thumbnail.headers["content-type"] == "image/jpeg"
        and thumbnail.content[:2] == b"\xff\xd8"
    )
    assert still_thumbnail.status_code == 200 and cross_site.status_code == 403 and unverified.status_code == 404
    original = receiver.output / key / "clip.mp4"
    assert hashlib.sha256(original.read_bytes()).digest() == hashlib.sha256(files["clip.mp4"]).digest()  # unchanged


def test_projects_and_the_library_come_back_after_a_restart_without_a_second_download(tmp_path, receiver):
    key = "c" * 40
    receiver.offer(key, {"one.bin": b"1" * 64, "two.bin": b"2" * 32}, LINK, FRESH_LINK)
    with studio(tmp_path, receiver.output.parent) as app:
        ready(app)
        project_id = app.post("/api/montage/links", json={"link": LINK, "name": "Kept"}).json()["id"]
        receiver.reveal(key)
        project(app, project_id, lambda view: view["state"] == "ready")
        app.post(f"/api/montage/projects/{project_id}/import")
        project(app, project_id, lambda view: view["phase"] == "download_requested")
        receiver.complete(key, 0)
        first = project(app, project_id, lambda view: view["media"][0]["state"] == "verified")
    assert receiver.closed
    receiver.restart()  # the receiver kept its state; its handles changed

    with studio(tmp_path, receiver.output.parent) as app:
        ready(app)
        reopened = project(app, project_id, lambda view: view["attached"])
        receiver.complete(key, 1)  # the receiver resumed on its own
        finished = project(app, project_id, lambda view: view["state"] == "complete")
        repasted = app.post("/api/montage/links", json={"link": FRESH_LINK})
        listed = app.get("/api/montage").json()["projects"]
        served = app.get(finished["media"][0]["url"])
    assert reopened["name"] == "Kept" and reopened["media"][0]["id"] == first["media"][0]["id"]
    assert reopened["media"][0]["state"] == "verified"  # verified before the restart, still in the library
    assert repasted.status_code == 200 and repasted.json()["id"] == project_id and [p["id"] for p in listed] == [project_id]
    assert served.content == b"1" * 64
    assert receiver.downloads == [(key, [0, 1])]  # the restart and the fresh link asked for nothing more


def test_distinct_collections_with_the_same_file_names_stay_apart(tmp_path, receiver):
    receiver.offer("d" * 40, {"IMG_0001.MOV": b"first sender"}, LINK)
    receiver.offer("e" * 40, {"IMG_0001.MOV": b"second sender"}, OTHER_LINK)
    with studio(tmp_path, receiver.output.parent) as app:
        ready(app)
        ids = [app.post("/api/montage/links", json={"link": link}).json()["id"] for link in (LINK, OTHER_LINK)]
        for key, project_id in zip(("d" * 40, "e" * 40), ids, strict=True):
            receiver.reveal(key)
            project(app, project_id, lambda view: view["state"] == "ready")
            app.post(f"/api/montage/projects/{project_id}/import")
            project(app, project_id, lambda view: view["phase"] == "download_requested")
            receiver.complete(key, 0)
        views = [project(app, project_id, lambda view: view["state"] == "complete") for project_id in ids]
        contents = [app.get(view["media"][0]["url"]).content for view in views]
    assert len(set(ids)) == 2 and len({view["media"][0]["id"] for view in views}) == 2
    assert contents == [b"first sender", b"second sender"]


def test_a_reported_file_outside_the_output_folder_or_of_another_length_never_joins_the_library(tmp_path, receiver):
    key = "f" * 40
    receiver.offer(key, {"one.bin": b"1" * 16, "two.bin": b"2" * 16, "three.bin": b"3" * 16}, LINK)
    outside = tmp_path / "elsewhere.bin"
    outside.write_bytes(b"1" * 16)
    short = receiver.output / key / "two.bin"
    short.parent.mkdir(parents=True)
    short.write_bytes(b"2" * 3)
    with studio(tmp_path, receiver.output.parent) as app:
        ready(app)
        project_id = app.post("/api/montage/links", json={"link": LINK}).json()["id"]
        receiver.reveal(key)
        project(app, project_id, lambda view: view["state"] == "ready")
        app.post(f"/api/montage/projects/{project_id}/import")
        project(app, project_id, lambda view: view["phase"] == "download_requested")
        receiver.complete(key, 0, path=outside)
        receiver.complete(key, 1, path=short)
        receiver.complete(key, 2)  # a file reported where and as long as it should be
        view = project(app, project_id, lambda view: view["media"][2]["state"] == "verified")
        time.sleep(0.5)
        view = app.get(f"/api/montage/projects/{project_id}").json()
        refused = app.get(f"/api/montage/media/{view['media'][0]['id']}")
    assert [item["state"] for item in view["media"]] == ["waiting", "waiting", "verified"] and view["state"] != "complete"
    assert refused.status_code == 409
