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

"""The audio section through the shipped site: a genuine encrypted rekordbox library with its analysis files, sound decoded
and cut by FFmpeg, and a stand-in Spotify on a loopback port."""

import asyncio
import base64
import hashlib
import json
import shutil
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import wave
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timedelta
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import httpx
import numpy as np
import pytest
import uvicorn
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from bundle.studio import StudioSettings
from bundle.studio.audio import added, artists, discogs, exports, listen, matching, names, pipeline, placing, similar, styles
from bundle.studio.audio.coach import Check, PhaseSample, read
from bundle.studio.audio.listenbrainz import Neighbour
from bundle.studio.audio.model import Track
from bundle.studio.audio.radio import Company, Identity, Map
from bundle.website.core.app import create_app
from bundle.website.sites.studio import site_manifest

pytest.importorskip("pyrekordbox", reason="the dj extra is not installed")
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is not installed")

RATE, BPM, BEATS = 44100, 120.0, 257
HIGH, INTRO, UP, DOWN, CHORUS, OUTRO = 1, 1, 2, 3, 5, 6
PHRASES = [(1, INTRO), (33, CHORUS), (97, DOWN), (129, UP), (145, CHORUS), (225, OUTRO)]  # (first beat, kind), 1-based
CLIENT_ID = "0123456789abcdef0123456789abcdef"
SPOTIFY_ID = "4uLU6hMCjMI75M1A2tKUQC"
ENCRYPTED = "$A7:v1:c3R1ZGlv:bm90LXRvLWJlLXJlYWQ="


def section(name: bytes, head: bytes, body: bytes) -> bytes:
    return name + struct.pack(">II", 12 + len(head), 12 + len(head) + len(body)) + head + body


def analysis_file(*sections: bytes) -> bytes:
    body = b"".join(sections)
    return b"PMAI" + struct.pack(">IIIIII", 28, 28 + len(body), 1, 0x10000, 0x10000, 0) + body


def write_analysis(file: Path, phrases: list[tuple[int, int]]) -> None:
    """The three files rekordbox writes for a track of BEATS beats at BPM: grid, phrases, three-band waveform."""
    file.parent.mkdir(parents=True)
    grid = b"".join(struct.pack(">HHI", i % 4 + 1, round(BPM * 100), round(i * 60_000 / BPM)) for i in range(BEATS))
    file.write_bytes(analysis_file(section(b"PQTZ", struct.pack(">III", 0, 0x80000, BEATS), grid)))
    entries = b"".join(struct.pack(">HHH18x", i + 1, beat, kind) for i, (beat, kind) in enumerate(phrases))
    head = struct.pack(">IHH6xH4x", 24, len(phrases), HIGH, BEATS)
    file.with_suffix(".EXT").write_bytes(analysis_file(section(b"PSSI", head, entries) if phrases else b""))
    columns = round(BEATS * 60 / BPM * 150)
    wave_head = struct.pack(">III", 3, columns, 150 << 16)
    file.with_suffix(".2EX").write_bytes(analysis_file(section(b"PWV7", wave_head, bytes((90, 60, 30)) * columns)))


def write_kicks(file: Path, late_s: float) -> None:
    """A kick with a sharp click on every beat, `late_s` after the grid says, as an encoder's delay does."""
    t = np.arange(round(0.08 * RATE)) / RATE
    kick = 0.7 * np.sin(2 * np.pi * 60 * t) * np.exp(-t * 40) + 0.3 * np.sin(2 * np.pi * 6000 * t) * np.exp(-t * 400)
    sound = np.zeros(round((BEATS * 60 / BPM + 1) * RATE))
    for beat in range(BEATS):
        at = round((beat * 60 / BPM + late_s) * RATE)
        sound[at : at + len(kick)] += kick
    with wave.open(str(file), "wb") as out:
        out.setnchannels(1), out.setsampwidth(2), out.setframerate(RATE)
        out.writeframes((sound * 32000).astype("<i2").tobytes())


def make_library(tmp_path: Path, unanalysed: bool = False) -> Path:
    """A rekordbox folder: `kicks` (a file with phrases), `cued` (with the owner's cue), `gone` (deleted), and a Spotify
    track whose name rekordbox encrypted; one recorded set."""
    from pyrekordbox.masterdb import models as m
    from pyrekordbox.masterdb.database import BLOB, deobfuscate
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from sqlcipher3 import dbapi2

    folder = tmp_path / "rekordbox"
    folder.mkdir()
    write_kicks(tmp_path / "kicks & co.wav", late_s=0.02)
    engine = create_engine(f"sqlite+pysqlcipher://:{deobfuscate(BLOB)}@/{folder / 'master.db'}?", module=dbapi2)
    for table in m.Base.metadata.tables.values():  # rekordbox leaves most columns empty; the models forbid it
        for column in table.columns:
            column.nullable = not column.primary_key
    m.Base.metadata.create_all(engine)
    start = datetime(2026, 12, 27, 22, 0)

    # A song imported in rekordbox and not analysed there: no tempo, no key, no analysis files.
    write_kicks(tmp_path / "new.wav", late_s=0.13)
    new = m.DjmdContent(ID="new", Title="New", FolderPath=str(tmp_path / "new.wav"), BPM=0, Length=128)

    def content(key: str, title: str, path: str, bpm: float, scale: str, **more) -> m.DjmdContent:
        write_analysis(folder / "share" / "ANLZ" / key / "ANLZ0000.DAT", PHRASES)
        known = {"BPM": round(bpm * 100), "KeyID": scale, "Length": 128, "AnalysisDataPath": f"/ANLZ/{key}/ANLZ0000.DAT"}
        return m.DjmdContent(ID=key, Title=title, FolderPath=path, **known, **more)

    with Session(engine) as session:
        session.add_all([m.DjmdKey(ID=name, ScaleName=name) for name in ("Am", "8A", "Em", "F#m")])
        session.add(m.DjmdArtist(ID="1", Name="The Artist"))
        session.add_all(
            [
                content(
                    "kicks",
                    "Kicks & co",
                    str(tmp_path / "kicks & co.wav"),
                    120,
                    "Am",
                    ArtistID="1",
                    Rating=4,
                    Commnt="mine",
                    ImagePath="/Artwork/kicks/artwork.jpg",
                ),
                content("cued", "Cued", "/Volumes/DJ/cued.mp3", 124, "Em"),
                content("bridge", "Between", "/Volumes/DJ/between.mp3", 129, "8A"),
                content("far", "Far", "/Volumes/DJ/far.mp3", 135, "8A"),
                content("clash", "Clash", "/Volumes/DJ/clash.mp3", 135, "F#m"),
                content("gone", "Gone", "/Volumes/DJ/gone.mp3", 120, "Am", rb_local_deleted=1),
                content("stream", ENCRYPTED, f"spotify:track:{SPOTIFY_ID}", 60, "8A"),
            ]
        )
        if unanalysed:
            session.add(new)
        session.add(m.DjmdCue(ID="1", ContentID="cued", InMsec=1000, OutMsec=-1, Kind=5, Comment="Mine"))
        session.add(m.DjmdCue(ID="2", ContentID="kicks", InMsec=9000, OutMsec=-1, Kind=1, rb_local_deleted=1))
        session.add(m.DjmdHistory(ID="h", Name="HISTORY 2026-12-27", Attribute=0))
        session.add_all(
            [m.DjmdPlaylist(ID="p", Name="Warm-up", Attribute=0), m.DjmdPlaylist(ID="e", Name="Empty", Attribute=0)]
        )
        for number, track in enumerate(("far", "stream", "kicks", "gone")):
            session.add(m.DjmdSongPlaylist(ID=f"p{number}", PlaylistID="p", ContentID=track, TrackNo=number + 1))
        for number, (track, minute) in enumerate([("kicks", 0), ("cued", 5), ("far", 10), ("clash", 10.2), ("stream", 15)]):
            at = start + timedelta(minutes=minute)
            session.add(m.DjmdSongHistory(ID=str(number), HistoryID="h", ContentID=track, TrackNo=number + 1, created_at=at))
        session.commit()
    engine.dispose()
    return folder


@pytest.fixture
def library(tmp_path) -> Path:
    return make_library(tmp_path)


def studio(tmp_path: Path, **settings) -> TestClient:
    own = {"data_dir": tmp_path / "studio", "music_dir": tmp_path / "music", "rekordbox_dir": tmp_path / "rekordbox"}
    nowhere = "http://127.0.0.1:9"  # nothing answers there
    settings = {"spotify_titles_url": nowhere, "musicbrainz_url": nowhere, "listenbrainz_url": nowhere, **settings}
    settings = {"youtube_url": nowhere, "deezer_url": nowhere, **settings}
    settings = StudioSettings(gpu_command=("true",), comfy_port=9, workflow_seeds=None, **own, **settings)
    return TestClient(create_app(site_manifest(settings)), base_url="http://127.0.0.1:8100")


def test_the_library_is_read_from_a_copy_and_an_encrypted_name_is_not_shown(tmp_path, library):
    before = {file: (file.read_bytes(), file.stat().st_mtime_ns) for file in library.glob("master.db*")}
    with studio(tmp_path) as app:
        answer = app.get("/api/audio")
        found = answer.json()
        page = app.get("/audio")
    tracks = {track["id"]: track for track in found["tracks"]}
    assert found["rekordbox"] == {"connected": True, "problem": None}
    assert set(tracks) == {"kicks", "cued", "bridge", "far", "clash", "stream"}
    assert (tracks["kicks"]["title"], tracks["kicks"]["artist"], tracks["kicks"]["camelot"]) == (
        "Kicks & co",
        "The Artist",
        "8A",
    )
    assert (tracks["kicks"]["available"], tracks["kicks"]["cues"], tracks["cued"]["cues"]) == (True, 0, 1)
    assert (tracks["cued"]["available"], tracks["cued"]["drive"]) == (False, "DJ")
    assert (tracks["stream"]["title"], tracks["stream"]["source"], tracks["stream"]["spotify_id"]) == (
        None,
        "spotify",
        SPOTIFY_ID,
    )
    assert ENCRYPTED not in answer.text and str(tmp_path) not in answer.text
    assert page.status_code == 200 and "data-booth" in page.text
    assert {file: (file.read_bytes(), file.stat().st_mtime_ns) for file in library.glob("master.db*")} == before


def test_without_rekordbox_the_section_says_so_and_still_opens(tmp_path):
    with studio(tmp_path) as app:
        found = app.get("/api/audio").json()
        assert app.get("/audio").status_code == 200
    assert found["rekordbox"] == {"connected": False, "problem": "No rekordbox library on this computer."}
    assert found["tracks"] == []


def xml_playlists(root: ET.Element) -> dict:
    names = {node.get("TrackID"): node.get("Name") for node in root.find("COLLECTION")}
    return {
        node.get("Name"): [names[entry.get("Key")] for entry in node] for node in root.iter("NODE") if node.get("Type") == "1"
    }


def test_the_owner_chooses_the_playlists_and_the_name_of_the_export(tmp_path, library):
    with studio(tmp_path) as app:
        listed = app.get("/api/audio/export").json()
        ask = {"playlists": ["rekordbox:p"], "file": "../../Friday: warm-up.XML"}
        app.put("/api/audio/tracks/kicks/style", json={"style": "house"})
        made = app.post("/api/audio/export", json=ask).json()
        nameless = app.post("/api/audio/export", json={**ask, "file": " ../ "})
        gone = app.post("/api/audio/export", json={**ask, "playlists": ["rekordbox:p", "studio:gone"]})
        cross = app.post("/api/audio/export", json=ask, headers={"Origin": "http://evil"})
    assert listed == [{"id": "rekordbox:p", "name": "Warm-up", "kind": "rekordbox", "files": 2}]  # without Spotify's song
    assert Path(made["path"]) == tmp_path / "music" / "Friday warm-up.xml"
    assert (made["tracks"], made["cued"], made["drives"], made["playlists"]) == (2, 2, {"DJ": 1}, ["Warm-up"])
    assert (nameless.status_code, gone.status_code, cross.status_code) == (422, 404, 403)
    assert [file.name for file in (tmp_path / "music").iterdir()] == ["Friday warm-up.xml"]
    root = ET.parse(made["path"]).getroot()
    tracks = {node.get("Name"): node for node in root.find("COLLECTION")}
    assert set(tracks) == {"Kicks & co", "Far"} and all(track.find("POSITION_MARK") is not None for track in tracks.values())
    kicks = tracks["Kicks & co"]
    assert (kicks.get("Genre"), kicks.get("Comments")) == ("House", "mine")
    assert xml_playlists(root) == {"Warm-up": ["Far", "Kicks & co"]}


def test_folders_are_playlists_and_names_stay_apart():
    tracks = [Track(id=str(n), title="x", path=Path(f"/x/Techno/{n}.m4a"), duration_s=200) for n in range(5)]
    tracks += [Track(id="alone", title="x", path=Path("/x/Album/1.m4a"), duration_s=200)]
    (found,) = exports.folders(tracks)
    assert (found.name, found.tracks) == ("Techno", list("01234"))
    assert list(exports.by_unique_name([found, found, found])) == ["Techno", "Techno (2)", "Techno (3)"]


