"""What a store id stands for, kept in memory. No app model imports.

Store books (see ids.py) need more than the book table holds to be found
again and to be filed correctly once they arrive: the store page, the ISBNs of
their parts, the series, the publisher and, once known, the Audible ASIN of the
same production. persist.py keeps this in the Config table as one JSON object,
so no migration is needed. Model properties read this in-memory copy.
"""

from pydantic import BaseModel


class SourceInfo(BaseModel):
    source: str
    url: str | None = None
    store_key: str | None = None
    """The store's own product code or id."""
    publisher: str | None = None
    series: str | None = None
    sequence: str | None = None
    parts: int = 1
    """How many parts the store sells the book in (GraphicAudio splits long books)."""
    isbns: list[str] = []
    """ISBN-13 of every part, in order."""
    audible_asin: str | None = None
    """The same production on Audible, if it is sold there."""
    cast: list[str] = []
    """Full cast, as the store lists it. The book's narrators are the first few."""
    part_urls: list[str] = []


memo: dict[str, SourceInfo] = {}


def get(book_id: str | None) -> SourceInfo | None:
    if not book_id:
        return None
    return memo.get(book_id)
