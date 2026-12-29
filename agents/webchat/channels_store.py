"""Persistence of team channels: membership, agents, the invite link and the
known users (design 2026-12-20, ``docs/designs`` local).

A channel is a ``chat_conversations`` row of kind ``channel`` whose
``principal`` is its owner; its people are ``chat_channel_members`` (the
owner is one of them), its agents ``chat_channel_agents``. The regular chat
(``agents.webchat.store``) reads ``chat`` rows only and every function here
reads ``channel`` rows only, so neither ever shows the other.

Membership-scoped: the routes ask :func:`membership` first and answer 404
for a channel the caller is not in. Every change of a channel's people,
agents or invite first locks the channel row (:func:`lock_channel`: ``FOR UPDATE``
on Postgres and HANA, the write lock up front on SQLite), so the limits and
the advanced rule are checked against what the change will see.

The advanced rule: a channel's access is ``advanced`` while every member had
advanced access (``agents.access.is_developer``) when last seen
(``ChatKnownUser.advanced``, refreshed from the caller's claims at every
``/chat/api/me``, channel post and stream open); an
advanced admin agent may be added only then, and once one is in the channel
only people with advanced access may be added or join.

Statements run on SQLite, Postgres and SAP HANA: no ``RETURNING``, no
``Text`` column compared, ordered or grouped, ``IN`` lists in chunks of 500.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import unicodedata
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agents import auth
from agents.access import ADVANCED, BASIC, agent_allowed, is_developer, tier_of
from agents.db import (
    AgentConfig,
    ChatChannelAgent,
    ChatChannelInvite,
    ChatChannelMember,
    ChatConversation,
    ChatKnownUser,
    ChatMessage,
    begin_exclusive_write,
)
from agents.ide.models import iso_utc
from agents.ide.store import _chunks
from agents.text_units import cut_utf16
from agents.webchat import store
from agents.webchat.user_agents import chat_usable

CHANNEL = "channel"
OWNER = "owner"
MEMBER = "member"
MAX_PEOPLE = 50
MAX_AGENTS = 10
MAX_SEARCH = 10
SEARCH_MIN = 3
SEARCH_MAX = 100
MAX_MESSAGES_LISTED = 200
DESCRIPTION_CHARS = 300
PERSONAL_DATA_UNITS = 255
INVITE_BYTES = 32
MAX_TOKEN_CHARS = 200
INVITE_PATH = "/#/join/"

NOTICE = ("Agents' answers in this channel are visible to every member. An agent "
          "answers as the person who mentioned it, with that person's access.")

# Fixed refusal texts (never an input value).
NOT_FOUND = "No such channel"
MEMBER_NOT_FOUND = "No such member"
AGENT_NOT_FOUND = "No such agent"
UNKNOWN_USER = "Unknown user"
UNKNOWN_AGENT = "Unknown agent"
ALREADY_MEMBER = "This person is already a member"
ALREADY_AGENT = "This agent is already in the channel"
OWNER_STAYS = "The owner cannot be removed"
OWNER_CANNOT_LEAVE = "The owner cannot leave the channel"
PEOPLE_LIMIT = f"A channel has at most {MAX_PEOPLE} people"
AGENT_LIMIT = f"A channel has at most {MAX_AGENTS} agents"
ADVANCED_PEOPLE = ("This channel has advanced agents: add only people with "
                   "advanced access")
ADVANCED_AGENT = "An advanced agent needs every member to have advanced access"
RUNNING = "an agent is answering"

# What personal data drops: control, format, surrogate and line / paragraph
# separator characters (as ``auth.display_name`` does).
_DROPPED = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


class ChannelRefused(Exception):
    """A refused change: the route answers ``status`` with ``detail``, a
    fixed text."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _personal(value: Any) -> str | None:
    """A name or e-mail address as stored: a string without the dropped
    characters, trimmed, cut to 255 UTF-16 units; ``None`` when nothing is
    left or it is no string."""
    if not isinstance(value, str):
        return None
    kept = "".join(ch for ch in value if unicodedata.category(ch) not in _DROPPED).strip()
    return cut_utf16(kept, PERSONAL_DATA_UNITS).strip() or None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def invite_url(token: str) -> str:
    """Where the invite link points: ``<public base>/#/join/<token>``, the
    web chat's page at the root (``auth.public_base_url``, the approuter's
    route; relative when it is not set). A link of an earlier version,
    ``/chat#/join/<token>``, still works: ``GET /chat`` redirects to ``/``
    and the browser keeps the fragment. The token is in the fragment: a
    browser never sends a fragment, so it reaches no server or approuter log;
    the web chat posts it to ``/chat/api/channels/join``."""
    return f"{auth.public_base_url() or ''}{INVITE_PATH}{token}"


