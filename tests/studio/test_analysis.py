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

"""Media analysis through the shipped site: Montage imports labeled originals (made here with FFmpeg, nothing
external), Analyze runs them as jobs in Studio's job runtime with the real FFmpeg and NumPy stages, and a stand-in for
ComfyUI's HTTP API answers the description prompts the real describer sends. The real model runs in the Atlas check.
"""

import hashlib
import io
import json
import socket
import struct
import subprocess
import sys
import uuid
from pathlib import Path
from threading import Thread

import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from test_montage import FakeReceiver, ffmpeg, project, ready, until

from bundle.studio import StudioSettings, analysis
from bundle.studio.analysis import DescriberUnavailable, read_cuts, scene_ranges
from bundle.studio.describer import described
from bundle.website.core import create_app
from bundle.website.sites.studio import site_manifest

LINK = "https://portalis.live/c#analysis-fixtures"
KEY = "f" * 40
CUTS = (2.0, 3.5, 4.5)  # the labeled shot boundaries of the fixture, in seconds
FRAME = 1 / 30
MODEL = "qwen3vl_8b_int8_convrot.safetensors"
DIMS = 8


def fixtures(folder: Path, cuts: tuple[float, float, float] = CUTS) -> dict[str, bytes]:
    """Four shots cut at CUTS (moving test pattern, zooming fractal, noisy bars, a still color card), as a landscape
    file, as the same pixels displayed portrait by rotation metadata, without sound, with silence; a still; a file no
    tool reads; and a truncated video."""
    folder.mkdir(parents=True, exist_ok=True)
    run = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
    shots = [
        "testsrc2=size=320x180:rate=30",
        "mandelbrot=size=320x180:rate=30",
        "smptebars=size=320x180:rate=30",
        "color=c=0x305080:size=320x180:rate=30",
    ]
    lengths = [cuts[0], cuts[1] - cuts[0], cuts[2] - cuts[1], 6 - cuts[2]]
    inputs = [arg for shot in shots for arg in ("-f", "lavfi", "-i", shot)]
    chains = ";".join(f"[{i}:v]trim=0:{length},setpts=PTS-STARTPTS[s{i}]" for i, length in enumerate(lengths))
    graph = f"{chains};{''.join(f'[s{i}]' for i in range(4))}concat=n=4:v=1:a=0,format=yuv420p[v]"
    total = str(sum(lengths))
    landscape = folder / "landscape.mp4"
    sound = ["-f", "lavfi", "-i", "sine=f=440:r=48000"]
    encode = ["-t", total, "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", str(landscape)]
    subprocess.run([*run, *inputs, *sound, "-filter_complex", graph, "-map", "[v]", "-map", "4:a", *encode], check=True)
    subprocess.run(
        [*run, "-display_rotation", "90", "-i", str(landscape), "-c", "copy", str(folder / "portrait.mp4")], check=True
    )
    subprocess.run([*run, "-i", str(landscape), "-an", "-c", "copy", str(folder / "mute.mp4")], check=True)
    quiet = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-map", "0:v", "-map", "1:a", "-t", total]
    subprocess.run([*run, "-i", str(landscape), *quiet, "-c:v", "copy", "-c:a", "aac", str(folder / "silent.mp4")], check=True)
    subprocess.run(
        [*run, "-f", "lavfi", "-i", "color=c=orange:size=200x120", "-frames:v", "1", str(folder / "card.png")], check=True
    )
    names = ["landscape.mp4", "portrait.mp4", "mute.mp4", "silent.mp4", "card.png"]
    files = {name: (folder / name).read_bytes() for name in names}
    files["notes.bin"] = b"\x00\x01 not media"
    files["broken.mp4"] = files["landscape.mp4"][: len(files["landscape.mp4"]) // 3]
    return files


class FakeComfy:
    """ComfyUI's HTTP API as the describer uses it: the loader's model list, image upload, prompts that end at once
    with a description (and, like SaveConditioning, a conditioning file in the output folder), queue and history."""

    def __init__(self, output: Path, models: list[str]) -> None:
        self.output, self.models = output, models
        self.uploads: dict[str, bytes] = {}
        self.garbled = False  # answer uploads with a page instead of JSON, as a proxy or a broken ComfyUI might
        self.prompts: list[dict] = []
        self.history: dict[str, dict] = {}
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        self.port = listener.getsockname()[1]
        routes = [
            Route("/system_stats", lambda request: JSONResponse({"system": {"comfyui_version": "fake-1"}})),
            Route("/object_info/CLIPLoader", self._loader),
            Route("/upload/image", self._upload, methods=["POST"]),
            Route("/prompt", self._prompt, methods=["POST"]),
            Route("/history/{prompt_id}", self._history),
            Route("/queue", self._queue, methods=["GET", "POST"]),
            Route("/api/jobs", lambda request: JSONResponse({"jobs": []})),
        ]
        self.server = uvicorn.Server(uvicorn.Config(Starlette(routes=routes), log_level="warning"))
        self.thread = Thread(target=self.server.run, kwargs={"sockets": [listener]}, daemon=True)
        self.thread.start()
        while not self.server.started:
            self.thread.join(0.01)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)

    async def _queue(self, request: Request) -> Response:
        return JSONResponse({"queue_running": [], "queue_pending": []})

    async def _loader(self, request: Request) -> Response:
        return JSONResponse({"CLIPLoader": {"input": {"required": {"clip_name": [self.models], "type": [["qwen_image"]]}}}})

    async def _upload(self, request: Request) -> Response:
        if self.garbled:
            return Response(b"<html>Bad gateway</html>", media_type="text/html")
        boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
        fields, filename = {}, None
        for part in (await request.body()).split(b"--" + boundary)[1:-1]:
            head, _, value = part[2:-2].partition(b"\r\n\r\n")  # each part sits between CRLFs
            disposition = head.decode().split("\r\n")[0]
            field = disposition.split('name="', 1)[1].split('"', 1)[0]
            if 'filename="' in disposition:
                filename = disposition.split('filename="', 1)[1].split('"', 1)[0]
            fields[field] = value
        self.uploads[f"{fields['subfolder'].decode()}/{filename}"] = fields["image"]
        return JSONResponse({"name": filename, "subfolder": fields["subfolder"].decode(), "type": "input"})

    async def _prompt(self, request: Request) -> Response:
        prompt = (await request.json())["prompt"]
        self.prompts.append(prompt)
        prompt_id = str(uuid.uuid4())
        image = self.uploads[prompt["keyframe"]["inputs"]["image"]]
        text = f"A keyframe numbered {hashlib.sha256(image).hexdigest()[:8]}."
        prefix = self.output / prompt["save"]["inputs"]["filename_prefix"]
        prefix.parent.mkdir(parents=True, exist_ok=True)
        tensor = np.arange(3 * DIMS, dtype=np.float32).reshape(1, 3, DIMS) + len(self.prompts)
        header = json.dumps(
            {"conditioning": {"dtype": "F32", "shape": [1, 3, DIMS], "data_offsets": [0, tensor.nbytes]}}
        ).encode()
        (prefix.parent / f"{prefix.name}_00001_.safetensors").write_bytes(
            struct.pack("<Q", len(header)) + header + tensor.tobytes()
        )
        self.history[prompt_id] = {
            "status": {"status_str": "success", "completed": True, "messages": []},
            "outputs": {"words": {"text": [text]}},
        }
        return JSONResponse({"prompt_id": prompt_id, "number": len(self.prompts), "node_errors": {}})

    async def _history(self, request: Request) -> Response:
        prompt_id = request.path_params["prompt_id"]
        return JSONResponse({prompt_id: self.history[prompt_id]} if prompt_id in self.history else {})


