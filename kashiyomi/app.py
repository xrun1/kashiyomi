from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Literal
from urllib.parse import quote, unquote

import backoff
import httpx
import jinja2
import pylrc
from appdirs import user_data_dir
from fastapi import FastAPI, Request
from fastapi.datastructures import URL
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

from kashiyomi.utils import encode_fs_name

from . import DISPLAY_NAME, HOMEPAGE, NAME, __version__

if TYPE_CHECKING:
    from collections.abc import AsyncIterable

    from PIL import Image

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
tracked_aumids: dict[str, str] = {}
DATA_DIR = Path(user_data_dir(NAME, roaming=True))
LRC_CACHE = DATA_DIR / "Saved"
NET_ERRORS = (
    httpx.NetworkError,
    httpx.TimeoutException,
    httpx.HTTPStatusError,
    httpx.RemoteProtocolError,
)
encode_param = partial(quote, safe="", errors="ignore")


async def fixed_thumbnail_to_image(self, thumbnail) -> Image.Image | None:
    # Original hangs if e.g. browser youtube tab is bound to but we're offline;
    # we don't do anything with thumbnails so:
    return None


PyNowPlaying.thumbnail_to_image = fixed_thumbnail_to_image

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


class SetAumids(JSEvent):
    aumids: list[str]


class SetTrack(JSEvent):
    title: str | None
    album_artist: str | None = None


class SetLyrics(JSEvent):
    tab: str
    lyrics: Lyrics
    language: str = "ja"
    tab_name_language: str = "und"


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
app.mount("/style", StaticFiles(packages=[(NAME, "style")]), "style")
app.mount("/scripts", StaticFiles(packages=[(NAME, "scripts")]), "scripts")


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

    return list(queries)  # deduplicated and ordered


async def fetch_lrc(
    url: str | URL,
    extractor: Callable[[httpx.Response], str],
    params_in_path: bool = False,
) -> str:
    url = URL(url) if isinstance(url, str) else url
    host = url.hostname or "_"
    path = LRC_CACHE / host / encode_fs_name(unquote(url.path.lstrip("/")))
    if params_in_path:
        path /= encode_fs_name(url.query)

    @backoff.on_exception(
        wait_gen=backoff.expo,
        exception=NET_ERRORS,
        giveup=lambda e: (
            isinstance(e, httpx.HTTPStatusError) and
            e.response.status_code not in RETRIABLE_STATUS
        ),
        max_tries=5,
        backoff_log_level=logging.WARNING,
        logger="uvicorn",
    )
    async def fetch() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if (r := await net.get(str(url))).status_code == 404:
            log.info("Nothing found for %s", url)
            path.touch()
        else:
            try:
                r.raise_for_status()
            except NET_ERRORS:
                log.exception("Fetch failed for %s", url)
                raise
            log.info("Success for %s", url)
            path.write_text(extractor(r), "utf-8")

    if path.exists():
        log.info("Found cached result for %s", url)
    else:
        log.info("First check for %s", url)
        await fetch()

    stat = path.stat()
    age = datetime.now() - datetime.fromtimestamp(stat.st_mtime)

    try:
        if not stat.st_size and age > timedelta(days=7):
            log.info("%s empty result from >7 day ago, trying again", url)
            await fetch()
        elif age > timedelta(days=90):
            log.info("%s result from >3 months ago, checking for update", url)
            await fetch()
    except NET_ERRORS as e:
        log.warning("Updating %r failed with %r, will use cached", url, e)

    return path.read_text("utf-8") if stat.st_size else ""


async def get_thwiki(url: str | URL) -> str:
    return await fetch_lrc(url, lambda r: r.content.decode(errors="ignore"))


async def query_thwiki(
    query: str, index: int = 1, lang: Literal["all", "ja", "zh"] = "ja",
) -> tuple[str, str]:
    query = encode_param(query)
    url = f"https://lyrics.thwiki.cc/{query}.{index}.{lang}.lrc"
    return url, await get_thwiki(url)


async def get_lrclib(url: str | URL) -> str:
    return await fetch_lrc(
        url,
        lambda r: r.json().get("syncedLyrics") or r.json()["plainLyrics"],
        params_in_path=True,
    )


async def query_lrclib(
    title: str, artist: str, album: str, duration: float,
) -> tuple[str, str]:
    url = f"https://lrclib.net/api/get?track_name={encode_param(title)}"
    url += f"&album_name={encode_param(album)}&"
    url += f"artist_name={encode_param(artist)}&duration={duration:.1f}"
    return url, await get_lrclib(url)


async def get_lyricsovh(url: str | URL) -> str:
    return await fetch_lrc(url, lambda r: r.json()["lyrics"])


