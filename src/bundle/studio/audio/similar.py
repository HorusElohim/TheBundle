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

"""Songs like the ones the owner picks: from the library by how they sound and are filed, new ones by who made them.

For a library song, styles and tempo decide; that brings an artist's songs together without looking at the name. The key
does not (it made matches worse when measured), but says what mixes well. A song known by name only, from Spotify, is as
close as its artist is to the picked ones, and is given the usual style of the owner's songs by similar artists.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping

from bundle.core.data import Data

from .keys import relation, tempo_shift
from .model import Track
from .radio import TOGETHER, Map, Pick, core, key_of
from .styles import BY_ID, Place

STYLE, TEMPO = 0.65, 0.35  # what styles and tempo weigh
TEMPO_SPAN = 12.0  # percent: further apart, two tempos have nothing in common
FAMILY = 0.5  # what the family counts next to the style itself
ARTIST = 0.35  # how much of the way to identical a shared artist brings two songs
EACH = 3  # songs by one artist
STAND_IN = 0.8  # how close the artist of a similar song is, where a song's own artist is unknown
_KEYS = {"same": "same key", "relative": "keys blend", "neighbour": "keys blend"}


class Near(Data):
    """A song of a cluster. `close` is how close it is to each picked song, 0 to 1."""

    track: str | None = None  # its id in the library
    title: str
    artist: str
    spotify_id: str | None = None
    duration_s: float = 0
    bpm: float | None = None
    camelot: str | None = None
    style: str | None = None  # by id
    sure: bool = True  # whether that style is its own, or borrowed from similar artists
    close: list[float] = []
    note: str = ""  # why it is here

    @property
    def new(self) -> bool:
        return self.track is None


class Circle(Data):
    """Where new songs for a picked one come from: its artists, and how close others are to them."""

    artists: list[str]
    company: dict[str, str]  # who is known to be played next to which of them: id, and that artist's name
    close: dict[str, float]


class Cluster(Data):
    picked: list[Near]
    songs: list[Near]
    problem: str | None = None  # why there is no new music in it


Profile = Mapping[str, float]


def profile(place: Place | None, *others: Place | None) -> Profile:
    """A song's styles and their families as a direction: `place` counts most, what else is known refines it."""
    strength: Counter[str] = Counter()
    for source, weight in ((place, 1.0), *((other, 0.7) for other in others)):
        for style, share in source.styles if source is not None else ():
            strength[style] += weight * share
            strength[f"family:{BY_ID[style].parent or style}"] += weight * share * FAMILY
    length = math.sqrt(sum(value * value for value in strength.values())) or 1.0
    return {style: value / length for style, value in strength.items()}


def alike(one: tuple[Track, Profile], other: tuple[Track, Profile], artist: float) -> float:
    """How similar two songs are, 0 to 1. `artist` is how close their artists are."""
    style = sum(share * other[1].get(name, 0.0) for name, share in one[1].items())
    shift = tempo_shift(one[0].bpm or 0, other[0].bpm or 0)
    music = style * STYLE + (max(0.0, 1 - abs(shift) / TEMPO_SPAN) * TEMPO if shift is not None else style * TEMPO * 0.6)
    return round(1 - (1 - min(1.0, music)) * (1 - ARTIST * artist), 3)


def borrowed(known: Map, artists: list[str], places: Mapping[str, Place]) -> Place | None:
    """The usual style of the owner's songs by these artists and those close to them."""
    strength: Counter[str] = Counter()
    own = {artist: 1.0 for artist in artists if known.songs.get(artist)}
    for artist, near in (own or known.close_to(artists)).items():
        for key in known.songs.get(artist, ()):
            for style, share in places[key].styles if key in places else ():
                strength[style] += near * near * share
    top = strength.most_common(3)
    total = sum(value for _, value in top)
    return Place(styles=[(style, round(value / total, 3)) for style, value in top], basis="artists") if total else None


def people(known: Map, track: Track) -> list[str]:
    """The ids of a song's artists; none for a nameless file."""
    return [known.artist(name) for name in known.credited(track)] if track.artist else []


def circle(known: Map, artists: list[str], company: dict[str, str], stand_ins: list[str]) -> Circle:
    """`stand_ins` are the artists of the owner's most similar songs, for a song whose own artists nobody knows."""
    close = dict.fromkeys(stand_ins, STAND_IN)
    for stand_in in stand_ins:
        for other, value in known.links[stand_in].items():
            close[other] = max(close.get(other, 0.0), value * STAND_IN)
    for artist in artists:
        for other, value in known.links[artist].items():
            if value >= TOGETHER or other in company:
                close[other] = max(close.get(other, 0.0), min(value, 0.99))
    return Circle(artists=artists, company=company, close=close | dict.fromkeys(artists, 1.0))


