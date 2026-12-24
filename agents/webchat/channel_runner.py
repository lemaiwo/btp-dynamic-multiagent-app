"""The agents of a team channel: the mention queue, one turn at a time per
channel, the identity of a turn, the confirmation, hand-offs and the live
stream (design 2026-12-20, ``docs/designs`` local).

**Posting.** :func:`post` stores a person's message and one ``queued``
mention per channel agent it names (``channel_queue``), answers at once and
wakes the channel's worker.

**The worker** (one task per channel, in process, started in an EMPTY
context so no request's token reaches it) takes the oldest ``queued``
mention and, per turn, checks again: the person who asked is still a member;
the agent is still a channel agent, enabled and chat-usable; the advanced
rule (``channels_store.channel_access``: an advanced agent answers only
while every member has advanced access, and only for a person who has it
now). Each refusal is a ``skipped`` mention with a fixed note in the thread.
An agent that acts as the signed-in user (``channel_rules.acts_as_user``)
and is not ``channel_safe`` waits ``awaiting_confirm`` until the person who
asked confirms (:func:`confirm`); the worker goes on with the next mention.

**Identity.** A turn runs as the person whose message started the chain:
their principal, claims, JWT and base URL are bound in the worker task
around ``run.start_turn`` (the turn task copies them at creation) and reset
in the same task; the tier is advanced only when that person's claims say so
AND the channel's access is advanced. Hand-offs keep the chain's identity.
The identity of a chain is held in memory only (:data:`_chains`), never in a
table; a confirmation refreshes it with the confirming person's (the same
person's) current token. After a restart no chain is left, so
:func:`sweep_at_startup` fails every open mention as ``interrupted``.

**The turn** is the web chat's own (``agents/webchat/run.py``): the admin
specialist run straight (``admin:<name>``) with the channel prompt
(``channel_rules.channel_prompt``), its events and parts, the run lock
(``status``), ``finish_turn`` (which moves ``updated_at`` and writes the
cost ledger under the channel) and cancel. It is not interactive: a tool
that needs a sign-in fails the turn (``credential_required``).

**Hand-offs.** A finished answer that mentions other channel agents enqueues
them in the same chain with ``depth + 1``; past :data:`MAX_DEPTH`, or past
:data:`MAX_HANDOFFS` hand-offs in the whole chain, a fixed note names the
agents not handed on to and nothing more runs. An agent never hands off to
itself.

**Deadline and cancel.** A turn still running after :data:`TURN_SECONDS` is
cancelled (``timeout``, a fixed note). :func:`cancel` lets the person who
asked, or the channel's owner, drop an open mention or stop its turn
(``canceled``).

**Live.** ``channel_live`` holds the subscribers; the runner sends it
``message`` (a stored message), ``mention`` (a mention's status) and the
running turn's events, each with ``mention_id`` (``done`` also carries
``message_id``).

**Bounds.** At most :data:`MAX_WAITING_PER_PERSON` mentions of one person
and :data:`MAX_WAITING_PER_CHANNEL` in all wait for a confirmation per
channel; :func:`sweep_once` (every :data:`SWEEP_SECONDS`) fails what waited
longer than :data:`WAIT_TTL_SECONDS` and the open mentions of a chain whose
token has expired, so no token is held past its ``exp``, and restarts the
worker of a channel with queued mentions. A post adds no open mention past
``channel_queue.MAX_OPEN_PER_PERSON`` / ``MAX_OPEN_PER_CHANNEL`` (it is stored
``skipped``), and a chain holds the ids of its uploads, never their bytes.
One process holds the workers and the chains (one app instance, as
elsewhere).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select

from agents import auth
from agents.access import ADVANCED, BASIC, is_developer, tier_of
from agents.db import AgentConfig, ChatChannelMention, SessionLocal
from agents.nexus.client import unverified_exp
from agents.webchat import channel_live as live
from agents.webchat import channel_queue as cq
from agents.webchat import channels_store as cs
from agents.webchat import run, store
from agents.webchat.channel_rules import (
    agent_acts_as_user,
    channel_prompt,
    parse_mentions,
)
from agents.webchat.uploads import Upload, extract
from agents.webchat.user_agents import chat_usable

logger = logging.getLogger(__name__)

MAX_DEPTH = 5
# Hand-offs of one chain in all (on top of the depth bound): an answer that
# mentions several agents, each mentioning several more, stays bounded.
MAX_HANDOFFS = 5
# A channel turn is stopped after this long (as a routine's turn).
TURN_SECONDS = 600.0
# A mention waits for its confirmation at most this long (a confirmation is a
# thing people do now); chains are checked every SWEEP_SECONDS.
WAIT_TTL_SECONDS = 3600.0
SWEEP_SECONDS = 60.0
MAX_WAITING_PER_PERSON = 5
MAX_WAITING_PER_CHANNEL = 20
# A turn asked to stop (its deadline, or a cancel) that has not ended is
# cancelled again every STOP_WAIT_SECONDS, at most STOP_ROUNDS times; then it
# is given up (``_give_up``). At shutdown the worker waits one such round.
STOP_WAIT_SECONDS = 10.0
STOP_ROUNDS = 6
# The status a given-up turn's message is ended with (the chat's own).
GIVEN_UP_STATUS = "canceled"

# Fixed notes written into the thread (no input value in any of them).
NOTE_UNAVAILABLE = "This agent did not answer: it is no longer available in this channel."
NOTE_ADVANCED = ("This agent did not answer: it answers only while every member of the "
                 "channel, and the person who asked, has advanced access.")
NOTE_NOT_MEMBER = ("This agent did not answer: the person who asked is no longer a member "
                   "of the channel.")
NOTE_EXPIRED = ("This agent did not answer: the sign-in of the person who asked has "
                "expired, or the request waited too long for a confirmation. Mention the "
                "agent again.")
NOTE_TOO_MANY_MINE = (f"This agent did not answer: the person who asked already has "
                      f"{MAX_WAITING_PER_PERSON} requests in this channel waiting for their "
                      "confirmation.")
NOTE_TOO_MANY = (f"This agent did not answer: {MAX_WAITING_PER_CHANNEL} requests in this "
                 "channel are already waiting for a confirmation.")
NOTE_DEPTH = "Not handed on to {names}: at most 5 hand-offs follow one person's message."
NOTE_TIMEOUT = ("This agent did not finish: its answer took longer than 10 minutes and "
                "was stopped.")
NOTE_FILE_GONE = ("A file of the message this agent answers is no longer available: it "
                  "answers without it.")
NOTE_TOO_MANY_OPEN_MINE = (f"This agent did not answer: the person who asked already has "
                           f"{cq.MAX_OPEN_PER_PERSON} requests open in this channel.")
NOTE_TOO_MANY_OPEN = (f"This agent did not answer: {cq.MAX_OPEN_PER_CHANNEL} requests are "
                      "already open in this channel.")

# Fixed error codes of a mention (``chat_channel_mentions.error``).
ERR_UNAVAILABLE = "agent_unavailable"
ERR_ADVANCED = "advanced_access"
ERR_NOT_MEMBER = "not_a_member"
ERR_CREDENTIAL = "credential_required"
ERR_CANCELED = cq.CANCELED
ERR_RUN_FAILED = "run_failed"
ERR_TIMEOUT = "timeout"
ERR_TOO_MANY = "too_many_waiting"
TURN_CODES = frozenset({ERR_CREDENTIAL, ERR_UNAVAILABLE, "model_unavailable", ERR_CANCELED,
                        ERR_RUN_FAILED, ERR_TIMEOUT})

NO_MENTION = "No such mention"
NOT_AWAITING = "This mention is not waiting for a confirmation."
NOT_OPEN = "This mention has already finished."
NOTE_CHAIN_CANCELED = ("The rest of this request was canceled: the agents it would still "
                       "have reached will not answer.")


@dataclass
class Identity:
    """Who a chain runs as: never stored, only held here."""

    principal: str
    claims: dict[str, Any] | None
    jwt: str | None
    base_url: str | None

    @classmethod
    def bound(cls, principal: str) -> Identity:
        """The identity bound to this request."""
        return cls(principal=principal, claims=auth.current_claims.get(),
                   jwt=auth.current_jwt.get(), base_url=auth.current_base_url.get())

    @property
    def expired(self) -> bool:
        """Whether the (unverified) ``exp`` of the token has passed."""
        if not self.jwt:
            return False
        exp = unverified_exp(self.jwt)
        return exp is not None and exp <= time.time()

    def __repr__(self) -> str:  # never the token or the claims
        return f"Identity(principal={self.principal!r})"


@dataclass
class Chain:
    identity: Identity
    # The ``chat_files`` ids of the uploads of the message that started the
    # chain (never the bytes: a turn reads them when it starts).
    files: dict[str, list[str]] = field(default_factory=dict)
    touched: float = field(default_factory=time.monotonic)


# Per process (one app instance, like the other runners).
_chains: dict[str, Chain] = {}
_confirmed: set[str] = set()
# channel id -> the mention its worker is running (set before the move to
# ``running``), and the running mentions somebody canceled.
_running: dict[str, str] = {}
_cancel_requested: set[str] = set()
# mention id -> set when its running turn is asked to stop (a cancel), so the
# worker starts its stop rounds at once rather than at the deadline.
_stop_asked: dict[str, asyncio.Event] = {}
_workers: dict[str, asyncio.Task] = {}
_pending: set[str] = set()
_sweeper: asyncio.Task | None = None


# ---------------------------------------------------------------------------
# Chains
# ---------------------------------------------------------------------------
def _remember(chain_id: str, chain: Chain) -> None:
    _chains[chain_id] = chain


async def _release_chain(chain_id: str) -> None:
    """Forget a chain once none of its mentions is open."""
    try:
        async with SessionLocal() as db:
            if await cq.open_in_chain(db, chain_id) == 0:
                _chains.pop(chain_id, None)
    except Exception as exc:  # noqa: BLE001 - the TTL drops it later
        logger.warning("channel runner: chain check failed (%s)", type(exc).__name__)


# ---------------------------------------------------------------------------
# Posting and confirming
# ---------------------------------------------------------------------------
async def post(cid: str, principal: str, text: str, uploads: list[Upload]) -> cq.Posted:
    """Store a person's message (``ChannelRefused`` 404 when the caller is
    not a member) and queue its mentions under the caller's identity."""
    chain_id = str(uuid4())
    identity = Identity.bound(principal)

    def register(message_id: str, file_ids: list[str], queued: int) -> None:
        # Before the commit: a running worker may take a mention at once.
        if queued:
            chain = Chain(identity)
            if file_ids:
                chain.files[message_id] = list(file_ids)
            _remember(chain_id, chain)

    # A failed commit leaves a chain with nothing open: the sweep forgets it.
    async with SessionLocal() as db:
        posted = await cq.post_person_message(
            db, cid, principal, text, [(u.name, u.media_type, u.data) for u in uploads],
            chain_id=chain_id, before_commit=register)
    live.broadcast(cid, "message", posted.message)
    for mention in posted.mentions:
        live.broadcast(cid, "mention", mention)
    note = NOTE_TOO_MANY_OPEN_MINE if posted.capped_by == cq.PERSON else NOTE_TOO_MANY_OPEN
    for mention in posted.mentions:
        if mention["status"] == cq.SKIPPED:
            try:
                await _note(cid, mention["agent"], mention["id"], note)
            except Exception as exc:  # noqa: BLE001 - the message is stored
                logger.warning("channel runner: a note could not be written (%s)",
                               type(exc).__name__)
    if any(m["status"] == cq.QUEUED for m in posted.mentions):
        wake(cid)
    return posted


