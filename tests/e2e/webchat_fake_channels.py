"""Team channels for the web chat fake server (``webchat_fake_server.py``).

TEST-ONLY, standard library only. Implements the "API contract" of
``docs/plans/2026-12-20-team-channels.md`` with in-memory state: ``GET /users``,
the ``/channels`` routes (membership, agents, invite link, join, messages,
mentions, confirm, cancel, read, file and file preview) and a live
``GET /channels/{id}/stream``. Messages are paged as the server pages them: the
newest 200 without ``after``, the 200 before ``?before=<position>``. A channel
runs one agent turn at a time (a thread per channel): ``btp-admin`` is "safe for
channels" and answers at once with streamed text, a tool and a hand-off to
``@entitlement-analyst`` (depth + 1, at most 5) when that agent is in the
channel; ``entitlement-analyst`` reads SAP as the signed-in user, so its mention
waits ``awaiting_confirm`` until the person who mentioned it answers.

Seeded: "Release war room" (owned by the signed-in user, two more people, both
agents, a stored agent answer, one mention of Bram and one of the signed-in user
waiting for confirmation), "Ops handover" (owned by Ann, three unread
messages) and "Shift log" (450 messages, for paging). Personal data are invented.
"""
# ruff: noqa: E501
from __future__ import annotations

import json
import queue
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

USERS = [
    {"principal": "ann.peeters@example.org", "name": "Ann Peeters", "email": "ann.peeters@example.org", "advanced": False},
    {"principal": "bram.claes@example.org", "name": "Bram Claes", "email": "bram.claes@example.org", "advanced": False},
    {"principal": "chloe.dubois@example.org", "name": "Chlo\u00e9 Dubois", "email": "chloe.dubois@example.org", "advanced": True},
    {"principal": "dirk.janssens@example.org", "name": "Dirk Janssens", "email": "dirk.janssens@example.org", "advanced": False},
]
SAFE = {"btp-admin"}          # "Safe for channels"
USER_IDENTITY = {"entitlement-analyst"}  # reads SAP as the signed-in user
MAX_DEPTH = 5
PAGE = 200          # the messages of one page
MAX_OPEN = 20       # open mentions of one channel; beyond it a mention is skipped (too_many_open)
OPEN = ("queued", "awaiting_confirm", "running")
NOTICE = ("Agents' answers in this channel are visible to every member. An agent "
          "answers as the person who mentioned it, with that person's access.")
ADVANCED_PEOPLE = "This channel has advanced agents: add only people with advanced access"
ADVANCED_AGENT = "An advanced agent needs every member to have advanced access"
NO_CHANNEL = "No such channel"

