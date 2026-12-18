"""What is in the Audiobookshelf library, kept in memory. No app model imports."""

import re
import time

from app.internal.matching.text import core_title, norm, surnames, without_notes
from app.internal.sources.ids import is_dramatized

# (asin, title, author names) or (asin, title, author names, isbn, publisher)
type LibraryItem = (
    tuple[str | None, str | None, str | None]
    | tuple[str | None, str | None, str | None, str | None, str | None]
)


def _isbn(value: str | None) -> str:
    return re.sub(r"[^0-9X]", "", (value or "").upper())


class LibraryIndex:
    def __init__(self) -> None:
        self.asins: set[str] = set()
        self.isbns: set[str] = set()
        # normalized full title -> (normalized author string, dramatized) of
        # the items with it
        self.titles: dict[str, list[tuple[str, bool]]] = {}
        # the same, keyed by the title without a trailing note such as
        # "(Unabridged)" or "[Dramatized Adaptation]"
        self.plain_titles: dict[str, list[tuple[str, bool]]] = {}
        self.loaded_at: float | None = None

    @property
    def loaded(self) -> bool:
        return self.loaded_at is not None

    def clear(self) -> None:
        self.asins = set()
        self.isbns = set()
        self.titles = {}
        self.plain_titles = {}
        self.loaded_at = None

    def load(self, items: list[LibraryItem]) -> None:
        """Every book in the library: (asin, title, author names), optionally
        followed by its ISBN and publisher."""
        asins: set[str] = set()
        isbns: set[str] = set()
        titles: dict[str, list[tuple[str, bool]]] = {}
        plain_titles: dict[str, list[tuple[str, bool]]] = {}
        for item in items:
            asin, title, author = item[0], item[1], item[2]
            isbn = item[3] if len(item) > 3 else None
            publisher = item[4] if len(item) > 4 else None
            if asin and asin.strip():
                asins.add(asin.strip().upper())
            if _isbn(isbn):
                isbns.add(_isbn(isbn))
            entry = (norm(author), is_dramatized(title, publisher))
            # The full title, never a shortened one: "Mistborn: The Final Empire"
            # must not make every other "Mistborn: ..." book look owned.
            key = norm(title).strip()
            if key:
                titles.setdefault(key, []).append(entry)
            # Only a trailing note is dropped here, never a subtitle, so the
            # Mistborn rule above still holds.
            plain = norm(without_notes(title)).strip()
            if plain:
                plain_titles.setdefault(plain, []).append(entry)
        self.asins = asins
        self.isbns = isbns
        self.titles = titles
        self.plain_titles = plain_titles
        self.loaded_at = time.time()

    def owns(
        self,
        asin: str | None,
        title: str | None,
        authors: list[str],
        *,
        isbns: list[str] | None = None,
        dramatized: bool = False,
    ) -> bool:
        """dramatized: the book asked about is a full cast production. Then a
        narrated edition with the same title does not count, only an item that
        is itself dramatized (by its title or its publisher)."""
        if not self.loaded:
            return False
        if asin and asin.upper() in self.asins:
            return True
        if any(_isbn(i) in self.isbns for i in isbns or [] if _isbn(i)):
            return True
        # No Audible id on the library item, or a different edition's id (the
        # files of a release carry the id of the edition they were ripped from,
        # and Audiobookshelf takes it from the tags): same title and one author
        # surname. The library often drops the subtitle that Audible keeps in
        # the title, and adds notes of its own such as "(Unabridged)".
        keys = [
            (self.titles, norm(title).strip()),
            (self.plain_titles, norm(without_notes(title)).strip()),
            (self.titles, norm(core_title(title)).strip()),
            (self.plain_titles, norm(core_title(title)).strip()),
        ]
        candidates: list[tuple[str, bool]] = []
        for table, key in keys:
            found = table.get(key) or []
            if dramatized:
                found = [c for c in found if c[1]]
            if found:
                candidates = found
                break
        if not candidates:
            return False
        names = surnames(authors)
        if not names:
            return False
        return any(f" {name} " in author for author, _ in candidates for name in names)


library_index = LibraryIndex()