def test_prepared_cues_reach_the_rekordbox_xml_with_the_grid_and_the_details_already_there(tmp_path, library):
    with studio(tmp_path) as app:
        refused = app.post("/api/audio/export", json={})
        prepared = app.post("/api/audio/prepare").json()
        edited = [{"t": 16.0, "hot": 1, "name": "My drop", "color": "#E62828"}, {"t": 20.0, "end": 22.0, "name": "Hold"}]
        assert app.put("/api/audio/tracks/kicks/cues", json={"cues": edited}).status_code == 200
        twice = app.put("/api/audio/tracks/kicks/cues", json={"cues": [{"t": 1, "hot": 0}, {"t": 2, "hot": 0}]})
        exported = app.post("/api/audio/export", json={}).json()
    assert refused.status_code == 409 and twice.status_code == 422
    assert prepared == {"prepared": 4}  # `cued` has the owner's cue and `stream` is Spotify's
    with studio(tmp_path) as app:  # kept across a restart
        assert app.get("/api/audio/tracks/kicks").json()["cues"][0]["name"] == "My drop"
        assert app.get("/api/audio/tracks/cued").json()["cues"][0] | {"color": None} == {
            "t": 1.0, "end": None, "hot": 3, "name": "Mine", "color": None,
        }  # fmt: skip

    root = ET.parse(exported["path"]).getroot()
    tracks = {node.get("Name"): node for node in root.find("COLLECTION")}
    assert set(tracks) == {"Kicks & co", "Between", "Far", "Clash"} and exported["tracks"] == 4
    assert xml_playlists(root) == {"Studio: on this computer": ["Kicks & co"], "Studio: on DJ": ["Between", "Far", "Clash"]}
    assert exported["drives"] == {"DJ": 3}
    kicks = tracks["Kicks & co"]
    assert kicks.get("Location").startswith("file://localhost/") and kicks.get("Location").endswith("/kicks%20%26%20co.wav")
    assert [kicks.get(name) for name in ("Name", "Artist", "Rating", "Comments", "Tonality")] == [
        "Kicks & co", "The Artist", "204", "mine", "Am",
    ]  # fmt: skip
    assert [tempo.attrib for tempo in kicks.iter("TEMPO")] == [
        {"Inizio": "0.000", "Bpm": "120.00", "Metro": "4/4", "Battito": "1"}
    ]
    marks = [(mark.get("Name"), mark.get("Type"), mark.get("Start"), mark.get("Num")) for mark in kicks.iter("POSITION_MARK")]
    assert marks == [("My drop", "0", "16.000", "1"), ("Hold", "4", "20.000", "-1")]
    suggested = [(mark.get("Name"), float(mark.get("Start"))) for mark in tracks["Far"].iter("POSITION_MARK")]
    assert suggested == [("Mix in", 0.0), ("Drop", 16.0), ("Break", 48.0), ("Drop 2", 72.0)]  # the last phrases are too short


def kick_times(file: Path) -> np.ndarray:
    """When each kick's click starts in an AIFF Studio wrote (16-bit big-endian stereo at the end of the file)."""
    data = file.read_bytes()
    at = data.index(b"SSND")
    size = struct.unpack(">I", data[at + 4 : at + 8])[0] - 8
    loud = np.abs(np.frombuffer(data[at + 16 : at + 16 + size], ">i2").reshape(-1, 2)[:, 0].astype(float)) > 1500
    starts = np.flatnonzero(loud & ~np.concatenate([[False], loud[:-1]]))
    return starts[np.concatenate([[True], np.diff(starts) > 0.2 * RATE])] / RATE


@needs_ffmpeg
def test_an_edit_is_cut_on_the_beats_that_are_heard_and_joins_the_library(tmp_path, library):
    original = (tmp_path / "kicks & co.wav").read_bytes()
    blocks = [{"first": 0, "last": 32, "repeat": 2}, {"first": 96, "last": 128}]
    with studio(tmp_path) as app:
        heard = app.get("/api/audio/tracks/kicks/alignment").json()
        app.put("/api/audio/tracks/kicks/cues", json={"cues": [{"t": 48.0, "hot": 2, "name": "Break"}]})
        made = app.post("/api/audio/tracks/kicks/edits", json={"blocks": blocks, "name": "Long / mix"})
        assert made.status_code == 201, made.text
        edit = made.json()
        wave_bytes = app.get(f"/api/audio/tracks/{edit['id']}/wave").content
        again = app.post("/api/audio/tracks/kicks/edits", json={"blocks": blocks[:1], "name": "Long / mix"}).json()
        for wrong in ([], [{"first": 4, "last": 4}], [{"first": 0, "last": 9999}]):
            assert app.post("/api/audio/tracks/kicks/edits", json={"blocks": wrong}).status_code == 422
        away = app.post("/api/audio/tracks/cued/edits", json={"blocks": blocks})
        stream = app.get("/api/audio/tracks/stream/sound")
        exported = ET.parse(app.post("/api/audio/export", json={}).json()["path"]).getroot()
    assert heard["measured"] and heard["offset_s"] == pytest.approx(0.02, abs=0.003)
    assert (edit["title"], edit["artist"], edit["source"], edit["available"]) == ("Long / mix", "The Artist", "edit", True)
    files = sorted(file.name for file in (tmp_path / "music" / "Edits").iterdir())
    assert files == ["Long mix 2.aiff", "Long mix.aiff"] and again["id"] != edit["id"]

    kicks, grid = kick_times(tmp_path / "music" / "Edits" / "Long mix.aiff"), np.array(edit["analysis"]["beats"])
    assert len(kicks) == 96 and np.abs(kicks - grid[:96]).max() < 0.003  # what is heard is where the grid says
    assert edit["analysis"]["numbers"][:96] == [1, 2, 3, 4] * 24
    assert edit["cues"][0]["t"] == pytest.approx(grid[64], abs=0.001)  # the cue moved with its part
    assert len(wave_bytes) == 3 * round(48.005 * 150)
    exported_edit = next(node for node in exported.find("COLLECTION") if node.get("Location").endswith("/Long%20mix.aiff"))
    assert exported_edit.find("TEMPO").get("Bpm") == "120.00"
    assert away.status_code == 409 and "Plug in the drive" in away.json()["detail"]
    assert stream.status_code == 409
    assert (tmp_path / "kicks & co.wav").read_bytes() == original


def test_what_follows_a_track_blends_in_tempo_and_key_and_the_last_play_comes_from_rekordbox(tmp_path, library):
    with studio(tmp_path) as app:
        follows = app.get("/api/audio/tracks/kicks").json()["matches"]
        played = {track["id"]: track["played_at"] for track in app.get("/api/audio").json()["tracks"]}
    assert follows[0]["track"]["id"] == "stream" and follows[0]["tempo_pct"] == 0.0  # 60 BPM is 120 in half time
    assert played["far"] == "2026-12-27T22:10:00" and played["bridge"] is None


def check(gap_ms: float, drift_ms_per_min: float, **more) -> Check:
    samples = [PhaseSample(t=i / 20, phase_ms=gap_ms + drift_ms_per_min * (i / 20 - 5) / 60) for i in range(201)]
    return Check(**{"origin": "a", "target": "b", "samples": samples, **more})


def test_a_reading_measures_and_never_averages_an_offset_that_moves():
    matched, late = read(check(3, 0, beat_offset=0)), read(check(-35, 0, beat_offset=2))
    drifting = read(check(-115, -2962.6, beat_offset=0))
    assert matched.tempo_matched and matched.aligned and matched.offset_ms == 3 and matched.beats_apart == 0
    assert late.tempo_matched and not late.aligned and late.offset_ms == -35 and late.beats_apart == 2
    assert drifting.tempo_pct == -4.94 and drifting.moved_ms == pytest.approx(493.8, abs=0.1)
    assert drifting.offset_ms is drifting.beats_apart is None and not drifting.aligned
    assert read(check(0, 60)).tempo_pct == 0.1 and read(check(0, 0)).beats_apart is None  # bars nobody knows


def test_a_measurement_is_kept_and_one_of_an_earlier_version_is_read_anew(tmp_path, library):
    body = check(-35, 0, by_ear=True, origin="kicks", target="gone").model_dump(mode="json")
    with studio(tmp_path) as app:
        made = app.post("/api/audio/practice", json=body)
        foreign = app.post("/api/audio/practice", json=body, headers={"Origin": "https://elsewhere.example"})
    with sqlite3.connect(tmp_path / "studio" / "audio" / "audio.sqlite3") as kept:
        kept.execute("""update attempts set record = json_set(record, '$.grade', json('{"score": 10}'))""")
    kept.close()
    with studio(tmp_path) as app:
        (again,) = app.get("/api/audio/practice").json()
    assert made.status_code == 201 and foreign.status_code == 403
    assert again == made.json() and again["reading"]["offset_ms"] == -35
    assert (again["playing"], again["incoming"]) == ("Kicks & co", None) and "samples" not in again["check"]


def sign_in(app: TestClient, spotify) -> None:
    """The owner agrees on Spotify's page and comes back."""
    page = urlsplit(app.post("/api/audio/spotify", json={"client_id": CLIENT_ID}).json()["url"])
    query = {key: values[0] for key, values in parse_qs(page.query).items()}
    spotify.challenge = query["code_challenge"]
    app.get("/audio/spotify/callback", params={"state": query["state"], "code": "granted"}, follow_redirects=False)


class FakeSpotify:
    """Spotify's sign-in, Web API and public titles on a loopback port; the code is given for one PKCE challenge only."""

    PLAYLIST = [{"id": SPOTIFY_ID, "name": "Real name"}, {"id": "new", "name": "Never loaded"}] + [
        {"id": f"more{n}", "name": f"More {n}"} for n in range(58)
    ]

    def __init__(self) -> None:
        self.challenge = ""
        self.scope = "playlist-read-private playlist-read-collaborative user-library-read"
        self.asked: list[str] = []
        routes = [Route("/api/token", self._token, methods=["POST"]), Route("/v1/tracks", self._tracks)]
        routes += [Route("/v1/me/playlists", self._playlists), Route("/v1/me/tracks", self._liked)]
        routes += [
            Route("/v1/playlists/party/items", self._items),
            Route("/oembed", self._title),
            Route("/artist", self._artist),
            Route("/v1/search", self._search),
            Route("/video", self._video),
            Route("/deezer/search", self._catalogue),
            Route("/deezer/album/{id}", self._album),
            Route("/v1/me/playlists", self._make, methods=["POST"]),
            Route("/v1/playlists/made/items", self._fill, methods=["POST"]),
            Route("/acr-lookup/json", self._who, methods=["POST"]),
            Route("/similar-artists/json", self._near, methods=["POST"]),
        ]
        self.made: list[dict] = []
        self.busy, self.renews = True, False
        self.server = uvicorn.Server(uvicorn.Config(Starlette(routes=routes), log_level="warning"))
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        self.thread = Thread(target=self.server.run, kwargs={"sockets": [listener]}, daemon=True)
        self.thread.start()
        while not self.server.started:
            self.thread.join(0.01)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)

    async def _token(self, request) -> JSONResponse:
        form = {key: values[0] for key, values in parse_qs((await request.body()).decode()).items()}
        if self.renews and form["grant_type"] == "refresh_token":
            return JSONResponse({"access_token": "access", "expires_in": 3600, "scope": self.scope})
        proof = base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
        if form.get("code") != "granted" or proof != self.challenge or form["client_id"] != CLIENT_ID:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        return JSONResponse({"access_token": "access", "refresh_token": "refresh", "expires_in": 3600, "scope": self.scope})

    async def _tracks(self, request) -> JSONResponse:
        if request.headers["authorization"] != "Bearer access":
            return JSONResponse({}, status_code=401)
        self.asked.append(request.query_params["ids"])
        return JSONResponse({"tracks": [{"name": "Real name", "artists": [{"name": "One"}, {"name": "Two"}]}]})

    async def _playlists(self, request) -> JSONResponse:
        party = {"id": "party", "name": "Party", "items": {"total": len(self.PLAYLIST)}}
        return JSONResponse({"items": [party, None], "next": None})

    async def _liked(self, request) -> JSONResponse:
        return JSONResponse({"items": [], "next": None, "total": 7})

    async def _items(self, request) -> JSONResponse:
        first, last = (
            int(request.query_params["offset"]),
            int(request.query_params["offset"]) + int(request.query_params["limit"]),
        )
        whole = {"type": "track", "duration_ms": 200_000, "artists": [{"name": "One"}, {"name": "Two"}]}
        items = [{"item": {**whole, **track}} for track in self.PLAYLIST[first:last]]
        gone = {"item": None}  # a track Spotify took down
        return JSONResponse({"items": [*items, gone], "next": "more" if last < len(self.PLAYLIST) else None})

    async def _search(self, request) -> JSONResponse:
        """Ten songs by any artist; the first is one the owner has, the second a live version."""
        words = request.query_params["q"]
        self.asked.append(words)
        if words.startswith("track:"):
            track = {"id": "f" * 22, "name": "Kicks & Co", "duration_ms": 128_000, "artists": [{"name": "The Artist"}]}
            return JSONResponse({"tracks": {"items": [track] if "Kicks" in words else []}})
        artist = words.split('"')[1] if '"' in words else "Friend"
        if words.casefold().startswith("artist:atl"):
            artist = "Atlas"
        names = ["Real name (Extended Mix)", "Hit (Live)", *(f"Song {n}" for n in range(8))]
        ids = [f"{artist[:2]}{n:020d}" for n in range(10)]
        by = [{"name": artist}]
        found = [{"id": k, "name": n, "duration_ms": 200_000, "artists": by} for k, n in zip(ids, names, strict=True)]
        if artist == "Friend":
            for track in found[4:]:
                track["artists"] = [*by, {"name": "Two"}]
        return JSONResponse({"tracks": {"items": [*found, None]}})

    async def _video(self, request) -> JSONResponse:
        """YouTube: one video of an artist's own channel, one of a label's, the others gone."""
        key = request.query_params["url"][-11:]
        found = {"abcdefghijk": ("Donna", "Wrong Assessment - Topic"), "label-video": ("Kr!z - Nautilus", "Some label")}
        if key not in found:
            return JSONResponse({}, status_code=404)
        return JSONResponse({"title": found[key][0], "author_name": found[key][1]})

    async def _catalogue(self, request) -> JSONResponse:
        """Deezer: too busy at first, then every song it has, whatever was asked."""
        if self.busy:
            self.busy = False
            return JSONResponse({"error": {"code": 4}})
        songs = [("Dance Machine (Extended)", "Adam Sellouk", 191, 1), ("Dance Machine", "Somebody Else", 191, 1)]
        songs += [
            ("Modularity", "Cignol", 455, 1),
            ("Transcendence", "Sylosis", 269, 2),
            ("Ten", "One", 60, 1),
            ("Ten", "Two", 60, 1),
        ]
        data = [{"title": t, "artist": {"name": a}, "duration": s, "album": {"id": album}} for t, a, s, album in songs]
        return JSONResponse({"data": data})

    async def _album(self, request) -> JSONResponse:
        return JSONResponse({"genre_id": {"1": 106, "2": 464}[request.path_params["id"]]})

    async def _make(self, request) -> JSONResponse:
        self.made.append(await request.json())
        return JSONResponse({"id": "made"}, status_code=201)

    async def _fill(self, request) -> JSONResponse:
        self.made.append(await request.json())
        return JSONResponse({"snapshot_id": "1"}, status_code=201)

    async def _who(self, request) -> JSONResponse:
        """ListenBrainz: it knows the Spotify song and its two artists."""
        songs = await request.json()
        if songs and songs[0]["artist_credit_name"] == "Offline":
            return JSONResponse({}, 503)
        if songs and songs[0]["artist_credit_name"] == "Atlas":
            return JSONResponse([{"index": 0, "artist_mbids": ["atlas"]}])
        known = [index for index, song in enumerate(songs) if song["recording_name"] == "Real name"]
        return JSONResponse([{"index": index, "artist_mbids": ["one", "two"]} for index in known])

    async def _near(self, request) -> JSONResponse:
        ((asked,),) = [question["artist_mbids"] for question in await request.json()]
        near = {"one": [("friend", "Friend", 90), ("star", "Star", 100)], "two": [("artist", "The Artist", 50)]}
        near.update(atlas=[("orbit", "Orbit", 60)], orbit=[("ember", "Ember", 90)])
        near["artist"] = [("star", "Star", 10_000), ("friend", "Friend", 80)]
        rows = [{"artist_mbid": key, "name": name, "score": score} for key, name, score in near.get(asked, [])]
        return JSONResponse([{**row, "reference_mbid": asked} for row in rows])

    async def _artist(self, request) -> JSONResponse:
        """MusicBrainz: too busy the first time."""
        if self.busy:
            self.busy = False
            return JSONResponse({}, 503)
        assert (
            request.query_params["query"] == 'artist:"Ran-D" OR artist:"Nobody"'
            and "TheBundle" in request.headers["user-agent"]
        )
        tags = [{"name": "hardstyle", "count": 1}, {"name": "wrong", "count": 0}]
        return JSONResponse(
            {"artists": [{"name": "Ran\u2010D", "tags": tags}, {"name": "Randy", "tags": [{"name": "rock", "count": 9}]}]}
        )

    async def _title(self, request) -> JSONResponse:
        assert request.query_params["url"] == f"spotify:track:{SPOTIFY_ID}" and "authorization" not in request.headers
        return JSONResponse({"title": "Public title"})