async def confirm(cid: str, mid: str, principal: str, do_run: bool) -> dict[str, Any]:
    """The answer of the person who asked to a mention that waits for them:
    run it (as them, with their token of now) or decline it."""
    async with SessionLocal() as db:
        mention = await cq.get_mention(db, cid, mid)
    if mention is None or mention.requested_by != principal:
        raise cs.ChannelRefused(404, NO_MENTION)
    chain_id = mention.chain_id
    if do_run:
        # Before the move: the worker may take the mention right after it.
        _confirmed.add(mid)
        chain = _chains.get(chain_id)
        if chain is None:
            _remember(chain_id, Chain(Identity.bound(principal)))
        else:
            chain.identity, chain.touched = Identity.bound(principal), time.monotonic()
    async with SessionLocal() as db:
        moved = await cq.move_mention(db, mid, (cq.AWAITING,),
                                      cq.QUEUED if do_run else cq.DECLINED)
        if not moved:
            if do_run and not _confirmed_meanwhile(await cq.get_mention(db, cid, mid)):
                _confirmed.discard(mid)
            raise cs.ChannelRefused(409, NOT_AWAITING)
        mention = await cq.get_mention(db, cid, mid)
        out = (await cq.mentions_out(db, [mention]))[0] if mention is not None else {}
    live.broadcast(cid, "mention", out)
    if do_run:
        wake(cid)
    else:
        await _release_chain(chain_id)
    return out


