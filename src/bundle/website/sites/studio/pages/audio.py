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

"""The audio section: the DJ library with two practice decks, a track's page, export, radio, and their API.

A request names a track by its id in the library; the file it stands for is never taken from, or told to, a page.
"""

from typing import Annotated

import httpx
from fastapi import BackgroundTasks, Body, Depends, Query, Request, WebSocket
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.requests import HTTPConnection

from bundle.core.data import Data, Field
from bundle.studio.audio import AudioError, AudioService, Cue
from bundle.studio.audio.coach import Check
from bundle.studio.audio.discogs import Filed
from bundle.studio.audio.downloads import MOST, MOST_WAITING, videos
from bundle.studio.audio.exports import FILE, PREPARED, file_name
from bundle.studio.audio.library import AudioConflict, Chosen, Seed
from bundle.studio.audio.pipeline import Item, Step
from bundle.studio.audio.spotify import Page, SpotifyError
from bundle.studio.audio.waves import Block
from bundle.website.core.security import SELF_ONLY_CSP
from bundle.website.core.templating import PageModule, base_context

from .origin import refuse_cross_site, same_origin
from .stream import stream

# Spotify's own player sits in the page as a frame; none of its code runs in Studio.
LINK_TEXT_LIMIT = 10_000
PREFIX = "/audio"
CONTENT_SECURITY_POLICY = SELF_ONLY_CSP.replace("frame-src 'self'", "frame-src 'self' https://open.spotify.com").replace(
    "img-src 'self'", "img-src 'self' https://*.spotifycdn.com https://*.scdn.co"
)
COVER_KEPT = {"Cache-Control": "private, max-age=86400"}
page = PageModule(__file__, "Audio", slug="audio")
guarded = [Depends(refuse_cross_site)]
LOOPBACK = ("127.0.0.1", "localhost", "::1")


class CuesRequest(Data):
    cues: list[Cue] = Field(max_length=64)


class EditRequest(Data):
    blocks: list[Block] = Field(min_length=1, max_length=400)
    name: str = Field(default="", max_length=120)


class StyleRequest(Data):
    style: str | None = Field(max_length=40)  # None: what Studio found by itself


class ArtistLookup(Data):
    name: str = Field(min_length=1, max_length=100, pattern=r"\S")


class ArtistExpansion(Data):
    artist: str = Field(min_length=1, max_length=180)


class MixRequest(Data):
    artists: list[str] = Field(min_length=1, max_length=8)
    new: float = Field(default=0.5, ge=0, le=1)  # how much of it is music not in the library
    count: int = Field(default=30, ge=5, le=100)
    new_artists: float = Field(default=0.5, ge=0, le=1)  # fraction of new songs by unfamiliar artists
    first: str | None = Field(default=None, max_length=80)  # the song it starts with


class PlaylistRequest(Data):
    name: str = Field(min_length=1, max_length=100)
    tracks: list[Annotated[str, Field(pattern=r"^[0-9A-Za-z]{22}$")]] = Field(min_length=1, max_length=100)


class SimilarRequest(Data):
    songs: list[Seed] = Field(min_length=1, max_length=8)
    count: int = Field(default=30, ge=5, le=60)
    new: float = Field(default=0.5, ge=0, le=1)  # how much of it is music not in the library


class CrateRequest(Data):
    name: str = Field(min_length=1, max_length=100)
    about: str = Field(default="", max_length=300)
    songs: list[Chosen] = Field(min_length=1, max_length=100)
    file: str = Field(default=FILE, max_length=100)  # the XML library for rekordbox


class ExportRequest(Data):
    playlists: list[str] = Field(default=[PREPARED], min_length=1, max_length=200)
    file: str = Field(default=FILE, max_length=100)


class DownloadRequest(Data):
    links: str = Field(min_length=1, max_length=LINK_TEXT_LIMIT)  # any text with links to videos in it
    video: bool = True  # the picture as MP4
    sound: bool = True  # the sound as MP3


class ListRequest(Data):
    """A Spotify playlist to take to rekordbox."""

    playlist: str = Field(max_length=80)
    name: str = Field(min_length=1, max_length=100)
    file: str = Field(default=FILE, max_length=100)
    auto: bool = True