def studio(tmp_path: Path, comfy_port: int, receiver: FakeReceiver) -> TestClient:
    settings = StudioSettings(
        gpu_command=(sys.executable, "-c", "pass"),
        comfy_port=comfy_port,
        data_dir=tmp_path / "studio",
        workflow_seeds=None,
        portalis_root=receiver.output.parent,
        comfy_output=tmp_path / "comfy-output",
    )
    return TestClient(create_app(site_manifest(settings)))


def imported(app: TestClient, receiver: FakeReceiver, files: dict[str, bytes]) -> str:
    """The fixtures imported through Montage, each verified and described."""
    ready(app)
    project_id = app.post("/api/montage/links", json={"link": LINK, "name": "Fixtures"}).json()["id"]
    receiver.reveal(KEY)
    project(app, project_id, lambda view: view["state"] == "ready")
    app.post(f"/api/montage/projects/{project_id}/import")
    project(app, project_id, lambda view: view["phase"] == "download_requested")
    for entry in range(len(files)):
        receiver.complete(KEY, entry)
    project(app, project_id, lambda view: all(item["preview"] is not None for item in view["media"]), 30)
    return project_id


def analysed(app: TestClient, project_id: str) -> dict:
    app.post(f"/api/montage/projects/{project_id}/analyze")
    finished = {"succeeded", "failed", "unsupported"}
    return project(
        app,
        project_id,
        lambda view: all((item["analysis"] or {}).get("state") in finished for item in view["media"]),
        120,
    )


