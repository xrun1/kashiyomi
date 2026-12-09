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
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from httpx import AsyncClient
from py_now_playing.core import PyNowPlaying
from pydantic import BaseModel, computed_field
from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as MediaManager,
)

from . import DISPLAY_NAME, HOMEPAGE, NAME, __version__

RETRIABLE_STATUS = {
    408, 429, 500, 502, 503, 504,
    598, 520, 521, 522, 523, 524, 525, 526, 527,
}

log = logging.getLogger("uvicorn")

LOADER = jinja2.PackageLoader(NAME, "templates")
ENV = jinja2.Environment(loader=LOADER, autoescape=jinja2.select_autoescape())
TEMPLATES = Jinja2Templates(env=ENV)
UPDATE = Event()
EXIT = Event()
headers = {"User-Agent": f"{NAME} v{__version__} ({HOMEPAGE})"}
net = AsyncClient(follow_redirects=True, timeout=20, headers=headers)
lrc_cache: dict[str, str | None] = {}

if os.getenv("UVICORN_RELOAD"):
    # Fix browser reusing cached files at reload despite disk modifications
    StaticFiles.is_not_modified = lambda *_, **_kws: False


class Lyrics(BaseModel):
    lines: list[tuple[float, str]]  # seconds, text
    active: int = -1

    @computed_field
    @property
    def is_timed(self) -> bool:
        return bool(self.lines and self.lines[-1][0] != 0)


class JSEvent(BaseModel):
    @computed_field
    def type(self) -> str:
        return type(self).__name__


class Notice(JSEvent):
    msg: str


class SetTrack(JSEvent):
    title: str | None
    album_artist: str | None = None


class SetLyrics(JSEvent):
    tab: str
    lyrics: Lyrics


class SetActiveLine(JSEvent):
    tab: str
    line: int


@asynccontextmanager
async def life(_app: FastAPI):
    tasks = []
    yield
    EXIT.set()
    [t.cancel() for t in tasks]
    await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(default_response_class=HTMLResponse, lifespan=life, debug=True)
app.mount("/style", StaticFiles(packages=[(NAME, "style")]), name="style")


def possible_queries(title: str | None, album_artist: str | None) -> list[str]:
    if not title:
        return []

    aa_suffix = f"（{album_artist}）" if album_artist else ""  # noqa: RUF001
    queries = {}
    queries[f"{title}{aa_suffix}"] = 1
    queries[title] = 1

    for delim in ("(", "（", "[", "ft.", "feat.", "-"):  # noqa: RUF001
        start = title.split(delim, 1)[0].rstrip()
        queries[f"{start}{aa_suffix}"] = 1
        queries[start] = 1

    log.info("Will try queries: %r", list(queries))
    return list(queries)  # deduplicated and ordered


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
    logger="uvicorn",
)
async def fetch_thwiki_url(url: str) -> str | None:
    if url not in lrc_cache:
        r = await net.get(url)
        if r.status_code == 404:
            lrc_cache[url] = None
        else:
            r.raise_for_status()
            lrc_cache[url] = r.content.decode(errors="ignore")
    return lrc_cache[url]


async def fetch_thwiki(
    query: str, index: int = 1, lang: Literal["all", "ja", "zh"] = "ja",
) -> tuple[str, str | None]:
    query = quote(query, safe=" ", errors="ignore")
    url = f"https://lyrics.thwiki.cc/{query}.{index}.{lang}.lrc"
    return url, await fetch_thwiki_url(url)


def parse_lrc(lrc: str) -> tuple[Lyrics, dict[str, str]]:
    lines = [(ln.time, ln.text) for ln in pylrc.parse(lrc)]
    related_name_urls = {
        split[0].split(":")[-1]: split[-1].removesuffix("]")
        for ln in lrc.splitlines()
        if (split := ln.split(": "))[0].startswith("[rel:")
    }
    return (Lyrics(lines=lines), related_name_urls)


async def _events() -> AsyncIterable[JSEvent]:
    title, album_artist = ("", "")
    all_lyrics: dict[str, Lyrics] = {}
    aumid: str | None = None
    pnp: PyNowPlaying | None = None
    log.info("Acquiring media sessions manager...")
    manager = await MediaManager.request_async()

    while True:  # noqa: PLR1702
        await asyncio.sleep(0.1)

        if not (sessions := manager.get_sessions()):
            await asyncio.sleep(0.9)
            continue

        if (aum2 := sessions[0].source_app_user_model_id) != aumid or not pnp:
            aumid = aum2
            log.info("Bound to %s", aumid)
            pnp = await PyNowPlaying.create(aumid=aumid)

        if not (info := await pnp.get_media_info()):
            continue

        if info.title and (info.title or "", info.album_artist or "") != (
            title, album_artist,
        ):
            url, lrc = ("", None)
            for query in possible_queries(info.title, info.album_artist):
                yield Notice(msg=f"Looking up {query}...")
                url, lrc = await fetch_thwiki(query)
                if lrc:
                    log.info("Success with %r", query)
                    break

            title, album_artist = info.title, info.album_artist
            yield SetTrack(title=title, album_artist=album_artist)
            all_lyrics.clear()

            if not lrc:
                yield Notice(msg=f"No lyrics found for {info.title}")
            else:
                yield Notice(msg="")
                lyrics, related = parse_lrc(lrc)
                done_urls = {url}
                if lyrics:
                    name = ""
                    for name2, url2 in related.items():
                        if url == url2:
                            name = name2
                            break
                    all_lyrics[name] = lyrics
                    yield SetLyrics(tab=name, lyrics=lyrics)

                while not all(r in done_urls for r in related.values()):
                    for name2, url2 in related.copy().items():
                        if url2 not in done_urls:
                            yield Notice(msg=f"Fetching {name2!r}...")
                            if (lrc := await fetch_thwiki_url(url2)):
                                lyrics2, related2 = parse_lrc(lrc)
                                if lyrics2.lines:
                                    all_lyrics[name2] = lyrics2
                                    yield SetLyrics(tab=name2, lyrics=lyrics2)
                                related |= related2
                                yield Notice(msg="")
                                done_urls.add(url2)

        for name, lyrics in all_lyrics.items():
            prev = lyrics.active
            lyrics.active = -1

            if (
                lyrics.is_timed
                and (tl := await pnp.get_interpolated_timeline_properties())
                and tl.position
            ):
                pos = tl.position.total_seconds()
                for i, (start, _) in reversed(list(enumerate(lyrics.lines))):
                    if pos >= start:
                        lyrics.active = i
                        break

            if lyrics.active != prev:
                yield SetActiveLine(tab=name, line=lyrics.active)


@app.get("/events", response_class=EventSourceResponse)
async def events() -> AsyncIterable[ServerSentEvent]:
    async for event in _events():
        # yielding events directly = incomplete serialize due to subclassing
        yield ServerSentEvent(data=event)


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
