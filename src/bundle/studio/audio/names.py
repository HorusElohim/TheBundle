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

"""Proper names for files that carry theirs only in the file name: "Dance Machine Adam Sellouk", "Donna [nUPiSf9cgoE]".

A YouTube id in the name leads to the video, whose channel is the artist. Otherwise Deezer's public catalogue is searched,
and a song counts only when its title and artist are both in the file name and it is as long as the file. Only the words
of the file name are sent. The files and rekordbox's library stay as they are.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Mapping
from typing import Any, Literal

import httpx

from bundle.core.data import Data

from .artists import AGENT, plain
from .model import Track

YOUTUBE_URL = "https://www.youtube.com/oembed"
CATALOGUE_URL = "https://api.deezer.com"
AT_ONCE = 4
SLACK_S = 3  # a file and its song may differ by this much; without a word about the artist, by
SLACK_ALONE_S = 1
CLUB = (106, 113)  # the catalogue's genres Electro and Dance
TRIES, PAUSE_S = 6, 3.0  # the catalogue answers 50 questions in five seconds, then asks to wait
TOPIC = " - Topic"  # how YouTube names the channels it makes for artists

Basis = Literal["youtube", "catalogue", "file", "length", "none"]
_VIDEO = re.compile(r"\s*\[([\w-]{11})\]$")
_NOISE = re.compile(r"\s*[(\[](official|clip|free|original mix|extended mix|remaster)[^)\]]*[)\]]|\s*\[[^\]]*\]|\s+NA$", re.I)
_DASH = re.compile(r"\s+(?:-{1,2}|[\u2013\u2014])\s+")
_MARKS = re.compile(r"[^\w\s'&.!+$]+")  # what a search trips over
_VERSION = re.compile(r"\s*[(\[].*")


class Name(Data):
    """What a file is called; `basis` says how that was found, "none" that it was not."""

    id: str
    file: str  # the name it was found by
    title: str = ""
    artist: str = ""
    basis: Basis = "none"


def of_video(info: Mapping[str, Any]) -> tuple[str, str]:
    """The title and artist of a YouTube video: YouTube's own where it knows the song, else "Artist - Title" as people
    write it, else the channel as artist."""
    artist = ", ".join(info.get("artists") or ()) or info.get("artist")
    if info.get("track") and artist:
        return str(info["track"]), str(artist)
    words = str(info.get("title") or info["id"])
    words = _NOISE.sub("", words).strip() or words
    if len(parts := _DASH.split(words, maxsplit=1)) == 2:
        return parts[1], parts[0]
    return words, str(info.get("channel") or info.get("uploader") or "").removesuffix(TOPIC)


def nameless(track: Track) -> bool:
    return track.source == "file" and not track.artist and track.path is not None


def _within(part: str, whole: str) -> bool:
    return bool(plain(part)) and plain(part) in plain(whole)


async def find(tracks: list[Track], youtube_url: str = YOUTUBE_URL, catalogue_url: str = CATALOGUE_URL) -> AsyncIterator[Name]:
    """The names of `tracks`, in the order they are found. Raises httpx.HTTPError when a service does not answer."""
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": AGENT}) as client:
        turns = asyncio.Semaphore(AT_ONCE)

        async def search(words: str) -> list[dict[str, Any]]:
            for _ in range(TRIES):
                answer = await client.get(f"{catalogue_url}/search", params={"q": _MARKS.sub(" ", words), "limit": 25})
                answer.raise_for_status()
                if "data" in (body := answer.json()):
                    return body["data"]
                await asyncio.sleep(PAUSE_S)
            raise httpx.HTTPError("The catalogue asks to wait.")

        async def club(song: dict[str, Any]) -> bool:
            """Whether a song known by title and length alone is at least dance music: titles are shared."""
            answer = await client.get(f"{catalogue_url}/album/{song['album']['id']}")
            answer.raise_for_status()
            return answer.json().get("genre_id") in CLUB

        async def video(key: str) -> tuple[str, str] | None:
            answer = await client.get(youtube_url, params={"url": f"https://www.youtube.com/watch?v={key}", "format": "json"})
            if answer.status_code in (400, 401, 403, 404):  # taken down or private
                return None
            answer.raise_for_status()
            channel, title = answer.json()["author_name"], answer.json()["title"]
            return (title, channel.removesuffix(TOPIC)) if channel.endswith(TOPIC) and channel != f"Release{TOPIC}" else None

        async def name(track: Track) -> Name:
            async with turns:
                assert track.path is not None
                file = track.path.stem
                if (match := _VIDEO.search(file)) and (found := await video(match[1])):
                    return Name(id=track.id, file=file, title=found[0], artist=found[1], basis="youtube")
                words = _NOISE.sub("", _VIDEO.sub("", file)).strip()
                titles = []
                # Several artists after the title can be more than a search takes: then the first of them.
                for asked in dict.fromkeys((words, words.split(",")[0])):
                    songs = [song for song in await search(asked) if abs(song["duration"] - track.duration_s) <= SLACK_S]
                    for song in songs:
                        title, artist = _VERSION.sub("", song["title"]) or song["title"], song["artist"]["name"]
                        if _within(title, words) and _within(artist, words) and plain(title) != plain(artist):
                            return Name(id=track.id, file=file, title=song["title"], artist=artist, basis="catalogue")
                    titles += [
                        song
                        for song in songs
                        if plain(song["title"]) == plain(words) and abs(song["duration"] - track.duration_s) <= SLACK_ALONE_S
                    ]
                if len(parts := _DASH.split(words, maxsplit=1)) == 2:
                    return Name(id=track.id, file=file, title=parts[1], artist=parts[0], basis="file")
                if len({song["artist"]["name"] for song in titles}) == 1 and await club(titles[0]):
                    song = titles[0]
                    return Name(id=track.id, file=file, title=song["title"], artist=song["artist"]["name"], basis="length")
                return Name(id=track.id, file=file)

        for found in asyncio.as_completed([name(track) for track in tracks]):
            yield await found