# ---------------------------------------------------------------------------
# Known users
# ---------------------------------------------------------------------------
def signed_in(claims: dict[str, Any] | None) -> bool:
    """Whether the caller is a signed-in user: always without an XSUAA
    validator (local development, as ``require_user`` admits everyone
    there), else validated claims of a user token (``auth.is_user_token``);
    a validator that cannot be set up admits nobody."""
    try:
        validator = auth.get_validator()
    except Exception:  # noqa: BLE001 - AuthConfigurationError: fail closed
        return False
    if validator is None:
        return True
    return isinstance(claims, dict) and auth.is_user_token(claims)


async def upsert_known_user(db: AsyncSession, principal: str, *, name: Any, email: Any,
                            advanced: bool) -> None:
    """Insert or update the known user ``principal`` and commit. An UPDATE
    first; when it reached no row an INSERT in a SAVEPOINT, and when a
    concurrent first call inserted meanwhile, the UPDATE again."""
    values = {"name": _personal(name), "email": _personal(email),
              "advanced": 1 if advanced else 0, "last_seen_at": store.utcnow()}
    stmt = (update(ChatKnownUser).where(ChatKnownUser.principal == principal)
            .values(**values).execution_options(synchronize_session=False))
    if not (await db.execute(stmt)).rowcount:
        try:
            async with db.begin_nested():
                db.add(ChatKnownUser(principal=principal, **values))
        except IntegrityError:
            await db.execute(stmt)
    await db.commit()


async def record_caller(db: AsyncSession, principal: str,
                        claims: dict[str, Any] | None) -> bool:
    """Record the signed-in caller as a known user from the validated
    claims (never from a request body); whether a row was written."""
    if not signed_in(claims):
        return False
    claims = claims if isinstance(claims, dict) else {}
    await upsert_known_user(db, principal, name=auth.display_name(claims),
                            email=claims.get("email"), advanced=is_developer(claims))
    return True


async def search_known_users(db: AsyncSession, q: str, *,
                             exclude: str) -> list[dict[str, Any]]:
    """At most :data:`MAX_SEARCH` known users whose name, e-mail address or
    user id contains ``q`` (case-insensitive; ``%`` and ``_`` are plain
    characters), never ``exclude`` (the caller). The route checks the length
    of ``q``: the whole list is never answered."""
    pattern = store.like_pattern(q)
    esc = store.LIKE_ESCAPE
    rows = (await db.execute(
        select(ChatKnownUser.principal, ChatKnownUser.name, ChatKnownUser.email)
        .where(ChatKnownUser.principal != exclude,
               or_(func.lower(ChatKnownUser.principal).like(pattern, escape=esc),
                   func.lower(ChatKnownUser.name).like(pattern, escape=esc),
                   func.lower(ChatKnownUser.email).like(pattern, escape=esc)))
        .order_by(ChatKnownUser.principal).limit(MAX_SEARCH)
    )).all()
    return [{"principal": r.principal, "name": r.name, "email": r.email} for r in rows]


