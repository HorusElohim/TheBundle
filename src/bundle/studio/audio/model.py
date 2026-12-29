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

"""What the audio section knows about a track, on the track's own clock: rekordbox's time, in seconds."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal

from bundle.core.data import Data, Field

WAVE_RATE = 150  # waveform columns per second, each three bytes: the low, mid and high band's height
SONG_S = 30  # shorter files are samples, not songs
Source = Literal["file", "spotify", "edit"]


class Cue(Data):
    """A point (or, with an end, a loop) of a track. `hot` is its pad, 0 (A) to 7 (H); None is a memory cue."""

    t: float = Field(ge=0)
    end: float | None = Field(default=None, ge=0)
    hot: int | None = Field(default=None, ge=0, le=7)
    name: str = Field(default="", max_length=60)
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")


class Phrase(Data):
    """A musical section, from beat `first` up to beat `last` (0-based, `last` not included)."""

    kind: str
    first: int
    last: int
    start: float
    end: float


class Analysis(Data):
    """The beat grid and phrases of a track. Its waveform is served apart, as bytes."""

    beats: list[float] = Field(default_factory=list)
    numbers: list[int] = Field(default_factory=list)  # each beat's place in its bar, 1 to 4
    tempos: list[float] = Field(default_factory=list)  # each beat's BPM, as rekordbox measured it
    phrases: list[Phrase] = Field(default_factory=list)


class Track(Data):
    id: str
    title: str | None  # None: rekordbox keeps this name encrypted (a streaming track)
    artist: str | None = None
    bpm: float | None = None
    estimated: bool = False  # Studio found the tempo itself: rekordbox has not analysed the file
    key: str | None = None  # as rekordbox writes it
    camelot: str | None = None
    duration_s: float = 0
    source: Source = "file"
    plays: int = 0
    cues: list[Cue] = Field(default_factory=list)
    spotify_id: str | None = None
    # Kept on this host, never sent to a page:
    path: Path | None = Field(default=None, exclude=True)
    analysis_file: Path | None = Field(default=None, exclude=True)
    cover_file: Path | None = Field(default=None, exclude=True)  # rekordbox's copy: here while the drive is not
    details: dict[str, str] = Field(default_factory=dict, exclude=True)  # rekordbox XML attributes to give back intact

    @property
    def artists(self) -> list[str]:
        """Each artist by name: Spotify and rekordbox write them one after the other."""
        return [name for name in map(str.strip, (self.artist or "").split(",")) if name]

    @property
    def available(self) -> bool:
        """Whether its file is on this computer right now."""
        return self.path is not None and self.path.is_file()

    @property
    def drive(self) -> str | None:
        """The drive its file is on, when that is why it is not here."""
        on_drive = self.path is not None and self.path.parts[1:2] == ("Volumes",)
        return self.path.parts[2] if self.path and on_drive and not self.available else None


class Play(Data):
    track: str
    at: datetime


class RecordedSet(Data):
    """One rekordbox history: the tracks in the order they were played."""

    id: str
    name: str
    plays: list[Play]


class Playlist(Data):
    """A playlist of rekordbox's, with its tracks in order."""

    id: str
    name: str
    tracks: list[str]


class Collection(Data):
    tracks: dict[str, Track] = Field(default_factory=dict)
    sets: list[RecordedSet] = Field(default_factory=list)  # newest first
    playlists: list[Playlist] = Field(default_factory=list)
