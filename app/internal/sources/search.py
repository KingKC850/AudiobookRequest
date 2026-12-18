"""Search one source: Audible, or a publisher with a store of its own.

For GraphicAudio and Soundbooth Theater both places are asked: the publisher's
store (phase 2: titles Audible does not sell) and Audible filtered to that
publisher (phase 1: titles it does sell, with their real ASIN). Store results
come first. A store book that Audible sells too is dropped in favour of the
Audible one, so a book is only ever requested under one id.
"""

import asyncio
from datetime import datetime

from aiohttp import ClientSession
from sqlmodel import Session

from app.internal.audible.search import SearchSort, search_audible_books
from app.internal.audible.types import audible_region_type
from app.internal.matching.text import norm, surnames, without_notes
from app.internal.models import Audiobook
from app.internal.series.memo import SeriesRef, remember
from app.internal.sources import graphicaudio, persist, soundbooth
from app.internal.sources.ids import AUDIBLE_PUBLISHERS, Source, is_store_id
from app.internal.sources.info import SourceInfo
from app.util.log import logger


def _book(
    book_id: str,
    title: str,
    subtitle: str | None,
    authors: list[str],
    narrators: list[str],
    cover: str | None,
    release_date: datetime,
    runtime_min: int,
) -> Audiobook:
    return Audiobook(
        asin=book_id,
        title=title,
        subtitle=subtitle,
        authors=authors,
        narrators=narrators,
        cover_image=cover,
        release_date=release_date,
        runtime_length_min=runtime_min,
    )


def _same_book(a: Audiobook, b: Audiobook) -> bool:
    if norm(without_notes(a.title)) != norm(without_notes(b.title)):
        return False
    theirs = surnames(b.authors)
    return any(s in theirs for s in surnames(a.authors))


def _by_author(books: list[Audiobook], author: str) -> list[Audiobook]:
    wanted = norm(author)
    return [
        b
        for b in books
        if any(norm(a) in wanted or wanted in norm(a) for a in b.authors)
    ]


async def _store(
    client_session: ClientSession, source: Source, query: str
) -> tuple[list[Audiobook], dict[str, SourceInfo]]:
    books: list[Audiobook] = []
    infos: dict[str, SourceInfo] = {}
    try:
        return await _store_search(client_session, source, query, books, infos)
    except Exception as e:
        # a store changing its pages must never break the Audible half
        logger.error("Store search failed", source=source, query=query, error=str(e))
        return [], {}


async def _store_search(
    client_session: ClientSession,
    source: Source,
    query: str,
    books: list[Audiobook],
    infos: dict[str, SourceInfo],
) -> tuple[list[Audiobook], dict[str, SourceInfo]]:
    if source == "graphicaudio":
        for b in await graphicaudio.search(client_session, query):
            books.append(
                _book(
                    b.id,
                    b.title,
                    None,
                    b.authors,
                    b.narrators,
                    b.cover,
                    b.release_date,
                    b.runtime_min,
                )
            )
            infos[b.id] = b.info
    elif source == "soundbooth":
        for b in await soundbooth.search(client_session, query):
            books.append(
                _book(
                    b.id,
                    b.title,
                    b.subtitle,
                    b.authors,
                    b.narrators,
                    b.cover,
                    b.release_date,
                    b.runtime_min,
                )
            )
            infos[b.id] = b.info
    return books, infos


async def search_source(
    session: Session,
    client_session: ClientSession,
    source: Source,
    query: str,
    *,
    num_results: int = 20,
    page: int = 0,
    audible_region: audible_region_type | None = None,
    title: str | None = None,
    author: str | None = None,
    narrator: str | None = None,
    sort: SearchSort = "relevance",
    language_filter: bool = True,
) -> list[Audiobook]:
    audible = search_audible_books(
        client_session=client_session,
        query=query,
        num_results=num_results,
        page=page,
        audible_region=audible_region,
        title=title,
        author=author,
        narrator=narrator,
        sort=sort,
        language_filter=language_filter,
        publisher=AUDIBLE_PUBLISHERS.get(source),
    )
    if source == "audible":
        return await audible

    store_query = " ".join(
        x for x in [(query or "").strip(), (title or "").strip()] if x
    )
    if not store_query and author:
        store_query = author.strip()
    if page > 0 or not store_query:
        # the stores are not paged: all of their matches are on the first page
        return await audible

    (store_books, infos), audible_books = await asyncio.gather(
        _store(client_session, source, store_query), audible
    )

    if author and (query or title):
        store_books = _by_author(store_books, author)
    if narrator:
        wanted = norm(narrator)
        store_books = [
            b
            for b in store_books
            if any(norm(n) in wanted or wanted in norm(n) for n in b.narrators)
        ]

    audible_ids = {b.asin for b in audible_books}
    kept: list[Audiobook] = []
    for book in store_books:
        if book.asin in audible_ids:
            continue
        twin = next((a for a in audible_books if _same_book(book, a)), None)
        if twin is not None and is_store_id(book.asin):
            # Audible sells this one too: request it under its ASIN.
            continue
        kept.append(book)

    for book in kept:
        details = infos.get(book.asin)
        if details and details.series_id and details.series:
            # links the card to the store series, which can be watched
            remember(
                book.asin,
                SeriesRef(
                    asin=details.series_id,
                    title=details.series,
                    sequence=details.sequence,
                ),
            )

    persist.save(
        session,
        {
            b.asin: infos[b.asin]
            for b in kept
            if is_store_id(b.asin) and b.asin in infos
        },
    )
    return [*kept, *audible_books]
