"""``JOULE_ALLOW_HANA``: a landscape's opt-out of the rule that keeps a
``builtin:hana`` agent away from SAP Joule. Off by default and for every
value but exactly ``true``; it opens that one rule in the gate, storage and
the registry build, and nothing else.
"""
from __future__ import annotations

import logging

import pytest
from pydantic import ValidationError

from agents.db import (
    BITBUCKET_APPROVER_JOULE_MESSAGE,
    HANA_CHAT_MESSAGE,
    HANA_INVOKE_MESSAGE,
    HANA_JOULE_MESSAGE,
    HANA_SHARE_MESSAGE,
    SessionLocal,
    get_agent_by_name,
)
from tests import test_joule_reach as reach
from tests import test_joule_registry as registry
from tests.test_joule_reach import db  # noqa: F401  (fixture)

ENV = "JOULE_ALLOW_HANA"


def _payload(server, **patch):
    from agents.admin import AgentPayload

    return AgentPayload(**reach._body(server, **patch))


@pytest.mark.parametrize("value", [None, "", "false", "1", "True", "yes", " true"])
async def test_any_other_value_keeps_the_rule(db, monkeypatch, value):  # noqa: F811
    if value is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, value)
    with pytest.raises(ValidationError, match="builtin:hana entry"):
        _payload(reach.HANA_READING, expose_joule=True)
    with pytest.raises(ValueError) as exc:
        await reach._write("sw-off", reach.HANA_READING, expose_joule=True,
                           api_slug="joule-sw-off")
    assert str(exc.value) == HANA_JOULE_MESSAGE


@pytest.mark.parametrize("server", [reach.HANA_READING, reach.HANA_SELECTING])
async def test_the_switch_opens_gate_and_storage(db, monkeypatch, server):  # noqa: F811
    monkeypatch.setenv(ENV, "true")
    assert _payload(server, expose_joule=True).expose_joule is True
    await reach._write("sw-on", server, expose_joule=True, api_slug="joule-sw-on")
    async with SessionLocal() as s:
        row = await get_agent_by_name(s, reach.PREFIX + "sw-on")
    assert row is not None and row.expose_joule == 1


async def test_the_switch_leaves_every_other_rule(db, monkeypatch):  # noqa: F811
    monkeypatch.setenv(ENV, "true")
    for patch, message in (
        ({"expose_invoke": True}, HANA_INVOKE_MESSAGE),
        ({"share_tools": True}, HANA_SHARE_MESSAGE),
    ):
        with pytest.raises(ValueError) as exc:
            await reach._write("sw-other", reach.HANA_READING, expose_joule=True,
                               api_slug="joule-sw-other", **patch)
        assert str(exc.value) == message
    with pytest.raises(ValidationError) as refused:
        _payload(reach.HANA_READING, expose_joule=True, expose_chat=True, tier="basic")
    assert HANA_CHAT_MESSAGE in str(refused.value)
    with pytest.raises(ValueError) as exc:
        await reach._write("sw-bb", reach.APPROVING, expose_joule=True,
                           api_slug="joule-sw-bb")
    assert str(exc.value) == BITBUCKET_APPROVER_JOULE_MESSAGE


@pytest.mark.usefixtures("real_agents_and_mcp")
async def test_the_build_offers_hana_and_still_not_an_approver(monkeypatch, caplog):
    monkeypatch.setenv(ENV, "true")
    caplog.set_level(logging.INFO)
    build = await registry._build(
        [registry._agent("reviewer",
                         registry._entry("builtin:bitbucket", registry.APPROVING),
                         registry.NOTES, expose_chat=False, api_slug="reviewer"),
         registry._agent("dba", registry._entry("builtin:hana", registry.HANA),
                         registry.NOTES, expose_chat=False, api_slug="dba",
                         expose_joule=True)],
        raw={"reviewer": {"expose_joule": 1}})
    assert build.joule_agents == {"dba": "dba"}
    said = registry._warnings(caplog)
    assert f"Agent 'reviewer' {registry.REACH_RULE}" in said
    assert f"Agent 'dba' {registry.REACH_RULE}" not in said
    assert f"Agent 'dba' has a builtin:hana entry and is offered to SAP Joule ({ENV})" in said
    for value in (registry.HANA_DEST, "sysx"):
        assert value not in said
