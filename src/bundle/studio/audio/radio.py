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

"""The radio: the owner's songs on a map of artists people play together, and playlists that start from any of them.

An artist is recognised by their songs, because names are shared; one whose songs nobody filed still counts when a
neighbour's list names them. Artists who made a song together are close too, and those nobody knows are placed by tempo.
What was learned is kept.
"""

from __future__ import annotations

import asyncio
import itertools
import math
import random
import re
import statistics
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any

import httpx

from bundle.core import logger
from bundle.core.data import Data, Field

from .artists import plain
from .listenbrainz import ListenBrainz, Neighbour
from .model import SONG_S, Track
from .spotify import SpotifyError

if TYPE_CHECKING:
    from .library import AudioStore
    from .spotify import Spotify

log = logger.get_logger(__name__)

SAME_COMPANY = 0.4  # how close it makes two artists that they are played next to the same others
SAME_TEMPO = 0.2  # how close artists nobody has connected are to others of their tempo
TEMPO_STEP = 1.03  # what still counts as the same tempo: a small move of the pitch fader
TOGETHER = 0.8  # how close a shared song makes two artists; 1 is the closest neighbour
LINKS = 6  # drawn from each artist
NEW_ARTISTS = 60  # suggested on the map, from
CLOSEST = 12  # of each artist's neighbours: superstars are further down on every list
EACH = 2  # songs by one artist in a playlist, and
SEED_EACH = 4  # by one the owner chose
SEARCHES_AT_ONCE = 4
# Versions of a song a radio should not pick by itself.
_VARIANT = re.compile(
    r"\b(live|sped up|slowed|a ?cappella|karaoke|instrumental|commentary|interlude|skit|mix cut|mixed|intro|outro|prelude|intermezzo|acoustic)\b",
    re.I,
)
_EXTRA = re.compile(r"\s*[(\[].*?[)\]]|\s+-\s+.*$|\s+(feat|ft)\b.*$", re.I)
_CREDIT = re.compile(r",\s*|\s+&\s+|\s+x\s+|\s+(?:feat|ft|featuring|with)\.?\s+", re.I)


class Identity(Data):
    """Which artists made a library song, and where it is on Spotify."""

    id: str
    song: tuple[str, str]  # (title, artist) as it was asked: asked again when the owner corrects it
    artists: list[str] = Field(default_factory=list)
    spotify_id: str | None = None  # of a file, once a radio needed it


class Company(Data):
    """Who an artist is played next to."""

    id: str
    near: list[Neighbour]


class Started(Data):
    """That the owner asked for the map: only then is the whole library looked up."""

    id: str = "map"


class Artist(Data):
    id: str
    name: str


class Branch(Data):
    artist: Artist
    neighbours: list[Artist]
    weights: dict[str, float] = Field(default_factory=dict)
    problem: str | None = None


class Pick(Data):
    """A song of a radio."""

    title: str
    artist: str
    spotify_id: str
    new: bool  # not in the owner's library
    new_artist: bool = False  # every credit on this song is outside the library
    near: str  # the artist on the map it belongs to
    track: str | None = None  # its id in the library
    duration_s: float


class Mix(Data):
    songs: list[Pick]
    missing: int = 0  # songs of the chosen artists that Spotify does not have, or that were not found there
    problem: str | None = None  # why there is no new music in it, when some was wanted


def key_of(track: Track) -> str:
    """A song's key on the map: liked songs rekordbox never loaded have no id in the library."""
    return track.id or f"spotify:{track.spotify_id}"


def core(title: str) -> str:
    """The title without its version, so that a remix is recognised as the song the owner has."""
    return plain(_EXTRA.sub("", title)) or plain(title)


def song_of(track: Track) -> tuple[str, str]:
    return track.title or "", track.artist or ""


