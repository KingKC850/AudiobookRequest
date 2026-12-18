"""Where a book comes from, read off its id. No app model imports.

Every book is keyed by the `asin` column. Books from Audible (including
GraphicAudio and Soundbooth Theater titles that Audible sells) keep their real
ASIN. Books found only in a publisher's own store get an id with a prefix that
can never be an ASIN, so the rest of the app can tell them apart:

    ga-stormlight01   GraphicAudio, keyed by the store's product code
    sbt-407621        Soundbooth Theater, keyed by the store's product id

The ids are lowercase on purpose: tools down the line look for an ASIN in a
folder name as ten upper case letters and digits, and must not find one in
"STORMLIGHT01".
"""

import re
from typing import Literal

from app.internal.matching.text import norm

Source = Literal["audible", "graphicaudio", "soundbooth"]
SOURCES: tuple[Source, ...] = ("audible", "graphicaudio", "soundbooth")
SOURCE_LABELS: dict[Source, str] = {
    "audible": "Audible",
    "graphicaudio": "GraphicAudio",
    "soundbooth": "Soundbooth Theater",
}
# The publisher name Audible files these titles under.
AUDIBLE_PUBLISHERS: dict[Source, str] = {
    "graphicaudio": "GraphicAudio",
    "soundbooth": "Soundbooth Theater",
}
PREFIXES: dict[Source, str] = {"graphicaudio": "ga-", "soundbooth": "sbt-"}

_ASIN = re.compile(r"^(?:B0[A-Z0-9]{8}|\d{9}[\dX])$")
# "1 of 5", and "2of5" as some releases write it
_PART = re.compile(r" (\d{1,2}) ?of ?(\d{1,2})(?= )")
_DRAMATIZED = (
    " dramatized ",
    " dramatised ",
    " graphicaudio ",
    " graphic audio ",
    " full cast ",
)


def source_of(book_id: str | None) -> Source:
    book_id = book_id or ""
    for source, prefix in PREFIXES.items():
        if book_id.startswith(prefix):
            return source
    return "audible"


def make_id(source: Source, key: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")
    return f"{PREFIXES[source]}{key}" if source in PREFIXES else key


def is_store_id(book_id: str | None) -> bool:
    """True for a book that only exists in a publisher's own store."""
    return source_of(book_id) != "audible"


def is_audible_asin(book_id: str | None) -> bool:
    return bool(book_id and _ASIN.match(book_id.strip().upper()))


def is_dramatized(*texts: str | None) -> bool:
    """A full cast production (GraphicAudio style), going by title or publisher."""
    hay = norm(" ".join(t or "" for t in texts))
    return any(marker in hay for marker in _DRAMATIZED)


def parts_named(text: str | None) -> set[tuple[int, int]]:
    """Every "n of m" part label in the text: "(2 of 5)" -> {(2, 5)}."""
    found: set[tuple[int, int]] = set()
    for label in _PART.finditer(norm(text)):
        n, m = int(label.group(1)), int(label.group(2))
        if 1 <= n <= m <= 20:
            found.add((n, m))
    return found
