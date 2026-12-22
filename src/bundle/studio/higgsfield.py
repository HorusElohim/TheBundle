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

"""The Higgsfield provider: its REST API, called from this host only with the owner's key, and the curated models.

The key is held by this module's HTTP client and nowhere else: it is never logged, rendered or sent to a browser,
and never sent to the hosts outputs are downloaded from. Studio polls; it never asks for a webhook, which would need
a public HTTPS endpoint outside Studio's private network.
"""

from __future__ import annotations

import json
import mimetypes
import re
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Any, Literal, NamedTuple
from urllib.parse import quote, urlsplit

import httpx
from pydantic import SecretStr

from bundle.core.data import Data

API_URL = "https://api.higgsfield.ai"
TIMEOUT = httpx.Timeout(10.0, read=30.0)
DOWNLOAD_TIMEOUT = httpx.Timeout(10.0, read=120.0)
MAX_OUTPUT_BYTES = 4 * 1024**3
MAX_DETAIL_CHARS = 500
NOT_CONFIGURED = "Higgsfield not configured: install HF_API_KEY_ID and HF_API_KEY_SECRET in Studio's environment."
SUFFIX = re.compile(r"\.[a-z0-9]{1,5}")
RATE = re.compile(r"(\d+p): \$(\d+(?:\.\d+)?)")  # "720p: $0.0750" in a per-second pricing description

RequestStatus = Literal["queued", "in_progress", "completed", "failed", "nsfw", "canceled"]


class HiggsfieldUnavailable(Exception):
    """Higgsfield did not answer, answered 5xx or 429, or is not configured: the same call may succeed later."""


class HiggsfieldRejected(Exception):
    """Higgsfield refused the request as written; the message is its own explanation."""


class HiggsfieldGone(Exception):
    """Higgsfield has no such request for this account (never accepted, deleted or expired)."""


class Status(NamedTuple):
    status: RequestStatus
    error: str | None
    outputs: list[str]  # output URLs, in the order Higgsfield lists them


# Curated models: each one's endpoint and the inputs Studio offers, from the model's API reference.


