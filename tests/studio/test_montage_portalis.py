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

"""Montage with the real Portalis receiver: Studio started by its CLI, the installed `portalis-peer` binding, and
Portalis senders built from the app's own code (the backend's `python_test_seeder` fixture, loopback only), each in
its own process. Studio is killed mid-transfer and started again, as a crash would.

Runs where the binding is installed and `PORTALIS_TEST_SEEDER` names the fixture, built in the Portalis checkout's
`portalis/rust/backend` with `cargo build --example python_test_seeder --features python-test-fixture`.
"""

import base64
import hashlib
import importlib.util
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from websockets.sync.client import connect

SEEDER = os.getenv("PORTALIS_TEST_SEEDER")
pytestmark = pytest.mark.skipif(
    not SEEDER or importlib.util.find_spec("portalis_peer") is None or shutil.which("ffmpeg") is None,
    reason="needs the portalis-peer binding, FFmpeg and PORTALIS_TEST_SEEDER",
)
NAMES = ("one.bin", "skip.bin", "two.bin")  # the names the fixture shares: a video, a file no tool reads, a still
UPLOAD_BPS = 1_000_000  # each sender's cap, so a transfer lasts long enough to watch and to interrupt


def originals(folder: Path, pattern: str, color: str) -> dict[str, bytes]:
    folder.mkdir(parents=True)
    run = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i"]
    # Lossless noise: a few MB that do not compress, so the transfer lasts long enough to watch and interrupt.
    noisy = [f"{pattern}=size=320x180:rate=30", "-t", "2", "-vf", "noise=alls=60:allf=t", "-c:v", "libx264"]
    video = [*noisy, "-preset", "ultrafast", "-qp", "0"]
    subprocess.run([*run, *video, "-pix_fmt", "yuv420p", "-f", "mp4", str(folder / "one.bin")], check=True)
    subprocess.run(
        [*run, f"color=c={color}:size=320x200", "-frames:v", "1", "-f", "image2", "-c:v", "png", str(folder / "two.bin")],
        check=True,
    )
    (folder / "skip.bin").write_bytes(os.urandom(256 * 1024))
    return {name: (folder / name).read_bytes() for name in NAMES}


def other_encodings(link: str) -> list[str]:
    """The same invitation written differently, as a fresh share can be: compressed the other way, and in the app's
    own scheme. Neither text equals the original; both name the same collection."""
    body = link.split("#", 1)[1]
    raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    header, payload = raw[0], raw[1:]
    if header & 0x80:
        header, payload = header & 0x7F, zlib.decompress(payload, -15)
    else:
        packer = zlib.compressobj(9, zlib.DEFLATED, -15)
        header, payload = header | 0x80, packer.compress(payload) + packer.flush()
    recoded = base64.urlsafe_b64encode(bytes([header]) + payload).decode().rstrip("=")
    return [f"https://portalis.live/c#{recoded}", f"portalis://c/{body}"]


