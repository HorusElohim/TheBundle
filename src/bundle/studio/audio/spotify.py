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

"""The Spotify connector: names for the Spotify tracks in rekordbox, and the owner's playlists.

Titles come from Spotify's public oEmbed service, without an account. The owner's own account (Authorization Code with
PKCE, so there is a client id and no secret) adds artists, playlists and Liked Songs, and takes the playlists the owner
makes here. Only names are read: Spotify allows neither mixing its music nor analysing it, so its tracks are never cut or
measured here. Disconnecting deletes all the account gave.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit

import httpx

from bundle.core import logger
from bundle.core.data import Data, Field

from .artists import plain

log = logger.get_logger(__name__)

API_URL = "https://api.spotify.com/v1"
ACCOUNTS_URL = "https://accounts.spotify.com"
TITLES_URL = "https://open.spotify.com/oembed"
READS = "playlist-read-private playlist-read-collaborative user-library-read"
MAKES = "playlist-modify-private"
SCOPES = f"{READS} {MAKES}"
LIKED = "liked"  # the id Studio gives Liked Songs among the playlists
BATCH = 50  # the most the Web API gives in one answer
MOST_TRACKS = 1000  # of one playlist
TITLES_AT_ONCE = 6
COVER_HOSTS = (".spotifycdn.com", ".scdn.co")
SIGN_IN_S = 600.0
ADD_AT_ONCE = 100  # songs, to a playlist
SEARCH = 10  # the most a search gives a personal app

Page = Literal["/audio", "/audio/radio"]  # where the owner started to sign in, and returns to


class SpotifyError(Exception):
    """Spotify or the sign-in refused; the message says what to do."""


class Playlist(Data):
    id: str
    name: str
    total: int | None = None  # Spotify does not count every followed playlist


class Song(Data):
    """A song in Spotify's catalogue."""

    id: str
    title: str
    artists: list[str]
    duration_s: float


class Account(Data):
    client_id: str = ""
    refresh_token: str = ""
    names: dict[str, tuple[str, str]] = Field(
        default_factory=dict
    )  # track id: (title, artists; "" when only the title is public)
    scope: str = ""  # what the owner allowed, as Spotify confirmed it
    playlists: list[Playlist] = Field(default_factory=list)
    liked: list[tuple[str, float]] = Field(default_factory=list)  # Liked Songs: (track id, seconds)