def stage_files(root: Path) -> dict[str, int]:
    return {str(path.relative_to(root)): path.stat().st_mtime_ns for path in root.rglob("*") if path.is_file()}


@ffmpeg
def test_analysis_finds_the_labeled_cuts_upright_and_reuses_every_stage_after_a_restart(tmp_path, receiver):
    files = fixtures(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            view = analysed(app, project_id)
            manifest = app.get(f"/api/montage/projects/{project_id}/analysis").json()
            items = {item["name"]: item for item in view["media"]}
            landscape = items["landscape.mp4"]["analysis"]
            keyframe = app.get(landscape["scenes"][1]["keyframe"])
            proxy = app.get(landscape["proxy"])
            job = app.get(f"/api/jobs/{landscape['job']}").json()
        prompts = len(comfy.prompts)
        analysis_root = tmp_path / "studio" / "analysis"
        before = stage_files(analysis_root)
        old_jobs = {source["analysis_job"] for source in manifest["sources"] if source["analysis_job"]}
        with studio(tmp_path, comfy.port, receiver) as app:  # Studio restarted: every stage is found on disk
            receiver.restart()
            ready(app)
            for job_id in old_jobs:  # Re-run, as from the job page: a new job for the same file
                app.post(f"/api/jobs/{job_id}/rerun")
            rerun = until(
                lambda: app.get(f"/api/montage/projects/{project_id}/analysis").json(),
                lambda m: all(
                    s["analysis_job"] not in old_jobs and s["state"] in ("succeeded", "failed")
                    for s in m["sources"]
                    if s["analysis_job"]
                ),
                120,
            )
    finally:
        comfy.stop()

    sources = {source["name"]: source for source in manifest["sources"]}
    assert manifest["version"] == 1 and manifest["time_basis"] == "source seconds"
    for name in ("landscape.mp4", "portrait.mp4", "mute.mp4", "silent.mp4"):
        source = sources[name]
        starts = [scene["start_s"] for scene in source["scenes"]]
        assert source["state"] == "succeeded" and len(starts) == len(CUTS) + 1, (name, starts)
        assert all(abs(found - label) <= FRAME for found, label in zip(starts[1:], CUTS, strict=True)), (name, starts)
        assert source["scenes"][-1]["end_s"] == pytest.approx(6.0, abs=0.1)
        assert source["sha256"] == hashlib.sha256(files[name]).hexdigest()
        assert all(scene["description"].startswith("A keyframe numbered ") for scene in source["scenes"])
        assert [scene["embedding"] for scene in source["scenes"]] == [0, 1, 2, 3]
        assert source["semantics"]["model"] == MODEL and source["semantics"]["runtime"] == "ComfyUI fake-1"
        assert source["semantics"]["embedding_dims"] == DIMS and source["embeddings"].endswith(".npy")
    # Orientation: the rotated file is shown portrait, from the same coded pixels, with the same cuts.
    assert sources["landscape.mp4"]["orientation"] == "landscape" and sources["landscape.mp4"]["video"]["rotation"] == 0
    portrait = sources["portrait.mp4"]
    assert portrait["orientation"] == "portrait" and portrait["video"]["rotation"] == 90
    assert (portrait["video"]["coded_width"], portrait["video"]["width"], portrait["video"]["height"]) == (320, 180, 320)
    # Picture metrics follow the content: the test pattern moves and its camera reads steady; the flat color card does
    # not move, and no camera move can be read from it, so its stability is unknown rather than perfect.
    moving, card = sources["landscape.mp4"]["scenes"][0]["metrics"], sources["landscape.mp4"]["scenes"][3]["metrics"]
    assert moving["motion"] > card["motion"] and card["motion"] < 1
    assert moving["stability"] is not None and card["camera"] is None and card["stability"] is None
    assert 0 < card["exposure"] < 1 and card["sharpness"] < moving["sharpness"]
    # Sound: a tone, digital silence, none at all.
    assert (
        sources["landscape.mp4"]["silent"] is False
        and sources["landscape.mp4"]["scenes"][0]["metrics"]["audio_rms_db"] > -30  # FFmpeg's sine is at 1/8 of full scale
    )
    assert sources["silent.mp4"]["silent"] is True and sources["silent.mp4"]["scenes"][0]["metrics"]["silent"] is True
    assert (
        sources["mute.mp4"]["silent"] is None
        and {"field": "audio", "reason": "no sound stream"} in sources["mute.mp4"]["unavailable"]
    )
    # A still is one scene without a duration; a file no tool reads is not analysed; a broken one fails visibly.
    card_source = sources["card.png"]
    assert card_source["kind"] == "image" and [(s["start_s"], s["end_s"]) for s in card_source["scenes"]] == [(0.0, None)]
    assert sources["notes.bin"]["state"] == "unsupported" and sources["notes.bin"]["analysis_job"] is None
    assert sources["broken.mp4"]["state"] == "failed" and sources["broken.mp4"]["error"].startswith("ffprobe failed: ")
    # Playable references: the keyframe and the proxy are served; the job is a Studio job with the manifest as output.
    assert keyframe.status_code == 200 and keyframe.content[:2] == b"\xff\xd8"
    assert proxy.status_code == 200 and proxy.headers["content-type"] == "video/mp4"
    assert job["provider"] == "analysis" and job["state"] == "succeeded" and job["assets"][0]["path"].endswith(".json")
    # Restart: the reruns recompute nothing and ask the model nothing; the manifest is the same.
    assert len(comfy.prompts) == prompts
    after = stage_files(analysis_root)
    assert {name: stamp for name, stamp in after.items() if name in before} == before
    assert set(after) == set(before)

    def same(m: dict) -> list[dict]:
        return [{k: v for k, v in s.items() if k != "analysis_job"} for s in m["sources"]]

    assert same(rerun) == same(manifest)
    # Originals: never changed.
    for name, data in files.items():
        assert (receiver.output / KEY / name).read_bytes() == data


@ffmpeg
@pytest.mark.parametrize("frames", [7, 12])
def test_analysis_keeps_a_partial_sampling_interval_in_a_short_mov(tmp_path, receiver, frames):
    source = tmp_path / "short.mov"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=96x128:rate=30",
            "-frames:v",
            str(frames),
            "-c:v",
            "libx264",
            str(source),
        ],
        check=True,
    )
    files = {source.name: source.read_bytes()}
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            (item,) = analysed(app, imported(app, receiver, files))["media"]
            result = item["analysis"]
            assert result["state"] == "succeeded", result.get("error")
            (scene,) = result["scenes"]
            assert scene["start_s"] == 0 and scene["end_s"] == pytest.approx(frames / 30, abs=0.001)
            assert app.get(scene["keyframe"]).content.startswith(b"\xff\xd8")
    finally:
        comfy.stop()
    root = tmp_path / "studio" / "analysis"
    (manifest_path,) = root.glob("*/manifest-*.json")
    manifest = json.loads(manifest_path.read_bytes())
    times = [sample["t"] for sample in manifest["signals"]["samples"]]
    assert times == [sample["t"] for sample in manifest["attention"]["samples"]]
    assert times == ([0.0] if frames == 7 else [0.0, 0.25])
    assert manifest["fingerprints"]["count"] == 1
    assert (receiver.output / KEY / source.name).read_bytes() == files[source.name]


