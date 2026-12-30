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

"""rekordbox, as Studio meets it: its library is read from a private copy and never written.

What Studio prepares goes back through rekordbox's own door, an XML library the owner imports. `master.db` is
rekordbox's own SQLCipher database; `pyrekordbox` opens the copy. rekordbox additionally encrypts the names of streaming
tracks inside it: those stay unread (`title` is None) and the Spotify connector asks Spotify for them instead.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

from bundle.core import logger

from .keys import camelot
from .model import Analysis, Collection, Cue, Phrase, Play, Playlist, RecordedSet, Track

log = logger.get_logger(__name__)

SPOTIFY = "spotify:track:"
_ENCRYPTED = re.compile(r"\$\w+:v\d+:")
_PADS = {1: 0, 2: 1, 3: 2, 5: 3, 6: 4, 7: 5, 8: 6, 9: 7}  # rekordbox's cue kinds to pads A-H; 0 is a memory cue
_HIGH_MOOD = {1: "Intro", 2: "Up", 3: "Down", 5: "Chorus", 6: "Outro"}
_OTHER_MOODS = {1: "Intro", **dict.fromkeys(range(2, 8), "Verse"), 8: "Bridge", 9: "Chorus", 10: "Outro"}


class RekordboxUnavailable(Exception):
    """The library cannot be read on this host; the message says why."""


def stamp(folder: Path) -> tuple[tuple[int, int], ...]:
    """What changes when rekordbox saves: the database's and its write-ahead log's times and sizes."""
    files = (folder / name for name in ("master.db", "master.db-wal"))
    return tuple((file.stat().st_mtime_ns, file.stat().st_size) for file in files if file.is_file())


def _text(value: str | None) -> str | None:
    text = (value or "").strip()
    return None if not text or _ENCRYPTED.match(text) else text


def _cue(row: Any) -> Cue | None:
    if row.InMsec is None or row.InMsec < 0 or (row.Kind and row.Kind not in _PADS):
        return None
    end = row.OutMsec / 1000 if (row.OutMsec or -1) > row.InMsec else None
    return Cue(t=row.InMsec / 1000, end=end, hot=_PADS.get(row.Kind), name=(_text(row.Comment) or "")[:60])


def _details(row: Any) -> dict[str, str]:
    """The XML attributes that describe the track in rekordbox, so an import gives back what is already there."""
    fields = {
        "Name": row.Title,
        "Artist": row.Artist and row.Artist.Name,
        "Remixer": row.Remixer and row.Remixer.Name,
        "Album": row.Album and row.Album.Name,
        "Genre": row.Genre and row.Genre.Name,
        "Label": row.Label and row.Label.Name,
        "Tonality": row.Key and row.Key.ScaleName,
        "Comments": row.Commnt,
        "Year": row.ReleaseYear,
        "TrackNumber": row.TrackNo,
        "DiscNumber": row.DiscNo,
        "BitRate": row.BitRate,
        "SampleRate": row.SampleRate,
        "Size": row.FileSize,
        "PlayCount": row.DJPlayCount,
        "Rating": (row.Rating or 0) * 51,  # rekordbox XML counts a star as 51
        "DateAdded": row.DateCreated,
    }
    return {name: str(value) for name, value in fields.items() if value not in (None, "", 0, "0")}


def _track(row: Any, cues: list[Cue], share: Path) -> Track:
    location = row.FolderPath or ""
    spotify = location.startswith(SPOTIFY)
    key = row.Key.ScaleName if row.Key else None
    return Track(
        id=str(row.ID),
        title=_text(row.Title),
        artist=_text(row.Artist.Name) if row.Artist else None,
        bpm=row.BPM / 100 if row.BPM else None,
        key=key,
        camelot=camelot(key),
        duration_s=row.Length or 0,
        source="spotify" if spotify else "file",
        plays=int(row.DJPlayCount or 0),
        cues=cues,
        spotify_id=location.removeprefix(SPOTIFY) if spotify else None,
        path=None if spotify or not location else Path(location),
        analysis_file=share / row.AnalysisDataPath.lstrip("/") if row.AnalysisDataPath else None,
        cover_file=share / row.ImagePath.lstrip("/") if row.ImagePath else None,
        details={} if spotify else _details(row),
    )


def read_collection(folder: Path) -> Collection:
    """Every track and recorded set of the rekordbox library in `folder`, read from a copy that is gone afterwards."""
    if not (folder / "master.db").is_file():
        raise RekordboxUnavailable("No rekordbox library on this computer.")
    try:
        from pyrekordbox import MasterDatabase
    except ImportError:
        raise RekordboxUnavailable("Install thebundle[dj] to read the rekordbox library.") from None
    logging.getLogger("pyrekordbox").setLevel(logging.ERROR)  # it warns, on each read, of what matters to writers only
    with tempfile.TemporaryDirectory(prefix="studio-rekordbox-") as private:  # mode 0700
        _copy(folder, Path(private))
        try:
            database = MasterDatabase(path=Path(private) / "master.db", db_dir=folder)
        except Exception as error:  # pyrekordbox, SQLAlchemy and SQLCipher each raise their own
            log.warning("rekordbox library not readable: %s", error)
            raise RekordboxUnavailable("This rekordbox version's library cannot be read.") from error
        try:
            return _collection(database, folder / "share")
        finally:
            database.close()


def _copy(folder: Path, target: Path) -> None:
    """The database with its write-ahead log, as they were at one moment: again if rekordbox saved meanwhile."""
    for _ in range(5):
        before = stamp(folder)
        for file in folder.glob("master.db*"):
            shutil.copy2(file, target)
        if stamp(folder) == before:
            return
    raise RekordboxUnavailable("rekordbox is busy saving its library. Try again in a moment.")


def _kept(rows: Iterable[Any]) -> Iterable[Any]:
    """rekordbox marks what the owner deletes and keeps the row."""
    return (row for row in rows if not row.rb_local_deleted)


def _collection(database: Any, share: Path) -> Collection:
    cues: dict[str, list[Cue]] = {}
    for row in _kept(database.get_cue()):
        if (cue := _cue(row)) is not None:
            cues.setdefault(str(row.ContentID), []).append(cue)
    tracks = {}
    for row in _kept(database.get_content()):
        track = _track(row, sorted(cues.get(str(row.ID), []), key=lambda cue: cue.t), share)
        tracks[track.id] = track
    sets = []
    for history in _kept(database.get_history()):
        songs = sorted(_kept(history.Songs), key=lambda song: song.TrackNo or 0)
        plays = [Play(track=str(song.ContentID), at=song.created_at) for song in songs if str(song.ContentID) in tracks]
        if plays:
            sets.append(RecordedSet(id=str(history.ID), name=history.Name, plays=plays))
    playlists = []
    for playlist in _kept(database.get_playlist()):
        songs = sorted(_kept(playlist.Songs), key=lambda song: song.TrackNo or 0)
        kept = list(dict.fromkeys(str(song.ContentID) for song in songs if str(song.ContentID) in tracks))
        if kept:  # folders and rekordbox's intelligent playlists list none
            playlists.append(Playlist(id=str(playlist.ID), name=playlist.Name, tracks=kept))
    newest = sorted(sets, key=lambda recorded: recorded.plays[0].at, reverse=True)
    return Collection(tracks=tracks, sets=newest, playlists=playlists)


# rekordbox's analysis files, which stay on this computer even while the drive holding the music is unplugged


def _tag(file: Path, name: str) -> Any | None:
    """One section of an analysis file. Only that one is parsed: the others are large, and slow to read."""
    from pyrekordbox.anlz import AnlzFile

    if not file.is_file():
        return None
    data = file.read_bytes()
    head = int.from_bytes(data[4:8], "big")
    at = head
    while at + 12 <= len(data):
        length = int.from_bytes(data[at + 8 : at + 12], "big")
        if data[at : at + 4] == name.encode():
            alone = data[:8] + (head + length).to_bytes(4, "big") + data[12:head] + data[at : at + length]
            return AnlzFile.parse(alone).tags[0]
        at += max(length, 12)
    return None


def read_analysis(track: Track) -> Analysis:
    """The track's beat grid and phrases, empty where rekordbox made none."""
    file = track.analysis_file
    if file is None or (grid := _tag(file, "PQTZ")) is None:
        return Analysis()
    numbers, tempos, times = grid.get()
    beats = [round(float(t), 3) for t in times]
    analysis = Analysis(
        beats=beats, numbers=[int(number) for number in numbers], tempos=[round(float(tempo), 2) for tempo in tempos]
    )
    if not beats or (structure := _tag(file.with_suffix(".EXT"), "PSSI")) is None:
        return analysis
    content = structure.get()
    kinds = _HIGH_MOOD if content.mood == 1 else _OTHER_MOODS
    starts = [min(max(entry.beat - 1, 0), len(beats) - 1) for entry in content.entries]
    ends = [*starts[1:], min(max(content.end_beat - 1, 0), len(beats) - 1)]
    phrases = [
        Phrase(kind=kinds.get(entry.kind, "Verse"), first=first, last=last, start=beats[first], end=beats[last])
        for entry, first, last in zip(content.entries, starts, ends, strict=True)
        if last > first
    ]
    return analysis.model_copy(update={"phrases": phrases})


