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
"""Effects: planned by the director against the music it measured, validated by the timeline, and drawn by the
renderer's own FFmpeg commands on sources made here, whose pixels say what was drawn: a luma ramp tells which source
time each output frame shows, a white square how far the framing zoomed, a white line where a layer moved."""

import asyncio
import json
import subprocess
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from test_director import music, synthetic_track
from test_moments import footage
from test_montage import ffmpeg

from bundle.studio import render
from bundle.studio.analysis import Attention, AudioSignals, AudioStream, Glance
from bundle.studio.director import DirectorConfig, Target, direct, soundtrack_asset
from bundle.studio.effects import EffectsConfig
from bundle.studio.moments import rank
from bundle.studio.render import PROFILES, Acceleration, Grade, Transition, plan_units, unit_argv
from bundle.studio.soundtrack import SoundtrackConfig, measure
from bundle.studio.timeline import TICKS, Speed, Timeline, problems

RUN = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
SHA = "a" * 64


def moving(media_id: str, scenes: list, fps: float = 30.0, size: tuple[int, int] = (1280, 720), pan=None):
    """`footage` of `scenes`, at `fps` and `size`, its camera moving by `pan(t)` (frame fractions per sample)."""
    item = footage(media_id, scenes)
    seed = int.from_bytes(media_id.encode(), "big") % 2**32  # a picture of its own: no file is the copy of another
    item = replace(item, fingerprints=np.random.default_rng(seed).integers(0, 255, item.fingerprints.shape, dtype=np.uint8))
    video = item.manifest.probe.video
    video.fps, (video.width, video.height) = fps, size
    item.manifest.probe.audio = AudioStream(codec="aac", channels=2, sample_rate=48000)  # it has sound
    item.manifest.audio = AudioSignals(rate=16000, window_s=0.5, windows=[], silent=False, rms_db=-20.0)
    for sample in item.manifest.signals.samples:
        sample.pan = pan(sample.t) if pan else None
    # A sure subject drifting across the picture, for the director to follow.
    glances = [Glance(t=s.t, x=0.3 + 0.05 * s.t, y=0.5, spread=0.1, confidence=0.9) for s in item.manifest.signals.samples]
    item.manifest.attention = Attention(fps=4, samples=glances)
    return item


def on_marker(kind: str, t: int, plan: Timeline) -> bool:
    """Whether `t` is the frame nearest a measured `kind` (a beat cue takes a downbeat too)."""
    kinds = {kind, "downbeat"} if kind == "beat" else {kind}
    return any(m.kind in kinds and abs(m.t - t) <= plan.output.frame / 2 for m in plan.markers)


def with_downbeats(sound):
    for index, beat in enumerate(sound.beats):
        beat.downbeat = index % 4 == 0
    return sound


def plan_of(shots, sound, target=None, effects=None, title=None) -> Timeline:
    asset = soundtrack_asset("sound", sound.name, 1000, "audio", sound)
    config = DirectorConfig(effects=effects or EffectsConfig())
    return direct(shots, rank(shots), sound, asset, target or Target(duration_s=30), config, title and title.split())


def festival(fps: float = 60.0, size=(1280, 720)) -> list:
    return [
        moving("one", [(0, 4, 1, 15.0), (4, 8, 2, 3.0)], fps, size),
        moving("two", [(0, 5, 3, 8.0)], 30.0, size),
        moving("three", [(0, 3, 4, 1.0)], 30.0, size),
    ]


