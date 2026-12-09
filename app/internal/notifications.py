import json

from aiohttp import ClientSession, InvalidUrlClientError
from sqlmodel import Session, select

from app.internal.auth.emails import user_emails
from app.internal.models import (
    Audiobook,
    EventEnum,
    ManualBookRequest,
    Notification,
    NotificationBodyTypeEnum,
    User,
)
from app.util import json_type
from app.util.db import get_session
from app.util.log import logger

PLACEHOLDER_COVER_URL = "https://picsum.photos/id/24/500/500"


# Filled from the users behind an event. Emptied when there is nothing to put
# in, so a template never sends the bare variable name as if it were a value.
_USER_VARIABLES = (
    "eventUserExtraData",
    "joinedUsersExtraData",
    "eventUserEmail",
    "joinedUsersEmail",
)


def _replace_variables(
    template: str,
    /,
    users: list[User] | None = None,
    book_title: str | None = None,
    book_authors: str | None = None,
    book_narrators: str | None = None,
    book_cover: str | None = None,
    event_type: str | None = None,
    other_replacements: dict[str, str] | None = None,
    emails: dict[str, str] | None = None,
    escape_json: bool = False,
):
    """
    emails: address per username, see `user_emails.resolve`.
    escape_json: the template is JSON, so a value must not break out of the
    string it is pasted into (a double quote in a book title, for example).
    """
    if other_replacements is None:
        other_replacements = {}
    if emails is None:
        emails = {}

    def put(key: str, value: str) -> None:
        nonlocal template
        if escape_json:
            value = json.dumps(value, ensure_ascii=False)[1:-1]
        template = template.replace(f"{{{key}}}", value)

    if users:
        user = users[0]
        put("eventUser", user.username)
        if user.extra_data:
            put("eventUserExtraData", user.extra_data)
        put("joinedUsers", ", ".join([u.username for u in users]))
        joined_extra = ", ".join([u.extra_data for u in users if u.extra_data])
        if joined_extra:
            put("joinedUsersExtraData", joined_extra)
        if user.username in emails:
            put("eventUserEmail", emails[user.username])
        # no space after the comma: the list is often part of a URL
        joined_emails = ",".join(
            dict.fromkeys(emails[u.username] for u in users if u.username in emails)
        )
        if joined_emails:
            put("joinedUsersEmail", joined_emails)
    for key in _USER_VARIABLES:
        put(key, "")

    if book_title:
        put("bookTitle", book_title)
    if book_authors:
        put("bookAuthors", book_authors)
    if book_narrators:
        put("bookNarrators", book_narrators)
    put("bookCover", book_cover or PLACEHOLDER_COVER_URL)
    if event_type:
        put("eventType", event_type)

    for key, value in other_replacements.items():
        put(key, value)

    return template


async def _send(
    body: str | dict[str, json_type.JSON],
    notification: Notification,
    client_session: ClientSession,
):
    try:
        if notification.body_type == NotificationBodyTypeEnum.json:
            async with client_session.post(
                notification.url,
                json=body,
                headers=notification.headers,
            ) as response:
                response.raise_for_status()
                return await response.text()
        elif notification.body_type == NotificationBodyTypeEnum.text:
            async with client_session.post(
                notification.url,
                data=body,
                headers=notification.headers,
            ) as response:
                response.raise_for_status()
                return await response.text()
    except InvalidUrlClientError:
        logger.error("Failed to send notification. Invalid URL", url=notification.url)
        raise ValueError(f"Invalid URL: url={notification.url}") from None