def _confirmed_meanwhile(row: ChatChannelMention | None) -> bool:
    """Whether a confirmation that lost moved the mention: it waited
    (``waiting_since``) and is queued or running now. Then the confirmation
    the worker reads is the winner's and stays; a mention that never waited
    cannot be confirmed in advance."""
    return (row is not None and row.waiting_since is not None
            and row.status in (cq.QUEUED, cq.RUNNING))


def _stop_turn_of(cid: str, mid: str) -> None:
    """Cancel the channel's turn when it is ``mid``'s. No await between the
    check and the cancel: the worker either sees the request right after it
    starts the turn, or the turn is live here and is cancelled."""
    if _running.get(cid) == mid:
        _cancel_requested.add(mid)
        asked = _stop_asked.get(mid)
        if asked is not None:
            asked.set()
        run.cancel_turn(cid)


async def cancel(cid: str, mid: str, principal: str) -> dict[str, Any]:
    """Stop a mention for the person who asked or the channel's owner
    (anyone else: 404): a queued or waiting one is dropped, a running one's
    turn is cancelled (it stores itself). The mention is ``failed`` with
    ``canceled``; one already final is a 409. The rest of its chain ends with
    it: the chain's other open mentions are canceled too (one fixed note),
    and no hand-off is queued in a chain with a canceled mention
    (``channel_queue.enqueue_handoffs``)."""
    async with SessionLocal() as db:
        mention = await cq.get_mention(db, cid, mid)
        member = await cs.membership(db, cid, principal)
    if mention is None or member is None or (
            mention.requested_by != principal and member.role != cs.OWNER):
        raise cs.ChannelRefused(404, NO_MENTION)
    if not await _finish_mention(cid, mid, cq.OPEN, cq.FAILED, ERR_CANCELED):
        raise cs.ChannelRefused(409, NOT_OPEN)
    _stop_turn_of(cid, mid)
    # The cancel has happened: what follows must not turn it into a 500. The
    # rest of the chain also finds no hand-off and the sweep drops the chain.
    try:
        await _cancel_rest_of_chain(cid, mention)
    except Exception as exc:  # noqa: BLE001
        logger.warning("channel runner: canceling the rest of the chain of %s failed (%s)",
                       mid, type(exc).__name__)
    try:
        await _release_chain(mention.chain_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("channel runner: chain release failed (%s)", type(exc).__name__)
    async with SessionLocal() as db:
        row = await cq.get_mention(db, cid, mid)
        return (await cq.mentions_out(db, [row]))[0] if row is not None else {}


async def _cancel_rest_of_chain(cid: str, mention: ChatChannelMention) -> None:
    async with SessionLocal() as db:
        others = await cq.open_in_chain_rows(db, mention.chain_id)
    stopped = 0
    for row in others:
        if await _finish_mention(cid, row.id, cq.OPEN, cq.FAILED, ERR_CANCELED):
            stopped += 1
            _stop_turn_of(cid, row.id)
    if stopped:
        await _note(cid, mention.agent_name, None, NOTE_CHAIN_CANCELED)


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------
def wake(cid: str) -> None:
    """Make sure the channel's worker runs (in an empty context: no token of
    the caller reaches it)."""
    _pending.add(cid)
    task = _workers.get(cid)
    if task is None or task.done():
        _workers[cid] = asyncio.get_running_loop().create_task(
            _work(cid), context=contextvars.Context())


async def _work(cid: str) -> None:
    try:
        while cid in _pending:
            _pending.discard(cid)
            while True:
                async with SessionLocal() as db:
                    mention = await cq.next_queued(db, cid)
                if mention is None:
                    break
                await _handle_safely(cid, mention)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the next post wakes it again
        logger.warning("channel runner: worker stopped (%s)", type(exc).__name__)
    finally:
        if _workers.get(cid) is asyncio.current_task():
            _workers.pop(cid, None)


async def _handle_safely(cid: str, mention: ChatChannelMention) -> None:
    """Handle one mention; whatever goes wrong, it leaves ``queued``."""
    try:
        await _handle(cid, mention)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("channel runner: mention %s failed (%s)", mention.id,
                       type(exc).__name__)
        await _finish_mention(cid, mention.id, (cq.QUEUED, cq.RUNNING), cq.FAILED,
                              ERR_RUN_FAILED)
        if run.live_turn(cid) is None:
            # No turn holds the run lock: a failure between taking it and
            # starting the turn must not leave the channel `running`.
            async with SessionLocal() as db:
                await store.release_run(db, cid)
    finally:
        await _release_chain(mention.chain_id)


async def _finish_mention(cid: str, mid: str, frm: tuple[str, ...], to: str,
                          error: str | None = None) -> bool:
    """Move the mention and tell the channel; whether it moved. A final
    status also drops its confirmation."""
    if to not in cq.OPEN:
        _confirmed.discard(mid)
    async with SessionLocal() as db:
        if not await cq.move_mention(db, mid, frm, to, error=error):
            return False
        row = await cq.get_mention(db, cid, mid)
        if row is not None:
            live.broadcast(cid, "mention", (await cq.mentions_out(db, [row]))[0])
    return True


async def _note(cid: str, agent: str, mid: str | None, text: str) -> None:
    async with SessionLocal() as db:
        message = await cq.post_agent_note(db, cid, agent, mid, text)
    if message is not None:
        live.broadcast(cid, "message", message)


async def _skip(cid: str, mention: ChatChannelMention, error: str, note: str, *,
                status: str = cq.SKIPPED,
                frm: tuple[str, ...] = (cq.QUEUED,)) -> None:
    """End the mention without a turn, with a fixed note in the thread
    (only by the call that moved it)."""
    if await _finish_mention(cid, mention.id, frm, status, error):
        await _note(cid, mention.agent_name, mention.id, note)


def _run_tier(identity: Identity, channel_access: str) -> str:
    return ADVANCED if channel_access == ADVANCED and is_developer(identity.claims) else BASIC


async def _handle(cid: str, mention: ChatChannelMention) -> None:
    chain = _chains.get(mention.chain_id)
    if chain is not None:
        chain.touched = time.monotonic()
    # A confirmation counts for this one pass: taken now, so a later pass
    # (another confirmation) starts from what the person says then.
    confirmed = mention.id in _confirmed
    _confirmed.discard(mention.id)
    async with SessionLocal() as db:
        member = await cs.membership(db, cid, mention.requested_by)
        row = (await db.execute(select(AgentConfig).where(
            AgentConfig.name == mention.agent_name))).scalar_one_or_none()
        in_channel = await cq.is_channel_agent(db, cid, mention.agent_name)
        access = await cs.channel_access(db, cid)
        acts = row is not None and await agent_acts_as_user(db, row)
    if member is None:
        return await _skip(cid, mention, ERR_NOT_MEMBER, NOTE_NOT_MEMBER)
    if row is None or not in_channel or not chat_usable(row):
        return await _skip(cid, mention, ERR_UNAVAILABLE, NOTE_UNAVAILABLE)
    if chain is None or chain.identity.expired:
        return await _skip(cid, mention, ERR_CREDENTIAL, NOTE_EXPIRED, status=cq.FAILED)
    tier = _run_tier(chain.identity, access)
    if tier_of(row) == ADVANCED and tier != ADVANCED:
        return await _skip(cid, mention, ERR_ADVANCED, NOTE_ADVANCED)
    if acts and not row.channel_safe and not confirmed:
        return await _await_confirmation(cid, mention)
    await _turn(cid, mention, chain, tier)
    return None


async def _await_confirmation(cid: str, mention: ChatChannelMention) -> None:
    """Wait for the person who asked, within the caps on waiting mentions
    (each holds its chain's token in memory)."""
    async with SessionLocal() as db:
        mine, total = await cq.awaiting_counts(db, cid, mention.requested_by)
    if mine >= MAX_WAITING_PER_PERSON:
        return await _skip(cid, mention, ERR_TOO_MANY, NOTE_TOO_MANY_MINE)
    if total >= MAX_WAITING_PER_CHANNEL:
        return await _skip(cid, mention, ERR_TOO_MANY, NOTE_TOO_MANY)
    await _finish_mention(cid, mention.id, (cq.QUEUED,), cq.AWAITING)
    return None


async def _prompt(cid: str, mention: ChatChannelMention,
                  chain: Chain) -> tuple[list[Any], bool] | None:
    """The turn's prompt, the message's uploads read from ``chat_files``
    now; and whether one of them is gone."""
    wanted = chain.files.get(mention.message_id, [])
    async with SessionLocal() as db:
        found = await cq.thread_message(db, mention.message_id)
        if found is None:
            return None
        message, position = found
        thread = await cq.thread_before(db, cid, position)
        agents = await cq.agent_names(db, cid)
        rows = await cq.uploads_of(db, cid, wanted) if wanted else []
    text = channel_prompt(mention.agent_name, agents, thread, message)
    loaded = [Upload(name=r.name, media_type=r.media_type, data=r.data,
                     text=await asyncio.to_thread(extract, r.media_type, r.data))
              for r in rows]
    return run.build_prompt(text, loaded, [r.id for r in rows]), len(rows) < len(wanted)


def _start(data: run.TurnInput, identity: Identity) -> tuple[run.Turn, asyncio.Queue]:
    """Start the turn with the chain's identity bound: the turn task copies
    it at creation; reset here, in the same task."""
    bound = [(auth.current_principal, auth.current_principal.set(identity.principal)),
             (auth.current_jwt, auth.current_jwt.set(identity.jwt)),
             (auth.current_claims, auth.current_claims.set(identity.claims)),
             (auth.current_base_url, auth.current_base_url.set(identity.base_url))]
    try:
        return run.start_turn(data, {"assistant_message_id": data.assistant_message_id})
    finally:
        for var, token in reversed(bound):
            var.reset(token)


async def _turn(cid: str, mention: ChatChannelMention, chain: Chain, tier: str) -> None:
    built = await _prompt(cid, mention, chain)
    if built is None:
        return await _skip(cid, mention, ERR_UNAVAILABLE, NOTE_UNAVAILABLE)
    prompt, file_gone = built
    _running[cid] = mention.id  # before the move: a cancel then finds it
    _stop_asked[mention.id] = asked = asyncio.Event()
    try:
        async with SessionLocal() as db:
            if not await cq.move_mention(db, mention.id, (cq.QUEUED,), cq.RUNNING):
                return None
        await _broadcast_mention(cid, mention.id)
        if file_gone:
            await _note(cid, mention.agent_name, mention.id, NOTE_FILE_GONE)
        async with SessionLocal() as db:
            started = await cq.start_agent_message(db, cid, mention.agent_name, mention.id)
        if started is None:
            return await _finish_mention(cid, mention.id, (cq.RUNNING,), cq.FAILED,
                                         ERR_RUN_FAILED)
        message_id, _position = started
        data = run.TurnInput(
            conversation_id=cid, assistant_message_id=message_id,
            principal=chain.identity.principal, prompt=prompt, history=[], model_name=None,
            title=None, agent_ref=f"admin:{mention.agent_name}", access=tier,
            interactive=False)
        turn, queue = _start(data, chain.identity)
        if mention.id in _cancel_requested:  # canceled before the turn started
            asked.set()
            run.cancel_turn(cid)
        status, code = await _pump(cid, mention.id, message_id, turn, queue, asked)
    finally:
        _cancel_requested.discard(mention.id)
        _stop_asked.pop(mention.id, None)
        if _running.get(cid) == mention.id:
            _running.pop(cid, None)
    if status == cq.DONE:
        # A cancel that came first keeps the mention: no hand-off then.
        if await _finish_mention(cid, mention.id, (cq.RUNNING,), cq.DONE):
            await _hand_off(cid, mention, message_id)
    else:
        code = code if code in TURN_CODES else ERR_RUN_FAILED
        moved = await _finish_mention(cid, mention.id, (cq.RUNNING,), cq.FAILED, code)
        if moved and code == ERR_TIMEOUT:
            await _note(cid, mention.agent_name, mention.id, NOTE_TIMEOUT)
    return None


async def _broadcast_mention(cid: str, mid: str) -> None:
    async with SessionLocal() as db:
        row = await cq.get_mention(db, cid, mid)
        if row is not None:
            live.broadcast(cid, "mention", (await cq.mentions_out(db, [row]))[0])


async def _stored(cid: str, message_id: str) -> dict[str, Any] | None:
    try:
        async with SessionLocal() as db:
            return await cq.message_out(db, cid, message_id)
    except Exception as exc:  # noqa: BLE001 - the catch-up read shows it
        logger.warning("channel runner: reading the answer failed (%s)", type(exc).__name__)
        return None


async def _relay(cid: str, mid: str, message_id: str, queue: asyncio.Queue,
                 log: Any) -> tuple[str, str | None]:
    """Relay the turn's events until its end; its outcome and the code of
    its ``error`` event."""
    status, code = cq.FAILED, None
    while True:
        item = await queue.get()
        if not isinstance(item, tuple):  # the end of the turn
            break
        event, payload = item
        if event in ("start", "title"):
            continue
        if event == "message":  # a turn's notice; ``message`` is a stored one here
            event = "note"
        if event == "error":
            code = payload.get("code")
        if event == "file" and payload.get("file_id"):
            payload = {**payload, "url": cq.file_url(cid, payload["file_id"])}
        if event == "done":
            status = payload.get("status") or cq.FAILED
            stored = await _stored(cid, message_id)
            if stored is not None:
                live.broadcast(cid, "message", stored)
        out = {**payload, "mention_id": mid}
        live.log_event(log, event, out)
        live.broadcast(cid, event, out)
    return status, code


async def _pump(cid: str, mid: str, message_id: str, turn: run.Turn,
                queue: asyncio.Queue,
                asked: asyncio.Event | None = None) -> tuple[str, str | None]:
    """Relay the turn's events to the channel, each with ``mention_id``;
    the stored answer goes out as ``message`` right before ``done``. The
    turn's ``outcome`` and the code of its ``error`` event.

    A turn still running after :data:`TURN_SECONDS` is cancelled and answers
    ``timeout``, unless it stored itself as ``done`` meanwhile (the deadline
    fired while the answer was being stored): then the answer stands. A turn
    asked to stop (the deadline, or ``asked``: a cancel) is waited for in
    rounds of :data:`STOP_WAIT_SECONDS`, cancelled again each round with one
    WARNING, so the run lock is free before the worker takes the next
    mention. After :data:`STOP_ROUNDS` rounds it is given up
    (:func:`_give_up`): ``timeout`` or ``canceled``, and the queue goes on."""
    log = live.live_log(cid)
    relay = asyncio.ensure_future(_relay(cid, mid, message_id, queue, log))
    waiter = asyncio.ensure_future(asked.wait()) if asked is not None else None
    try:
        watched = {relay} if waiter is None else {relay, waiter}
        await asyncio.wait(watched, timeout=TURN_SECONDS,
                           return_when=asyncio.FIRST_COMPLETED)
        if relay.done():
            return relay.result()
        reason = ERR_CANCELED if waiter is not None and waiter.done() else ERR_TIMEOUT
        if reason == ERR_TIMEOUT:
            run.cancel_turn(cid)  # a cancel has already sent its own
        if not await _stop_in_rounds(cid, mid, relay):
            await _give_up(cid, mid, message_id, turn, reason)
            return cq.FAILED, reason
        status, code = relay.result()
        if reason == ERR_TIMEOUT:
            return (cq.DONE, None) if status == cq.DONE else (cq.FAILED, ERR_TIMEOUT)
        return status, code
    except asyncio.CancelledError:
        run.cancel_turn(cid)
        if turn.task is not None:
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(turn.task), STOP_WAIT_SECONDS)
        with suppress(Exception):
            await _finish_mention(cid, mid, (cq.RUNNING,), cq.FAILED, ERR_CANCELED)
        raise
    finally:
        for task in (relay, waiter):
            if task is not None and not task.done():
                task.cancel()
        turn.unsubscribe(queue)
        live.end_live_log(cid, log)


