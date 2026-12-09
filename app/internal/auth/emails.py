"""Email addresses of users, as their sign-in provider reports them.

Kept as one JSON object in the Config table (username -> address), so the user
table needs no new column. An address is copied in at every OIDC sign-in, which
means it follows a change made at the provider the next time the user signs in.
"""

import json
import re
from typing import Literal, cast, final

from sqlmodel import Session

from app.internal.models import User
from app.util.cache import StringConfigCache

UserEmailKey = Literal["user_emails"]

# Deliberately simple. No spaces, commas or semicolons, so that several
# addresses can be joined into one list safely.
_EMAIL = re.compile(r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+$")


def clean_email(value: object) -> str | None:
    """The address if it is usable, else None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) > 254 or not _EMAIL.match(value):
        return None
    return value


@final
class UserEmails(StringConfigCache[UserEmailKey]):
    def all(self, session: Session) -> dict[str, str]:
        raw = self.get(session, "user_emails")
        if not raw:
            return {}
        try:
            data = cast(object, json.loads(raw))
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            str(k): v
            for k, v in cast(dict[object, object], data).items()
            if isinstance(v, str)
        }

    def of(self, session: Session, username: str) -> str | None:
        return self.all(session).get(username)

    def put(self, session: Session, username: str, email: str | None) -> bool:
        """Stores the address, or forgets it when None. True if that changed
        anything."""
        emails = self.all(session)
        if emails.get(username) == email:
            return False
        if email is None:
            del emails[username]
        else:
            emails[username] = email
        self.set(session, "user_emails", json.dumps(emails, sort_keys=True))
        return True

    def forget(self, session: Session, username: str) -> None:
        _ = self.put(session, username, None)

    def resolve(self, session: Session, users: list[User]) -> dict[str, str]:
        """The address to write to for each user that has one.

        The provider's address comes first. Users who sign in with a password
        have none, so for them an address typed into Extra Data is used.
        """
        stored = self.all(session)
        out: dict[str, str] = {}
        for user in users:
            email = stored.get(user.username) or clean_email(user.extra_data)
            if email:
                out[user.username] = email
        return out


user_emails = UserEmails()