class Map:
    """The library's artists and how close they are. Built from what is known; asks nobody."""

    def __init__(
        self,
        tracks: list[Track],
        identities: dict[str, Identity],
        company: dict[str, Company],
        expanded: dict[str, str] | None = None,
    ) -> None:
        self.tracks = {key_of(track): track for track in tracks}
        self.names: dict[str, str] = {}
        self.songs: dict[str, list[str]] = defaultdict(list)
        self.links: dict[str, dict[str, float]] = defaultdict(dict)
        self._known = self._recognise(identities, company)
        for key, track in self.tracks.items():
            people = list(dict.fromkeys(self._person(name) for name in self.credited(track)))
            self.songs[people[0]].append(key)
            for one in people:
                for other in people:
                    if one != other:
                        self.links[one][other] = TOGETHER
        self.familiar = {plain(name) for name in self.names.values()}
        self.familiar_ids = set(self.names) | self.recognised
        for key, name in (expanded or {}).items():
            self.names.setdefault(key, name)
        # Superstars are played next to everybody. A score counts by what it is to both: high for one and little for the
        # other is not close.
        most: Counter[str] = Counter()
        for circle in company.values():
            for other in circle.near:
                most[other.id] = max(most[other.id], other.score)
                most[circle.id] = max(most[circle.id], other.score)
        for artist in [artist for artist in self.names if artist in company]:
            both = [(other, other.score / math.sqrt(most[artist] * most[other.id])) for other in company[artist].near]
            for other, close in both:
                self.links[artist][other.id] = max(self.links[artist].get(other.id, 0.0), close)
                self.names.setdefault(other.id, other.name)
                self._known.setdefault(plain(other.name), other.id)
        self._connect_by_company()
        self._connect_by_tempo()

    def _loose(self) -> list[str]:
        """The owner's artists without a link to another one of them."""
        return [artist for artist in self.own if not any(self.songs.get(other) for other in self.links[artist])]

    def _tie(self, ties: list[tuple[str, str]], close: float) -> None:
        for artist, other in ties:
            self.links[artist][other] = self.links[other][artist] = close

    def _connect_by_company(self) -> None:
        """Artists played next to the same others belong together, even if nobody played both."""
        loose = self._loose()
        ties: list[tuple[str, str]] = []
        for artist in loose:
            near = self.links[artist]
            shared = {
                other: sum(min(close, self.links[other].get(one, 0.0)) for one, close in near.items())
                for other in self.own
                if near and other != artist
            }
            ties += [(artist, other) for other in sorted(shared, key=lambda one: -shared[one])[:4] if shared[other]]
        self._tie(ties, SAME_COMPANY)

    def _connect_by_tempo(self) -> None:
        """An artist nobody is known to play next to anyone joins those of the same tempo: enough to mix them."""
        tempos = {
            artist: statistics.median(played)
            for artist, songs in self.songs.items()
            if (played := [tempo for key in songs if (tempo := self.tracks[key].bpm)])
        }
        loose = set(self._loose())
        connected = [artist for artist in tempos if artist not in loose]
        ties: list[tuple[str, str]] = []
        # One with known company elsewhere, a country singer say, does not belong here because of a tempo.
        unknown = [one for one in tempos if one in loose and all(other.startswith("name:") for other in self.links[one])]
        for artist in unknown:
            near = [
                other
                for other in connected
                if max(tempos[artist], tempos[other]) / min(tempos[artist], tempos[other]) <= TEMPO_STEP
            ]
            # Rock is played at 155 BPM too: only those who also belong with the others of this tempo.
            belongs = {one: sum(self.links[one].get(other, 0.0) for other in near) for one in near}
            ties += [(artist, other) for other in sorted(near, key=lambda one: -belongs[one])[:4] if belongs[other]]
        self._tie(ties, SAME_TEMPO)

    def _recognise(self, identities: dict[str, Identity], company: dict[str, Company]) -> dict[str, str]:
        """Artists' ids by name: from the songs, then from the neighbours of those."""
        votes: dict[str, Counter[str]] = defaultdict(Counter)
        for key, track in self.tracks.items():
            identity = identities.get(key)
            if identity is None or not identity.artists:
                continue
            for names in (track.artists, _CREDIT.split(track.artist or "")):
                if len(names) == len(identity.artists):
                    for name, artist in zip(names, identity.artists, strict=True):
                        votes[plain(name)][artist] += 1
                    break
        known = {name: counted.most_common(1)[0][0] for name, counted in votes.items() if name}
        nearby: dict[str, Counter[str]] = defaultdict(Counter)
        for artist in set(known.values()) & set(company):
            for other in company[artist].near:
                nearby[plain(other.name)][other.id] += other.score
        return {**{name: counted.most_common(1)[0][0] for name, counted in nearby.items() if name}, **known}

    def credited(self, track: Track) -> list[str]:
        """The names on a song, as written where that is one known artist ("Dimitri Vegas & Like Mike")."""
        found: list[str] = []
        for name in (name.removesuffix("VEVO") for name in track.artists):  # a YouTube channel's name
            found += [name] if plain(name) in self._known else [part for part in _CREDIT.split(name) if part.strip()]
        return found or ["Unknown artist"]

    def artist(self, name: str) -> str:
        """The id a name stands for."""
        return self._known.get(plain(name)) or f"name:{plain(name) or name}"

    def _person(self, name: str) -> str:
        artist = self.artist(name)
        self.names.setdefault(artist, name.strip())
        return artist

    @property
    def own(self) -> list[str]:
        return [artist for artist, songs in self.songs.items() if songs]

    @property
    def recognised(self) -> set[str]:
        """Everybody on the owner's songs who has an id, the second name on a song included."""
        return {
            artist
            for artist in map(self._known.get, (plain(n) for t in self.tracks.values() for n in self.credited(t)))
            if artist
        }

    def suggested(self) -> list[str]:
        """Artists the owner has nothing by, whom several of the owner's artists are played next to."""
        weight: Counter[str] = Counter()
        backers: Counter[str] = Counter()
        for artist in self.own:
            closest = sorted(self.links[artist].items(), key=lambda link: -link[1])[:CLOSEST]
            for place, (other, _) in enumerate(closest):
                if plain(self.names[other]) not in self.familiar and not other.startswith("name:"):
                    weight[other] += 1 / (place + 3)
                    backers[other] += 1
        return [artist for artist, _ in weight.most_common() if backers[artist] > 1][:NEW_ARTISTS]

    def close_to(self, seeds: list[str]) -> dict[str, float]:
        """How close every artist is to the chosen ones, 0 to 1; reaches one step further through the owner's own."""
        close = dict.fromkeys(seeds, 1.0)
        for seed in seeds:
            for artist, near in self.links[seed].items():
                close[artist] = max(close.get(artist, 0.0), near)
        for artist, near in list(close.items()):
            if self.songs.get(artist):
                for other, further in self.links[artist].items():
                    close[other] = max(close.get(other, 0.0), near * further * 0.4)
        return close

    def view(self) -> dict[str, Any]:
        shown = [*self.own, *self.suggested()]
        place = {artist: index for index, artist in enumerate(shown)}
        links: dict[tuple[int, int], float] = {}
        for artist in shown:
            here = ((other, near) for other, near in self.links[artist].items() if other in place)
            for other, near in sorted(here, key=lambda link: -link[1])[:LINKS]:
                pair = (min(place[artist], place[other]), max(place[artist], place[other]))
                links[pair] = max(links.get(pair, 0.0), round(near, 3))
        people = [{"id": artist, "name": self.names[artist], "songs": self.songs.get(artist, [])} for artist in shown]
        return {"artists": people, "links": [[*pair, near] for pair, near in links.items()]}