BTP_ANSWER = """**Destination** in `acme-core-dev`: 8 of 20 instances used, none created since July.

| Service | Used | Quota |
|---|---:|---:|
| Destination | 8 | 20 |
| Job Scheduling | 3 | 5 |

@entitlement-analyst can you check which of these nobody used in the last 90 days?"""
ANALYST_ANSWER = "Nobody used **Job Scheduling** in `acme-core-dev` in the last 90 days (3 of 5 instances idle); Destination is in use daily. I would release 2 Job Scheduling instances."


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class ChannelFake:
    """In-memory channels; `handle(handler, method, parts, query)` serves one request."""

    def __init__(self, *, principal: str, me_name: str, developer: bool, admin_agents: list[dict],
                 nap: Callable[[float], None], parse_multipart: Callable,
                 preview: Callable[[dict], tuple[int, dict]] | None = None) -> None:
        self.me = principal
        self.preview = preview
        self.developer = developer
        self.agents = {a["name"]: a for a in admin_agents}
        self.nap = nap
        self.parse_multipart = parse_multipart
        self.lock = threading.RLock()
        self.wake: dict[str, threading.Event] = {}
        self.users = {u["principal"]: dict(u) for u in USERS}
        self.users[principal] = {"principal": principal, "name": me_name, "email": principal, "advanced": developer}
        self.channels: dict[str, dict] = {}
        self.messages: dict[str, list[dict]] = {}
        self.mentions: dict[str, list[dict]] = {}
        self.subscribers: dict[str, list[queue.Queue]] = {}
        self.turn_log: dict[str, list[tuple[str, dict]]] = {}  # the running turn's events, replayed to a new subscriber
        self.files: dict[str, tuple[str, str, bytes, str]] = {}  # file id -> (channel, media type, bytes, name)
        self.seq = 0
        self.seed()

    # ---- state ----
    def nid(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}{self.seq}"

    def new_channel(self, name: str, owner: str) -> dict:
        cid = self.nid("ch")
        ch = {"id": cid, "name": name, "owner": owner, "members": {owner: {"role": "owner", "last_read": 0}},
              "agents": [], "invite": None, "status": "idle", "updated_at": datetime.now(timezone.utc)}
        self.channels[cid] = ch
        self.messages[cid] = []
        self.mentions[cid] = []
        self.subscribers[cid] = []
        self.turn_log[cid] = []
        self.wake[cid] = threading.Event()
        threading.Thread(target=self.runner, args=(cid,), daemon=True).start()
        return ch

    def add_message(self, cid: str, kind: str, author: str, content: str, *, parts=None, at=None, mention_id=None,
                    status: str = "done", files=None) -> dict:
        msgs = self.messages[cid]
        name = self.users.get(author, {}).get("name", author) if kind == "person" else author
        m = {"id": self.nid("m"), "position": (msgs[-1]["position"] + 1) if msgs else 1,
             "role": "user" if kind == "person" else "assistant", "author_kind": kind, "author": author,
             "author_name": name, "content": content, "parts": parts or [], "status": status, "files": files or [],
             "created_at": iso(at or datetime.now(timezone.utc))}
        if mention_id:
            m["mention_id"] = mention_id
        msgs.append(m)
        self.channels[cid]["updated_at"] = datetime.now(timezone.utc)
        return m

    def mentions_in(self, cid: str, text: str) -> list[str]:
        names = sorted(self.channels[cid]["agents"], key=len, reverse=True)
        found: list[str] = []
        # as channel_rules.parse_mentions: an @ at the start or after whitespace only
        for m in re.finditer(r"(?<!\S)@([\w.()-]+(?: [\w.()-]+)*)", text):
            tail = m.group(1).lower()
            for n in names:
                if tail.startswith(n.lower()) and not re.match(r"[\w-]", tail[len(n):len(n) + 1] or " ") and n not in found:
                    found.append(n)
                    break
        return found

    def enqueue(self, cid: str, message_id: str, agent: str, by: str, depth: int, chain: str,
                parent: dict | None = None) -> dict:
        full = sum(1 for m in self.mentions[cid] if m["status"] in OPEN) >= MAX_OPEN
        mt = {"id": self.nid("n"), "message_id": message_id, "agent": agent, "requested_by": by,
              "requested_by_name": self.users.get(by, {}).get("name", by), "depth": depth, "status": "queued",
              "parent_mention_id": parent["id"] if parent else None,
              "handed_off_by": parent["agent"] if parent else None,
              "origin_message_id": parent["origin_message_id"] if parent else message_id,
              "chain_id": chain, "confirmed": False}
        if full:
            mt["status"], mt["error"] = "skipped", "too_many_open"
        self.mentions[cid].append(mt)
        self.wake[cid].set()
        return mt

    def seed(self) -> None:
        t0 = datetime.now(timezone.utc) - timedelta(hours=2)
        ch = self.new_channel("Release war room", self.me)
        cid = ch["id"]
        for p in ("ann.peeters@example.org", "bram.claes@example.org"):
            ch["members"][p] = {"role": "member", "last_read": 0}
        ch["agents"] = ["btp-admin", "entitlement-analyst"]
        m1 = self.add_message(cid, "person", "ann.peeters@example.org", "Morning all. @btp-admin does dev still have spare Destination quota?", at=t0)
        n1 = self.enqueue(cid, m1["id"], "btp-admin", "ann.peeters@example.org", 0, "k1")
        n1["status"] = "done"
        self.add_message(cid, "agent", "btp-admin", BTP_ANSWER.split("\n\n@")[0], at=t0 + timedelta(minutes=1), mention_id=n1["id"], parts=[
            {"type": "tool", "id": "t1", "name": "list_entitlements", "status": "done", "args": "subaccount=acme-core-dev", "output": "12 services, 2 with spare quota", "duration_ms": 1400},
            {"type": "usage", "input_tokens": 1820, "output_tokens": 260, "total_tokens": 2080, "requests": 3, "model": "gpt-5.6-terra", "duration_ms": 6100}])
        m3 = self.add_message(cid, "person", "bram.claes@example.org", "Thanks. @entitlement-analyst which of those did nobody use since July?", at=t0 + timedelta(minutes=4))
        self.enqueue(cid, m3["id"], "entitlement-analyst", "bram.claes@example.org", 0, "k2")["status"] = "awaiting_confirm"
        m4 = self.add_message(cid, "person", self.me, "@entitlement-analyst same question for the test subaccount, please.", at=t0 + timedelta(minutes=6))
        self.enqueue(cid, m4["id"], "entitlement-analyst", self.me, 0, "k3")["status"] = "awaiting_confirm"
        ch["members"][self.me]["last_read"] = m4["position"]
        ops = self.new_channel("Ops handover", "ann.peeters@example.org")
        oid = ops["id"]
        ops["members"][self.me] = {"role": "member", "last_read": 0}
        ops["agents"] = ["btp-admin"]
        for i, text in enumerate(["Handover for the night shift: the job scheduler in dev was restarted at 17:40.",
                                  "Nothing else open. @btp-admin please keep an eye on the quota alerts.",
                                  "I am off from tomorrow; Dirk takes over."]):
            self.add_message(oid, "person", "ann.peeters@example.org", text, at=t0 - timedelta(hours=20) + timedelta(minutes=i))
        log = self.new_channel("Shift log", self.me)
        lid = log["id"]
        log["members"]["dirk.janssens@example.org"] = {"role": "member", "last_read": 0}
        start = t0 - timedelta(days=9)
        for i in range(450):
            who = self.me if i % 3 == 0 else "dirk.janssens@example.org"
            self.add_message(lid, "person", who, f"Shift note {i + 1}: all checks green.", at=start + timedelta(minutes=30 * i))
        log["members"][self.me]["last_read"] = 440

    # ---- views ----
    def member(self, cid: str) -> dict | None:
        ch = self.channels.get(cid)
        return ch if ch and self.me in ch["members"] else None

    def unread(self, cid: str) -> int:
        last = self.channels[cid]["members"][self.me]["last_read"]
        return sum(1 for m in self.messages[cid] if m["position"] > last and m["author"] != self.me)

    def summary(self, ch: dict) -> dict:
        return {"id": ch["id"], "name": ch["name"], "owner": ch["owner"], "role": ch["members"][self.me]["role"],
                "unread": self.unread(ch["id"]), "updated_at": iso(ch["updated_at"]), "members": len(ch["members"]),
                "agents": len(ch["agents"]), "status": ch["status"]}

    def all_advanced(self, ch: dict) -> bool:
        return all(self.users.get(p, {}).get("advanced") for p in ch["members"])

    def detail(self, ch: dict, url: str | None = None) -> dict:
        adv = self.all_advanced(ch)
        out = {"id": ch["id"], "name": ch["name"], "owner": ch["owner"], "role": ch["members"][self.me]["role"],
               "access": "advanced" if adv else "basic",
               "members": [{"principal": p, "name": self.users.get(p, {}).get("name", p), "role": v["role"]} for p, v in ch["members"].items()],
               "agents": [{"name": n, "description": self.agents.get(n, {}).get("description", ""), "tier": self.agents.get(n, {}).get("tier", "basic"),
                           "channel_safe": n in SAFE, "answering": self.agents.get(n, {}).get("tier") != "advanced" or adv} for n in ch["agents"]],
               "invite": {"active": ch["invite"] is not None}, "notice": NOTICE}
        if url:
            out["invite"]["url"] = url
        return out

    def mention_out(self, mt: dict) -> dict:
        out = {k: mt[k] for k in ("id", "message_id", "agent", "requested_by", "requested_by_name", "depth", "status",
                                  "parent_mention_id", "handed_off_by", "origin_message_id")}
        out["error"] = mt.get("error")  # a fixed code (too_many_waiting, credential_required, ...) or None
        return out

    # ---- live ----
    def broadcast(self, cid: str, event: str, data: dict) -> None:
        for q in list(self.subscribers.get(cid, [])):
            q.put((event, data))

    def runner(self, cid: str) -> None:
        while True:
            self.wake[cid].wait(timeout=1.0)
            self.wake[cid].clear()
            while True:
                with self.lock:
                    if cid not in self.channels:
                        return
                    nxt = None
                    for mt in self.mentions[cid]:
                        if mt["status"] != "queued":
                            continue
                        if mt["agent"] in USER_IDENTITY and mt["agent"] not in SAFE and not mt["confirmed"]:
                            mt["status"] = "awaiting_confirm"
                            self.broadcast(cid, "mention", self.mention_out(mt))
                            continue
                        nxt = mt
                        break
                    if nxt is None:
                        break
                    nxt["status"] = "running"
                    self.channels[cid]["status"] = "running"
                    self.broadcast(cid, "mention", self.mention_out(nxt))
                try:
                    self.turn(cid, nxt)
                except Exception:  # noqa: BLE001 - a fake: never let the thread die
                    with self.lock:
                        nxt["status"], nxt["error"] = "failed", "run_failed"
                        self.broadcast(cid, "error", {"mention_id": nxt["id"], "code": "run_failed", "message": "The run failed."})
                        self.broadcast(cid, "mention", self.mention_out(nxt))
                with self.lock:
                    self.channels[cid]["status"] = "idle"
                    self.turn_log[cid] = []

    def turn(self, cid: str, mt: dict) -> None:
        mid = mt["id"]
        agent = mt["agent"]
        def send(ev: str, data: dict) -> None:
            with self.lock:
                self.turn_log[cid].append((ev, {"mention_id": mid, **data}))
                self.broadcast(cid, ev, {"mention_id": mid, **data})

        started = time.monotonic()
        with self.lock:  # the runner writes the agent's row when the turn starts (its place)
            row = self.add_message(cid, "agent", agent, "", mention_id=mid, status="running")
        written: list[str] = []

        def stopped() -> bool:
            """Stopped meanwhile (POST .../cancel): the row keeps what was written, failed / canceled."""
            with self.lock:
                if mt["status"] == "running":
                    return False
                row.update(content="".join(written), status="failed", error="canceled")
                self.broadcast(cid, "message", row)
                send("done", {"message_id": row["id"], "status": "failed"})
                return True

        send("note", {"text": f"{agent} is reading the thread"})
        self.nap(0.8)
        if stopped():
            return
        tool = "list_entitlements" if agent == "btp-admin" else "usage_history"
        send("tool", {"id": f"{mid}-t", "agent": agent, "agent_id": None, "name": tool, "status": "running", "args": "subaccount=acme-core-dev"})
        self.nap(1.4)
        if stopped():
            return
        send("tool", {"id": f"{mid}-t", "agent": agent, "agent_id": None, "name": tool, "status": "done", "output": "12 services" if agent == "btp-admin" else "2 idle", "duration_ms": 1400})
        with self.lock:
            handoff = agent == "btp-admin" and "entitlement-analyst" in self.channels[cid]["agents"] and mt["depth"] < MAX_DEPTH
        text = BTP_ANSWER if handoff else (ANALYST_ANSWER if agent != "btp-admin" else BTP_ANSWER.split("\n\n@")[0])
        for i in range(0, len(text), 7):
            if stopped():
                return
            send("text", {"delta": text[i:i + 7]})
            written.append(text[i:i + 7])
            self.nap(0.02)
        usage = {"input_tokens": 1420, "output_tokens": 210, "total_tokens": 1630, "requests": 2, "tool_calls": 1, "model": "gpt-5.6-terra",
                 "duration_ms": int((time.monotonic() - started) * 1000), "agents": []}
        send("usage", usage)
        with self.lock:
            if mt["status"] != "running":
                return
            row.update(content=text, status="done", parts=[
                {"type": "tool", "id": f"{mid}-t", "name": tool, "status": "done", "output": "12 services", "duration_ms": 1400}, {"type": "usage", **usage}])
            msg = row
            mt["status"] = "done"
            self.broadcast(cid, "message", msg)
            send("done", {"message_id": msg["id"], "status": "done", "duration_ms": usage["duration_ms"]})
            self.broadcast(cid, "mention", self.mention_out(mt))
            if handoff:
                nm = self.enqueue(cid, msg["id"], "entitlement-analyst", mt["requested_by"], mt["depth"] + 1, mt["chain_id"],
                                  parent=mt)
                self.broadcast(cid, "mention", self.mention_out(nm))

    # ---- HTTP ----
    def no_content(self, h) -> None:
        h.send_response(204)
        h.send_header("Content-Length", "0")
        h.end_headers()

    def handle(self, h, method: str, parts: list[str], query: dict) -> None:  # noqa: C901 - a router
        if parts == ["users"] and method == "GET":
            q = (query.get("q", [""])[0] or "").strip().lower()
            if not 3 <= len(q) <= 100:
                return h.detail(422, "q must be 3 to 100 characters")
            with self.lock:
                hits = [{"principal": u["principal"], "name": u["name"], "email": u["email"]} for u in self.users.values()
                        if u["principal"] != self.me and (q in u["name"].lower() or q in u["email"].lower() or q in u["principal"].lower())]
            return h.send_json(200, hits[:10])
        if parts == ["channels"]:
            if method == "GET":
                with self.lock:
                    items = [self.summary(c) for c in self.channels.values() if self.me in c["members"]]
                items.sort(key=lambda c: c["updated_at"], reverse=True)
                return h.send_json(200, items)
            if method == "POST":
                name = h.json_body().get("name")
                if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120 or re.search(r"[\x00-\x1f\x7f]", name):
                    return h.detail(422, "name must not be empty")
                with self.lock:
                    ch = self.new_channel(name.strip(), self.me)
                    return h.send_json(201, self.detail(ch))
            return h.detail(405, "method not allowed")
        if parts == ["channels", "join"] and method == "POST":
            token = h.json_body().get("token")
            with self.lock:
                ch = next((c for c in self.channels.values() if c["invite"] and c["invite"] == token), None)
                if ch is None:
                    return h.detail(404, NO_CHANNEL)
                if any(self.agents.get(a, {}).get("tier") == "advanced" for a in ch["agents"]) and not self.users[self.me]["advanced"]:
                    return h.detail(422, ADVANCED_PEOPLE)
                ch["members"].setdefault(self.me, {"role": "member", "last_read": 0})
                return h.send_json(200, self.detail(ch))
        if parts[:1] != ["channels"] or len(parts) < 2:
            return h.detail(404, NO_CHANNEL)
        cid = parts[1]
        with self.lock:
            ch = self.member(cid)
        if ch is None:
            return h.detail(404, NO_CHANNEL)
        owner = ch["members"][self.me]["role"] == "owner"
        rest = parts[2:]
        if not rest:
            if method == "GET":
                with self.lock:
                    return h.send_json(200, self.detail(ch))
            if not owner:
                return h.detail(404, NO_CHANNEL)
            if method == "PATCH":
                name = h.json_body().get("name")
                if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
                    return h.detail(422, "name must not be empty")
                with self.lock:
                    ch["name"] = name.strip()
                    return h.send_json(200, self.detail(ch))
            if method == "DELETE":
                with self.lock:
                    if ch["status"] == "running":
                        return h.detail(409, "an agent is answering")
                    self.channels.pop(cid, None)
                    self.wake[cid].set()
                return self.no_content(h)
            return h.detail(405, "method not allowed")
        what = rest[0]
        if what == "members":
            if not owner:
                return h.detail(404, NO_CHANNEL)
            if method == "POST" and len(rest) == 1:
                p = h.json_body().get("principal")
                with self.lock:
                    if p not in self.users:
                        return h.detail(422, "Unknown user")
                    if any(self.agents.get(a, {}).get("tier") == "advanced" for a in ch["agents"]) and not self.users[p]["advanced"]:
                        return h.detail(422, ADVANCED_PEOPLE)
                    if p in ch["members"]:
                        return h.detail(409, "This person is already a member")
                    if len(ch["members"]) >= 50:
                        return h.detail(422, "A channel has at most 50 people")
                    ch["members"][p] = {"role": "member", "last_read": 0}
                    return h.send_json(200, self.detail(ch))
            if method == "DELETE" and len(rest) == 2:
                with self.lock:
                    if rest[1] == ch["owner"]:
                        return h.detail(409, "The owner cannot be removed")
                    ch["members"].pop(rest[1], None)
                return self.no_content(h)
        if what == "leave" and method == "POST":
            if owner:
                return h.detail(409, "The owner cannot leave the channel")
            with self.lock:
                ch["members"].pop(self.me, None)
            return self.no_content(h)
        if what == "agents":
            if not owner:
                return h.detail(404, NO_CHANNEL)
            if method == "POST" and len(rest) == 1:
                name = h.json_body().get("name")
                with self.lock:
                    a = self.agents.get(name)
                    if a is None:
                        return h.detail(422, "Unknown agent")
                    if a.get("tier") == "advanced" and not self.all_advanced(ch):
                        return h.detail(422, ADVANCED_AGENT)
                    if name in ch["agents"]:
                        return h.detail(409, "This agent is already in the channel")
                    if len(ch["agents"]) >= 10:
                        return h.detail(422, "A channel has at most 10 agents")
                    ch["agents"].append(name)
                    return h.send_json(200, self.detail(ch))
            if method == "DELETE" and len(rest) == 2:
                with self.lock:
                    if rest[1] in ch["agents"]:
                        ch["agents"].remove(rest[1])
                return self.no_content(h)
        if what == "invite":
            if not owner:
                return h.detail(404, NO_CHANNEL)
            if method == "POST":
                with self.lock:
                    ch["invite"] = secrets.token_urlsafe(32)
                    # as channels_store.invite_url without PUBLIC_BASE_URL: relative, the
                    # token in the fragment (it never reaches a server log)
                    return h.send_json(200, {"url": f"/chat#/join/{ch['invite']}"})
            if method == "DELETE":
                with self.lock:
                    ch["invite"] = None
                return self.no_content(h)
        if what == "messages":
            if method == "GET":
                try:
                    after = int(query.get("after", ["0"])[0] or 0)
                    before = int(query.get("before", ["0"])[0] or 0)
                except ValueError:
                    return h.detail(422, "after and before must be whole numbers")
                with self.lock:
                    msgs = self.messages[cid]
                    if after:
                        return h.send_json(200, [m for m in msgs if m["position"] > after])
                    if before:  # the 200 before that position, ascending
                        return h.send_json(200, [m for m in msgs if m["position"] < before][-PAGE:])
                    return h.send_json(200, msgs[-PAGE:])  # the newest 200, ascending
            if method == "POST":
                return self.post_message(h, ch)
        if what == "mentions":
            if method == "GET" and len(rest) == 1:
                with self.lock:
                    return h.send_json(200, [self.mention_out(m) for m in self.mentions[cid]])
            if method == "POST" and len(rest) == 3 and rest[2] == "confirm":
                run = h.json_body().get("run")
                if not isinstance(run, bool):
                    return h.detail(422, "run must be a boolean")
                with self.lock:
                    mt = next((m for m in self.mentions[cid] if m["id"] == rest[1] and m["requested_by"] == self.me), None)
                    if mt is None:
                        return h.detail(404, "No such mention")
                    if mt["status"] != "awaiting_confirm":
                        return h.detail(409, "This mention is not waiting for a confirmation.")
                    mt["status"], mt["confirmed"] = ("queued", True) if run else ("declined", False)
                    self.broadcast(cid, "mention", self.mention_out(mt))
                    self.wake[cid].set()
                    return h.send_json(200, self.mention_out(mt))
            if method == "POST" and len(rest) == 3 and rest[2] == "cancel":
                with self.lock:
                    mt = next((m for m in self.mentions[cid] if m["id"] == rest[1]), None)
                    if mt is None or (mt["requested_by"] != self.me and not owner):
                        return h.detail(404, "No such mention")
                    if mt["status"] not in OPEN:
                        return h.detail(409, "This mention has already ended.")
                    mt["status"], mt["error"] = "failed", "canceled"
                    self.broadcast(cid, "mention", self.mention_out(mt))
                    return h.send_json(200, self.mention_out(mt))
        if what == "read" and method == "POST":
            pos = h.json_body().get("position")
            if not isinstance(pos, int) or isinstance(pos, bool) or pos < 0:
                return h.detail(422, "position must be a whole number")
            with self.lock:
                me = ch["members"][self.me]
                last = self.messages[cid][-1]["position"] if self.messages[cid] else 0
                me["last_read"] = max(me["last_read"], min(pos, last))
            return h.send_json(200, {"position": me["last_read"]})
        if what == "files" and method == "GET" and len(rest) in (2, 3):
            with self.lock:
                f = self.files.get(rest[1])
            if f is None or f[0] != cid or (len(rest) == 3 and rest[2] != "preview"):
                return h.detail(404, "No such file")
            if len(rest) == 2:
                return h.send_bytes(200, f[2], f[1])
            if self.preview is None:
                return h.detail(415, "No preview for this file type")
            status, payload = self.preview({"id": rest[1], "name": f[3], "media_type": f[1], "data": f[2]})
            if payload.get("kind") == "inline":
                payload["url"] = f"/chat/api/channels/{cid}/files/{rest[1]}?inline=1"
            return h.send_json(status, payload)
        if what == "stream" and method == "GET":
            return self.stream(h, cid)
        return h.detail(404, NO_CHANNEL)

    def post_message(self, h, ch: dict) -> None:
        ctype = h.headers.get("Content-Type", "")
        if not ctype.startswith("multipart/form-data"):
            return h.detail(415, "multipart/form-data expected")
        fields, uploads = self.parse_multipart(ctype, h.body())
        text = (fields.get("text") or "").strip()
        if not text:
            return h.detail(422, "text is required")
        cid = ch["id"]
        with self.lock:
            files = []
            for name, mtype, data in uploads[:5]:
                fid = self.nid("f")
                self.files[fid] = (cid, mtype or "application/octet-stream", data, name)
                files.append({"id": fid, "name": name, "media_type": mtype or "application/octet-stream", "size": len(data),
                              "kind": "upload", "url": f"/chat/api/channels/{cid}/files/{fid}"})
            msg = self.add_message(cid, "person", self.me, text, files=files)
            ch["members"][self.me]["last_read"] = msg["position"]
            chain = self.nid("k")
            made = [self.enqueue(cid, msg["id"], a, self.me, 0, chain) for a in self.mentions_in(cid, text)]
            self.broadcast(cid, "message", msg)
            for mt in made:
                self.broadcast(cid, "mention", self.mention_out(mt))
            return h.send_json(201, {"message": msg, "mentions": [self.mention_out(m) for m in made]})

    def stream(self, h, cid: str) -> None:
        q: queue.Queue = queue.Queue()
        with self.lock:
            self.subscribers[cid].append(q)
            for item in self.turn_log.get(cid, [])[-500:]:  # as channel_live: the running turn so far
                q.put(item)
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Cache-Control", "no-cache, no-transform")
        h.send_header("X-Accel-Buffering", "no")
        h.send_header("Connection", "close")
        h.end_headers()
        try:
            while True:
                with self.lock:
                    if cid not in self.channels or self.me not in self.channels[cid]["members"]:
                        return
                try:
                    event, data = q.get(timeout=15)
                    h.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
                except queue.Empty:
                    h.wfile.write(b": ping\n\n")
                h.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
        finally:
            with self.lock:
                if q in self.subscribers.get(cid, []):
                    self.subscribers[cid].remove(q)