def test_a_heic_still_is_sized_previewed_and_analysed_from_its_decoded_picture(tmp_path, receiver):
    pillow_heif = pytest.importorskip("pillow_heif")
    from PIL import Image

    encoded = io.BytesIO()
    pillow_heif.from_pillow(Image.new("RGB", (48, 96), (200, 40, 40))).save(encoded, quality=90)
    files = {"IMG_0001.HEIC": encoded.getvalue()}
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            (item,) = analysed(app, project_id)["media"]
            proxy = app.get(item["analysis"]["proxy"])
    finally:
        comfy.stop()
    assert (item["info"]["kind"], item["info"]["width"], item["info"]["height"]) == ("image", 48, 96)
    assert item["analysis"]["state"] == "succeeded" and item["analysis"]["orientation"] == "portrait"
    assert proxy.status_code == 200 and proxy.content[:2] == b"\xff\xd8"  # FFmpeg read the decoded picture
    (decoded,) = (tmp_path / "studio" / "pictures").iterdir()
    assert decoded.name.startswith(hashlib.sha256(files["IMG_0001.HEIC"]).hexdigest())
    assert (receiver.output / KEY / "IMG_0001.HEIC").read_bytes() == files["IMG_0001.HEIC"]  # the original unchanged


@ffmpeg
@pytest.mark.parametrize(
    ("selector", "expected"),
    [("between(t,2.31,3.3)+between(t,4.7,5.3)", (True, False, True, False)), ("lt(t,1.8)", (False, None, None, None))],
    ids=["delayed-and-sparse", "ends-before-later-shots"],
)
def test_scene_audio_follows_the_original_clock(tmp_path, receiver, selector, expected):
    originals = tmp_path / "originals"
    cuts = (2.3, 3.4, 4.4)  # Deliberately off the 0.5 s audio grid.
    fixtures(originals, cuts)
    source = originals / "timed.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(originals / "landscape.mp4"),
            "-af",
            f"aselect='{selector}'",
            "-c:v",
            "copy",
            "-c:a",
            "pcm_s16le",
            str(source),
        ],
        check=True,
    )
    files = {source.name: source.read_bytes()}
    receiver.offer(KEY, files, LINK)
    with studio(tmp_path, 9, receiver) as app:
        project_id = imported(app, receiver, files)
        analysed(app, project_id)
        result = app.get(f"/api/montage/projects/{project_id}/analysis").json()["sources"][0]
    assert result["state"] == "succeeded", result.get("error")
    assert [scene["start_s"] for scene in result["scenes"]] == pytest.approx([0.0, *cuts], abs=FRAME)
    metrics = [scene["metrics"] for scene in result["scenes"]]
    assert tuple(m["silent"] for m in metrics) == expected, metrics
    for metric, silent in zip(metrics, expected, strict=True):
        rms = metric["audio_rms_db"]
        if silent is None:
            assert rms is None
        elif silent:
            assert rms < -80
        else:
            assert -30 < rms < -18
    assert (receiver.output / KEY / source.name).read_bytes() == files[source.name]


