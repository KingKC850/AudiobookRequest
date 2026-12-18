from typing import Annotated

from aiohttp import ClientSession
from fastapi import APIRouter, Depends, HTTPException, Query, Security
from sqlmodel import Session

from app.internal.audible.search import (
    SearchSort,
    get_search_suggestions,
    upsert_books,
)
from app.internal.audible.types import (
    audible_region_type,
    audible_regions,
    get_region_from_settings,
)
from app.internal.audiobookshelf.client import abs_mark_downloaded_flags
from app.internal.auth.authentication import AnyAuth, DetailedUser
from app.internal.models import AudiobookWithRequests
from app.internal.series.config import series_config
from app.internal.sources.ids import Source
from app.internal.sources.search import search_source
from app.util.connection import get_connection
from app.util.db import get_session

router = APIRouter(prefix="/search", tags=["Search"])


@router.get("", response_model=list[AudiobookWithRequests])
async def search_books(
    session: Annotated[Session, Depends(get_session)],
    client_session: Annotated[ClientSession, Depends(get_connection)],
    user: Annotated[DetailedUser, Security(AnyAuth())],
    query: Annotated[
        str | None,
        Query(alias="q", description="Search term (title, author, narrator)."),
    ] = None,
    num_results: Annotated[int, Query(description="Number of results to return.")] = 20,
    page: Annotated[int, Query(description="Page number, starting at 0.")] = 0,
    region: Annotated[
        audible_region_type | None,
        Query(description="Audible region. Defaults to the configured region."),
    ] = None,
    title: Annotated[
        str | None, Query(description="Only books with this in the title.")
    ] = None,
    author: Annotated[
        str | None, Query(description="Only books by this author.")
    ] = None,
    narrator: Annotated[
        str | None, Query(description="Only books read by this narrator.")
    ] = None,
    sort: Annotated[
        SearchSort, Query(description="Order of the results.")
    ] = "relevance",
    source: Annotated[
        Source,
        Query(
            description=(
                "Where to search. graphicaudio and soundbooth search the "
                "publisher's own store and its titles on Audible."
            )
        ),
    ] = "audible",
):
    if region is None:
        region = get_region_from_settings()
    if audible_regions.get(region) is None:
        raise HTTPException(status_code=400, detail="Invalid region")
    if query or title or author or narrator:
        results = await search_source(
            session,
            client_session,
            source,
            query or "",
            num_results=num_results,
            page=page,
            audible_region=region,
            title=title,
            author=author,
            narrator=narrator,
            sort=sort,
            language_filter=series_config.get_language_filter(session),
        )
    else:
        results = []

    # refreshes the "requests" without overwriting fulfilled/admin_note
    merged = upsert_books(session, results)

    # Check ABS for existing books and mark as fulfilled if found
    await abs_mark_downloaded_flags(session, client_session, merged)

    return [
        AudiobookWithRequests(
            book=book,
            requests=book.requests,
            username=user.username,
        )
        for book in merged
    ]


@router.get("/suggestions", response_model=list[str])
async def search_suggestions(
    query: Annotated[str, Query(alias="q", description="Search term.")],
    _: Annotated[DetailedUser, Security(AnyAuth())],
    region: Annotated[
        audible_region_type | None,
        Query(description="Audible region. Defaults to the configured region."),
    ] = None,
):
    if region is None:
        region = get_region_from_settings()
    async with ClientSession() as client_session:
        return await get_search_suggestions(client_session, query, region)
