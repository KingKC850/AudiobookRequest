"""User email addresses from the sign-in provider, and their use in notifications."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import cast

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.internal.auth.authentication import create_user
from app.internal.auth.emails import clean_email, user_emails
from app.internal.models import (
    Audiobook,
    AudiobookRequest,
    EventEnum,
    GroupEnum,
    Notification,
    NotificationBodyTypeEnum,
    User,
)
from app.internal.notifications import send_all_notifications
from tests.constants import ASIN
from tests.mock_services import MockServer

BOOK = "B0EMAIL001"


def _sign_in(client: TestClient) -> None:
    response = client.get("/auth/oidc?code=abc")
    assert response.status_code == 200, response.text


def _email(db: Session, username: str) -> str | None:
    user_emails.flush()
    return user_emails.of(db, username)


def test_clean_email() -> None:
    assert clean_email(" pat@example.com ") == "pat@example.com"
    assert clean_email("pat@example") is None
    assert clean_email("pat@example.com, sam@example.com") is None
    assert clean_email("Pat <pat@example.com>") is None
    assert clean_email("") is None
    assert clean_email(None) is None
    assert clean_email(["pat@example.com"]) is None


def test_oidc_sign_in_keeps_the_email(
    anon_client: TestClient, oidc_service: MockServer, db: Session
) -> None:
    userinfo = oidc_service.state["oidc_userinfo"]

    # a provider that sends no email claim: nothing is stored
    _sign_in(anon_client)
    assert _email(db, "oidc-user") is None

    userinfo["email"] = "pat@example.com"
    _sign_in(anon_client)
    assert _email(db, "oidc-user") == "pat@example.com"

    # changed at the provider: follows at the next sign-in
    userinfo["email"] = "pat@new.example.com"
    _sign_in(anon_client)
    assert _email(db, "oidc-user") == "pat@new.example.com"

    # a sign-in without the claim leaves the stored address alone
    del userinfo["email"]
    _sign_in(anon_client)
    assert _email(db, "oidc-user") == "pat@new.example.com"

    # removed at the provider (the claim is there but empty): forgotten
    userinfo["email"] = ""
    _sign_in(anon_client)
    assert _email(db, "oidc-user") is None

    # nonsense is not stored
    userinfo["email"] = "not an address"
    _sign_in(anon_client)
    assert _email(db, "oidc-user") is None


def _book_with_requesters(db: Session, title: str, *usernames: str) -> None:
    db.add(
        Audiobook(
            asin=BOOK,
            title=title,
            subtitle=None,
            authors=["Ann Author"],
            narrators=["Nat Reader"],
            cover_image=None,
            release_date=datetime(2020, 1, 1, tzinfo=UTC),
            runtime_length_min=600,
        )
    )
    for username in usernames:
        if db.get(User, username) is None:
            db.add(create_user(username, "password123", GroupEnum.trusted))
        db.add(AudiobookRequest(asin=BOOK, user_username=username))
    db.commit()


def _notify(
    db: Session, server: MockServer, body: str, body_type: NotificationBodyTypeEnum
) -> bytes:
    db.add(
        Notification(
            name="mail",
            url=f"{server.base_url}/notify/mail",
            event=EventEnum.on_fulfilled,
            body_type=body_type,
            body=body,
            enabled=True,
        )
    )
    db.commit()
    asyncio.run(send_all_notifications(EventEnum.on_fulfilled, BOOK))
    return server.state["notification_payloads"][-1]["body"]


def test_notification_reaches_the_requesters_addresses(
    db: Session, mock_server: MockServer
) -> None:
    _book_with_requesters(db, 'The "Quoted" Book', "pat", "sam", "lee", "kim")
    _ = user_emails.put(db, "pat", "pat@example.com")
    _ = user_emails.put(db, "sam", "sam@example.com")
    # lee signs in with a password; the address is in Extra Data
    lee = db.get(User, "lee")
    assert lee is not None
    lee.extra_data = "lee@example.com"
    # kim has no address anywhere and is left out
    db.add(lee)
    db.commit()

    template = json.dumps(
        {
            "urls": "mailto://relay:587?to=admin@example.com,{joinedUsersEmail}",
            "title": "Download started: {bookTitle}",
            "body": "{eventUser} <{eventUserEmail}> and {joinedUsers}",
        }
    )
    sent = cast(
        dict[str, str],
        json.loads(_notify(db, mock_server, template, NotificationBodyTypeEnum.json)),
    )
    # requesters come back in username order: kim, lee, pat, sam
    assert sent["urls"] == (
        "mailto://relay:587?to=admin@example.com,"
        + "lee@example.com,pat@example.com,sam@example.com"
    )
    # a double quote in the title no longer breaks the JSON
    assert sent["title"] == 'Download started: The "Quoted" Book'
    assert sent["body"] == "kim <> and kim, lee, pat, sam"


def test_variables_with_nothing_to_fill_them_are_emptied(
    db: Session, mock_server: MockServer
) -> None:
    _book_with_requesters(db, "Plain Book", "kim")
    body = _notify(
        db,
        mock_server,
        "to=admin@example.com,{joinedUsersEmail}|{eventUserEmail}|"
        + "{joinedUsersExtraData}|{eventUserExtraData}|{bookTitle}",
        NotificationBodyTypeEnum.text,
    )
    assert body == b"to=admin@example.com,||||Plain Book"


def test_users_page_shows_the_email_and_delete_forgets_it(
    admin_client: TestClient, db: Session
) -> None:
    db.add(create_user("pat", "password123", GroupEnum.trusted))
    db.commit()
    _ = user_emails.put(db, "pat", "pat@example.com")

    page = admin_client.get("/settings/users")
    assert page.status_code == 200
    assert "pat@example.com" in page.text
    assert "{joinedUsersEmail}" in page.text

    assert admin_client.delete("/api/users/pat").status_code == 204
    assert _email(db, "pat") is None
    assert "joinedUsersEmail" in admin_client.get("/settings/notifications").text


def test_failed_notification_does_not_fail_a_started_download(
    admin_client: TestClient, prowlarr: MockServer, db: Session
) -> None:
    db.add(
        Notification(
            name="broken",
            url=f"{prowlarr.base_url}/notify/broken",
            event=EventEnum.on_fulfilled,
            body_type=NotificationBodyTypeEnum.text,
            body="started",
            enabled=True,
        )
    )
    db.commit()
    prowlarr.state["notification_status"] = 500

    response = admin_client.post(
        f"/api/requests/{ASIN}/download",
        json={"guid": "mock-guid-1", "indexer_id": 1},
    )
    assert response.status_code < 400, response.text
    book = db.get(Audiobook, ASIN)
    assert book is not None and book.fulfilled