@pytest.fixture
def spotify():
    fake = FakeSpotify()
    yield fake
    fake.stop()


def test_spotify_tracks_have_their_public_titles_without_an_account(tmp_path, library, spotify):
    with studio(tmp_path, spotify_titles_url=f"{spotify.url}/oembed") as app:
        app.get("/api/audio")  # the names are asked for after the answer
        (stream,) = [track for track in app.get("/api/audio").json()["tracks"] if track["id"] == "stream"]
    assert (stream["title"], stream["artist"], stream["bpm"]) == ("Public title", None, 60)


def test_spotify_signs_in_with_pkce_gives_names_and_playlists_and_is_forgotten_on_request(tmp_path, library, spotify):
    urls = {"spotify_api_url": f"{spotify.url}/v1", "spotify_accounts_url": spotify.url}
    account = tmp_path / "studio" / "audio" / "spotify.json"
    with studio(tmp_path, **urls) as app:
        assert app.post("/api/audio/spotify", json={"client_id": "not an id"}).status_code == 422
        sign_in = urlsplit(app.post("/api/audio/spotify", json={"client_id": CLIENT_ID}).json()["url"])
        query = {key: values[0] for key, values in parse_qs(sign_in.query).items()}
        spotify.challenge = query["code_challenge"]
        assert query["redirect_uri"] == "http://127.0.0.1:8100/audio/spotify/callback" and "client_secret" not in query
        reads = {"playlist-read-private", "playlist-read-collaborative", "user-library-read"}
        assert set(query["scope"].split()) == reads | {"playlist-modify-private"}

        app.get("/audio/spotify/callback", params={"state": "forged", "code": "granted"}, follow_redirects=False)
        refused = app.get("/api/audio").json()["spotify"]
        back = app.get("/audio/spotify/callback", params={"state": query["state"], "code": "granted"}, follow_redirects=False)
        named = app.get("/api/audio/tracks/stream").json()
        playlists = app.get("/api/audio").json()["spotify"]["playlists"]
        party = app.get("/api/audio/spotify/playlists/party").json()
        foreign = app.get("/api/audio/spotify/playlists/someone-elses")
    assert not refused["connected"] and "expired" in refused["problem"]
    assert back.status_code == 303 and back.headers["location"] == "/audio"
    assert (named["title"], named["artist"]) == ("Real name", "One, Two") and spotify.asked == [SPOTIFY_ID]
    assert [(playlist["name"], playlist["total"]) for playlist in playlists] == [("Liked Songs", 7), ("Party", 60)]
    assert len(party) == 60 and foreign.status_code == 409
    assert (party[0]["id"], party[0]["bpm"], party[0]["camelot"]) == ("stream", 60, "8A")  # rekordbox knows this one
    assert (party[1]["id"], party[1]["title"], party[1]["bpm"]) == ("", "Never loaded", None)
    assert stat.S_IMODE(account.stat().st_mode) == 0o600
    with studio(tmp_path, **urls) as app:
        assert app.get("/api/audio/tracks/stream").json()["title"] == "Real name"
        app.delete("/api/audio/spotify")
        assert app.get("/api/audio/tracks/stream").json()["title"] is None
    assert not account.exists()


def test_a_sign_in_from_before_playlists_keeps_the_names_and_asks_to_allow_them(tmp_path, library, spotify):
    urls = {"spotify_api_url": f"{spotify.url}/v1", "spotify_accounts_url": spotify.url}
    allowed, spotify.scope = spotify.scope, ""
    with studio(tmp_path, **urls) as app:
        sign_in(app, spotify)
        before = app.get("/api/audio").json()["spotify"]
        spotify.scope = allowed
        sign_in(app, spotify)
        after = app.get("/api/audio").json()["spotify"]
    assert (before["connected"], before["reads_playlists"], before["playlists"], before["problem"]) == (True, False, [], None)
    assert after["reads_playlists"] and [playlist["name"] for playlist in after["playlists"]] == ["Liked Songs", "Party"]


@needs_ffmpeg
def test_a_song_rekordbox_has_not_analysed_gets_its_beat_from_studio(tmp_path):
    make_library(tmp_path, unanalysed=True)
    with studio(tmp_path) as app:
        first = app.get("/api/audio").json()
        song = app.get("/api/audio/tracks/new").json()  # a deck loads it: heard now, whatever waits before it
        sound = app.get("/api/audio/tracks/new/sound")
        drawn = app.get("/api/audio/tracks/new/wave").content
        after = app.get("/api/audio").json()
        app.put("/api/audio/tracks/new/cues", json={"cues": [{"t": 16.0, "hot": 0}]})
        exported = ET.parse(app.post("/api/audio/export", json={}).json()["path"]).getroot()
    assert first["listening"] == 1 and after["listening"] == 0
    assert (song["bpm"], song["estimated"], song["available"], sound.status_code) == (BPM, True, True, 200)
    beats = np.array(song["analysis"]["beats"])
    kicks = np.arange(1, 250) * 60 / BPM + 0.13
    assert np.abs(beats[None] - kicks[:, None]).min(axis=1).max() < 0.015  # on the kicks, all the way through
    assert len(drawn) == 3 * 150 * round((BEATS * 60 / BPM + 1) * 2) // 2
    track = exported.find(".//TRACK[@Name='New']")
    assert track.find("TEMPO") is None and track.get("AverageBpm") is None  # rekordbox makes its own grid
    with studio(tmp_path) as app:  # kept across a restart
        assert app.get("/api/audio").json()["listening"] == 0


# The style tree


def test_a_style_is_known_however_it_is_written_and_only_counts_at_its_tempo():
    maddix = {"edm": 1, "big room house": 1, "hard techno": 1, "techno": 1}
    assert [styles.named(name) for name in ("Drum n Bass", "drum-and-bass", "Psy-Trance", "polka")] == [
        "drum-bass",
        "drum-bass",
        "psytrance",
        None,
    ]
    assert styles.by_artists([maddix], 155).styles[0][0] == "hard-techno"
    assert styles.by_artists([maddix], 128).styles[0][0] == "big-room"
    assert styles.by_artists([{"house": 1}], 166) is None  # nobody plays house that fast


def test_a_namesake_does_not_decide_the_style():
    kronos = [{"death metal": 3}, {"hardstyle": 1}, {}]
    assert styles.namesake(kronos) == {"hardstyle": 1}
    assert styles.by_artists([{"rock": 9, "new wave": 2}], 117).styles == [("rock", 1.0)]
    assert styles.by_artists([{}, {"rock": 5}], 122) is None  # only the second artist is known, and perhaps another one


def test_the_sound_of_a_file_gives_its_styles_as_shares():
    heard = {"Electronic/Dub Techno": 0.6, "Electronic/Techno": 0.3, "Funk / Soul/Disco": 0.3, "Pop/K-pop": 0.01}
    place = styles.by_discogs(heard, "sound")
    assert place.styles == [("dub-techno", 0.5), ("techno", 0.25), ("soul-funk", 0.25)]


def test_a_file_is_named_only_by_what_proves_it(spotify, monkeypatch):
    monkeypatch.setattr(names, "PAUSE_S", 0)
    files = {
        "Donna [abcdefghijk]": 368,
        "Kr!z - Nautilus [TOKEN112] [label-video]": 323,
        "Dance Machine Adam Sellouk": 191,
        "Dance Machine Adam Sellouk NA": 300,  # another length: another song
        "Sciahri \u2014 Moonwake [MR048] NA": 319,
        "Modularity": 455,
        "Transcendence": 269,  # as long as a metal song of that name
        "Ten": 60,  # two artists have one
    }
    tracks = [Track(id=name, title=name, path=Path(f"/x/{name}.m4a"), duration_s=length) for name, length in files.items()]

    async def look_up() -> dict:
        return {found.id: found async for found in names.find(tracks, spotify.url + "/video", spotify.url + "/deezer")}

    found = {key: (name.title, name.artist, name.basis) for key, name in asyncio.run(look_up()).items()}
    assert list(map(found.get, files)) == [
        ("Donna", "Wrong Assessment", "youtube"),
        ("Nautilus", "Kr!z", "file"),
        ("Dance Machine (Extended)", "Adam Sellouk", "catalogue"),
        ("", "", "none"),
        ("Moonwake", "Sciahri", "file"),
        ("Modularity", "Cignol", "length"),
        ("", "", "none"),
        ("", "", "none"),
    ]


def test_the_owners_folder_gives_the_family_and_the_others_the_kind():
    folders = ("Techno - Melodic", "Dancing House", "Techno - Steel Factory", "Indus Berlin Steel", "Heavy", "Fresh_4")
    assert [styles.by_folder(name) for name in folders] == [
        "melodic-techno",
        "house",
        "techno",
        "industrial-techno",
        None,
        None,
    ]
    said = styles.by_discogs({"Electronic/Techno": 3, "Electronic/Tech House": 1}, "release")
    assert styles.inside(said, "house").styles == [("tech-house", 1.0)] and styles.inside(said, "trance") is None


RELEASES = """<releases><release id="1" status="Accepted"><artists><artist><id>1</id><name>Boston 168</name></artist></artists>
<title>Oblivion</title><labels><label name="Odd Even" catno="ODDEVEN004" id="9"/></labels><extraartists><artist>
<name>Kicks Master</name></artist></extraartists><genres><genre>Electronic</genre></genres><styles><style>Acid</style>
<style>Techno</style></styles><tracklist><track><position>A</position><title>Oblivion (Original Mix)</title></track>
<track><position>B</position><title>Red &amp; Blue (Somebody Remix)</title></track></tracklist></release>
<release id="2" status="Accepted"><artists><artist><id>194</id><name>Various</name></artist></artists><title>Sampler</title>
<genres><genre>Rock</genre></genres><styles><style>Punk</style></styles><tracklist><track><title>Oblivion</title><artists>
<artist><id>7</id><name>Nobody (2)</name></artist></artists></track></tracklist></release></releases>"""


def test_discogs_files_a_song_by_its_releases_and_never_a_remix_by_the_original():
    songs = {
        "same": ("Oblivion", "Boston 168, Guest"),
        "original": ("Red & Blue", "Boston 168"),
        "remix": ("Red & Blue (Somebody Remix)", "Boston 168"),
        "other": ("Oblivion", "Nobody"),
    }
    packed = zlib.compress(RELEASES.encode(), wbits=31)
    search = discogs.Search(songs)
    chunks = discogs.whole_releases(packed[at : at + 50] for at in range(0, len(packed), 50))
    found = {filed.id: filed for filed in search.filed(search.read(discogs.releases(chunk.decode())) for chunk in chunks)}
    acid = {"Electronic/Acid": 1, "Electronic/Techno": 1}
    assert found["same"].styles == found["remix"].styles == found["original"].artist == acid
    assert found["original"].styles == {} and found["other"].styles == {"Rock/Punk": 1} and found["other"].artist == {}


