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

"""The Spotify connector: the owner signs in to their own account, and Studio asks for the names of tracks they already
have in rekordbox.

Authorization Code with PKCE, so there is a client id and no secret. Only names are read: Spotify allows neither mixing
its music nor analysing it, so its tracks are never played, cut or measured here. Disconnecting deletes everything.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

from bundle.core import logger
from bundle.core.data import Data, Field

log = logger.get_logger(__name__)

API_URL = "https://api.spotify.com/v1"
ACCOUNTS_URL = "https://accounts.spotify.com"
BATCH = 50  # Get Several Tracks' limit
SIGN_IN_S = 600.0


class SpotifyError(Exception):
    """Spotify or the sign-in refused; the message says what to do."""


class Account(Data):
    client_id: str = ""
    refresh_token: str = ""
    names: dict[str, tuple[str, str]] = Field(default_factory=dict)  # track id: (title, artists)


class Spotify:
    def __init__(self, file: Path, api_url: str = API_URL, accounts_url: str = ACCOUNTS_URL) -> None:
        self._file, self._api, self._accounts = file, api_url, accounts_url
        self.account = Account.model_validate_json(file.read_bytes()) if file.is_file() else Account()
        self._access, self._access_until = "", 0.0
        self._sign_ins: dict[str, tuple[str, str, float]] = {}  # state: verifier, redirect address, deadline
        self.problem: str | None = None

    @property
    def connected(self) -> bool:
        return bool(self.account.refresh_token)

    def _save(self, **changes: object) -> None:
        self.account = self.account.model_copy(update=changes)
        self._file.parent.mkdir(parents=True, exist_ok=True)
        partial = self._file.with_suffix(".partial")
        with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
            json.dump(self.account.model_dump(mode="json"), file)
        os.replace(partial, self._file)

    def sign_in(self, client_id: str, redirect: str) -> str:
        """Spotify's page where the owner agrees; it answers at `redirect`."""
        client_id = client_id.strip()
        if not re.fullmatch(r"[0-9a-f]{32}", client_id):
            raise SpotifyError("A Spotify client ID has 32 letters and digits. Copy it from your app's page.")
        if client_id != self.account.client_id:
            self._save(client_id=client_id, refresh_token="")
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(64)
        now = time.monotonic()
        self._sign_ins = {key: value for key, value in self._sign_ins.items() if value[2] > now}
        self._sign_ins[state] = (verifier, redirect, now + SIGN_IN_S)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = {"client_id": client_id, "response_type": "code", "redirect_uri": redirect, "state": state}
        return f"{self._accounts}/authorize?" + urlencode(
            {**query, "code_challenge_method": "S256", "code_challenge": challenge}
        )

    async def finish(self, state: str, code: str) -> None:
        """Take the owner back from Spotify's page. An answer to a sign-in Studio did not start is refused."""
        verifier, redirect, deadline = self._sign_ins.pop(state, ("", "", 0.0))
        if not verifier or deadline < time.monotonic():
            raise SpotifyError("This sign-in has expired. Connect again.")
        if not code:
            raise SpotifyError("Spotify was not connected: the sign-in was cancelled.")
        await self._token(
            {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect, "code_verifier": verifier}
        )

    async def _token(self, form: dict[str, str]) -> None:
        async with httpx.AsyncClient(timeout=20) as client:
            answer = await client.post(f"{self._accounts}/api/token", data={**form, "client_id": self.account.client_id})
        if answer.status_code in (400, 401):
            self._save(refresh_token="")
            raise SpotifyError("Spotify ended the connection. Connect again.")
        answer.raise_for_status()
        body = answer.json()
        self._access, self._access_until = body["access_token"], time.monotonic() + body.get("expires_in", 3600) - 60
        if body.get("refresh_token"):
            self._save(refresh_token=body["refresh_token"])

    async def learn_names(self, ids: list[str]) -> None:
        """Ask for the names of `ids` not known yet. A failure is kept in `problem` and never stops the library."""
        missing = [track_id for track_id in ids if track_id not in self.account.names]
        if not self.connected or not missing:
            return
        try:
            for start in range(0, len(missing), BATCH):
                if time.monotonic() >= self._access_until:
                    await self._token({"grant_type": "refresh_token", "refresh_token": self.account.refresh_token})
                async with httpx.AsyncClient(timeout=20, headers={"Authorization": f"Bearer {self._access}"}) as client:
                    answer = await client.get(f"{self._api}/tracks", params={"ids": ",".join(missing[start : start + BATCH])})
                if answer.status_code == 403:
                    raise SpotifyError(
                        "Spotify refused: the app's owner needs Premium, and your account must be on its user list."
                    )
                if answer.status_code == 429:
                    raise SpotifyError("Spotify asks to wait before reading more names.")
                answer.raise_for_status()
                found = {
                    wanted: (track["name"], ", ".join(artist["name"] for artist in track["artists"]))
                    for wanted, track in zip(missing[start : start + BATCH], answer.json()["tracks"], strict=True)
                    if track
                }
                self._save(names={**self.account.names, **found})
            self.problem = None
        except SpotifyError as error:
            self.problem = str(error)
        except (httpx.HTTPError, KeyError, ValueError) as error:
            log.warning("Spotify names not read: %s", type(error).__name__)
            self.problem = "Spotify did not answer. Studio will ask again."

    def disconnect(self) -> None:
        self._access, self._access_until, self.problem = "", 0.0, None
        self._file.unlink(missing_ok=True)
        self.account = Account()
