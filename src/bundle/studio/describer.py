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

"""Keyframes described by a local vision-language model through the host's ComfyUI, and their descriptions embedded.

One small prompt per keyframe: ComfyUI's `TextGenerate` (greedy decoding, so the same keyframe gets the same words)
reads the keyframe with the installed text encoder's vision tower, and `CLIPTextEncode` with the same model turns the
words into hidden states, saved by `SaveConditioning`; their mean over tokens, L2-normalized, is the embedding. Only
derived keyframes go to ComfyUI, uploaded under `studio-analysis/` in its input folder; nothing leaves the host and
no model is downloaded: a model ComfyUI does not list makes descriptions unavailable, with that reason.
"""

from __future__ import annotations

import asyncio
import json
import struct
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from bundle.core import logger

from .analysis import AnalysisConfig, DescriberUnavailable, Description
from .assets import inside
from .comfy import ComfyProvider, ComfyRejected, ComfyUnavailable

log = logger.get_logger(__name__)

FOLDER = "studio-analysis"  # in ComfyUI's input folder (keyframes) and output folder (conditioning, removed once read)
PROMPT_TIMEOUT_S = 600.0  # the first prompt also loads the model
POLL_S = 0.25
LOST_CHECK_S = 5.0
DTYPES = {"F32": "<f4", "F16": "<f2", "BF16": "bf16"}
EMBEDDING_METHOD = "mean over tokens of the model's CLIPTextEncode hidden states for the description, L2-normalized"


def read_tensor(data: bytes, name: str) -> np.ndarray:
    """Tensor `name` of a safetensors file, as float32."""
    (length,) = struct.unpack("<Q", data[:8])
    header = json.loads(data[8 : 8 + length])
    entry = header[name]
    start, end = entry["data_offsets"]
    raw = data[8 + length + start : 8 + length + end]
    if entry["dtype"] == "BF16":
        values = (np.frombuffer(raw, dtype="<u2").astype(np.uint32) << 16).view(np.float32)
    else:
        values = np.frombuffer(raw, dtype=DTYPES[entry["dtype"]]).astype(np.float32)
    return values.reshape(entry["shape"])


def pooled(conditioning: np.ndarray) -> list[float]:
    vector = conditioning.reshape(-1, conditioning.shape[-1]).mean(axis=0)
    norm = float(np.linalg.norm(vector))
    return [round(float(value), 6) for value in (vector / norm if norm else vector)]


def described(entry: Any) -> str:
    """The description in a finished prompt's history entry. ComfyUI's own failure, no text, or an entry in a form
    Studio cannot read leaves the description unavailable, with the reason, rather than failing the analysis."""
    try:
        status = entry.get("status") or {}
        if status.get("status_str") == "error":
            failure = next((m[1] for m in status.get("messages", []) if m[0] == "execution_error"), {})
            raise DescriberUnavailable(
                f"{failure.get('node_type', 'ComfyUI')}: {str(failure.get('exception_message', 'failed')).strip()}"
            )
        texts = ((entry.get("outputs") or {}).get("words") or {}).get("text") or []
        text = str(texts[0]).strip() if texts else ""
    except (AttributeError, IndexError, KeyError, TypeError) as error:
        raise DescriberUnavailable(f"ComfyUI's answer could not be read ({type(error).__name__}: {error})") from None
    if not text:
        raise DescriberUnavailable("the model returned no description")
    return text


