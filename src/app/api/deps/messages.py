"""Messages: the caller's inbox, chats, sends and read marks (decision 301).

Every dependency is the caller's own: the store reads and writes through M0
with the caller's id from the token, never one from the request.

**Every read that carries a message's contents takes `MessagesHiddenDep`**
(decision 314): in a preview whose messages are not revealed, the contents
never leave the server and a message file is `404`.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import StringConstraints

from app.api.deps.core import CurrentUserDep, MessagesHiddenDep, SessionDep, _configured
from app.api.deps.files import UploadField, checked_file, private_storage, streamed_file
from app.api.deps.message_emails import schedule_unread_email
from app.api.deps.push_messages import schedule_message_push
from app.api.schemas.common import StorableText
from app.api.schemas.messages import (
    ChatPage,
    ChatRead,
    MessageRead,
    MessageWrite,
    PersonRead,
    ReadWrite,
    ThreadRead,
)
from app.core.errors import NO_SUCH_FILE, NotFoundError, ValidationError
from app.domain.chats import DEFAULT_PAGE, MAX_PAGE, UnreadTotals
from app.domain.message_emails import UNREAD_EMAIL_DELAY
from app.domain.push import MESSAGE_PUSH_DELAY
from app.infra.db.chat_store import (
    chat_of,
    chat_rows,
    not_connected,
    people,
    thread_page,
    unread_totals,
)
from app.infra.db.chat_writer import mark_read, send_message
from app.infra.db.message_emails import queue_instant_email
from app.infra.db.message_file_store import readable_message_file, store_message_file

#: The longest name search the picker takes.
PEOPLE_QUERY_MAX_LENGTH = 100


async def own_chats(
    user: CurrentUserDep, session: SessionDep, hidden: MessagesHiddenDep
) -> ChatPage:
    me: UUID = user["id"]
    rows = [
        ChatRead.of(row, me, hidden=hidden)
        for row in await chat_rows(session, me, dt.datetime.now(dt.UTC))
    ]
    totals = await unread_totals(session, me)
    return ChatPage(data=rows, total_unread=totals.total, unread_chats=totals.chats)


async def own_unread(user: CurrentUserDep, session: SessionDep) -> UnreadTotals:
    return await unread_totals(session, user["id"])


async def own_people(
    user: CurrentUserDep,
    session: SessionDep,
    q: Annotated[
        str | None,
        Query(description="Part of a name, any case. Empty: everyone you are connected with."),
        StringConstraints(max_length=PEOPLE_QUERY_MAX_LENGTH),
        StorableText,
    ] = None,
) -> list[PersonRead]:
    rows = await people(session, user["id"], dt.datetime.now(dt.UTC), (q or "").strip() or None)
    return [PersonRead.of(row) for row in rows]


async def own_thread(
    user_id: UUID,
    user: CurrentUserDep,
    session: SessionDep,
    hidden: MessagesHiddenDep,
    before: Annotated[
        UUID | None, Query(description="A message id: the page just older than it.")
    ] = None,
    after: Annotated[
        UUID | None, Query(description="A message id: the page just newer than it.")
    ] = None,
    limit: Annotated[
        int, Query(ge=0, le=MAX_PAGE, description="How many messages, 0 to 100.")
    ] = DEFAULT_PAGE,
) -> ThreadRead:
    if before is not None and after is not None:
        raise ValidationError("send before or after, not both")
    me: UUID = user["id"]
    chat = await chat_of(session, me, user_id, dt.datetime.now(dt.UTC))
    if chat is None:
        raise not_connected()
    items, has_more = await thread_page(
        session, chat["conversation_id"], before=before, after=after, limit=limit
    )
    return ThreadRead.of(chat, items, has_more, me, hidden=hidden)


async def sent_message(
    user_id: UUID,
    payload: MessageWrite,
    request: Request,
    user: CurrentUserDep,
    session: SessionDep,
    hidden: MessagesHiddenDep,
) -> tuple[MessageRead, bool]:
    """The message, written and committed, and whether it is new.

    A new message around a session between the two is emailed at once, in the
    send's transaction (decision 303). Any other new message queues the unread
    email's job for 15 minutes later, once the send has committed. Every new
    message also queues its push job (decision 312) while push is configured.
    A replay emails and pushes nothing again.
    """
    if payload.body is None and payload.file_id is None:
        # A blank body is `None` by now (`Normalised`): text, a file or both.
        raise ValidationError(
            "send text, a file or both", field_errors=(("/body", "text or a file is required"),)
        )
    me: UUID = user["id"]
    now = dt.datetime.now(dt.UTC)
    row, created = await send_message(
        session,
        me,
        user_id,
        client_id=payload.client_id,
        body=payload.body,
        file_id=payload.file_id,
        unused_hours=_configured(request).intake_file_unused_hours,
        now=now,
    )
    instant = created and await queue_instant_email(session, row["id"], me, user_id, now)
    await session.commit()
    if created and not instant:
        await schedule_unread_email(request, user_id, row["sent_at"] + UNREAD_EMAIL_DELAY)
    if created:
        await schedule_message_push(request, row["id"], row["sent_at"] + MESSAGE_PUSH_DELAY)
    return MessageRead.of(row, me, hidden=hidden), created


async def read_marked(
    user_id: UUID, payload: ReadWrite, user: CurrentUserDep, session: SessionDep
) -> None:
    await mark_read(session, user["id"], user_id, payload.up_to, dt.datetime.now(dt.UTC))
    await session.commit()


async def uploaded_message_file(
    request: Request, user: CurrentUserDep, session: SessionDep, file: UploadField
) -> dict[str, Any]:
    """The intake checks (`checked_file`), then the private bucket (decision 302)."""
    storage = private_storage(request)
    settings = _configured(request)
    checked = await checked_file(file, settings)
    return await store_message_file(
        session,
        storage,
        uploader_id=user["id"],
        filename=checked.filename,
        payload=checked.payload,
        kind=checked.kind,
        uploads_per_hour=settings.intake_uploads_per_hour,
        unused_hours=settings.intake_file_unused_hours,
        now=dt.datetime.now(dt.UTC),
    )


async def message_file_download(
    file_id: UUID,
    request: Request,
    user: CurrentUserDep,
    session: SessionDep,
    hidden: MessagesHiddenDep,
) -> StreamingResponse:
    """The file as an attachment, for its readers only (`readable_message_file`);
    none while a preview hides messages: a `404` as plain as anybody else's."""
    if hidden:
        raise NotFoundError(NO_SUCH_FILE)
    row = await readable_message_file(session, file_id=file_id, caller_id=user["id"])
    if row is None:
        raise NotFoundError(NO_SUCH_FILE)
    return await streamed_file(
        request,
        session,
        storage_key=row["storage_key"],
        filename=row["file_name"],
        content_type=str(row["mime_type"]),
    )


OwnChatsDep = Annotated[ChatPage, Depends(own_chats)]
OwnUnreadDep = Annotated[UnreadTotals, Depends(own_unread)]
OwnPeopleDep = Annotated[list[PersonRead], Depends(own_people)]
OwnThreadDep = Annotated[ThreadRead, Depends(own_thread)]
SentMessageDep = Annotated[tuple[MessageRead, bool], Depends(sent_message)]
ReadMarkedDep = Annotated[None, Depends(read_marked)]
UploadedMessageFileDep = Annotated[dict[str, Any], Depends(uploaded_message_file)]
MessageFileDownloadDep = Annotated[StreamingResponse, Depends(message_file_download)]

__all__ = [
    "MessageFileDownloadDep",
    "OwnChatsDep",
    "OwnPeopleDep",
    "OwnThreadDep",
    "OwnUnreadDep",
    "ReadMarkedDep",
    "SentMessageDep",
    "UploadedMessageFileDep",
]
