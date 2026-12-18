"""Keeps the store book details of info.py in the Config table."""

from pydantic import TypeAdapter
from sqlmodel import Session, select

from app.internal.models import Config
from app.internal.sources import info
from app.internal.sources.info import SourceInfo

KEY = "source_info"

_All = TypeAdapter(dict[str, SourceInfo])
_state = {"loaded": False}


def load(session: Session) -> None:
    raw = session.exec(select(Config.value).where(Config.key == KEY)).one_or_none()
    info.memo.clear()
    if raw:
        try:
            info.memo.update(_All.validate_json(raw))
        except ValueError:
            pass
    _state["loaded"] = True


def ensure_loaded(session: Session) -> None:
    if not _state["loaded"]:
        load(session)


def save(session: Session, entries: dict[str, SourceInfo]) -> None:
    """Adds or replaces entries and writes the whole map back."""
    if not entries:
        return
    ensure_loaded(session)
    changed = {k: v for k, v in entries.items() if info.memo.get(k) != v}
    if not changed:
        return
    info.memo.update(changed)
    value = _All.dump_json(info.memo).decode()
    row = session.get(Config, KEY)
    if row is None:
        session.add(Config(key=KEY, value=value))
    else:
        row.value = value
        session.add(row)
    session.commit()


def save_pending(session: Session, book_ids: list[str]) -> None:
    """Keeps the details of listed parts once they are requested."""
    save(session, {i: info.pending[i] for i in book_ids if i in info.pending})


def reset() -> None:
    """For tests: forget everything, load again on next use."""
    info.memo.clear()
    info.pending.clear()
    _state["loaded"] = False