def read_wave(track: Track) -> bytes:
    """The three-band waveform, `WAVE_RATE` columns per second of (low, mid, high), empty when rekordbox made none."""
    if track.analysis_file is None or (tag := _tag(track.analysis_file.with_suffix(".2EX"), "PWV7")) is None:
        return b""
    return bytes(tag.struct.content.entries)


# The way back


def _tempo_changes(analysis: Analysis) -> Iterable[tuple[float, float, int]]:
    """(time, BPM, beat in bar) where the grid starts, where its tempo changes, and where an edit breaks a bar."""
    expected = None
    for beat, bpm, number in zip(analysis.beats, analysis.tempos, analysis.numbers, strict=False):
        if (bpm, number) != expected:
            yield beat, bpm, number
        expected = (bpm, number % 4 + 1)


def library_xml(prepared: Iterable[tuple[Track, list[Cue], Analysis]], playlists: Mapping[str, list[str]]) -> bytes:
    """A rekordbox XML library of `prepared` tracks with their cues and grid, and of `playlists`: track ids by name."""
    root = ET.Element("DJ_PLAYLISTS", Version="1.0.0")
    ET.SubElement(root, "PRODUCT", Name="TheBundle Studio", Version="1", Company="TheBundle")
    collection = ET.SubElement(root, "COLLECTION")
    # XML links playlist entries by integer, even for files whose Studio IDs are strings.
    keys: dict[str, str] = {}
    for number, (track, cues, analysis) in enumerate(prepared, 1):
        keys[track.id] = str(number)
        node = ET.SubElement(
            collection,
            "TRACK",
            {
                **track.details,
                "TrackID": keys[track.id],
                "TotalTime": str(round(track.duration_s)),
                "Location": "file://localhost" + quote(str(track.path)),
                **({"AverageBpm": f"{track.bpm:.2f}"} if track.bpm else {}),
            },
        )
        for start, bpm, number in _tempo_changes(analysis):
            ET.SubElement(node, "TEMPO", Inizio=f"{start:.3f}", Bpm=f"{bpm:.2f}", Metro="4/4", Battito=str(number))
        for cue in cues:
            mark = {"Name": cue.name, "Type": "0" if cue.end is None else "4", "Start": f"{cue.t:.3f}"}
            if cue.end is not None:
                mark["End"] = f"{cue.end:.3f}"
            mark["Num"] = str(-1 if cue.hot is None else cue.hot)
            if cue.color and cue.hot is not None:
                mark |= {band: str(int(cue.color[i : i + 2], 16)) for band, i in (("Red", 1), ("Green", 3), ("Blue", 5))}
            ET.SubElement(node, "POSITION_MARK", mark)
    collection.set("Entries", str(len(collection)))
    top = ET.SubElement(ET.SubElement(root, "PLAYLISTS"), "NODE", Type="0", Name="ROOT", Count=str(len(playlists)))
    for name, ids in playlists.items():
        playlist = ET.SubElement(top, "NODE", Name=name, Type="1", KeyType="0", Entries=str(len(ids)))
        for track_id in ids:
            ET.SubElement(playlist, "TRACK", Key=keys[track_id])
    ET.indent(root)
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)
