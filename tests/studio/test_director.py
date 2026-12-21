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

"""The director through the shipped site: ten clips and two soundtracks made here with FFmpeg (nothing external),
imported through Montage, analysed by the real stages, ranked, and planned into timelines whose every range, crop and
sound placement is checked against the files and rendered through FFmpeg piece by piece.

Planted in the footage: a subject on the left of a plain frame, one on the right, a portrait clip already of the
output's shape, a picture busy all over (no subject to follow), and a loud cheer. Planted in the music: the tempo,
the beat grid and the drop."""

import hashlib
import itertools
import json
import math
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from test_analysis import KEY, LINK, MODEL, FakeComfy, analysed, imported, stage_files, studio
from test_moments import footage
from test_montage import ffmpeg

from bundle.studio.director import DirectorConfig, DirectorError, Target, direct, soundtrack_asset
from bundle.studio.moments import rank
from bundle.studio.soundtrack import Beat, Drop, SoundtrackAnalysis, SoundtrackConfig, measure
from bundle.studio.timeline import TICKS, Timeline, problems

RUN = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
SIZE = "640x360"
PLAIN = "color=c=0x404850:s=640x360:r=30"
# Two tracks: (name, BPM, first beat, drop, length in seconds).
TRACKS = [("drums-120.m4a", 120.0, 0.0, 16.0, 40.0), ("drums-100.m4a", 100.0, 0.3, 12.3, 36.0)]


def _make(target: Path, *args: str) -> None:
    subprocess.run([*RUN, *args, str(target)], check=True)


def track_expression(bpm: float, offset: float, drop: float) -> str:
    """A kick on every beat from `offset`, quiet until `drop`, then loud with a hi-hat between the beats."""
    p = 60 / bpm
    kick = f"sin(2*PI*55*t)*exp(-25*mod(t-{offset}+{p},{p}))"
    hat = f"sin(2*PI*3000*t)*exp(-80*mod(t-{offset}+{1.5 * p},{p}))"
    quiet = f"0.15*{kick}+0.02*sin(2*PI*220*t)"
    loud = f"0.7*{kick}+0.2*{hat}+0.1*sin(2*PI*110*t)"
    return f"if(lt(t,{offset}),0,if(lt(t,{drop}),{quiet},{loud}))"


def director_fixtures(folder: Path) -> dict[str, bytes]:
    """Ten clips of 6 s (landscape 640x360 but one portrait 360x640) and the two TRACKS."""
    folder.mkdir(parents=True, exist_ok=True)
    encode = ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-t", "6"]
    box = "testsrc=s=120x120:r=30"
    clips = {
        # A subject on a plain frame: on the left drifting slowly, on the right moving fast.
        "subject-left.mp4": f"{PLAIN}[bg];{box}[b];[bg][b]overlay=x='60+15*sin(t)':y='120+20*sin(2*t)':shortest=1",
        "subject-right.mp4": f"{PLAIN}[bg];{box}[b];[bg][b]overlay=x='440+40*sin(3*t)':y='120+60*sin(4*t)':shortest=1",
        "bars.mp4": f"smptehdbars=s={SIZE}:r=30,noise=alls=4:allf=t",
        "fractal.mp4": f"mandelbrot=s={SIZE}:r=30",
        "cells.mp4": f"life=s={SIZE}:r=30:ratio=0.3:death_color=#304050:life_color=#e0d0b0",
        "testcard.mp4": f"testsrc2=s={SIZE}:r=30",
        "rgb.mp4": f"rgbtestsrc=s={SIZE}:r=30,hue=h=40*t",
        "sweep.mp4": f"testsrc=s={SIZE}:r=30,rotate=a=0.3*t:c=0x404850",
        "busy.mp4": f"cellauto=s={SIZE}:r=30:rule=110,scale={SIZE},noise=alls=30:allf=t",
        "portrait.mp4": f"color=c=0x404850:s=360x640:r=30[bg];{box}[b];[bg][b]overlay=x=120:y='80+300*t/6':shortest=1",
    }
    sound = ["-f", "lavfi", "-i", "sine=f=330:r=48000,volume=0.1"]
    cheer = ["-f", "lavfi", "-i", "sine=f=500:r=48000,volume='if(between(t,3,4),0.9,0.05)':eval=frame"]
    for name, graph in clips.items():
        audio = cheer if name == "busy.mp4" else sound  # the busy clip has a cheer: loud for one second
        if "[" in graph:
            _make(folder / name, *audio, "-filter_complex", f"{graph}[v]", "-map", "[v]", "-map", "0:a", *encode, "-c:a", "aac")
        else:
            _make(folder / name, "-f", "lavfi", "-i", graph, *audio, "-map", "0:v", "-map", "1:a", *encode, "-c:a", "aac")
    for name, bpm, offset, drop, length in TRACKS:
        expression = track_expression(bpm, offset, drop)
        _make(folder / name, "-f", "lavfi", "-i", f"aevalsrc='{expression}':s=48000:d={length}", "-c:a", "aac", "-b:a", "128k")
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir()) if path.suffix in (".mp4", ".m4a")}


