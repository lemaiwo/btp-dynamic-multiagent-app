"""Persistence of what is said in a team channel: messages, the mention queue
and read markers (design 2026-12-20, ``docs/designs`` local).

Every message, a person's or an agent's, is written under the channel lock
(``channels_store.lock_channel``), so positions stay unique while people post during
an agent's turn, and every one moves the channel's ``updated_at`` (the
retention purge reads it). A person's message and the mentions it makes are
one transaction. The mention queue is ``chat_channel_mentions``; a status
change is a conditional ``UPDATE`` judged by its rowcount (no ``RETURNING``:
SAP HANA). No token is ever written here.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agents.db import (
    ChatChannelAgent,
    ChatChannelMember,
    ChatChannelMention,
    ChatConversation,
    ChatFile,
    ChatKnownUser,
    ChatMessage,
)
from agents.ide.store import _chunks
from agents.webchat import channels_store as cs
from agents.webchat import store
from agents.webchat.channel_rules import THREAD_MESSAGES, ThreadMessage, parse_mentions

PERSON = "person"
AGENT = "agent"
CHANNEL = "channel"

QUEUED = "queued"
AWAITING = "awaiting_confirm"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
DECLINED = "declined"
SKIPPED = "skipped"
OPEN = (QUEUED, AWAITING, RUNNING)

INTERRUPTED = "interrupted"
CANCELED = "canceled"
TOO_MANY_OPEN = "too_many_open"
MAX_MENTIONS_LISTED = 200
# Open (queued, waiting or running) mentions a message may add: per person
# and per channel. Past either, a mention is stored ``skipped`` at once.
MAX_OPEN_PER_PERSON = 10
MAX_OPEN_PER_CHANNEL = 30


def file_url(cid: str, fid: str) -> str:
    """Where a member downloads a channel file (member-checked)."""
    return f"/chat/api/channels/{cid}/files/{fid}"


@dataclass
class Posted:
    message: dict[str, Any]
    mentions: list[dict[str, Any]]
    file_ids: list[str]
    # Which open cap skipped mentions of the post: PERSON, CHANNEL or None.
    capped_by: str | None = None


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
async def _names(db: AsyncSession, principals: list[str]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for chunk in _chunks(sorted(set(principals))):
        rows = await db.execute(select(ChatKnownUser.principal, ChatKnownUser.name)
                                .where(ChatKnownUser.principal.in_(chunk)))
        out.update({p: n for p, n in rows.all()})
    return out


def mention_out(row: ChatChannelMention, name: str | None, *,
                parent: tuple[str | None, str | None] = (None, None),
                origin: str | None = None) -> dict[str, Any]:
    """A mention as members read it. A hand-off (``depth`` > 0) names the
    mention whose answer handed it on (``parent_mention_id``), the agent that
    wrote that answer (``handed_off_by``) and the person's message the chain
    started with (``origin_message_id``; for ``depth`` 0 its own message)."""
    return {"id": row.id, "message_id": row.message_id, "agent": row.agent_name,
            "requested_by": row.requested_by, "requested_by_name": name or row.requested_by,
            "depth": row.depth, "status": row.status, "error": row.error,
            "parent_mention_id": parent[0], "handed_off_by": parent[1],
            "origin_message_id": row.message_id if row.depth == 0 else origin}


async def _lineage(db: AsyncSession, rows: list[ChatChannelMention],
                   ) -> tuple[dict[str, tuple[str | None, str | None]], dict[str, str]]:
    """For the hand-offs among ``rows``: the answering message's mention and
    author by message id, and each chain's first message by chain id."""
    handoffs = [r for r in rows if r.depth > 0]
    parents: dict[str, tuple[str | None, str | None]] = {}
    origins: dict[str, str] = {}
    for chunk in _chunks(sorted({r.message_id for r in handoffs})):
        found = await db.execute(select(ChatMessage.id, ChatMessage.mention_id,
                                        ChatMessage.author)
                                 .where(ChatMessage.id.in_(chunk)))
        parents.update({m.id: (m.mention_id, m.author) for m in found.all()})
    for chunk in _chunks(sorted({r.chain_id for r in handoffs})):
        found = await db.execute(
            select(ChatChannelMention.chain_id, ChatChannelMention.message_id)
            .where(ChatChannelMention.chain_id.in_(chunk), ChatChannelMention.depth == 0))
        origins.update({c: m for c, m in found.all()})
    return parents, origins