async def _stop_in_rounds(cid: str, mid: str, relay: asyncio.Future) -> bool:
    """Wait for a turn that was asked to stop; whether it ended within
    :data:`STOP_ROUNDS` rounds (each one that it did not is cancelled again
    and logged)."""
    for round_no in range(1, STOP_ROUNDS + 1):
        done, _ = await asyncio.wait({relay}, timeout=STOP_WAIT_SECONDS)
        if done:
            return True
        logger.warning("channel runner: the turn of mention %s in channel %s has not stopped "
                       "(round %d of %d); cancelling it again", mid, cid, round_no, STOP_ROUNDS)
        run.cancel_turn(cid)
    return False


async def _give_up(cid: str, mid: str, message_id: str, turn: run.Turn,
                   reason: str) -> None:
    """Let the queue go on past a turn whose task does not stop. The task
    cannot be forced to end: it is detached (it leaves the live turns, and
    when it ends at last it stores its message but leaves the run lock
    alone); the channel's run lock is released here, so the next mention can
    take it; the agent's message, if still ``running``, is ended as
    :data:`GIVEN_UP_STATUS` (the detached task may store its own outcome over
    it later). The mention itself is failed by the caller."""
    run.detach_turn(turn)
    try:
        # Bounded: a store that hangs inside its transaction may hold the
        # conversation row; the lock then stays taken (the next mentions fail
        # as ``run_failed`` until the task ends or the app restarts).
        async with asyncio.timeout(STOP_WAIT_SECONDS):
            async with SessionLocal() as db:
                await store.release_run(db, cid)
                ended = await cq.end_agent_message(db, message_id, GIVEN_UP_STATUS)
            if ended:
                stored = await _stored(cid, message_id)
                if stored is not None:
                    live.broadcast(cid, "message", stored)
    except Exception as exc:  # noqa: BLE001 - TimeoutError included; the startup sweep frees it
        logger.warning("channel runner: releasing a given-up turn failed (%s)",
                       type(exc).__name__)
    logger.warning("channel runner: gave up on the turn of mention %s in channel %s after "
                   "%d rounds (%s); its task runs on detached and the channel's run lock "
                   "was released", mid, cid, STOP_ROUNDS, reason)


