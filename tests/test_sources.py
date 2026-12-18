"""GraphicAudio and Soundbooth Theater as search sources."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from aiohttp import ClientSession
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.internal.library.index import LibraryIndex
from app.internal.matching.strict import search_title, strict_matches
from app.internal.models import (
    Audiobook,
    BookMetadata,
    ProwlarrSource,
    TorrentSource,
)
from app.internal.sources import graphicaudio, info, persist, soundbooth
from app.internal.sources import search as source_search
from app.internal.sources.ids import (
    is_audible_asin,
    is_dramatized,
    is_store_id,
    make_id,
    parts_named,
    source_of,
)
from app.internal.sources.info import SourceInfo
from tests.http import as_dict, as_list, json_list, json_object

# Cut down from the real product page of The Way of Kings 1 of 5.
GA_PART_PAGE = """
<html><head><title>The Stormlight Archive 1: The Way of Kings 1 of 5 [Dramatized Adaptation]</title></head>
<body>
<script>{"sku":"STORMLIGHT0101","name":"x"}</script>
<link itemprop="image" href="https://www.graphicaudio.net/media/catalog/product/wok1.jpg" />
<h1 class="product-name page-title"">
    <div data-ui-id="page-title-wrapper" itemprop="name">
        <div class="series-name" style="margin-bottom: 5px">
            <a href="https://www.graphicaudio.net/our-productions/series/s-z/stormlight-archive.html">
                <span aria-hidden="trie">Stormlight Archive</span>
            </a>
        </div>
        <div class="episode-name">
            <span class="screen-readers-only">Episode number </span>1 :     The Way of Kings (1 of 5)     </div>
    </div>
    <div class="dramatized-adaptation">[Dramatized Adaptation]</div>
