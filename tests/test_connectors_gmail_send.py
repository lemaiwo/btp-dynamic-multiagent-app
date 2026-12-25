"""The ``gmail`` connector type: the executor, privacy and the review
findings. Harness: ``tests/connectors_gmail_helpers.py``.

The ``gmail`` connector type (``agents/connectors/gmail_mail.py``) on a fake
Gmail REST API (``httpx.MockTransport``), with the real sign-in path: the
token is read by ``PerUserOAuth2Auth`` from the test database under the
signed-in principal.

Run:  PYTHONUTF8=1 .venv/Scripts/python -m pytest tests/test_connectors_gmail_send.py -q
"""

# The ``env`` fixture is imported by name and taken as a parameter by the tests.
# ruff: noqa: F811
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.testdb import use_test_database  # noqa: E402

use_test_database()
os.environ.pop("VCAP_SERVICES", None)
os.environ.pop("VCAP_APPLICATION", None)

from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import confirmations as cf  # noqa: E402
from agents.connectors import gmail_http as gh  # noqa: E402
from agents.connectors import gmail_mail as gm  # noqa: E402
from agents.connectors import graph_http as gr  # noqa: E402
from agents.connectors import mail_contract as mc  # noqa: E402
from agents.connectors import types as ctypes  # noqa: E402
from agents.db import McpOAuthToken, SessionLocal  # noqa: E402
from tests.connectors_gmail_helpers import (  # noqa: E402,F401
    ALICE,
    BODY,
    CAROL,
    GOOGLE_CLIENT,
    ME,
    QUERY,
    SUBJECT,
    Env,
    Exploding,
    FakeGmail,
    _draft,
    _propose,
    env,
    message,
    raw_of,
)


async def test_execute_sends_the_stored_arguments_exactly_once(env: Env) -> None:
    await env.call("mail_send", to=[CAROL], cc=["dan@example.org"], subject=SUBJECT, body=BODY)
    env.fake.requests.clear()
    answer = await env.confirm(env.cards[0])
    assert answer["status"] == "done" and answer["outcome"]["code"] == "sent"
    (post,) = env.fake.posts
    assert post.url.path == f"{ME}/messages/send"
    sent = raw_of(post)
    assert (sent["To"], sent["Cc"], sent["Subject"]) == (CAROL, "dan@example.org", SUBJECT)
    assert sent["Bcc"] is None
    assert len(env.fake.requests) == 1


async def test_execute_a_reply_threads_it(env: Env) -> None:
    env.fake.messages["18c7"] = message("18c7")
    await env.call("mail_send_reply", message_id="18c7", body="Yes")
    env.fake.requests.clear()
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == "sent"
    (post,) = env.fake.posts
    assert json.loads(post.content)["threadId"] == "18c0aaaabbbbcccc"
    sent = raw_of(post)
    assert (sent["To"], sent["Subject"], sent["In-Reply-To"]) == (
        CAROL, f"Re: {SUBJECT}", "<m1@example.org>")


@pytest.mark.parametrize(("failure", "outcome"), [
    (lambda r: httpx.Response(500, stream=Exploding()), "outcome_unknown"),
    (lambda r: httpx.Response(502), "outcome_unknown"),
    (lambda r: httpx.Response(307, headers={"Location": "https://x.example/"}), "outcome_unknown"),
    (lambda r: httpx.Response(200, json={"no": "id"}), "outcome_unknown"),
    (lambda r: httpx.Response(200, content=b"<html>"), "outcome_unknown"),
    ("read_timeout", "outcome_unknown"),
    ("remote_closed", "outcome_unknown"),
    ("connect", "provider_error"),
    (lambda r: httpx.Response(429, headers={"Retry-After": "1"}), "throttled"),
    (lambda r: httpx.Response(403), "forbidden"),
    (lambda r: httpx.Response(400), "provider_error")])
@pytest.mark.parametrize("action", ["mail_send", "mail_send_reply", "mail_send_draft"])
async def test_send_failures_are_never_repeated(env: Env, failure: Any, outcome: str,
                                               action: str) -> None:
    await _propose(env, action)
    env.fake.requests.clear()

    def hook(request: httpx.Request) -> httpx.Response | None:
        if request.method != "POST":
            return None
        if failure == "read_timeout":
            raise httpx.ReadTimeout("slow marker-host")
        if failure == "remote_closed":
            raise httpx.RemoteProtocolError("closed")
        if failure == "connect":
            raise httpx.ConnectError("refused")
        return failure(request)

    env.fake.hook = hook
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == outcome
    assert answer["status"] == ("unknown" if outcome == "outcome_unknown" else "failed")
    assert len(env.fake.posts) == 1