class GetRequest(Data):
    links: str = Field(min_length=1, max_length=LINK_TEXT_LIMIT)  # any text with links to videos the owner may download
    video: bool = True  # keep the MP4 beside the MP3
    file: str = Field(default=FILE, max_length=100)  # for rekordbox, where a new list starts


class AutoRequest(Data):
    auto: bool


class FileRequest(Data):
    track: str | None = Field(max_length=80)  # None: the one found is not it


class SpotifyRequest(Data):
    client_id: str = Field(default="", max_length=64)  # empty: the one already known
    page: Page = "/audio"


def audio(connection: HTTPConnection) -> AudioService:
    return connection.app.state.studio_audio


Service = Annotated[AudioService, Depends(audio)]
VideoId = Annotated[str, PathParam(pattern=r"^[\w-]{11}$")]


def render(request: Request, template: str, active: str, **context: str) -> HTMLResponse:
    return page.templates.TemplateResponse(request, template, base_context(request, {"active": active, **context}))


@page.router.get("/audio", response_class=HTMLResponse)
async def music_page(request: Request) -> HTMLResponse:
    return render(request, "audio.html", "audio", spotify_address=callback_address(request))


@page.router.get("/audio/radio", response_class=HTMLResponse)
async def radio_page(request: Request) -> HTMLResponse:
    return render(request, "radio.html", "radio")


@page.router.get("/audio/styles", response_class=HTMLResponse)
async def styles_page(request: Request) -> HTMLResponse:
    return render(request, "styles.html", "styles")


@page.router.get("/audio/export", response_class=HTMLResponse)
async def export_page(request: Request) -> HTMLResponse:
    return render(request, "export.html", "export", max_links=str(MOST), link_text_limit=str(LINK_TEXT_LIMIT))


@page.router.get("/audio/tracks/{track_id}", response_class=HTMLResponse)
async def track_page(request: Request, service: Service, track_id: str) -> HTMLResponse:
    await service.track(track_id)
    return render(request, "track.html", "audio", track_id=track_id)


@page.router.get("/api/audio", dependencies=guarded)
async def overview(service: Service, background: BackgroundTasks):
    """The library with what is connected; names still missing are asked of Spotify after this answer."""
    background.add_task(service.learn_names)
    service.start_hearing()
    service.downloads.resume()
    return await service.overview()


@page.router.get("/api/audio/tracks/{track_id}", dependencies=guarded)
async def track(service: Service, track_id: str):
    return await service.detail(track_id)


@page.router.post("/api/audio/tracks/{track_id}/preview", dependencies=guarded)
async def preview(service: Service, track_id: str):
    return await service.preview(track_id)


@page.router.get("/api/audio/tracks/{track_id}/wave", dependencies=guarded)
async def wave(service: Service, track_id: str) -> Response:
    """The waveform: 150 columns a second, three bytes each (low, mid and high band)."""
    track = await service.track(track_id)
    await service.hear(track)
    return Response(service.wave(track), media_type="application/octet-stream")


@page.router.get("/api/audio/tracks/{track_id}/sound", dependencies=guarded)
async def sound(service: Service, track_id: str) -> FileResponse:
    return FileResponse(service.file(await service.track(track_id)))


@page.router.get("/api/audio/tracks/{track_id}/cover", dependencies=guarded)
async def cover(service: Service, track_id: str, large: bool = False) -> FileResponse:
    return FileResponse(service.cover(await service.track(track_id), large), headers=COVER_KEPT)


@page.router.get("/api/audio/covers/{spotify_id}", dependencies=guarded)
async def spotify_cover(service: Service, spotify_id: Annotated[str, PathParam(pattern=r"^[0-9A-Za-z]{22}$")]) -> Response:
    """Sends the browser to the cover at Spotify."""
    try:
        address = await service.spotify.cover(spotify_id)
    except (httpx.HTTPError, ValueError):
        address = None
    return RedirectResponse(address, headers=COVER_KEPT) if address else Response(status_code=404)