# ---------------------------------------------------------------------------
# Reading channels
# ---------------------------------------------------------------------------
async def get_channel(db: AsyncSession, cid: str) -> ChatConversation | None:
    """The channel ``cid`` (a conversation of kind ``channel``), or None."""
    return (await db.execute(
        select(ChatConversation)
        .where(ChatConversation.id == cid, ChatConversation.kind == CHANNEL)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()


async def membership(db: AsyncSession, cid: str, principal: str) -> ChatChannelMember | None:
    """The caller's membership of the channel ``cid``, or None (not a
    channel, or not a member)."""
    return (await db.execute(
        select(ChatChannelMember)
        .join(ChatConversation, ChatConversation.id == ChatChannelMember.conversation_id)
        .where(ChatChannelMember.conversation_id == cid,
               ChatChannelMember.principal == principal,
               ChatConversation.kind == CHANNEL)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()


async def _counts(db: AsyncSession, model: Any, ids: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for chunk in _chunks(ids):
        rows = await db.execute(
            select(model.conversation_id, func.count())
            .where(model.conversation_id.in_(chunk)).group_by(model.conversation_id)
        )
        out.update({cid: n for cid, n in rows.all()})
    return out


async def _unread(db: AsyncSession, principal: str, ids: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for chunk in _chunks(ids):
        rows = await db.execute(
            select(ChatChannelMember.conversation_id, func.count(ChatMessage.id))
            .join(ChatMessage, ChatMessage.conversation_id == ChatChannelMember.conversation_id)
            .where(ChatChannelMember.principal == principal,
                   ChatChannelMember.conversation_id.in_(chunk),
                   ChatMessage.position > ChatChannelMember.last_read_position)
            .group_by(ChatChannelMember.conversation_id)
        )
        out.update({cid: n for cid, n in rows.all()})
    return out


async def list_channels(db: AsyncSession, principal: str) -> list[dict[str, Any]]:
    """The channels the caller is a member of, newest activity first, with
    the caller's role and unread count and the number of people and agents."""
    rows = (await db.execute(
        select(ChatConversation, ChatChannelMember.role)
        .join(ChatChannelMember, ChatChannelMember.conversation_id == ChatConversation.id)
        .where(ChatChannelMember.principal == principal, ChatConversation.kind == CHANNEL)
        .order_by(ChatConversation.updated_at.desc(), ChatConversation.id.desc())
    )).all()
    ids = [conv.id for conv, _ in rows]
    people = await _counts(db, ChatChannelMember, ids)
    agents = await _counts(db, ChatChannelAgent, ids)
    unread = await _unread(db, principal, ids)
    return [
        {"id": conv.id, "name": conv.title, "owner": conv.principal, "role": role,
         "unread": unread.get(conv.id, 0), "updated_at": iso_utc(conv.updated_at),
         "members": people.get(conv.id, 0), "agents": agents.get(conv.id, 0),
         "status": conv.status}
        for conv, role in rows
    ]


async def _members(db: AsyncSession, cid: str) -> list[tuple[str, str, str | None, bool]]:
    """``(principal, role, name, advanced)`` of every member, the owner
    first, then in the order they joined. A member without a known-user row
    has no name and counts as without advanced access (fails closed)."""
    rows = (await db.execute(
        select(ChatChannelMember.principal, ChatChannelMember.role, ChatKnownUser.name,
               ChatKnownUser.advanced)
        .outerjoin(ChatKnownUser, ChatKnownUser.principal == ChatChannelMember.principal)
        .where(ChatChannelMember.conversation_id == cid)
        .order_by(ChatChannelMember.joined_at, ChatChannelMember.principal)
    )).all()
    out = [(r.principal, r.role, r.name, r.advanced == 1) for r in rows]
    return sorted(out, key=lambda m: m[1] != OWNER)


def _access(members: list[tuple[str, str, str | None, bool]]) -> str:
    return ADVANCED if members and all(m[3] for m in members) else BASIC


async def channel_access(db: AsyncSession, cid: str) -> str:
    """``advanced`` while every member had advanced access when last seen,
    else ``basic``. The channel runner re-checks it per turn."""
    return _access(await _members(db, cid))


async def agent_names(db: AsyncSession, cid: str) -> list[str]:
    return list((await db.execute(
        select(ChatChannelAgent.agent_name)
        .where(ChatChannelAgent.conversation_id == cid)
        .order_by(ChatChannelAgent.added_at, ChatChannelAgent.agent_name)
    )).scalars().all())


async def _agent_rows(db: AsyncSession, names: list[str]) -> dict[str, AgentConfig]:
    if not names:
        return {}
    rows = (await db.execute(select(AgentConfig).where(AgentConfig.name.in_(names)))).scalars()
    return {r.name: r for r in rows}


def _agent_out(name: str, row: AgentConfig | None, access: str) -> dict[str, Any]:
    if row is None:  # deleted by an admin since it was added
        return {"name": name, "description": "", "tier": BASIC,
                "channel_safe": False, "answering": False}
    return {
        "name": name,
        "description": store.one_line(row.description or "", DESCRIPTION_CHARS),
        "tier": tier_of(row),
        "channel_safe": bool(getattr(row, "channel_safe", 0)),
        "answering": chat_usable(row) and agent_allowed(row, access),
    }


async def channel_detail(db: AsyncSession, conv: ChatConversation,
                         role: str) -> dict[str, Any]:
    """The channel as a member sees it. The invite says only whether one is
    active: its token exists nowhere but in the answer that made it."""
    members = await _members(db, conv.id)
    access = _access(members)
    names = await agent_names(db, conv.id)
    rows = await _agent_rows(db, names)
    invite = (await db.execute(
        select(ChatChannelInvite.id).where(ChatChannelInvite.conversation_id == conv.id)
    )).first()
    return {
        "id": conv.id,
        "name": conv.title,
        "owner": conv.principal,
        "role": role,
        "access": access,
        "members": [{"principal": p, "name": n, "role": r} for p, r, n, _ in members],
        "agents": [_agent_out(n, rows.get(n), access) for n in names],
        "invite": {"active": invite is not None},
        "notice": NOTICE,
    }


def _parts(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def message_dict(m: ChatMessage, files: list[dict[str, Any]]) -> dict[str, Any]:
    """A channel message as members read it; its files and file parts carry
    the member-checked channel download ``url``."""
    from agents.webchat.channel_queue import with_file_urls

    return {"id": m.id, "position": m.position, "role": m.role, "author_kind": m.author_kind,
            "author": m.author, "author_name": m.author_name, "content": m.content,
            "parts": with_file_urls(m.conversation_id, _parts(m.parts_json)),
            "status": m.status, "created_at": iso_utc(m.created_at),
            "mention_id": m.mention_id, "files": files}


async def list_messages(db: AsyncSession, cid: str, *, after: int | None = None,
                        before: int | None = None) -> list[dict[str, Any]]:
    """At most :data:`MAX_MESSAGES_LISTED` of the channel's messages, oldest
    first, each with its author and files: the first ones after position
    ``after`` (catching up), else the last ones before position ``before``
    (scrolling back), else the newest (opening the channel)."""
    from agents.webchat.channel_queue import message_files

    stmt = select(ChatMessage).where(ChatMessage.conversation_id == cid)
    if after is not None:
        stmt = stmt.where(ChatMessage.position > after).order_by(ChatMessage.position)
    else:
        if before is not None:
            stmt = stmt.where(ChatMessage.position < before)
        stmt = stmt.order_by(ChatMessage.position.desc())
    rows = list((await db.execute(stmt.limit(MAX_MESSAGES_LISTED))).scalars().all())
    if after is None:
        rows.reverse()
    files = await message_files(db, cid, [m.id for m in rows])
    return [message_dict(m, files.get(m.id, [])) for m in rows]


# ---------------------------------------------------------------------------
# Changing channels
# ---------------------------------------------------------------------------
async def create_channel(db: AsyncSession, owner: str, name: str) -> ChatConversation:
    """A new channel named ``name`` (one line, cut) with ``owner`` as its
    owner and first member, in one transaction."""
    now = store.utcnow()
    conv = ChatConversation(principal=owner, title=store.one_line(name) or store.DEFAULT_TITLE,
                            kind=CHANNEL, created_at=now, updated_at=now, status="idle")
    db.add(conv)
    await db.flush()
    db.add(ChatChannelMember(conversation_id=conv.id, principal=owner, role=OWNER,
                             joined_at=now))
    await db.commit()
    await db.refresh(conv)
    return conv


async def lock_channel(db: AsyncSession, cid: str) -> ChatConversation:
    """The channel row, locked for this transaction; refused 404 when there
    is none. Call it before any other statement of the session."""
    await begin_exclusive_write(db)
    conv = (await db.execute(
        select(ChatConversation)
        .where(ChatConversation.id == cid, ChatConversation.kind == CHANNEL)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if conv is None:
        await db.rollback()
        raise ChannelRefused(404, NOT_FOUND)
    return conv


async def refuse(db: AsyncSession, status: int, detail: str) -> ChannelRefused:
    await db.rollback()
    return ChannelRefused(status, detail)


async def _member_count(db: AsyncSession, cid: str) -> int:
    return (await db.execute(
        select(func.count()).select_from(ChatChannelMember)
        .where(ChatChannelMember.conversation_id == cid)
    )).scalar_one()


async def _has_advanced_agent(db: AsyncSession, cid: str) -> bool:
    rows = await _agent_rows(db, await agent_names(db, cid))
    return any(tier_of(row) == ADVANCED for row in rows.values())


async def rename_channel(db: AsyncSession, cid: str, name: str) -> None:
    await db.execute(
        update(ChatConversation)
        .where(ChatConversation.id == cid, ChatConversation.kind == CHANNEL)
        .values(title=store.one_line(name) or store.DEFAULT_TITLE)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def delete_channel(db: AsyncSession, cid: str) -> bool:
    """Delete the channel with its children; ``False`` while an agent runs
    in it (or when it is not there)."""
    result = await db.execute(
        delete(ChatConversation)
        .where(ChatConversation.id == cid, ChatConversation.kind == CHANNEL,
               ChatConversation.status != "running")
        .execution_options(synchronize_session=False)
    )
    if not result.rowcount:
        await db.rollback()
        return False
    await store.delete_children(db, [cid])
    await db.commit()
    return True


async def _admit(db: AsyncSession, cid: str, principal: str, *, advanced: bool) -> None:
    """The limit and the advanced rule for one more person; the caller holds
    the channel lock."""
    if await _member_count(db, cid) >= MAX_PEOPLE:
        raise await refuse(db, 422, PEOPLE_LIMIT)
    if not advanced and await _has_advanced_agent(db, cid):
        raise await refuse(db, 422, ADVANCED_PEOPLE)
    db.add(ChatChannelMember(conversation_id=cid, principal=principal, role=MEMBER,
                             joined_at=store.utcnow()))
    await db.commit()


async def add_member(db: AsyncSession, cid: str, principal: str) -> None:
    """Add the known user ``principal``; their advanced access is the one
    recorded when they last signed in."""
    await lock_channel(db, cid)
    known = await db.get(ChatKnownUser, principal)
    if known is None:
        raise await refuse(db, 422, UNKNOWN_USER)
    if await membership(db, cid, principal) is not None:
        raise await refuse(db, 409, ALREADY_MEMBER)
    await _admit(db, cid, principal, advanced=known.advanced == 1)


async def remove_member(db: AsyncSession, cid: str, principal: str, *,
                        leaving: bool = False) -> None:
    """Remove a member (the owner's action) or let one leave; the owner
    stays either way."""
    await lock_channel(db, cid)
    member = await membership(db, cid, principal)
    if member is None:
        raise await refuse(db, 404, NOT_FOUND if leaving else MEMBER_NOT_FOUND)
    if member.role == OWNER:
        raise await refuse(db, 409, OWNER_CANNOT_LEAVE if leaving else OWNER_STAYS)
    await db.execute(
        delete(ChatChannelMember)
        .where(ChatChannelMember.conversation_id == cid,
               ChatChannelMember.principal == principal)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def add_agent(db: AsyncSession, cid: str, name: str, *, added_by: str) -> None:
    """Add a chat-usable admin agent; an advanced one only while every
    member has advanced access."""
    await lock_channel(db, cid)
    row = (await _agent_rows(db, [name])).get(name)
    if row is None or not chat_usable(row):
        raise await refuse(db, 422, UNKNOWN_AGENT)
    names = await agent_names(db, cid)
    if name in names:
        raise await refuse(db, 409, ALREADY_AGENT)
    if len(names) >= MAX_AGENTS:
        raise await refuse(db, 422, AGENT_LIMIT)
    if tier_of(row) == ADVANCED and _access(await _members(db, cid)) != ADVANCED:
        raise await refuse(db, 422, ADVANCED_AGENT)
    db.add(ChatChannelAgent(conversation_id=cid, agent_name=name, added_by=added_by,
                            added_at=store.utcnow()))
    await db.commit()


async def remove_agent(db: AsyncSession, cid: str, name: str) -> None:
    await lock_channel(db, cid)
    result = await db.execute(
        delete(ChatChannelAgent)
        .where(ChatChannelAgent.conversation_id == cid, ChatChannelAgent.agent_name == name)
        .execution_options(synchronize_session=False)
    )
    if not result.rowcount:
        raise await refuse(db, 404, AGENT_NOT_FOUND)
    await db.commit()


async def reset_invite(db: AsyncSession, cid: str, created_by: str) -> str:
    """A new invite token (32 random bytes, URL-safe) replacing any earlier
    one; only its SHA-256 is stored. The token is answered once."""
    await lock_channel(db, cid)
    token = secrets.token_urlsafe(INVITE_BYTES)
    await db.execute(
        delete(ChatChannelInvite).where(ChatChannelInvite.conversation_id == cid)
        .execution_options(synchronize_session=False)
    )
    db.add(ChatChannelInvite(conversation_id=cid, token_hash=token_hash(token),
                             created_by=created_by, created_at=store.utcnow()))
    await db.commit()
    return token


async def revoke_invite(db: AsyncSession, cid: str) -> None:
    """Remove the invite; under the channel lock like a reset, so the two
    never interleave (404 when the channel is gone)."""
    await lock_channel(db, cid)
    await db.execute(
        delete(ChatChannelInvite).where(ChatChannelInvite.conversation_id == cid)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def channel_for_token(db: AsyncSession, token: Any) -> ChatConversation | None:
    """The channel whose active invite has ``token``, or None.

    An indexed equality lookup on the SHA-256, not a constant-time compare,
    and that is fine: the token is 256 random bits and the database holds
    only its digest, so a timing difference of the index could at best tell
    an attacker about digest prefixes, which gives no way to a token (finding
    a preimage of a chosen prefix is as hard as guessing the token). The
    caller re-checks the invite under the channel lock (:func:`join`).
    """
    if not _usable_token(token):
        return None
    return (await db.execute(
        select(ChatConversation)
        .join(ChatChannelInvite, ChatChannelInvite.conversation_id == ChatConversation.id)
        .where(ChatChannelInvite.token_hash == token_hash(token),
               ChatConversation.kind == CHANNEL)
    )).scalar_one_or_none()


def _usable_token(token: Any) -> bool:
    return isinstance(token, str) and bool(token) and len(token) <= MAX_TOKEN_CHARS


async def join(db: AsyncSession, cid: str, principal: str, *, token: str,
               advanced: bool) -> None:
    """Make the caller a member of ``cid`` (found by ``token``); a member
    already is left as they are. The invite is looked up again under the
    channel lock: a token reset or revoked since the lookup is refused with
    the 404 of an unknown token, so nobody is admitted on a dead link."""
    await lock_channel(db, cid)
    still = None
    if _usable_token(token):
        still = (await db.execute(
            select(ChatChannelInvite.id)
            .where(ChatChannelInvite.conversation_id == cid,
                   ChatChannelInvite.token_hash == token_hash(token))
        )).first()
    if still is None:
        raise await refuse(db, 404, NOT_FOUND)
    if await membership(db, cid, principal) is not None:
        await db.rollback()
        return
    await _admit(db, cid, principal, advanced=advanced)