def test_effects_land_on_the_measured_beats_downbeats_and_drop_and_the_plan_is_stable():
    sound = with_downbeats(music(120.0, 60.0, drop=20.0))
    plan = plan_of(festival(), sound, title="Summer Fest 2026")
    markers = {(m.kind, m.t) for m in plan.markers}
    cuts = {clip.start for clip in plan.video[1:]}
    drop = next(m.t for m in plan.markers if m.kind == "drop")
    kinds = [effect.kind for effect in plan.effects]
    assert {"speed", "zoom", "flash", "title"} <= set(kinds) and problems(plan) == []
    for effect in plan.effects:  # every cue is a measured moment of the music the montage plays
        assert effect.cue is None or (effect.cue.kind, effect.cue.t) in markers, effect
    flash = next(e for e in plan.effects if e.kind == "flash")
    assert flash.t == drop and drop in cuts
    speeds = {plan.video[e.clip].start: e for e in plan.effects if isinstance(e, Speed)}
    slow = speeds[drop]  # the drop's shot (60 fps) opens at half speed, for two beats, and ramps back
    rate = [(b.s - a.s) / (b.t - a.t) for a, b in zip(slow.keys, slow.keys[1:], strict=False)]
    held = min(2 * 15000, (plan.video[slow.clip].end - drop) // 2000 * 1000)  # two beats, at most half the shot
    assert rate[0] == 0.5 and slow.keys[1].t - drop == held and rate[-1] == 1.0 and rate == sorted(rate)
    assert plan.video[slow.clip].audio_gain_db is None and len(plan.video[slow.clip].reframe.keyframes) == 1
    normal = [c for c in plan.video if c.index not in {e.clip for e in speeds.values()}]
    assert {c.audio_gain_db for c in normal} == {-18.0}  # only a remapped shot is muted...
    assert all(c.reframe.mode == "tracked" and len(c.reframe.keyframes) > 1 for c in normal)  # ...and holds its framing
    into = next(e for e in speeds.values() if plan.video[e.clip].end == drop)  # the shot before speeds up into it
    rates = [(b.s - a.s) / (b.t - a.t) for a, b in zip(into.keys, into.keys[1:], strict=False)]
    assert rates[0] == 1.0 and rates[-1] == 1.5 and into.keys[-1].t == drop and into.cue.t == drop
    throughs = [e for e in plan.effects if e.kind == "zoom" and e.why.startswith("seamless")]
    assert throughs and all(e.cue.t in cuts and ("downbeat", e.cue.t) in markers for e in throughs)
    pulses = [e for e in plan.effects if e.kind == "zoom" and e.why.startswith("a pulse")]
    assert pulses and all(e.cue.t > drop and e.keys[0].t == e.cue.t for e in pulses)  # only where the music is loudest
    assert not {e.cue.t for e in pulses} & {e.cue.t for e in throughs}
    title = next(e for e in plan.effects if e.kind == "title")
    assert [w.text for w in title.words] == ["Summer", "Fest", "2026"] and title.end <= drop
    assert all(("beat", w.t) in markers or ("downbeat", w.t) in markers for w in title.words)
    again = plan_of(festival(), sound, title="Summer Fest 2026")
    assert again.model_dump_json() == plan.model_dump_json()
    assert plan_of(festival(), sound).provenance.key != plan.provenance.key  # the title is part of the key
    assert Timeline.model_validate_json(plan.model_dump_json()) == plan


def test_inputs_that_do_not_fit_an_effect_keep_the_conventional_picture_and_say_why():
    sound = with_downbeats(music(120.0, 60.0, drop=20.0))
    thirty = plan_of(festival(fps=30.0), sound)  # no source has the frames for slow motion
    assert not [e for e in thirty.effects if isinstance(e, Speed) and thirty.video[e.clip].start == 20 * 30000 - 0]
    assert any(f.effect == "speed" and "30 fps has no frames" in f.reason for f in thirty.fallbacks)
    small = plan_of(festival(size=(320, 180)), sound)  # magnified 10x already: no zoom of any kind
    assert not [e for e in small.effects if e.kind == "zoom"]
    assert any(f.effect == "zoom" and "output pixels per source pixel" in f.reason for f in small.fallbacks)
    beatless = plan_of(festival(), music(None, 60.0), title="Night")
    assert not [e for e in beatless.effects if e.kind in ("flash", "speed")]
    assert {f.effect for f in beatless.fallbacks} >= {"flash", "title"}  # no drop to flash; the words every 0.5 s
    title = next(e for e in beatless.effects if e.kind == "title")
    assert title.words[0].t == 15000 and title.cue is None
    plain = plan_of(festival(), sound, effects=EffectsConfig(enabled=False), title="Night")
    assert plain.effects == [] and all(clip.match is None for clip in plain.video)
    assert all(problems(p) == [] for p in (thirty, small, beatless, plain))


def test_a_motion_matched_cut_starts_where_the_camera_keeps_moving_the_same_way():
    right = lambda t: (0.01, 0.0)  # noqa: E731
    turning = lambda t: (-0.01, 0.0) if t < 2 else (0.01, 0.0)  # noqa: E731
    shots = [moving("pans", [(0, 4, 1, 10.0)], pan=right), moving("turns", [(0, 4, 2, 10.0)], pan=turning)]
    sound = with_downbeats(music(120.0, 60.0))
    plan = plan_of(shots, sound, Target(duration_s=12))
    following = [c for p, c in zip(plan.video, plan.video[1:], strict=False) if c.asset == "turns" and p.asset == "pans"]

    def opens_right(clip) -> bool:  # every camera move in its first half second goes right, as the last shot's did
        return all(turning(i / 4)[0] > 0 for i in range(32) if clip.source_in <= i / 4 * TICKS < clip.source_in + TICKS / 2)

    assert following and all(c.match == 1.0 and opens_right(c) for c in following)
    assert all("motion-matched" in c.why for c in following)
    unmatched = plan_of(shots, sound, Target(duration_s=12), effects=EffectsConfig(enabled=False))
    assert any(c.asset == "turns" and not opens_right(c) for c in unmatched.video)  # the rule moved those cuts


def _effects_broken(plan: Timeline, change) -> str:
    data = json.loads(plan.model_dump_json())
    change(data)
    with pytest.raises(ValueError) as refused:
        Timeline.model_validate(data)
    return str(refused.value)


@pytest.mark.parametrize(
    ("change", "rule"),
    [
        (lambda d, s: s["keys"][-1].update(s=s["keys"][-1]["s"] + 1), "does not run from the clip's start"),
        (lambda d, s: s["keys"][1].update(s=s["keys"][0]["s"] + 1), "outside 0.25-4.0x"),
        (lambda d, s: d["video"][s["clip"]].update(audio_gain_db=-18.0), "would desynchronise"),
        (
            lambda d, s: d["effects"].append({"kind": "flash", "t": d["output"]["duration"], "frames": 3, "strength": 0.3}),
            "is not a frame",
        ),
        (
            lambda d, s: d["effects"].append(
                {"kind": "zoom", "clip": 0, "keys": [{"t": 0, "scale": 1}, {"t": 10**9, "scale": 1.2}]}
            ),
            "leaves clip 0",
        ),
        (lambda d, s: d["effects"].append({"kind": "parallax", "clip": 0, "depth": 0.03}), "not a still"),
        (
            lambda d, s: d["effects"].append(
                {"kind": "zoom", "clip": 0, "keys": [{"t": 0, "scale": 2.0}, {"t": 1000, "scale": 1}]}
            ),
            "less than or equal to 1.5",
        ),
        (
            lambda d, s: d["effects"].append({"kind": "title", "words": [{"text": "a:b", "t": 0}], "end": 3000}),
            "not one printable word",
        ),
        (
            lambda d, s: d["effects"].append(
                {"kind": "title", "words": [{"text": "a", "t": 2000}, {"text": "b", "t": 1000}], "end": 3000}
            ),
            "rising frames",
        ),
        (lambda d, s: d.update(version=2), "a version 2 timeline has no effects"),
    ],
)
def test_a_timeline_refuses_effects_that_break_its_rules(change, rule):
    plan = plan_of(festival(), with_downbeats(music(120.0, 60.0, drop=20.0)))

    def apply(data):
        speed = next(e for e in data["effects"] if e["kind"] == "speed")
        change(data, speed)

    assert rule in _effects_broken(plan, apply)


def test_the_soundtrack_analysis_measures_the_beats_the_effects_are_cued_to():
    """The drop and the downbeats the effects use are measured from sound, within a frame of where they were planted."""
    tempo, _, beats, drops = measure(synthetic_track(120.0, 0.0, 16.0, 40.0), SoundtrackConfig())
    assert abs(tempo - 120) < 0.5 and abs(drops[0].t - 16.0) < 1 / 30
    assert max(abs(b.t - round(b.t * 2) / 2) for b in beats) < 1 / 30


# The renderer's commands, run on sources whose pixels measure what they drew


def _timeline(
    kind: str, size: tuple[int, int], frames: int, effects: list, source_out: int | None = None, fps: float = 60.0
) -> Timeline:
    """One clip of `frames` output frames (30 fps, 360x640) over a source of `kind` and `size`, centred, muted."""
    width, height = size
    crop_w = height * 9 / 16 / width
    asset = {"id": "src", "name": "src", "sha256": SHA, "bytes": 1, "kind": kind, "width": width, "height": height}
    if kind == "video":
        asset["picture"] = {"start": 0, "end": 8 * TICKS}
    length = frames * 1000
    clip = {
        "index": 0,
        "asset": "src",
        "source_in": 0,
        "source_out": length if source_out is None else source_out,
        "start": 0,
        "end": length,
        "reframe": {
            "mode": "centered",
            "keyframes": [{"t": 0, "x": (1 - crop_w) / 2, "y": 0, "w": crop_w, "h": 1}],
            "reason": "test",
        },
    }
    if kind == "image":
        clip["source_out"] = 0
    provenance = {
        "director": "test",
        "key": "k",
        "config": {},
        "ranking": {},
        "analyses": {},
        "soundtrack": {},
        "decisions": [],
    }
    return Timeline.model_validate(
        {
            "output": {"width": 360, "height": 640, "fps": 30, "duration": length},
            "assets": [asset],
            "video": [clip],
            "effects": effects,
            "provenance": provenance,
        }
    )


def _drawn(tmp: Path, timeline: Timeline, source: Path, font: str | None = None) -> np.ndarray:
    """The unit the renderer's command makes of the timeline's clip: each frame's luma plane (frames x 640 x 360)."""
    cpu = Acceleration(ffmpeg="test")
    unit = plan_units(timeline, PROFILES["final"], Grade(), Transition(), cpu, font)[0]
    target = tmp / "unit.mov"
    argv = unit_argv(unit, timeline.video[0], timeline.assets[0], source, target, Grade(), PROFILES["final"], cpu)
    subprocess.run(argv, check=True, capture_output=True)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(target), "-f", "rawvideo", "-"], check=True, capture_output=True)
    planes = np.frombuffer(raw.stdout, np.uint8).reshape(-1, 640 * 360 * 3 // 2)  # yuv420p, as encoded
    return planes[:, : 640 * 360].reshape(-1, 640, 360).astype(float)


@ffmpeg
def test_a_speed_ramp_shows_each_output_frame_at_the_source_time_its_keys_give(tmp_path):
    source = tmp_path / "ramp.mp4"  # 60 fps; its luma is 16 + 50 per second of source time
    graph = "color=s=1280x720:r=60:d=4,format=yuv420p,geq=lum='16+50*T':cb=128:cr=128"
    subprocess.run(
        [*RUN, "-f", "lavfi", "-i", graph, "-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv420p", str(source)], check=True
    )
    keys = [{"t": 0, "s": 0}, {"t": 30000, "s": 15000}, {"t": 60000, "s": 45000}]  # 0.5x for 1 s, then 1x for 1 s
    frames = _drawn(tmp_path, _timeline("video", (1280, 720), 60, [{"kind": "speed", "clip": 0, "keys": keys}], 45000), source)
    shown = (frames.mean(axis=(1, 2)) - 16) / 50  # the source second each frame shows
    expected = np.array([n / 30 * 0.5 if n < 30 else 0.5 + (n - 30) / 30 for n in range(60)])
    assert len(shown) == 60 and np.abs(shown - expected).max() < 0.03
    slow, normal = np.diff(shown[2:28]).mean(), np.diff(shown[32:58]).mean()
    assert abs(slow - 1 / 60) < 0.003 and abs(normal - 1 / 30) < 0.003


@ffmpeg
def test_a_zoom_eases_the_framing_about_its_centre_and_a_flash_lifts_then_falls_on_its_frame(tmp_path):
    source = tmp_path / "square.png"  # a white square of 200 px, centred on black
    subprocess.run(
        [
            *RUN,
            "-f",
            "lavfi",
            "-i",
            "color=black:s=1280x720,drawbox=x=540:y=260:w=200:h=200:c=white:t=fill",
            "-frames:v",
            "1",
            str(source),
        ],
        check=True,
    )
    zoom = {"kind": "zoom", "clip": 0, "keys": [{"t": 0, "scale": 1.0}, {"t": 30000, "scale": 1.5}]}
    flash = {"kind": "flash", "t": 45000, "frames": 6, "strength": 0.5}
    frames = _drawn(tmp_path, _timeline("image", (1280, 720), 60, [zoom, flash]), source)
    widths = [(frame[320] > 128).sum() for frame in frames]  # the square across the middle row
    base = widths[0]  # 200 source px of the 405 framed: 178 output px
    assert abs(base - 200 * 360 / 405) <= 2
    assert abs(widths[15] / base - 1.25) < 0.02 and abs(widths[30] / base - 1.5) < 0.02  # smoothstep: halfway at half
    assert widths[8] / base < 1.125 and abs(widths[59] - widths[30]) <= 1  # eased in; held after the last key
    dark = [frame[:100].mean() for frame in frames]  # black above the square: only the flash lifts it
    assert dark[44] < 20 and dark[45] > 100 and dark[47] < dark[46] < dark[45] and dark[51] < 20


@ffmpeg
def test_a_parallax_still_moves_its_layers_apart_and_a_title_draws_its_words_on_their_frames(tmp_path):
    source = tmp_path / "line.png"  # a landscape still with a white vertical line at its centre
    subprocess.run(
        [
            *RUN,
            "-f",
            "lavfi",
            "-i",
            "color=0x203040:s=1280x720,drawbox=x=636:y=0:w=8:h=720:c=white:t=fill",
            "-frames:v",
            "1",
            str(source),
        ],
        check=True,
    )
    font, found = asyncio.run(render.probe_font())
    assert font is not None, found
    layers = {"kind": "parallax", "clip": 0, "depth": 0.05}
    title = {"kind": "title", "words": [{"text": "SUMMER", "t": 10000}, {"text": "FEST", "t": 20000}], "end": 50000}
    timeline = _timeline("image", (1280, 720), 60, [layers, title])
    frames = _drawn(tmp_path, timeline, source, font)
    front = [int(np.argmax(frame[330])) for frame in frames]  # the still's line, through the still below the title
    back = [int(np.argmax(frame[60])) for frame in frames]  # its blurred copy's, above the still
    assert front == sorted(front, reverse=True) and back == sorted(back, reverse=True)  # both pass the same way...
    assert abs(front[0] - front[-1] - 2 * 0.05 * 360) <= 2 and abs(back[0] - back[-1] - 0.05 * 360) <= 2  # ...near faster
    block = [np.delete(frame[170:290], range(150, 215), axis=1) for frame in frames]  # the title's, beside the line
    lit = [(rows >= 230).sum() for rows in block]
    assert lit[9] == 0 and lit[13] > 200 and lit[25] > lit[13] and lit[55] == 0  # words on their frames, gone at the end
    untitled = plan_units(timeline, PROFILES["final"], Grade(), Transition(), Acceleration(ffmpeg="test"), None)[0]
    assert "title" not in untitled.spec["effects"]  # without a font the title is left out (the render records why)


# Through the shipped site: import, analyse, direct with a title, render


def _festival_files(folder: Path) -> dict[str, bytes]:
    """Two moving 1280x720 clips (one at 60 fps) with their own sound, a landscape photo, a thumbnail too small to
    animate, and a 12 s drum track at 120 BPM that drops at 4 s."""
    from test_director import track_expression

    folder.mkdir(parents=True, exist_ok=True)
    sound = ["-f", "lavfi", "-i", "sine=f=330:r=48000:d=4,volume=0.1"]
    encode = ["-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac"]
    crowd = "testsrc2=s=1280x720:r=60:d=4,hue=h=60*t"
    street = "color=c=0x305070:s=1280x720:r=30:d=4[bg];testsrc=s=320x320:r=30[b];[bg][b]overlay=x='100+200*t':y=200:shortest=1"
    subprocess.run([*RUN, "-f", "lavfi", "-i", crowd, *sound, *encode, str(folder / "crowd.mp4")], check=True)
    subprocess.run([*RUN, "-f", "lavfi", "-i", street, *sound, *encode, str(folder / "street.mp4")], check=True)
    subprocess.run([*RUN, "-f", "lavfi", "-i", "testsrc=s=1280x720", "-frames:v", "1", str(folder / "photo.png")], check=True)
    subprocess.run([*RUN, "-f", "lavfi", "-i", "rgbtestsrc=s=160x90", "-frames:v", "1", str(folder / "thumb.png")], check=True)
    beat = f"aevalsrc='{track_expression(120.0, 0.0, 4.0)}':s=48000:d=12"
    subprocess.run([*RUN, "-f", "lavfi", "-i", beat, "-c:a", "aac", "-b:a", "128k", str(folder / "beat.m4a")], check=True)
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir())}