@page.router.get("/api/audio/tracks/{track_id}/alignment", dependencies=guarded)
async def alignment(service: Service, track_id: str):
    """How far this file's heard beats sit from rekordbox's grid."""
    return await service.alignment(await service.track(track_id))


@page.router.put("/api/audio/tracks/{track_id}/cues", dependencies=guarded)
async def set_cues(service: Service, track_id: str, body: CuesRequest):
    await service.set_cues(track_id, body.cues)
    return await service.detail(track_id)


@page.router.delete("/api/audio/tracks/{track_id}/cues", dependencies=guarded)
async def forget_cues(service: Service, track_id: str):
    """Drop Studio's cues for the track: rekordbox's own are back."""
    await service.track(track_id)
    await service.forget_cues(track_id)
    return await service.detail(track_id)


@page.router.post("/api/audio/tracks/{track_id}/edits", dependencies=guarded)
async def make_edit(service: Service, track_id: str, body: EditRequest) -> JSONResponse:
    edit_id = await service.edit(track_id, body.blocks, body.name)
    return JSONResponse(await service.detail(edit_id), status_code=201)


@page.router.post("/api/audio/prepare", dependencies=guarded)
async def prepare(service: Service):
    """Suggested cues for every track without any."""
    return {"prepared": await service.prepare_all()}


@page.router.post("/api/audio/export", dependencies=guarded)
async def export(service: Service, body: ExportRequest):
    """Write the chosen playlists as rekordbox XML; the owner imports it in rekordbox."""
    return await service.export(body.playlists, body.file)


@page.router.get("/api/audio/export", dependencies=guarded)
async def exportable(service: Service):
    """The playlists that can be exported, and how many files each has."""
    return [{"id": one.id, "name": one.name, "kind": one.kind, "files": len(one.tracks)} for one in await service.exportable()]


@page.router.get("/api/audio/radio", dependencies=guarded)
async def radio_map(service: Service):
    return await service.radio_map()


@page.router.post("/api/audio/radio", dependencies=guarded)
async def learn_radio(service: Service):
    """Draw the map. The owner asks for it: it sends the songs' titles and artists to ListenBrainz."""
    await service.learn_radio()
    return await service.radio_map()


@page.router.post("/api/audio/radio/expand", dependencies=guarded)
async def expand_radio(service: Service, body: ArtistLookup | ArtistExpansion):
    if isinstance(body, ArtistLookup):
        return await service.expand_artist(name=body.name.strip())
    return await service.expand_artist(artist=body.artist)


@page.router.post("/api/audio/radio/mix", dependencies=guarded)
async def mix(service: Service, body: MixRequest):
    return await service.mix(body.artists, body.new, body.count, body.first, body.new_artists)


@page.router.post("/api/audio/radio/playlist", status_code=201, dependencies=guarded)
async def make_playlist(service: Service, body: PlaylistRequest):
    """Make the playlist in the owner's Spotify account."""
    return {"url": await service.make_playlist(body.name, body.tracks)}


@page.router.get("/api/audio/search", dependencies=guarded)
async def find_songs(service: Service, words: Annotated[str, Query(min_length=2, max_length=100)]):
    """Songs beyond the library, in Spotify's catalogue."""
    return await service.find_songs(words)


@page.router.post("/api/audio/similar", dependencies=guarded)
async def similar(service: Service, body: SimilarRequest):
    """Songs like the chosen ones. It sends their titles and artists to ListenBrainz."""
    return await service.similar(body.songs, body.count, body.new)


@page.router.post("/api/audio/crates", status_code=201, dependencies=guarded)
async def make_crate(service: Service, body: CrateRequest):
    """Make a playlist in the owner's Spotify account, and one of its files for rekordbox."""
    return await service.make_crate(body.name, body.about, body.songs, body.file)


def linked(text: str) -> list[str]:
    """The videos linked in a text, or why there are none."""
    if not (found := videos(text)):
        raise AudioError("There is no link to a YouTube video in this. Open a video and copy its address.")
    if len(found) > MOST:
        raise AudioError(f"These are {len(found)} videos. Take at most {MOST} at once.")
    return found