async def _hand_off(cid: str, mention: ChatChannelMention, message_id: str) -> None:
    """Queue the channel agents the answer mentions, in the same chain."""
    async with SessionLocal() as db:
        found = await cq.thread_message(db, message_id)
        agents = await cq.agent_names(db, cid)
    if found is None:
        return
    targets = parse_mentions(found[0].content, agents, exclude=mention.agent_name)
    if not targets:
        return
    if mention.depth + 1 > MAX_DEPTH:
        await _note(cid, mention.agent_name, None, NOTE_DEPTH.format(names=", ".join(targets)))
        return
    async with SessionLocal() as db:
        made, left = await cq.enqueue_handoffs(
            db, cid, message_id, targets, requested_by=mention.requested_by,
            chain_id=mention.chain_id, depth=mention.depth + 1, max_handoffs=MAX_HANDOFFS)
    for item in made:
        live.broadcast(cid, "mention", item)
    if left:
        await _note(cid, mention.agent_name, None, NOTE_DEPTH.format(names=", ".join(left)))


# ---------------------------------------------------------------------------
# The periodic sweep
# ---------------------------------------------------------------------------
async def _expire(mention: ChatChannelMention) -> None:
    await _skip(mention.conversation_id, mention, ERR_CREDENTIAL, NOTE_EXPIRED,
                status=cq.FAILED, frm=(cq.QUEUED, cq.AWAITING))


