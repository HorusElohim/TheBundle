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

"""Reproducible cinematic benchmark of the ComfyUI pod: run on the GPU host, standard library only.

Each profile is an official ComfyUI template, exported to API format from the pinned frontend, with a few inputs
overridden. A profile runs twice: cold (models unloaded and caches cleared first) and warm (next seed). For every run
it records the versions, model checksums, runtime, peak VRAM, peak host memory and the output files.

    python bench.py --list
    python bench.py wan22-14b-t2v-lightning
    python bench.py --report    # Markdown table of every recorded result
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
POD = HERE.parent
COMFY = "http://127.0.0.1:8188"
SEED = 20261219

CINEMATIC_PROMPT = (
    "Cinematic wide shot at golden hour: a lone rider on a black horse gallops along a misty mountain ridge, the camera "
    "tracking alongside in a smooth dolly move. Long shadows, volumetric light through drifting fog, dust kicked up by "
    "hooves, anamorphic lens flare, shallow depth of field, rich film grain, 35mm film look."
)

WAN = "video_wan2_2_14B_t2v"
LTX = "video_ltx2_3_t2v"
PROFILES: dict[str, dict] = {
    "wan22-14b-t2v": {
        "template": WAN,
        "summary": "Wan 2.2 14B T2V fp8, template defaults: 640x640, 81 frames at 16 fps, 20 steps (10+10), cfg 3.5",
        "seed": ("128:81", "noise_seed"),
        "save": "80",
        "inputs": {"128:89": {"text": CINEMATIC_PROMPT}},
    },
    "wan22-14b-t2v-lightning": {
        "template": WAN,
        "summary": "Wan 2.2 14B T2V fp8 + lightx2v 4-step LoRA: 640x640, 81 frames at 16 fps, 4 steps (2+2), cfg 1",
        "seed": ("128:81", "noise_seed"),
        "save": "80",
        "inputs": {"128:89": {"text": CINEMATIC_PROMPT}, "128:129": {"value": True}},
    },
    "wan22-14b-t2v-lightning-720p": {
        "template": WAN,
        "summary": "Wan 2.2 14B T2V fp8 + lightx2v 4-step LoRA: 1280x720, 81 frames at 16 fps, 4 steps (2+2), cfg 1",
        "seed": ("128:81", "noise_seed"),
        "save": "80",
        "inputs": {"128:89": {"text": CINEMATIC_PROMPT}, "128:129": {"value": True}, "128:74": {"width": 1280, "height": 720}},
    },
    "ltx23-t2v": {
        "template": LTX,
        "summary": "LTX-2.3 22B fp8 + distilled LoRA, template defaults: 1280x720 (two-stage x2 upscale), 5 s at 25 fps "
        "with audio, prompt enhancement by Gemma 3 12B",
        "seed": ("267:237", "noise_seed"),
        "save": "75",
        "inputs": {"267:266": {"value": CINEMATIC_PROMPT}},
    },
}

LOADER_INPUTS = {  # loader input name -> models folder
    "unet_name": "diffusion_models",
    "clip_name": "text_encoders",
    "text_encoder": "text_encoders",
    "vae_name": "vae",
    "lora_name": "loras",
    "ckpt_name": "checkpoints",
    "model_name": "latent_upscale_models",
}


def comfy(path: str, payload: dict | None = None, timeout: float = 30) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(COMFY + path, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
    return json.loads(body) if body else {}


def workflow_for(profile: dict, seed: int, prefix: str) -> dict:
    workflow = json.loads((HERE / "workflows" / f"{profile['template']}.api.json").read_text(encoding="utf-8"))
    for node, inputs in profile["inputs"].items():
        workflow[node]["inputs"].update(inputs)
    node, name = profile["seed"]
    workflow[node]["inputs"][name] = seed
    workflow[profile["save"]]["inputs"]["filename_prefix"] = prefix
    return workflow


def used_models(workflow: dict) -> list[dict]:
    """Every model file the workflow loads, with its size and SHA-256."""
    files = sorted(
        {
            (LOADER_INPUTS[name], value)
            for node in workflow.values()
            for name, value in node["inputs"].items()
            if name in LOADER_INPUTS
        }
    )
    models = []
    for folder, name in files:
        path = POD / "data" / "models" / folder / name
        models.append({"file": f"{folder}/{name}", "bytes": path.stat().st_size, "sha256": sha256(path)})
    return models


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(16 * 1024**2):
            digest.update(chunk)
    return digest.hexdigest()


class PeakSampler:
    """Peak GPU memory (nvidia-smi, every 200 ms) and peak host memory and swap (/proc/meminfo) during a run."""

    def __init__(self) -> None:
        self.vram_mib = 0
        self.ram_used_bytes = 0
        self.swap_used_bytes = 0
        self._gpu = subprocess.Popen(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits", "-lms", "200"],
            stdout=subprocess.PIPE,
            text=True,
        )
        self._stop = threading.Event()
        self._threads = [
            threading.Thread(target=self._read_gpu, daemon=True),
            threading.Thread(target=self._read_host, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def _read_gpu(self) -> None:
        for line in self._gpu.stdout:
            if line.strip().isdigit():
                self.vram_mib = max(self.vram_mib, int(line))

    def _read_host(self) -> None:
        while not self._stop.wait(0.5):
            memory = {
                name: int(value.split()[0]) * 1024
                for name, _, value in (line.partition(":") for line in Path("/proc/meminfo").read_text().splitlines())
            }
            self.ram_used_bytes = max(self.ram_used_bytes, memory["MemTotal"] - memory["MemAvailable"])
            self.swap_used_bytes = max(self.swap_used_bytes, memory["SwapTotal"] - memory["SwapFree"])

    def stop(self) -> dict:
        self._stop.set()
        self._gpu.terminate()
        self._gpu.wait()
        for thread in self._threads:
            thread.join()
        return {
            "peak_vram_mib": self.vram_mib,
            "peak_host_ram_gib": round(self.ram_used_bytes / 1024**3, 1),
            "peak_swap_gib": round(self.swap_used_bytes / 1024**3, 1),
        }


def history(prompt_id: str) -> dict | None:
    """The prompt's history entry; None while running, or while saving a large video keeps ComfyUI from answering."""
    try:
        return comfy(f"/history/{prompt_id}").get(prompt_id)
    except TimeoutError:
        return None