def test_what_discogs_says_places_a_song_until_it_gets_another_name(tmp_path, library):
    kicks = {"id": "kicks", "song": ["Kicks & co", "The Artist"], "styles": {"Electronic/House": 2}, "artist": {}}
    renamed = {"id": "cued", "song": ["Cued", "Another name"], "styles": {"Electronic/House": 2}, "artist": {}}
    with studio(tmp_path) as app:
        assert app.put("/api/audio/filed", json=[kicks, renamed]).status_code == 204
        assert app.put("/api/audio/filed", json=[kicks], headers={"Origin": "http://evil"}).status_code == 403
        places = app.get("/api/audio/styles").json()["places"]
    assert places == {"kicks": {"styles": [["house", 1.0]], "basis": "release"}}


def test_a_song_nothing_is_known_about_gets_a_guess_from_its_tempo():
    placed = [Track(id=str(n), title="x", bpm=150 + n / 10, duration_s=200) for n in range(5)]
    places = {track.id: styles.Place(styles=[("hard-techno", 1.0)], basis="release") for track in placed}
    lost = [Track(id=name, title=name, bpm=tempo, duration_s=200) for name, tempo in (("near", 151), ("far", 100))]
    found = placing.guess(lost, placed, places)
    assert {key: (place.styles, place.basis) for key, place in found.items()} == {"near": ([("hard-techno", 1.0)], "guess")}


@needs_ffmpeg
def test_the_tree_grows_when_asked_from_sound_and_artists_and_the_owner_has_the_last_word(tmp_path, library, monkeypatch):
    asked = []

    async def genres(names, url):
        asked.extend(names)
        yield {name: {"house": 2} for name in names}

    class Listener:
        def __init__(self, folder):
            pass

        def hear(self, sound):
            assert abs(len(sound) / listen.RATE - 129) < 2
            return {"Electronic/Minimal Techno": 0.8, "Electronic/Techno": 0.4}

    monkeypatch.setattr(placing.listen, "Listener", Listener)
    monkeypatch.setattr(placing.artists, "genres", genres)

    def grown(app) -> dict:
        while (tree := app.get("/api/audio/styles").json())["growing"]:
            time.sleep(0.05)
        return tree

    (tmp_path / "studio" / "audio").mkdir(parents=True)
    account = {"names": {SPOTIFY_ID: ["Real name", "One, Two"]}}
    (tmp_path / "studio" / "audio" / "spotify.json").write_text(json.dumps(account))
    with studio(tmp_path) as app:
        before = app.get("/api/audio/styles").json()
        app.post("/api/audio/styles")
        after = grown(app)
        chosen = app.put("/api/audio/tracks/kicks/style", json={"style": "schranz"}).json()
        unknown = app.put("/api/audio/tracks/kicks/style", json={"style": "polka"})
    assert (before["places"], before["grown"], before["growing"], before["waiting"]["files"]) == ({}, False, False, 1)
    assert after["places"]["kicks"]["styles"][0][0] == "minimal-techno" and after["places"]["kicks"]["basis"] == "sound"
    assert after["places"]["stream"] == {"styles": [["house", 1.0]], "basis": "artists"}
    assert after["away"] == {"DJ": 4} and asked == ["One", "Two"]
    assert chosen["places"]["kicks"] == {"styles": [["schranz", 1.0]], "basis": "owner"} and unknown.status_code == 422
    with studio(tmp_path) as app:  # kept across a restart, and nothing is asked twice
        assert grown(app)["places"] == chosen["places"] and len(asked) == 2
        back = app.put("/api/audio/tracks/kicks/style", json={"style": None}).json()
        app.delete("/api/audio/spotify")
        assert "stream" not in app.get("/api/audio/styles").json()["places"]
    assert back["places"]["kicks"]["basis"] == "sound"


def test_artists_are_looked_up_together_and_a_busy_encyclopedia_is_asked_again(spotify):
    async def look_up() -> dict:
        return {
            name: given
            async for found in artists.genres(["Ran-D", "Nobody"], spotify.url + "/artist", 0)
            for name, given in found.items()
        }

    assert asyncio.run(look_up()) == {"Ran-D": {"hardstyle": 1}, "Nobody": {}}


def test_only_the_audio_pages_may_show_spotifys_player(tmp_path, library):
    with studio(tmp_path) as app:
        policies = [app.get(path).headers["content-security-policy"] for path in ("/audio", "/audio/styles", "/devices")]
    assert ["frame-src 'self' https://open.spotify.com;" in policy for policy in policies] == [True, True, False]
    assert all("script-src 'self' 'report-sample'" in policy for policy in policies)


# The radio


def learned(app: TestClient) -> dict:
    app.post("/api/audio/radio")
    while (found := app.get("/api/audio/radio").json())["learning"]:
        time.sleep(0.02)
    return found


@pytest.fixture
def radio(tmp_path, library, spotify):
    """Studio with a Spotify account that may read and make playlists."""
    file = tmp_path / "studio" / "audio" / "spotify.json"
    file.parent.mkdir(parents=True)
    spotify.scope += " playlist-modify-private"
    names = {SPOTIFY_ID: ["Real name", "One, Two"]}
    file.write_text(json.dumps({"client_id": CLIENT_ID, "refresh_token": "refresh", "scope": spotify.scope, "names": names}))
    spotify.renews = True
    urls = {"spotify_api_url": f"{spotify.url}/v1", "spotify_accounts_url": spotify.url, "listenbrainz_url": spotify.url}
    return lambda: studio(tmp_path, **urls)


def test_the_map_ties_artists_people_play_together_and_is_drawn_only_when_asked(radio):
    with radio() as app:
        before = app.get("/api/audio/radio").json()
        found = learned(app)
    assert (before["started"], before["artists"]) == (False, [])
    artists = {artist["id"]: artist for artist in found["artists"]}
    # "Two" made a song with "One" and is played next to The Artist, whom only that list identifies.
    assert artists["one"]["songs"] == ["stream"] and artists["artist"]["songs"] == ["kicks"]
    assert artists["friend"] == {"id": "friend", "name": "Friend", "songs": []}
    with radio() as app:  # kept across a restart
        assert app.get("/api/audio/radio").json()["artists"] == found["artists"]


def test_a_superstar_everybody_plays_is_not_close(library):
    company = {
        "a": Company(id="a", near=[Neighbour(id="star", name="Star", score=100), Neighbour(id="b", name="B", score=60)]),
        "z": Company(id="z", near=[Neighbour(id="star", name="Star", score=9000)]),
    }
    tracks = [Track(id=name, title=name, artist=name.upper(), duration_s=200) for name in ("a", "b", "z")]
    identities = {name: Identity(id=name, song=(name, name.upper()), artists=[name]) for name in ("a", "b", "z")}
    close = Map(tracks, identities, company).close_to(["a"])
    assert close["b"] > 3 * close["star"]


def test_a_radio_mixes_own_and_new_songs_and_becomes_a_spotify_playlist(radio, spotify):
    with radio() as app:
        learned(app)
        ask = {"artists": ["artist"], "count": 10, "first": "kicks"}
        mix = app.post("/api/audio/radio/mix", json={**ask, "new": 0.8}).json()
        own = app.post("/api/audio/radio/mix", json={**ask, "new": 0}).json()
        tracks = [song["spotify_id"] for song in mix["songs"]]
        made = app.post("/api/audio/radio/playlist", json={"name": "Night", "tracks": tracks})
        forged = app.post("/api/audio/radio/playlist", json={"name": "Night", "tracks": ["../me"]})
        cross = app.post("/api/audio/radio/playlist", json={"name": "x", "tracks": tracks}, headers={"Origin": "http://evil"})
        listed = app.get("/api/audio").json()["spotify"]["playlists"]
    lead, *rest = mix["songs"]
    assert (lead["track"], lead["spotify_id"], lead["new"]) == ("kicks", "f" * 22, False)  # a file, found on Spotify
    assert len(mix["songs"]) == 10 and len(set(tracks)) == 10 and sum(song["new"] for song in rest) >= 8
    assert not any("Live" in song["title"] for song in rest)
    assert ("Real name (Extended Mix)", "One") not in {(song["title"], song["artist"]) for song in rest}
    assert {song["track"] for song in own["songs"]} == {"kicks", "stream"}
    assert made.status_code == 201 and made.json() == {"url": "https://open.spotify.com/playlist/made"}
    assert spotify.made[0]["name"] == "Night" and spotify.made[0]["public"] is False
    assert spotify.made[1] == {"uris": [f"spotify:track:{track}" for track in tracks]}
    assert (forged.status_code, cross.status_code, len(spotify.made)) == (422, 403, 2)
    assert "Night" in {playlist["name"] for playlist in listed}


def test_deep_discovery_excludes_library_credits_even_on_new_collaborations(radio, spotify):
    with radio() as app:
        learned(app)
        ask = {"artists": ["one"], "new": 1, "count": 10}
        deep = app.post("/api/audio/radio/mix", json={**ask, "new_artists": 1}).json()
        assert {song["artist"] for song in deep["songs"]} == {"Friend", "Star"}
        assert all(song["new_artist"] and song["new"] for song in deep["songs"])
        assert 'artist:"Two"' not in spotify.asked  # a second credit in the library
        known = app.post("/api/audio/radio/mix", json={**ask, "new_artists": 0}).json()
        assert {song["artist"] for song in known["songs"]} == {"One", "Two", "The Artist"}
        assert all(not song["new_artist"] and song["new"] for song in known["songs"])
        blend = app.post("/api/audio/radio/mix", json={**ask, "new_artists": 0.4}).json()
        assert sum(song["new_artist"] for song in blend["songs"]) == 4
        assert app.post("/api/audio/radio/mix", json={**ask, "new_artists": 1.5}).status_code == 422


def test_expand_artist_outside_the_library_and_follow_their_neighbours(radio, spotify):
    with radio() as app:
        route = "/api/audio/radio/expand"
        start = app.post(route, json={"name": "Atlas"})
        assert start.status_code == 200
        assert start.json()["artist"] == {"id": "atlas", "name": "Atlas"}
        assert start.json()["neighbours"] == [{"id": "orbit", "name": "Orbit"}]
        branch = app.post(route, json={"artist": "orbit"}).json()
        assert branch["neighbours"] == [{"id": "ember", "name": "Ember"}]
        assert app.get("/api/audio/radio").json()["started"] is False
        ask = {"artists": ["orbit"], "new": 1, "new_artists": 1, "count": 5}
        mix = app.post("/api/audio/radio/mix", json=ask).json()
        assert {song["artist"] for song in mix["songs"]} == {"Orbit", "Ember"}
        assert app.post(route, json={"artist": "not-on-map"}).status_code == 409
        assert app.post(route, json={"name": "Atlas"}, headers={"Origin": "https://bad.example"}).status_code == 403
        assert app.post(route, json={"name": "  "}).status_code == 422
        assert app.post(route, json={"name": "Atlas", "artist": "one"}).status_code == 422
        assert app.post(route, json={"name": "Not Filed"}).json()["artist"]["name"] == "Not Filed"


def test_artist_lookup_keeps_spotify_tracks_when_the_neighbour_service_is_down(radio):
    with radio() as app:
        result = app.post("/api/audio/radio/expand", json={"name": "Offline"})
        assert result.status_code == 200
        branch = result.json()
        assert "ListenBrainz" in branch["problem"]
        ask = {"artists": [branch["artist"]["id"]], "new": 1, "new_artists": 1, "count": 5}
        assert {song["artist"] for song in app.post("/api/audio/radio/mix", json=ask).json()["songs"]} == {"Offline"}


def test_without_spotifys_permission_no_playlist_is_made_and_the_sign_in_returns_to_the_radio(radio, spotify, tmp_path):
    file = tmp_path / "studio" / "audio" / "spotify.json"
    file.write_text(json.dumps({**json.loads(file.read_text()), "scope": "user-library-read"}))
    with radio() as app:
        refused = app.post("/api/audio/radio/playlist", json={"name": "Night", "tracks": [SPOTIFY_ID]})
        sign_in = app.post("/api/audio/spotify", json={"page": "/audio/radio"}).json()["url"]
        state = parse_qs(urlsplit(sign_in).query)["state"][0]
        back = app.get("/audio/spotify/callback", params={"state": state}, follow_redirects=False)
        elsewhere = app.post("/api/audio/spotify", json={"page": "https://evil"})
    assert refused.status_code == 409 and "Allow it" in refused.json()["detail"] and not spotify.made
    assert back.headers["location"] == "/audio/radio" and elsewhere.status_code == 422


# Similar songs


def test_a_cluster_brings_close_songs_of_the_library_and_new_ones_with_the_reason(radio, spotify):
    with radio() as app:
        ask = {"songs": [{"track": "stream"}], "count": 6}
        found = app.post("/api/audio/similar", json={**ask, "new": 0.5}).json()
        own = app.post("/api/audio/similar", json={**ask, "new": 0}).json()
        unknown = app.post("/api/audio/similar", json={"songs": [{"track": "nobody"}]})
        cross = app.post("/api/audio/similar", json=ask, headers={"Origin": "http://evil"})
        started = app.get("/api/audio/radio").json()["started"]
        elsewhere = app.get("/api/audio/search", params={"words": "a hit"}).json()
    new = [song for song in found["songs"] if song["track"] is None]
    assert found["picked"][0]["track"] == "stream" and found["problem"] is None and len(new) == 3
    assert "Real name (Extended Mix)" not in {song["title"] for song in new if song["artist"] in ("One", "Two")}
    assert any(song["note"] == "Like Real name: same artist" for song in new)
    assert own["songs"] and all(song["track"] and song["note"].startswith("Like Real name: ") for song in own["songs"])
    assert (unknown.status_code, cross.status_code, started) == (404, 403, False)  # the rest of the library is not looked up
    assert elsewhere[0]["artist"] == "Friend" and len(elsewhere[0]["spotify_id"]) == 22