async def test_our_own_deadline_after_send_is_outcome_unknown(env: Env, monkeypatch) -> None:
    await env.call("mail_send", to=[CAROL], subject="s", body="b")
    monkeypatch.setattr(gh, "TIMEOUT_SECONDS", 0.05)

    async def slow(request: httpx.Request) -> httpx.Response:
        import asyncio

        await asyncio.sleep(1)
        return httpx.Response(200, json={"id": "19ff"})

    class Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            env.fake.requests.append(request)
            return await slow(request)

    monkeypatch.setattr(gh, "HTTP_TRANSPORT", Slow())
    args = json.loads((await env.rows())[0].args_json)["args"]
    answer = await ctypes.TYPES["gmail"].execute("mail_send", args, env.exec_ctx())
    assert answer == {"outcome": "outcome_unknown"}
    assert len(env.fake.posts) == 1


async def test_recipient_domains_at_the_click_and_before_the_call(env: Env) -> None:
    await env.call("mail_send", to=[CAROL], subject="s", body="b")
    args = json.loads((await env.rows())[0].args_json)["args"]
    narrowed = {**env.config, "recipient_domains": ["example.com"]}
    kind = ctypes.TYPES["gmail"]
    assert kind.recheck("mail_send", args, narrowed) == "recipient_not_allowed"
    env.fake.requests.clear()
    assert await kind.execute("mail_send", args, env.exec_ctx(narrowed)) == {
        "outcome": "recipient_not_allowed"}
    assert env.fake.requests == []


async def test_execute_without_a_token_is_sign_in_required(env: Env) -> None:
    await env.call("mail_send", to=[CAROL], subject="s", body="b")
    args = json.loads((await env.rows())[0].args_json)["args"]
    async with SessionLocal() as s:
        from sqlalchemy import delete

        await s.execute(delete(McpOAuthToken))
        await s.commit()
    env.fake.requests.clear()
    assert await ctypes.TYPES["gmail"].execute("mail_send", args, env.exec_ctx()) == {
        "outcome": "sign_in_required"}
    assert env.fake.requests == []


async def test_execute_needs_the_deciding_users_token_key(env: Env) -> None:
    await env.call("mail_send", to=[CAROL], subject="s", body="b")
    args = json.loads((await env.rows())[0].args_json)["args"]
    env.fake.requests.clear()
    no_owner = cf.ExecuteContext(principal=ALICE, conversation_id=env.cid,
                                 confirmation_id="c1", connector_id=env.row.id,
                                 slug=env.row.slug, type="gmail", config=env.config)
    kind = ctypes.TYPES["gmail"]
    assert await kind.execute("mail_send", args, no_owner) == {"outcome": "sign_in_required"}
    other = cf.ExecuteContext(**{**no_owner.__dict__, "owner": "bob@example.com"})
    assert await kind.execute("mail_send", args, other) == {"outcome": "sign_in_required"}
    assert env.fake.requests == []


async def test_execute_refuses_stored_arguments_that_are_not_safe(env: Env) -> None:
    kind = ctypes.TYPES["gmail"]
    bad = {"account": "", "to": [CAROL], "cc": [], "subject": "x\r\nBcc: eve@example.org",
           "body": "b"}
    assert await kind.execute("mail_send", bad, env.exec_ctx()) == {"outcome": "not_allowed"}
    assert env.fake.requests == []


async def test_send_draft_card_shows_what_the_draft_holds(env: Env) -> None:
    env.fake.drafts["r-777"] = _draft(to=f"Carol <{CAROL}>", bcc="eve@example.org")
    answer = await env.call("mail_send_draft", draft_id="r-777")
    assert answer["status"] == "awaiting_confirmation"
    (card,) = env.cards
    assert card["fields"] == [{"label": "To", "value": [CAROL]},
                              {"label": "Bcc", "value": ["eve@example.org"]},
                              {"label": "Subject", "value": SUBJECT}]
    assert card["body"] == BODY
    stored = json.loads((await env.rows())[0].args_json)["args"]
    assert stored["body_digest"] == mc.body_digest(BODY)
    assert stored["draft_message_id"] == "19d1"


async def test_a_draft_with_attachments_is_refused(env: Env) -> None:
    env.fake.drafts["r-778"] = _draft("r-778", attachments=(("x.pdf", 10),))
    answer = await env.call("mail_send_draft", draft_id="r-778")
    assert answer["error"] == {"code": "invalid_argument", "argument": "draft_id",
                               "rule": "a draft with attachments is sent from the mail app",
                               "message": mc.ERROR_MESSAGES["invalid_argument"]}
    assert await env.rows() == []