async def query_lyricsovh(title: str, artist: str) -> tuple[str, str]:
    url = "https://api.lyrics.ovh/v1"
    url += f"/{encode_param(artist)}/{encode_param(title)}"
    return url, await get_lyricsovh(url)


def parse_lrc(lrc: str) -> tuple[Lyrics, dict[str, str]]:
    lines = [(ln.time, ln.text) for ln in pylrc.parse(lrc)]
    if lrc and not lines:  # likely plaintext
        lines = [(0.0, ln) for ln in lrc.splitlines() if ln.strip()]

    related_name_urls = {
        split[0].split(":")[-1]: split[-1].removesuffix("]")
        for ln in lrc.splitlines()
        if (split := ln.split(": "))[0].startswith("[rel:")
    }
    return (Lyrics(lines=lines), related_name_urls)


async def _events(client_ip: str) -> AsyncIterable[JSEvent]:
    now_title, now_album_artist = ("", "")
    all_lyrics: dict[str, Lyrics] = {}
    aumid: str | None = None
    last_aumids: list[str] = []
    pnps: dict[str, PyNowPlaying] = {}
    yield SetAumids(aumids=["Off"])

    log.info("Acquiring media sessions manager...")
    manager = await MediaManager.request_async()

    while True:  # noqa: PLR1702
        await asyncio.sleep(0.1)

        if not (sessions := manager.get_sessions()):
            await asyncio.sleep(0.9)
            continue

        aumids = [s.source_app_user_model_id for s in sessions]
        if aumids != last_aumids:
            yield SetAumids(aumids=["Off", *aumids])
            for old in last_aumids:
                if old not in aumids:
                    pnps.pop(old, None)
            last_aumids = aumids

        if not (aumid := tracked_aumids.get(client_ip)) or aumid == "Off":
            now_title, now_album_artist = ("", "")
            await asyncio.sleep(0.9)
            continue

        if aumid not in pnps:
            pnps[aumid] = await PyNowPlaying.create(aumid)

        pnp = pnps[aumid]

        if not (info := await pnp.get_media_info()):
            continue

        if info.title and (info.title or "", info.album_artist or "") != (
            now_title, now_album_artist,
        ):
            url, lrc = ("", None)
            artist = info.artist or info.album_artist
            album = info.album_title
            tl = await pnp.get_timeline_properties()

            if not lrc and artist and album and tl and tl.end_time:
                yield Notice(msg=f"Looking up {info.title} on LRCLib...")
                try:
                    url, lrc = await query_lrclib(
                        info.title, artist, album, tl.end_time.total_seconds(),
                    )
                except NET_ERRORS as e:
                    yield Notice(msg=f"{type(e).__name__}: {e}")

            for query in possible_queries(info.title, info.album_artist):
                if lrc:
                    break
                yield Notice(msg=f"Looking up {query} on THWiki...")
                try:
                    url, lrc = await query_thwiki(query)
                except NET_ERRORS as e:
                    yield Notice(msg=f"{type(e).__name__}: {e}")

            if not lrc and artist:
                yield Notice(msg=f"Looking up {info.title!r} on lyrics.ovh...")
                try:
                    url, lrc = await query_lyricsovh(info.title, artist)
                except NET_ERRORS as e:
                    yield Notice(msg=f"{type(e).__name__}: {e}")

            now_title, now_album_artist = info.title, info.album_artist
            yield SetTrack(title=now_title, album_artist=now_album_artist)
            all_lyrics.clear()

            if not lrc:
                if lrc is not None:  # Got at least a 404
                    yield Notice(msg=f"No result for {info.title}")
                continue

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
                        lrc = ""

                        try:
                            lrc = await get_thwiki(url2)
                        except NET_ERRORS as e:
                            log.exception("Fetch failed for version %r", url2)
                            yield Notice(msg=f"{type(e).__name__}: {e}")
                            await asyncio.sleep(2)

                        if not lrc:
                            continue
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
async def events(request: Request) -> AsyncIterable[ServerSentEvent]:
    assert request.client
    async for event in _events(request.client.host):
        # yielding events directly = incomplete serialize due to subclassing
        yield ServerSentEvent(data=event)


@app.get("/track/{aumid}")
async def track(request: Request, aumid: str) -> Response:
    assert request.client
    tracked_aumids[request.client.host] = aumid
    return Response()


@app.get("/")
async def browse(request: Request) -> Response:
    passthrough = {type, getattr}
    return TEMPLATES.TemplateResponse(request, "index.html.jinja", {
        x.__name__: x for x in passthrough
    } | {
        "request": request,
        "NAME": NAME,
        "DISPLAY_NAME": DISPLAY_NAME,
        "no_emoji": "&#xFE0E;",
    })