class Spotify:
    def __init__(
        self, file: Path, api_url: str = API_URL, accounts_url: str = ACCOUNTS_URL, titles_url: str = TITLES_URL
    ) -> None:
        self._file, self._api, self._accounts, self._titles = file, api_url, accounts_url, titles_url
        self._learning = asyncio.Lock()
        self._unnamed: set[str] = set()  # Spotify has no public title for these; not asked again until a restart
        self.account = Account.model_validate_json(file.read_bytes()) if file.is_file() else Account()
        self._access, self._access_until = "", 0.0
        self._sign_ins: dict[str, tuple[str, str, float, Page]] = {}  # state: verifier, redirect address, deadline, page
        self._songs: dict[str, list[Song]] = {}  # by artist, from searches
        self._covers: dict[str, str | None] = {}
        self._asking = asyncio.Semaphore(TITLES_AT_ONCE)
        self.problem: str | None = None

    @property
    def connected(self) -> bool:
        return bool(self.account.refresh_token)

    @property
    def reads_playlists(self) -> bool:
        """Whether the owner allowed it: a sign-in from before Studio asked for playlists did not."""
        return self.connected and set(READS.split()) <= set(self.account.scope.split())

    @property
    def makes_playlists(self) -> bool:
        return self.connected and MAKES in self.account.scope.split()

    def _save(self, **changes: object) -> None:
        self.account = self.account.model_copy(update=changes)
        self._file.parent.mkdir(parents=True, exist_ok=True)
        partial = self._file.with_suffix(".partial")
        with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
            json.dump(self.account.model_dump(mode="json"), file)
        os.replace(partial, self._file)

    def sign_in(self, client_id: str, redirect: str, page: Page = "/audio") -> str:
        """Spotify's page where the owner agrees; it answers at `redirect`."""
        client_id = client_id.strip()
        if not re.fullmatch(r"[0-9a-f]{32}", client_id):
            raise SpotifyError("A Spotify client ID has 32 letters and digits. Copy it from your app's page.")
        if client_id != self.account.client_id:
            self._save(client_id=client_id, refresh_token="", playlists=[], liked=[])
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(64)
        now = time.monotonic()
        self._sign_ins = {key: value for key, value in self._sign_ins.items() if value[2] > now}
        self._sign_ins[state] = (verifier, redirect, now + SIGN_IN_S, page)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = {"client_id": client_id, "response_type": "code", "redirect_uri": redirect, "state": state, "scope": SCOPES}
        return f"{self._accounts}/authorize?" + urlencode(
            {**query, "code_challenge_method": "S256", "code_challenge": challenge}
        )

    def page_of(self, state: str) -> Page:
        """The page a sign-in started from."""
        return self._sign_ins[state][3] if state in self._sign_ins else "/audio"

    async def finish(self, state: str, code: str) -> None:
        """Take the owner back from Spotify's page. An answer to a sign-in Studio did not start is refused."""
        verifier, redirect, deadline, _ = self._sign_ins.pop(state, ("", "", 0.0, "/audio"))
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
        if "scope" in body and body["scope"] != self.account.scope:
            self._save(scope=body["scope"])

    async def _get(self, path: str, **params: str | int) -> Any:
        return await self._ask("GET", path, params=params)

    async def _ask(self, method: str, path: str, **request: Any) -> Any:
        """One answer of the Web API to the owner's account."""
        if time.monotonic() >= self._access_until:
            await self._token({"grant_type": "refresh_token", "refresh_token": self.account.refresh_token})
        async with httpx.AsyncClient(timeout=20, headers={"Authorization": f"Bearer {self._access}"}) as client:
            answer = await client.request(method, f"{self._api}{path}", **request)
        if answer.status_code == 403:
            raise SpotifyError("Spotify refused: the app's owner needs Premium, and your account must be on its user list.")
        if answer.status_code == 404:
            raise SpotifyError("Spotify does not share this playlist.")
        if answer.status_code == 429:
            raise SpotifyError("Spotify asks to wait. Try again later.")
        answer.raise_for_status()
        return answer.json()

    async def learn_names(self, ids: list[str]) -> None:
        """Ask for the names of `ids` not known yet. A failure is kept in `problem` and never stops the library."""
        if self._learning.locked():
            return
        async with self._learning:
            try:
                await (self._learn_from_account(ids) if self.connected else self._learn_titles(ids))
                if self.reads_playlists and not self.account.playlists:
                    await self._read_playlists()
                self.problem = None
            except SpotifyError as error:
                self.problem = str(error)
            except (httpx.HTTPError, KeyError, ValueError) as error:
                log.warning("Spotify names not read: %s", type(error).__name__)
                self.problem = "Spotify did not answer. Studio will ask again."

    async def _learn_from_account(self, ids: list[str]) -> None:
        missing = [track_id for track_id in ids if not self.account.names.get(track_id, ("", ""))[1]]
        for start in range(0, len(missing), BATCH):
            wanted = missing[start : start + BATCH]
            tracks = (await self._get("/tracks", ids=",".join(wanted)))["tracks"]
            self._name({key: track for key, track in zip(wanted, tracks, strict=True) if track})

    async def _learn_titles(self, ids: list[str]) -> None:
        missing = [track_id for track_id in ids if track_id not in self.account.names and track_id not in self._unnamed]
        async with httpx.AsyncClient(timeout=20) as client:

            async def title(track_id: str) -> tuple[str, str]:
                answer = await client.get(self._titles, params={"url": f"spotify:track:{track_id}"})
                if answer.status_code in (400, 404):
                    self._unnamed.add(track_id)
                    return track_id, ""
                answer.raise_for_status()
                return track_id, answer.json()["title"]

            for start in range(0, len(missing), TITLES_AT_ONCE):
                found = await asyncio.gather(*map(title, missing[start : start + TITLES_AT_ONCE]))
                self._save(names={**self.account.names, **{key: (name, "") for key, name in found if name}})

    async def cover(self, track_id: str) -> str | None:
        """The public address of a track's cover, from the service that gives public titles. Covers are shown from there,
        never kept or changed: Spotify's terms ask for that."""
        if track_id not in self._covers:
            async with self._asking, httpx.AsyncClient(timeout=10) as client:
                answer = await client.get(self._titles, params={"url": f"spotify:track:{track_id}"})
            if answer.status_code not in (200, 400, 404):
                answer.raise_for_status()
                return None
            address = str(answer.json().get("thumbnail_url") or "") if answer.status_code == 200 else ""
            place = urlsplit(address)
            known = place.scheme == "https" and (place.hostname or "").endswith(COVER_HOSTS)
            self._covers[track_id] = address if known else None
        return self._covers[track_id]

    def _name(self, tracks: dict[str, dict[str, Any]]) -> None:
        names = {
            key: (track["name"], ", ".join(artist["name"] for artist in track["artists"])) for key, track in tracks.items()
        }
        self._save(names={**self.account.names, **names})

    async def _read_playlists(self) -> None:
        """The owner's playlists, by name; their tracks are read when one is opened."""
        found = [Playlist(id=LIKED, name="Liked Songs", total=(await self._get("/me/tracks", limit=1))["total"])]
        offset, more = 0, True
        while more:
            page = await self._get("/me/playlists", limit=BATCH, offset=offset)
            for item in filter(None, page["items"]):
                total = (item.get("items") or {}).get("total")
                found.append(Playlist(id=item["id"], name=item["name"], total=total))
            offset, more = offset + BATCH, page["next"] is not None
        self._save(playlists=found)
        self._save(liked=await self.playlist(LIKED))

    async def playlist(self, playlist_id: str) -> list[tuple[str, float]]:
        """The playlist's tracks in order, (id, seconds) each; their names join `names`."""
        if all(playlist.id != playlist_id for playlist in self.account.playlists):
            raise SpotifyError("This playlist is not in your Spotify account.")
        liked = playlist_id == LIKED
        path, key = ("/me/tracks", "track") if liked else (f"/playlists/{playlist_id}/items", "item")
        found: list[tuple[str, float]] = []
        for offset in range(0, MOST_TRACKS, BATCH):
            page = await self._get(path, limit=BATCH, offset=offset)
            tracks = [entry[key] for entry in page["items"] if entry.get(key) and entry[key].get("id")]
            tracks = [track for track in tracks if track["type"] == "track"]
            self._name({track["id"]: track for track in tracks})
            found += [(track["id"], track["duration_ms"] / 1000) for track in tracks]
            if page["next"] is None:
                break
        return found

    async def search(self, words: str) -> list[Song]:
        """The catalogue's best songs for some words."""
        page = await self._get("/search", q=words, type="track", limit=SEARCH)
        return [
            Song(
                id=track["id"],
                title=track["name"],
                artists=[artist["name"] for artist in track["artists"]],
                duration_s=track["duration_ms"] / 1000,
            )
            for track in filter(None, page["tracks"]["items"])
        ]

    async def find(self, title: str, artist: str) -> str | None:
        """The track's id in Spotify's catalogue, when both its title and its artist are right."""
        for song in await self.search(f"track:{title} artist:{artist}"):
            if plain(artist) in map(plain, song.artists) and plain(song.title).startswith(plain(title)):
                return song.id
        return None

    async def songs_by(self, artist: str) -> list[Song]:
        """Some songs by an artist, asked for once until a restart."""
        if artist not in self._songs:
            found = await self.search(f'artist:"{artist}"')
            self._songs[artist] = [song for song in found if plain(artist) in map(plain, song.artists)]
        return self._songs[artist]

    async def make_playlist(self, name: str, tracks: list[str], about: str) -> str:
        """A new playlist in the owner's account, not shown on their profile; returns its address."""
        if not self.makes_playlists:
            raise SpotifyError("Studio may not make playlists in your Spotify yet. Allow it first.")
        described = {"name": name, "public": False, "description": about}
        made = await self._ask("POST", "/me/playlists", json=described)
        for start in range(0, len(tracks), ADD_AT_ONCE):
            uris = [f"spotify:track:{track}" for track in tracks[start : start + ADD_AT_ONCE]]
            try:
                await self._ask("POST", f"/playlists/{made['id']}/items", json={"uris": uris})
            except (SpotifyError, httpx.HTTPError) as error:
                raise SpotifyError(
                    f"Spotify made “{name}” but did not take all its songs. Delete it there and try again."
                ) from error
        self._save(playlists=[*self.account.playlists, Playlist(id=made["id"], name=name, total=len(tracks))])
        return f"https://open.spotify.com/playlist/{made['id']}"

    def disconnect(self) -> None:
        self._access, self._access_until, self.problem = "", 0.0, None
        self._songs = {}
        self._file.unlink(missing_ok=True)
        self.account = Account()