def waiting(service: AudioService, found: list[str]) -> list[str]:
    """The same videos, unless too many wait already."""
    if service.downloads.active + len(found) > MOST_WAITING:
        raise AudioConflict(f"{service.downloads.active} videos are still waiting. Add more when some are done.")
    return found


@page.router.websocket("/ws/pipeline")
async def pipeline_events(websocket: WebSocket) -> None:
    """The whole list when a page connects, then each song and step as it changes."""
    if not same_origin(websocket):
        await websocket.close(code=1008)
        return
    pipeline = audio(websocket).pipeline
    pipeline.resume()
    async with pipeline.watch() as watcher:
        await websocket.accept()
        await stream(websocket, watcher, lambda event: event.model_dump_json())


def checked(file: str) -> str:
    if not file_name(file):
        raise AudioError("Give the file a name with letters or numbers.")
    return file


@page.router.post("/api/audio/pipeline", status_code=202, dependencies=guarded)
async def start_pipeline(service: Service, body: ListRequest) -> None:
    shared = ("title", "artist", "duration_s", "spotify_id")
    songs = await service.playlist(body.playlist)
    items = {song["spotify_id"]: Item(key=song["spotify_id"], **{name: song[name] or "" for name in shared}) for song in songs}
    if not items:
        raise AudioError("This playlist is empty.")
    await service.pipeline.start(body.name, checked(body.file), body.auto, list(items.values()))


@page.router.post("/api/audio/pipeline/get", status_code=202, dependencies=guarded)
async def get_videos(service: Service, body: GetRequest) -> None:
    """Add videos to the list, at any time: they are fetched and go on to rekordbox."""
    await service.pipeline.get(waiting(service, linked(body.links)), body.video, checked(body.file))


@page.router.delete("/api/audio/pipeline", status_code=204, dependencies=guarded)
async def clear_pipeline(service: Service) -> None:
    await service.pipeline.clear()


@page.router.put("/api/audio/pipeline/auto", status_code=204, dependencies=guarded)
async def set_auto(service: Service, body: AutoRequest) -> None:
    await service.pipeline.set_auto(body.auto)


@page.router.post("/api/audio/pipeline/steps/{step}", status_code=202, dependencies=guarded)
async def run_step(service: Service, step: Step) -> None:
    if not await service.pipeline.do(step):
        raise AudioConflict("Your last step is still running.")


@page.router.put("/api/audio/pipeline/songs/{key}", status_code=204, dependencies=guarded)
async def choose_file(service: Service, key: str, body: FileRequest) -> None:
    if body.track is not None and (await service.track(body.track)).source == "spotify":
        raise AudioError("Choose a file, not a Spotify song.")
    if not await service.pipeline.choose(key, body.track):
        raise AudioError("This song is not in the list.")


@page.router.post("/api/audio/folder", status_code=204, dependencies=guarded)
async def open_folder(service: Service) -> None:
    """Show the folder for new songs in the Finder."""
    if not await service.show_folder():
        raise AudioError(f"Put the files into {service.added.folder}.")


@page.router.post("/api/audio/youtube/first", dependencies=guarded)
async def first_video(service: Service, query: Annotated[str, Body(embed=True, max_length=500, pattern=r"\S")]):
    """One link to copy on request, separate from the download queue."""
    from bundle.youtube import ytdlp

    try:
        async with service.workers.search:
            match = await ytdlp.first_video(query.strip())
    except ytdlp.DownloadError:
        return JSONResponse({"detail": "YouTube search is unavailable. Use the YouTube link instead."}, status_code=502)
    if not match:
        return JSONResponse({"detail": "No video found. Try the YouTube link instead."}, status_code=404)
    video, title = match
    return {"url": f"https://www.youtube.com/watch?v={video}", "title": title}


@page.router.get("/api/audio/downloads", dependencies=guarded)
async def downloads(service: Service):
    return service.downloads.view()


@page.router.post("/api/audio/downloads", status_code=202, dependencies=guarded)
async def download(service: Service, body: DownloadRequest):
    """Fetch the linked videos from YouTube, without taking them further."""
    found = waiting(service, linked(body.links))
    if not (body.video or body.sound):
        raise AudioError("Choose MP3, MP4 or both.")
    service.downloads.add(found, body.video, body.sound)
    return service.downloads.view()