def near(track: Track, place: Place | None, close: list[float], note: str = "") -> Near:
    return Near(
        track=track.id or None,
        title=track.title or "",
        artist=track.artist or "",
        spotify_id=track.spotify_id,
        duration_s=track.duration_s,
        bpm=track.bpm,
        camelot=track.camelot,
        style=place.styles[0][0] if place else None,
        sure=place is not None and place.basis not in ("artists", "guess"),
        close=close,
        note=note,
    )


def reason(track: Track, place: Place | None, to: Track, its: Place | None, same_artist: bool) -> str:
    """Why a library song is close to a picked one, in the owner's words."""
    style = place.styles[0][0] if place else None
    found = []
    if same_artist:
        found.append("same artist")
    if style and its and style == its.styles[0][0]:
        found.append(f"also {BY_ID[style].name}")
    elif style:
        found.append(BY_ID[style].name)
    shift = tempo_shift(to.bpm or 0, track.bpm or 0)
    if shift is not None:
        found.append("same tempo" if abs(shift) < 1 else f"tempo {shift:+.0f}%")
    if key := _KEYS.get(relation(to.camelot, track.camelot)):
        found.append(key)
    return f"Like {to.title}: {', '.join(found)}"


def own_songs(
    picked: list[Track],
    library: list[Track],
    known: Map,
    places: Mapping[str, Place],
    profiles: Mapping[str, Profile],
    count: int,
) -> list[Near]:
    """The `count` library songs closest to the picked ones, each picked song choosing in turn."""
    makers = [people(known, track) for track in picked]
    circles = [known.close_to(artists[:1]) | dict.fromkeys(artists, 1.0) for artists in makers]
    songs = {key_of(track): track for track in library if track.title and key_of(track) not in set(map(key_of, picked))}
    close: dict[str, list[float]] = {}
    for key, track in songs.items():
        artists = people(known, track)
        close[key] = [
            alike((one, profiles[key_of(one)]), (track, profiles[key]), max((circle.get(a, 0.0) for a in artists), default=0.0))
            for one, circle in zip(picked, circles, strict=True)
        ]
    # A song close to several picked ones comes before one that is as close to its own only.
    queues = [
        sorted(songs, key=lambda key, at=at: -(close[key][at] + 0.25 * sum(close[key]) / len(picked)))
        for at in range(len(picked))
    ]
    taken = {(core(track.title or ""), next(iter(people(known, track)), "")) for track in picked}
    used: Counter[str] = Counter()
    found: list[Near] = []
    while len(found) < count and any(queues):
        for at, queue in enumerate(queues):
            while queue and len(found) < count:
                key = queue.pop(0)
                track = songs[key]
                artist = next(iter(people(known, track)), "")
                if (core(track.title or ""), artist) in taken or (artist and used[artist] >= EACH):
                    continue
                taken.add((core(track.title or ""), artist))
                used[artist] += 1
                one, place, its = picked[at], places.get(key), places.get(key_of(picked[at]))
                found.append(near(track, place, close[key], reason(track, place, one, its, artist in makers[at])))
                break
    return found


def new_songs(
    picks: list[Pick], picked: list[Track], circles: list[Circle], known: Map, places: Mapping[str, Place]
) -> list[Near]:
    """Songs found on Spotify, as close to the picked ones as their artists are."""
    found = []
    for pick in picks:
        artists = [circle.close.get(pick.near, 0.0) for circle in circles]
        at = max(range(len(picked)), key=artists.__getitem__)
        one, its = picked[at], circles[at]
        maker = known.names.get(pick.near, pick.artist)
        if pick.near in its.artists:
            note = f"Like {one.title}: same artist"
        elif pick.near in its.company:
            note = f"Like {one.title}: people play {maker} next to {its.company[pick.near]}"
        elif its.company:
            note = f"Like {one.title}: {maker} made a song with its artist"
        else:
            note = f"Like {one.title}: {maker} is close to artists of similar songs"
        place = borrowed(known, [pick.near], places)
        found.append(
            Near(
                title=pick.title,
                artist=pick.artist,
                spotify_id=pick.spotify_id,
                duration_s=pick.duration_s,
                style=place.styles[0][0] if place else None,
                sure=False,
                close=[round(0.35 + 0.6 * value, 3) if value else 0.0 for value in artists],
                note=note,
            )
        )
    return found