@ffmpeg
def test_descriptions_unavailable_without_the_model_are_filled_on_the_next_run(tmp_path, receiver):
    files = {name: data for name, data in fixtures(tmp_path / "originals").items() if name == "landscape.mp4"}
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [])  # ComfyUI without the model: nothing is downloaded
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            first = analysed(app, project_id)["media"][0]["analysis"]
            comfy.models.append(MODEL)  # the owner installed it
            app.post(f"/api/jobs/{first['job']}/rerun")
            job_id = until(
                lambda: app.get(f"/api/montage/projects/{project_id}").json()["media"][0]["analysis"],
                lambda analysis: analysis["job"] != first["job"] and analysis["state"] == "succeeded",
                60,
            )
            second = app.get(f"/api/montage/projects/{project_id}").json()["media"][0]["analysis"]
    finally:
        comfy.stop()
    assert job_id and first["state"] == "succeeded" and comfy.prompts
    assert {"field": "description", "reason": f"{MODEL} is not installed in ComfyUI's text encoders"} in first["unavailable"]
    assert all(scene["description"] is None for scene in first["scenes"])
    assert all(scene["description"] for scene in second["scenes"]) and second["unavailable"] == []
    assert [s["start_s"] for s in second["scenes"]] == [s["start_s"] for s in first["scenes"]]


