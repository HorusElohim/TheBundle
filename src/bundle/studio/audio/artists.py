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

"""The genres people gave artists on MusicBrainz, the open music encyclopedia. Only artists' names are sent."""

from __future__ import annotations

import asyncio
import unicodedata
from collections.abc import AsyncIterator, Mapping

import httpx

from .styles import namesake

URL = "https://musicbrainz.org/ws/2/artist"
AGENT = "TheBundleStudio/1.0 ( https://github.com/HorusElohim/TheBundle )"  # MusicBrainz asks who is calling
AT_ONCE = 12
PAUSE_S = 1.1  # MusicBrainz allows one request a second
TRIES = 25  # it refuses many while it is busy, and asks to try again a second later


def plain(name: str) -> str:
    """A name without case, accents and punctuation, to compare it."""
    return "".join(letter for letter in unicodedata.normalize("NFKD", name).casefold() if letter.isalnum())


async def genres(names: list[str], url: str = URL, pause_s: float = PAUSE_S) -> AsyncIterator[dict[str, dict[str, int]]]:
    """The genres of `names`, some artists at a time; an artist nobody described comes with none.

    Raises httpx.HTTPError when MusicBrainz does not answer.
    """
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": AGENT}) as client:
        for start in range(0, len(names), AT_ONCE):
            wanted = names[start : start + AT_ONCE]
            quoted = (name.replace("\\", "").replace('"', "") for name in wanted)
            query = {"query": " OR ".join(f'artist:"{name}"' for name in quoted), "fmt": "json", "limit": 100}
            for _ in range(TRIES):
                answer = await client.get(url, params=query)
                await asyncio.sleep(pause_s)
                if answer.status_code != 503:
                    break
            answer.raise_for_status()
            found: dict[str, list[Mapping[str, int]]] = {}
            for artist in answer.json()["artists"]:
                given = {tag["name"]: tag["count"] for tag in artist.get("tags", []) if tag["count"] > 0}
                for name in {plain(artist["name"]), *(plain(alias["name"]) for alias in artist.get("aliases", []))}:
                    found.setdefault(name, []).append(given)
            yield {name: dict(namesake(found.get(plain(name), []))) for name in wanted}