def frames_rendered(original: Path, timeline: Timeline, clip) -> int:
    """FFmpeg's frames for one clip, cut from the original at its source range and cropped at its first keyframe."""
    asset = next(a for a in timeline.assets if a.id == clip.asset)
    crop = clip.reframe.keyframes[0]
    width, height = asset.width, asset.height
    box = f"crop={round(crop.w * width)}:{round(crop.h * height)}:{round(crop.x * width)}:{round(crop.y * height)}"
    length = (clip.end - clip.start) / TICKS
    argv = ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{clip.source_in / TICKS:.6f}", "-i", str(original)]
    argv += ["-t", f"{length:.6f}", "-vf", f"{box},scale=54:96,fps={timeline.output.fps}", "-an", "-f", "framecrc", "-"]
    lines = subprocess.run(argv, check=True, capture_output=True, text=True).stdout.splitlines()
    return sum(not line.startswith("#") for line in lines)


def seconds_decoded(original: Path, start: int, length: int) -> float:
    argv = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-ss",
        f"{start / TICKS:.6f}",
        "-i",
        str(original),
        "-t",
        f"{length / TICKS:.6f}",
    ]
    pcm = subprocess.run([*argv, "-ac", "1", "-ar", "48000", "-f", "s16le", "-"], check=True, capture_output=True).stdout
    return len(pcm) / 2 / 48000


def analyses_of(root: Path) -> dict[str, int]:
    """The soundtrack analysis files under `root`, each with its mtime (its identity cache aside)."""
    return {name: stamp for name, stamp in stage_files(root).items() if "/soundtrack-" in name}


def centre(clip) -> float:
    crop = clip.reframe.keyframes[0]
    return crop.x + crop.w / 2


