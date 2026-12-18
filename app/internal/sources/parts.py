"""A GraphicAudio book with no complete release: ask for its parts instead.

GraphicAudio sells long books in parts, and trackers often only carry the
parts ("The Way of Kings 2of5"). When the search for a whole book finds no
release of all of it, each part becomes a request of its own, for the same
people, and the whole-book request is taken back. Each part is then searched
and grabbed like any book, and later parts are picked up by the retry loop as
they appear. The parts land in the library one item per part.
"""

from aiohttp import ClientSession
from sqlmodel import Session, col, delete, select

from app.internal.audible.search import upsert_books
from app.internal.models import Audiobook, AudiobookRequest
from app.internal.sources import graphicaudio, persist
from app.internal.sources import info as source_info
from app.util.log import logger


def can_split(book: Audiobook) -> bool:
    details = source_info.get(book.asin)
    return bool(
        details
        and details.source == "graphicaudio"
        and details.parts > 1
        and details.part is None
        and details.part_urls
    )


async def split_into_parts(
    session: Session, client_session: ClientSession, book: Audiobook
) -> list[str]:
    """Requests each part of the book for everyone who asked for the whole
    book. Returns the ids of the parts now requested ([] if nothing changed)."""
    details = source_info.get(book.asin)
    if not details or not can_split(book):
        return []
    parts = await graphicaudio.fetch_parts(client_session, details.part_urls)
    if not parts:
        logger.warning("Parts: could not read the parts", book=book.asin)
        return []

    usernames = list(
        session.exec(
            select(AudiobookRequest.user_username).where(
                AudiobookRequest.asin == book.asin
            )
        ).all()
    )
    if not usernames:
        return []

    infos = {graphicaudio.part_id(p): graphicaudio.part_info(p) for p in parts}
    persist.save(session, infos)
    stored = upsert_books(
        session,
        [
            Audiobook(
                asin=graphicaudio.part_id(p),
                title=graphicaudio.part_title(p),
                subtitle=None,
                authors=p.authors,
                narrators=["Full Cast", *p.cast[:3]],
                cover_image=p.cover,
                release_date=p.release_date or book.release_date,
                runtime_length_min=p.runtime_min,
            )
            for p in parts
        ],
    )
    wanted = [b.asin for b in stored if not b.fulfilled and not b.in_library]
    existing = {
        (r.asin, r.user_username)
        for r in session.exec(
            select(AudiobookRequest).where(col(AudiobookRequest.asin).in_(wanted))
        ).all()
    }
    for asin in wanted:
        for username in usernames:
            if (asin, username) not in existing:
                session.add(AudiobookRequest(asin=asin, user_username=username))
    _ = session.execute(
        delete(AudiobookRequest).where(col(AudiobookRequest.asin) == book.asin)
    )
    book.admin_note = (
        f"No complete release was found, so its {len(parts)} parts were "
        + "requested one by one."
    )
    session.add(book)
    session.commit()
    logger.info(
        "Parts: requested the parts of a book instead",
        book=book.asin,
        parts=wanted,
        users=usernames,
    )
    return wanted
