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

"""Naming a file's style by listening to it: the Discogs-EffNet model of the Music Technology Group (Universitat Pompeu
Fabra), trained on the styles people gave 3.3 million tracks on Discogs.

The model expects Essentia's `TensorflowInputMusiCNN` picture of the sound: 96 mel bands of 32 ms frames, 16 ms apart, in
patches of two seconds. `picture` draws it with NumPy; it matches Essentia's to five decimals. The weights are free for
non-commercial use (CC BY-NC-SA 4.0), so they are downloaded when the owner asks, never shipped.
"""

from __future__ import annotations

import hashlib
import json
import os
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import numpy as np

if TYPE_CHECKING:
    from numpy.typing import NDArray

MODEL_URL = "https://essentia.upf.edu/models/feature-extractors/discogs-effnet/discogs-effnet-bsdynamic-1.onnx"
MODEL_SHA256 = "a280825b334797cf677939db8cd5762c0392aedd0ca6415dbc1cd083f045e43c"
LABELS_URL = "https://essentia.upf.edu/models/classification-heads/genre_discogs400/genre_discogs400-discogs-effnet-1.json"
LABELS_SHA256 = "2d367319d9b782ffa10f69abf0e805b3ac4e10899025e5bdbaceda3919b243e0"
RATE = 16_000
FRAME, HOP, BANDS = 512, 256, 96
PATCH = 128  # frames the model hears at once, two seconds
BATCH = 32


class ListenerUnavailable(Exception):
    """The model cannot be used here; the message says what to do."""


def _mel(hertz: NDArray[np.float64]) -> NDArray[np.float64]:
    """Slaney's mel scale: linear up to 1 kHz, logarithmic above."""
    return np.where(hertz < 1000, hertz * 3 / 200, 15 + np.log(np.maximum(hertz, 1e-9) / 1000) * 27 / np.log(6.4))


def _hertz(mel: NDArray[np.float64]) -> NDArray[np.float64]:
    return np.where(mel < 15, mel * 200 / 3, 1000 * np.exp((mel - 15) * np.log(6.4) / 27))


@cache
def _filters() -> NDArray[np.float32]:
    """Triangles evenly spaced in mel, each with an area of 1."""
    edges = _hertz(np.linspace(0, _mel(np.array(RATE / 2)), BANDS + 2))
    bins = np.linspace(0, RATE / 2, FRAME // 2 + 1)[:, None]
    low, middle, high = edges[:-2], edges[1:-1], edges[2:]
    rising, falling = (bins - low) / (middle - low), (high - bins) / (high - middle)
    return (np.maximum(0, np.minimum(rising, falling)) * 2 / (high - low)).astype(np.float32)


def picture(sound: NDArray[np.float32]) -> NDArray[np.float32]:
    """The mel spectrogram of mono sound at RATE, (frames, BANDS)."""
    count = max(0, (len(sound) - FRAME) // HOP + 1)
    if not count:
        return np.zeros((0, BANDS), np.float32)
    window = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(FRAME) / (FRAME - 1))
    frames = np.lib.stride_tricks.sliding_window_view(sound, FRAME)[::HOP] * window.astype(np.float32)
    power = np.abs(np.fft.rfft(frames, axis=1)).astype(np.float32) ** 2
    return np.log10(1 + 10_000 * (power @ _filters())).astype(np.float32)


def _download(url: str, target: Path, sha256: str) -> None:
    partial = target.with_suffix(".partial")
    digest = hashlib.sha256()
    try:
        with httpx.stream("GET", url, timeout=60, follow_redirects=True) as answer, partial.open("wb") as file:
            answer.raise_for_status()
            for chunk in answer.iter_bytes():
                digest.update(chunk)
                file.write(chunk)
    except httpx.HTTPError as error:
        raise ListenerUnavailable("The listening model could not be downloaded. Try again later.") from error
    if digest.hexdigest() != sha256:
        partial.unlink()
        raise ListenerUnavailable("The downloaded listening model is not the expected one, so it was deleted.")
    os.replace(partial, target)


class Listener:
    """The model, downloaded into `folder` on first use (18 MB). Blocking: call it from a thread."""

    def __init__(self, folder: Path) -> None:
        try:
            import onnxruntime
        except ImportError:
            raise ListenerUnavailable("Install thebundle[dj] again to let Studio listen to your files.") from None
        folder.mkdir(parents=True, exist_ok=True)
        model, labels = folder / "discogs-effnet.onnx", folder / "discogs-styles.json"
        if not model.is_file():
            _download(MODEL_URL, model, MODEL_SHA256)
        if not labels.is_file():
            _download(LABELS_URL, labels, LABELS_SHA256)
        self.styles: list[str] = [name.replace("---", "/") for name in json.loads(labels.read_bytes())["classes"]]
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 2  # the owner may be mixing meanwhile
        self._session: Any = onnxruntime.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])

    def hear(self, sound: NDArray[np.float32]) -> dict[str, float]:
        """How strongly each style ("Electronic/Dub Techno") sounds in it, 0 to 1, on average over the track."""
        mel = picture(sound)
        patches = mel[: len(mel) // PATCH * PATCH].reshape(-1, PATCH, BANDS)
        if not len(patches):
            return {}
        heard = [
            self._session.run(["activations"], {"melspectrogram": patches[at : at + BATCH]})[0]
            for at in range(0, len(patches), BATCH)
        ]
        return dict(zip(self.styles, np.concatenate(heard).mean(axis=0).tolist(), strict=True))