async def test_a_draft_bcc_outside_the_domains_is_refused(env: Env) -> None:
    env.fake.drafts["r-779"] = _draft("r-779", to="bob@example.com", bcc="eve@example.org")
    ctx = env.ctx({**env.config, "recipient_domains": ["example.com"]})
    tools = (await ctypes.TYPES["gmail"].build_toolset(ctx)).tools
    answer = await tools["mail_send_draft"].function(draft_id="r-779")
    assert answer["error"]["code"] == "recipient_not_allowed"
    for closer in ctx.closers:
        await closer()


async def test_an_unchanged_draft_is_sent_once(env: Env) -> None:
    env.fake.drafts["r-777"] = _draft()
    await env.call("mail_send_draft", draft_id="r-777")
    env.fake.requests.clear()
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == "sent"
    (post,) = env.fake.posts
    assert post.url.path == f"{ME}/drafts/send"
    assert json.loads(post.content) == {"id": "r-777"}


@pytest.mark.parametrize("change", [
    {"message_id": "19d2"}, {"body": "Other text"}, {"subject": "Other"},
    {"cc": "zed@example.org"}, {"bcc": "eve@example.org"},
    {"attachments": (("a.pdf", 5),)}])
async def test_a_changed_draft_is_not_sent(env: Env, change: dict[str, Any]) -> None:
    env.fake.drafts["r-777"] = _draft()
    await env.call("mail_send_draft", draft_id="r-777")
    env.fake.drafts["r-777"] = _draft(**{"message_id": "19d1", **change})
    env.fake.requests.clear()
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == "draft_changed"
    assert env.fake.posts == []


async def test_a_deleted_draft_is_not_found(env: Env) -> None:
    env.fake.drafts["r-777"] = _draft()
    await env.call("mail_send_draft", draft_id="r-777")
    del env.fake.drafts["r-777"]
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == "not_found" and env.fake.posts == []