</h1>
<a href="https://www.graphicaudio.net/our-productions/authors/brandon-sanderson.html"><div itemprop="author">Brandon Sanderson</div></a>
<div class="product-release-date">Release Date: Mar 21, 2016            </div>
<div class="product-runningtime">Approximate Running Time: 7&nbsp;Hours</div>
<div class="product-isbn">ISBN #: 9781648813542</div>
<div class="attribute-label">Starring</div>
<div class="attribute-value"><a class="credit" href="https://www.graphicaudio.net/credits/search/result/?credits_starring=Dylan Lynch">Dylan Lynch</a> as <a class="credit" href="x">narrator</a>, <a class="credit" href="https://www.graphicaudio.net/credits/search/result/?credits_starring=Robbie Gay">Robbie Gay</a> as <a class="credit" href="y">Kaladin Stormblessed</a></div>
</body></html>
"""

SBT_PAGE = """
<h1 class="product_title entry-title balance-text d-none d-md-block">Falls of Redemption, Volume 1: Land of Gods</h1><h3>By <a href="https://soundbooththeater.com/team/justin-sloan/">Justin Sloan</a></h3><p class="price"></p>
<ul class="audiobook-meta"><li><span>Series: </span><a href="https://soundbooththeater.com/series/falls-of-redemption/">Falls of Redemption</a></li><li><span>Narration: </span><a href="https://soundbooththeater.com/team/jeff-hays/">Jeff Hays</a></li><li><span>Length: </span>8 hours and 47 minutes</li></ul>
{audible}
<ul class="audiobook-meta"><li><span>Release Date: </span>04/11/2017</li><li><span>Imprint: </span>Soundbooth Theater</li></ul>
"""
SBT_AUDIBLE = '<div class="buy-ab button white"><a href="https://www.audible.com/pd/B06Y4BSZH5/?source_code=X" target="_blank">Buy On Audible</a></div>'


WHOLE_RELEASE = (
    "Sanderson - The Way of Kings (1 of 5) (2 of 5) (3 of 5) (4 of 5) (5 of 5) "
    + "[Dramatized Adaptation]"
)


def _book(
    asin: str,
    title: str,
    authors: list[str],
    narrators: list[str] | None = None,
) -> Audiobook:
    return Audiobook(
        asin=asin,
        title=title,
        subtitle=None,
        authors=authors,
        narrators=narrators or [],
        cover_image=None,
        release_date=datetime(2020, 1, 1, tzinfo=UTC),
        runtime_length_min=600,
    )


def _torrent(title: str, narrators: list[str] | None = None) -> TorrentSource:
    return TorrentSource(
        guid=title,
        indexer_id=1,
        indexer="MockIndexer",
        title=title,
        size=100_000_000,
        publish_date=datetime(2024, 1, 1, tzinfo=UTC),
        info_url=None,
        indexer_flags=[],
        seeders=10,
        leechers=0,
        book_metadata=BookMetadata(authors=[], narrators=narrators or []),
    )


def _titles(sources: list[ProwlarrSource]) -> list[str]:
    return [s.title for s in sources]


# -- ids -------------------------------------------------------------------
def test_ids() -> None:
    assert make_id("graphicaudio", "STORMLIGHT01") == "ga-stormlight01"
    assert make_id("soundbooth", "407621") == "sbt-407621"
    assert source_of("ga-stormlight01") == "graphicaudio"
    assert source_of("sbt-407621") == "soundbooth"
    assert source_of("B06Y4BSZH5") == "audible"
    assert is_store_id("ga-x") and not is_store_id("B06Y4BSZH5")
    assert is_audible_asin("B06Y4BSZH5") and is_audible_asin("1645417913")
    # the store id must not look like an ASIN to tools reading folder names
    assert not is_audible_asin("ga-stormlight01")
    assert parts_named("Warbreaker (1 of 3) [Dramatized Adaptation]") == {(1, 3)}
    assert parts_named("The Way of Kings") == set()
    assert is_dramatized("Fourth Wing [Dramatized Adaptation]")
    assert is_dramatized("Fourth Wing", "GraphicAudio")
    assert not is_dramatized("Fourth Wing", "Recorded Books")


# -- GraphicAudio store ----------------------------------------------------
def test_graphicaudio_sitemap_and_grouping() -> None:
    xml = "".join(
        f"<url><loc>https://www.graphicaudio.net/{slug}.html</loc></url>"
        for slug in [
            "the-stormlight-archive-1-the-way-of-kings-1-of-5",
            "the-stormlight-archive-1-the-way-of-kings-2-of-5",
            "the-stormlight-archive-1-the-way-of-kings-1-of-5-mp3-cd",
            "the-stormlight-archive-series-set",
            "the-stormlight-archive-2-words-of-radiance-1-of-5",
            "our-productions/authors",
        ]
    )
    urls = graphicaudio.parse_sitemap(xml)
    assert len(urls) == 3  # CD edition, set and category page left out
    hits = [
        u
        for u in urls
        if graphicaudio.slug_matches(graphicaudio.slug_of(u), "Way of Kings")
    ]
    grouped = graphicaudio.group_urls(hits)
    assert list(grouped) == ["the-stormlight-archive-1-the-way-of-kings"]
    assert len(grouped["the-stormlight-archive-1-the-way-of-kings"]) == 2


def test_graphicaudio_product_page() -> None:
    part = graphicaudio.parse_product(GA_PART_PAGE, "https://x/wok-1-of-5.html")
    assert part is not None
    assert part.sku == "STORMLIGHT0101"
    assert part.title == "The Way of Kings"
    assert (part.part, part.parts) == (1, 5)
    assert part.series == "Stormlight Archive" and part.sequence == "1"
    assert part.authors == ["Brandon Sanderson"]
    assert part.cast == ["Dylan Lynch", "Robbie Gay"]
    assert part.isbn == "9781648813542"
    assert part.release_date == datetime(2016, 3, 21, tzinfo=UTC)
    assert part.runtime_min == 420
    assert part.cover and part.cover.endswith("wok1.jpg")

    second = part.model_copy(
        update={
            "sku": "STORMLIGHT0102",
            "part": 2,
            "isbn": "9781648813566",
            "url": "u2",
        }
    )
    book = graphicaudio.to_book([second, part])
    assert book.id == "ga-stormlight01"
    assert book.title == "The Way of Kings [Dramatized Adaptation]"
    assert book.runtime_min == 840
    assert book.narrators[0] == "Full Cast"
    assert book.info.isbns == ["9781648813542", "9781648813566"]
    assert book.info.parts == 5 and book.info.publisher == "GraphicAudio"


# -- Soundbooth Theater store ----------------------------------------------
def test_soundbooth_product_page() -> None:
    on_audible = soundbooth.parse_product(
        SBT_PAGE.format(audible=SBT_AUDIBLE), 407621, "https://sbt/land", None
    )
    assert on_audible is not None
    # Audible sells it: requested under its real ASIN
    assert on_audible.id == "B06Y4BSZH5"
    assert on_audible.authors == ["Justin Sloan"]
    assert on_audible.narrators == ["Jeff Hays"]
    assert on_audible.runtime_min == 8 * 60 + 47
    assert on_audible.release_date == datetime(2017, 4, 11, tzinfo=UTC)
    assert on_audible.info.series == "Falls of Redemption"
    assert on_audible.info.sequence == "1"

    store_only = soundbooth.parse_product(
        SBT_PAGE.format(audible=""), 407621, "https://sbt/land", None
    )
    assert store_only is not None and store_only.id == "sbt-407621"


# -- matching --------------------------------------------------------------
def test_dramatized_request_only_matches_dramatized_releases() -> None:
    info.memo["ga-stormlight01"] = SourceInfo(source="graphicaudio", parts=5)
    book = _book(
        "ga-stormlight01",
        "The Way of Kings [Dramatized Adaptation]",
        ["Brandon Sanderson"],
        ["Full Cast", "Dylan Lynch"],
    )
    sources: list[ProwlarrSource] = [
        _torrent("Brandon Sanderson - The Way of Kings", narrators=["Kate Reading"]),
        _torrent("Brandon Sanderson - The Way of Kings (GraphicAudio) 1 of 5"),
        _torrent("Brandon Sanderson - The Way of Kings [GraphicAudio] (1-5 of 5)"),
        _torrent(
            WHOLE_RELEASE,
            narrators=["Someone Else"],
        ),
    ]
    # Narrated edition: wrong production. Part 1 alone: not the whole book.
    assert _titles(strict_matches(book, sources)) == [
        WHOLE_RELEASE,
    ]


def test_narrated_request_skips_graphicaudio() -> None:
    book = _book("B003ZWFO7E", "The Way of Kings", ["Brandon Sanderson"])
    sources: list[ProwlarrSource] = [
        _torrent("Brandon Sanderson - The Way of Kings (GraphicAudio)"),
        _torrent("Brandon Sanderson - The Way of Kings"),
    ]
    assert _titles(strict_matches(book, sources)) == [
        "Brandon Sanderson - The Way of Kings"
    ]


def test_part_request_needs_that_part() -> None:
    book = _book(
        "1645417913",
        "Warbreaker (1 of 3) [Dramatized Adaptation]",
        ["Brandon Sanderson"],
    )
    sources: list[ProwlarrSource] = [
        _torrent("Sanderson - Warbreaker (2 of 3) [Dramatized Adaptation]"),
        _torrent("Sanderson - Warbreaker (1 of 3) [Dramatized Adaptation]"),
    ]
    assert _titles(strict_matches(book, sources)) == [
        "Sanderson - Warbreaker (1 of 3) [Dramatized Adaptation]"
    ]


# -- library ---------------------------------------------------------------
def test_library_tells_editions_apart() -> None:
    index = LibraryIndex()
    index.load(
        [
            (
                "B003ZWFO7E",
                "The Way of Kings",
                "Brandon Sanderson",
                None,
                "Macmillan Audio",
            ),
            (None, "Fourth Wing", "Rebecca Yarros", None, "GraphicAudio"),
            (None, "Something Else", "Somebody", "978-1-64881-298-9", None),
        ]
    )
    # owning the narrated edition does not mean owning the GraphicAudio one
    assert not index.owns(
        "ga-stormlight01",
        "The Way of Kings [Dramatized Adaptation]",
        ["Brandon Sanderson"],
        dramatized=True,
    )
    # an item tagged with GraphicAudio as publisher is the dramatized edition
    assert index.owns(
        "ga-empyrean01",
        "Fourth Wing [Dramatized Adaptation]",
        ["Rebecca Yarros"],
        dramatized=True,
    )
    # the ISBN of any part is enough
    assert index.owns(
        "ga-mistborn01",
        "The Final Empire [Dramatized Adaptation]",
        ["Brandon Sanderson"],
        isbns=["9781648812989"],
        dramatized=True,
    )


# -- searching ---------------------------------------------------------------
@pytest.fixture
def fake_sources(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    seen: dict[str, object] = {}

    async def audible(**kwargs: object) -> list[Audiobook]:
        seen["publisher"] = kwargs.get("publisher")
        return [
            _book(
                "1645417913",
                "Warbreaker (1 of 3) [Dramatized Adaptation]",
                ["Brandon Sanderson"],
            ),
            _book(
                "B0DUPLICATE", "Elantris [Dramatized Adaptation]", ["Brandon Sanderson"]
            ),
        ]

    async def ga(
        client_session: ClientSession, query: str, max_books: int = 8
    ) -> list[graphicaudio.StoreBook]:
        seen["store_query"] = query
        _ = client_session, max_books

        def store(key: str, title: str) -> graphicaudio.StoreBook:
            return graphicaudio.StoreBook(
                id=make_id("graphicaudio", key),
                title=title,
                authors=["Brandon Sanderson"],
                narrators=["Full Cast"],
                cover=None,
                release_date=datetime(2016, 3, 21, tzinfo=UTC),
                runtime_min=2220,
                info=SourceInfo(
                    source="graphicaudio",
                    url=f"https://www.graphicaudio.net/{key}.html",
                    store_key=key,
                    publisher="GraphicAudio",
                    series="Stormlight Archive",
                    sequence="1",
                    parts=5,
                    isbns=["9781648813542"],
                ),
            )

        return [
            store("STORMLIGHT01", "The Way of Kings [Dramatized Adaptation]"),
            # Audible sells this one too: the Audible result wins
            store("ELANTRIS", "Elantris [Dramatized Adaptation]"),
        ]

    monkeypatch.setattr(source_search, "search_audible_books", audible)
    monkeypatch.setattr(graphicaudio, "search", ga)
    return seen


def test_search_graphicaudio(
    admin_client: TestClient, db: Session, fake_sources: dict[str, object]
) -> None:
    response = admin_client.get("/api/search?q=sanderson&source=graphicaudio")
    assert response.status_code == 200
    books = [as_dict(as_dict(r)["book"]) for r in json_list(response)]
    assert [b["asin"] for b in books] == [
        "ga-stormlight01",
        "1645417913",
        "B0DUPLICATE",
    ]
    assert fake_sources["publisher"] == "GraphicAudio"
    assert books[0]["source"] == "graphicaudio"
    assert as_dict(books[0]["source_details"])["isbns"] == ["9781648813542"]
    assert books[1]["source"] == "audible"

    # kept across a restart: the details are in the Config table
    persist.reset()
    persist.load(db)
    stored = info.get("ga-stormlight01")
    assert stored is not None and stored.parts == 5
    assert info.get("ga-elantris") is None

    # requesting it works like any book, and the stages API carries the details
    created = admin_client.post("/api/requests/ga-stormlight01")
    assert created.status_code == 200, created.text
    stages = [
        as_dict(as_dict(as_dict(r)["result"])["book"])
        for r in json_list(admin_client.get("/api/retry/stages"))
    ]
    row = next(b for b in stages if b["asin"] == "ga-stormlight01")
    url = as_dict(row["source_details"])["url"]
    assert isinstance(url, str) and url.endswith("STORMLIGHT01.html")

    page = admin_client.get("/search?q=sanderson&source=graphicaudio")
    assert page.status_code == 200
    assert (
        "bookCoverModalga_stormlight01" not in page.text
        or "getElementById" in page.text
    )
    assert 'name="source"' in page.text
    assert 'value="graphicaudio"' in page.text


def test_unknown_store_book_cannot_be_requested(admin_client: TestClient) -> None:
    response = admin_client.post("/api/requests/ga-nothing")
    assert response.status_code == 404


def test_library_book_in_parts() -> None:
    """Audiobookshelf holds a GraphicAudio book as one item per part, with
    titles such as "Oathbringer (2 of 6) [Dramatized Adaptation] : ..."."""
    index = LibraryIndex()

    def part(n: int, total: int = 6) -> tuple[None, str, str, None, str]:
        return (
            None,
            f"Oathbringer ({n} of {total}) [Dramatized Adaptation] : "
            + "The Stormlight Archive 3 (Stormlight Archive)",
            "Brandon Sanderson",
            None,
            "Macmillan Audio",  # wrong metadata on the real items
        )

    index.load([part(n) for n in range(1, 6)])
    whole = "Oathbringer [Dramatized Adaptation]"
    # part 6 missing: the whole book is not owned yet, part 2 is
    assert not index.owns(
        "ga-stormlight03", whole, ["Brandon Sanderson"], dramatized=True
    )
    assert index.owns(
        "B0PART2",
        "Oathbringer (2 of 6) [Dramatized Adaptation]",
        ["Brandon Sanderson"],
        dramatized=True,
    )
    assert not index.owns(
        "B0PART6",
        "Oathbringer (6 of 6) [Dramatized Adaptation]",
        ["Brandon Sanderson"],
        dramatized=True,
    )
    index.load([part(n) for n in range(1, 7)])
    assert index.owns("ga-stormlight03", whole, ["Brandon Sanderson"], dramatized=True)
    assert not index.owns("ga-x", whole, ["Somebody Else"], dramatized=True)
    # the narrated parts of another book do not stand in for a dramatization
    index.load([(None, f"Dune ({n} of 2)", "Frank Herbert") for n in (1, 2)])
    assert not index.owns(
        "ga-dune", "Dune [Dramatized Adaptation]", ["Frank Herbert"], dramatized=True
    )


def test_library_needs_every_part_isbn() -> None:
    index = LibraryIndex()
    index.load([("X", "Part one", "Somebody", "9781648812989", "GraphicAudio")])
    isbns = ["9781648812989", "9781648813009", "9781648813023"]
    title = "The Final Empire [Dramatized Adaptation]"
    authors = ["Brandon Sanderson"]
    assert not index.owns("ga-mistborn01", title, authors, isbns=isbns, dramatized=True)
    index.load(
        [
            ("X", f"Part {i}", "Somebody", isbn, "GraphicAudio")
            for i, isbn in enumerate(isbns)
        ]
    )
    assert index.owns("ga-mistborn01", title, authors, isbns=isbns, dramatized=True)


def test_dramatization_is_searched_without_its_note() -> None:
    info.memo["ga-stormlight01"] = SourceInfo(source="graphicaudio", parts=5)
    book = _book(
        "ga-stormlight01",
        "The Way of Kings [Dramatized Adaptation]",
        ["Brandon Sanderson"],
    )
    assert search_title(book) == "The Way of Kings"
    plain = _book("B003ZWFO7E", "The Way of Kings", ["Brandon Sanderson"])
    assert search_title(plain) == "The Way of Kings"
    assert parts_named("The Way of Kings 2of5") == {(2, 5)}


def test_mam_style_graphicaudio_release() -> None:
    """MAM files the whole GraphicAudio production as "The Way of Kings",
    narrated by "GraphicAudio"; the parts as "The Way of Kings 2of5"."""
    info.memo["ga-stormlight01"] = SourceInfo(source="graphicaudio", parts=5)
    book = _book(
        "ga-stormlight01",
        "The Way of Kings [Dramatized Adaptation]",
        ["Brandon Sanderson"],
    )
    sources: list[ProwlarrSource] = [
        _torrent("The Way of Kings", narrators=["Michael Kramer", "Kate Reading"]),
        _torrent("The Way of Kings 2of5", narrators=["GraphicAudio"]),
        _torrent("The Way of Kings 1 of 5", narrators=["GraphicAudio"]),
        _torrent("The Way of Kings", narrators=["GraphicAudio"]),
    ]
    for s in sources:
        s.book_metadata.authors = ["Brandon Sanderson"]
    matches = strict_matches(book, sources)
    assert len(matches) == 1
    assert matches[0].book_metadata.narrators == ["GraphicAudio"]
    assert matches[0].title == "The Way of Kings"


# -- books in parts, and GraphicAudio series ----------------------------------
GA_SERIES = "ga-series-s-z--stormlight-archive"
GA_SERIES_URL = (
    "https://www.graphicaudio.net/our-productions/series/s-z/stormlight-archive.html"
)


def _part(
    sequence: int, part: int, parts: int, released: bool = True
) -> graphicaudio.StorePart:
    titles = {1: "The Way of Kings", 2: "Words of Radiance"}
    when = (
        datetime(2016, 3, 21, tzinfo=UTC)
        if released
        else datetime(2099, 1, 1, tzinfo=UTC)
    )
    return graphicaudio.StorePart(
        url=f"https://www.graphicaudio.net/stormlight-{sequence}-{part}-of-{parts}.html",
        sku=f"STORMLIGHT{sequence:02d}{part:02d}",
        series="Stormlight Archive",
        series_url=GA_SERIES_URL,
        sequence=str(sequence),
        title=titles[sequence],
        part=part,
        parts=parts,
        authors=["Brandon Sanderson"],
        cast=["Dylan Lynch"],
        isbn=f"97816488{sequence:02d}{part:03d}",
        release_date=when,
        runtime_min=420,
    )


def _whole_way_of_kings(db: Session) -> Audiobook:
    parts = [_part(1, n, 5) for n in range(1, 6)]
    persist.save(
        db,
        {
            "ga-stormlight01": SourceInfo(
                source="graphicaudio",
                url=parts[0].url,
                store_key="STORMLIGHT01",
                publisher="GraphicAudio",
                series="Stormlight Archive",
                sequence="1",
                parts=5,
                isbns=[p.isbn or "" for p in parts],
                part_urls=[p.url for p in parts],
                series_id=GA_SERIES,
            )
        },
    )
    book = _book(
        "ga-stormlight01",
        "The Way of Kings [Dramatized Adaptation]",
        ["Brandon Sanderson"],
        ["Full Cast"],
    )
    db.add(book)
    db.commit()
    return book


def test_ga_series_id() -> None:
    assert graphicaudio.series_id(GA_SERIES_URL) == GA_SERIES
    assert graphicaudio.series_url(GA_SERIES) == GA_SERIES_URL
    part = _part(1, 2, 5)
    assert graphicaudio.part_id(part) == "ga-stormlight0102"
    assert graphicaudio.part_sequence(part) == "1.02"
    assert graphicaudio.part_title(part) == (
        "The Way of Kings (2 of 5) [Dramatized Adaptation]"
    )
    details = graphicaudio.part_info(part)
    assert details.parent == "ga-stormlight01" and details.part == 2


def test_book_without_a_whole_release_is_asked_for_in_parts(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlmodel import select

    from app.internal.models import AudiobookRequest
    from app.internal.sources import parts as source_parts

    book = _whole_way_of_kings(db)
    db.add(AudiobookRequest(asin=book.asin, user_username="trusted"))
    db.commit()
    assert source_parts.can_split(book)

    async def fetch(
        client_session: ClientSession, urls: list[str]
    ) -> list[graphicaudio.StorePart]:
        _ = client_session
        assert len(urls) == 5
        return [_part(1, n, 5) for n in range(1, 6)]

    monkeypatch.setattr(graphicaudio, "fetch_parts", fetch)

    async def run() -> list[str]:
        async with ClientSession() as client_session:
            return await source_parts.split_into_parts(db, client_session, book)

    import asyncio

    asked = asyncio.run(run())
    assert asked == [f"ga-stormlight01{n:02d}" for n in range(1, 6)]
    requested = {
        (r.asin, r.user_username)
        for r in db.exec(select(AudiobookRequest)).all()
        if r.asin.startswith("ga-")
    }
    assert requested == {(a, "trusted") for a in asked}
    part = db.get(Audiobook, "ga-stormlight0103")
    assert part is not None
    assert part.title == "The Way of Kings (3 of 5) [Dramatized Adaptation]"
    stored = info.get("ga-stormlight0103")
    assert stored is not None and stored.parent == "ga-stormlight01"
    # a part is not split again
    assert not source_parts.can_split(part)


def test_complete_series_release_without_author() -> None:
    book = _book(
        "ga-stormlight01",
        "The Way of Kings [Dramatized Adaptation]",
        ["Brandon Sanderson"],
        ["Full Cast"],
    )
    found = strict_matches(
        book,
        [_torrent("The Way of Kings Complete 1-5 Series, Graphic Audio")],
    )
    assert _titles(found) == ["The Way of Kings Complete 1-5 Series, Graphic Audio"]


def test_part_release_with_only_a_part_label() -> None:
    part = _book(
        "ga-stormlight0102",
        "The Way of Kings (2 of 5) [Dramatized Adaptation]",
        ["Brandon Sanderson"],
        ["Full Cast"],
    )
    releases: list[ProwlarrSource] = [
        _torrent("Brandon Sanderson - The Way of Kings (Part 2 of 5)"),
        _torrent("Brandon Sanderson - The Way of Kings (Part 3 of 5)"),
        # a narrated edition says who reads it: not this one
        _torrent(
            "Brandon Sanderson - The Way of Kings (Part 2 of 5)",
            narrators=["Michael Kramer"],
        ),
    ]
    found = strict_matches(part, releases)
    assert _titles(found) == ["Brandon Sanderson - The Way of Kings (Part 2 of 5)"]
    assert not found[0].book_metadata.narrators


def test_watching_a_graphicaudio_series(
    db: Session,
    trusted_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.internal.library.index import library_index
    from app.internal.series import job

    started: list[str] = []

    async def no_search(asin: str, auto_download: bool) -> None:
        _ = auto_download
        started.append(asin)

    async def listing(
        client_session: ClientSession, series: str
    ) -> tuple[str | None, list[graphicaudio.StorePart]]:
        _ = client_session
        assert series == GA_SERIES
        return "Stormlight Archive", [
            *(_part(1, n, 5) for n in range(1, 6)),
            _part(2, 1, 3),
            _part(2, 2, 3),
            _part(2, 3, 3, released=False),
        ]

    monkeypatch.setattr(job, "background_start_query", no_search)
    monkeypatch.setattr(graphicaudio, "list_series", listing)
    library_index.clear()

    # the whole first book is already asked for, so its parts are had
    from app.internal.models import AudiobookRequest

    book = _whole_way_of_kings(db)
    db.add(AudiobookRequest(asin=book.asin, user_username="trusted"))
    db.commit()

    response = trusted_client.post(
        f"/api/series/{GA_SERIES}/watch", json={"mode": "fill"}
    )
    assert response.status_code == 200, response.text
    view = json_object(response)
    plan = as_dict(view["plan"])
    assert [as_dict(b)["asin"] for b in as_list(plan["request"])] == [
        "ga-stormlight0201",
        "ga-stormlight0202",
    ]
    assert [as_dict(b)["asin"] for b in as_list(plan["upcoming"])] == [
        "ga-stormlight0203"
    ]

    assert trusted_client.post(f"/api/series/{GA_SERIES}/confirm").status_code == 200
    db.expire_all()
    stored = db.get(Audiobook, "ga-stormlight0202")
    assert stored is not None
    assert stored.title == "Words of Radiance (2 of 3) [Dramatized Adaptation]"
    # the part details were kept with the request
    persist.reset()
    persist.load(db)
    details = info.get("ga-stormlight0202")
    assert details is not None and details.parent == "ga-stormlight02"
    library_index.clear()


def test_indexer_narrators_mark_the_dramatized_release() -> None:
    book = _book(
        "B0DDCXWCHM",
        "Dawnshard [Dramatized Adaptation]",
        ["Brandon Sanderson"],
        ["Full Cast", "Dylan Lynch", "Robbie Gay", "Rebekah Amber"],
    )
    plain = "Dawnshard by Brandon Sanderson [ENG / M4B]"
    # MyAnonamouse lists GraphicAudio as the narrator
    assert _titles(strict_matches(book, [_torrent(plain, ["GraphicAudio"])])) == [plain]
    # or the cast
    cast = _torrent(plain, ["Dylan Lynch", "Robbie Gay"])
    assert _titles(strict_matches(book, [cast])) == [plain]
    # the narrated edition is still left alone
    assert not strict_matches(book, [_torrent(plain, ["Kate Reading"])])


def test_unlabelled_releases_of_a_dramatization_are_named() -> None:
    from app.internal.matching.strict import unlabelled_dramatizations

    book = _book(
        "B0DDCXWCHM", "Dawnshard [Dramatized Adaptation]", ["Brandon Sanderson"]
    )
    plain = _torrent("Dawnshard by Brandon Sanderson [ENG / M4B]")
    narrated = _torrent("Dawnshard by Brandon Sanderson", ["Kate Reading"])
    assert not strict_matches(book, [plain])
    assert unlabelled_dramatizations(book, [plain, narrated]) == [plain]
    narrated_book = _book("B0X", "Dawnshard", ["Brandon Sanderson"])
    assert unlabelled_dramatizations(narrated_book, [plain]) == []