async def sweep_once() -> None:
    """Never hold a token past its ``exp`` nor a confirmation longer than
    :data:`WAIT_TTL_SECONDS`: the open mentions of a chain whose token has
    expired, and every mention that waited too long, fail as
    ``credential_required`` with a note; a chain with nothing open left is
    forgotten. A channel with queued mentions and no worker gets one."""
    for chain_id in [k for k, c in _chains.items() if c.identity.expired]:
        _chains.pop(chain_id, None)
        async with SessionLocal() as db:
            rows = await cq.open_waiting_in_chain(db, chain_id)
        for row in rows:
            await _expire(row)
    async with SessionLocal() as db:
        stale = await cq.awaiting_older_than(
            db, store.utcnow() - timedelta(seconds=WAIT_TTL_SECONDS))
    for row in stale:
        await _expire(row)
    for chain_id in list(_chains):
        await _release_chain(chain_id)
    async with SessionLocal() as db:
        queued = await cq.channels_with_queued(db)
    for cid in queued:
        task = _workers.get(cid)
        if task is None or task.done():
            wake(cid)


async def _sweep_loop() -> None:
    while True:
        await asyncio.sleep(SWEEP_SECONDS)
        try:
            await sweep_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next pass tries again
            logger.warning("channel runner: sweep failed (%s)", type(exc).__name__)


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------
async def sweep_at_startup() -> int:
    """Every mention left open by the previous process fails as
    ``interrupted`` (its chain's token is gone)."""
    async with SessionLocal() as db:
        return await cq.sweep_at_startup(db)


def start() -> None:
    """Start the periodic sweep (an empty context: no request's token)."""
    global _sweeper
    loop = asyncio.get_running_loop()
    if _sweeper is None or _sweeper.done() or _sweeper.get_loop() is not loop:
        _sweeper = loop.create_task(_sweep_loop(), context=contextvars.Context())


async def stop() -> None:
    """Cancel the sweep and every worker (each cancels its turn, which
    stores itself) and forget what was held in memory.

    Only the unfinished tasks of the running loop are cancelled and awaited;
    any other task (done, or of a loop that is gone, as ``start`` allows) is
    just forgotten. On Python 3.11 ``asyncio.gather`` of a done task schedules
    a callback on that task's loop, which raises once the loop is closed."""
    global _sweeper
    loop = asyncio.get_running_loop()
    held = [*_workers.values(), *([_sweeper] if _sweeper is not None else [])]
    _sweeper = None
    tasks = [t for t in held if not t.done() and t.get_loop() is loop]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _workers.clear()
    _pending.clear()
    _chains.clear()
    _confirmed.clear()
    _running.clear()
    _cancel_requested.clear()
    _stop_asked.clear()
