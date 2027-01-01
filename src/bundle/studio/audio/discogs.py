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

"""Discogs, where people file every release under its styles: the best word there is on electronic music.

Discogs gives its database away each month as one file (CC0). Run as a program, this reads that file as it downloads (11 GB,
nothing is stored), looks for the songs of a running Studio, and hands Studio what it found:

    python -m bundle.studio.audio.discogs --studio http://127.0.0.1:8100
"""

from __future__ import annotations

import argparse
import html
import multiprocessing
import re
import zlib
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import date, timedelta

import httpx

from bundle.core.data import Data, Field

from .artists import AGENT, plain

DUMP_URL = "https://data.discogs.com/"
CHUNK = 16 << 20
KEPT = 12  # styles of a song or an artist
_END = b"</release>"
_CREDITS = re.compile(r"<extraartists>.*?</extraartists>|<companies>.*?</companies>", re.S)
_NAME, _TITLE = re.compile(r"<name>([^<]*)</name>"), re.compile(r"<title>([^<]*)</title>")
_NUMBER = re.compile(r" \(\d+\)$")  # tells artists who share a name apart
_ARTISTS, _TRACK = re.compile(r"<artists>(.*?)</artists>", re.S), re.compile(r"<track>(.*?)</track>", re.S)
_CREDIT = re.compile(r",\s*|\s+&\s+|\s+(?:x|vs|feat|ft|featuring|with|et)\.?\s+", re.I)
_SAME = re.compile(r"\s*[(\[](original|extended|radio|club|full|album|official|remaster|feat|ft|with)\b[^)\]]*[)\]]", re.I)
_SAME_TAIL = re.compile(r"\s+-\s+(original|extended|radio|club)\b.*$|\s+(feat|ft)\.\s.*$", re.I)

Part = tuple[dict[str, Counter[str]], dict[str, Counter[str]]]  # by song id: its styles, and its artist's


class Filed(Data):
    """How Discogs files a song: how many of its releases, and of its first artist's, carry each style ("Electronic/Techno")."""

    id: str
    song: tuple[str, str]  # (title, artist) it was looked up by
    styles: dict[str, int] = Field(default_factory=dict)
    artist: dict[str, int] = Field(default_factory=dict)


class Release(Data):
    artists: list[str]
    tracks: list[tuple[str, list[str]]]  # title, and its artists where they differ from the release's
    styles: list[str]


def title_key(title: str) -> str:
    """A title to compare by: the original in any length is one song, a remix is another."""
    return plain(_SAME_TAIL.sub("", _SAME.sub("", title))) or plain(title)


def releases(xml: str) -> Iterator[Release]:
    def every(tag: str, text: str) -> list[str]:
        return [html.unescape(value) for value in re.findall(f"<{tag}>([^<]*)</{tag}>", text)]

    def names(text: str) -> list[str]:
        return [_NUMBER.sub("", html.unescape(name)) for name in _NAME.findall(text)]

    for part in xml.split(_END.decode()):
        body = _CREDITS.sub("", part)
        if (artists := _ARTISTS.search(body)) is None:
            continue
        genres = every("genre", body)
        genre = "Electronic" if "Electronic" in genres else genres[0] if genres else ""
        tracks = [(html.unescape(title[1]), names(track)) for track in _TRACK.findall(body) if (title := _TITLE.search(track))]
        yield Release(artists=names(artists[1]), tracks=tracks, styles=[f"{genre}/{style}" for style in every("style", body)])