@page.router.delete("/api/audio/downloads/{video}", dependencies=guarded)
async def remove_download(service: Service, video: VideoId):
    """Stop it or take it off the list; finished files stay."""
    service.downloads.remove(video)
    return service.downloads.view()


@page.router.get("/api/audio/downloads/{video}/cover", dependencies=guarded)
async def download_cover(service: Service, video: VideoId) -> Response:
    cover = service.downloads.cover(video)
    return FileResponse(cover, headers=COVER_KEPT) if cover.is_file() else Response(status_code=404)


@page.router.post("/api/audio/downloads/{video}/show", status_code=204, dependencies=guarded)
async def show_download(service: Service, video: VideoId) -> None:
    """Show its files in the Finder."""
    if not await service.downloads.show(video):
        raise AudioError("The file is no longer where Studio put it.")


@page.router.get("/api/audio/styles", dependencies=guarded)
async def styles(service: Service):
    return await service.styles()


@page.router.post("/api/audio/styles", dependencies=guarded)
async def grow_styles(service: Service):
    """Listen to the files on this computer and look up the artists of the rest. The owner asks for it: it fetches the
    listening model and sends artists' names to MusicBrainz."""
    await service.grow_styles()
    return await service.styles()


@page.router.put("/api/audio/filed", status_code=204, dependencies=guarded)
async def file_songs(service: Service, body: Annotated[list[Filed], Body(max_length=50_000)]) -> None:
    """How Discogs files the songs, from the program that reads its database (`bundle.studio.audio.discogs`)."""
    service.placing.file(body)


@page.router.put("/api/audio/tracks/{track_id}/style", dependencies=guarded)
async def choose_style(service: Service, track_id: str, body: StyleRequest):
    await service.choose_style(track_id, body.style)
    return await service.styles()


@page.router.get("/api/audio/pair", dependencies=guarded)
async def pair(service: Service):
    """Two tracks worth beatmatching."""
    return await service.pair()


@page.router.get("/api/audio/practice", dependencies=guarded)
async def attempts(service: Service):
    return await service.attempts()


@page.router.post("/api/audio/practice", status_code=201, dependencies=guarded)
async def practise(service: Service, body: Check):
    return await service.practise(body)


# Spotify


def callback_address(request: Request) -> str:
    """Where Spotify sends the owner back. It accepts this computer only by its number, not as "localhost"."""
    return str(request.url_for("spotify_callback")).replace("//localhost", "//127.0.0.1", 1)


@page.router.post("/api/audio/spotify", dependencies=guarded)
async def connect_spotify(request: Request, service: Service, body: SpotifyRequest):
    if request.url.hostname not in LOOPBACK:
        raise AudioError("Spotify only signs in on the computer Studio runs on. Open Studio there.")
    try:
        return {
            "url": service.spotify.sign_in(
                body.client_id or service.spotify.account.client_id, callback_address(request), body.page
            )
        }
    except SpotifyError as error:
        raise AudioError(str(error)) from error


@page.router.get("/audio/spotify/callback")
async def spotify_callback(service: Service, state: str = "", code: str = "") -> RedirectResponse:
    """Spotify's answer. `state` proves this browser asked; the problem, if any, shows on the page they return to."""
    back = service.spotify.page_of(state)
    try:
        await service.spotify.finish(state, code)
        await service.learn_names()
    except SpotifyError as error:
        service.spotify.problem = str(error)
    except httpx.HTTPError:
        service.spotify.problem = "Spotify did not answer. Connect again."
    return RedirectResponse(back, status_code=303)


@page.router.get("/api/audio/spotify/playlists/{playlist_id}", dependencies=guarded)
async def spotify_playlist(service: Service, playlist_id: str):
    return await service.playlist_files(playlist_id)


@page.router.delete("/api/audio/spotify", dependencies=guarded)
async def disconnect_spotify(service: Service):
    """Forget the account and all it gave."""
    await service.disconnect_spotify()
    return {"connected": False}
