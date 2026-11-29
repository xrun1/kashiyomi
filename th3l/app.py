from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterable
from contextlib import asynccontextmanager
from threading import Event
from typing import Literal

import backoff
import httpx
import jinja2
import pylrc
from fastapi import FastAPI, Request
from fastapi.responses import (
    HTMLResponse,
    Response,
)
from fastapi.sse import EventSourceResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from httpx import AsyncClient
from py_now_playing.core import PyNowPlaying
from pydantic import BaseModel, computed_field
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
UPDATE = Event()
EXIT = Event()
net = AsyncClient(follow_redirects=True, timeout=20)

if os.getenv("UVICORN_RELOAD"):
    # Fix browser reusing cached files at reload despite disk modifications
    StaticFiles.is_not_modified = lambda *_, **_kws: False


def full_title(title: str | None, album_artist: str | None = None) -> str:
    if title and album_artist:
        return f"{title}（{album_artist}）"  # noqa: RUF001
    return title or ""


class State(BaseModel):
    title: str | None = None
    album_artist: str | None = None
    lyrics: list[tuple[float, str]] = []
    active_line: int = -1
    notice: str | None = None

    @computed_field
    @property
    def full_title(self) -> str:
        return full_title(self.title, self.album_artist)

    @computed_field
    @property
    def is_timed(self) -> bool:
        return bool(self.lyrics and self.lyrics[-1][0] != 0)


state = State()
lrc_cache: dict[str, str | None] = {}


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


async def fetch_thwiki(
    query: str, index: int = 1, lang: Literal["all", "ja", "zh"] = "ja",
) -> str | None:
    if query not in lrc_cache:
        r = await fetch(f"https://lyrics.thwiki.cc/{query}.{index}.{lang}.lrc")
        if r.status_code == 404:
            lrc_cache[query] = None
        else:
            lrc_cache[query] = r.content.decode(errors="ignore")
    return lrc_cache[query]


@app.get("/state", response_class=EventSourceResponse)
async def update() -> AsyncIterable[State]:
    yield state
    while True:
        await asyncio.sleep(0.1)

        mediamanager = await MediaManager.request_async()
        if not (sessions := mediamanager.get_sessions()):
            continue

        if not (active := [s.source_app_user_model_id for s in sessions]):
            continue

        pnp = await PyNowPlaying.create(aumid=active[0])
        if not (info := await pnp.get_media_info()):
            continue

        if info.title and (info.title, info.album_artist) != (
            state.title, state.album_artist,
        ):
            ft = full_title(info.title, info.album_artist)
            state.notice = f"Looking up {ft}..."
            yield state
            lrc = await fetch_thwiki(ft)

            if not lrc:
                state.notice = f"Looking up {info.title}..."
                yield state
                lrc = await fetch_thwiki(info.title)

            state.title, state.album_artist = info.title, info.album_artist

            if not lrc:
                state.notice = f"No lyrics found for {info.title}"
                state.lyrics = []
                yield state
            else:
                state.notice = None
                state.lyrics = [(ln.time, ln.text) for ln in pylrc.parse(lrc)]
                yield state

        prev_line = state.active_line
        state.active_line = -1

        if (
            state.is_timed
            and (tl := await pnp.get_interpolated_timeline_properties())
            and tl.position
        ):
            pos = tl.position.total_seconds()
            for i, (start, _) in reversed(list(enumerate(state.lyrics))):
                if pos >= start:
                    state.active_line = i
                    break

        if state.active_line != prev_line:
            yield state


@app.get("/")
async def browse(request: Request) -> Response:
    passthrough = {type, getattr}
    return TEMPLATES.TemplateResponse(request, "index.html.jinja", {
        x.__name__: x for x in passthrough
    } | {
        "request": request,
        "DISPLAY_NAME": DISPLAY_NAME,
        "no_emoji": "&#xFE0E;",
    })