# ---------------------------------------------------------------------------
# Privacy: no mail text in a log line, an error or a preview
# ---------------------------------------------------------------------------
async def test_no_mail_text_reaches_the_log_or_a_preview(
        env: Env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    env.fake.messages["18c8"] = message("18c8")
    env.fake.drafts["r-777"] = _draft()
    search = await env.call("mail_search", query=QUERY)
    read = await env.call("mail_read", message_id="18c8")
    await env.call("mail_send", to=[CAROL], subject=SUBJECT, body=BODY)
    await env.call("mail_send_draft", draft_id="r-777")
    env.fake.hook = lambda r: httpx.Response(500) if r.method == "POST" else None
    await env.confirm(env.cards[0])
    # The database driver's own DEBUG lines carry statement parameters (the
    # stored confirmation row): not the app's log lines.
    text = "\n".join(r.getMessage() for r in caplog.records
                     if not r.name.startswith(("aiosqlite", "sqlalchemy")))
    assert any(r.name.startswith("agents.connectors") for r in caplog.records)
    for marker in (SUBJECT, BODY, QUERY, "marker-gquery", CAROL, "users/me/messages?"):
        assert marker not in text
    for name, content in (("g_mail_mail_search", search), ("g_mail_mail_read", read)):
        line = ca.activity_summary(name, content)
        assert SUBJECT not in line and BODY not in line and CAROL not in line
    shown = ca.preview_args("g_mail_mail_send", {"to": [CAROL], "subject": SUBJECT,
                                                 "body": BODY})
    assert CAROL not in json.dumps(shown) and SUBJECT not in json.dumps(shown)
    assert ca.preview_args("g_mail_mail_search", {"query": QUERY})["query"] == "<25 chars>"


async def test_errors_carry_no_gmail_text(env: Env) -> None:
    env.fake.hook = lambda r: httpx.Response(
        403, json={"error": {"message": "Insufficient marker-gmail-text"}})
    answer = await env.call("mail_search", query=QUERY)
    assert "marker" not in json.dumps(answer)
    assert answer == {"error": {"code": "forbidden", "message": mc.ERROR_MESSAGES["forbidden"]}}


# ---------------------------------------------------------------------------
# Review findings (fail closed on addresses, the draft's raw form, CPU work)
# ---------------------------------------------------------------------------
DRAFT_RULE = "a recipient of this draft has no usable address"


@pytest.mark.parametrize("to", [
    "bob@example.com; dan@example.org",          # ; is no separator
    "undisclosed-recipients:;",                  # an empty group
    "bob@example.com, bad<<x, dan@example.org",  # a malformed entry among good ones
    '"x@evil.example" <bob@example.com>',        # an @ the parse does not account for
    "bob@example.com, ,dan@example.org@x"])
async def test_a_draft_header_the_parser_cannot_account_for_is_refused(env: Env,
                                                                      to: str) -> None:
    # The Cc alone would be readable: it must not stand in for the whole.
    env.fake.drafts["r-780"] = _draft("r-780", to=to, cc="dan@example.org")
    answer = await env.call("mail_send_draft", draft_id="r-780")
    assert answer["error"] == {"code": "invalid_argument", "argument": "draft_id",
                               "rule": DRAFT_RULE,
                               "message": mc.ERROR_MESSAGES["invalid_argument"]}
    assert await env.rows() == [] and env.cards == []


async def test_a_group_with_members_is_read_whole(env: Env) -> None:
    env.fake.drafts["r-781"] = _draft("r-781", to="Team: bob@example.com, dan@example.org;")
    assert (await env.call("mail_send_draft", draft_id="r-781"))["status"] == (
        "awaiting_confirmation")
    assert env.cards[0]["fields"][0] == {"label": "To",
                                         "value": ["bob@example.com", "dan@example.org"]}


async def test_a_draft_edited_to_an_unreadable_header_is_not_sent(env: Env) -> None:
    env.fake.drafts["r-777"] = _draft()
    await env.call("mail_send_draft", draft_id="r-777")
    env.fake.drafts["r-777"] = _draft(to="bob@example.com; eve@example.org")
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == "draft_changed" and env.fake.posts == []


async def test_a_plain_reply_to_a_mail_to_an_undisclosed_group_works(env: Env) -> None:
    env.fake.messages["18d0"] = message("18d0", to="undisclosed-recipients:;")
    answer = await env.call("mail_send_reply", message_id="18d0", body="Thanks")
    assert answer["status"] == "awaiting_confirmation"
    assert env.cards[0]["fields"][0] == {"label": "To", "value": [CAROL]}
    refused = await env.call("mail_send_reply", message_id="18d0", body="Thanks",
                             reply_all=True)
    assert refused["error"]["rule"] == "a recipient of this message has no usable address"


async def test_a_draft_with_an_html_part_says_so_on_the_card(env: Env) -> None:
    env.fake.drafts["r-777"] = _draft(html_alt=f"<p>{BODY}</p>")
    await env.call("mail_send_draft", draft_id="r-777")
    (card,) = env.cards
    assert card["fields"][-1] == {
        "label": "Formatting",
        "value": "This draft has formatting. The card shows its text only."}
    stored = json.loads((await env.rows())[0].args_json)["args"]
    assert stored["formatted"] is True and len(stored["raw_digest"]) == 64


async def test_a_change_only_in_the_html_part_is_draft_changed(env: Env) -> None:
    env.fake.drafts["r-777"] = _draft(html_alt="<p>Pay to account A</p>")
    await env.call("mail_send_draft", draft_id="r-777")
    # Same message id, same text part: only the HTML differs.
    env.fake.drafts["r-777"] = _draft(html_alt='<p>Pay to account A<span hidden>B</span></p>')
    answer = await env.confirm(env.cards[0])
    assert answer["outcome"]["code"] == "draft_changed" and env.fake.posts == []


async def test_a_draft_that_changes_while_it_is_read_is_refused(env: Env) -> None:
    env.fake.drafts["r-777"] = _draft()

    def newer(request: httpx.Request) -> httpx.Response | None:
        if request.url.params.get("format") == "raw":
            env.fake.drafts["r-777"] = _draft(message_id="19d9")
        return None

    env.fake.hook = newer
    answer = await env.call("mail_send_draft", draft_id="r-777")
    assert answer["error"]["rule"] == "the draft changed while it was read; try again"
    assert await env.rows() == []


async def test_html_is_converted_up_to_a_cap_in_a_worker_thread(env: Env, monkeypatch) -> None:
    import threading

    monkeypatch.setattr(gm, "HTML_MAX_CHARS", 40)
    threads: list[int] = []
    real = gm.body_text

    def spy(payload: dict[str, Any]) -> str:
        threads.append(threading.get_ident())
        return real(payload)

    monkeypatch.setattr(gm, "body_text", spy)
    env.fake.messages["18d1"] = message("18d1", html_body="<p>" + "word " * 50 + "</p>")
    answer = await env.call("mail_read", message_id="18d1")
    assert answer["body"].endswith(
        "\n\n[The rest of this formatted message was not converted to text.]")
    assert answer["body"].count("word") < 10
    assert threads and threading.get_ident() not in threads


@pytest.mark.parametrize(("address", "code"), [
    ("bob@example.com.", "invalid_argument"),            # trailing dot
    ('"bob"@example.com', "invalid_argument"),           # quoted local part
    ("Bob <bob@example.com>", "invalid_argument"),       # display name
    ("bob@example.com <eve@evil.example>", "invalid_argument"),
    ("bob@example.com (eve@evil.example)", "invalid_argument"),  # comment
    ("eve@evil.example@example.com", "invalid_argument"),        # several @
    ("bob@exämple.com", "invalid_argument"),             # IDN
    ("bob@xn--exmple-cua.com", "recipient_not_allowed"),  # punycode: another domain
    ("bob@sub.example.com", "recipient_not_allowed"),     # a subdomain is another domain
    ("bob@example.com\u200b", "invalid_argument"),        # zero width
    ("bob@EXAMPLE.com", None)])                           # case: allowed
async def test_hostile_address_forms(env: Env, address: str, code: str | None) -> None:
    ctx = env.ctx({**env.config, "recipient_domains": ["example.com"]})
    tools = (await ctypes.TYPES["gmail"].build_toolset(ctx)).tools
    try:
        answer = await tools["mail_send"].function(to=[address], subject="s", body="b")
    finally:
        for closer in ctx.closers:
            await closer()
    if code is None:
        assert answer["status"] == "awaiting_confirmation"
    else:
        assert answer["error"]["code"] == code
        assert await env.rows() == []


async def test_execute_checks_allow_send_itself(env: Env) -> None:
    await env.call("mail_send", to=[CAROL], subject="s", body="b")
    args = json.loads((await env.rows())[0].args_json)["args"]
    env.fake.requests.clear()
    off = env.exec_ctx({**env.config, "allow_send": False})
    assert await ctypes.TYPES["gmail"].execute("mail_send", args, off) == {
        "outcome": "not_allowed"}
    assert env.fake.requests == []


async def test_an_unreadable_account_label_is_harmless(env: Env, monkeypatch) -> None:
    def broken() -> Any:
        raise RuntimeError("database down")

    import agents.db

    monkeypatch.setattr(agents.db, "SessionLocal", broken)
    # The one shared lookup (graph_http), not a copy of it.
    assert gm.account_label is gr.account_label
    assert await gm.account_label(env.key, ALICE) == ""
    assert await gm.account_label(None, ALICE) == ""


async def test_a_failed_read_of_a_reply_draft_is_not_may_have_been_saved(env: Env) -> None:
    env.fake.messages["18d2"] = message("18d2")
    env.fake.hook = lambda r: httpx.Response(503) if r.method == "GET" else None
    answer = await env.call("mail_create_reply_draft", message_id="18d2", body="Thanks")
    assert answer["error"]["code"] == "provider_error" and env.fake.posts == []
    env.fake.hook = lambda r: httpx.Response(503) if r.method == "POST" else None
    written = await env.call("mail_create_reply_draft", message_id="18d2", body="Thanks")
    assert written["error"]["code"] == "outcome_unknown"


@pytest.mark.parametrize("name", ["To", "cc", "BCC"])
async def test_a_draft_with_a_recipient_header_twice_is_refused(env: Env, name: str) -> None:
    # A header map keeps only the last of two: the card would miss the first
    # while Gmail may send to both.
    draft = _draft("r-782", cc="dan@example.org", bcc="erin@example.org")
    draft["message"]["payload"]["headers"].append(
        {"name": name, "value": "eve@evil.example"})
    env.fake.drafts["r-782"] = draft
    answer = await env.call("mail_send_draft", draft_id="r-782")
    assert answer["error"] == {"code": "invalid_argument", "argument": "draft_id",
                               "rule": DRAFT_RULE,
                               "message": mc.ERROR_MESSAGES["invalid_argument"]}
    assert await env.rows() == [] and env.cards == []


@pytest.mark.parametrize(("name", "reply_all"), [
    ("From", False), ("reply-to", False), ("TO", True), ("Cc", True)])
async def test_a_reply_to_a_message_with_a_recipient_header_twice_is_refused(
        env: Env, name: str, reply_all: bool) -> None:
    original = message("18d3", cc="dan@example.org", reply_to="carol@example.org")
    original["payload"]["headers"].append({"name": name, "value": "eve@evil.example"})
    env.fake.messages["18d3"] = original
    for tool in ("mail_send_reply", "mail_create_reply_draft"):
        answer = await env.call(tool, message_id="18d3", body="Thanks", reply_all=reply_all)
        assert answer["error"]["rule"] == "a recipient of this message has no usable address"
    assert await env.rows() == [] and env.fake.posts == []
