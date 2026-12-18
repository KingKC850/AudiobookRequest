"""What is in the Audiobookshelf library, kept in memory. No app model imports."""

import re
import time

from app.internal.matching.text import core_title, norm, surnames, without_notes
from app.internal.sources.ids import is_dramatized, parts_named

# "Oathbringer (2 of 6) [Dramatized Adaptation] : The Stormlight Archive 3"
_PART_LABEL = re.compile(
    r"\s*[\(\[]?\s*\d{1,2}\s+of\s+\d{1,2}\s*[\)\]]?.*$", re.IGNORECASE
)


def _part_base(title: str | None) -> str:
    """The book a part belongs to: the title up to its "(n of m)" label."""
    return norm(_PART_LABEL.sub("", title or "")).strip()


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
        # book title -> (normalized author string, dramatized, part numbers,
        # part count)
        # for library items that are one part of a book sold in parts
        self.parts: dict[str, list[tuple[str, bool, set[int], int]]] = {}
        self.loaded_at: float | None = None

    @property
    def loaded(self) -> bool:
        return self.loaded_at is not None

    def clear(self) -> None:
        self.asins = set()
        self.isbns = set()
        self.titles = {}
        self.plain_titles = {}
        self.parts = {}
        self.loaded_at = None

    def load(self, items: list[LibraryItem]) -> None:
        """Every book in the library: (asin, title, author names), optionally
        followed by its ISBN and publisher."""
        asins: set[str] = set()
        isbns: set[str] = set()
        titles: dict[str, list[tuple[str, bool]]] = {}
        plain_titles: dict[str, list[tuple[str, bool]]] = {}
        parts: dict[str, list[tuple[str, bool, set[int], int]]] = {}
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
            # One part of a book in parts ("Oathbringer (2 of 6) ..."): kept
            # per book, so the whole book counts once every part is there.
            labels = parts_named(title)
            base = _part_base(title)
            if len(labels) == 1 and base:
                n, m = next(iter(labels))
                books = parts.setdefault(base, [])
                for author_key, drama, seen, total in books:
                    if (author_key, drama, total) == (entry[0], entry[1], m):
                        seen.add(n)
                        break
                else:
                    books.append((entry[0], entry[1], {n}, m))
        self.asins = asins
        self.isbns = isbns
        self.titles = titles
        self.plain_titles = plain_titles
        self.parts = parts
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
        # a book sold in parts has one ISBN per part: all of them must be there
        wanted = [_isbn(i) for i in isbns or [] if _isbn(i)]
        if wanted and all(i in self.isbns for i in wanted):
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
        names = surnames(authors)
        if not names:
            return False
        if any(f" {name} " in author for author, _ in candidates for name in names):
            return True
        return self._owns_parts(title, names, dramatized)

    def _owns_parts(
        self, title: str | None, names: list[str], dramatized: bool
    ) -> bool:
        """A book held in the library as separate parts. A request for one
        part needs that part; a request for the whole book needs every part."""
        wanted = parts_named(title)
        base = _part_base(core_title(title)) if not wanted else _part_base(title)
        for author, drama, seen, total in self.parts.get(base, []):
            if dramatized and not drama:
                continue
            if not any(f" {name} " in author for name in names):
                continue
            if wanted:
                if any(m == total and n in seen for n, m in wanted):
                    return True
            elif seen == set(range(1, total + 1)):
                return True
        return False


library_index = LibraryIndex()
