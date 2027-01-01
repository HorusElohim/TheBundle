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

"""ListenBrainz, the open record of what people listen to: who made a song, and who an artist is played next to.

Only titles and artists' names are sent, never a file or anything about the owner. No account is needed.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx

from bundle.core.data import Data

URL = "https://labs.api.listenbrainz.org"
AGENT = "TheBundleStudio/1.0 ( https://github.com/HorusElohim/TheBundle )"
SIMILAR = "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
SONGS_AT_ONCE = 100
ARTISTS_AT_ONCE = 3


class Neighbour(Data):
    """An artist people play in the same sitting; the higher the score, the more often."""

    id: str
    name: str
    score: int


class ListenBrainz:
    def __init__(self, url: str = URL) -> None:
        self._url = url

    async def _ask(self, dataset: str, questions: list[dict[str, Any]], at_once: int) -> list[dict[str, Any]]:
        """A dataset's rows for `questions`; `index`, where a row has one, counts over all of them."""
        rows: list[dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=30, headers={"User-Agent": AGENT}) as client:
            for start in range(0, len(questions), at_once):
                answer = await client.post(f"{self._url}/{dataset}/json", json=questions[start : start + at_once])
                answer.raise_for_status()
                rows += [{**row, "index": row["index"] + start} if "index" in row else row for row in answer.json()]
        return rows

    async def artists_of(self, songs: list[tuple[str, str]]) -> dict[int, list[str]]:
        """The ids of each (title, artist)'s artists, by its place in `songs`; a song nobody filed is left out."""
        questions = [{"artist_credit_name": artist, "recording_name": title} for title, artist in songs]
        return {row["index"]: row["artist_mbids"] for row in await self._ask("acr-lookup", questions, SONGS_AT_ONCE)}

    async def neighbours(self, artists: list[str]) -> AsyncIterator[dict[str, list[Neighbour]]]:
        """Who each artist is played next to, closest first, some artists at a time; one too few people play has none."""

        async def near(artist: str) -> list[Neighbour]:
            # One artist a question: asked about several, the dataset leaves out rows and forgets whose they are.
            rows = await self._ask("similar-artists", [{"artist_mbids": [artist], "algorithm": SIMILAR}], 1)
            found = [Neighbour(id=row["artist_mbid"], name=row["name"], score=row["score"]) for row in rows if row["name"]]
            return sorted(found, key=lambda other: -other.score)

        for start in range(0, len(artists), ARTISTS_AT_ONCE):
            asked = artists[start : start + ARTISTS_AT_ONCE]
            yield dict(zip(asked, await asyncio.gather(*map(near, asked)), strict=True))