def run_once(workflow: dict) -> dict:
    """Queue the workflow and wait for its history entry; ComfyUI's own timestamps give the runtime."""
    sampler = PeakSampler()
    started = time.monotonic()
    prompt_id = comfy("/prompt", {"prompt": workflow, "client_id": str(uuid.uuid4())})["prompt_id"]
    while not (entry := history(prompt_id)) or not entry["status"].get("completed", False):
        if entry and entry["status"].get("status_str") == "error":
            break
        time.sleep(1)
    wall_s = time.monotonic() - started
    peaks = sampler.stop()
    messages = dict((kind, data) for kind, data in entry["status"]["messages"])
    if entry["status"].get("status_str") != "success":
        error = messages.get("execution_error", {})
        raise RuntimeError(f"{error.get('node_type')} {error.get('node_id')}: {error.get('exception_message', messages)}")
    runtime_s = (messages["execution_success"]["timestamp"] - messages["execution_start"]["timestamp"]) / 1000
    outputs = [
        f"data/output/{item.get('subfolder', '')}/{item['filename']}".replace("//", "/")
        for node in entry["outputs"].values()
        for items in node.values()
        if isinstance(items, list)
        for item in items
        if isinstance(item, dict) and "filename" in item
    ]
    return {"prompt_id": prompt_id, "runtime_s": round(runtime_s, 1), "wall_s": round(wall_s, 1), **peaks, "outputs": outputs}


def benchmark(name: str) -> dict:
    profile = PROFILES[name]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stats = comfy("/system_stats")
    system, device = stats["system"], stats["devices"][0]
    record = {
        "profile": name,
        "summary": profile["summary"],
        "template": profile["template"],
        "prompt": CINEMATIC_PROMPT,
        "started_at": stamp,
        "comfyui": system["comfyui_version"],
        "packages": {package["name"]: package["installed"] for package in system["comfy_package_versions"]},
        "pytorch": system["pytorch_version"],
        "argv": system["argv"][1:],
        "gpu": device["name"],
        "vram_total_mib": device["vram_total"] // 1024**2,
        "host_ram_gib": round(system["ram_total"] / 1024**3, 1),
        "runs": [],
    }
    comfy("/free", {"unload_models": True, "free_memory": True})
    time.sleep(5)
    for kind, seed in (("cold", SEED), ("warm", SEED + 1)):
        print(f"{name}: {kind} run, seed {seed}", flush=True)
        run = run_once(workflow_for(profile, seed, f"bench/{name}/{stamp}-{kind}"))
        record["runs"].append({"kind": kind, "seed": seed, **run})
        print(f"{name}: {kind} {run['runtime_s']} s, peak VRAM {run['peak_vram_mib']} MiB", flush=True)
    record["models"] = used_models(workflow_for(profile, SEED, ""))  # hashed after the runs, so the cold run stays cold
    results = HERE / "results"
    results.mkdir(exist_ok=True)
    (results / f"{stamp}-{name}.json").write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    return record


def report() -> str:
    """One Markdown row per recorded run, oldest first."""
    rows = [
        "| Profile | Run | Runtime | Peak VRAM | Peak host RAM / swap | Output |",
        "|---|---|---|---|---|---|",
    ]
    for path in sorted((HERE / "results").glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        for run in record["runs"]:
            rows.append(
                f"| `{record['profile']}` | {run['kind']} (seed {run['seed']}) | {run['runtime_s']:.0f} s "
                f"| {run['peak_vram_mib'] / 1024:.1f} GiB | {run['peak_host_ram_gib']} / {run['peak_swap_gib']} GiB "
                f"| `{run['outputs'][0] if run['outputs'] else '-'}` |"
            )
    return "\n".join(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("profiles", nargs="*", metavar="PROFILE")
    parser.add_argument("--list", action="store_true", help="list the profiles")
    parser.add_argument("--report", action="store_true", help="print every recorded result as a Markdown table")
    args = parser.parse_args()
    if args.report:
        print(report())
        return 0
    if unknown := set(args.profiles) - set(PROFILES):
        parser.error(f"unknown profiles: {', '.join(sorted(unknown))}")
    if args.list or not args.profiles:
        for name, profile in PROFILES.items():
            print(f"{name}: {profile['summary']}")
        return 0
    for name in args.profiles:
        benchmark(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
