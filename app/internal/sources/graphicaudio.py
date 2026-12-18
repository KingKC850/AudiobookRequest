"""Search the GraphicAudio store (graphicaudio.net).

GraphicAudio sells some of its productions only in its own store. The store has
no public API, so this reads its pages:

- the sitemap lists every product page; its address carries the whole product
  name ("the-stormlight-archive-1-the-way-of-kings-1-of-5.html"), which is what
  a search is matched against
- the store's own search is tried as well, for anything newer than the sitemap
- each product page gives the product code, ISBN, author, cast, release date,
  running time and cover

Long books are sold in parts ("The Way of Kings 1 of 5"). A request is for the
whole book, so the parts of one book are shown as one result. Its id is built
from the product code of part one without the part number
(STORMLIGHT0101 -> ga-stormlight01).
"""

import asyncio
import html
import re
import time
from datetime import UTC, datetime

from aiohttp import ClientSession, ClientTimeout
from pydantic import BaseModel

from app.internal.matching.text import norm
from app.internal.sources.ids import make_id
from app.internal.sources.info import SourceInfo
from app.util.log import logger

BASE_URL = "https://www.graphicaudio.net"
PUBLISHER = "GraphicAudio"
# A browser-like agent: the store sits behind Cloudflare.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml",
}
TIMEOUT = ClientTimeout(total=30)
SITEMAP_TTL = 60 * 60 * 12
PAGE_TTL = 60 * 60 * 24
MAX_BOOKS = 8
# The store answers slowly; do not hammer it.
CONCURRENCY = 4
# Not the book itself: CD editions, bundles, gift cards, category pages.
_SKIP_SLUG = re.compile(
    r"(?:-mp3-cd|-cd|-set|-series-set|-download-set|-bundle|-gift-card)$"
)
_PART_SLUG = re.compile(r"-(\d{1,2})-of-(\d{1,2})$")
_STOP = {"the", "a", "an", "of", "and", "to", "in", "on", "by"}


class StorePart(BaseModel):
    """One product page."""

    url: str
    sku: str
    series: str | None = None
    series_url: str | None = None
    sequence: str | None = None
    title: str
    part: int = 1
    parts: int = 1
    authors: list[str] = []
    cast: list[str] = []
    isbn: str | None = None
    release_date: datetime | None = None
    runtime_min: int = 0
    cover: str | None = None


class StoreBook(BaseModel):
    """A whole book: all its parts together."""

    id: str
    title: str
    authors: list[str]
    narrators: list[str]
    cover: str | None
    release_date: datetime
    runtime_min: int
    info: SourceInfo


_sitemap: dict[str, tuple[float, list[str]]] = {}
_pages: dict[str, tuple[float, StorePart | None]] = {}


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(html.unescape(text).replace("\xa0", " ").split())


def slug_of(url: str) -> str:
    return url.rsplit("/", 1)[-1].removesuffix(".html")


def _words(query: str) -> list[str]:
    return [w for w in norm(query).split() if w not in _STOP] or norm(query).split()


def slug_matches(slug: str, query: str) -> bool:
    hay = f" {slug.replace('-', ' ')} "
    words = _words(query)
    return bool(words) and all(f" {w} " in hay for w in words)


def parse_sitemap(xml: str) -> list[str]:
    """Product page addresses: one level deep, ending in .html."""
    urls: list[str] = []
    for found in re.finditer(r"<loc>([^<]+)</loc>", xml):
        loc = str(found.group(1)).strip()
        path = loc.removeprefix(BASE_URL).lstrip("/")
        if not path.endswith(".html") or "/" in path:
            continue
        if _SKIP_SLUG.search(slug_of(loc)):
            continue
        urls.append(loc)
    return urls


def parse_search(page: str) -> list[str]:
    """Product page addresses on a search (or series) result page."""
    urls: list[str] = []
    for found in re.finditer(
        r'<li class="item product product-item".*?<a href="([^"]+\.html)"',
        page,
        re.DOTALL,
    ):
        url = str(found.group(1))
        if not _SKIP_SLUG.search(slug_of(url)) and url not in urls:
            urls.append(url)
    return urls


