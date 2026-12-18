from typing import Annotated

from aiohttp import ClientSession
from fastapi import APIRouter, Depends, Query, Security
from sqlmodel import Session

from app.internal.audible.search import SORT_LABELS, SearchSort
from app.internal.audible.types import audible_region_type, get_region_from_settings
from app.internal.auth.authentication import ABRAuth, DetailedUser
from app.internal.models import GroupEnum
from app.internal.prowlarr.util import prowlarr_config
from app.internal.ranking.quality import quality_config
from app.internal.sources.ids import SOURCE_LABELS, Source
from app.routers.api.search import search_books
from app.routers.api.search import search_suggestions as api_search_suggestions
from app.util.connection import get_connection
from app.util.db import get_session
from app.util.log import logger
from app.util.templates import catalog_response
from app.util.toast import ToastException

from . import manual

router = APIRouter(prefix="/search")

router.include_router(manual.router)


@router.get("")
async def read_search(
    client_session: Annotated[ClientSession, Depends(get_connection)],
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[DetailedUser, Security(ABRAuth())],
    query: Annotated[str | None, Query(alias="q")] = None,
    num_results: int = 20,
    page: int = 0,
    region: audible_region_type | None = None,
    title: str | None = None,
    author: str | None = None,
    narrator: str | None = None,
    sort: SearchSort = "relevance",
    source: Source = "audible",
):
    if region is None:
        region = get_region_from_settings()
    try:
        results = await search_books(
            session=session,
            client_session=client_session,
            user=user,
            query=query,
            num_results=num_results,
            page=page,
            region=region,
            title=title,
            author=author,
            narrator=narrator,
            sort=sort,
            source=source,
        )

        prowlarr_configured = prowlarr_config.is_valid(session)

        return catalog_response(
            "Search.Index",
            user=user,
            search_term=query or "",
            title_term=title or "",
            author_term=author or "",
            narrator_term=narrator or "",
            sort=sort,
            sort_labels=SORT_LABELS,
            source=source,
            source_labels=SOURCE_LABELS,
            searched=bool(query or title or author or narrator),
            search_results=results,
            selected_region=region,
            page=page,
            auto_start_download=quality_config.get_auto_download(session)
            and user.is_above(GroupEnum.trusted),
            prowlarr_configured=prowlarr_configured,
        )

    except Exception as e:
        session.rollback()
        logger.error("Error during search", error=e)
        raise ToastException(
            "An error occurred while searching for books. Please try again later."
        ) from e


@router.get("/hx-suggestions")
async def search_suggestions(
    query: Annotated[str, Query(alias="q")],
    user: Annotated[DetailedUser, Security(ABRAuth())],
    region: audible_region_type | None = None,
):
    if query.strip():
        suggestions = await api_search_suggestions(query, user, region)
    else:
        suggestions = []
    return catalog_response(
        "Search.Suggestions",
        id="search-suggestions",
        suggestions=suggestions,
    )