@ffmpeg
def test_an_unexpected_error_fails_the_analysis_visibly_and_an_unreadable_comfyui_answer_only_drops_descriptions(
    tmp_path, receiver, monkeypatch
):
    files = {name: data for name, data in fixtures(tmp_path / "originals").items() if name == "landscape.mp4"}
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    comfy.garbled = True
    measured = analysis.scene_metrics

    def defect(*args, **kwargs):
        raise RuntimeError("a metric Studio cannot compute")

    monkeypatch.setattr(analysis, "scene_metrics", defect)
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            failed = analysed(app, project_id)["media"][0]["analysis"]
            job = app.get(f"/api/jobs/{failed['job']}").json()
            monkeypatch.setattr(analysis, "scene_metrics", measured)  # the defect fixed: Re-run recovers
            app.post(f"/api/jobs/{failed['job']}/rerun")
            until(
                lambda: app.get(f"/api/montage/projects/{project_id}").json()["media"][0]["analysis"],
                lambda view: view["job"] != failed["job"] and view["state"] in ("succeeded", "failed"),
                60,
            )
            recovered = app.get(f"/api/montage/projects/{project_id}").json()["media"][0]["analysis"]
    finally:
        comfy.stop()
    error = "Studio could not analyse this file (RuntimeError: a metric Studio cannot compute)"
    assert failed["state"] == "failed" and failed["error"] == error
    assert job["state"] == "failed" and job["error"] == error and job["finished_at"]
    assert recovered["state"] == "succeeded" and len(recovered["scenes"]) == len(CUTS) + 1
    assert all(scene["description"] is None for scene in recovered["scenes"]) and not comfy.prompts
    assert {"field": "description", "reason": "ComfyUI refused the image upload (200)"} in recovered["unavailable"]
    assert (receiver.output / KEY / "landscape.mp4").read_bytes() == files["landscape.mp4"]