class Radio:
    def __init__(self, store: AudioStore, spotify: Spotify, listenbrainz: ListenBrainz) -> None:
        self._store, self._spotify, self._brainz = store, spotify, listenbrainz
        self._identities = {one.id: one for one in map(Identity.model_validate_json, store.records("identities"))}
        self._company = {one.id: one for one in map(Company.model_validate_json, store.records("company"))}
        self._started = bool(store.records("started"))
        self._expanded: dict[str, str] = {}  # session roots, not library credits or consent to scan
        self._absent: set[str] = set()  # searched for on Spotify and not there; not asked again until a restart
        self._work: asyncio.Task[None] | None = None
        self.problem: str | None = None

    @property
    def learning(self) -> bool:
        return self._work is not None and not self._work.done()

    @property
    def started(self) -> bool:
        """Whether the owner has asked for the map before."""
        return self._started

    def company(self, artist: str) -> set[str]:
        """Whom an artist is known to be played next to."""
        return {other.id for other in self._company[artist].near} if artist in self._company else set()

    def close(self) -> None:
        if self._work is not None:
            self._work.cancel()

    def forget(self) -> None:
        """Drop what was looked up, some of it with names Spotify gave."""
        for table, known in (("identities", self._identities), ("company", self._company)):
            for key in known:
                self._store.drop(table, key)
            known.clear()
        self._expanded.clear()
        self._store.drop("started", Started().id)
        self._started = False

    def map(self, tracks: list[Track], *, branches: bool = False) -> Map:
        songs = [track for track in tracks if track.title and (track.duration_s >= SONG_S or not track.id)]
        known = Map(songs, self._identities, self._company, self._expanded if branches else None)
        # A short file without a map dot still makes all of its credits familiar.
        known.familiar.update(plain(name) for track in tracks for name in (*track.artists, *known.credited(track)))
        return known

    def view(self, tracks: list[Track]) -> dict[str, Any]:
        known = self.map(tracks)
        waiting = len(self._unidentified(known)) + len(self._alone(known))
        state = {
            "started": self.started,
            "learning": self.learning,
            "waiting": waiting,
            "problem": self.problem,
            "artist_discovery": True,
        }
        return {**(known.view() if self.started else {"artists": [], "links": []}), **state}

    # Learning

    def _unidentified(self, known: Map) -> list[str]:
        asked = self._identities
        return [key for key, track in known.tracks.items() if key not in asked or asked[key].song != song_of(track)]

    def _alone(self, known: Map) -> list[str]:
        return [artist for artist in known.recognised if artist not in self._company]

    def learn(self, tracks: list[Track]) -> None:
        """Find out who made the owner's songs and who they are played next to, in the background; some seconds."""
        if not self.learning:
            self.problem = None
            self._started = True
            self._store.put("started", [(Started().id, Started())])
            self._work = asyncio.create_task(self._learn(tracks))

    async def _learn(self, tracks: list[Track]) -> None:
        try:
            await self.meet(tracks)
            await self._befriend(tracks)  # neighbours name artists whose own songs nobody filed; those have neighbours too
        except (httpx.HTTPError, KeyError, ValueError) as error:
            log.warning("radio not learned: %s", type(error).__name__)
            self.problem = "ListenBrainz did not answer, so the map may be incomplete. Try again in a moment."

    async def meet(self, tracks: list[Track]) -> None:
        """Find out who made these songs and who they are played next to. Raises httpx.HTTPError without an answer."""
        await self._identify(self.map(tracks))
        await self._befriend(tracks)

    async def _befriend(self, tracks: list[Track]) -> None:
        await self._neighbours(self._alone(self.map(tracks)))

    async def _neighbours(self, artists: list[str]) -> None:
        async for near in self._brainz.neighbours(artists):
            found = {artist: Company(id=artist, near=others) for artist, others in near.items()}
            self._store.put("company", list(found.items()))
            self._company |= found

    async def _identify(self, known: Map) -> None:
        keys = self._unidentified(known)
        songs = [song_of(known.tracks[key]) for key in keys]
        artists = await self._brainz.artists_of(songs)
        unknown = [index for index in range(len(songs)) if index not in artists]
        simpler = [(_EXTRA.sub("", title) or title, _CREDIT.split(artist)[0]) for title, artist in (songs[i] for i in unknown)]
        artists |= {unknown[index]: found for index, found in (await self._brainz.artists_of(simpler)).items()}
        found = {key: Identity(id=key, song=songs[index], artists=artists.get(index, [])) for index, key in enumerate(keys)}
        self._store.put("identities", list(found.items()))
        self._identities |= found

    async def _lookup(self, name: str) -> Artist:
        """Use the catalogue credit, then identify the artist from their recordings, never from a namesake alone."""
        if not self._spotify.connected:
            raise SpotifyError("Connect Spotify on Music to search beyond the map.")
        songs = await self._spotify.songs_by(name)
        if not songs:
            raise SpotifyError("No Spotify tracks matched that artist. Check the spelling and try again.")
        credit = next(person for person in songs[0].artists if plain(person) == plain(name))
        recordings = [(song.title, credit) for song in songs if len(song.artists) == 1]
        votes: Counter[str] = Counter()
        if recordings:
            try:
                matches = await self._brainz.artists_of(recordings)
            except (httpx.HTTPError, ValueError, KeyError):
                log.warning("ListenBrainz artist identification unavailable")
                matches = {}
            for ids in matches.values():
                if len(ids) == 1:
                    votes.update(ids)
        best = votes.most_common(2)
        if best and (len(best) == 1 or best[0][1] > best[1][1]):
            return Artist(id=best[0][0], name=credit)
        return Artist(id=f"name:{plain(credit)}", name=credit)

    async def expand(self, tracks: list[Track], artist: str | None, name: str | None) -> Branch | None:
        """Follow one explicit choice. An artist search must not opt in to scanning the library."""
        known = self.map(tracks, branches=True)
        if name:
            artist = next((key for key, value in known.names.items() if plain(value) == plain(name)), None)
        if artist is not None and artist in known.names:
            if artist.startswith("name:") and self._spotify.connected:
                root = await self._lookup(known.names[artist])
            else:
                root = Artist(id=artist, name=known.names[artist])
        elif name:
            root = await self._lookup(name)
        else:
            return None
        self._expanded[root.id] = root.name
        if len(self._expanded) > NEW_ARTISTS:
            del self._expanded[next(iter(self._expanded))]
        if root.id.startswith("name:"):
            return Branch(
                artist=root,
                neighbours=[],
                problem="No verified artist match on ListenBrainz. Showing the artist without connections.",
            )
        if root.id not in self._company:
            try:
                await self._neighbours([root.id])
            except (httpx.HTTPError, ValueError, KeyError):
                return Branch(artist=root, neighbours=[], problem="ListenBrainz is unavailable. Try Expand later.")
        known = self.map(tracks, branches=True)
        close = known.links[root.id]
        ordered = sorted(self.company(root.id) - {root.id}, key=lambda key: (-close[key], key))
        neighbours = [Artist(id=key, name=known.names[key]) for key in ordered[:CLOSEST]]
        return Branch(artist=root, neighbours=neighbours, weights={other.id: close[other.id] for other in neighbours})

    # Mixing

    async def mix(
        self, tracks: list[Track], seeds: list[str], new: float, count: int, first: str | None = None, new_artists: float = 0.5
    ) -> Mix:
        """`count` songs around the artists `seeds`, about `new` (0 to 1) of them not in the library, `first` leading."""
        known = self.map(tracks, branches=True)
        seeds = [seed for seed in seeds if seed in known.names]
        if not seeds:
            return Mix(songs=[])
        wanted = round(count * new)
        mine, missing = await self._own(known, seeds, count - wanted, first)
        found: list[Pick] = []
        problem = None
        if wanted:
            try:
                found = await self.discover(known, seeds, count - len(mine), new_artists)
            except SpotifyError as error:
                problem = str(error)
            except httpx.HTTPError as error:
                log.warning("no new music: %s", type(error).__name__)
                problem = "Spotify did not answer. Try again in a moment."
        if new < 1 and len(mine) + len(found) < count and len(mine) == count - wanted and wanted:
            mine, missing = await self._own(known, seeds, count - len(found), first)
        lead = [pick for pick in mine if first is not None and pick.track == first]
        rest = [pick for pick in [*mine, *found] if pick not in lead]
        random.shuffle(rest)
        return Mix(songs=[*lead, *rest], missing=missing, problem=problem)

    async def _own(self, known: Map, seeds: list[str], count: int, first: str | None) -> tuple[list[Pick], int]:
        close = known.close_to(seeds)
        songs = [(key, artist, near) for artist, near in close.items() for key in known.songs.get(artist, [])]
        # A weighted draw: close songs come up more often, and not the same ones each time.
        songs.sort(key=lambda song: (song[0] == first, random.random() ** (1 / song[2] ** 2)), reverse=True)
        picks: list[Pick] = []
        used: Counter[str] = Counter()
        titles: set[str] = set()
        missing, searching = 0, self._spotify.connected
        for key, artist, _ in songs:
            if len(picks) >= count:
                break
            track = known.tracks[key]
            title, name = song_of(track)
            if used[artist] >= (SEED_EACH if artist in seeds else EACH) or core(title) in titles:
                continue
            try:
                spotify_id = await self.on_spotify(track, searching)
            except (SpotifyError, httpx.HTTPError):  # what is known already still makes a list
                spotify_id, searching = None, False
            if spotify_id is None:
                missing += artist in seeds
                continue
            used[artist] += 1
            titles.add(core(title))
            picks.append(
                Pick(
                    title=title,
                    artist=name,
                    spotify_id=spotify_id,
                    new=False,
                    near=artist,
                    track=key,
                    duration_s=track.duration_s,
                )
            )
        return picks, missing

    async def on_spotify(self, track: Track, searching: bool = True) -> str | None:
        """Where a song is on Spotify; a file is searched for once."""
        key, identity = key_of(track), self._identities.get(key_of(track))
        if track.spotify_id is not None or (identity is not None and identity.spotify_id is not None):
            return track.spotify_id or (identity.spotify_id if identity else None)
        if key in self._absent or not searching or not self._spotify.connected:
            return None
        title, artist = song_of(track)
        found = await self._spotify.find(_EXTRA.sub("", title) or title, _CREDIT.split(artist)[0])
        if found is None:
            self._absent.add(key)
        elif identity is not None:
            self._identities[key] = identity.model_copy(update={"spotify_id": found})
            self._store.put("identities", [(key, self._identities[key])])
        return found

    async def discover(self, known: Map, seeds: list[str], count: int, new_artists: float) -> list[Pick]:
        """Split the catalogue budget by artist. Never relax either endpoint of the slider."""
        if not self._spotify.connected:
            raise SpotifyError("Connect Spotify on the Music page to get new music too.")
        close = known.close_to(seeds)
        # Keep the seeds first, but vary their neighbours on each shuffle.
        ordered = sorted(close, key=lambda artist: (artist in seeds, random.random() ** (1 / close[artist] ** 2)), reverse=True)
        wanted = round(count * new_artists)
        fresh, familiar = [], []
        for artist in ordered:
            if artist in known.familiar_ids or plain(known.names[artist]) in known.familiar:
                familiar.append(artist)
            else:
                fresh.append(artist)

        async def take(artists: list[str], number: int, outside: bool) -> list[Pick]:
            each = {artist: SEED_EACH if artist in seeds else EACH for artist in artists}
            return await self._gather(known, each, number, outside)

        picks = await take(fresh, count if not familiar and new_artists > 0 else wanted, True)
        if new_artists < 1:
            picks += await take(familiar, count - len(picks), False)
        return picks

    async def around(self, known: Map, circles: list[dict[str, float]], count: int) -> list[Pick]:
        """New songs for a cluster: by the closest artists of each circle in turn, two by its own and one by the others."""
        if not self._spotify.connected:
            raise SpotifyError("Connect Spotify on the Music page to get new music too.")
        # A little chance, so that asking again brings others who are about as close.
        queues = [sorted(circle, key=lambda artist, c=circle: -c[artist] * random.uniform(0.85, 1)) for circle in circles]
        each: dict[str, int] = {}
        for turn in itertools.zip_longest(*queues):
            for artist, circle in zip(turn, circles, strict=True):
                if artist is not None:
                    each.setdefault(artist, EACH if circle[artist] == 1 else 1)
        return await self._gather(known, each, count)

    async def _gather(self, known: Map, each: dict[str, int], count: int, outside: bool | None = None) -> list[Pick]:
        """Songs the owner does not have, by these artists in order, so many by each."""
        if not count:
            return []
        artists = list(each)[: max(CLOSEST, count)] if outside is not None else list(each)
        owned = {(core(track.title or ""), plain(name)) for track in known.tracks.values() for name in known.credited(track)}
        picks: list[Pick] = []
        for start in range(0, len(artists), SEARCHES_AT_ONCE):
            if len(picks) >= count:
                break
            asked = artists[start : start + SEARCHES_AT_ONCE]
            answers = await asyncio.gather(*(self._spotify.songs_by(known.names[artist]) for artist in asked))
            for artist, songs in zip(asked, answers, strict=True):
                fresh = []
                for song in random.sample(songs, len(songs)):
                    if outside is not None:
                        credits = {plain(name) for name in song.artists}
                        if outside and credits & known.familiar:
                            continue
                        if not outside and not credits <= known.familiar:
                            continue
                    names = {(core(song.title), plain(name)) for name in song.artists}
                    if not _VARIANT.search(song.title) and not names & owned:
                        owned |= names
                        fresh.append(song)
                picks += [
                    Pick(
                        title=song.title,
                        artist=", ".join(song.artists),
                        spotify_id=song.id,
                        new=True,
                        new_artist=bool(outside),
                        near=artist,
                        duration_s=song.duration_s,
                    )
                    for song in fresh[: each[artist]]
                ]
        return picks[:count]
