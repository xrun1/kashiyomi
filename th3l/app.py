from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from threading import Event

import backoff
import httpx
import jinja2
import pylrc
from fastapi import FastAPI, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from httpx import AsyncClient, HTTPStatusError
from py_now_playing.core import MediaInfo, PyNowPlaying
from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as MediaManager,
)

from . import DISPLAY_NAME, NAME

RETRIABLE_STATUS = {
    408, 429, 500, 502, 503, 504,
    598, 520, 521, 522, 523, 524, 525, 526, 527,
}

LOADER = jinja2.PackageLoader(NAME, "templates")
ENV = jinja2.Environment(loader=LOADER, autoescape=jinja2.select_autoescape())
TEMPLATES = Jinja2Templates(env=ENV)
EXIT = Event()
API = "https://lyrics.thwiki.cc/{title}.{index}.{lang}.lrc"
net = AsyncClient(follow_redirects=True, timeout=20)

playing: MediaInfo | None = None
lyrics: list[tuple[float, str]] = []
active_line: int = -1

if os.getenv("UVICORN_RELOAD"):
    # Fix browser reusing cached files at reload despite disk modifications
    StaticFiles.is_not_modified = lambda *_, **_kws: False


@asynccontextmanager
async def life(_app: FastAPI):
    tasks = []
    yield
    EXIT.set()
    [t.cancel() for t in tasks]
    await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(default_response_class=HTMLResponse, lifespan=life, debug=True)
app.mount("/style", StaticFiles(packages=[(NAME, "style")]), name="style")


@backoff.on_exception(
    wait_gen=backoff.expo,
    exception=(
        httpx.NetworkError,
        httpx.TimeoutException,
        httpx.HTTPStatusError,
        httpx.RemoteProtocolError,
    ),
    giveup=lambda e: (
        isinstance(e, httpx.HTTPStatusError) and
        e.response.status_code not in RETRIABLE_STATUS
    ),
    max_tries=5,
    backoff_log_level=logging.WARNING,
)
async def fetch(url: str) -> httpx.Response:
    r = await net.get(url)
    if r.status_code == 404:
        return r
    r.raise_for_status()
    return r


@app.get("/update.json")
async def update() -> JSONResponse:
    global playing, lyrics, active_line  # noqa: PLW0603

    def resp() -> JSONResponse:
        title = ""
        if playing and playing.album_artist and playing.title:
            title = f"{playing.title} ({playing.album_artist})"
        elif playing and playing.title:
            title = playing.title

        return JSONResponse({
            "title": title,
            "active_line": active_line,
            "lyrics": lyrics,
        })

    mediamanager = await MediaManager.request_async()
    if not (sessions := mediamanager.get_sessions()):
        return resp()

    if not (active_amuids := [s.source_app_user_model_id for s in sessions]):
        return resp()
    # print(active_amuids)

    pnp = await PyNowPlaying.create(aumid=active_amuids[0])
    if not (info := await pnp.get_media_info()):
        return resp()

    if info != playing:
        playing = info

        i = 1
        lang = "ja"
        title = f"{info.title}（{info.album_artist}）"  # noqa: RUF001

        reply = await fetch(API.format(title=title, index=i, lang=lang))

        if reply.status_code == 404:
            title = info.title
            reply = await fetch(API.format(title=title, index=i, lang=lang))

        if reply.status_code == 404:
            lyrics = []
        else:
            parsed = pylrc.parse(reply.content.decode(errors="ignore"))
            lyrics = [(ln.time, ln.text) for ln in parsed]

    has_times = lyrics and lyrics[-1][0] != 0
    active_line = -1

    if has_times and (tl := await pnp.get_interpolated_timeline_properties()):
        if tl.position:
            pos = tl.position.total_seconds()
            for i, (start, _) in reversed(list(enumerate(lyrics))):
                if pos >= start:
                    active_line = i
                    break

    return resp()


@app.get("/")
async def browse(request: Request) -> Response:
    passthrough = {type, getattr}

    return TEMPLATES.TemplateResponse("index.html.jinja", {
        x.__name__: x for x in passthrough
    } | {
        "request": request,
        "DISPLAY_NAME": DISPLAY_NAME,
        "no_emoji": "&#xFE0E;",
    })