class Seeder:
    """A Portalis sender sharing `folder` from loopback; its invitation is read from a private pipe."""

    def __init__(self, folder: Path, home: Path) -> None:
        config = home / "config" / "Portalis"
        config.mkdir(parents=True)
        settings = {
            "download_dir": str(home / "downloads"),
            "enable_upnp_port_forwarding": False,
            "listen_port_start": 0,
            "listen_port_end": 0,
            "upload_limit_bps": UPLOAD_BPS,
        }
        (config / "settings.json").write_text(json.dumps(settings))
        xdg = {f"XDG_{kind}_HOME": str(home / kind.lower()) for kind in ("CONFIG", "DATA", "STATE", "CACHE")}
        self.process = subprocess.Popen(
            [SEEDER, str(folder)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env={**os.environ, "HOME": str(home), **xdg},
        )
        if not select.select([self.process.stdout], [], [], 60)[0]:
            raise AssertionError("the seeder did not share")
        self.invitation = self.process.stdout.readline().strip()
        assert self.invitation.startswith("https://portalis.live/c#")

    def pause(self) -> None:
        self.process.send_signal(signal.SIGSTOP)

    def resume(self) -> None:
        self.process.send_signal(signal.SIGCONT)

    def stop(self) -> None:
        self.resume()
        self.process.stdin.close()
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


class Studio:
    """Studio as its unit runs it, `bundle website site start studio`, on a free loopback port."""

    def __init__(self, tmp_path: Path) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = tmp_path / "studio.log"
        self.env = {
            **os.environ,
            "BUNDLE_STUDIO_DATA": str(tmp_path / "studio"),
            "BUNDLE_STUDIO_PORTALIS": str(tmp_path / "receiver"),
            "BUNDLE_STUDIO_COMFY_PORT": "9",
        }
        self.process: subprocess.Popen | None = None

    def start(self) -> httpx.Client:
        argv = [sys.executable, "-c", "from bundle.cli import main; main()", "website", "site", "start", "studio"]
        with self.log.open("a") as log:
            self.process = subprocess.Popen([*argv, "--port", str(self.port)], stdout=log, stderr=log, env=self.env)
        client = httpx.Client(base_url=self.url, timeout=30)
        until(lambda: self._overview(client), lambda overview: overview and overview["available"], 90)
        return client

    def _overview(self, client: httpx.Client) -> dict | None:
        try:
            return client.get("/api/montage").json()
        except httpx.HTTPError:
            assert self.process.poll() is None, self.log.read_text()[-4000:]
            return None

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(timeout=30)


def until(read, predicate, timeout_s: float = 120):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate(value := read()):
            return value
        time.sleep(0.2)
    raise AssertionError(f"not reached: {value}")


def project(client: httpx.Client, project_id: str, predicate, timeout_s: float = 120) -> dict:
    return until(lambda: client.get(f"/api/montage/projects/{project_id}").json(), predicate, timeout_s)


def by_name(view: dict) -> dict[str, dict]:
    return {item["name"]: item for item in view["media"]}


def described(view: dict) -> bool:
    return view["state"] == "complete" and all(item["preview"] is not None for item in view["media"])


def received(output: Path, files: dict[str, bytes]) -> dict[str, tuple[int, int]]:
    """Where the receiver holds each of `files` (by content), as inode and modification time."""
    digests = {hashlib.sha256(data).hexdigest() for data in files.values()}
    found = {}
    for path in output.rglob("*"):
        if path.is_file() and (digest := hashlib.sha256(path.read_bytes()).hexdigest()) in digests:
            found[digest] = (path.stat().st_ino, path.stat().st_mtime_ns)
    return found


def events(url: str, into: list[dict], stop: threading.Event) -> None:
    with connect(url.replace("http", "ws") + "/ws/montage") as socket_:
        while not stop.is_set():
            try:
                into.append(json.loads(socket_.recv(timeout=0.5)))
            except TimeoutError:
                continue


def test_a_portalis_collection_imports_through_studio_survives_a_crash_and_is_never_fetched_twice(tmp_path):
    files_a = originals(tmp_path / "a", "testsrc2", "red")
    files_b = originals(tmp_path / "b", "smptebars", "blue")  # the same three names, other content
    seeders = [Seeder(tmp_path / "a", tmp_path / "sender-a"), Seeder(tmp_path / "b", tmp_path / "sender-b")]
    a, b = seeders
    studio = Studio(tmp_path)
    try:
        client = studio.start()
        refused = [
            client.post("/api/montage/links", json={"link": text})
            for text in ("https://portalis.live/c#invalid", a.invitation[:-8])
        ]
        assert [answer.status_code for answer in refused] == [422, 422]
        assert all(a.invitation[24:40] not in answer.text for answer in refused)

        links = [a.invitation, *other_encodings(a.invitation)] * 2
        assert len(set(links)) == 3
        with ThreadPoolExecutor(len(links)) as pool:  # the same collection by three texts, all at once
            answers = list(
                pool.map(lambda link: client.post("/api/montage/links", json={"link": link, "name": "Trip A"}), links)
            )
        assert sorted(answer.status_code for answer in answers) == [200] * 5 + [201]
        [project_a] = {answer.json()["id"] for answer in answers}
        project_b = client.post("/api/montage/links", json={"link": b.invitation, "name": "Trip B"}).json()["id"]
        assert project_b != project_a

        ready = project(client, project_a, lambda view: view["state"] == "ready")
        assert sorted(item["name"] for item in ready["media"]) == sorted(NAMES)
        assert all(item["state"] == "waiting" and item["verified_bytes"] == 0 for item in ready["media"])

        seen, stop = [], threading.Event()
        watcher = threading.Thread(target=events, args=(studio.url, seen, stop), daemon=True)
        watcher.start()
        assert client.post(f"/api/montage/projects/{project_a}/import").status_code == 200
        total = sum(len(data) for data in files_a.values())
        moving = project(client, project_a, lambda view: 0 < (view["progress"]["verified_bytes"] or 0) < total)
        done_a = project(client, project_a, described)
        stop.set()
        watcher.join(5)
        streamed = [event for event in seen if event["id"] == project_a]
        assert any(event["phase"] == "downloading" and 0 < event["progress"]["verified_bytes"] < total for event in streamed)
        assert moving["state"] in ("downloading", "download_requested", "checking")

        media_a = by_name(done_a)
        video, still, other = media_a["one.bin"], media_a["two.bin"], media_a["skip.bin"]
        assert (video["info"]["kind"], video["info"]["media_type"], video["info"]["width"], video["info"]["height"]) == (
            "video",
            "video/mp4",
            320,
            180,
        )
        assert 1.9 <= video["info"]["duration_s"] <= 2.1 and video["info"]["codec"] == "h264"
        assert (still["info"]["kind"], still["info"]["media_type"], still["info"]["width"], still["info"]["height"]) == (
            "image",
            "image/png",
            320,
            200,
        )
        assert other["state"] == "verified" and other["preview"] is False  # kept in the library, without a preview
        for name, item in media_a.items():
            assert hashlib.sha256(client.get(item["url"]).content).digest() == hashlib.sha256(files_a[name]).digest()
        assert client.get(video["url"], headers={"Range": "bytes=0-99"}).status_code == 206
        thumbnail = client.get(video["thumbnail"])
        assert thumbnail.status_code == 200 and thumbnail.content[:2] == b"\xff\xd8"
        assert client.get(video["url"], headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        received_a = received(tmp_path / "receiver" / "output", files_a)
        assert len(received_a) == 3

        # B: imported, then Studio crashes mid-transfer while its sender stops answering.
        assert client.post(f"/api/montage/projects/{project_b}/import").status_code == 200
        total_b = sum(len(data) for data in files_b.values())
        partial = project(client, project_b, lambda view: 0 < (view["progress"]["verified_bytes"] or 0) < total_b // 2)
        before = partial["progress"]["verified_bytes"]
        b.pause()
        studio.kill()

        client = studio.start()
        listed = client.get("/api/montage").json()["projects"]
        assert sorted(view["id"] for view in listed) == sorted([project_a, project_b])
        reopened_a = client.get(f"/api/montage/projects/{project_a}").json()
        assert reopened_a["name"] == "Trip A" and reopened_a["state"] == "complete"
        assert {item["id"] for item in reopened_a["media"]} == {item["id"] for item in done_a["media"]}
        retained = project(client, project_b, lambda view: (view["progress"]["verified_bytes"] or 0) >= before, 90)
        assert retained["progress"]["verified_bytes"] < total_b  # the sender is stopped: what is there survived
        b.resume()
        done_b = project(client, project_b, described, 180)
        for name, item in by_name(done_b).items():
            assert hashlib.sha256(client.get(item["url"]).content).digest() == hashlib.sha256(files_b[name]).digest()
        assert {item["id"] for item in done_a["media"]}.isdisjoint(item["id"] for item in done_b["media"])

        # A fresh text for A, after the restart: the same project, and its files are not fetched again.
        across_restart = received(tmp_path / "receiver" / "output", files_a)
        # The same files: the receiver's restore may touch their times, never their place or bytes.
        assert {digest: ino for digest, (ino, _) in across_restart.items()} == {d: ino for d, (ino, _) in received_a.items()}
        again = client.post("/api/montage/links", json={"link": other_encodings(a.invitation)[0]})
        assert again.status_code == 200 and again.json()["id"] == project_a
        time.sleep(2)
        after = client.get(f"/api/montage/projects/{project_a}").json()
        assert after["state"] == "complete" and [item["id"] for item in after["media"]] == [
            item["id"] for item in reopened_a["media"]
        ]
        assert received(tmp_path / "receiver" / "output", files_a) == across_restart  # not written again
        studio.stop()
    finally:
        if studio.process and studio.process.poll() is None:
            studio.kill()
        for seeder in seeders:
            seeder.stop()

    logged = studio.log.read_text() + (tmp_path / "studio" / "montage.sqlite3").read_bytes().decode("latin-1")
    for invitation in (a.invitation, b.invitation):
        assert invitation.split("#", 1)[1][:24] not in logged  # no link in Studio's log or store