def _luma(path: Path) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo", "-"], check=True, capture_output=True
    ).stdout
    planes = np.frombuffer(raw, np.uint8).reshape(-1, 640 * 360 * 3 // 2)
    return planes[:, : 640 * 360].reshape(-1, 640, 360).astype(float)


@ffmpeg
def test_a_directed_montage_renders_its_effects_on_the_music_and_records_what_fell_back(tmp_path, receiver, monkeypatch):
    from test_analysis import KEY, LINK, MODEL, FakeComfy, analysed, imported, studio
    from test_render import _finished, _probe, _render_record

    files = _festival_files(tmp_path / "originals")
    receiver.offer(KEY, files, LINK)
    comfy = FakeComfy(tmp_path / "comfy-output", [MODEL])
    try:
        with studio(tmp_path, comfy.port, receiver) as app:
            project = imported(app, receiver, files)
            view = analysed(app, project)
            beat = next(item["id"] for item in view["media"] if item["name"] == "beat.m4a")
            url = f"/api/montage/projects/{project}"
            refused = app.post(f"{url}/timeline", json={"soundtrack": beat, "title": "a:b"})
            body = {"soundtrack": beat, "target": {"duration_s": 6}, "title": "Summer Fest"}
            directed = app.post(f"{url}/timeline", json=body)
            assert directed.status_code == 201, directed.text
            plan = Timeline.model_validate(directed.json()["timeline"])
            request = {"revision": 1, "profile": "preview", "acceleration": "cpu", "grade": Grade().model_dump()}
            titled = _finished(app, app.post(f"{url}/renders", json=request).json()["id"], 180)
            record = _render_record(app, titled)
            video = tmp_path / "titled.mp4"
            video.write_bytes(app.get(f"/api/jobs/{titled['id']}/assets/0").content)
        monkeypatch.setattr(render, "probe_font", lambda: asyncio.sleep(0, (None, "no title: this host has no font")))
        with studio(tmp_path, comfy.port, receiver) as app:  # a host without the title's font
            receiver.restart()
            bare = _finished(app, app.post(f"{url}/renders", json=request).json()["id"], 180)
            fallen = _render_record(app, bare)
            plain = tmp_path / "plain.mp4"
            plain.write_bytes(app.get(f"/api/jobs/{bare['id']}/assets/0").content)
    finally:
        comfy.stop()
    assert refused.status_code == 422 and "a title is one to six words" in refused.text
    assert titled["state"] == bare["state"] == "succeeded"
    flash = next(e for e in plan.effects if e.kind == "flash")
    title = next(e for e in plan.effects if e.kind == "title")
    assert on_marker("drop", flash.t, plan) and [w.text for w in title.words] == ["Summer", "Fest"]
    assert all(e.cue is None or on_marker(e.cue.kind, e.cue.t, plan) for e in plan.effects)
    assert all(on_marker("beat", w.t, plan) for w in title.words)
    assert record["effects"] == [e.model_dump(mode="json") for e in plan.effects]
    assert record["fallbacks"] == [f.model_dump(mode="json") for f in plan.fallbacks]
    assert any(f.effect == "parallax" and "thumb.png" in f.reason for f in plan.fallbacks) or "thumb" not in str(
        [a.name for a in plan.assets]
    )  # the thumbnail, when cast, keeps its framing
    facts = _probe(video)
    picture, sound = facts["streams"]
    assert (int(picture["nb_read_packets"]), picture["width"], picture["height"]) == (180, 360, 640)
    assert abs(float(sound["duration"]) - 6.0) < 0.05 and abs(float(facts["format"]["duration"]) - 6.0) < 0.05
    frames, bare_frames = _luma(video), _luma(plain)
    at = flash.t // plan.output.frame
    assert frames[at].mean() - frames[at - 1].mean() > 40  # the drop's frame flashes...
    assert abs(frames[at + flash.frames + 2].mean() - bare_frames[at + flash.frames + 2].mean()) < 1  # ...and recovers
    first, end = title.words[0].t // plan.output.frame, title.end // plan.output.frame
    words = [(np.abs(frames[n] - bare_frames[n]) > 40).sum() for n in range(len(frames))]
    assert words[first - 1] < 30 and words[first + 3] > 300 and words[end + 1] < 30  # drawn from its beat to its end
    assert not [e for e in fallen["effects"] if e["kind"] == "title"]
    assert fallen["fallbacks"][-1] == {"effect": "title", "clip": None, "reason": "no title: this host has no font"}
    assert sorted((p.name, p.read_bytes()) for p in receiver.output.rglob("*") if p.is_file()) == sorted(files.items())
