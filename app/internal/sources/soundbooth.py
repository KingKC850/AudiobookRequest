"""Search the Soundbooth Theater store (soundbooththeater.com).

The store is WooCommerce: its public Store API answers a search with product
names and addresses, and each product page gives author, series, narrators,
length, release date and, when Audible sells the title too, a "Buy On Audible"
link with the ASIN.

A title Audible sells keeps its real ASIN, so it goes through the app exactly
like any Audible book. Only titles sold nowhere else get a store id
(sbt-<product id>).
"""

import asyncio
import html
import re
import time
from datetime import UTC, datetime

from aiohttp import ClientSession, ClientTimeout
from pydantic import BaseModel

from app.internal.sources.graphicaudio import HEADERS
from app.internal.sources.ids import make_id
from app.internal.sources.info import SourceInfo
from app.util.log import logger

BASE_URL = "https://soundbooththeater.com"
PUBLISHER = "Soundbooth Theater"
TIMEOUT = ClientTimeout(total=30)
PAGE_TTL = 60 * 60 * 24
MAX_BOOKS = 10
CONCURRENCY = 4


class _StoreProduct(BaseModel):
    class _Image(BaseModel):
        src: str

    id: int
    name: str
    permalink: str
    type: str = "simple"
    images: list[_Image] = []


class StoreBook(BaseModel):
    id: str
    """The Audible ASIN when Audible sells it, else the store id."""
    title: str
    subtitle: str | None
    authors: list[str]
    narrators: list[str]
    cover: str | None
    release_date: datetime
    runtime_min: int
    info: SourceInfo


_pages: dict[str, tuple[float, str | None]] = {}


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(html.unescape(text).replace("\xa0", " ").split())


def _meta(page: str, label: str) -> list[str]:
    """The values after "<span>Label: </span>" in the page's detail lists."""
    m = re.search(
        rf"<li><span>{re.escape(label)}:\s*</span>(.*?)</li>", page, re.DOTALL
    )
    if not m:
        return []
    links = [
        str(a.group(1))
        for a in re.finditer(r"<a [^>]*>(.*?)</a>", m.group(1), re.DOTALL)
    ]
    values = [_clean(v) for v in links] if links else [_clean(m.group(1))]
    out: list[str] = []
    for v in values:
        for name in re.split(r",\s*|\s+and\s+|\s*&\s*", v) if not links else [v]:
            if name and name not in out:
                out.append(name)
    return out


def _length(text: str) -> int:
    hours = re.search(r"(\d+)\s*hour", text)
    minutes = re.search(r"(\d+)\s*minute", text)
    return (int(hours.group(1)) * 60 if hours else 0) + (
        int(minutes.group(1)) if minutes else 0
    )


def _split_title(name: str) -> tuple[str, str | None]:
    """'Falls of Redemption, Volume 1: Land of Gods' stays whole: the store
    names its books that way, and so does Audible."""
    return name, None


def parse_product(
    page: str, product_id: int, url: str, cover: str | None
) -> StoreBook | None:
    title_tag = re.search(r'<h1 class="product_title[^"]*">(.*?)</h1>', page, re.DOTALL)
    if not title_tag:
        return None
    name = _clean(title_tag.group(1))
    authors_tag = re.search(r"<h3>By (.*?)</h3>", page, re.DOTALL)
    authors = (
        [
            _clean(str(a.group(1)))
            for a in re.finditer(r"<a [^>]*>(.*?)</a>", authors_tag.group(1))
        ]
        if authors_tag
        else []
    ) or ([_clean(authors_tag.group(1))] if authors_tag else [])
    series = _meta(page, "Series")
    narrators = _meta(page, "Narration")
    length = _meta(page, "Length")
    released = _meta(page, "Release Date")
    imprint = _meta(page, "Imprint")
    asin = re.search(r"audible\.[a-z.]+/pd/(?:[^/\"]+/)?([A-Z0-9]{10})", page)

    release_date = datetime(1970, 1, 1, tzinfo=UTC)
    if released:
        try:
            release_date = datetime.strptime(released[0], "%m/%d/%Y").replace(
                tzinfo=UTC
            )
        except ValueError:
            pass

    sequence = None
    seq = re.search(r"(?:Volume|Book|Vol\.)\s*([\d.]+)", name)
    if seq:
        sequence = seq.group(1)

    title, subtitle = _split_title(name)
    audible_asin = asin.group(1) if asin else None
    return StoreBook(
        id=audible_asin or make_id("soundbooth", str(product_id)),
        title=title,
        subtitle=subtitle,
        authors=authors,
        narrators=narrators,
        cover=cover,
        release_date=release_date,
        runtime_min=_length(" ".join(length)),
        info=SourceInfo(
            source="soundbooth",
            url=url,
            store_key=str(product_id),
            publisher=imprint[0] if imprint else PUBLISHER,
            series=series[0] if series else None,
            sequence=sequence,
            audible_asin=audible_asin,
        ),
    )


async def _get(client_session: ClientSession, url: str, **params: str) -> str | None:
    try:
        async with client_session.get(
            url, params=params or None, headers=HEADERS, timeout=TIMEOUT
        ) as r:
            if not r.ok:
                logger.warning("Soundbooth: page refused", url=url, status=r.status)
                return None
            return await r.text()
    except Exception as e:
        logger.warning("Soundbooth: page failed", url=url, error=str(e))
        return None


async def _page(
    client_session: ClientSession, url: str, gate: asyncio.Semaphore
) -> str | None:
    hit = _pages.get(url)
    if hit and time.time() - hit[0] < PAGE_TTL:
        return hit[1]
    async with gate:
        page = await _get(client_session, url)
    if page is not None:
        _pages[url] = (time.time(), page)
    return page


async def search(
    client_session: ClientSession, query: str, max_books: int = MAX_BOOKS
) -> list[StoreBook]:
    query = query.strip()
    if not query:
        return []
    raw = await _get(
        client_session,
        f"{BASE_URL}/wp-json/wc/store/v1/products",
        search=query,
        per_page=str(max_books),
    )
    if raw is None:
        return []
    try:
        from pydantic import TypeAdapter

        products = TypeAdapter(list[_StoreProduct]).validate_json(raw)
    except ValueError as e:
        logger.warning("Soundbooth: unexpected search answer", error=str(e))
        return []

    gate = asyncio.Semaphore(CONCURRENCY)
    pages = await asyncio.gather(
        *[_page(client_session, p.permalink, gate) for p in products]
    )
    books: list[StoreBook] = []
    for product, page in zip(products, pages, strict=True):
        if not page:
            continue
        book = parse_product(
            page,
            product.id,
            product.permalink,
            product.images[0].src if product.images else None,
        )
        # Bundles, merch and gift cards have no author line.
        if book and book.authors:
            books.append(book)
    logger.debug("Soundbooth search", query=query, books=len(books))
    return books


def clear_caches() -> None:
    _pages.clear()
