"""The connector type registry.

One :class:`ConnectorType` per type of the catalogue (2.66.0: ``mcp``,
``outlook_mail``, ``outlook_calendar``, ``gmail``, ``agent_tools``). A type
knows how to read its configuration (``check_config``, through
``agents.connectors.config``), what a sign-in asks for (``scopes``) and under
which key its token is kept (``sign_in_key``), what kind of identity it uses
(``kind``), which of its tools wait for the user's confirmation card
(``actions``), and, filled by the later tasks of the plan, how to build its
toolset for a turn (``build_toolset``), the card of an action (``card``) and
how a confirmed action is sent (``execute``).

**The sign-in key.** One sign-in per OAuth client: ``connector:microsoft:``
plus the first 16 hex digits of SHA-256 over ``<tenant>|<client id>`` (both
lower-cased: a GUID's case names the same tenant and client), and
``connector:google:`` over the client id, so mail and calendar on one app
registration share one token row and one "Connected as". An ``mcp`` entry on
``oauth2`` keys by its normalized URL, as an admin agent's server does
(``agents.oauth2.normalize_mcp_url``), so DCR works unchanged and one sign-in
also serves an admin agent on the same URL. No other entry has a sign-in.

Standard library only at import; ``agents.oauth2`` (which loads the model
layer) is imported inside ``mcp``'s ``sign_in_key``.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from agents.connectors import activity as ca
from agents.connectors import calendar_contract, mail_contract
from agents.connectors import config as cc

KINDS = ("personal", "single_sign_on", "shared", "agent_tools")

MICROSOFT_BASE_SCOPES = ("offline_access", "openid", "profile", "User.Read")
GMAIL_SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
)
MAIL_SEND_ACTIONS = ("mail_send", "mail_send_reply", "mail_send_draft")
CALENDAR_WRITE_ACTIONS = (
    "calendar_create_event", "calendar_update_event", "calendar_cancel_event",
)
# A generic MCP tool not in ``direct_tools``: one action, the tool's name
# goes into the stored arguments (card title "Run <tool>").
MCP_RUN_ACTION = "run_tool"
# Every action a confirmation card can carry: the closed list the web chat
# chooses its button label from. Each type declares its part in
# ``card_actions``; ``actions(config)`` is always a subset of it.
CARD_ACTIONS = (*MAIL_SEND_ACTIONS, *CALENDAR_WRITE_ACTIONS, MCP_RUN_ACTION)

_LATER = "filled by a later task of the connector library plan"


@dataclass(frozen=True)
class FieldSpec:
    """One field of a type's configuration or secret, as ``GET
    /admin/api/connectors/types`` lists it for the admin UIs."""

    key: str
    kind: str  # text | guid | bool | int | domains | names | url | select | object
    required: bool = False
    secret: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "kind": self.kind, "required": self.required,
                "secret": self.secret}


@runtime_checkable
class ConnectorType(Protocol):
    """What every registered type provides."""

    name: str
    label: str
    card_actions: tuple[str, ...]

    def check_config(self, config: Any) -> dict[str, Any]: ...
    def check_secret(self, config: dict[str, Any], secret: Any) -> dict[str, Any] | None: ...
    def needs_secret(self, config: dict[str, Any]) -> bool: ...
    def scopes(self, config: dict[str, Any]) -> tuple[str, ...]: ...
    def sign_in_key(self, config: dict[str, Any]) -> str | None: ...
    def kind(self, config: dict[str, Any]) -> str: ...
    def actions(self, config: dict[str, Any]) -> tuple[str, ...]: ...
    def build_toolset(self, context: Any) -> Any: ...
    def card(self, action: str, args: dict[str, Any]) -> dict[str, Any]: ...
    def recheck(self, action: str, args: dict[str, Any],
                config: dict[str, Any]) -> str | None: ...
    async def execute(self, action: str, args: dict[str, Any], context: Any) -> dict[str, Any]: ...
    def describe(self) -> dict[str, Any]: ...


class BaseType:
    """The shared part of every type; ``build_toolset``, ``card`` and
    ``execute`` raise until the type's task fills them."""

    name = ""
    label = ""
    fields: tuple[FieldSpec, ...] = ()
    kind_by_auth: dict[str, str] = {}
    # The actions this type can ever ask to confirm (a closed list, part of
    # ``CARD_ACTIONS``); what one entry may do is ``actions(config)``.
    card_actions: tuple[str, ...] = ()
    # The tools whose returns hold the user's content (mail, calendar
    # entries): their fixed preview lines and what the stored history keeps
    # (``agents.connectors.activity``); registered for the previews at import.
    activity: tuple[ca.ToolActivity, ...] = ()

    def check_config(self, config: Any) -> dict[str, Any]:
        return cc.check_config(self.name, config)

    def check_secret(self, config: dict[str, Any], secret: Any) -> dict[str, Any] | None:
        return cc.check_secret(self.name, config, secret)

    def needs_secret(self, config: dict[str, Any]) -> bool:
        return cc.needs_secret(self.name, config)

    def scopes(self, config: dict[str, Any]) -> tuple[str, ...]:
        return ()

    def sign_in_key(self, config: dict[str, Any]) -> str | None:
        return None

    def kind(self, config: dict[str, Any]) -> str:
        return "personal"

    def actions(self, config: dict[str, Any]) -> tuple[str, ...]:
        return ()

    def build_toolset(self, context: Any) -> Any:
        """The entry's toolset for one web chat turn, its tool names WITHOUT
        the slug (the turn prefixes them): a pydantic-ai toolset, or an
        awaitable of one. ``context`` is ``agents.connectors.turn.TurnContext``
        (the entry, its configuration, the user, ``propose`` for the sending
        tools, ``secret()`` and ``on_close`` for the clients it opens).
        ``NotImplementedError`` means the type has no tools yet: the entry is
        left out of the turn."""
        raise NotImplementedError(_LATER)

    def card(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError(_LATER)

    def recheck(self, action: str, args: dict[str, Any],
                config: dict[str, Any]) -> str | None:
        """Whether the stored arguments of ``action`` still fit the entry's
        configuration ``config`` (a narrowed ``recipient_domains``, ...): an
        outcome code of ``agents.connectors.confirmations`` that refuses, or
        None. Called by ``confirmations.propose`` and again at the decision
        on the configuration as it is then; no I/O."""
        return None

    async def execute(self, action: str, args: dict[str, Any], context: Any) -> dict[str, Any]:
        raise NotImplementedError(_LATER)

    def describe(self) -> dict[str, Any]:
        """The item of ``GET /admin/api/connectors/types``: the fields and the
        scopes a sign-in asks for at the least (``allow_send`` adds
        ``Mail.Send``, ``allow_write`` turns ``Calendars.Read`` into
        ``Calendars.ReadWrite``)."""
        return {
            "type": self.name,
            "label": self.label,
            "kind_by_auth": dict(self.kind_by_auth),
            "fields": [f.as_dict() for f in self.fields],
            "scopes": list(self.scopes({})),
        }


def _short_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


_SECRET_FIELD = FieldSpec("client_secret", "text", required=True, secret=True)


class _MicrosoftType(BaseType):
    kind_by_auth = {"oauth2": "personal"}

    def sign_in_key(self, config: dict[str, Any]) -> str | None:
        tenant = str(config.get("tenant") or "").lower()
        client_id = str(config.get("client_id") or "").lower()
        return f"connector:microsoft:{_short_digest(f'{tenant}|{client_id}')}"


class OutlookMailType(_MicrosoftType):
    name = "outlook_mail"
    label = "Outlook mail"
    card_actions = MAIL_SEND_ACTIONS
    fields = (
        FieldSpec("tenant", "text", required=True),
        FieldSpec("client_id", "guid", required=True),
        FieldSpec("allow_send", "bool"),
        FieldSpec("recipient_domains", "domains"),
        _SECRET_FIELD,
    )

    def scopes(self, config: dict[str, Any]) -> tuple[str, ...]:
        base = (*MICROSOFT_BASE_SCOPES, "Mail.ReadWrite")
        return (*base, "Mail.Send") if config.get("allow_send") is True else base

    def actions(self, config: dict[str, Any]) -> tuple[str, ...]:
        return MAIL_SEND_ACTIONS if config.get("allow_send") is True else ()

    # The mail contract (agents/connectors/mail_contract.py, shared with gmail);
    # the Graph side (agents/connectors/graph_mail.py) is loaded when used.
    activity = mail_contract.ACTIVITY

    def card(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        return mail_contract.card(action, args)

    def recheck(self, action: str, args: dict[str, Any],
                config: dict[str, Any]) -> str | None:
        return mail_contract.recheck(action, args, config)

    def build_toolset(self, context: Any) -> Any:
        from agents.connectors import graph_mail

        return graph_mail.build_toolset(context)

    async def execute(self, action: str, args: dict[str, Any], context: Any) -> dict[str, Any]:
        from agents.connectors import graph_mail

        return await graph_mail.execute(action, args, context)


class OutlookCalendarType(_MicrosoftType):
    name = "outlook_calendar"
    label = "Outlook calendar"
    card_actions = CALENDAR_WRITE_ACTIONS
    fields = (
        FieldSpec("tenant", "text", required=True),
        FieldSpec("client_id", "guid", required=True),
        FieldSpec("allow_write", "bool"),
        FieldSpec("attendee_domains", "domains"),
        FieldSpec("max_window_days", "int"),
        _SECRET_FIELD,
    )

    def scopes(self, config: dict[str, Any]) -> tuple[str, ...]:
        # Least privilege, as outlook_mail's Mail.Send: Calendars.ReadWrite only
        # while allow_write is true, else Calendars.Read (list, get with the
        # body). Calendars.Read.Shared always: findMeetingTimes reads the
        # attendees' free/busy.
        own = "Calendars.ReadWrite" if config.get("allow_write") is True else "Calendars.Read"
        return (*MICROSOFT_BASE_SCOPES, own, "Calendars.Read.Shared")

    def actions(self, config: dict[str, Any]) -> tuple[str, ...]:
        return CALENDAR_WRITE_ACTIONS if config.get("allow_write") is True else ()

    # The calendar contract (agents/connectors/calendar_contract.py); the
    # Graph side (agents/connectors/graph_calendar.py) is loaded when used.
    activity = calendar_contract.ACTIVITY

    def card(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        return calendar_contract.card(action, args)

    def recheck(self, action: str, args: dict[str, Any],
                config: dict[str, Any]) -> str | None:
        return calendar_contract.recheck(action, args, config)

    def build_toolset(self, context: Any) -> Any:
        from agents.connectors import graph_calendar

        return graph_calendar.build_toolset(context)

    async def execute(self, action: str, args: dict[str, Any], context: Any) -> dict[str, Any]:
        from agents.connectors import graph_calendar

        return await graph_calendar.execute(action, args, context)


class GmailType(BaseType):
    name = "gmail"
    label = "Gmail"
    card_actions = MAIL_SEND_ACTIONS
    kind_by_auth = {"oauth2": "personal"}
    fields = (
        FieldSpec("client_id", "text", required=True),
        FieldSpec("allow_send", "bool"),
        FieldSpec("recipient_domains", "domains"),
        _SECRET_FIELD,
    )

    def scopes(self, config: dict[str, Any]) -> tuple[str, ...]:
        # gmail.compose also allows sending: sending is limited by the send
        # tools not being registered without allow_send.
        return GMAIL_SCOPES

    def sign_in_key(self, config: dict[str, Any]) -> str | None:
        return f"connector:google:{_short_digest(str(config.get('client_id') or ''))}"

    def actions(self, config: dict[str, Any]) -> tuple[str, ...]:
        return MAIL_SEND_ACTIONS if config.get("allow_send") is True else ()

    # The mail contract, shared with outlook_mail; the Gmail side
    # (agents/connectors/gmail_mail.py) is loaded when used.
    activity = mail_contract.ACTIVITY

    def card(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        return mail_contract.card(action, args)

    def recheck(self, action: str, args: dict[str, Any],
                config: dict[str, Any]) -> str | None:
        return mail_contract.recheck(action, args, config)

    def build_toolset(self, context: Any) -> Any:
        from agents.connectors import gmail_mail

        return gmail_mail.build_toolset(context)

    async def execute(self, action: str, args: dict[str, Any], context: Any) -> dict[str, Any]:
        from agents.connectors import gmail_mail

        return await gmail_mail.execute(action, args, context,
                                        sign_in_key=str(self.sign_in_key(context.config)))


class McpType(BaseType):
    name = "mcp"
    label = "MCP server"
    card_actions = (MCP_RUN_ACTION,)
    kind_by_auth = {
        "jwt": "single_sign_on",
        "oauth2": "personal",
        "destination": "shared",
        "destination+user_context": "single_sign_on",
    }
    fields = (
        FieldSpec("url", "url", required=True),
        FieldSpec("auth_mode", "select", required=True),
        FieldSpec("oauth", "object"),
        FieldSpec("destination", "text"),
        FieldSpec("user_context", "bool"),
        FieldSpec("direct_tools", "names"),
        FieldSpec("hidden_tools", "names"),
        FieldSpec("client_secret", "text", secret=True),
    )

    def scopes(self, config: dict[str, Any]) -> tuple[str, ...]:
        oauth = config.get("oauth")
        if config.get("auth_mode") != "oauth2" or not isinstance(oauth, dict):
            return ()
        return tuple(str(oauth.get("scope") or "").split())

    def sign_in_key(self, config: dict[str, Any]) -> str | None:
        if config.get("auth_mode") != "oauth2":
            return None
        from agents.oauth2 import normalize_mcp_url

        return normalize_mcp_url(str(config.get("url") or ""))

    def kind(self, config: dict[str, Any]) -> str:
        mode = config.get("auth_mode")
        if mode == "oauth2":
            return "personal"
        if mode == "destination" and config.get("user_context") is not True:
            return "shared"
        return "single_sign_on"

    def actions(self, config: dict[str, Any]) -> tuple[str, ...]:
        return (MCP_RUN_ACTION,)

    # Toolset, card, re-check and executor: agents.connectors.mcp_type
    # (imported here, at the call: it loads the model layer).
    def build_toolset(self, context: Any) -> Any:
        from agents.connectors import mcp_type

        return mcp_type.build_toolset(context)

    def card(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        from agents.connectors import mcp_type

        return mcp_type.card(action, args)

    def recheck(self, action: str, args: dict[str, Any],
                config: dict[str, Any]) -> str | None:
        from agents.connectors import mcp_type

        return mcp_type.recheck(action, args, config)

    async def execute(self, action: str, args: dict[str, Any], context: Any) -> dict[str, Any]:
        from agents.connectors import mcp_type

        return await mcp_type.execute(action, args, context)


class AgentToolsType(BaseType):
    name = "agent_tools"
    label = "Tools of an admin agent"
    kind_by_auth = {"agent": "agent_tools"}
    fields = (FieldSpec("agent", "select", required=True),)

    def kind(self, config: dict[str, Any]) -> str:
        return "agent_tools"


TYPES: dict[str, BaseType] = {
    kind.name: kind
    for kind in (McpType(), OutlookMailType(), OutlookCalendarType(), GmailType(),
                 AgentToolsType())
}


for _kind in TYPES.values():
    ca.register(*_kind.activity)


def get_type(name: Any) -> BaseType:
    """The registered type ``name``; any other value is the ``type`` refusal."""
    cc.check_type(name)
    return TYPES[name]