class ModelInput(Data):
    name: str
    label: str
    kind: Literal["text", "choice", "integer", "number", "boolean"]
    default: Any = None  # None: omitted, so Higgsfield applies its own default
    choices: tuple[Any, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    required: bool = False


class HiggsfieldModel(Data):
    slug: str
    label: str
    output: Literal["image", "video"]
    inputs: tuple[ModelInput, ...]

    def arguments(self, values: dict[str, Any]) -> dict[str, Any]:
        """The request body for form `values`: only this model's inputs, empty optional ones left out so Higgsfield
        applies its default; Higgsfield validates the values themselves when it estimates."""
        names = {field.name for field in self.inputs}
        if unknown := sorted(set(values) - names):
            raise ValueError(f"{self.label} has no input {', '.join(unknown)}")
        arguments = {name: value for name, value in values.items() if value is not None and value != ""}
        if missing := [field.label for field in self.inputs if field.required and field.name not in arguments]:
            raise ValueError(f"{self.label} needs {', '.join(missing)}")
        return arguments


PROMPT = ModelInput(name="prompt", label="Prompt", kind="text", required=True)
CURATED: tuple[HiggsfieldModel, ...] = (
    HiggsfieldModel(
        slug="higgsfield-ai/soul/v2/standard",
        label="Soul 2",
        output="image",
        inputs=(
            PROMPT,
            ModelInput(
                name="aspect_ratio",
                label="Aspect ratio",
                kind="choice",
                default="1:1",
                choices=("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"),
            ),
            ModelInput(name="resolution", label="Resolution", kind="choice", default="720p", choices=("720p", "1080p")),
            ModelInput(name="batch_size", label="Images", kind="choice", default=1, choices=(1, 4)),
            ModelInput(name="enhance_prompt", label="Enhance prompt", kind="boolean", default=False),
            ModelInput(name="seed", label="Seed (empty: random)", kind="integer", minimum=1, maximum=1_000_000),
        ),
    ),
    HiggsfieldModel(
        slug="kling-image/v4.0/text-to-image",
        label="Kling Image 4.0",
        output="image",
        inputs=(
            PROMPT,
            ModelInput(
                name="aspect_ratio",
                label="Aspect ratio",
                kind="choice",
                default="auto",
                choices=("auto", "16:9", "9:16", "1:1", "4:3", "3:4", "3:2", "2:3", "21:9"),
            ),
            ModelInput(name="resolution", label="Resolution", kind="choice", default="2k", choices=("2k", "4k", "8k")),
        ),
    ),
    *(
        HiggsfieldModel(
            slug=f"alibaba/{family}/text-to-video",
            label=label,
            output="video",
            inputs=(
                PROMPT,
                # Required: Higgsfield prices Wan per second at a resolution, so both must be in the request.
                ModelInput(
                    name="duration", label="Duration (s)", kind="integer", default=5, minimum=2, maximum=30, required=True
                ),
                ModelInput(
                    name="resolution",
                    label="Resolution",
                    kind="choice",
                    default="720p",
                    choices=("480p", "720p", "1080p"),
                    required=True,
                ),
                ModelInput(
                    name="aspect_ratio",
                    label="Aspect ratio",
                    kind="choice",
                    default="adaptive",
                    choices=("adaptive", "16:9", "9:16", "1:1", "4:3", "3:4"),
                ),
                ModelInput(name="generate_audio", label="Sound", kind="boolean", default=True),
                ModelInput(name="enable_thinking", label="Deep thinking", kind="boolean", default=False),
                ModelInput(name="seed", label="Seed (empty: random)", kind="integer", minimum=0, maximum=2_147_483_647),
            ),
        )
        for family, label in (("wan-3.0", "Wan 3.0"), ("wan-3.0-prime", "Wan 3.0 Prime"))
    ),
)


def _detail(response: httpx.Response) -> str:
    """Higgsfield's own explanation (FastAPI's `detail`), on one bounded line."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    text = detail if isinstance(detail, str) else json.dumps(detail) if detail else response.reason_phrase
    return f"Higgsfield answered {response.status_code}: {text}"[:MAX_DETAIL_CHARS]


def _price(body: dict[str, Any], arguments: dict[str, Any]) -> Decimal:
    """The USD price in an estimate answer. Most models get a number; per-second-billed ones (Wan) get only their
    published rates, so the price is the rate at the request's resolution times its duration. That is the list price,
    before any account discount, so the budget never holds less than Higgsfield charges. Only those two forms are
    read: anything else raises, and a job without a price is never approved."""
    if body.get("type") != "description":
        return Decimal(str(body["usd"]))
    description = body["pricing_description"]
    if "USD per video second" not in description or "output duration in seconds" not in description:
        raise ValueError(description)
    return Decimal(dict(RATE.findall(description))[arguments["resolution"]]) * int(arguments["duration"])


def _request_path(request_id: str, action: str) -> str:
    try:
        return f"/requests/{uuid.UUID(request_id)}/{action}"
    except ValueError:
        raise HiggsfieldGone(f"{request_id!r} is not a Higgsfield request id") from None


def _outputs(body: dict[str, Any]) -> list[str]:
    media = [*(body.get("images") or ()), body.get("video"), body.get("audio"), *(body.get("audios") or ())]
    urls = [item["url"] for item in media if isinstance(item, dict) and isinstance(item.get("url"), str)]
    return list(dict.fromkeys(urls))


class HiggsfieldProvider:
    def __init__(self, key_id: SecretStr | None, key_secret: SecretStr | None, url: str = API_URL) -> None:
        self.configured = bool(key_id and key_secret and key_id.get_secret_value() and key_secret.get_secret_value())
        self._scheme = urlsplit(url).scheme
        headers = {}
        if self.configured:
            headers["Authorization"] = f"Key {key_id.get_secret_value()}:{key_secret.get_secret_value()}"
        self._api = httpx.AsyncClient(base_url=url, headers=headers, timeout=TIMEOUT, trust_env=False, follow_redirects=False)
        self._files = httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT, trust_env=False, follow_redirects=True)

    async def aclose(self) -> None:
        await self._api.aclose()
        await self._files.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if not self.configured:
            raise HiggsfieldUnavailable(NOT_CONFIGURED)
        try:
            response = await self._api.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            raise HiggsfieldUnavailable(f"Higgsfield is not reachable ({type(error).__name__})") from None
        if response.status_code == 429 or response.status_code >= 500:
            raise HiggsfieldUnavailable(_detail(response))
        return response

    async def estimate(self, model: str, arguments: dict[str, Any]) -> Decimal:
        """The price in USD Higgsfield quotes for this exact request; free, and it never starts a generation."""
        response = await self._request("POST", f"/estimate/{quote(model)}", json=arguments)
        if response.status_code != 200:
            raise HiggsfieldRejected(_detail(response))
        try:
            return _price(response.json(), arguments)
        except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
            raise HiggsfieldUnavailable("Higgsfield's estimate has no readable price") from None

    async def submit(self, model: str, arguments: dict[str, Any], key: str) -> str:
        """Start a generation and return its request id. The same `key` with the same request returns the original
        request id instead of starting (or charging) another, so an unanswered submit is safe to repeat."""
        response = await self._request("POST", f"/{quote(model)}", json=arguments, headers={"Idempotency-Key": key})
        if not response.is_success:
            raise HiggsfieldRejected(_detail(response))
        request_id = response.json().get("request_id")
        if not isinstance(request_id, str):
            raise HiggsfieldUnavailable("Higgsfield accepted the request without a request id")
        return request_id

    async def status(self, request_id: str) -> Status:
        response = await self._request("GET", _request_path(request_id, "status"))
        if response.status_code == 404:
            raise HiggsfieldGone(_detail(response))
        if response.status_code != 200:
            raise HiggsfieldUnavailable(_detail(response))
        body = response.json()
        error = body.get("error") if isinstance(body.get("error"), str) else None
        return Status(status=body.get("status"), error=error, outputs=_outputs(body))

    async def cancel(self, request_id: str) -> bool:
        """Cancel a queued request: True when Higgsfield canceled it, False when it had already started."""
        response = await self._request("POST", _request_path(request_id, "cancel"))
        if response.status_code == 404:
            raise HiggsfieldGone(_detail(response))
        if response.status_code not in (202, 400):
            raise HiggsfieldUnavailable(_detail(response))
        return response.status_code == 202

    async def download(self, url: str, directory: Path, stem: str) -> Path:
        """Fetch one output into `directory` as `stem` plus its extension, without the key: the output exists only
        at Higgsfield until it expires, so this is its first local copy, not a duplicate."""
        if urlsplit(url).scheme not in {"https", self._scheme}:
            raise HiggsfieldRejected(f"Refused an output URL that is not HTTPS: {url[:100]}")
        directory.mkdir(parents=True, exist_ok=True)
        partial = directory / f"{stem}.part"
        try:
            async with self._files.stream("GET", url) as response:
                if response.status_code != 200:
                    raise (HiggsfieldUnavailable if response.status_code >= 500 else HiggsfieldRejected)(
                        f"The output answered {response.status_code}"
                    )
                written = 0
                with partial.open("wb") as file:
                    async for chunk in response.aiter_bytes():
                        written += len(chunk)
                        if written > MAX_OUTPUT_BYTES:
                            raise HiggsfieldRejected(f"The output is larger than {MAX_OUTPUT_BYTES} bytes")
                        file.write(chunk)
                content_type = response.headers.get("content-type", "").split(";")[0].strip()
        except httpx.HTTPError as error:
            partial.unlink(missing_ok=True)
            raise HiggsfieldUnavailable(f"The output is not reachable ({type(error).__name__})") from None
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        suffix = PurePosixPath(urlsplit(url).path).suffix.lower()
        if not SUFFIX.fullmatch(suffix):
            suffix = mimetypes.guess_extension(content_type) or ""
        return partial.replace(directory / f"{stem}{suffix}")