@ffmpeg
def test_ten_clips_and_a_soundtrack_make_a_valid_30_s_vertical_timeline_that_reuses_the_analysis(tmp_path, receiver):
    files = director_fixtures(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    data = tmp_path / "studio"
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            view = analysed(app, project_id)
            assert all(item["analysis"]["state"] == "succeeded" for item in view["media"]), view
            ids = {item["name"]: item["id"] for item in view["media"]}
            url = f"/api/montage/projects/{project_id}/timeline"
            moments = app.get(f"/api/montage/projects/{project_id}/moments").json()["ranking"]
            made = app.post(url, json={"soundtrack": ids["drums-120.m4a"]})
            again = app.post(url, json={"soundtrack": ids["drums-120.m4a"]})
            analysis_files, ranking_files = stage_files(data / "analysis"), stage_files(data / "montage" / "moments")
            jobs, prompts = {item["id"]: item["analysis"]["job"] for item in view["media"]}, len(comfy.prompts)
            music_files = analyses_of(data / "montage" / "soundtracks")
            # The Portalis receiver touches a verified file's mtime when it re-checks its pieces after a restart: the
            # soundtrack is identified again then, and that must not write into the footage's analysis either.
            os.utime(receiver.output / KEY / "drums-100.m4a")
            other_music = app.post(url, json={"soundtrack": ids["drums-100.m4a"]})
            music_after_change = analyses_of(data / "montage" / "soundtracks")
            square = app.post(
                url, json={"soundtrack": ids["drums-120.m4a"], "target": {"width": 1080, "height": 1080, "duration_s": 20}}
            )
            music_after_target = analyses_of(data / "montage" / "soundtracks")
            reused = {
                "analysis": stage_files(data / "analysis") == analysis_files,
                "ranking": stage_files(data / "montage" / "moments") == ranking_files,
                "jobs": {
                    item["id"]: item["analysis"]["job"]
                    for item in app.get(f"/api/montage/projects/{project_id}").json()["media"]
                }
                == jobs,
                "prompts": len(comfy.prompts) == prompts,
            }
            short = app.post(url, json={"soundtrack": ids["drums-100.m4a"], "target": {"duration_s": 40}})
            not_music = app.post(url, json={"soundtrack": "elsewhere"})
            latest = app.get(url).json()
            revisions = app.get(f"/api/montage/projects/{project_id}/timelines").json()
        with studio(tmp_path, comfy.port, receiver) as app:  # restarted: every revision loads back as it was saved
            receiver.restart()
            reloaded = app.get(f"/api/montage/projects/{project_id}/timelines/1").json()
    finally:
        comfy.stop()

    assert made.status_code == 201 and again.status_code == 200 and again.json() == made.json()
    saved = made.json()
    plan = Timeline.model_validate(saved["timeline"])
    # Save and load: the JSON loads into the same plan, and the stored revision reads back the same after a restart.
    assert saved["revision"] == 1 and reloaded == saved
    assert Timeline.model_validate_json(json.dumps(saved["timeline"])).model_dump(mode="json") == saved["timeline"]
    assert problems(plan) == []
    # Exactly 30 s of 9:16 at 30 fps, tiled by the clips without gap or overlap, every cut on a frame.
    out, frame = plan.output, TICKS // 30
    assert (out.width, out.height, out.fps, out.duration) == (1080, 1920, 30, 30 * TICKS)
    assert plan.video[0].start == 0 and plan.video[-1].end == out.duration
    assert all(a.end == b.start for a, b in itertools.pairwise(plan.video))
    assert all(c.start % frame == 0 and c.end % frame == 0 for c in plan.video)
    assert sum(c.end - c.start for c in plan.video) == out.duration
    # Sources: the project's files by their digests, cut inside their own time, only from segments not rejected.
    assets = {asset.id: asset for asset in plan.assets}
    names = {media_id: name for name, media_id in ids.items()}
    for asset in plan.assets:
        assert asset.sha256 == hashlib.sha256(files[names[asset.id]]).hexdigest() and asset.bytes == len(files[names[asset.id]])
    usable = {c["id"]: c for c in moments["candidates"] if c["rejected"] is None}
    remapped = {effect.clip for effect in plan.effects if effect.kind == "speed"}  # ramped into the drop: 30 fps, no slow
    for clip in plan.video:
        candidate = usable[clip.candidate]
        normal = clip.index in remapped or clip.source_out - clip.source_in == clip.end - clip.start
        assert candidate["media_id"] == clip.asset and normal
        assert round(candidate["start_s"] * TICKS) <= clip.source_in and clip.source_out <= min(
            round(candidate["end_s"] * TICKS), assets[clip.asset].picture.end
        )
    used = {names[c.asset] for c in plan.video}
    assert len(used) >= 8 and all(a.asset != b.asset for a, b in itertools.pairwise(plan.video))
    # Rhythm: the music starts on a beat, every cut is on a beat but where none is near, and one cut is at the drop.
    music = plan.soundtrack
    assert (music.start, music.end, music.source_out - music.source_in) == (0, out.duration, out.duration)
    assert music.asset == ids["drums-120.m4a"] and music.tempo_bpm == pytest.approx(120, abs=0.5)
    beats = [m.t for m in plan.markers if m.kind in ("beat", "downbeat")]
    assert beats[0] == 0  # the music's first output beat is its in-point
    cuts = [m.t for m in plan.markers if m.kind == "cut"]
    drops = [m.t for m in plan.markers if m.kind == "drop"]
    assert cuts == [c.start for c in plan.video[1:]] and len(cuts) >= 15
    assert all(min(abs(cut - beat) for beat in beats) <= frame for cut in cuts)
    assert len(drops) == 1 and min(abs(drops[0] - cut) for cut in cuts) <= frame
    drop_clip = next(c for c in plan.video if abs(c.start - drops[0]) <= frame)
    assert "drop" in drop_clip.why and names[drop_clip.asset] in {"busy.mp4", "cells.mp4", "sweep.mp4"}
    quiet = [c.end - c.start for c in plan.video if c.end <= drops[0]]
    loud = [c.end - c.start for c in plan.video if c.start >= drops[0]]
    assert min(quiet) > max(loud)  # longer shots while the music is quiet, shorter once it drops
    # Reframe: a subject on the left or the right is followed there; a picture busy all over stays centred; a portrait
    # clip already has the output's shape. Every crop keeps the output's aspect ratio inside the picture.
    by_name: dict[str, list] = {}
    for clip in plan.video:
        by_name.setdefault(names[clip.asset], []).append(clip)
    assert all(c.reframe.mode == "tracked" and centre(c) < 0.35 for c in by_name["subject-left.mp4"])
    assert all(c.reframe.mode == "tracked" and centre(c) > 0.65 for c in by_name["subject-right.mp4"])
    assert all(c.reframe.mode == "centered" and centre(c) == pytest.approx(0.5) for c in by_name["busy.mp4"])
    assert all(c.reframe.mode == "full" for c in by_name["portrait.mp4"])
    # Sound: each clip's own sound under the music, the soundtrack fading out.
    assert all(c.audio_gain_db == (None if c.index in remapped else -18.0) for c in plan.video) and music.fade_out == TICKS
    # Renderable: FFmpeg cuts every clip's range from its original, cropped, to its exact number of frames, and plays
    # the soundtrack's range for the whole montage.
    for clip in (c for c in plan.video if c.index not in remapped):
        assert (
            abs(frames_rendered(receiver.output / KEY / names[clip.asset], plan, clip) - (clip.end - clip.start) // frame) <= 1
        )
    assert seconds_decoded(receiver.output / KEY / "drums-120.m4a", music.source_in, out.duration) == pytest.approx(
        30, abs=1 / 30
    )
    # Provenance: the director, its inputs and why.
    provenance = plan.provenance
    assert provenance.director == "director-6" and provenance.ranking["key"] == moments["key"]
    assert provenance.soundtrack["sha256"] == hashlib.sha256(files["drums-120.m4a"]).hexdigest()
    assert len(provenance.decisions) == 4 and all(clip.why for clip in plan.video)
    assert remapped and any(f.effect == "speed" and "30 fps" in f.reason for f in plan.fallbacks)
    # Another soundtrack, then another target: new revisions, the footage's analyses and ranking only read, the model
    # asked nothing; only the new soundtrack is analysed, and the first one's analysis is reused for the new target.
    assert other_music.status_code == 201 and other_music.json()["revision"] == 2
    assert square.status_code == 201 and square.json()["revision"] == 3
    assert reused == {"analysis": True, "ranking": True, "jobs": True, "prompts": True}
    assert len(music_files) == 1 and len(music_after_change) == 2 and music_after_change.items() >= music_files.items()
    assert music_after_target == music_after_change
    changed = Timeline.model_validate(other_music.json()["timeline"])
    assert changed.soundtrack.tempo_bpm == pytest.approx(100, abs=0.5) and changed.output.duration == 30 * TICKS
    assert changed.provenance.ranking == provenance.ranking and changed.provenance.key != provenance.key
    squared = Timeline.model_validate(square.json()["timeline"])
    assert (squared.output.width, squared.output.height, squared.output.duration) == (1080, 1080, 20 * TICKS)
    for clip in squared.video:
        crop, asset = clip.reframe.keyframes[0], next(a for a in squared.assets if a.id == clip.asset)
        assert crop.w * asset.width == pytest.approx(crop.h * asset.height, abs=1)
    # Refusals say why; nothing is saved for them, and the latest revision is the last plan.
    assert short.status_code == 422 and "shorter than the 40 s montage" in short.json()["detail"]
    assert not_music.status_code == 422 and "elsewhere" in not_music.json()["detail"]
    assert latest["revision"] == 3 and [r["revision"] for r in revisions] == [1, 2, 3]
    # Originals: never changed.
    for name, data_ in files.items():
        assert (receiver.output / KEY / name).read_bytes() == data_


@ffmpeg
@pytest.mark.parametrize(("picture_seconds", "delay"), [(3.2, 0), (1, 0), (3.2, 0.4)])
def test_studio_cuts_only_decodable_picture_when_original_audio_outlasts_video(tmp_path, receiver, picture_seconds, delay):
    clip = tmp_path / "unequal.mp4"
    music = tmp_path / "music.wav"
    _make(
        clip,
        "-itsoffset",
        str(delay),
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=s=160x90:r=30:d={picture_seconds}",
        "-f",
        "lavfi",
        "-i",
        "sine=d=6",
        "-fps_mode",
        "passthrough",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
    )
    _make(music, "-f", "lavfi", "-i", "sine=d=8")
    files = {path.name: path.read_bytes() for path in (clip, music)}
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            view = analysed(app, project_id)
            assert all(item["analysis"]["state"] == "succeeded" for item in view["media"]), view
            ids = {item["name"]: item["id"] for item in view["media"]}
            url = f"/api/montage/projects/{project_id}/timeline"
            response = app.post(url, json={"soundtrack": ids[music.name], "target": {"duration_s": 6}})
            assert response.status_code == 201, response.text
            saved = app.get(url).json()
            assert saved == response.json()
            # This same immutable asset can supply the soundtrack even though picture ends earlier.
            both = app.post(url, json={"soundtrack": ids[clip.name], "target": {"duration_s": 5}})
            assert both.status_code == 201, both.text
            dual = Timeline.model_validate(both.json()["timeline"])
            assert len(dual.assets) == 1 and dual.soundtrack.asset == dual.video[0].asset
            assert dual.assets[0].duration >= dual.soundtrack.source_out > dual.assets[0].picture.end
            assert seconds_decoded(clip, dual.soundtrack.source_in, 5 * TICKS) == pytest.approx(5, abs=1 / 30)
        plan = Timeline.model_validate(saved["timeline"])
        assert plan.output.duration == 6 * TICKS
        for timeline in (plan, dual):
            for shot in timeline.video:
                assert frames_rendered(clip, timeline, shot) == (shot.end - shot.start) // timeline.output.frame
                assert round(delay * TICKS) <= shot.source_in < shot.source_out <= round((delay + picture_seconds) * TICKS)
    finally:
        comfy.stop()


@ffmpeg
def test_older_cached_video_needs_an_explicit_analyze_before_directing_again(tmp_path, receiver):
    clip = tmp_path / "clip.mp4"
    _make(
        clip,
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=160x90:r=30:d=3",
        "-f",
        "lavfi",
        "-i",
        "sine=d=8",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
    )
    files = {clip.name: clip.read_bytes()}
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            item = analysed(app, project_id)["media"][0]
            base = f"/api/montage/projects/{project_id}"

            def request(duration):
                return {"soundtrack": item["id"], "target": {"duration_s": duration}}

            made = app.post(f"{base}/timeline", json=request(4))
            assert made.status_code == 201, made.text
            source = app.get(f"{base}/analysis").json()["sources"][0]
        # Simulate the prior on-disk manifest shape, then let a fresh Studio load it.
        manifest_path = tmp_path / "studio" / "analysis" / source["manifest"]
        manifest = json.loads(manifest_path.read_bytes())
        manifest["probe"]["video"].pop("bounds")
        manifest["stages"]["probe"]["key"] = "legacy-probe"
        legacy = manifest_path.with_name("manifest-legacy.json")
        legacy.write_text(json.dumps(manifest), encoding="utf-8")
        with sqlite3.connect(tmp_path / "studio" / "jobs.sqlite3") as db:
            db.execute(
                "UPDATE jobs SET record = json_set(record, '$.assets[0].path', ?) WHERE id = ?",
                ((Path(source["manifest"]).parent / legacy.name).as_posix(), item["analysis"]["job"]),
            )
        with studio(tmp_path, comfy.port, receiver) as app:
            assert app.get(base).json()["media"][0]["analysis"]["needs_picture_reprobe"]
            refused = app.post(f"{base}/timeline", json=request(5))
            assert refused.status_code == 422 and "Run Analyze" in refused.json()["detail"]
            assert app.get(f"{base}/timeline").json() == made.json()
            refreshed = analysed(app, project_id)["media"][0]["analysis"]
            assert refreshed["state"] == "succeeded" and refreshed["job"] != item["analysis"]["job"]
            replanned = app.post(f"{base}/timeline", json=request(5))
            assert replanned.status_code == 201 and replanned.json()["revision"] == 2
    finally:
        comfy.stop()


@ffmpeg
@pytest.mark.parametrize(
    ("pcm_length", "duration", "reason"),
    [(2, 0.01, "at least one frame"), (0.1, 1, "shorter than the 1 s montage")],
    ids=["sub_frame_target", "short_pcm"],
)
def test_studio_refuses_impossible_durations_without_saving_a_revision(tmp_path, receiver, pcm_length, duration, reason):
    originals = tmp_path / "originals"
    originals.mkdir()
    _make(originals / "clip.mp4", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=30", "-t", "2", "-c:v", "libx264")
    _make(originals / "music.wav", "-f", "lavfi", "-i", f"sine=f=440:r=22050:d={pcm_length}")
    files = {path.name: path.read_bytes() for path in originals.iterdir()}
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project_id = imported(app, receiver, files)
            view = analysed(app, project_id)
            assert all(item["analysis"]["state"] == "succeeded" for item in view["media"]), view
            music_id = next(item["id"] for item in view["media"] if item["name"] == "music.wav")
            base = f"/api/montage/projects/{project_id}"
            refused = app.post(f"{base}/timeline", json={"soundtrack": music_id, "target": {"duration_s": duration}})
            assert refused.status_code == 422, refused.text
            assert reason in refused.json()["detail"]
            assert app.get(f"{base}/timelines").json() == []
    finally:
        comfy.stop()


def synthetic_track(bpm: float, offset: float, drop: float, length: float, rate: int = 22050) -> np.ndarray:
    """A kick on every beat from `offset`, quiet until `drop`, then four times louder with a hat between the beats."""
    t = np.arange(int(length * rate)) / rate
    period = 60 / bpm
    since = np.where(t >= offset, (t - offset) % period, np.inf)
    kick = np.sin(2 * np.pi * 55 * t) * np.exp(-25 * since)
    hat = np.sin(2 * np.pi * 3000 * t) * np.exp(-80 * np.where(t >= offset, (t - offset + period / 2) % period, np.inf))
    loud = t >= drop
    return (np.where(loud, 0.7 * kick + 0.15 * hat, 0.15 * kick)).astype(np.float32)


@pytest.mark.parametrize(("bpm", "offset", "drop"), [(128.0, 0.2, 0.2 + 32 * 60 / 128), (96.0, 0.0, 20.0)])
def test_the_soundtrack_analysis_finds_its_tempo_beats_drop_and_energy(bpm, offset, drop):
    config = SoundtrackConfig()
    tempo, confidence, beats, drops = measure(synthetic_track(bpm, offset, drop, 40.0), config)
    period = 60 / bpm
    assert tempo == pytest.approx(bpm, abs=0.5) and confidence > 0.3
    errors = [abs((b.t - offset) - period * round((b.t - offset) / period)) for b in beats]
    assert max(errors) < 0.025 and len(beats) >= int((40 - offset) / period) - 2
    assert len(drops) == 1 and drops[0].t == pytest.approx(drop, abs=0.03) and drops[0].rise_db > 6
    assert max(b.energy for b in beats if b.t < drop - 0.1) < 0.2 and min(b.energy for b in beats if b.t > drop + 2) > 0.8
    assert sum(b.downbeat for b in beats) == pytest.approx(len(beats) / 4, abs=1)


def music(bpm: float | None, length: float, drop: float | None = None) -> SoundtrackAnalysis:
    """A soundtrack analysis with a steady beat (none for `bpm` None), quiet before `drop` and loud after."""
    period = 60 / bpm if bpm else None
    beats = (
        [
            Beat(
                t=round(i * period, 4),
                strength=1.0,
                energy=1.0 if drop is not None and i * period >= drop else 0.2,
                loudness_db=-12.0,
            )
            for i in range(int(length / period))
        ]
        if period
        else []
    )
    found = [Drop(t=drop, beat=round(drop / period), rise_db=12.0)] if drop is not None and period else []
    return SoundtrackAnalysis(
        key=f"music-{bpm}-{length}",
        sha256=hashlib.sha256(f"{bpm}{length}".encode()).hexdigest(),
        name="music.m4a",
        duration_s=length,
        tools={},
        config=SoundtrackConfig(),
        tempo_bpm=bpm,
        tempo_confidence=0.9 if bpm else 0.0,
        beats=beats,
        drops=found,
        energy=[],
        silent=False,
    )


def planned(sound: SoundtrackAnalysis, target: Target, config: DirectorConfig | None = None) -> Timeline:
    shots = [
        footage("one", [(0, 4, 1, 15.0), (4, 8, 2, 3.0)]),
        footage("two", [(0, 5, 3, 8.0)]),
        footage("three", [(0, 3, 4, 1.0)]),
    ]
    asset = soundtrack_asset("sound", sound.name, 1000, "audio", sound)
    return direct(shots, rank(shots), sound, asset, target, config)


@pytest.mark.parametrize(
    ("fps", "duration_s", "bpm"),
    [(30, 30.0, 120.0), (24, 7.3, 87.0), (25, 12.04, 140.0), (60, 3.0, 100.0), (30, 15.0, None)],
)
def test_a_timeline_covers_exactly_its_duration_at_any_rate_and_is_the_same_for_the_same_inputs(fps, duration_s, bpm):
    sound, target = music(bpm, 60.0, drop=20.0), Target(width=720, height=1280, fps=fps, duration_s=duration_s)
    plan = planned(sound, target)
    frame = TICKS // fps
    assert plan.output.duration == round(duration_s * fps) * frame
    assert [c.start for c in plan.video] == [0] + [c.end for c in plan.video[:-1]] and plan.video[
        -1
    ].end == plan.output.duration
    assert all(c.start % frame == 0 and c.end > c.start for c in plan.video) and problems(plan) == []
    assert all(c.end - c.start <= 4 * TICKS + frame for c in plan.video)  # no shot longer than max_shot_s (one frame of snap)
    if bpm is None:  # without a beat, even shots of at most 2 s
        lengths = {c.end - c.start for c in plan.video}
        assert max(lengths) <= 2 * TICKS and max(lengths) - min(lengths) <= frame
    again = planned(sound, target)
    assert again.model_dump_json() == plan.model_dump_json()
    assert planned(sound, target, DirectorConfig(calm_beats=8)).provenance.key != plan.provenance.key


@pytest.mark.parametrize(
    ("lands", "last_before"),
    [(13.0, 1.0), (12.5, 2.5)],  # 1 s after a cut: the shot is cut short; 0.5 s after: the shot is held to the drop
)
def test_a_drop_opens_a_shot_even_off_the_bar_grid_and_gets_the_liveliest_segment(lands, last_before):
    # The music starts so the drop lands off the 4-beat grid the quiet part is cut on (every 2 s at 120 BPM).
    plan = planned(music(120.0, 60.0, drop=20.0), Target(), DirectorConfig(drop_at=lands / 30))
    drop = next(m.t for m in plan.markers if m.kind == "drop")
    assert drop == lands * TICKS
    landing = next(c for c in plan.video if c.start == drop)
    assert landing.why.startswith("on the drop") and landing.candidate == "one@0.000"  # the liveliest segment
    before = [c.end - c.start for c in plan.video if c.end <= drop]
    assert before[:-1] and set(before[:-1]) == {2 * TICKS}  # quiet: 4 beats a shot, then one that ends on the drop
    assert before[-1] == last_before * TICKS


def test_director_splits_slots_to_fit_non_frame_aligned_segments():
    shots = [footage("short", [(0, 1.025, 1, 15.0)])]
    ranking = rank(shots)
    assert ranking.candidates[0].rejected is None
    sound = music(60 / 0.508333, 10.0)
    plan = direct(shots, ranking, sound, soundtrack_asset("sound", sound.name, 1000, "audio", sound), Target(duration_s=6))
    assert plan.output.duration == sum(c.end - c.start for c in plan.video) == 180_000
    assert all(0 <= c.source_in < c.source_out <= 30_750 for c in plan.video)
    assert all(0 < c.end - c.start <= 30 * plan.output.frame for c in plan.video)
    assert 61 * plan.output.frame in {c.end for c in plan.video}  # original beat cut survives


def test_director_refuses_when_no_segment_can_fill_one_output_frame():
    shots = [footage("short", [(0, 1.025, 1, 15.0)])]
    ranking = rank(shots)
    assert ranking.candidates[0].rejected is None
    # The ranked segment may end after the last presented picture, e.g. when the container outlasts video.
    shots[0].manifest.probe.video.bounds.end = 0.025
    sound = music(None, 10.0)
    with pytest.raises(DirectorError, match="one output frame"):
        direct(shots, ranking, sound, soundtrack_asset("sound", sound.name, 1000, "audio", sound), Target(duration_s=6))


def test_director_refuses_a_project_without_bounded_picture_sources():
    shots = [footage("unmeasured", [(0, 4, 1, 15.0)])]
    shots[0].manifest.probe.video.width = None
    sound = music(None, 10.0)
    with pytest.raises(DirectorError, match="No usable segment"):
        direct(shots, rank(shots), sound, soundtrack_asset("sound", sound.name, 1000, "audio", sound), Target(duration_s=6))


def test_a_soundtrack_shorter_than_the_montage_is_refused():
    with pytest.raises(DirectorError, match="shorter than the 30 s montage"):
        planned(music(120.0, 20.0), Target())


def test_a_broken_timeline_is_refused_with_every_rule_it_breaks():
    good = planned(music(120.0, 60.0, drop=20.0), Target()).model_dump(mode="json")
    broken = json.loads(json.dumps(good))
    broken["video"][1]["start"] += 1000  # a gap after the first clip
    broken["video"][2]["source_out"] = broken["video"][2]["source_in"] + 10**9  # far past the source's end
    broken["video"][3]["reframe"]["keyframes"][0]["x"] = 0.9  # the crop leaves the picture
    broken["soundtrack"]["end"] += 30000  # past the output's end
    with pytest.raises(ValueError) as refused:
        Timeline.model_validate(broken)
    message = str(refused.value)
    for rule in (
        f"clip 1 starts at {good['video'][1]['start'] + 1000}",
        "clip 2 plays",
        "clip 2 cuts outside",
        "clip 3's crop at 0 leaves",
        "the soundtrack [",
    ):
        assert rule in message, (rule, message)
    assert Timeline.model_validate(good).model_dump(mode="json") == good


@pytest.mark.parametrize(
    ("section", "field", "value", "message"),
    [
        ("output", "fps", 30_001, "ticks per frame"),
        ("output", "fps", 29, "ticks per frame"),
        ("picture bounds", "end", 1, "cuts outside"),
        ("picture bounds", "start", 3 * TICKS, "cuts outside"),
        ("picture", "width", None, "no positive display dimensions"),
        ("picture", "height", 0, "no positive display dimensions"),
        ("music asset", "duration", None, "no positive source duration"),
        ("music asset", "duration", 0, "no positive source duration"),
        ("soundtrack", "gain_db", math.inf, "finite"),
        ("clip", "audio_gain_db", -math.inf, "finite"),
        ("reframe", "confidence", math.nan, "finite"),
        ("soundtrack", "tempo_bpm", math.nan, "finite"),
    ],
)
def test_timeline_load_requires_renderable_source_metadata_and_values(section, field, value, message):
    plan = planned(music(120.0, 60.0), Target()).model_dump(mode="json")
    clip = plan["video"][0]
    by_id = {a["id"]: a for a in plan["assets"]}
    sections = {
        "output": plan["output"],
        "picture": by_id[clip["asset"]],
        "picture bounds": by_id[clip["asset"]]["picture"],
        "music asset": by_id[plan["soundtrack"]["asset"]],
        "soundtrack": plan["soundtrack"],
        "clip": clip,
        "reframe": clip["reframe"],
    }
    if section == "clip":
        by_id[clip["asset"]]["audio"] = True  # this isolates invalid gain from a missing audio stream
    sections[section][field] = value
    with pytest.raises(ValueError, match=message):
        Timeline.model_validate_json(json.dumps(plan))


if __name__ == "__main__":  # pragma: no cover - make the fixture for a live run: python test_director.py <folder>
    made = director_fixtures(Path(sys.argv[1]))
    print({name: len(data) for name, data in made.items()})