def _date(text: str) -> datetime | None:
    for fmt in ("%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text.strip(), fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _runtime(text: str) -> int:
    hours = re.search(r"([\d.]+)\s*Hour", text)
    minutes = re.search(r"(\d+)\s*Min", text)
    total = 0.0
    if hours:
        total += float(hours.group(1)) * 60
    if minutes:
        total += int(minutes.group(1))
    return int(total)


def parse_product(page: str, url: str) -> StorePart | None:
    sku = re.search(r'"sku":"([^"]+)"', page) or re.search(
        r'data-product-sku="([^"]+)"', page
    )
    title_tag = re.search(r"<title>([^<]+)", page)
    if not sku or not title_tag:
        return None

    series = sequence = series_url = None
    series_tag = re.search(
        r'class="series-name".*?(?:<a href="([^"]+)"[^>]*>\s*)?<span[^>]*>(.*?)</span>',
        page,
        re.DOTALL,
    )
    if series_tag:
        series = _clean(series_tag.group(2)) or None
        series_url = series_tag.group(1) or None
    episode = re.search(r'class="episode-name">(.*?)</div>', page, re.DOTALL)
    if episode:
        text = _clean(episode.group(1)).replace("Episode number", "").strip()
        m = re.match(r"([\d.]+)\s*:\s*(.*)", text)
        if m:
            sequence, name = m.group(1), m.group(2)
        else:
            name = text.lstrip(": ").strip()
    else:
        # "The Stormlight Archive 1: The Way of Kings 1 of 5 [Dramatized Adaptation]"
        name = _clean(title_tag.group(1)).replace("[Dramatized Adaptation]", "")
        name = name.split(": ", 1)[-1].strip()

    part, parts = 1, 1
    part_tag = re.search(r"\(?\b(\d{1,2}) of (\d{1,2})\)?\s*$", name)
    if part_tag:
        part, parts = int(part_tag.group(1)), int(part_tag.group(2))
        name = name[: part_tag.start()].strip()

    authors = [
        _clean(str(a.group(1)))
        for a in re.finditer(r'itemprop="author">(.*?)</', page, re.DOTALL)
    ]
    cast: list[str] = []
    starring = re.search(r"Starring</div>\s*<div[^>]*>(.*?)</div>", page, re.DOTALL)
    if starring:
        for found in re.finditer(
            r"credits_starring=[^\"]*\">([^<]+)</a> as ", starring.group(1)
        ):
            actor = _clean(str(found.group(1)))
            if actor and actor not in cast:
                cast.append(actor)

    isbn = re.search(r"ISBN #:\s*(97[89]\d{10})", _clean(page))
    released = re.search(r"Release Date:\s*([A-Za-z]+ \d{1,2}, \d{4})", page)
    running = re.search(r"Running Time:\s*([^<]+)", page)
    cover = re.search(r'itemprop="image"\s+href="([^"]+)"', page)

    return StorePart(
        url=url,
        sku=sku.group(1),
        series=series,
        series_url=series_url,
        sequence=sequence,
        title=name,
        part=part,
        parts=parts,
        authors=[a for a in authors if a],
        cast=cast,
        isbn=isbn.group(1) if isbn else None,
        release_date=_date(released.group(1)) if released else None,
        runtime_min=_runtime(html.unescape(running.group(1))) if running else 0,
        cover=cover.group(1) if cover else None,
    )


def book_key(sku: str, parts: int) -> str:
    """STORMLIGHT0101 (part 1 of 5) -> STORMLIGHT01. One-part books keep their code."""
    if parts > 1 and re.search(r"\d{4}$", sku):
        return sku[:-2]
    return sku


def to_book(parts: list[StorePart]) -> StoreBook:
    parts = sorted(parts, key=lambda p: p.part)
    first = parts[0]
    title = f"{first.title} [Dramatized Adaptation]"
    # The first few of the cast are the book's narrators (the narrator role
    # comes first on the store). Matching does not use them for dramatized books.
    narrators = ["Full Cast", *first.cast[:3]]
    key = book_key(first.sku, first.parts)
    return StoreBook(
        id=make_id("graphicaudio", key),
        title=title,
        authors=first.authors,
        narrators=narrators,
        cover=first.cover,
        release_date=first.release_date or datetime(1970, 1, 1, tzinfo=UTC),
        runtime_min=sum(p.runtime_min for p in parts),
        info=SourceInfo(
            source="graphicaudio",
            url=first.url,
            store_key=key,
            publisher=PUBLISHER,
            series=first.series,
            sequence=first.sequence,
            parts=first.parts,
            isbns=[p.isbn for p in parts if p.isbn],
            cast=first.cast,
            part_urls=[p.url for p in parts],
            series_id=series_id(first.series_url),
        ),
    )


DRAMATIZED_NOTE = "[Dramatized Adaptation]"
_SERIES_URL = re.compile(r"/our-productions/series/([a-z0-9-]+)/([a-z0-9-]+)\.html")
SERIES_PREFIX = "ga-series-"


def series_id(url: str | None) -> str | None:
    """The store's series page as a watch list id:
    .../our-productions/series/s-z/stormlight-archive.html
    -> ga-series-s-z--stormlight-archive"""
    m = _SERIES_URL.search(url or "")
    if not m:
        return None
    return f"{SERIES_PREFIX}{m.group(1)}--{m.group(2)}"


def series_url(series: str) -> str | None:
    if not series.startswith(SERIES_PREFIX) or "--" not in series:
        return None
    bucket, slug = series.removeprefix(SERIES_PREFIX).split("--", 1)
    if not re.fullmatch(r"[a-z0-9-]+", bucket) or not re.fullmatch(r"[a-z0-9-]+", slug):
        return None
    return f"{BASE_URL}/our-productions/series/{bucket}/{slug}.html"


def part_sequence(part: StorePart) -> str | None:
    """Where a part sits in its series: part 2 of book 3 is 3.02. The two
    digits keep a part apart from a novella numbered 3.5."""
    if not part.sequence:
        return None
    if part.parts > 1:
        return f"{part.sequence}.{part.part:02d}"
    return part.sequence


def part_title(part: StorePart) -> str:
    if part.parts > 1:
        return f"{part.title} ({part.part} of {part.parts}) {DRAMATIZED_NOTE}"
    return f"{part.title} {DRAMATIZED_NOTE}"


def part_id(part: StorePart) -> str:
    """A part's own id: its product code (ga-stormlight0101). A book sold in one
    piece has the same id as in search results."""
    return make_id("graphicaudio", part.sku)


def part_info(part: StorePart) -> SourceInfo:
    whole = make_id("graphicaudio", book_key(part.sku, part.parts))
    return SourceInfo(
        source="graphicaudio",
        url=part.url,
        store_key=part.sku,
        publisher=PUBLISHER,
        series=part.series,
        sequence=part.sequence,
        parts=part.parts,
        isbns=[part.isbn] if part.isbn else [],
        cast=part.cast,
        part_urls=[part.url],
        part=part.part if part.parts > 1 else None,
        parent=whole if part.parts > 1 else None,
        series_id=series_id(part.series_url),
    )


async def fetch_parts(
    client_session: ClientSession, urls: list[str]
) -> list[StorePart]:
    gate = asyncio.Semaphore(CONCURRENCY)
    found = await asyncio.gather(*[_part(client_session, u, gate) for u in urls])
    return [p for p in found if p]


async def list_series(
    client_session: ClientSession, series: str
) -> tuple[str | None, list[StorePart]]:
    """Every part of every book on a store series page, and the series name."""
    url = series_url(series)
    if not url:
        return None, []
    page = await _get(client_session, url)
    if not page:
        return None, []
    title = re.search(r"<title>([^<]+)", page)
    name = _clean(title.group(1)).split(" - ")[0] if title else None
    parts = await fetch_parts(client_session, parse_search(page))
    return name, parts


async def _get(client_session: ClientSession, url: str) -> str | None:
    try:
        async with client_session.get(url, headers=HEADERS, timeout=TIMEOUT) as r:
            if not r.ok:
                logger.warning("GraphicAudio: page refused", url=url, status=r.status)
                return None
            return await r.text()
    except Exception as e:
        logger.warning("GraphicAudio: page failed", url=url, error=str(e))
        return None


async def _sitemap_urls(client_session: ClientSession) -> list[str]:
    hit = _sitemap.get("all")
    if hit and time.time() - hit[0] < SITEMAP_TTL:
        return hit[1]
    xml = await _get(client_session, f"{BASE_URL}/sitemap.xml")
    if xml is None:
        return hit[1] if hit else []
    urls = parse_sitemap(xml)
    _sitemap["all"] = (time.time(), urls)
    return urls


async def _search_urls(client_session: ClientSession, query: str) -> list[str]:
    from urllib.parse import quote_plus

    page = await _get(
        client_session, f"{BASE_URL}/catalogsearch/result/?q={quote_plus(query)}"
    )
    return parse_search(page) if page else []


async def _part(
    client_session: ClientSession, url: str, gate: asyncio.Semaphore
) -> StorePart | None:
    hit = _pages.get(url)
    if hit and time.time() - hit[0] < PAGE_TTL:
        return hit[1]
    async with gate:
        page = await _get(client_session, url)
    part = parse_product(page, url) if page else None
    if page is not None:
        _pages[url] = (time.time(), part)
    return part


def group_urls(urls: list[str]) -> dict[str, list[str]]:
    """Product pages by book: the parts of one book share the address up to
    the "-1-of-5" at its end."""
    books: dict[str, list[str]] = {}
    for url in urls:
        slug = slug_of(url)
        base = _PART_SLUG.sub("", slug)
        books.setdefault(base, []).append(url)
    return books


async def search(
    client_session: ClientSession, query: str, max_books: int = MAX_BOOKS
) -> list[StoreBook]:
    query = query.strip()
    if not query:
        return []
    sitemap, searched = await asyncio.gather(
        _sitemap_urls(client_session), _search_urls(client_session, query)
    )
    # The store's own search is loose (any word matches); keep the pages whose
    # address carries every word of the query, from either list.
    urls: list[str] = []
    for url in [*searched, *sitemap]:
        if url not in urls and slug_matches(slug_of(url), query):
            urls.append(url)

    grouped = list(group_urls(urls).items())[:max_books]
    gate = asyncio.Semaphore(CONCURRENCY)
    books: list[StoreBook] = []
    fetched = await asyncio.gather(
        *[
            asyncio.gather(*[_part(client_session, u, gate) for u in part_urls])
            for _, part_urls in grouped
        ]
    )
    for parts in fetched:
        found = [p for p in parts if p]
        if found:
            books.append(to_book(found))
    logger.debug("GraphicAudio search", query=query, books=len(books))
    return books


def clear_caches() -> None:
    _sitemap.clear()
    _pages.clear()
