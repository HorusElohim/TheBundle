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

"""The tree of electronic music, and where a track sits on it.

A track sits where the first of these puts it: the owner; the folder the owner keeps it in; its title ("Techno Mix"); the
styles its releases are filed under on Discogs (`discogs`); how its file sounds (`listen`); what its artist usually makes,
from Discogs or MusicBrainz (`artists`). A folder often names a family only ("House"): what comes after it then says which
kind of house. A style counts only at a tempo it is played at. What is left gets the usual style of the owner's songs at
its tempo, marked as the guess it is.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Literal

from bundle.core.data import Data, Field

Basis = Literal["owner", "folder", "title", "release", "sound", "artists", "guess"]
SHARES = 4  # how many styles a track keeps
FAINT = 0.25  # of its strongest style: weaker ones are left out
SLACK_BPM = 5


class Style(Data):
    """A branch of the tree. `names` are what Discogs, MusicBrainz and titles call it, lower case, without hyphens."""

    id: str
    name: str
    parent: str | None = None
    tempo: tuple[int, int] = (0, 0)  # where it is usually played; (0, 0): anywhere
    about: str = ""
    names: tuple[str, ...] = Field(default=(), exclude=True)


def _branch(name: str, tempo: tuple[int, int], about: str, *names: str, styles: tuple[Style, ...] = ()) -> list[Style]:
    root = Style(id=_id(name), name=name, tempo=tempo, about=about, names=names or (name.lower(),))
    return [root, *(style.model_copy(update={"parent": root.id}) for style in styles)]


def _style(name: str, low: int, high: int, about: str, *names: str) -> Style:
    return Style(id=_id(name), name=name, tempo=(low, high), about=about, names=(name.lower(), *names))


def _id(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


TREE: list[Style] = [
    *_branch(
        "Techno",
        (125, 150),
        "A steady kick and machine sounds, born in Detroit in the 1980s.",
        styles=(
            _style("Detroit Techno", 120, 135, "The original: warm chords and soul over drum machines."),
            _style("Minimal Techno", 120, 132, "Few sounds, small changes, long blends.", "minimal", "microhouse"),
            _style("Deep Techno", 118, 132, "Slow-moving and hypnotic; made for long mixes.", "hypnotic techno"),
            _style("Dub Techno", 115, 130, "Chords that dissolve in echo and reverb."),
            _style("Melodic Techno", 120, 130, "Wide synth melodies and long, emotional breaks.", "melodic house", "melodic"),
            _style("Peak Time Techno", 128, 142, "Big-room drive for the middle of the night.", "future techno", "tribal"),
            _style("Acid Techno", 130, 150, "The squelching TB-303 bass line leads.", "acid", "bleep"),
            _style(
                "Industrial Techno", 130, 155, "Distorted, metallic and dark.", "industrial", "indus", "ebm", "rhythmic noise"
            ),
            _style("Hard Techno", 143, 165, "Fast, with a loud distorted kick.", "hardgroove techno", "rave"),
            _style("Schranz", 145, 170, "Hard, looped and relentless; a German speciality."),
        ),
    ),
    *_branch(
        "House",
        (118, 130),
        "Four kicks to the bar, claps and swing, from Chicago.",
        "house",
        "house music",
        styles=(
            _style("Deep House", 115, 126, "Soft chords and round bass."),
            _style("Garage House", 118, 128, "Gospel voices and pianos, from New York.", "vocal house", "italo house"),
            _style(
                "Disco & Nu-Disco",
                110,
                126,
                "Live grooves, strings and funk bass.",
                "disco",
                "nu disco",
                "euro disco",
                "hi nrg",
            ),
            _style("Tropical House", 100, 124, "Sunny melodies at an easy pace."),
            _style("Afro & Tribal House", 118, 126, "Percussion first.", "afro house", "tribal house", "latin house"),
            _style("Acid House", 118, 130, "House with a TB-303."),
            _style("Tech House", 122, 132, "House groove with techno's sounds.", "ghetto house", "hip house"),
            _style("Progressive House", 122, 132, "Builds slowly to one big melody.", "festival progressive house"),
            _style("Electro House", 124, 132, "Heavy, buzzing bass lines.", "future house", "bass house", "slap house"),
            _style(
                "Big Room",
                126,
                134,
                "Festival drops: one kick, one lead.",
                "big room house",
                "edm",
                "dutch house",
                "future rave",
            ),
        ),
    ),
    *_branch(
        "Trance",
        (130, 142),
        "Rolling bass and melodies that keep rising.",
        styles=(
            _style("Progressive Trance", 126, 136, "The calm, long-blend side of trance."),
            _style(
                "Uplifting Trance",
                134,
                142,
                "Big breakdowns and euphoric melodies.",
                "vocal trance",
                "dream trance",
                "euro trance",
            ),
            _style("Tech Trance", 134, 145, "Techno's kick with trance's energy."),
            _style(
                "Psytrance", 136, 150, "Galloping bass and swirling sounds.", "psy trance", "goa trance", "psychedelic trance"
            ),
            _style("Hard Trance", 138, 155, "Faster, with a harder kick."),
        ),
    ),
    *_branch(
        "Hard Dance",
        (145, 175),
        "The kick is the melody.",
        "hard dance",
        "hard house",
        "donk",
        styles=(
            _style("Jumpstyle", 138, 152, "Bouncing kicks to jump to."),
            _style("Hardstyle", 148, 162, "A pitched, distorted kick and huge leads.", "euphoric hardstyle"),
            _style("Rawstyle", 150, 165, "Hardstyle's rough and aggressive side.", "raw hardstyle"),
            _style("Makina", 150, 180, "Fast, happy and Spanish."),
            _style("Happy Hardcore", 160, 180, "Pianos, high voices and a racing kick."),
            _style("Hardcore", 155, 190, "The kick turned into a weapon.", "hardcore techno", "nu style gabber"),
            _style("Gabber", 160, 195, "Rotterdam, 1992: raw and very fast."),
            _style("Speedcore", 200, 300, "Beyond dancing.", "breakcore"),
        ),
    ),
    *_branch(
        "Eurodance",
        (125, 150),
        "Pop hooks on a dance beat, from the 1990s.",
        "eurodance",
        "euro house",
        "eurobeat",
        "europop",
        styles=(
            _style(
                "Italo",
                110,
                145,
                "Italy's dance pop, from disco to Gigi D'Agostino.",
                "italodance",
                "italo dance",
                "italo disco",
            ),
            _style("Hands Up", 130, 150, "Fast, bright and made to sing along."),
            _style("Dance Pop", 95, 132, "Pop songs built for the floor.", "electropop"),
            _style("Synth Pop", 90, 140, "Songs on synthesizers.", "synthwave", "new wave", "electroclash", "darkwave"),
        ),
    ),
    *_branch(
        "Bass & Breaks",
        (125, 178),
        "The drums break up and the bass takes over.",
        "breaks",
        "breakbeat",
        "big beat",
        "progressive breaks",
        styles=(
            _style("Electro", 110, 138, "Robot funk on an 808.", "freestyle"),
            _style("UK Garage", 128, 138, "Skipping drums and chopped voices.", "speed garage", "bassline", "garage"),
            _style("Dubstep", 136, 146, "Half-time drums over a huge bass.", "grime", "halftime"),
            _style("Trap & Future Bass", 130, 160, "Hip hop drums at festival size.", "trap edm", "future bass", "hybrid trap"),
            _style("Drum & Bass", 165, 180, "Racing breaks over slow bass.", "drum n bass", "drum and bass"),
            _style("Jungle", 155, 175, "Chopped breaks and reggae bass.", "juke"),
        ),
    ),
    *_branch(
        "Downtempo",
        (60, 120),
        "For before and after the club.",
        "downtempo",
        "chillwave",
        "chillout",
        "vaporwave",
        styles=(
            _style("Ambient", 0, 0, "Space and texture, often without a beat.", "dark ambient", "drone", "new age"),
            _style("Trip Hop", 70, 110, "Slow, smoky breaks.", "illbient", "lo fi hip hop"),
            _style(
                "IDM & Experimental",
                0,
                0,
                "Made to be listened to closely.",
                "idm",
                "experimental",
                "leftfield",
                "glitch",
                "abstract",
            ),
        ),
    ),
    *_branch(
        "Beyond Electronic",
        (0, 0),
        "Everything a DJ borrows from elsewhere.",
        "",
        styles=(
            _style("Pop", 0, 0, "", "k pop", "indie pop"),
            _style("Hip Hop & R&B", 0, 0, "", "hip hop", "pop rap", "contemporary r&b", "r&b", "trap", "crunk"),
            _style("Rock", 0, 0, "", "hard rock", "classic rock", "pop rock", "indie rock", "alternative rock"),
            _style("Soul & Funk", 0, 0, "", "soul", "funk"),
            _style("Latin", 0, 0, "", "reggaeton", "latin pop"),
            _style(
                "More",
                0,
                0,
                "Folk, jazz, reggae, classical and the rest.",
                "country",
                "folk",
                "jazz",
                "reggae",
                "classical",
                "blues",
            ),
        ),
    ),
]
BY_ID = {style.id: style for style in TREE}
_NAMED = {name: style.id for style in TREE for name in style.names if name}
# Discogs files each style under a genre; outside Electronic the genre is the branch.
_GENRES = {"Pop": "pop", "Hip Hop": "hip-hop-r-b", "Rock": "rock", "Funk / Soul": "soul-funk", "Latin": "latin"}
_SAID = ("techno", "hard techno", "acid", "schranz", "psytrance", "hardstyle", "hardcore", "gabber", "makina", "dubstep")
_TITLE = re.compile(rf"\b({'|'.join(sorted(_SAID, key=len, reverse=True))})\b", re.IGNORECASE)


class Place(Data):
    """Where a track sits: its styles by id, strongest first, as shares of 1."""

    styles: list[tuple[str, float]]
    basis: Basis


def named(name: str) -> str | None:
    """The branch a genre is, however it is written."""
    return _NAMED.get(re.sub(r"[\s\-\u2010]+", " ", name.lower()).strip())


def _electronic(style: str) -> bool:
    return BY_ID[style].parent != "beyond-electronic"


def _shares(strength: Mapping[str, float]) -> list[tuple[str, float]]:
    top = sorted(strength.items(), key=lambda entry: -entry[1])[:SHARES]
    kept = [(style, value) for style, value in top if value >= FAINT * top[0][1]]
    total = sum(value for _, value in kept)
    return [(style, round(value / total, 3)) for style, value in kept]


def by_folder(folder: str) -> str | None:
    """The style a folder is named after: "Techno - Melodic", "Dancing House". The most precise of its words counts."""
    words = re.findall(r"[^\W_]+(?:&[^\W_]+)*", folder.lower())
    spans = [" ".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, len(words) + 1)]
    found = [(BY_ID[style].parent is not None, len(span), style) for span in spans if (style := named(span))]
    return max(found)[2] if found else None


def inside(place: Place | None, family: str) -> Place | None:
    """What `place` says about songs of this family only."""
    if place is None:
        return None
    kept = {style: share for style, share in place.styles if style == family or BY_ID[style].parent == family}
    return Place(styles=_shares(kept), basis=place.basis) if kept else None


def by_discogs(strengths: Mapping[str, float], basis: Basis, bpm: float | None = None) -> Place | None:
    """`strengths` is how much of each Discogs style ("Electronic/Techno") there is: heard in the file, or on releases."""
    strength: dict[str, float] = {}
    for label, value in strengths.items():
        genre, _, name = label.partition("/")
        if genre.startswith("Funk"):  # "Funk / Soul" holds the separator itself
            genre = "Funk / Soul"
        style = named(name) if genre == "Electronic" else _GENRES.get(genre, "more")
        if style is not None and fits(BY_ID[style], bpm):
            strength[style] = max(strength.get(style, 0.0), value)
    return Place(styles=_shares(strength), basis=basis) if strength and max(strength.values()) > 0 else None


def by_title(title: str) -> Place | None:
    """What the title says the track is: "Techno Version", "Hardcore Vibes"."""
    said = {named(match.lower()): 1.0 for match in _TITLE.findall(title)}
    return Place(styles=_shares({style: 1.0 for style in said if style}), basis="title") if said else None


def by_artists(genres: list[Mapping[str, int]], bpm: float | None) -> Place | None:
    """`genres` holds, for each of the track's artists in their order, how many people gave them each genre.

    The first artist counts double. Without anything about the first, one of the others is not enough: names are shared.
    """
    known = [index for index, given in enumerate(genres) if given]
    if not known or (known[0] != 0 and len(known) < 2):
        return None
    club = [index for index in known if is_electronic(genres[index])]
    strength: dict[str, float] = {}
    for index in club or known:
        most = max(genres[index].values())
        for name, count in genres[index].items():
            style = named(name)
            if style is None or _electronic(style) != bool(club) or not fits(BY_ID[style], bpm):
                continue
            # A family says less than one of its styles, and "EDM" says hardly anything.
            weight = 0.4 if name == "edm" else 0.6 if BY_ID[style].parent is None else 1.0
            strength[style] = strength.get(style, 0.0) + weight * (0.5 + 0.5 * count / most) * (2 if index == 0 else 1)
    return Place(styles=_shares(strength), basis="artists") if strength else None


def is_electronic(genres: Mapping[str, int]) -> bool:
    """Whether people call this artist electronic more than anything else."""
    club = other = 0
    for name, count in genres.items():
        style = named(name)
        if name in ("electronic", "dance", "club") or (style is not None and _electronic(style)):
            club += count
        elif style is not None:
            other += count
    return club > other


def fits(style: Style, bpm: float | None) -> bool:
    """Whether the style is played at this tempo; half and double count as the same."""
    low, high = style.tempo
    if bpm is None or not high:
        return True
    return any(low - SLACK_BPM <= tempo <= high + SLACK_BPM for tempo in (bpm, bpm * 2, bpm / 2))


def namesake(candidates: list[Mapping[str, int]]) -> Mapping[str, int]:
    """Which of the artists who share a name is the DJ's: the electronic ones, or the only one anybody described."""
    tagged = [genres for genres in candidates if genres]
    if len(tagged) == 1:
        return tagged[0]
    return {name: count for genres in tagged if is_electronic(genres) for name, count in genres.items()}