async def send_notification(
    session: Session,
    notification: Notification,
    book_asin: str | None = None,
    other_replacements: dict[str, str] | None = None,
) -> str | None:
    if other_replacements is None:
        other_replacements = {}
    book_title = None
    book_authors = None
    book_narrators = None
    book_cover = None
    requesters: list[User] | None = None
    if book_asin:
        book = session.exec(
            select(Audiobook).where(Audiobook.asin == book_asin)
        ).first()
        if book:
            book_title = book.title
            book_authors = ",".join(book.authors)
            book_narrators = ",".join(book.narrators)
            book_cover = book.cover_image
            requesters = [req.user for req in book.requests]

        if "bookASIN" not in other_replacements:
            other_replacements["bookASIN"] = book_asin

    body = _replace_variables(
        notification.body,
        users=requesters,
        book_title=book_title,
        book_authors=book_authors,
        book_narrators=book_narrators,
        book_cover=book_cover,
        event_type=notification.event.value,
        other_replacements=other_replacements,
        emails=user_emails.resolve(session, requesters or []),
        escape_json=notification.body_type == NotificationBodyTypeEnum.json,
    )

    if notification.body_type == NotificationBodyTypeEnum.json:
        body = json.loads(body, strict=False)  # pyright: ignore[reportAny]

    logger.info(
        "Sending notification",
        url=notification.url,
        body=body,
        event_type=notification.event.value,
        body_type=notification.body_type.value,
        headers=notification.headers,
    )

    try:
        async with ClientSession() as client_session:
            resp = await _send(body, notification, client_session)
        logger.info(
            "Individual notification sent successfully",
            url=notification.url,
            response=resp,
        )
        return resp
    except Exception as e:
        logger.error(
            "Failed to send individual notification",
            url=notification.url,
            body=body,
            error=str(e),
        )
        raise


async def send_all_notifications(
    event_type: EventEnum,
    book_asin: str | None = None,
    other_replacements: dict[str, str] | None = None,
):
    if other_replacements is None:
        other_replacements = {}
    with next(get_session()) as session:
        notifications = session.exec(
            select(Notification).where(
                Notification.event == event_type, Notification.enabled
            )
        ).all()
        for notification in notifications:
            await send_notification(
                session=session,
                notification=notification,
                book_asin=book_asin,
                other_replacements=other_replacements,
            )


async def send_manual_notification(
    notification: Notification,
    book: ManualBookRequest,
    requester: User | None = None,
    other_replacements: dict[str, str] | None = None,
    emails: dict[str, str] | None = None,
):
    """Send a notification for manual book requests"""
    if other_replacements is None:
        other_replacements = {}
    try:
        book_authors = ",".join(book.authors)
        book_narrators = ",".join(book.narrators)

        body = _replace_variables(
            notification.body,
            users=[requester] if requester else None,
            book_title=book.title,
            book_authors=book_authors,
            book_narrators=book_narrators,
            event_type=notification.event.value,
            other_replacements=other_replacements,
            emails=emails,
            escape_json=notification.body_type == NotificationBodyTypeEnum.json,
        )

        if notification.body_type == NotificationBodyTypeEnum.json:
            body = json.loads(body)  # pyright: ignore[reportAny]

        logger.info(
            "Sending manual notification",
            url=notification.url,
            body=body,
            event_type=notification.event.value,
            body_type=notification.body_type.value,
            headers=notification.headers,
        )

        async with ClientSession() as client_session:
            return await _send(body, notification, client_session)

    except Exception as e:
        logger.error("Failed to send manual notification", error=str(e))
        return None


async def send_all_manual_notifications(
    event_type: EventEnum,
    book_request: ManualBookRequest,
    other_replacements: dict[str, str] | None = None,
):
    if other_replacements is None:
        other_replacements = {}
    with next(get_session()) as session:
        user = session.exec(
            select(User).where(User.username == book_request.user_username)
        ).first()
        notifications = session.exec(
            select(Notification).where(
                Notification.event == event_type, Notification.enabled
            )
        ).all()
        emails = user_emails.resolve(session, [user] if user else [])
        for notif in notifications:
            await send_manual_notification(
                notification=notif,
                book=book_request,
                requester=user,
                other_replacements=other_replacements,
                emails=emails,
            )