@ffmpeg
@pytest.mark.parametrize("bad_history", ["html", "array", "invalid-entry"])
def test_unreadable_history_keeps_scene_metrics_and_descriptions_can_be_retried(tmp_path, receiver, bad_history):
    class UnreliableHistory(FakeComfy):
        broken = True
        polled: set[str]

        async def _history(self, request: Request) -> Response:
            prompt_id = request.path_params["prompt_id"]
            if self.broken:
                if bad_history == "html":
                    return Response(b"<html>Bad gateway</html>", media_type="text/html")
                if bad_history == "array":
                    return JSONResponse([])
                return JSONResponse({prompt_id: None})
            if prompt_id not in self.polled:
                self.polled.add(prompt_id)
                return JSONResponse({})  # A prompt can still be pending on the first poll.
            return await super()._history(request)

    files = {name: data for name, data in fixtures(tmp_path / "originals").items() if name == "landscape.mp4"}
    receiver.offer(KEY, files, LINK)
    comfy = UnreliableHistory(tmp_path / "comfy-output", [MODEL])
    comfy.polled = set()
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            view_url = f"/api/montage/projects/{project_id}"
            first = analysed(app, project_id)["media"][0]["analysis"]
            assert first["state"] == "succeeded", first.get("error")
            scenes = first["scenes"]
            assert [scene["start_s"] for scene in scenes] == pytest.approx([0.0, *CUTS], abs=FRAME)
            assert scenes[0]["metrics"]["motion"] > 0 and scenes[0]["metrics"]["audio_rms_db"] > -30
            assert all(scene["description"] is None for scene in scenes)
            assert {"field": "description", "reason": "ComfyUI returned unreadable prompt history"} in first["unavailable"]
            assert len(comfy.prompts) == len(scenes)

            comfy.broken = False
            assert app.post(f"/api/jobs/{first['job']}/rerun").status_code == 201
            retried = until(
                lambda: app.get(view_url).json()["media"][0]["analysis"],
                lambda view: view["job"] != first["job"] and view["state"] in ("succeeded", "failed"),
                60,
            )
            assert retried["state"] == "succeeded", retried.get("error")
            assert retried["unavailable"] == []
            for previous, current in zip(scenes, retried["scenes"], strict=True):
                assert current["description"].startswith("A keyframe numbered ")
                assert current["start_s"] == previous["start_s"] and current["end_s"] == previous["end_s"]
                assert current["metrics"] == previous["metrics"]
            assert len(comfy.polled) == len(scenes)
    finally:
        comfy.stop()


def test_a_comfyui_history_entry_studio_cannot_read_leaves_the_description_unavailable():
    ok = {"status": {"status_str": "success", "messages": []}, "outputs": {"words": {"text": [" A dog runs. "]}}}
    assert described(ok) == "A dog runs."
    unreadable = [
        {"status": {"status_str": "error", "messages": [["execution_error"]]}},  # a message without its payload
        {"status": {"status_str": "error", "messages": 5}},
        {"status": "done", "outputs": {}},
        {"outputs": {"words": {"text": {"0": "words"}}}},
        [],
    ]
    for entry in unreadable:
        with pytest.raises(DescriberUnavailable, match="ComfyUI's answer could not be read"):
            described(entry)
    failure = {"node_type": "TextGenerate", "exception_message": "out of memory\n"}
    with pytest.raises(DescriberUnavailable, match=r"^TextGenerate: out of memory$"):
        described({"status": {"status_str": "error", "messages": [["execution_error", failure]]}})
    with pytest.raises(DescriberUnavailable, match="no description"):
        described({"outputs": {"words": {"text": ["  "]}}})


def test_cuts_closer_than_the_minimum_scene_do_not_open_scenes():
    log = "[scdet @ 0x1] lavfi.scd.score: 18.1, lavfi.scd.time: 2\n[scdet @ 0x1] lavfi.scd.score: 12.0, lavfi.scd.time: 2.2\n"
    log += "[scdet @ 0x1] lavfi.scd.score: 30.5, lavfi.scd.time: 5.9\n"
    cuts = read_cuts(log)
    assert cuts == [(2.0, 18.1), (2.2, 12.0), (5.9, 30.5)]
    assert scene_ranges(cuts, 6.0, 0.5) == [(0.0, 2.0, None), (2.0, 6.0, 18.1)]
    assert scene_ranges([], 3.0, 0.5) == [(0.0, 3.0, None)]


def test_analysis_is_refused_outside_montage(tmp_path):
    settings = StudioSettings(
        gpu_command=(sys.executable, "-c", "pass"), comfy_port=9, data_dir=tmp_path / "s", workflow_seeds=None
    )
    with TestClient(create_app(site_manifest(settings))) as app:
        refused = app.post("/api/jobs", json={"provider": "analysis"})
    assert refused.status_code == 422 and "Montage" in refused.json()["detail"]