class ComfyDescriber:
    """The `Describer` of the analysis on the host's ComfyUI. `model_state(name)` says whether Studio's inventory
    verified the model file, and its catalogued SHA-256."""

    def __init__(
        self,
        comfy: ComfyProvider,
        output_root: Path | None,
        model_state: Callable[[str], tuple[str | None, str | None]] | None = None,
    ) -> None:
        self.comfy, self.output_root = comfy, output_root
        self._model_state = model_state or (lambda name: (None, None))

    async def identity(self, config: AnalysisConfig) -> dict[str, str | None]:
        try:
            stats = await self.comfy.system_stats()
            loader = await self.comfy.node_info("CLIPLoader")
        except ComfyUnavailable as error:
            raise DescriberUnavailable(f"ComfyUI is not reachable: {error}") from None
        names = (loader.get("input", {}).get("required", {}).get("clip_name") or [[]])[0]
        if config.describer_model not in names:
            raise DescriberUnavailable(f"{config.describer_model} is not installed in ComfyUI's text encoders")
        sha, state = self._model_state(config.describer_model)
        version = (stats.get("system") or {}).get("comfyui_version")
        return {"runtime": f"ComfyUI {version}", "model_sha256": sha, "model_state": state}

    def _prompt(self, image: str, config: AnalysisConfig, prefix: str) -> dict[str, Any]:
        prompt: dict[str, Any] = {
            "loader": {
                "class_type": "CLIPLoader",
                "inputs": {"clip_name": config.describer_model, "type": config.describer_type},
            },
            "keyframe": {"class_type": "LoadImage", "inputs": {"image": image}},
            "describe": {
                "class_type": "TextGenerate",
                "inputs": {
                    "clip": ["loader", 0],
                    "prompt": config.describer_prompt,
                    "max_length": config.describer_tokens,
                    "sampling_mode": "off",
                    "image": ["keyframe", 0],
                },
            },
            "words": {"class_type": "PreviewAny", "inputs": {"source": ["describe", 0]}},
        }
        if self.output_root is not None:
            prompt["encode"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": ["loader", 0], "text": ["describe", 0]}}
            prompt["save"] = {
                "class_type": "SaveConditioning",
                "inputs": {"conditioning": ["encode", 0], "filename_prefix": prefix},
            }
        return prompt

    async def describe(self, keyframe: Path, config: AnalysisConfig) -> Description:
        prefix = f"{FOLDER}/{uuid.uuid4().hex}"
        try:
            image = await self.comfy.upload_image(
                keyframe.read_bytes(), f"{keyframe.parent.parent.name[:16]}-{keyframe.parent.name}-{keyframe.name}", FOLDER
            )
            prompt_id = await self.comfy.submit(self._prompt(image, config, prefix), None)
            entry = await self._finished(prompt_id)
        except (ComfyUnavailable, ComfyRejected) as error:
            raise DescriberUnavailable(str(error)) from None
        text = described(entry)
        embedding = await asyncio.to_thread(self._embedding, prefix)
        return Description(text=text, embedding=embedding, embedding_method=EMBEDDING_METHOD if embedding else None)

    async def _finished(self, prompt_id: str) -> dict[str, Any]:
        """The prompt's history entry once it ended; ComfyUI forgetting it (a restart) is a failure, not a wait."""
        deadline, checked = time.monotonic() + PROMPT_TIMEOUT_S, time.monotonic()
        while time.monotonic() < deadline:
            if entry := await self.comfy.history(prompt_id):
                return entry
            if time.monotonic() - checked >= LOST_CHECK_S:
                checked = time.monotonic()
                queue = await self.comfy.queue()
                if prompt_id not in queue.running | queue.pending and not await self.comfy.history(prompt_id):
                    raise ComfyUnavailable("ComfyUI lost the description prompt (it restarted)")
            await asyncio.sleep(POLL_S)
        raise ComfyUnavailable(f"the description took longer than {PROMPT_TIMEOUT_S:.0f} s")

    def _embedding(self, prefix: str) -> list[float] | None:
        """Read and remove the conditioning ComfyUI saved under `prefix`."""
        if self.output_root is None or (folder := inside(self.output_root, FOLDER)) is None:
            return None
        files = sorted(folder.glob(f"{Path(prefix).name}_*.safetensors"))
        try:
            return pooled(read_tensor(files[-1].read_bytes(), "conditioning")) if files else None
        except (KeyError, ValueError, OSError) as error:
            log.warning("analysis: unreadable conditioning %s: %s", files[-1].name, error)
            return None
        finally:
            for file in files:
                file.unlink(missing_ok=True)