async def mentions_out(db: AsyncSession, rows: list[ChatChannelMention]) -> list[dict[str, Any]]:
    names = await _names(db, [r.requested_by for r in rows])
    parents, origins = await _lineage(db, rows)
    return [mention_out(r, names.get(r.requested_by),
                        parent=parents.get(r.message_id, (None, None)) if r.depth else (None, None),
                        origin=origins.get(r.chain_id))
            for r in rows]


async def get_mention(db: AsyncSession, cid: str, mid: str) -> ChatChannelMention | None:
    return (await db.execute(
        select(ChatChannelMention)
        .where(ChatChannelMention.id == mid, ChatChannelMention.conversation_id == cid)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()


async def list_mentions(db: AsyncSession, cid: str) -> list[dict[str, Any]]:
    """The channel's newest :data:`MAX_MENTIONS_LISTED` mentions, oldest first."""
    rows = list((await db.execute(
        select(ChatChannelMention).where(ChatChannelMention.conversation_id == cid)
        .order_by(ChatChannelMention.created_at.desc(), ChatChannelMention.id.desc())
        .limit(MAX_MENTIONS_LISTED)
    )).scalars().all())
    return await mentions_out(db, list(reversed(rows)))


async def next_queued(db: AsyncSession, cid: str) -> ChatChannelMention | None:
    """The oldest ``queued`` mention of the channel."""
    return (await db.execute(
        select(ChatChannelMention)
        .where(ChatChannelMention.conversation_id == cid, ChatChannelMention.status == QUEUED)
        .order_by(ChatChannelMention.created_at, ChatChannelMention.id).limit(1)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()


async def open_in_chain(db: AsyncSession, chain_id: str) -> int:
    return (await db.execute(
        select(func.count()).select_from(ChatChannelMention)
        .where(ChatChannelMention.chain_id == chain_id, ChatChannelMention.status.in_(OPEN))
    )).scalar_one()


async def message_files(db: AsyncSession, cid: str,
                        message_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """The file metadata of these messages (never the bytes), each with its
    member-checked download ``url``."""
    out: dict[str, list[dict[str, Any]]] = {}
    for chunk in _chunks(message_ids):
        rows = await db.execute(
            select(ChatFile.id, ChatFile.message_id, ChatFile.name, ChatFile.media_type,
                   ChatFile.size, ChatFile.kind)
            .where(ChatFile.conversation_id == cid, ChatFile.message_id.in_(chunk))
            .order_by(ChatFile.created_at, ChatFile.id))
        for row in rows.all():
            out.setdefault(row.message_id, []).append(
                {**store.file_out(row), "url": file_url(cid, row.id)})
    return out


def with_file_urls(cid: str, parts: list[Any]) -> list[Any]:
    """``parts`` with a channel download ``url`` on every ``file`` part."""
    return [{**p, "url": file_url(cid, p["file_id"])}
            if isinstance(p, dict) and p.get("type") == "file" and p.get("file_id") else p
            for p in parts]


async def message_out(db: AsyncSession, cid: str, mid: str) -> dict[str, Any] | None:
    """One stored message as ``GET .../messages`` answers it."""
    row = await db.get(ChatMessage, mid, populate_existing=True)
    if row is None or row.conversation_id != cid:
        return None
    files = await message_files(db, cid, [mid])
    return cs.message_dict(row, files.get(mid, []))


async def thread_before(db: AsyncSession, cid: str, position: int) -> list[ThreadMessage]:
    """The finished messages before ``position`` that a prompt may show,
    oldest first (at most the window's message count)."""
    rows = (await db.execute(
        select(ChatMessage.author_kind, ChatMessage.author, ChatMessage.author_name,
               ChatMessage.content)
        .where(ChatMessage.conversation_id == cid, ChatMessage.position < position,
               ChatMessage.status == DONE, ChatMessage.content.is_not(None))
        .order_by(ChatMessage.position.desc()).limit(THREAD_MESSAGES)
    )).all()
    return [_thread(r.author_kind, r.author, r.author_name, r.content) for r in reversed(rows)]


def _thread(kind: str | None, author: str | None, name: str | None,
            content: str | None) -> ThreadMessage:
    return ThreadMessage(author_name=name or author or "Someone",
                         kind=AGENT if kind == AGENT else PERSON, content=content or "")


async def thread_message(db: AsyncSession, mid: str) -> tuple[ThreadMessage, int] | None:
    """A message as the prompt shows it, with its position."""
    row = await db.get(ChatMessage, mid)
    if row is None:
        return None
    return _thread(row.author_kind, row.author, row.author_name, row.content), row.position


async def agent_names(db: AsyncSession, cid: str) -> list[str]:
    return await cs.agent_names(db, cid)


# ---------------------------------------------------------------------------
# Writing messages
# ---------------------------------------------------------------------------
async def _next_position(db: AsyncSession, cid: str) -> int:
    last = (await db.execute(
        select(func.max(ChatMessage.position)).where(ChatMessage.conversation_id == cid)
    )).scalar_one()
    return (last or 0) + 1


async def _touch(db: AsyncSession, cid: str) -> None:
    await db.execute(
        update(ChatConversation).where(ChatConversation.id == cid)
        .values(updated_at=store.utcnow()).execution_options(synchronize_session=False))


def _enqueue(db: AsyncSession, cid: str, message_id: str, agents: list[str], *,
             requested_by: str, chain_id: str, depth: int,
             skipped: int = 0) -> list[ChatChannelMention]:
    """One mention per agent, ``queued``; the last ``skipped`` of them are
    stored ``skipped`` (``too_many_open``) instead."""
    now = store.utcnow()
    first_skipped = len(agents) - skipped
    rows = [ChatChannelMention(conversation_id=cid, message_id=message_id, agent_name=name,
                               requested_by=requested_by, chain_id=chain_id, depth=depth,
                               status=QUEUED, created_at=now + timedelta(microseconds=i))
            for i, name in enumerate(agents)]
    for row in rows[first_skipped:]:
        row.status, row.error, row.finished_at = SKIPPED, TOO_MANY_OPEN, now
    db.add_all(rows)
    return rows


async def open_counts(db: AsyncSession, cid: str, principal: str,
                      statuses: tuple[str, ...] = OPEN) -> tuple[int, int]:
    """The channel's mentions in ``statuses``: the person's, all."""
    rows = (await db.execute(
        select(ChatChannelMention.requested_by, func.count())
        .where(ChatChannelMention.conversation_id == cid,
               ChatChannelMention.status.in_(statuses))
        .group_by(ChatChannelMention.requested_by))).all()
    counts = {who: n for who, n in rows}
    return counts.get(principal, 0), sum(counts.values())


async def _admitted(db: AsyncSession, cid: str, principal: str,
                    wanted: int) -> tuple[int, str | None]:
    """How many of ``wanted`` new mentions stay within the open caps, and
    the cap that stops the rest (:data:`PERSON`, :data:`CHANNEL`)."""
    mine, total = await open_counts(db, cid, principal)
    room_mine, room_all = MAX_OPEN_PER_PERSON - mine, MAX_OPEN_PER_CHANNEL - total
    admitted = max(0, min(wanted, room_mine, room_all))
    if admitted == wanted:
        return admitted, None
    return admitted, PERSON if room_mine <= room_all else CHANNEL


async def post_person_message(db: AsyncSession, cid: str, principal: str, text: str,
                              uploads: list[tuple[str, str, bytes]], *,
                              chain_id: str,
                              before_commit: Callable[[str, list[str], int], None] | None = None,
                              ) -> Posted:
    """A person's message with its uploads and one ``queued`` mention per
    channel agent it mentions (depth 0 of ``chain_id``); the poster has read
    up to it. One transaction under the channel lock (404 when it is gone).
    A mention past :data:`MAX_OPEN_PER_PERSON` or :data:`MAX_OPEN_PER_CHANNEL`
    open mentions is stored ``skipped`` (``too_many_open``) instead.
    ``before_commit(message_id, file_ids, queued)`` runs right before the
    commit, with no ``await`` between: what the worker needs for a mention
    exists before any worker can read the mention."""
    await cs.lock_channel(db, cid)
    if await cs.membership(db, cid, principal) is None:
        raise await cs.refuse(db, 404, cs.NOT_FOUND)
    known = await db.get(ChatKnownUser, principal)
    now = store.utcnow()
    position = await _next_position(db, cid)
    msg = ChatMessage(conversation_id=cid, position=position, role="user", content=text,
                      status=DONE, created_at=now, author_kind=PERSON, author=principal,
                      author_name=(known.name if known is not None else None) or principal)
    db.add(msg)
    await db.flush()
    files = [ChatFile(conversation_id=cid, message_id=msg.id, principal=principal,
                      kind="upload", name=name, media_type=media_type, size=len(data),
                      data=data, created_at=now) for name, media_type, data in uploads]
    db.add_all(files)
    targets = parse_mentions(text, await cs.agent_names(db, cid))
    admitted, capped_by = await _admitted(db, cid, principal, len(targets))
    mentions = _enqueue(db, cid, msg.id, targets, requested_by=principal,
                        chain_id=chain_id, depth=0, skipped=len(targets) - admitted)
    await _touch(db, cid)
    await db.execute(
        update(ChatChannelMember)
        .where(ChatChannelMember.conversation_id == cid, ChatChannelMember.principal == principal,
               ChatChannelMember.last_read_position < position)
        .values(last_read_position=position, last_read_at=now)
        .execution_options(synchronize_session=False))
    await db.flush()
    if before_commit is not None:
        before_commit(msg.id, [f.id for f in files], admitted)
    await db.commit()
    out = await message_out(db, cid, msg.id)
    return Posted(message=out or {}, mentions=await mentions_out(db, mentions),
                  file_ids=[f.id for f in files], capped_by=capped_by)


async def post_agent_note(db: AsyncSession, cid: str, agent: str, mention_id: str | None,
                          text: str) -> dict[str, Any] | None:
    """A fixed note in the thread, written as the agent's (no turn ran)."""
    try:
        await cs.lock_channel(db, cid)
    except cs.ChannelRefused:
        return None
    msg = ChatMessage(conversation_id=cid, position=await _next_position(db, cid),
                      role="assistant", content=text, status=DONE, created_at=store.utcnow(),
                      parts_json=json.dumps([{"type": "note", "text": text}]),
                      author_kind=AGENT, author=agent, author_name=agent, mention_id=mention_id)
    db.add(msg)
    await _touch(db, cid)
    await db.commit()
    return await message_out(db, cid, msg.id)


async def start_agent_message(db: AsyncSession, cid: str, agent: str,
                              mention_id: str) -> tuple[str, int] | None:
    """Take the channel's run lock (``idle`` -> ``running``) and write the
    agent's ``running`` message; its id and position, or ``None`` when the
    channel is gone or a turn holds the lock."""
    try:
        await cs.lock_channel(db, cid)
    except cs.ChannelRefused:
        return None
    claimed = await db.execute(
        update(ChatConversation)
        .where(ChatConversation.id == cid, ChatConversation.kind == cs.CHANNEL,
               ChatConversation.status == "idle")
        .values(status="running", updated_at=store.utcnow())
        .execution_options(synchronize_session=False))
    if not claimed.rowcount:
        await db.rollback()
        return None
    position = await _next_position(db, cid)
    msg = ChatMessage(conversation_id=cid, position=position, role="assistant",
                      status=RUNNING, created_at=store.utcnow(), author_kind=AGENT,
                      author=agent, author_name=agent, mention_id=mention_id)
    db.add(msg)
    await db.commit()
    return msg.id, position


async def enqueue_handoffs(db: AsyncSession, cid: str, message_id: str, agents: list[str], *,
                           requested_by: str, chain_id: str, depth: int,
                           max_handoffs: int) -> tuple[list[dict[str, Any]], list[str]]:
    """Hand-offs of an agent's answer (``depth`` of the new mentions); only
    agents that are still in the channel, and at most ``max_handoffs``
    hand-offs in the whole chain (counted under the channel lock, so two
    answers of one chain never pass it together). The new mentions, and the
    agents not handed on to because the chain had used them up. A chain with
    a canceled mention takes no hand-off at all: a cancel ends the chain."""
    try:
        await cs.lock_channel(db, cid)
    except cs.ChannelRefused:
        return [], []
    canceled = (await db.execute(
        select(ChatChannelMention.id)
        .where(ChatChannelMention.chain_id == chain_id, ChatChannelMention.error == CANCELED)
        .limit(1))).first()
    if canceled is not None:
        await db.rollback()
        return [], []
    current = set(await cs.agent_names(db, cid))
    targets = [a for a in agents if a in current]
    used = (await db.execute(
        select(func.count()).select_from(ChatChannelMention)
        .where(ChatChannelMention.chain_id == chain_id, ChatChannelMention.depth > 0)
    )).scalar_one()
    room = max(0, max_handoffs - used)
    rows = _enqueue(db, cid, message_id, targets[:room],
                    requested_by=requested_by, chain_id=chain_id, depth=depth)
    await db.commit()
    return await mentions_out(db, rows), targets[room:]


# ---------------------------------------------------------------------------
# The mention queue
# ---------------------------------------------------------------------------
async def move_mention(db: AsyncSession, mid: str, frm: tuple[str, ...], to: str, *,
                       error: str | None = None) -> bool:
    """``frm`` -> ``to`` in one conditional ``UPDATE``; whether it moved. A
    final status stamps ``finished_at``, a move to ``awaiting_confirm``
    ``waiting_since``."""
    values: dict[str, Any] = {"status": to}
    if to == AWAITING:
        values["waiting_since"] = store.utcnow()
    if to not in OPEN:
        values.update(finished_at=store.utcnow(), error=error)
    result = await db.execute(
        update(ChatChannelMention)
        .where(ChatChannelMention.id == mid, ChatChannelMention.status.in_(frm))
        .values(**values).execution_options(synchronize_session=False))
    await db.commit()
    return bool(result.rowcount)


async def awaiting_counts(db: AsyncSession, cid: str, principal: str) -> tuple[int, int]:
    """The channel's mentions waiting for a confirmation: the person's, all."""
    return await open_counts(db, cid, principal, (AWAITING,))


async def end_agent_message(db: AsyncSession, message_id: str, status: str) -> bool:
    """End an agent's message that is still ``running`` (a turn that was
    given up: its task may store its own outcome over it later); whether it
    moved. One conditional UPDATE judged by its rowcount."""
    moved = await db.execute(
        update(ChatMessage)
        .where(ChatMessage.id == message_id, ChatMessage.status == RUNNING)
        .values(status=status)
        .execution_options(synchronize_session=False))
    await db.commit()
    return bool(moved.rowcount)


async def open_in_chain_rows(db: AsyncSession, chain_id: str) -> list[ChatChannelMention]:
    """The chain's open (queued, waiting or running) mentions."""
    return list((await db.execute(
        select(ChatChannelMention)
        .where(ChatChannelMention.chain_id == chain_id, ChatChannelMention.status.in_(OPEN))
        .order_by(ChatChannelMention.created_at))).scalars().all())


async def open_waiting_in_chain(db: AsyncSession, chain_id: str) -> list[ChatChannelMention]:
    """The chain's mentions that are queued or wait for a confirmation."""
    return list((await db.execute(
        select(ChatChannelMention)
        .where(ChatChannelMention.chain_id == chain_id,
               ChatChannelMention.status.in_((QUEUED, AWAITING)))
        .order_by(ChatChannelMention.created_at))).scalars().all())


async def awaiting_older_than(db: AsyncSession, cutoff: Any) -> list[ChatChannelMention]:
    return list((await db.execute(
        select(ChatChannelMention)
        .where(ChatChannelMention.status == AWAITING,
               func.coalesce(ChatChannelMention.waiting_since,
                             ChatChannelMention.created_at) < cutoff)
        .order_by(ChatChannelMention.created_at))).scalars().all())


async def channels_with_queued(db: AsyncSession) -> list[str]:
    return list((await db.execute(
        select(ChatChannelMention.conversation_id)
        .where(ChatChannelMention.status == QUEUED).distinct())).scalars().all())


async def is_channel_agent(db: AsyncSession, cid: str, name: str) -> bool:
    return (await db.execute(
        select(ChatChannelAgent.id)
        .where(ChatChannelAgent.conversation_id == cid, ChatChannelAgent.agent_name == name)
    )).first() is not None


async def sweep_at_startup(db: AsyncSession) -> int:
    """Startup only: no chain survives a restart (its token was in memory),
    so every open mention fails as ``interrupted``. Assumes ONE app
    instance, like the other startup sweeps."""
    result = await db.execute(
        update(ChatChannelMention).where(ChatChannelMention.status.in_(OPEN))
        .values(status=FAILED, error=INTERRUPTED, finished_at=store.utcnow())
        .execution_options(synchronize_session=False))
    await db.commit()
    return max(result.rowcount or 0, 0)


# ---------------------------------------------------------------------------
# Read markers and files
# ---------------------------------------------------------------------------
async def mark_read(db: AsyncSession, cid: str, principal: str, position: int) -> int:
    """Move the member's read marker forward to ``position`` (at most the
    channel's last message); the marker as it is now."""
    last = (await db.execute(
        select(func.max(ChatMessage.position)).where(ChatMessage.conversation_id == cid)
    )).scalar_one() or 0
    target = min(position, last)
    await db.execute(
        update(ChatChannelMember)
        .where(ChatChannelMember.conversation_id == cid, ChatChannelMember.principal == principal,
               ChatChannelMember.last_read_position < target)
        .values(last_read_position=target, last_read_at=store.utcnow())
        .execution_options(synchronize_session=False))
    await db.commit()
    member = await cs.membership(db, cid, principal)
    return member.last_read_position if member is not None else target


async def uploads_of(db: AsyncSession, cid: str, file_ids: list[str]) -> list[ChatFile]:
    """The uploads ``file_ids`` of the channel that still exist, with their
    bytes, in the order given (a turn reads them when it starts: a chain
    holds only the ids)."""
    found: dict[str, ChatFile] = {}
    for chunk in _chunks(file_ids):
        rows = await db.execute(
            select(ChatFile).where(ChatFile.conversation_id == cid, ChatFile.id.in_(chunk),
                                   ChatFile.kind == "upload"))
        found.update({row.id: row for row in rows.scalars().all()})
    return [found[fid] for fid in file_ids if fid in found]


async def channel_file(db: AsyncSession, cid: str, fid: str) -> ChatFile | None:
    """A file of the channel with its bytes (the caller checked membership)."""
    return (await db.execute(
        select(ChatFile).where(ChatFile.id == fid, ChatFile.conversation_id == cid)
    )).scalar_one_or_none()
