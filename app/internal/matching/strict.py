"""Strict release matching for automatic downloads.

The default ranking is fuzzy: it sorts every result and the best one wins, even
when nothing really matches (a request for "Day" by Elie Wiesel can end up with
a book written by somebody named Day). That is fine for a list a human picks
from, but not for a download nobody reviews.

A strict match requires the release to contain BOTH the whole core title as a
phrase and the surname of one of the authors. A release that names a different
narrator than the requested one is a different edition and never matches.

Dramatized (full cast) productions such as GraphicAudio's are their own
edition: a request for one only matches a release that says it is dramatized
(narrators are not compared, casts are listed too unevenly), and a request for
the narrated edition never matches a release that says it is GraphicAudio or a
dramatization. A title sold in parts ("Warbreaker (1 of 3)") only matches a
release of that same part; a whole book never matches a release of one part.
"""

import re

from app.internal.matching.text import (
    core_title,
    full_title_regex,
    norm,
    person,
    query_title,
    surnames,
    title_regex,
    without_notes,
)
from app.internal.models import Audiobook, ManualBookRequest, ProwlarrSource
from app.internal.sources.ids import is_dramatized, parts_named

__all__ = [
    "Book",
    "book_is_dramatized",
    "core_title",
    "norm",
    "person",
    "query_title",
    "search_title",
    "strict_matches",
    "surnames",
    "title_regex",
]

type Book = Audiobook | ManualBookRequest

_BY = re.compile(r"\s+by\s+")
# Says a release is a dramatization. "Full cast" alone is not enough here:
# plenty of narrated editions are read by several people.
_DRAMATIZED_RELEASE = (
    " dramatized ",
    " dramatised ",
    " graphicaudio ",
    " graphic audio ",
    " full cast ",
)
_GRAPHICAUDIO = (" graphicaudio ", " graphic audio ")


def _cast_surnames(book: Book) -> list[str]:
    return surnames([n for n in book.narrators or [] if "cast" not in n.lower()])


def unlabelled_dramatizations(
    book: Book, sources: list[ProwlarrSource]
) -> list[ProwlarrSource]:
    """Releases of a dramatized book's title and author that say nothing about
    which production they are: no "dramatized" or "GraphicAudio" in the name
    and no narrators from the indexer. Never grabbed automatically, since the
    narrated edition looks the same, but worth naming to an admin."""
    if not book_is_dramatized(book):
        return []
    title_re = title_regex(book.title)
    authors = surnames(book.authors)
    if title_re is None or not authors:
        return []
    wanted_parts = parts_named(book.title)
    found: list[ProwlarrSource] = []
    for source in sources:
        meta = source.book_metadata
        if meta.narrators:
            continue
        hay = norm(" ".join([source.title, *meta.authors]))
        if not title_re.search(hay) or not any(f" {a} " in hay for a in authors):
            continue
        if any(m in hay for m in _DRAMATIZED_RELEASE):
            continue
        if not _parts_ok(wanted_parts, parts_named(source.title)):
            continue
        found.append(source)
    return found


def book_is_dramatized(book: Book) -> bool:
    if isinstance(book, Audiobook):
        return book.dramatized
    return is_dramatized(book.title, book.subtitle)


def search_title(book: Book) -> str:
    """What the indexers are searched for. A dramatization is searched without
    its notes: "The Way of Kings [Dramatized Adaptation]" finds nothing on most
    trackers, which file it as "The Way of Kings" by GraphicAudio. Strict
    matching still tells the editions and parts apart."""
    if book_is_dramatized(book):
        return without_notes(book.title) or book.title
    return book.title


def _parts_ok(wanted: set[tuple[int, int]], found: set[tuple[int, int]]) -> bool:
    if wanted:
        return found == wanted
    if not found:
        return True
    # a whole book: only a release holding every part of it
    total = max(m for _, m in found)
    return {n for n, m in found if m == total} == set(range(1, total + 1))


def strict_matches(
    book: Book,
    sources: list[ProwlarrSource],
    *,
    require_narrator: bool = False,
    narrator_in_query: bool = False,
    min_seeders: int = 0,
) -> list[ProwlarrSource]:
    """Returns the sources that strictly match the book, best first.

    `sources` should already be in ranked order: that order is kept between
    releases that are equally close to the requested edition.

    narrator_in_query: the search itself was filtered by narrator, so results
    without narrator metadata are treated as that narrator's edition.
    """
    title = norm(core_title(book.title)).strip()
    title_re = title_regex(book.title)
    full_re = full_title_regex(book.title)
    authors = surnames(book.authors)
    dramatized = book_is_dramatized(book)
    # a cast list says nothing reliable about which production a release is
    narrators = [] if dramatized else surnames(book.narrators)
    # ...but when an indexer lists a release's narrators, two of the book's
    # own cast members there do mark the dramatized production
    cast: set[str] = set(_cast_surnames(book)) if dramatized else set()
    wanted_parts = parts_named(book.title)
    if not title or title_re is None or not authors:
        return []

    matches: list[tuple[tuple[bool, bool, int, int], ProwlarrSource]] = []
    for source in sources:
        meta = source.book_metadata
        hay = norm(" ".join([source.title, *meta.authors, *meta.narrators]))
        if not title_re.search(hay):
            continue
        says_dramatized = any(m in hay for m in _DRAMATIZED_RELEASE) or (
            len(cast & set(surnames(meta.narrators))) >= 2
        )
        says_graphicaudio = any(m in hay for m in _GRAPHICAUDIO)
        release_parts = parts_named(source.title)
        # "The Way of Kings Complete 1-5 Series, Graphic Audio": GraphicAudio
        # names its own productions, so the title stands in for the author.
        if not any(f" {a} " in hay for a in authors) and not (
            dramatized and says_graphicaudio
        ):
            continue
        # Trackers often list the parts of a GraphicAudio book as "The Way of
        # Kings (Part 2 of 5)" with nothing else to go by. The exact part label
        # is taken as enough, as long as no narrator is named for the release.
        part_label_only = bool(
            wanted_parts and release_parts == wanted_parts and not meta.narrators
        )
        if dramatized and not says_dramatized and not part_label_only:
            continue
        if not dramatized and says_dramatized:
            continue
        if not _parts_ok(wanted_parts, release_parts):
            continue

        release_narrators = surnames(meta.narrators)
        narrator_ok = any(f" {n} " in hay for n in narrators)
        if narrator_in_query and not meta.narrators:
            narrator_ok = True
        if narrators and not narrator_ok:
            # The indexer says who reads this release and it is someone else:
            # a different edition. Never grab it.
            if release_narrators:
                continue
            # Narrator unknown: only allowed when a narrator is not required.
            if require_narrator:
                continue

        if source.protocol == "torrent" and source.seeders < min_seeders:
            continue

        # A title like "Star Wars: Thrawn" shortens to "Star Wars", which every
        # book of that series matches. A release naming the whole title wins.
        whole_title = bool(full_re and full_re.search(hay))

        # Then prefer the closest edition: fewest narrators that were not asked for
        # (full-cast versions lose), then fewest extra words in the release
        # title ("... (Hörbuch mit voller Besetzung)" loses).
        extra_narrators = len([n for n in release_narrators if n not in narrators])
        release_title = norm(_BY.split(source.title, maxsplit=1)[0])
        extra_words = max(0, len(release_title.split()) - len(title.split()))
        matches.append(
            ((whole_title, narrator_ok, -extra_narrators, -extra_words), source)
        )

    # sort() is stable, so equally close editions keep their ranked order
    matches.sort(key=lambda m: m[0], reverse=True)
    return [source for _, source in matches]