class Search:
    """The songs looked for, and what the releases said about them so far."""

    def __init__(self, songs: dict[str, tuple[str, str]]) -> None:
        self.songs = songs
        self._titles: dict[tuple[str, str], list[str]] = {}
        self._artists: dict[str, list[str]] = {}
        for key, (title, artist) in songs.items():
            people = [plain(name) for name in _CREDIT.split(artist) if plain(name)]
            for name in {plain(artist), *people}:
                self._titles.setdefault((name, title_key(title)), []).append(key)
            if people:
                self._artists.setdefault(people[0], []).append(key)
        self._names = {name for name, _ in self._titles}

    def match(self, release: Release) -> tuple[set[str], set[str]]:
        """The songs on a release, and those whose artist made it."""
        makers = {plain(name) for name in release.artists}
        songs: set[str] = set()
        for title, artists in release.tracks:
            for name in ({plain(name) for name in artists} or makers) & self._names:
                songs.update(self._titles.get((name, title_key(title)), ()))
        return songs, {key for name in makers for key in self._artists.get(name, ())}

    def read(self, found: Iterable[Release]) -> Part:
        """The styles of the songs, and of their artists."""
        styles: dict[str, Counter[str]] = {}
        artists: dict[str, Counter[str]] = {}
        for release in found:
            songs, made = self.match(release)
            for keys, counts in ((songs, styles), (made, artists)):
                for key in keys:
                    counts.setdefault(key, Counter()).update(release.styles)
        return styles, artists

    def filed(self, parts: Iterable[Part]) -> list[Filed]:
        styles: dict[str, Counter[str]] = {key: Counter() for key in self.songs}
        artists: dict[str, Counter[str]] = {key: Counter() for key in self.songs}
        for of_songs, of_artists in parts:
            for total, part in ((styles, of_songs), (artists, of_artists)):
                for key, counts in part.items():
                    total[key].update(counts)
        return [
            Filed(id=key, song=song, styles=dict(styles[key].most_common(KEPT)), artist=dict(artists[key].most_common(KEPT)))
            for key, song in self.songs.items()
        ]


# The program

_search: Search  # each worker's own


def _start(songs: dict[str, tuple[str, str]]) -> None:
    global _search
    _search = Search(songs)


def _read(chunk: bytes) -> Part:
    return _search.read(releases(chunk.decode("utf-8", "replace")))


def whole_releases(parts: Iterable[bytes]) -> Iterator[bytes]:
    """The unpacked file, cut only between releases."""
    unpack = zlib.decompressobj(wbits=31)
    rest = bytearray()
    for part in parts:
        rest += unpack.decompress(part)
        if len(rest) >= CHUNK and (end := rest.rfind(_END)) >= 0:
            yield bytes(rest[: end + len(_END)])
            del rest[: end + len(_END)]
    yield bytes(rest)


def _dumps() -> Iterator[str]:
    """This month's file, or last month's while it is not there yet."""
    month = date.today().replace(day=1)
    for first in (month, (month - timedelta(days=1)).replace(day=1)):
        yield f"data/{first:%Y}/discogs_{first:%Y%m%d}_releases.xml.gz"


def search(songs: dict[str, tuple[str, str]], url: str = DUMP_URL) -> list[Filed]:
    """Read the whole database for `songs`: (title, artist) by id. Takes minutes on every core."""
    for file in _dumps():
        with httpx.stream("GET", url, params={"download": file}, timeout=60, follow_redirects=True) as answer:
            if answer.status_code in (403, 404):
                continue
            answer.raise_for_status()
            return Search(songs).filed(_read_all(answer.iter_raw(1 << 20), songs))
    raise SystemExit("Discogs has no database file for this month or the last.")


def _read_all(download: Iterable[bytes], songs: dict[str, tuple[str, str]]) -> Iterator[Part]:
    workers = multiprocessing.cpu_count()
    waiting = multiprocessing.BoundedSemaphore(3 * workers)  # downloads no faster than it reads

    def chunks() -> Iterator[bytes]:
        for chunk in whole_releases(download):
            waiting.acquire()
            yield chunk

    with multiprocessing.Pool(workers, _start, (songs,)) as pool:
        for part in pool.imap_unordered(_read, chunks()):
            waiting.release()
            yield part


def main() -> None:
    parser = argparse.ArgumentParser(description="Look up the styles of Studio's songs in Discogs' public database.")
    parser.add_argument("--studio", default="http://127.0.0.1:8100", help="where Studio runs")
    studio = parser.parse_args().studio.rstrip("/")
    with httpx.Client(base_url=studio, headers={"User-Agent": AGENT, "Origin": studio}, timeout=120) as client:
        tracks = client.get("/api/audio").raise_for_status().json()["tracks"]
        songs = {track["id"]: (track["title"], track["artist"]) for track in tracks if track["title"] and track["artist"]}
        print(f"Looking for {len(songs)} songs. This reads about 11 GB from the internet.")
        found = search(songs)
        client.put("/api/audio/filed", json=[filed.model_dump(mode="json") for filed in found]).raise_for_status()
    print(f"Discogs knows {sum(bool(filed.styles) for filed in found)} of them.")


if __name__ == "__main__":
    main()