def test_similar_means_style_and_tempo_and_a_shared_artist():
    def song(name: str, style: str, tempo: float) -> tuple:
        place = styles.Place(styles=[(style, 1.0)], basis="release")
        return Track(id=name, title=name, bpm=tempo, duration_s=200), similar.profile(place)

    one = song("one", "techno", 135)
    same, sibling, slow, other = (
        similar.alike(one, song(style, style, tempo), 0)
        for style, tempo in (("techno", 136), ("minimal-techno", 135), ("techno", 120), ("rock", 135))
    )
    assert same > sibling > other and same > slow > other
    assert similar.alike(one, song("mate", "rock", 135), 1) > other


def test_people_nobody_knows_are_replaced_by_those_of_the_most_similar_songs():
    tracks = [Track(id=name, title=name, artist=name.upper(), duration_s=200) for name in ("lost", "a")]
    company = {"a": Company(id="a", near=[Neighbour(id="b", name="B", score=60)])}
    known = Map(tracks, {"a": Identity(id="a", song=("a", "A"), artists=["a"])}, company)
    close = similar.circle(known, ["name:lost"], {}, ["a"]).close
    assert close["name:lost"] == 1 and close["a"] == similar.STAND_IN and 0 < close["b"] <= similar.STAND_IN


def test_a_playlist_goes_to_spotify_whole_and_to_rekordbox_with_its_notes(radio, spotify):
    new = {"spotify_id": "n" * 22, "title": "New one", "artist": "Friend", "note": "Like Real name: same artist"}
    songs = [{"track": "stream"}, {"track": "kicks", "note": "Like Real name: also House"}, new]
    with radio() as app:
        made = app.post(
            "/api/audio/crates", json={"name": "Night & day", "about": "Songs like it", "songs": songs, "file": "Friday"}
        ).json()
        cross = app.post("/api/audio/crates", json={"name": "x", "songs": songs}, headers={"Origin": "http://evil"})
        listed = {one["id"]: one["files"] for one in app.get("/api/audio/export").json()}
        app.post("/api/audio/export", json={"file": "Another"})  # leaves the first file as it is
    assert (made["spotify"]["songs"], made["spotify"]["missing"], made["rekordbox"]["tracks"]) == (3, 0, 1)
    assert made["rekordbox"]["path"].endswith("/Friday.xml") and listed["studio:Night & day"] == 1
    assert spotify.made[1]["uris"] == [f"spotify:track:{track}" for track in (SPOTIFY_ID, "f" * 22, "n" * 22)]
    assert made["problem"] is None and cross.status_code == 403
    root = ET.parse(made["rekordbox"]["path"]).getroot()
    assert xml_playlists(root) == {"Night & day": ["Kicks & co"]}  # rekordbox takes no notes for Spotify's songs
    assert root.find(".//TRACK[@Name='Kicks & co']").get("Comments").startswith("Like Real name: also House")


# Covers


def test_a_cover_comes_from_rekordbox_in_two_sizes(tmp_path, library):
    art = library / "share" / "Artwork" / "kicks"
    with studio(tmp_path) as app:
        before = {track["id"]: track["cover"] for track in app.get("/api/audio").json()["tracks"]}
        art.mkdir(parents=True)
        (art / "artwork.jpg").write_bytes(b"large")
        only_large = app.get("/api/audio/tracks/kicks/cover").content
        (art / "artwork_m.jpg").write_bytes(b"small")
        address = next(track["cover"] for track in app.get("/api/audio").json()["tracks"] if track["id"] == "kicks")
        sizes = [app.get(address, params={"large": large}).content for large in (False, True)]
        missing = app.get("/api/audio/tracks/cued/cover").status_code
    assert before["kicks"] is None and before["stream"] == f"/api/audio/covers/{SPOTIFY_ID}"
    assert (only_large, sizes, missing) == (b"large", [b"small", b"large"], 404)


@pytest.mark.parametrize(
    ("address", "status"),
    [
        ("https://image-cdn-fa.spotifycdn.com/image/a", 307),
        ("https://spotifycdn.com.evil.example/a", 404),
        ("http://i.scdn.co/a", 404),
        ("", 404),
    ],
)
def test_a_spotify_cover_is_only_ever_shown_from_spotify(tmp_path, library, monkeypatch, address, status):
    async def answer(self, url, **asked) -> httpx.Response:
        return httpx.Response(200, json={"thumbnail_url": address}, request=httpx.Request("GET", url))

    with studio(tmp_path) as app:
        monkeypatch.setattr(httpx.AsyncClient, "get", answer)
        found = app.get(f"/api/audio/covers/{SPOTIFY_ID}", follow_redirects=False)
        wrong = app.get("/api/audio/covers/nope").status_code
    assert (found.status_code, wrong) == (status, 422)
    assert found.headers.get("location") == (address if status == 307 else None)


# From YouTube

VIDEO = "aqz-KE-bpKQ"


@pytest.fixture
def youtube(monkeypatch):
    """yt-dlp at YouTube's end: a short video with sound. Ids starting with "bot" are refused; "slow" ones wait."""
    asked = []

    def fetch(url, folder, *, sound_only, check, report):
        from yt_dlp.utils import DownloadError

        key = url[-11:]
        asked.append((key, sound_only))
        if key.startswith("bot"):
            raise DownloadError(f"ERROR: [youtube] {key}: Sign in to confirm you're not a bot. Use --cookies")
        info = {"id": key, "title": "Somebody - A song (Official Video)", "channel": "A label", "duration": 40, "tbr": 900}
        info |= {"live": {"is_live": True}, "long": {"duration": 10**5}, "huge": {"filesize": 10**15}}.get(key[:4], {})
        check({**info, "height": 1080})
        while key.startswith("slow"):
            report({"downloaded_bytes": 1, "total_bytes": 4})
            time.sleep(0.01)
        make = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=320x180:d=40:r=5", "-f", "lavfi"]
        make += ["-i", "sine=f=440:r=44100:d=40", "-c:v", "mpeg4", "-c:a", "aac", "-y", str(folder / "media.mp4")]
        subprocess.run(make, check=True)
        subprocess.run([*make[:7], "-frames:v", "1", "-y", str(folder / "media.jpg")], check=True)
        return {**info, "height": 1080}, folder / "media.mp4"

    monkeypatch.setattr("bundle.youtube.ytdlp.fetch", fetch)
    return asked


def ended(app, count: int = 1) -> dict[str, dict]:
    for _ in range(300):
        found = {one["id"]: one for one in app.get("/api/audio/downloads").json()["downloads"]}
        if len(found) >= count and all(one["state"] in ("done", "failed") for one in found.values()):
            return found
        time.sleep(0.1)
    raise AssertionError(found)


def tags(file: Path) -> dict:
    show = ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(file)]
    return json.loads(subprocess.run(show, check=True, capture_output=True).stdout)


@needs_ffmpeg
def test_a_youtube_video_becomes_named_files_and_a_song_of_the_library(tmp_path, library, youtube):
    link = f"look: https://www.youtube.com/watch?v={VIDEO}&t=3 and https://youtu.be/{VIDEO}?si=x"
    with studio(tmp_path) as app:
        assert app.post("/api/audio/downloads", json={"links": link, "video": False}).status_code == 202
        first = ended(app)[VIDEO]
        app.post("/api/audio/downloads", json={"links": link})  # now the video too
        time.sleep(0.05)
        both = ended(app)[VIDEO]
        app.post("/api/audio/downloads", json={"links": link})  # here already
        song = next(track for track in app.get("/api/audio").json()["tracks"] if track["id"] == f"youtube-{VIDEO}")
        sound = app.get(f"/api/audio/tracks/youtube-{VIDEO}/sound").status_code
        art = app.get(song["cover"]).status_code
        listed = {one["id"]: one["files"] for one in app.get("/api/audio/export").json()}
    folder = tmp_path / "music" / "YouTube"
    assert first["files"] == ["Somebody - A song.mp3"] and youtube == [(VIDEO, True), (VIDEO, False)]
    assert sorted(file.name for file in folder.iterdir()) == ["Somebody - A song.mp3", "Somebody - A song.mp4"]
    assert len(both["files"]) == 2 and both["height"] == 1080
    assert (song["title"], song["artist"], song["available"], sound, art) == ("A song", "Somebody", True, 200, 200)
    assert listed["youtube"] == 1 and not list((tmp_path / "studio" / "audio" / "youtube").glob("*/"))
    for file in folder.iterdir():
        known = tags(file)
        assert known["format"]["tags"]["title"] == "A song" and known["format"]["tags"]["artist"] == "Somebody"
        assert any(stream["disposition"]["attached_pic"] for stream in known["streams"])  # its cover is inside
    mp3 = next(stream for stream in tags(folder / "Somebody - A song.mp3")["streams"] if stream["codec_type"] == "audio")
    assert (mp3["codec_name"], mp3["bit_rate"]) == ("mp3", "320000")


@needs_ffmpeg
def test_a_refused_video_says_why_is_asked_for_once_and_the_next_one_comes(tmp_path, library, youtube):
    ids = ["bot12345678", "live1234567", "long1234567", "huge1234567", VIDEO]
    with studio(tmp_path) as app:
        app.post("/api/audio/downloads", json={"links": " ".join(f"youtu.be/{key}" for key in ids)})
        found = ended(app, 5)
        app.delete(f"/api/audio/downloads/{ids[0]}")
        left = app.get("/api/audio/downloads").json()["downloads"]
    assert [found[key]["state"] for key in ids] == ["failed"] * 4 + ["done"]
    said = [found[key]["problem"] for key in ids[:4]]
    assert all(words in text for words, text in zip(("sign-in", "live stream", "4 hours", "disk"), said, strict=True))
    assert [key for key, _ in youtube] == ids and len(left) == 4


@needs_ffmpeg
def test_a_download_can_be_stopped_and_wrong_requests_are_refused(tmp_path, library, youtube):
    with studio(tmp_path) as app:
        app.post("/api/audio/downloads", json={"links": "youtu.be/slow1234567"})
        for _ in range(100):
            (one,) = app.get("/api/audio/downloads").json()["downloads"]
            if one["share"]:
                break
            time.sleep(0.02)
        stopped = app.delete("/api/audio/downloads/slow1234567").json()["downloads"]
        app.post("/api/audio/downloads", json={"links": f"youtu.be/{VIDEO}"})
        after = ended(app)
        refused = [
            app.post("/api/audio/downloads", json={"links": "https://example.com/watch?v=aqz-KE-bpKQ"}).status_code,
            app.post("/api/audio/downloads", json={"links": VIDEO, "video": False, "sound": False}).status_code,
            app.delete("/api/audio/downloads/..%2F..%2Fsecret").status_code,
        ]
        link = {"links": f"youtu.be/{VIDEO}"}
        cross = app.post("/api/audio/downloads", json=link, headers={"Origin": "http://evil"}).status_code
    assert one["share"] == 0.25 and one["state"] == "downloading" and stopped == [] and after[VIDEO]["state"] == "done"
    assert refused[0] == refused[1] == 422 and refused[2] in (404, 422) and cross == 403


def test_a_video_is_named_by_youtube_then_by_its_title_then_by_its_channel():
    found = [
        names.of_video({"id": "a", "title": "x", "track": "Donna", "artists": ["One", "Two"], "channel": "One - Topic"}),
        names.of_video({"id": "a", "title": "Kr!z \u2013 Nautilus [TOKEN112]", "channel": "Token"}),
        names.of_video({"id": "a", "title": "Donna", "channel": "Wrong Assessment - Topic"}),
    ]
    assert found == [("Donna", "One, Two"), ("Nautilus", "Kr!z"), ("Donna", "Wrong Assessment")]


# The way to rekordbox


def write_song(file: Path, title: str, artist: str) -> None:
    """96 bars at 128 BPM: hats alone, the kick from bar 16, a break without it from bar 48 to 64."""
    beat = 60 / 128
    t = np.arange(round(0.09 * RATE)) / RATE
    kick, hat = 0.8 * np.sin(2 * np.pi * 55 * t) * np.exp(-t * 30), 0.15 * np.sin(2 * np.pi * 7000 * t) * np.exp(-t * 300)
    sound = np.zeros(round((384 * beat + 1) * RATE))
    for number in range(384):
        at = round(number * beat * RATE)
        sound[at : at + len(t)] += hat + (kick if 64 <= number < 192 or number >= 256 else 0)
    raw = file.with_suffix(".raw")
    raw.write_bytes((sound * 30000).astype("<i2").tobytes())
    named = ["-metadata", f"title={title}", "-metadata", f"artist={artist}"]
    read = ["ffmpeg", "-v", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", str(raw)]
    subprocess.run([*read, *named, "-y", str(file)], check=True)
    raw.unlink()


def until(socket, wanted, most: int = 400) -> tuple[dict, list[dict]]:
    """The first event `wanted` agrees to, and all events up to it."""
    seen = []
    for _ in range(most):
        seen.append(socket.receive_json())
        if wanted(seen[-1]):
            return seen[-1], seen
    raise AssertionError(seen[-1])


@pytest.fixture
def audio_page(radio):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as browser, socket.socket() as listener:
        chrome = shutil.which("google-chrome") or browser.chromium.executable_path
        if not Path(chrome).is_file():
            pytest.skip("needs Chrome or Playwright Chromium")
        listener.bind(("127.0.0.1", 0))
        listener.listen()  # Queue Chrome's first connection while Studio starts.
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(radio().app, log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            with browser.chromium.launch(executable_path=chrome) as session:
                page = session.new_context().new_page()
                page.set_default_timeout(5000)
                page.context.route("https://**/*", lambda route: route.abort())
                yield page, url
        finally:
            server.should_exit = True
            thread.join(10)


def test_style_radio_keeps_the_mix_when_switching_maps(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio/radio")
    response = page.request.put(f"{url}/api/audio/tracks/kicks/style", data={"style": "house"})
    assert response.ok
    page.get_by_role("button", name="Style tree", exact=True).click()
    page.locator("[data-branches] [data-family=house]").click()
    page.get_by_role("button", name="Start House radio").click()
    page.locator("[data-picked]").filter(has_text="Kicks & co").wait_for()
    page.locator("#song-playlist li").first.wait_for()
    name = page.locator("[data-crate] [name=name]")
    page.locator("[data-open-crate]").click()
    name.fill("My warm-up")
    page.keyboard.press("Escape")
    dots = page.locator(".cluster-songs [data-song]")
    assert dots.count() > 1
    assert dots.evaluate_all("nodes => new Set(nodes.map(n => getComputedStyle(n).stroke)).size") > 1
    assert page.locator("#song-playlist .flash").count() == dots.count()
    assert page.get_by_role("button", name="Copy YouTube links").is_enabled()
    page.get_by_role("button", name="Artist map").click()
    page.get_by_role("button", name="Draw my map").click()
    page.locator("[data-map] g.artist").first.wait_for(timeout=10000)
    page.locator("[data-map] g.artist[data-artist=artist]").first.press("Enter")
    page.locator("#playlist .flash").first.wait_for()
    assert page.get_by_role("button", name="Copy YouTube links").is_enabled()
    page.locator("[data-add-radio]").click()
    page.get_by_role("button", name="Song mix").click()
    page.locator("[data-open-crate]").click()
    assert page.locator("[data-selection] [data-id=kicks]").count() == 1
    assert page.locator("[data-selection] .track-card").count() > 1
    page.keyboard.press("Escape")
    assert name.input_value() == "My warm-up"
    page.get_by_role("button", name="Style tree", exact=True).click()
    assert page.locator("[data-branch] h2").inner_text() == "House"
    page.goto(f"{url}/audio/styles")
    page.locator("[data-tree]").wait_for()
    assert page.locator("[data-mode=styles]").get_attribute("aria-pressed") == "true"


def test_radio_suggests_unmapped_artists_as_you_type_and_uses_the_full_credit(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio/radio")
    search = page.get_by_label("Find an artist or song", exact=True)
    results = page.get_by_role("list", name="Artist and song matches")
    search.fill("Atl")
    option = results.get_by_role("button", name="Atlas Spotify", exact=True)
    option.wait_for()
    assert option.count() == 1
    assert page.request.get(f"{url}/api/audio/radio").json()["started"] is False
    with page.expect_response("**/radio/expand") as reply:
        option.click()
    assert reply.value.request.post_data_json == {"name": "Atlas"}
    page.locator("#playlist .track-card").first.wait_for()
    assert page.get_by_role("button", name="Expand Atlas").is_visible()
    search.fill("Orb")
    results.get_by_role("button", name="Orbit On map").wait_for()
    search.press("ArrowDown")
    page.keyboard.press("Enter")
    page.get_by_role("button", name="Expand Orbit").wait_for()


def test_radio_find_by_partial_name_shows_choices_instead_of_guessing(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio/radio")
    search = page.get_by_label("Find an artist or song", exact=True)
    search.fill("Atl")
    page.get_by_role("button", name="Find", exact=True).click()
    page.get_by_role("button", name="Atlas Spotify").wait_for()
    search.fill("Fri")
    page.get_by_role("button", name="Friend Spotify").wait_for()
    search.press("Escape")
    search.fill("Atl")
    search.press("Enter")
    page.get_by_role("button", name="Atlas Spotify").click()
    page.locator("[data-map] g[data-artist=orbit]").wait_for()


def test_editing_radio_search_replaces_the_pending_choice_without_changing_station(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio/radio")
    page.locator("[data-summary]").filter(has_text="Playlists").wait_for()
    search = page.get_by_label("Find an artist or song", exact=True)
    submitted = []
    page.on("request", lambda request: submitted.append(request.url) if request.url.endswith("/radio/expand") else None)
    search.fill("x" * 94)
    search.fill("Atl")
    page.get_by_role("button", name="Atlas Spotify").wait_for()
    assert submitted == []
    requests = []
    page.route("**/radio/expand", lambda route: requests.append(route))
    page.get_by_role("button", name="Atlas Spotify").click()
    page.locator("[data-branch-status]").filter(has_text="Looking").wait_for()
    search.fill("Fri")
    page.get_by_role("button", name="Friend Spotify").wait_for()
    with page.expect_response("**/radio/expand"):
        requests[0].continue_()
    page.wait_for_load_state("networkidle")
    assert search.input_value() == "Fri"
    assert page.get_by_role("button", name="Friend Spotify").is_visible()


def test_artist_discovery_search_expand_and_keep_the_shared_playlist(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio/radio")
    search = page.get_by_label("Find an artist or song", exact=True)
    search.fill("Atlas")
    search.press("Enter")
    page.locator("[data-map] g[data-artist=orbit]").wait_for()
    page.locator("#playlist .track-card").first.wait_for()
    page.locator("#playlist .pick").first.click()
    page.locator("[data-map] g[data-artist=orbit]").press("Enter")
    page.get_by_role("button", name="Expand Orbit").click()
    page.locator("[data-map] g[data-artist=ember]").wait_for()
    assert page.request.get(f"{url}/api/audio/radio").json()["started"] is False
    page.locator("[data-open-crate]").click()
    assert page.locator("[data-selection] .track-card").count() == 1


def test_radio_discovery_controls_exclude_known_artists_and_switch_neighbourhoods(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio/radio")
    page.get_by_role("button", name="Draw my map").click()
    page.locator("[data-map] g.artist[data-artist=one]").press("Enter", timeout=10000)
    page.locator("#playlist .track-card").first.wait_for()
    for mode, tracks, fraction in [("Familiar", "0", "0"), ("Explore", "50", "50"), ("Deep discovery", "100", "100")]:
        with page.expect_response("**/radio/mix") as reply:
            page.get_by_role("button", name=mode, exact=True).click()
        assert reply.value.request.post_data_json["new_artists"] == int(fraction) / 100
        assert page.locator("[data-new]").input_value() == tracks
        assert page.locator("[data-new-artists]").input_value() == fraction
    page.locator("#playlist:not([aria-busy]) .track-card").first.wait_for()
    assert all(note.startswith("New artist") for note in page.locator("#playlist .track-note").all_text_contents())
    for width in (1440, 820, 390, 360, 1440):
        page.set_viewport_size({"width": width, "height": 860})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_role("button", name="Surprise me").click()
    page.get_by_role("button", name="Take out One").wait_for(state="hidden")
    assert page.locator("[data-seeds] .expand").count() == 1


def test_audio_shortcuts_switch_views_and_leave_typing_alone(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio/radio")
    keys = page.keyboard
    keys.press("?")
    page.get_by_role("dialog", name="Keyboard shortcuts").wait_for()
    keys.press("Escape")
    keys.press("3")
    keys.press("/")
    field = page.locator("[data-find]:focus")
    field.wait_for()
    keys.type("f2?")
    assert field.input_value() == "f2?"
    field.blur()
    keys.press("f")
    page.get_by_role("button", name="Exit fullscreen").wait_for()
    assert page.evaluate("document.fullscreenElement === document.documentElement")
    keys.press("2")
    page.locator("[data-tree]").wait_for()
    keys.press("f")
    page.get_by_role("button", name="Enter fullscreen").wait_for()
    keys.press("3")
    assert page.locator("[data-find]").input_value() == "f2?"


def test_deck_shortcuts_play_a_deck_without_rewriting_idle_controls(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio?deck1=kicks")
    deck = page.locator('[data-deck="1"]')
    deck.locator(".deck-head strong").filter(has_text="Kicks & co").wait_for()
    second = page.locator('[data-deck="2"] .play').element_handle()
    second.evaluate("el => { el.initial = el.firstChild; }")
    page.keyboard.press("a")
    deck.locator(".play.on").wait_for()
    page.keyboard.press("a")
    deck.locator(".play:not(.on)").wait_for()
    assert second.evaluate("el => el.initial === el.firstChild")
    page.keyboard.press("q")  # set cue at the paused position
    page.keyboard.down("q")
    deck.locator(".play.on").wait_for()
    page.keyboard.up("q")
    deck.locator(".play:not(.on)").wait_for()


def test_track_shortcuts_seek_and_play_the_selected_track(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio/tracks/kicks")
    page.locator("[data-play]:enabled").wait_for()
    page.keyboard.press("ArrowRight")
    assert page.locator("[data-time]").inner_text().startswith("0:05")
    page.keyboard.press("Space")
    page.locator("[data-play]").filter(has_text="Pause").wait_for()
    page.keyboard.press("Space")
    page.locator("[data-play]").filter(has_text="Play").wait_for()


def test_audio_refresh_preserves_matching_rows_and_layout(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio")
    row = page.locator('[data-tracks] [data-id="kicks"]').element_handle()
    page.locator("[data-search]").fill("Kicks")
    assert row.evaluate("el => el.isConnected")
    page.locator("[data-search]").blur()
    page.keyboard.press("v")
    page.locator("[data-tracks].covers").wait_for()
    assert row.evaluate("el => el.isConnected")
    page.locator("[data-search]").fill("something that does not match")
    page.locator("[data-empty]").wait_for()


def test_music_routes_auditions_and_playlist_picks_to_either_deck_in_place(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio")
    page.set_viewport_size({"width": 390, "height": 860})
    row = page.locator("[data-tracks] [data-id=kicks]")
    row.wait_for()
    assert row.locator(".to-deck button").all_text_contents() == ["Deck 1", "Deck 2"]
    row.locator(".pick").click()
    row.locator(".track-play").click()
    for width in (820, 390):
        page.set_viewport_size({"width": width, "height": 860})
        assert page.locator(".dock-wave").evaluate("canvas => canvas.clientWidth >= 140")
    page.locator(".dock").get_by_role("button", name="Load Kicks & co on deck 1").click()
    first = page.locator('[data-deck="1"]')
    first.locator(".deck-head strong").filter(has_text="Kicks & co").wait_for()
    first.locator(".play").click()
    playing = first.locator(".play.on").element_handle()
    page.locator("[data-open-crate]").click()
    page.locator("[data-selection]").get_by_role("button", name="Load Kicks & co on deck 2").click()
    page.locator('[data-deck="2"] .deck-head strong').filter(has_text="Kicks & co").wait_for()
    assert playing.evaluate("el => el.isConnected && el.classList.contains('on')")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_track_detail_can_send_the_file_to_deck_two(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio/tracks/kicks")
    page.locator(".page-head").get_by_role("button", name="Load Kicks & co on deck 2").click()
    page.locator('[data-deck="2"] .deck-head strong').filter(has_text="Kicks & co").wait_for()


def test_songs_load_on_the_decks_from_the_library_and_one_thing_plays_at_a_time(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio")
    kicks = page.locator("[data-tracks] [data-id=kicks]")
    kicks.locator(".track-play").click()
    page.locator(".dock-play.on").wait_for()
    kicks.get_by_role("button", name="Load Kicks & co on deck 2").click()
    deck = page.locator('[data-deck="2"]')
    deck.locator(".deck-head strong").filter(has_text="Kicks & co").wait_for()
    deck.locator(".play").click()
    deck.locator(".play.on").wait_for()
    page.locator(".dock-play:not(.on)").wait_for()  # the deck stops the player
    page.locator(".dock-play").click()
    deck.locator(".play:not(.on)").wait_for()  # and the player stops the deck
    assert page.locator("[data-tracks] [data-id=cued] .to-deck").count() == 0  # its drive is not here
    page.keyboard.press("d")
    page.locator("[data-booth]").wait_for(state="hidden")
    page.keyboard.press("d")
    page.reload()
    page.locator("[data-booth]").wait_for()  # as the owner left it
    page.locator("[data-sort]").select_option("played_at")
    assert page.locator("[data-tracks] > li").first.get_attribute("data-id") == "stream"
    assert "Last played" in kicks.locator(".track-note").text_content()  # off screen, it has no inner text


def test_a_measurement_explains_what_it_found_and_what_it_cannot_know(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio?deck1=kicks&deck2=kicks")
    for number in (1, 2):
        deck = page.locator(f'[data-deck="{number}"]')
        deck.locator(".deck-head strong").filter(has_text="Kicks & co").wait_for()
        if number == 2:
            deck.get_by_label("Deck 2 tempo", exact=True).evaluate(
                "el => { el.value = 0.7; el.dispatchEvent(new Event('input')); }"
            )
        deck.locator(".play").click()
        deck.locator(".play.on").wait_for()
    page.locator("[data-check]:enabled").click()
    readings = page.locator(".readings > div")
    readings.first.wait_for(timeout=20_000)
    tempo, offset, bars, _ = readings.all_inner_texts()
    assert "+2.40%" in tempo and "Adjust" in tempo and "Lower its tempo by about 2.40%" in tempo
    assert "Not steady" in offset and "Not measured" in bars
    page.locator("[data-history] tbody tr").wait_for()
    assert "Kicks & co over Kicks & co" in page.locator("[data-history] tbody").inner_text()


def test_the_controller_browses_the_library_and_loads_the_song_it_is_on(audio_page):
    page, url = audio_page
    page.add_init_script(
        """
        const port = { name: "DDJ-FLX4", state: "connected", send() {} };
        window.turn = (...bytes) => port.onmidimessage({ data: bytes });
        navigator.permissions.query = async () => ({ state: "granted" });
        navigator.requestMIDIAccess = async () => ({ inputs: new Map([["in", port]]), outputs: new Map([["out", port]]) });
        """
    )
    page.goto(f"{url}/audio")
    page.locator("[data-booth] [data-controller]").filter(has_text="FLX4").wait_for()  # a controller opens the decks
    page.locator("[data-tracks] [data-id=kicks]").wait_for()
    page.evaluate("turn(0xB6, 0x40, 1)")  # BROWSE, one step: the first song a deck can play
    page.locator("[data-tracks] [data-id=kicks].chosen").wait_for()
    page.evaluate("turn(0x96, 0x47, 127)")  # LOAD on deck 2
    page.locator('[data-deck="2"] .deck-head strong').filter(has_text="Kicks & co").wait_for()


def test_audio_shortcuts_offer_focus_mode_without_native_fullscreen(audio_page):
    page, url = audio_page
    page.add_init_script("Element.prototype.requestFullscreen = undefined")
    page.goto(f"{url}/audio")
    page.keyboard.press("f")
    page.locator("body.focus-mode").wait_for()
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Enter fullscreen").wait_for()
    page.locator("[data-tracks] [data-id=kicks] .track-play").click()
    page.locator(".dock-play.on").wait_for()
    page.locator("[data-tracks] [data-id=kicks] .track-play").blur()
    page.keyboard.press("Space")
    page.locator(".dock-play:not(.on)").wait_for()


def test_track_card_highlights_picks_and_keeps_actions_while_names_load(audio_page):
    page, url = audio_page

    def waiting_for_names(route):
        response = route.fetch()
        library = response.json()
        stream = next(track for track in library["tracks"] if track["id"] == "stream")
        stream.update(title=None, artist=None)
        route.fulfill(response=response, json=library)

    page.route("**/api/audio", waiting_for_names)
    page.route("**/tracks/cued/preview", lambda route: route.fulfill(status=404, json={"detail": "Not Found"}))
    page.goto(f"{url}/audio")
    stream = page.locator("[data-tracks] [data-id=stream]")
    stream.wait_for()
    assert stream.locator(".flash:disabled").count() == 1
    stream.locator(".pick").click()
    assert stream.locator(".pick").get_attribute("aria-pressed") == "true"
    page.locator("[data-layout] [value=covers]").click()
    assert stream.evaluate(
        "el => getComputedStyle(el).borderColor !== getComputedStyle(el.parentNode.querySelector('[data-id=kicks]')).borderColor"
    )
    page.locator("[data-tracks] [data-id=cued] .track-play").click()
    page.locator(".copy-notice").filter(has_text="Restart Studio").wait_for()


def test_shared_playlist_across_music_and_radio_saves_once(audio_page, spotify):
    page, url = audio_page
    page.goto(f"{url}/audio")
    page.locator("[data-tracks] [data-id=kicks] .pick").click()
    page.locator("[data-tracks] [data-id=stream] .pick").click()
    page.reload()
    row = page.locator("[data-tracks] [data-id=kicks]")
    assert row.locator(".pick").get_attribute("aria-pressed") == "true"
    row.locator(".flash").wait_for()
    other = page.context.new_page()
    other.goto(f"{url}/audio")
    other.locator("[data-tracks] [data-id=cued] .pick").click(timeout=5000)
    page.locator("[data-open-crate]").filter(has_text="Playlist · 3").wait_for()
    page.keyboard.press("m")
    page.locator("[data-selection] [data-id=cued] .pick").click()
    other.locator('[data-tracks] [data-id=cued] [aria-pressed="false"]').wait_for(timeout=5000)
    other.close()
    page.goto(f"{url}/audio/radio#songs")
    page.locator("[data-open-crate]").click()
    selected = page.locator("[data-selection] .track-card")
    assert selected.evaluate_all("rows => rows.map(row => row.dataset.id)") == ["kicks", "stream"]
    page.set_viewport_size({"width": 390, "height": 860})
    assert selected.first.evaluate("row => row.scrollWidth <= row.clientWidth && row.scrollHeight <= row.clientHeight")
    page.locator("[data-crate] [name=name]").fill("One selection")
    page.reload()
    page.locator("[data-open-crate]").click()
    assert page.locator("[data-crate] [name=name]").input_value() == "One selection"
    page.locator("[data-create]").click()
    page.locator("[data-made] a").wait_for()
    assert spotify.made[1]["uris"] == [f"spotify:track:{'f' * 22}", f"spotify:track:{SPOTIFY_ID}"]
    assert "1 file written" in page.locator("[data-made]").inner_text()
    page.keyboard.press("Escape")
    page.locator("[data-from-selection]").click()
    page.locator("#song-playlist .track-card").first.wait_for()
    assert page.locator("[data-picked] li").count() == 2
    page.locator("[data-open-crate]").click()
    page.locator("[data-decks-selection]").click()
    page.locator('[data-deck="1"] .deck-head strong').filter(has_text="Kicks & co").wait_for()


def test_shared_track_shows_the_source_and_opens_spotify_in_export(audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio")
    row = page.locator("[data-tracks] [data-id=cued]")
    assert "DJ" in row.locator(".source").inner_text()
    assert row.locator(".source").evaluate("label => label.clientHeight <= parseFloat(getComputedStyle(label).lineHeight) + 1")
    assert row.locator(".track-play").is_enabled()
    page.goto(f"{url}/audio/export?playlist=party")
    page.locator("[data-go]").click()
    song = page.locator("[data-song] .track-play").first
    song.wait_for()
    assert page.locator("[data-song]").first.evaluate(
        """row => {
          const tempo = row.querySelector('.track-bpm').getBoundingClientRect();
          const tools = row.querySelector('.pipe-tools').getBoundingClientRect();
          return tempo.right <= tools.left || tempo.bottom <= tools.top;
        }"""
    )
    assert song.is_enabled()
    song.click()
    assert "open.spotify.com/embed/track/" in page.locator(".dock iframe").get_attribute("src")


def test_preview_source_prefers_the_file_and_uses_spotify_for_a_missing_drive(radio, monkeypatch):
    asked = []

    async def lookup(self, track):
        asked.append(track.id)
        return SPOTIFY_ID

    monkeypatch.setattr("bundle.studio.audio.radio.Radio.on_spotify", lookup)
    with radio() as app:

        def preview(track):
            return app.post(f"/api/audio/tracks/{track}/preview").json()

        assert preview("kicks")["available"]
        assert preview("cued")["spotify_id"] == SPOTIFY_ID
        assert asked == ["cued"]


def test_download_progress_keeps_the_same_row_and_focused_stop_button(youtube, audio_page):
    page, url = audio_page
    page.goto(f"{url}/audio/export")
    page.locator("[name=links]").fill("https://youtu.be/slow1234567")
    page.locator("[data-get]").click()
    page.locator("[data-youtube]").click()
    row = page.locator(".download[data-state=downloading]")
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=url)
    row.locator(".flash").click()
    page.get_by_role("status").filter(has_text="Copied video link").wait_for()
    assert page.evaluate("navigator.clipboard.readText()") == "https://www.youtube.com/watch?v=slow1234567"
    row.get_by_role("button", name="Stop", exact=False).focus()
    bar = row.locator("progress").element_handle()
    with page.expect_response(f"{url}/api/audio/downloads"):
        pass
    row.locator("progress[value]").wait_for()
    assert bar.evaluate("node => node.isConnected")
    assert row.locator("button:focus").count() == 1
    page.locator("[data-download-filters] [value=failed]").click()
    page.locator("[data-download-empty]").wait_for()
    page.locator("[data-download-filters] [value=active]").click()
    row.get_by_role("button", name="Stop").click()
    row.wait_for(state="detached")


def test_playlist_thunder_copies_in_order_for_one_paste_even_when_filtered(audio_page, spotify, monkeypatch):
    page, url = audio_page
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=url)
    first, second = spotify.PLAYLIST[:2]
    monkeypatch.setattr(spotify, "PLAYLIST", [first, second, first])
    asked = []

    def search(request, **options):
        asked.append(request)
        assert options["extract_flat"] and options["playlistend"] == 1
        video = VIDEO if request.endswith("Real name") else "example1234"
        return {"entries": [{"id": video, "title": request}]}

    monkeypatch.setattr("bundle.youtube.ytdlp._extract", search)
    page.goto(f"{url}/audio")
    page.locator("[data-playlist]").select_option("party")
    page.locator("[data-recover]").wait_for()
    page.locator("[data-search]").fill("Never loaded")
    page.locator("[data-recover]").get_by_role("button", name="Copy YouTube links").click()
    page.locator(".copy-notice").filter(has_text="Copied 3 of 3").wait_for()
    expected = "\n".join(f"https://www.youtube.com/watch?v={video}" for video in [VIDEO, "example1234", VIDEO])
    assert page.evaluate("navigator.clipboard.readText()") == expected
    assert sorted(asked) == ["ytsearch1:One, Two Never loaded", "ytsearch1:One, Two Real name"]
    page.goto(f"{url}/audio/export")
    page.get_by_role("button", name="Paste links", exact=True).click()
    field = page.get_by_role("textbox", name="YouTube links")
    page.wait_for_function("expected => document.querySelector('[name=links]').value === expected", arg=expected)
    assert field.input_value() == expected
    page.locator("[data-run-name]").filter(has_text="Nothing on its way yet").wait_for()
    field.fill("")
    page.locator("[data-get]").focus()
    page.keyboard.press("ControlOrMeta+v")
    assert field.input_value() == expected


def test_shared_playlist_thunder_reports_gaps_and_keeps_links_when_clipboard_is_blocked(audio_page, monkeypatch):
    page, url = audio_page

    def search(request, **options):
        return {"entries": [{"id": VIDEO, "title": "Match"}] if "Kicks" in request else []}

    monkeypatch.setattr("bundle.youtube.ytdlp._extract", search)
    page.goto(f"{url}/audio")
    page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: undefined})")
    for key in ("cued", "kicks"):
        page.locator(f"[data-tracks] [data-id={key}] .pick").click()
    page.locator("[data-open-crate]").click()
    sheet = page.locator("[data-playlist-sheet]")
    sheet.get_by_role("button", name="Copy YouTube links").click()
    assert sheet.get_by_role("textbox", name="Playlist links").input_value() == f"https://www.youtube.com/watch?v={VIDEO}"
    assert "Missing positions: 1" in sheet.locator(".copy-notice").text_content()


def test_long_playlist_paste_keeps_every_line_for_review(audio_page):
    page, url = audio_page
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=url)
    page.goto(f"{url}/audio/export")
    links = "\n".join(f"https://www.youtube.com/watch?v={index:011d}" for index in range(250))
    page.evaluate("text => navigator.clipboard.writeText(text)", links)
    field = page.get_by_role("textbox", name="YouTube links")
    field.focus()
    page.keyboard.press("ControlOrMeta+v")
    assert field.input_value() == links
    assert "50" in field.evaluate("field => field.validationMessage")
    field.fill(links.splitlines()[0])
    assert field.evaluate("field => field.checkValidity()")
    field.evaluate("field => { field.dataset.maxLinks = field.dataset.textLimit = ''; }")  # older running server
    field.fill(links.splitlines()[1])
    assert "Restart Studio" in page.locator("[data-link-review]").text_content()


def test_first_video_copies_one_watch_url_on_request(audio_page, spotify, monkeypatch):
    page, url = audio_page
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=url)
    asked = []

    def search(request, **options):
        asked.append(request)
        assert options["extract_flat"] and options["playlistend"] == 1
        return {"entries": [{"id": VIDEO, "title": "First result"}]}

    monkeypatch.setattr("bundle.youtube.ytdlp._extract", search)
    page.goto(f"{url}/audio")
    page.locator("[data-playlist]").select_option("party")
    page.get_by_role("button", name="Copy first YouTube result").first.click()
    page.get_by_role("status").filter(has_text="Copied").first.wait_for()
    assert page.evaluate("navigator.clipboard.readText()") == f"https://www.youtube.com/watch?v={VIDEO}"
    assert asked == ["ytsearch1:One, Two Real name"]
    page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: undefined, configurable: true})")
    page.get_by_role("button", name="Copy first YouTube result").first.click()
    manual = page.get_by_role("status").filter(has_text="Clipboard blocked").locator("a")
    assert manual.inner_text() == f"https://www.youtube.com/watch?v={VIDEO}"


def test_first_video_refuses_empty_or_invalid_results_and_cross_site_search(tmp_path, monkeypatch):
    endpoint = "/api/audio/youtube/first"
    with studio(tmp_path) as app:
        for entries in ([], [{"id": "not a video"}]):
            monkeypatch.setattr("bundle.youtube.ytdlp._extract", lambda *a, rows=entries, **kw: {"entries": rows})
            assert app.post(endpoint, json={"query": "no match"}).status_code == 404
        assert app.post(endpoint, json={"query": "  "}).status_code == 422
        assert app.post(endpoint, json={"query": "anything"}, headers={"Origin": "https://elsewhere.test"}).status_code == 403


def test_export_store_icons_and_file_matching_on_a_phone(audio_page):
    page, url = audio_page
    page.set_viewport_size({"width": 390, "height": 860})
    page.goto(f"{url}/audio/export?playlist=party")
    page.locator("[data-go]").click()
    row = page.locator('[data-song][data-state="missing"]').first
    row.wait_for()
    assert page.locator("[data-run]").get_by_role("button", name="Copy YouTube links").is_enabled()
    for store, host in [("Beatport", "www.beatport.com"), ("Bandcamp", "bandcamp.com")]:
        link = row.get_by_role("link", name=f"Find Real name on {store}")
        address = urlsplit(link.get_attribute("href"))
        assert address.hostname == host and parse_qs(address.query)["q"] == ["One Real name"]
        assert link.get_attribute("title") == f"Find Real name on {store}"
        assert link.locator("svg").is_visible()
    match = row.get_by_role("button", name="Match Real name to a file")
    assert match.locator("svg").is_visible()
    assert row.locator(".pipe-tools").evaluate("bar => bar.scrollWidth <= bar.clientWidth && bar.clientHeight <= 48")
    match.press("Enter")
    assert page.locator("[data-file-title]").inner_text() == "Real name"
    with page.expect_response(
        lambda response: "/api/audio/pipeline/songs/" in response.url and response.request.method == "PUT"
    ) as saved:
        page.locator("[data-file-list] [data-id=kicks] .track-name").click()
    assert saved.value.ok and saved.value.request.post_data_json == {"track": "kicks"}
    page.locator("[data-song][data-id=kicks]").get_by_role("button", name="Change file for Real name").click()
    page.locator("[data-file-none]").wait_for()


def test_export_offers_youtube_and_a_usable_get_step_before_any_links(audio_page, spotify, monkeypatch):
    page, url = audio_page
    title = "First & Last #1 (Club Mix)"
    monkeypatch.setattr(spotify, "PLAYLIST", [{"id": "first", "name": title}, *spotify.PLAYLIST[:29]])
    page.goto(f"{url}/audio/export?playlist=party")
    page.locator("[data-go]").click()
    page.locator("[data-missing-title]").filter(has_text="30 songs").wait_for()
    get = page.locator("[data-steps] button").first
    assert get.is_enabled(), get.inner_text()
    get.click()
    assert page.locator("[name=links]:focus").count() == 1
    links = page.locator("[data-song] a").filter(has_text="YouTube")
    assert links.count() == 30
    address = urlsplit(links.first.get_attribute("href"))
    assert (address.hostname, address.path) == ("www.youtube.com", "/results")
    assert parse_qs(address.query) == {"search_query": [f"One, Two {title}"]}
    stable = links.first.element_handle()
    with page.expect_response(f"{url}/api/audio/pipeline/auto"):
        page.locator("[data-auto]").uncheck()
    page.locator("[data-auto]").check()
    assert stable.evaluate("node => node.isConnected")
    files_step = page.locator("[data-steps] button").nth(1).element_handle()
    page.locator("[name=links]").fill("https://youtu.be/example1234")
    assert files_step.evaluate("node => node.isConnected")
    assert get.inner_text() == "Get links"
    page.goto(f"{url}/audio")
    page.locator("[data-playlist]").select_option("party")
    matches = page.locator("[data-tracks] a").filter(has_text="YouTube")
    matches.last.wait_for()
    assert matches.count() == 30
    assert urlsplit(matches.first.get_attribute("href")) == address


@needs_ffmpeg
def test_selecting_a_playlist_recovers_local_sound_in_order_without_starting_an_export(tmp_path, radio, monkeypatch):
    monkeypatch.setattr(added, "SETTLED_S", 0)
    song = {"id": "own", "name": "Kicks & co", "artists": [{"name": "The Artist"}]}
    monkeypatch.setattr(FakeSpotify, "PLAYLIST", [song, *FakeSpotify.PLAYLIST[:2], song])
    folder = tmp_path / "music" / "New songs" / "Course"
    folder.mkdir(parents=True)
    bought = folder / "song.mp3"
    write_song(bought, "Never loaded (Extended Mix)", "One")
    with radio() as app:
        app.get("/api/audio")
        url = "/api/audio/spotify/playlists/party"
        first, stream, found, repeat = app.get(url).json()
        assert first["local"]["id"] == repeat["local"]["id"] == "kicks"
        assert stream["local"] is None and stream["id"] == "stream"
        assert found["spotify_id"] == "new" and found["local"]["available"]
        sound = app.get(f"/api/audio/tracks/{found['local']['id']}/sound")
        assert sound.content == bought.read_bytes()
        with app.websocket_connect("/ws/pipeline") as socket:
            assert socket.receive_json()["source"] is None
        bought.unlink()
        assert app.get(url).json()[2]["local"] is None


@needs_ffmpeg
def test_a_playlist_waits_for_a_missing_file_and_then_goes_to_rekordbox_by_itself(tmp_path, radio, spotify, monkeypatch):
    monkeypatch.setattr(pipeline, "WATCH_S", 0.1)
    monkeypatch.setattr(added, "SETTLED_S", 0)
    monkeypatch.setattr(FakeSpotify, "PLAYLIST", FakeSpotify.PLAYLIST[:2])
    fetched = []
    monkeypatch.setattr("bundle.youtube.ytdlp.fetch", lambda *asked, **more: fetched.append(asked))
    folder = tmp_path / "music" / "New songs"
    with radio() as app:
        app.get("/api/audio")
        with app.websocket_connect("/ws/pipeline") as socket:
            empty = socket.receive_json()
            asked = {"playlist": "party", "name": "Party", "file": "Friday"}
            assert app.post("/api/audio/pipeline", json=asked).status_code == 202
            first, _ = until(socket, lambda event: event["type"] == "run" and event["source"] and not event["busy"])
            write_song(tmp_path / "bought.mp3", "Never Loaded (Extended Mix)", "One")
            (tmp_path / "bought.mp3").rename(folder / "bought.mp3")  # whole at once, as a finished download comes
            last, seen = until(socket, lambda event: event["type"] == "run" and event["written"])
        with app.websocket_connect("/ws/pipeline") as again:
            whole = again.receive_json()
    assert empty["source"] is None and empty["folder"] == str(folder)
    assert [song["state"] for song in first["songs"]] == ["missing", "missing"] and fetched == []
    assert first["songs"][1]["stores"]["Bandcamp"].endswith("q=One+Never+loaded")
    song = last["songs"][1]
    assert (song["state"], round(song["bpm"]), song["rough"], song["title"]) == ("cued", 128, True, "Never loaded")
    assert {event["type"] for event in seen} == {"run", "song", "step"} and whole["written"] == last["written"]
    from pyrekordbox.rbxml import RekordboxXml

    imported = RekordboxXml(last["written"]["path"])
    (recovered,) = imported.get_tracks()
    assert imported.get_playlist("Party").get_tracks() == [recovered.TrackID]
    assert [(mark.Name, mark.Num) for mark in recovered.marks[:3]] == [("Mix in", 0), ("Drop", 1), ("Break", 2)]
    root = ET.parse(last["written"]["path"]).getroot()
    (track,) = root.find("COLLECTION")
    marks = {mark.get("Name"): float(mark.get("Start")) for mark in track.findall("POSITION_MARK")}
    assert marks["Drop"] == pytest.approx(64 * 60 / 128, abs=0.1) and marks["Break"] == pytest.approx(90, abs=0.1)
    assert marks["Drop 2"] == pytest.approx(120, abs=0.1) and last["written"]["path"].endswith("/Friday.xml")
    assert root.find(".//NODE[@Name='Party']") is not None


def settled(event: dict) -> bool:
    return event["type"] == "run" and bool(event["source"]) and not event["busy"]


@needs_ffmpeg
def test_links_are_fetched_together_by_a_few_workers_and_end_in_rekordbox(tmp_path, library, youtube, monkeypatch):
    fetch, running, most = sys.modules["bundle.youtube.ytdlp"].fetch, [], []

    def counted(url, folder, **more):
        running.append(url)
        most.append(len(running))
        time.sleep(0.4)
        try:
            return fetch(url, folder, **more)
        finally:
            running.remove(url)

    monkeypatch.setattr("bundle.youtube.ytdlp.fetch", counted)
    ids = [f"video-{number:05d}" for number in range(5)]
    with studio(tmp_path) as app, app.websocket_connect("/ws/pipeline") as socket:
        first = app.post("/api/audio/pipeline/get", json={"links": " ".join(f"youtu.be/{key}" for key in ids[:4])})
        until(socket, lambda event: any(step["busy"] > 1 for step in event.get("steps", [event.get("step", {"busy": 0})])))
        second = app.post(
            "/api/audio/pipeline/get", json={"links": f"youtu.be/bot12345678 youtu.be/{ids[4]} youtu.be/{ids[0]}"}
        )
        done, _ = until(socket, lambda event: settled(event) and len(event["songs"]) == 6 and event["written"])
    assert first.status_code == second.status_code == 202 and max(most) == 3 and len(most) == 6  # each once
    states = {song["key"]: song["state"] for song in done["songs"]}
    assert states.pop("bot12345678") == "failed" and set(states) == set(ids) and "failed" not in states.values()
    get = done["steps"][0]
    assert (get["step"], get["done"], get["total"], get["workers"], get["busy"]) == ("get", 5, 6, 3, 0)
    assert done["written"]["tracks"] == 5 and done["name"] == "My songs"
    assert len(list((tmp_path / "music" / "YouTube").iterdir())) == 10  # an MP4 and an MP3 each


def now(app, wanted) -> dict:
    """The whole list, as a page that connects gets it, once `wanted` agrees and nothing is under way."""
    for _ in range(300):
        with app.websocket_connect("/ws/pipeline") as socket:
            event = socket.receive_json()
        if wanted(event) and not event["busy"]:
            return event
        time.sleep(0.05)
    raise AssertionError(event)


@needs_ffmpeg
def test_the_owner_can_run_each_step_by_hand(tmp_path, library, youtube):
    own = "/api/audio/pipeline/songs/bot12345678"
    with studio(tmp_path) as app:
        app.post("/api/audio/pipeline/get", json={"links": "youtu.be/bot12345678"})
        app.put("/api/audio/pipeline/auto", json={"auto": False})
        app.post("/api/audio/pipeline/get", json={"links": f"youtu.be/{VIDEO}", "video": False})
        here = now(app, lambda event: event["songs"][0]["track"])
        app.post("/api/audio/pipeline/steps/beat")
        beat = now(app, lambda event: event["songs"][0]["state"] == "beat")
        app.put(own, json={"track": "kicks"})
        app.post("/api/audio/pipeline/steps/cues")
        now(app, lambda event: event["songs"][1]["state"] == "cued")
        app.post("/api/audio/pipeline/steps/rekordbox")
        done = now(app, lambda event: event["written"])
        app.put(own, json={"track": None})
        refused = now(app, lambda event: event["songs"][1]["track"] is None)
        app.delete("/api/audio/pipeline")
        now(app, lambda event: event["source"] is None)
        wrong = [
            app.post("/api/audio/pipeline/get", json={"links": "nothing"}).status_code,
            app.post("/api/audio/pipeline/get", json={"links": f"youtu.be/{VIDEO}", "file": "../"}).status_code,
            app.post("/api/audio/pipeline/steps/other").status_code,
            app.post("/api/audio/pipeline/steps/beat").status_code,  # there is no list
            app.post("/api/audio/pipeline/get", json={"links": VIDEO}, headers={"Origin": "http://evil"}).status_code,
        ]
    assert [song["state"] for song in here["songs"]] == ["found", "failed"] and "sign-in" in here["songs"][1]["says"]
    assert beat["written"] is None and done["written"]["tracks"] == 2 and not done["songs"][1]["rough"]
    assert refused["songs"][1]["state"] == "failed" and wrong == [422, 422, 422, 409, 403]
    assert [file.suffix for file in (tmp_path / "music" / "YouTube").iterdir()] == [".mp3"]


def test_too_many_waiting_videos_are_refused(tmp_path, library, youtube, monkeypatch):
    monkeypatch.setattr("bundle.website.sites.studio.pages.audio.MOST_WAITING", 2)
    with studio(tmp_path) as app:
        app.post("/api/audio/pipeline/get", json={"links": "youtu.be/slow1234567 youtu.be/slow7654321"})
        full = app.post("/api/audio/pipeline/get", json={"links": f"youtu.be/{VIDEO}"})
    assert full.status_code == 409 and "still waiting" in full.json()["detail"]


def test_the_live_connection_is_refused_to_other_sites(tmp_path, library):
    with (
        studio(tmp_path) as app,
        pytest.raises(WebSocketDisconnect) as refused,
        app.websocket_connect("/ws/pipeline", headers={"Origin": "http://evil"}) as socket,
    ):
        socket.receive_json()
    assert refused.value.code == 1008


def test_disconnecting_spotify_forgets_its_list_but_not_the_owners_links(tmp_path, radio, youtube):
    with radio() as app:
        app.get("/api/audio")
        asked = {"playlist": "party", "name": "Party", "auto": False}
        assert app.post("/api/audio/pipeline", json=asked).status_code == 202
        app.post("/api/audio/pipeline/get", json={"links": "youtu.be/bot12345678"})
        with app.websocket_connect("/ws/pipeline") as socket:
            both = socket.receive_json()
        app.delete("/api/audio/spotify")
        with app.websocket_connect("/ws/pipeline") as socket:
            left = socket.receive_json()
    assert len(both["songs"]) == 61 and (both["source"], both["songs"][0]["key"]) == ("spotify", "bot12345678")
    assert (left["source"], [song["key"] for song in left["songs"]]) == ("links", ["bot12345678"])


def test_a_song_is_found_among_the_files_but_never_as_another_remix():
    def file(key: str, title: str, artist: str | None, name: str = "x", here: bool = True) -> Track:
        path = Path(__file__).parent / "none" / f"{name}.mp3" if not here else Path(__file__)
        return Track(id=key, title=title, artist=artist, path=path if artist else Path(f"/x/{name}.mp3"), duration_s=200)

    files = [
        file("remix", "Broken (Somebody Remix)", "Evil Activities"),
        file("other", "Broken", "Nobody"),
        file("away", "Broken (Extended Mix)", "Evil Activities & Endymion", here=False),
        file("here", "Broken", "Endymion"),
        file("nameless", "", None, "01 Angerfist - Bla Bla [x]"),
    ]

    def found(title: str, artist: str) -> str | None:
        track = matching.Files(files).find(title, artist, 200)
        return track.id if track else None

    assert found("Broken - Original Mix", "Evil Activities, Endymion, E-Life") == "here"
    assert found("Broken - Somebody Remix", "Evil Activities") == "remix"
    assert found("Broken - Another Remix", "Evil Activities") is None
    assert (found("Bla Bla", "Angerfist"), found("Bla Bla", "Miss K8")) == ("nameless", None)
