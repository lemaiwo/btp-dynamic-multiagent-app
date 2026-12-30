"""Admin API for dynamic agent configuration.

Endpoints (all require `<xsappname>.admin` XSUAA scope):

    GET    /admin                          — 307 redirect to /admin/
    GET    /admin/                         — fixed hint page (behind the
                                             approuter, /admin/ is the SAPUI5
                                             admin from the HTML5 repository)
    GET    /admin/api/agents               — list agents
    POST   /admin/api/agents               — create or upsert an agent
    GET    /admin/api/agents/{id}          — fetch one agent
    PUT    /admin/api/agents/{id}          — update an agent
    DELETE /admin/api/agents/{id}          — delete an agent
    GET    /admin/api/skills               — list skills
    POST   /admin/api/skills               — create or upsert a skill
    GET    /admin/api/skills/{id}          — fetch one skill
    PUT    /admin/api/skills/{id}          — update a skill
    DELETE /admin/api/skills/{id}          — delete a skill (detaches it)
    GET    /admin/api/orchestrator         — fetch orchestrator instructions
    PUT    /admin/api/orchestrator         — update orchestrator instructions
    POST   /admin/api/reload               — rebuild the orchestrator in-memory
    POST   /admin/api/restart              — reload + trigger CF app restart
    GET    /admin/api/export               — dump full config as JSON
    GET    /admin/api/config               — public base URL for OAuth links
    POST   /admin/api/import               — bulk upsert from JSON
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import SplitResult, urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    PrivateAttr,
    StrictBool,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

from agents import git_config
from agents.ariba_filter import pins_of as ariba_pins_of
from agents.ariba_tools import BUILTIN_ARIBA_URL
from agents.auth import current_base_url, current_principal, require_admin
from agents.bitbucket_config import BUILTIN_BITBUCKET_URL
from agents.bitbucket_config import check_entry as check_bitbucket_entry
from agents.bitbucket_config import clean_entry as clean_bitbucket_entry
from agents.builtins import BUILTIN_URLS, is_builtin_url
from agents.confluence_tools import BUILTIN_CONFLUENCE_URL, normalize_spaces
from agents.connectors.agent_links import (
    connectors_naming,
    naming_refusal,
    offered_as_map,
    rename_agent_in_connectors,
)
from agents.connectors.bundle import export_connectors, import_connectors, offer_old_sharers
from agents.connectors.store import check_connector_reach
from agents.db import (
    ARIBA_MODE_MESSAGE,
    ARIBA_SINGLE_ENTRY_MESSAGE,
    AUTH_MODE_APP_ONLY,
    AUTH_MODE_DESTINATION,
    AUTH_MODE_JWT,
    AUTH_MODE_NONE,
    AUTH_MODE_OAUTH2,
    AUTH_MODE_SESSION,
    BITBUCKET_APPROVER_CHAT_MESSAGE,
    BITBUCKET_APPROVER_INVOKE_MESSAGE,
    BITBUCKET_APPROVER_JOULE_MESSAGE,
    BITBUCKET_SINGLE_ENTRY_MESSAGE,
    BUILTIN_PUBLIC_KEYS,
    GIT_SINGLE_ENTRY_MESSAGE,
    HANA_CHAT_MESSAGE,
    HANA_INVOKE_MESSAGE,
    HANA_JOULE_MESSAGE,
    INA_ENTRY_KEYS,
    INA_SINGLE_ENTRY_MESSAGE,
    KEEP,
    MAX_ODATA_ENTRY_SERVICES,
    OAUTH_CONFIG_MODES,
    ODATA_ENTRY_KEYS,
    ODATA_SINGLE_ENTRY_MESSAGE,
    RECONCILE_KEYS,
    RECONCILE_MODE_MESSAGE,
    VALID_AUTH_MODES,
    WORKFLOW_RUN_TIMEOUT_MAX,
    SessionLocal,
    agent_referrers,
    agent_where_used,
    begin_exclusive_write,
    bitbucket_approves,
    check_bitbucket_approver_reach,
    check_delegation_name_collision,
    check_hana_reach,
    check_ina_queries,
    check_odata_services,
    create_ina_query,
    create_odata_service,
    delete_agent,
    delete_ina_query,
    delete_odata_service,
    delete_skill,
    delete_workflow,
    describe_referrers,
    get_active_model_name,
    get_agent,
    get_agent_by_slug,
    get_orchestrator_instructions,
    get_skill,
    get_skill_by_name,
    get_workflow,
    get_workflow_by_name,
    get_workflow_parts,
    get_workflow_run,
    has_hana_entry,
    ina_entries,
    ina_query_referrers,
    list_agents,
    list_ina_queries,
    list_item_runs,
    list_odata_services,
    list_skills,
    list_step_runs,
    list_workflow_approvals,
    list_workflow_runs,
    list_workflows,
    normalize_skills_json,
    odata_entries,
    odata_service_columns,
    odata_service_referrers,
    odata_service_unchanged,
    prepare_servers,
    prepared_server_list,
    rename_agent_references,
    rename_skill_references,
    set_active_model_name,
    set_orchestrator_instructions,
    update_odata_service,
    upsert_agent,
    upsert_ina_query,
    upsert_skill,
    upsert_workflow,
    validate_api_slug,
    validate_odata_service,
    workflow_runs_usage,
)

# --- deep agents ---
from agents.deep import DeepConfig, dump_deep_config
from agents.git_config import BUILTIN_GIT_URL
from agents.git_config import check_entry as check_git_entry
from agents.git_config import clean_entry as clean_git_entry
from agents.hana import BUILTIN_HANA_URL
from agents.hana.config import HANA_SINGLE_ENTRY_MESSAGE
from agents.hana.config import check_entry as check_hana_entry
from agents.hana.config import joule_allowed as hana_joule_allowed
from agents.hana.config import pins_of as hana_pins_of
from agents.ina import BUILTIN_INA_URL
from agents.ina.models import QUERY_NAME_RE, check_query_names, validate_ina_query
from agents.invoke_config import check_result_schema, clean_limits
from agents.jira_tools import BUILTIN_JIRA_URL
from agents.mail_render import MailTheme
from agents.model_prices import costs_for
from agents.model_prices import load as load_prices
from agents.odata import BUILTIN_ODATA_URL
from agents.odata.models import MAX_DEFINITION_BYTES, SERVICE_NAME_RE
from agents.outlook_tools import BUILTIN_OUTLOOK_URL
from agents.reconcile import BUILTIN_RECONCILE_URL
from agents.reconcile.config import check_reconcile_entries, validate_reconcile_block
from agents.registry import registry
from agents.sapnotedetail_tools import BUILTIN_SAPNOTEDETAIL_URL
from agents.shared import available_models, default_model_name
from agents.sharepoint_tools import BUILTIN_SHAREPOINT_URL
from agents.sharepoint_views import (
    check_entry,
    clean_views,
    documents_folder_of,
    register_config,
    register_stored,
    upload_config,
)
from agents.slack_tools import BUILTIN_SLACK_URL
from agents.smtp_tools import BUILTIN_SMTP_URL, is_address
from agents.teams_tools import BUILTIN_TEAMS_URL
from agents.validation_errors import validation_item
from agents.workflow_runner import RunRefused as WorkflowRunRefused
from agents.workflow_runner import start_workflow_run

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# URL rules
# ---------------------------------------------------------------------------
_BTP_HOST_SUFFIX = "hana.ondemand.com"


def _split_endpoint_url(
    value: str, *, field: str = "url", allow_http: bool = False
) -> SplitResult:
    """Parse a configured endpoint and reject the shapes that fool a host check.

    Everything here is decided by ``urlsplit``, the same parser httpx uses to
    pick the host it connects to, so what is checked is what is dialled.
    Userinfo (``allowed.host@evil.com``), a fragment (``evil.com#.allowed``)
    and an empty host are refused outright: none has a legitimate use in a
    server URL, and each one made a suffix check pass for the wrong host.
    """
    v = (value or "").strip()
    try:
        parts = urlsplit(v)
    except ValueError as e:
        # Not the parser's text: it quotes the host it choked on.
        raise ValueError(f"{field}: invalid URL") from e
    schemes = ("https", "http") if allow_http else ("https",)
    if parts.scheme not in schemes:
        if allow_http:
            raise ValueError(f"{field} must be http:// or https://")
        raise ValueError(f"{field} must use https://")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ValueError(f"{field} must not carry credentials (user@host)")
    if "#" in v:
        raise ValueError(f"{field} must not carry a #fragment")
    if not parts.hostname:
        raise ValueError(f"{field} must name a host")
    try:
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError as e:
        raise ValueError(f"{field}: invalid port") from e
    return parts


def _host_matches(hostname: str, pattern: str) -> bool:
    """Exact hostname match, or a DNS-label suffix match for ``.suffix``."""
    hostname = hostname.lower()
    pattern = pattern.lower()
    if pattern.startswith("."):
        suffix = pattern.lstrip(".")
        return hostname == suffix or hostname.endswith("." + suffix)
    return hostname == pattern


def _effective_port(parts: SplitResult) -> int | None:
    if parts.port is not None:
        return parts.port
    return {"https": 443, "http": 80}.get(parts.scheme)


def _allowlist_permits(parts: SplitResult, allowlist: str) -> bool:
    """Whether MCP_URL_ALLOWLIST admits this URL.

    Each comma-separated entry is a URL (``https://host[:port][/path]``) or a
    bare host; a host starting with a dot admits its subdomains. Scheme,
    hostname and port must match exactly, and the entry's path must be a
    prefix of the URL's path on a segment boundary -- ``/mcp`` admits
    ``/mcp/v1`` but not ``/mcp-evil``, and ``allowed.example`` never admits
    ``allowed.example.evil.com``.
    """
    for raw in allowlist.split(","):
        entry = raw.strip().rstrip("/")
        if not entry:
            continue
        if "://" not in entry:
            entry = "https://" + entry
        try:
            ep = urlsplit(entry)
            ep.port  # noqa: B018
        except ValueError:
            continue
        if ep.scheme != parts.scheme or not ep.hostname:
            continue
        if not _host_matches(parts.hostname or "", ep.hostname):
            continue
        if _effective_port(ep) != _effective_port(parts):
            continue
        entry_path = ep.path.rstrip("/")
        url_path = parts.path.rstrip("/")
        if entry_path and not (
            url_path == entry_path or url_path.startswith(entry_path + "/")
        ):
            continue
        return True
    return False


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
class OAuthClientPayload(BaseModel):
    """OAuth2 client config for an ``auth_mode="oauth2"`` server.

    Two shapes:
    - ``dcr=True`` — auto-discover the authorization server and register a
      client dynamically; no manual credentials required.
    - manual — provide either ``uaa_url`` (XSUAA — authorize/token endpoints
      derived) or explicit ``authorize_url`` + ``token_url``, plus
      ``client_id`` / ``client_secret``. ``client_secret`` may be left blank
      on edit to keep the stored value.
    """

    dcr: bool = False
    client_id: str = Field(default="", max_length=512)
    client_secret: str = Field(default="", max_length=2048)
    uaa_url: str = Field(default="", max_length=512)
    authorize_url: str = Field(default="", max_length=512)
    token_url: str = Field(default="", max_length=512)
    scope: str = Field(default="", max_length=512)
    # Read-only flag echoed back by the API; ignored on input.
    has_client_secret: bool = False
    # client_credentials only. `mailbox` names the target, since an app-only
    # token identifies no user. `allow_send` is a capability switch kept
    # separate from the token's permissions on purpose -- see
    # agents/outlook_tools.py on why sending is opt-in.
    mailbox: str = Field(default="", max_length=320)
    allow_send: bool = False
    # How far back a mail listing may reach: "90m", "5h", "2d", "1w", or a bare
    # number of hours. A ceiling, not a default the agent can widen.
    lookback: str = Field(default="", max_length=16)
    # destination only. `destination` names the BTP destination holding the
    # target's URL and credential -- there is nothing else to store, which is
    # the point of this mode. `allow_comment` is a capability switch kept
    # separate from what that credential permits, for the same reason
    # `allow_send` is: a credential that can write must not thereby hand every
    # agent the ability to write.
    destination: str = Field(default="", max_length=256)
    project: str = Field(default="", max_length=64)
    # Multi-value, comma-separated. Wider than `project` because several
    # statuses ("Open, In Progress, In Analysis") do not fit in 64.
    status: str = Field(default="", max_length=256)
    allow_comment: bool = False
    # The REST prefix under the destination's URL. Blank means Jira's own
    # `/rest/api/2`; a proxy that already contributes part of that path needs
    # the remainder here instead. See agents/jira_tools.normalize_api_base.
    api_base: str = Field(default="", max_length=64)
    # Multi-value, comma-separated, and ANDed -- "carries all of these
    # labels", not "any of them". See agents/jira_tools.build_jql for why
    # this is the opposite of how `status` combines.
    labels: str = Field(default="", max_length=256)
    # builtin:confluence only. Comma-separated space keys the toolset may read;
    # blank means every space the destination's credential can see (a WARNING
    # at build). Pinned here, never a tool argument: the CQL carries it.
    spaces: str = Field(default="", max_length=256)
    # builtin:sapnotes only. The CVSS floor; 9.0 is what SAP calls HotNews.
    # A string, not a float, because every other field here is one and the
    # storage cleaner stringifies anyway.
    min_score: str = Field(default="", max_length=8)
    # builtin:outlook only. Multi-value, comma-separated: the fixed audience
    # for mail the agent originates. Deliberately not a tool argument -- see
    # OutlookClient.recipients.
    recipients: str = Field(default="", max_length=512)
    # builtin:teams only. `team` is the one team's id the toolset may touch;
    # `channels` (comma-separated names or ids) narrows it further. Both are
    # pinned here rather than tool arguments -- see agents/teams_tools.py.
    team: str = Field(default="", max_length=128)
    channels: str = Field(default="", max_length=512)
    # destination only. On, the destination is resolved with the signed-in
    # user's JWT (X-user-token) and the tools act as that user; off, the
    # destination's own app-level credential is used. See
    # agents/destination_auth.py.
    user_context: bool = False
    # builtin:smtp only. The sender address, overriding the MAIL destination's
    # mail.smtp.from. `from` on the wire and in storage; a Python keyword, so
    # the attribute is named `sender`.
    sender: str = Field(default="", max_length=320, alias="from")
    # builtin:smtp and builtin:outlook only. The look of originated mail:
    # colours, font, logo, org name, footer. See agents/mail_render.MailTheme.
    theme: dict[str, Any] | None = None
    # builtin:odata only, and all its entry holds: the catalogue services the
    # agent may use and whether it may change data through them. Strict,
    # because pydantic would read the string "true" or the number 1 as True
    # and so open writes. See `_validate_odata_entry`.
    services: list[str] = Field(default_factory=list)
    allow_write: StrictBool = False
    # builtin:ina only, and all its entry holds: the registered analytical
    # queries the agent may run. See `_validate_ina_entry`.
    queries: list[str] = Field(default_factory=list)
    # builtin:sharepoint only. The one workbook the toolset may read (`site`
    # is <tenant>.sharepoint.com:/sites/<site>) and the views of it an agent
    # may name. Pinned here, never tool arguments. agents/sharepoint_views.py
    # is the gate for all four. Strict strings, and `to_config` hands the
    # three pins on untrimmed: a pin is accepted only in exactly the form
    # that is stored, so nothing here may repair or convert one.
    site: StrictStr = Field(default="", max_length=400)
    library: StrictStr = Field(default="", max_length=128)
    path: StrictStr = Field(default="", max_length=400)
    views: dict[str, Any] | None = None
    # builtin:sharepoint only: a folder below the library root and the switch
    # that will let the agent store files there. Handed on untrimmed like the
    # pins; `allow_upload` only as true. agents/sharepoint_views.py
    # (`upload_config`) is the gate.
    upload_folder: StrictStr | None = Field(default=None, max_length=400)
    allow_upload: StrictBool | None = None
    # builtin:sharepoint only, and only with `allow_upload`: the folder stored
    # supplier documents go to (else the upload folder) and the register the
    # app keeps up to date. Handed on as sent (`documents_folder` untrimmed);
    # agents/sharepoint_views.py (`documents_folder_of`, `register_config`)
    # is the gate.
    documents_folder: StrictStr | None = Field(default=None, max_length=400)
    register: dict[str, Any] | None = None
    # builtin:bitbucket only. One workspace, optionally a list of its
    # repositories, the target branch, and the switches that let the agent
    # approve and that require green builds for it. Pinned here, never tool
    # arguments; agents/bitbucket_config.py is the gate. Strict, and handed
    # on untrimmed: a value is accepted only in the form that is stored.
    workspace: StrictStr = Field(default="", max_length=64)
    repositories: list[StrictStr] | None = None
    branch: StrictStr = Field(default="", max_length=200)
    allow_approve: StrictBool = False
    require_green_builds: StrictBool | None = None
    # builtin:git only. The provider, the base branch pull requests target,
    # the prefix of every branch the agent may push to, and the two write
    # switches; `repositories` (above) holds the repository paths.
    # agents/git_config.py is the gate. Strict, and handed on untrimmed.
    provider: StrictStr = Field(default="", max_length=16)
    base_branch: StrictStr = Field(default="", max_length=200)
    branch_prefix: StrictStr = Field(default="", max_length=41)
    allow_push: StrictBool = False
    allow_pull_request: StrictBool = False
    # builtin:hana only. The systems (each a slug and the destination that
    # reaches that database) and the switch for the agent's own SELECT.
    # agents/hana/config.py is the gate; `systems` is handed on as received
    # (a list of objects the gate reads key by key), never trimmed.
    systems: list[Any] | None = None
    allow_select: StrictBool = False
    # builtin:hana only: free SELECT beyond the monitoring views (only
    # together with allow_select; agents/hana/config.py refuses it alone).
    allow_select_all: StrictBool = False
    # builtin:reconcile only (auth_mode=none). `arc1_server` names the
    # agent's own ARC-1 server entry by URL; the rest are the run's knobs.
    # Strings like `min_score`; agents/reconcile/config.py is the gate.
    arc1_server: StrictStr = Field(default="", max_length=512)
    target: StrictStr = Field(default="", max_length=64)
    batch_size: StrictStr = Field(default="", max_length=6)
    mismatch_cap: StrictStr = Field(default="", max_length=7)
    # builtin:ariba only: the event types (`eventTypeName`) and statuses
    # (`status`) the agent may read. Any list as received: agents/ariba_filter.py
    # is the gate and refuses a non-string or a text it would have to repair.
    event_types: list[Any] | None = None
    event_statuses: list[Any] | None = None

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("services", "allow_write", "allow_approve", "allow_push",
                     "allow_pull_request", "systems", "allow_select",
                     "allow_select_all", mode="before")
    @classmethod
    def _null_is_absent(cls, v: Any, info: Any) -> Any:
        """A client that serialises an unset field as ``null`` means "not
        set": no services, no systems, no writes. It can only ever close,
        never open."""
        if v is None:
            if info.field_name == "systems":
                return None
            return [] if info.field_name == "services" else False
        return v

    @field_validator("site", "library", "path", "workspace", "branch", "provider",
                     "base_branch", "branch_prefix", "arc1_server", "target",
                     "batch_size", "mismatch_cap", mode="before")
    @classmethod
    def _null_pin_is_absent(cls, v: Any) -> Any:
        """``null`` means "not set", as for ``services`` and ``views``: a
        client that serialises every field must not get a 422 on an Outlook
        entry. Nothing else is converted; a number or a list stays refused."""
        return "" if v is None else v

    @field_validator("views")
    @classmethod
    def _validate_views(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        # Validated here so a bad view is a 422 naming the field and the
        # rule, not a registry rebuild that drops the agent. The text never
        # repeats a value (ViewConfigError). What is kept is the checked
        # form (`clean_views`), a structure of its own: the posted object is
        # not read again after this.
        if v is None:
            return None
        return clean_views(v)

    @field_validator("theme")
    @classmethod
    def _validate_theme(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        # Validated here so a bad colour or a non-https logo is a 422 naming
        # the key, not a registry rebuild that drops the agent.
        if v is None:
            return None
        return MailTheme.from_config(v).to_config() or None

    @field_validator("min_score")
    @classmethod
    def _validate_min_score(cls, v: str) -> str:
        # Validated here so a typo is a 422 naming the field rather than a
        # registry rebuild failure with no hint where it came from.
        text = (v or "").strip()
        if not text:
            return ""
        try:
            score = float(text)
        except ValueError:
            raise ValueError("min_score must be a number between 0 and 10") from None
        if not 0.0 <= score <= 10.0:
            raise ValueError("min_score must be between 0 and 10")
        return text

    @field_validator("status", "labels", "recipients", "channels", "spaces", mode="before")
    @classmethod
    def _csv_list_is_a_string(cls, v: Any) -> Any:
        """Accept a JSON list for a multi-value field, store it as CSV.

        Both admin UIs post a plain string, but an API client or an exported
        bundle can legitimately carry a list. Without this, the list is a 422
        on a field the caller filled in correctly.
        """
        if isinstance(v, (list, tuple)):
            return ", ".join(str(x).strip() for x in v if str(x).strip())
        return v

    @field_validator("status", "labels", "recipients", "channels", "spaces")
    @classmethod
    def _validate_csv_list(cls, v: str) -> str:
        # A bounded number of values: the cap is not about Jira's limits but
        # about a paste accident becoming a query nobody can read in a run
        # record. 20 is far above any real pin.
        from agents.jira_tools import normalize_csv_list

        if len(normalize_csv_list(v)) > 20:
            raise ValueError("at most 20 comma-separated values")
        return (v or "").strip()

    @field_validator("api_base")
    @classmethod
    def _validate_api_base(cls, v: str) -> str:
        # Same reason as `lookback` below: a typo should be a 422 naming the
        # field, not a 403 from a proxy that saw a doubled prefix mid-run.
        from agents.jira_tools import normalize_api_base

        try:
            normalize_api_base(v)
        except ValueError:
            # The helper's own text quotes the value (fine for a run log,
            # not for the answer to a refused save).
            raise ValueError(
                "api_base must be a path starting with '/', without a host, "
                "query, fragment or '..': the host comes from the destination"
            ) from None
        return (v or "").strip()

    @field_validator("lookback")
    @classmethod
    def _validate_lookback(cls, v: str) -> str:
        # Parsed here so a typo is a 422 naming the field, rather than a Graph
        # 400 surfacing mid-run with no hint where it came from.
        from agents.lookback import parse_lookback

        try:
            parse_lookback(v)
        except ValueError:
            # As for `api_base`: name the rule, not the value.
            raise ValueError(
                "lookback must be a positive number of hours or a value with a "
                "unit such as '90m', '5h', '2d', '1w' (at most 100 years)"
            ) from None
        return (v or "").strip()

    def to_config(self) -> dict[str, Any]:
        if self.dcr:
            out: dict[str, Any] = {"dcr": True}
            if self.scope.strip():
                out["scope"] = self.scope.strip()
            return out
        fields = {
            "client_id": self.client_id.strip(),
            "client_secret": self.client_secret.strip(),
            "uaa_url": self.uaa_url.strip(),
            "authorize_url": self.authorize_url.strip(),
            "token_url": self.token_url.strip(),
            "scope": self.scope.strip(),
            "mailbox": self.mailbox.strip(),
            "lookback": self.lookback.strip(),
            "destination": self.destination.strip(),
            "project": self.project.strip(),
            "status": self.status.strip(),
            "api_base": self.api_base.strip(),
            "labels": self.labels.strip(),
            "spaces": self.spaces.strip(),
            "min_score": self.min_score.strip(),
            "recipients": self.recipients.strip(),
            "team": self.team.strip(),
            "channels": self.channels.strip(),
            "from": self.sender.strip(),
            # Not trimmed, unlike every key above: see the fields.
            "site": self.site,
            "library": self.library,
            "path": self.path,
            "upload_folder": self.upload_folder,
            "documents_folder": self.documents_folder,
            "workspace": self.workspace,
            "branch": self.branch,
            "provider": self.provider,
            "base_branch": self.base_branch,
            "branch_prefix": self.branch_prefix,
            "arc1_server": self.arc1_server.strip(),
            "target": self.target.strip(),
            "batch_size": self.batch_size.strip(),
            "mismatch_cap": self.mismatch_cap.strip(),
        }
        config = {k: v for k, v in fields.items() if v}
        if self.theme:
            config["theme"] = dict(self.theme)
        if self.views:
            config["views"] = copy.deepcopy(self.views)
        if self.allow_upload:
            config["allow_upload"] = True
        if self.register is not None:
            # `is not None`: an empty object is handed on and refused by
            # the gate, not dropped as if it were "not set".
            config["register"] = copy.deepcopy(self.register)
        if self.allow_send:
            config["allow_send"] = True
        if self.allow_comment:
            config["allow_comment"] = True
        if self.user_context:
            config["user_context"] = True
        if self.services:
            config["services"] = list(self.services)
        if self.allow_write:
            config["allow_write"] = True
        if self.queries:
            config["queries"] = list(self.queries)
        if self.repositories is not None:
            config["repositories"] = list(self.repositories)
        if self.allow_approve:
            config["allow_approve"] = True
        if self.require_green_builds is False:
            config["require_green_builds"] = False
        if self.allow_push:
            config["allow_push"] = True
        if self.allow_pull_request:
            config["allow_pull_request"] = True
        if self.systems:
            # As received: agents/hana/config.py refuses a stray key or a
            # value of the wrong form, so nothing may be repaired here. An
            # empty list is "not set", as for `services` (the hana gate then
            # says the list is required).
            config["systems"] = copy.deepcopy(self.systems)
        if self.allow_select:
            config["allow_select"] = True
        if self.allow_select_all:
            config["allow_select_all"] = True
        if self.event_types is not None:
            config["event_types"] = list(self.event_types)
        if self.event_statuses is not None:
            config["event_statuses"] = list(self.event_statuses)
        return config


class SessionPayload(BaseModel):
    """A browser session cookie for a `session`-mode server."""

    cookie: str = Field(min_length=1, max_length=16384)
    # 12h matches the upstream project's cache TTL. Bounded because an
    # over-long TTL makes the credentials panel claim a session is healthy
    # long after SAP dropped it, which is worse than showing nothing.
    expires_in_hours: int = Field(default=12, ge=1, le=48)
    # Defaults to the caller. Set it when connecting a service identity that
    # is not you -- the same value the "Use my principal" button fills in.
    principal: str = Field(default="", max_length=255)

    @field_validator("cookie")
    @classmethod
    def _cookie_is_not_blank(cls, v: str) -> str:
        text = (v or "").strip()
        if not text:
            raise ValueError("cookie must not be blank")
        return text


class McpServerPayload(BaseModel):
    url: str = Field(min_length=1)
    auth_mode: str = Field(default=AUTH_MODE_JWT)
    oauth: OAuthClientPayload | None = None

    @field_validator("auth_mode")
    @classmethod
    def _validate_auth_mode(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if v not in VALID_AUTH_MODES:
            raise ValueError(
                f"auth_mode must be one of {sorted(VALID_AUTH_MODES)}"
            )
        return v

    def _validate_teams(self) -> None:
        """Rules only builtin:teams has, checked before the per-mode ones.

        Each is caught here rather than at reload, where the registry would log
        the failure and drop the agent while the UI still showed it configured.
        """
        if self.auth_mode not in (AUTH_MODE_OAUTH2, AUTH_MODE_APP_ONLY, AUTH_MODE_DESTINATION):
            raise ValueError(
                f"{BUILTIN_TEAMS_URL} requires auth_mode=oauth2 (as the signed-in "
                "user), app_only (read-only, as the application) or destination"
            )
        cfg = self.oauth.to_config() if self.oauth else {}
        if cfg.get("dcr"):
            raise ValueError(
                f"{BUILTIN_TEAMS_URL} cannot use DCR: Microsoft Entra ID does not "
                "offer dynamic client registration, and a DCR config has nowhere "
                "to keep the pinned oauth.team"
            )
        if not cfg.get("team"):
            raise ValueError(
                f"{BUILTIN_TEAMS_URL} requires oauth.team: the id of the one team "
                "this agent may read, pinned here rather than chosen by the agent"
            )
        if self.auth_mode == AUTH_MODE_APP_ONLY and cfg.get("allow_send"):
            raise ValueError(
                f"{BUILTIN_TEAMS_URL} cannot post under auth_mode=app_only: Graph "
                "does not let an application send channel messages. Use oauth2 "
                "to post as the signed-in user, or turn allow_send off"
            )
        if (
            self.auth_mode == AUTH_MODE_DESTINATION
            and cfg.get("allow_send")
            and not cfg.get("user_context")
        ):
            # The same Graph rule through a destination: an app-level
            # destination credential is an application token.
            raise ValueError(
                f"{BUILTIN_TEAMS_URL} cannot post through a destination without "
                "oauth.user_context: the destination's app-level credential is an "
                "application token, and Graph does not let an application send "
                "channel messages. Turn user_context on, or turn allow_send off"
            )

    def _validate_sharepoint(self) -> None:
        """Rules only builtin:sharepoint has, checked before the per-mode ones.

        The pins, the views and the upload folder go through
        ``agents.sharepoint_views.check_entry``, the reading storage and the
        toolset use; a refusal names the field and
        the rule, never a value. The block checked is ``to_config()``: the
        one the route hands to storage.
        """
        if self.auth_mode not in (AUTH_MODE_APP_ONLY, AUTH_MODE_DESTINATION):
            raise ValueError(
                f"{BUILTIN_SHAREPOINT_URL} requires auth_mode=destination (the "
                "credential held by a BTP destination) or app_only; it reads the "
                "pinned workbook as the application and has no per-user mode"
            )
        if self.oauth is not None and self.oauth.user_context:
            # In both modes, as the toolset refuses it at build: under
            # app_only the switch would otherwise be dropped without a word.
            raise ValueError(
                f"oauth.user_context: {BUILTIN_SHAREPOINT_URL} has no signed-in "
                "user to act as; it reads the pinned workbook as the "
                "application. Turn oauth.user_context off"
            )
        cfg = self.oauth.to_config() if self.oauth else {}
        check_entry(cfg)

    @staticmethod
    def _validate_oauth_urls(cfg: dict[str, Any]) -> None:
        """The authorization server's endpoints get the same structural rules
        as the MCP URL: https only, no userinfo, no fragment. A client secret
        and every user's authorization code travel to these hosts."""
        for key in ("uaa_url", "authorize_url", "token_url"):
            if cfg.get(key):
                _split_endpoint_url(str(cfg[key]), field=f"oauth.{key}")

    @model_validator(mode="before")
    @classmethod
    def _validate_raw_odata_entry(cls, data: Any) -> Any:
        """The ``builtin:odata`` block as the client sent it.

        Checked before the block becomes an `OAuthClientPayload`, which
        ignores keys it does not know and fills every other field with a
        default: afterwards a stray key, or ``user_context: false``, can no
        longer be told from an entry that was sent correctly.
        """
        if isinstance(data, dict) and _server_key(data.get("url")) == BUILTIN_ODATA_URL:
            oauth = data.get("oauth")
            if isinstance(oauth, OAuthClientPayload):
                oauth = {k: getattr(oauth, k) for k in oauth.model_fields_set}
            if isinstance(oauth, dict):
                _validate_odata_entry(oauth)
        return data

    @model_validator(mode="before")
    @classmethod
    def _validate_raw_ina_entry(cls, data: Any) -> Any:
        """The ``builtin:ina`` block as the client sent it, for the reason
        ``_validate_raw_odata_entry`` gives: afterwards a stray key, or
        ``user_context: false``, can no longer be told from a correct entry.
        The mode first, so a block of another mode is not judged by this
        entry's keys."""
        if isinstance(data, dict) and _server_key(data.get("url")) == BUILTIN_INA_URL:
            mode = str(data.get("auth_mode") or "").strip().lower()
            if mode != AUTH_MODE_DESTINATION:
                raise ValueError(_INA_MODE_TEXT)
            oauth = data.get("oauth")
            if isinstance(oauth, OAuthClientPayload):
                oauth = {k: getattr(oauth, k) for k in oauth.model_fields_set}
            if isinstance(oauth, dict):
                _validate_ina_entry(oauth)
        return data

    @model_validator(mode="before")
    @classmethod
    def _validate_raw_bitbucket_entry(cls, data: Any) -> Any:
        """The ``builtin:bitbucket`` block as the client sent it.

        Checked before it becomes an `OAuthClientPayload`: that model ignores
        a key it does not know and reads ``allow_comment`` as a lax boolean,
        so afterwards a stray key or the string "true" can no longer be told
        from an entry that was sent correctly. The mode is checked first, so
        a block of another mode is not judged by this entry's keys.
        """
        if isinstance(data, dict) and _server_key(data.get("url")) == BUILTIN_BITBUCKET_URL:
            mode = str(data.get("auth_mode") or "").strip().lower()
            if mode != AUTH_MODE_DESTINATION:
                raise ValueError(
                    f"{BUILTIN_BITBUCKET_URL} requires auth_mode=destination: it "
                    "holds no credential of its own and reaches Bitbucket only "
                    "through the BTP destination named in oauth.destination"
                )
            oauth = data.get("oauth")
            if isinstance(oauth, OAuthClientPayload):
                oauth = {k: getattr(oauth, k) for k in oauth.model_fields_set}
            check_bitbucket_entry(oauth)
        return data

    @model_validator(mode="before")
    @classmethod
    def _validate_raw_git_entry(cls, data: Any) -> Any:
        """The ``builtin:git`` block as the client sent it, for the reason
        ``_validate_raw_bitbucket_entry`` gives: afterwards a stray key or the
        string "true" can no longer be told from a correct entry."""
        if isinstance(data, dict) and _server_key(data.get("url")) == BUILTIN_GIT_URL:
            mode = str(data.get("auth_mode") or "").strip().lower()
            if mode != AUTH_MODE_DESTINATION:
                raise ValueError(
                    f"{BUILTIN_GIT_URL} requires auth_mode=destination: it holds no "
                    "credential of its own and reaches the provider only through the "
                    "BTP destination named in oauth.destination"
                )
            oauth = data.get("oauth")
            if isinstance(oauth, OAuthClientPayload):
                oauth = {k: getattr(oauth, k) for k in oauth.model_fields_set}
            check_git_entry(oauth)
        return data

    @model_validator(mode="before")
    @classmethod
    def _validate_raw_hana_entry(cls, data: Any) -> Any:
        """The ``builtin:hana`` block as the client sent it, for the reason
        ``_validate_raw_bitbucket_entry`` gives: afterwards a stray key or the
        string "true" can no longer be told from a correct entry."""
        if isinstance(data, dict) and _server_key(data.get("url")) == BUILTIN_HANA_URL:
            mode = str(data.get("auth_mode") or "").strip().lower()
            if mode != AUTH_MODE_DESTINATION:
                raise ValueError(_HANA_MODE_TEXT)
            oauth = data.get("oauth")
            if isinstance(oauth, OAuthClientPayload):
                oauth = {k: getattr(oauth, k) for k in oauth.model_fields_set}
            check_hana_entry(oauth)
        return data

    @model_validator(mode="after")
    def _validate_oauth(self) -> "McpServerPayload":
        if _server_key(self.url) == BUILTIN_ODATA_URL:
            # Its own rules, and none of the generic destination ones below:
            # this entry names no destination (see `_validate_odata_entry`).
            if self.auth_mode != AUTH_MODE_DESTINATION:
                raise ValueError(
                    f"{BUILTIN_ODATA_URL} requires auth_mode=destination: every "
                    "catalogue service is reached through the BTP destination it "
                    "names, and the entry holds no credential of its own"
                )
            _validate_odata_entry(self.oauth.to_config() if self.oauth else {})
            return self
        if self.oauth is not None and (self.oauth.services or self.oauth.allow_write):
            raise ValueError(
                f"oauth.services and oauth.allow_write belong to a {BUILTIN_ODATA_URL} "
                "entry only; no other server reads them"
            )
        if _server_key(self.url) == BUILTIN_INA_URL:
            # Its own rules, as builtin:odata above: no destination here.
            if self.auth_mode != AUTH_MODE_DESTINATION:
                raise ValueError(_INA_MODE_TEXT)
            _validate_ina_entry(self.oauth.to_config() if self.oauth else {})
            return self
        if self.oauth is not None and self.oauth.queries:
            raise ValueError(
                f"oauth.queries belongs to a {BUILTIN_INA_URL} entry only; no other "
                "server reads it"
            )
        if _server_key(self.url) == BUILTIN_HANA_URL:
            # Its own rules, as builtin:odata above: no top-level destination
            # here (each system names its own), so none of the generic
            # destination rules below apply. Again on the block the route
            # hands to storage.
            if self.auth_mode != AUTH_MODE_DESTINATION:
                raise ValueError(_HANA_MODE_TEXT)
            check_hana_entry(self.oauth.to_config() if self.oauth else None)
            return self
        if self.oauth is not None and (self.oauth.systems or self.oauth.allow_select
                                       or self.oauth.allow_select_all):
            raise ValueError(
                "oauth.systems, oauth.allow_select and oauth.allow_select_all belong "
                f"to a {BUILTIN_HANA_URL} entry only; no other server reads them"
            )
        is_reconcile = _server_key(self.url) == BUILTIN_RECONCILE_URL
        if is_reconcile and self.auth_mode != AUTH_MODE_NONE:
            raise ValueError(RECONCILE_MODE_MESSAGE)
        if not is_reconcile and self.oauth is not None and (
            self.oauth.arc1_server or self.oauth.target or self.oauth.batch_size
            or self.oauth.mismatch_cap
        ):
            # Checked on the fields, not on `to_config()`: the oauth2 DCR
            # branch of `to_config` hands on `dcr` and `scope` only, so a
            # stray key there would be dropped without a word.
            raise ValueError(
                "oauth.arc1_server, oauth.target, oauth.batch_size and "
                f"oauth.mismatch_cap belong to a {BUILTIN_RECONCILE_URL} entry only; "
                "no other server reads them"
            )
        if self.oauth is not None and self.oauth.theme:
            _validate_mail_theme(self.url, self.oauth.theme)
        is_sharepoint = _server_key(self.url) == BUILTIN_SHAREPOINT_URL
        if not is_sharepoint and self.oauth is not None and (
            self.oauth.site or self.oauth.library or self.oauth.path
            or self.oauth.views is not None or self.oauth.upload_folder
            or self.oauth.allow_upload or self.oauth.documents_folder
            or self.oauth.register is not None
        ):
            raise ValueError(
                "oauth.site, oauth.library, oauth.path, oauth.views, "
                "oauth.upload_folder, oauth.allow_upload, oauth.documents_folder "
                "and oauth.register belong to a "
                f"{BUILTIN_SHAREPOINT_URL} entry only; no other server reads them"
            )
        if is_sharepoint:
            self._validate_sharepoint()
        is_bitbucket = _server_key(self.url) == BUILTIN_BITBUCKET_URL
        is_git = _server_key(self.url) == BUILTIN_GIT_URL
        if not is_git and self.oauth is not None and (
            self.oauth.provider or self.oauth.base_branch or self.oauth.branch_prefix
            or self.oauth.allow_push or self.oauth.allow_pull_request
        ):
            raise ValueError(
                "oauth.provider, oauth.base_branch, oauth.branch_prefix, oauth.allow_push "
                f"and oauth.allow_pull_request belong to a {BUILTIN_GIT_URL} entry only; "
                "no other server reads them"
            )
        if is_git:
            # Again on the block the route hands to storage.
            check_git_entry(self.oauth.to_config() if self.oauth else None)
        if not is_bitbucket and self.oauth is not None and (
            self.oauth.workspace or self.oauth.branch
            or (not is_git and self.oauth.repositories is not None)
            or self.oauth.allow_approve or self.oauth.require_green_builds is not None
        ):
            raise ValueError(
                "oauth.workspace, oauth.repositories, oauth.branch, oauth.allow_approve "
                f"and oauth.require_green_builds belong to a {BUILTIN_BITBUCKET_URL} "
                "entry only; no other server reads them"
            )
        if is_bitbucket:
            # Again on the block the route hands to storage.
            check_bitbucket_entry(self.oauth.to_config() if self.oauth else None)
        is_confluence = _server_key(self.url) == BUILTIN_CONFLUENCE_URL
        if not is_confluence and self.oauth is not None and self.oauth.spaces:
            raise ValueError(
                f"oauth.spaces belongs to a {BUILTIN_CONFLUENCE_URL} entry only; no other "
                "server reads it"
            )
        if is_confluence and self.auth_mode != AUTH_MODE_DESTINATION:
            # As for Jira: the toolset has no other way to reach Confluence,
            # so any other mode would build and then drop the agent at reload.
            raise ValueError(
                f"{BUILTIN_CONFLUENCE_URL} requires auth_mode=destination: it holds no "
                "credential of its own and reaches Confluence only through the BTP "
                "destination named in oauth.destination"
            )
        is_ariba = _server_key(self.url) == BUILTIN_ARIBA_URL
        if not is_ariba and self.oauth is not None and (
            self.oauth.event_types is not None or self.oauth.event_statuses is not None
        ):
            raise ValueError(
                f"oauth.event_types and oauth.event_statuses belong to a {BUILTIN_ARIBA_URL} "
                "entry only; no other server reads them"
            )
        if is_ariba and self.auth_mode != AUTH_MODE_DESTINATION:
            # As for Confluence: the destination holds the API key and the
            # realm, so any other mode would build and then drop the agent.
            raise ValueError(ARIBA_MODE_MESSAGE)
        if is_ariba and self.oauth is not None:
            # The pins as storage and the build read them (field and rule).
            ariba_pins_of(self.oauth.to_config())
        # Before the per-mode rules, because the oauth2 branch below returns
        # early for DCR.
        if (
            str(self.url or "").strip().rstrip("/").lower() == BUILTIN_JIRA_URL
            and self.auth_mode != AUTH_MODE_DESTINATION
        ):
            # Caught here rather than at reload: jira_toolset has no other way
            # to reach Jira, so a server saved with any other mode builds fine,
            # then raises during the rebuild. The registry logs that and drops
            # the whole agent, which still looks configured in the UI but no
            # longer exists in chat.
            raise ValueError(
                f"{BUILTIN_JIRA_URL} requires auth_mode=destination: it holds "
                "no credential of its own and reaches Jira only through the "
                "BTP destination named in oauth.destination"
            )
        is_note_detail = (
            str(self.url or "").strip().rstrip("/").lower() == BUILTIN_SAPNOTEDETAIL_URL
        )
        if is_note_detail and self.auth_mode not in (AUTH_MODE_SESSION, AUTH_MODE_DESTINATION):
            # Caught here rather than at reload for the same reason the Jira
            # rule is: the toolset has no other way to authenticate, so a
            # server saved under another mode builds fine and then fails
            # mid-run, with the agent still looking configured in the UI.
            raise ValueError(
                f"{BUILTIN_SAPNOTEDETAIL_URL} requires auth_mode=session (a browser "
                "session cookie stored here) or destination (the cookie held as "
                "URL.headers.Cookie in a BTP destination); it holds no credential "
                "of its own"
            )
        if str(self.url or "").strip().rstrip("/").lower() == BUILTIN_TEAMS_URL:
            self._validate_teams()
        if (
            str(self.url or "").strip().rstrip("/").lower() == BUILTIN_SLACK_URL
            and self.auth_mode != AUTH_MODE_DESTINATION
        ):
            # Same reason as the Jira rule above. Slack has no
            # client-credentials grant, so the bot token lives in a destination.
            raise ValueError(
                f"{BUILTIN_SLACK_URL} requires auth_mode=destination: the Slack "
                "bot token lives in the BTP destination named in "
                "oauth.destination, as URL.headers.Authorization"
            )
        if (
            str(self.url or "").strip().rstrip("/").lower() == BUILTIN_SMTP_URL
            and self.auth_mode != AUTH_MODE_DESTINATION
        ):
            # Same reason as the Jira rule above: the SMTP host and its
            # credential live only in a BTP destination of Type MAIL.
            raise ValueError(
                f"{BUILTIN_SMTP_URL} requires auth_mode=destination: the SMTP "
                "server and its credential live in the BTP MAIL destination "
                "named in oauth.destination"
            )
        if self.auth_mode == AUTH_MODE_SESSION and not is_note_detail:
            raise ValueError(
                "auth_mode=session is only supported for "
                f"{BUILTIN_SAPNOTEDETAIL_URL}; no other server reads a "
                "browser session cookie"
            )
        if self.auth_mode == AUTH_MODE_OAUTH2:
            cfg = self.oauth.to_config() if self.oauth else {}
            if cfg.get("dcr"):
                return self  # auto-discovery: no manual credentials needed
            self._validate_oauth_urls(cfg)
            if not cfg.get("client_id"):
                raise ValueError(
                    "oauth2 server requires oauth.client_id (or enable oauth.dcr "
                    "to auto-discover and register)"
                )
            if not (cfg.get("uaa_url") or (cfg.get("authorize_url") and cfg.get("token_url"))):
                raise ValueError(
                    "oauth2 server requires oauth.uaa_url or both "
                    "oauth.authorize_url and oauth.token_url"
                )
            # client_secret may be blank here (preserved from storage on edit);
            # the DB layer enforces that a secret ultimately exists.
        elif self.auth_mode == AUTH_MODE_APP_ONLY:
            cfg = self.oauth.to_config() if self.oauth else {}
            if cfg.get("dcr"):
                raise ValueError(
                    "client_credentials cannot use DCR: dynamic registration "
                    "produces a client with no admin-consented application "
                    "permissions, so its tokens can reach nothing"
                )
            self._validate_oauth_urls(cfg)
            if not cfg.get("client_id"):
                raise ValueError("client_credentials server requires oauth.client_id")
            if not (cfg.get("token_url") or cfg.get("uaa_url")):
                raise ValueError(
                    "client_credentials server requires oauth.token_url or "
                    "oauth.uaa_url (there is no authorize_url: no browser is involved)"
                )
            if (
                is_builtin_url(self.url)
                and str(self.url).strip().rstrip("/").lower()
                not in (BUILTIN_TEAMS_URL, BUILTIN_SHAREPOINT_URL)
                and not cfg.get("mailbox")
            ):
                raise ValueError(
                    f"{_server_key(self.url)} with auth_mode=client_credentials requires "
                    "oauth.mailbox: an app-only token identifies no user, so the "
                    "target mailbox has to be named"
                )
        elif self.auth_mode == AUTH_MODE_DESTINATION:
            cfg = self.oauth.to_config() if self.oauth else {}
            # A remote MCP URL is allowed too: `create_mcp_server` sends it
            # through `DestinationAuth`, so the destination names the host and
            # the credential, and the configured URL contributes only its
            # path. That is why `_validate_url` skips the host allow-list for
            # this mode.
            if cfg.get("dcr"):
                raise ValueError(
                    "a destination server cannot use DCR: the destination "
                    "already holds the target's credential, so there is nothing "
                    "to register"
                )
            if not cfg.get("destination"):
                raise ValueError(
                    "destination server requires oauth.destination: the name of "
                    "the BTP destination holding the target's URL and credential"
                )
            if cfg.get("client_id") or cfg.get("client_secret"):
                raise ValueError(
                    "a destination server stores no credential of its own; "
                    "remove oauth.client_id and oauth.client_secret and keep the "
                    "secret in the destination, where it can be rotated without "
                    "touching this app"
                )
            # Name shape, user context and the per-built-in pins; see
            # `# --- destinations ---` at the end of this module.
            _validate_destination_config(self.url, cfg)
        elif self.auth_mode == AUTH_MODE_NONE and is_builtin_url(self.url):
            # The one credential-free config block. A public built-in reaches
            # a source that needs no token, so the only thing worth storing is
            # how to narrow it -- and the whitelist is what keeps 'none' from
            # becoming a place to stash settings on any server. Mirrors
            # BUILTIN_PUBLIC_KEYS in agents/db.py, which drops the rest on
            # the way to storage; refusing here is what tells the caller why.
            # builtin:reconcile has its own list (RECONCILE_KEYS, the same
            # list storage keeps) and its own value rules.
            cfg = self.oauth.to_config() if self.oauth else {}
            allowed = RECONCILE_KEYS if is_reconcile else BUILTIN_PUBLIC_KEYS
            stray = sorted(set(cfg) - set(allowed))
            if stray:
                raise ValueError(
                    f"a public built-in on auth_mode=none stores no credential; "
                    f"remove oauth.{', oauth.'.join(stray)} "
                    f"(allowed: {', '.join(allowed)})"
                )
            if is_reconcile:
                validate_reconcile_block(cfg)
        elif self.oauth is not None and self.oauth.to_config():
            raise ValueError(
                "oauth config is only valid when auth_mode=oauth2, app_only "
                "or destination"
            )
        return self

    @model_validator(mode="after")
    def _validate_url(self) -> "McpServerPayload":
        v = self.url.strip().rstrip("/")
        # Built-in toolsets are served in-process, so there is no host to reach
        # and none of the transport rules below apply. The set is closed: an
        # unknown builtin: value is a typo, not an extension point.
        if v.lower().startswith("builtin"):
            if not is_builtin_url(v):
                raise ValueError(
                    "url names an unknown built-in toolset; known: "
                    f"{', '.join(sorted(BUILTIN_URLS))}"
                )
            self.url = v.lower()
            return self
        public = self.auth_mode == AUTH_MODE_NONE
        # Public servers may use http; authenticated servers must use https
        # so forwarded JWTs are not exposed on the wire.
        try:
            parts = _split_endpoint_url(v, allow_http=public)
        except ValueError as e:
            if not public and "https://" in str(e):
                raise ValueError(
                    "url must use https:// (set auth_mode=none for public servers)"
                ) from None
            raise
        try:
            HttpUrl(v)
        except Exception as e:
            # Not pydantic's text: it carries `input_value=<the url>`.
            raise ValueError("url is not a valid URL") from e
        # Host allow-list applies to authenticated (JWT-forwarding) servers
        # only. Public servers are unrestricted by design. The decision is
        # made on the parsed hostname by DNS label, never on the raw string:
        # `https://evil.com#.hana.ondemand.com` and
        # `https://allowed.hana.ondemand.com.evil.com` both used to pass, and
        # a jwt server sends every chat user's XSUAA token to that host.
        # A destination server sends nothing to this host: DestinationAuth
        # rewrites every request onto the host the BTP destination names and
        # refuses any other, so the allow-list guards nothing here. https is
        # still required above.
        if not public and self.auth_mode != AUTH_MODE_DESTINATION:
            allowlist = os.environ.get("MCP_URL_ALLOWLIST", "").strip()
            if allowlist:
                if not _allowlist_permits(parts, allowlist):
                    raise ValueError(
                        f"url is not in MCP_URL_ALLOWLIST ({allowlist})"
                    )
            elif not _host_matches(parts.hostname or "", "." + _BTP_HOST_SUFFIX):
                raise ValueError(
                    "url must be a BTP-hosted URL (*.hana.ondemand.com). "
                    "Set MCP_URL_ALLOWLIST to override, or set auth_mode=none "
                    "for public MCP servers."
                )
        self.url = v
        return self


class SkillPayload(BaseModel):
    """A reusable skill agents can be equipped with.

    ``description`` tells the specialist *when* to use the skill (it goes
    into the system prompt); ``content`` is the full instruction body the
    specialist loads on demand via its ``load_skill`` tool.
    """

    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_\- ]+$")
    description: str = Field(min_length=1, max_length=2000)
    content: str = Field(min_length=1)

    @field_validator("name", "description")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v


class AgentPayload(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_\- ]+$")
    description: str = Field(min_length=1, max_length=2000)
    instructions: str = Field(min_length=1)
    mcp_servers: list[McpServerPayload] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    # None (key absent) means "the writer does not carry this field, keep
    # whatever is stored"; an explicit [] / "" means "clear it". See the
    # _Keep docstring in agents/db.py for why the distinction is needed.
    peers: list[str] | None = None
    model_name: str | None = Field(default=None, max_length=128)
    enabled: bool = True
    expose_chat: bool = True
    expose_api: bool = False
    api_slug: str = Field(default="", max_length=64)
    run_as_principal: str = Field(default="", max_length=255)
    run_prompt: str = ""
    run_timeout_seconds: int = Field(default=1800, ge=60, le=86400)
    # --- deep agents --- None (key absent) keeps the stored config, like
    # peers/model_name; a sent object replaces it (defaults clear the column).
    deep: DeepConfig | None = None
    # --- invoke API --- A key the client does not send keeps what is stored
    # (`invoke_kwargs`); an explicit false / null switches off / clears.
    expose_invoke: bool = False
    result_schema: dict[str, Any] | None = None
    invoke_limits: dict[str, Any] | None = None
    # --- SAP Joule --- An absent key keeps what is stored (`joule_kwargs`);
    # an explicit false switches off.
    expose_joule: bool = False
    # --- access tier (agents/access.py) --- None (absent) keeps the stored
    # value; a new row is "basic". Any other string is a 422 at the field.
    tier: Literal["basic", "advanced"] | None = None
    # --- tools usable by personal agents --- since the connector library
    # (2.66.0) accepted and ignored: the column is derived from the
    # catalogue's agent_tools entries (`share_tools_kwargs`).
    share_tools: bool | None = None
    # Whether the body held the JSON boolean true itself (the import's rule:
    # the string "true" of a hand-written bundle must not share anything).
    _share_tools_json_true: bool = PrivateAttr(default=False)
    # The same for the SAP Joule switch (`joule_kwargs(strict=True)`).
    _expose_joule_json_true: bool = PrivateAttr(default=False)
    # --- team channels --- "Safe for channels": lax boolean like
    # share_tools; None (absent or null) keeps the stored value, a new row is
    # off (`channel_safe_kwargs`).
    channel_safe: bool | None = None
    _channel_safe_json_true: bool = PrivateAttr(default=False)
    # --- agent memory (web chat, design 2026-12-22) --- lax boolean like
    # channel_safe; None (absent or null) keeps the stored value, a new row
    # is ON (`chat_memory_kwargs`).
    chat_memory: bool | None = None
    _chat_memory_json_true: bool = PrivateAttr(default=False)

    @model_validator(mode="wrap")
    @classmethod
    def _remember_share_tools(cls, data: Any, handler: Any) -> "AgentPayload":
        model = handler(data)
        if isinstance(data, dict):
            model._share_tools_json_true = data.get("share_tools") is True
            model._expose_joule_json_true = data.get("expose_joule") is True
            model._channel_safe_json_true = data.get("channel_safe") is True
            model._chat_memory_json_true = data.get("chat_memory") is True
        return model

    @field_validator("result_schema")
    @classmethod
    def _check_result_schema(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        # The function storage calls: neither accepts what the other refuses.
        # Its text names the rule, never a value of the schema.
        return check_result_schema(v)

    @field_validator("invoke_limits")
    @classmethod
    def _check_invoke_limits(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return clean_limits(v)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        # " Foo Bar" and "Foo Bar" are one delegation tool to the registry
        # but two rows to the unique constraint; strip before either sees it.
        v = v.strip()
        if not v:
            raise ValueError("name must not be blank")
        return v

    @field_validator("api_slug")
    @classmethod
    def _validate_slug(cls, v: str) -> str:
        # A 422 naming the field, rather than an unreachable run endpoint.
        return validate_api_slug(v) or ""

    @field_validator("skills")
    @classmethod
    def _clean_skills(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        for s in v:
            s = str(s).strip()
            if s and s not in cleaned:
                cleaned.append(s)
        return cleaned

    @field_validator("peers")
    @classmethod
    def _clean_peers(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        seen: set[str] = set()
        out: list[str] = []
        for p in v:
            p = str(p).strip()
            if p and p not in seen:
                seen.add(p)
                out.append(p)
        return out

    @field_validator("model_name")
    @classmethod
    def _clean_model_name(cls, v: str | None) -> str | None:
        # Deliberately no allowlist check here: see _unknown_model_note.
        if v is None:
            return None
        return v.strip()

    @field_validator("api_slug", mode="before")
    @classmethod
    def _slug_null_is_blank(cls, v: Any) -> Any:
        """Accept an explicit ``null`` slug as "no slug".

        ``AgentConfig.to_export`` emits ``"api_slug": null`` for every agent
        without one (the normal case -- a slug is only needed by expose_api),
        so without this an exported bundle re-imported verbatim 422s on the
        type, not on anything the operator can fix.
        """
        return "" if v is None else v

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_single_url(cls, data: Any) -> Any:
        """Accept legacy {mcp_url, auth_mode} singletons by converting to
        a single-entry mcp_servers list.
        """
        if not isinstance(data, dict):
            return data
        if data.get("mcp_servers"):
            return data
        legacy_url = data.get("mcp_url")
        if legacy_url:
            data = dict(data)
            data["mcp_servers"] = [
                {
                    "url": legacy_url,
                    "auth_mode": data.get("auth_mode") or AUTH_MODE_JWT,
                }
            ]
        return data

    @model_validator(mode="after")
    def _require_server(self) -> "AgentPayload":
        if not self.mcp_servers:
            raise ValueError("at least one mcp_servers entry is required")
        # Reject duplicates within a single agent
        urls = [s.url for s in self.mcp_servers]
        # Before the duplicate rule, so two OData entries get the message
        # that says what to do instead.
        if sum(1 for u in urls if _server_key(u) == BUILTIN_ODATA_URL) > 1:
            raise ValueError(ODATA_SINGLE_ENTRY_MESSAGE)
        if sum(1 for u in urls if _server_key(u) == BUILTIN_INA_URL) > 1:
            raise ValueError(INA_SINGLE_ENTRY_MESSAGE)
        # By server key, not by the string sent: the duplicate rule below
        # compares spellings, and storage stores every spelling of this URL
        # as the one entry (`prepare_servers`, which refuses this as well).
        if sum(1 for u in urls if _server_key(u) == BUILTIN_BITBUCKET_URL) > 1:
            raise ValueError(BITBUCKET_SINGLE_ENTRY_MESSAGE)
        if sum(1 for u in urls if _server_key(u) == BUILTIN_GIT_URL) > 1:
            raise ValueError(GIT_SINGLE_ENTRY_MESSAGE)
        if sum(1 for u in urls if _server_key(u) == BUILTIN_HANA_URL) > 1:
            raise ValueError(HANA_SINGLE_ENTRY_MESSAGE)
        if sum(1 for u in urls if _server_key(u) == BUILTIN_ARIBA_URL) > 1:
            raise ValueError(ARIBA_SINGLE_ENTRY_MESSAGE)
        # One reconcile entry, and its ARC-1 sibling in this very list on a
        # mode that acts as the tester (storage checks the same).
        check_reconcile_entries(self.to_servers_list())
        if len(set(urls)) != len(urls):
            raise ValueError("mcp_servers contains duplicate urls")
        return self

    @model_validator(mode="after")
    def _approver_is_not_chat_exposed(self) -> "AgentPayload":
        """An agent whose ``builtin:bitbucket`` entry approves is never
        exposed to chat (and so not to A2A, which talks to the same
        orchestrator): a user there chooses the prompt, and the approval is a
        technical user's that counts for merging. The scheduler run endpoint
        (``expose_api`` + ``api_slug``) and Run now use the stored run prompt
        and stay allowed. Create, update, import and the seed all validate
        this model; storage checks again and adds the peer rule, which needs
        the database (`agents.db.check_bitbucket_approver_reach`)."""
        if self.expose_chat is not False and bitbucket_approves(self.to_servers_list()):
            raise ValueError(BITBUCKET_APPROVER_CHAT_MESSAGE)
        # The invoke API's caller chooses the prompt as a chat user does.
        if self.expose_invoke is True and bitbucket_approves(self.to_servers_list()):
            raise ValueError(BITBUCKET_APPROVER_INVOKE_MESSAGE)
        # So does the user of SAP Joule.
        if self.expose_joule is True and bitbucket_approves(self.to_servers_list()):
            raise ValueError(BITBUCKET_APPROVER_JOULE_MESSAGE)
        return self

    @model_validator(mode="after")
    def _hana_reach(self) -> "AgentPayload":
        """An agent with a ``builtin:hana`` entry, with or without
        ``allow_select``, reads the database as a technical user with wide
        privileges (object source, users, grants, audit policies): never from
        the invoke API (R2a), from chat only at tier ``advanced`` (R2b). An
        absent ``expose_chat`` is true and an absent ``tier`` is not
        ``advanced`` (fail closed: both UIs always send the tier). The
        scheduler run endpoint and Run now stay allowed. Storage checks again
        and adds the peer rule (R2c), which needs the database
        (`agents.db.check_hana_reach`)."""
        if not has_hana_entry(self.to_servers_list()):
            return self
        if self.expose_invoke is True:
            raise ValueError(HANA_INVOKE_MESSAGE)
        if self.expose_joule is True and not hana_joule_allowed():
            raise ValueError(HANA_JOULE_MESSAGE)
        if self.expose_chat is not False and self.tier != "advanced":
            raise ValueError(HANA_CHAT_MESSAGE)
        return self

    def invoke_kwargs(self) -> dict[str, Any]:
        """``upsert_agent``'s invoke arguments for the keys the client sent.

        A key that is absent is left out, so ``upsert_agent`` keeps what is
        stored (KEEP): a client or bundle from before the invoke API must not
        switch it off or wipe a schema. ``expose_invoke`` is passed as the
        boolean it is (pydantic has already refused anything else)."""
        sent = self.model_fields_set
        out: dict[str, Any] = {}
        if "expose_invoke" in sent:
            out["expose_invoke"] = self.expose_invoke is True
        if "result_schema" in sent:
            out["result_schema"] = self.result_schema
        if "invoke_limits" in sent:
            out["invoke_limits"] = self.invoke_limits
        return out

    def joule_kwargs(self, *, strict: bool = False) -> dict[str, Any]:
        """``upsert_agent``'s ``expose_joule`` when the client sent the key;
        nothing (KEEP) otherwise, so an older client or bundle keeps what is
        stored. ``strict`` (the import and the seed): on only for the JSON
        boolean true of the body, not for what the lax bool accepts."""
        if "expose_joule" not in self.model_fields_set:
            return {}
        if strict:
            return {"expose_joule": self._expose_joule_json_true}
        return {"expose_joule": self.expose_joule is True}

    def tier_kwargs(self) -> dict[str, Any]:
        """``upsert_agent``'s ``tier`` when the client sent one; nothing
        (KEEP) otherwise, so an older client or bundle keeps the tier."""
        return {"tier": self.tier} if self.tier is not None else {}

    def share_tools_kwargs(self, *, strict: bool = False) -> dict[str, Any]:
        """Nothing, always (KEEP): since the connector library (2.66.0) the
        column is derived from the ``agent_tools`` entries of the catalogue
        (`agents.connectors.store.sync_share_tools`), and the key a client
        or a bundle sends is accepted and ignored. An old bundle's ``true``
        is read by the import (`shares_in_old_bundle`)."""
        return {}

    def shares_in_old_bundle(self) -> bool:
        """The body held ``share_tools`` as the JSON boolean ``true``: an
        import offers such an agent as a connector when no entry does
        (`agents.connectors.bundle.offer_old_sharers`)."""
        return self._share_tools_json_true

    def channel_safe_kwargs(self, *, strict: bool = False) -> dict[str, Any]:
        """``upsert_agent``'s ``channel_safe`` when the client sent one;
        nothing (KEEP) otherwise. ``strict`` (the import and the seed): on
        only for the JSON boolean true of the body."""
        if self.channel_safe is None:
            return {}
        if strict:
            return {"channel_safe": self._channel_safe_json_true}
        return {"channel_safe": self.channel_safe is True}

    def chat_memory_kwargs(self, *, strict: bool = False) -> dict[str, Any]:
        """``upsert_agent``'s ``chat_memory`` when the client sent one;
        nothing (KEEP: the stored value, ON for a new row) otherwise.
        ``strict`` (the import and the seed): on only for the JSON boolean
        true of the body."""
        if self.chat_memory is None:
            return {}
        if strict:
            return {"chat_memory": self._chat_memory_json_true}
        return {"chat_memory": self.chat_memory is True}

    def to_servers_list(self) -> list[dict[str, Any]]:
        return _servers_list(self.mcp_servers)


def _servers_list(servers: list[Any]) -> list[dict[str, Any]]:
    """The storage form of validated ``McpServerPayload`` entries (url,
    auth mode and the oauth block where the mode has one)."""
    out: list[dict[str, Any]] = []
    for s in servers:
        entry: dict[str, Any] = {"url": s.url, "auth_mode": s.auth_mode}
        # builtin:reconcile is the one entry on auth_mode=none whose block
        # reaches storage from here: it holds the link to the agent's ARC-1
        # entry, not a credential (checked by `_validate_oauth`).
        carries_block = s.auth_mode in OAUTH_CONFIG_MODES or (
            s.auth_mode == AUTH_MODE_NONE and _server_key(s.url) == BUILTIN_RECONCILE_URL
        )
        if carries_block and s.oauth is not None:
            entry["oauth"] = s.oauth.to_config()
        out.append(entry)
    return out


class OrchestratorPayload(BaseModel):
    instructions: str = Field(min_length=1)


class ModelPayload(BaseModel):
    model_name: str = Field(min_length=1, max_length=128)

    @field_validator("model_name")
    @classmethod
    def _validate(cls, v: str) -> str:
        v = v.strip()
        allowed = available_models()
        if allowed and v not in allowed:
            raise ValueError(f"model_name must be one of {allowed}")
        return v


class WorkflowBranchPayload(BaseModel):
    key: str = Field(min_length=1, max_length=64)
    description: str = ""
    position: int = 1


class WorkflowStepPayload(BaseModel):
    branch_key: str | None = None
    position: int
    # Blank is legal for a non-agent kind; validate_workflow_parts requires a
    # real, enabled agent when kind is "agent" and says which step is wrong.
    agent_name: str = Field(default="", max_length=64)
    instructions: str = ""
    fan_out: bool = False
    # Bounded like the workflow's own timeout below: 0 would make every run of
    # this step fail instantly at asyncio.wait_for, and a step outliving the
    # whole run's budget can only ever be killed by the run timeout.
    step_timeout_seconds: int = Field(default=600, ge=10, le=1800)
    # --- step kinds ---
    # "agent", "approval" or one of agents.step_kinds.DETERMINISTIC_KINDS. Checked by
    # validate_workflow_parts rather than a Literal here, so the 400/422 names
    # the step position instead of a pydantic location path.
    kind: str = Field(default="agent", max_length=16)
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("agent_name", "kind", mode="before")
    @classmethod
    def _null_is_blank(cls, v: Any) -> Any:
        return "" if v is None else v

    @field_validator("config", mode="before")
    @classmethod
    def _null_config_is_empty(cls, v: Any) -> Any:
        return {} if v is None else v


class WorkflowPayload(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    description: str = ""
    api_slug: str = ""
    run_as_principal: str = ""
    # Bounds mirror AgentPayload.run_timeout_seconds: one day at most (2.57.0;
    # it was 1800 before). The BTP scheduler's async timeout defaults to 30
    # minutes, so a scheduled run longer than that is reported failed by the
    # scheduler while it still works unless the job's own async timeout is
    # raised as well; a Run now is not affected. The step timeout keeps its
    # 1800s ceiling. 0 (or any value below the floor) would make every run
    # fail instantly at asyncio.wait_for.
    run_timeout_seconds: int = Field(default=1800, ge=60, le=WORKFLOW_RUN_TIMEOUT_MAX)
    skip_seen_items: bool = True
    # Each parallel item invokes agents against the same target systems and
    # the same model quota; an unbounded value is a self-inflicted overload.
    max_parallel_items: int = Field(default=1, ge=1, le=20)
    on_unknown_branch: str = "fail"
    enabled: bool = True
    branches: list[WorkflowBranchPayload] = Field(default_factory=list)
    steps: list[WorkflowStepPayload] = Field(default_factory=list)

    @field_validator("api_slug", mode="before")
    @classmethod
    def _slug_null_is_blank(cls, v: Any) -> Any:
        """Accept an explicit ``null`` slug as "no slug".

        Same reason as AgentPayload's: ``Workflow.to_export`` emits
        ``"api_slug": null`` for every workflow without one, so without this
        an exported bundle re-imported verbatim 422s on the type.
        """
        return "" if v is None else v

    @field_validator("api_slug")
    @classmethod
    def _validate_slug(cls, v: str) -> str:
        return validate_api_slug(v) or ""


class ImportPayload(BaseModel):
    orchestrator_instructions: str | None = None
    skills: list[SkillPayload] = Field(default_factory=list)
    agents: list[AgentPayload] = Field(default_factory=list)
    workflows: list[WorkflowPayload] = Field(default_factory=list)
    # The OData catalogue, one `ODataService.to_export()` per service.
    # Deliberately untyped: a declared `list[ODataServicePayload]` would be
    # validated by FastAPI, whose 422 echoes each refused `input`, and a
    # catalogue field (a path, a destination name) is where a URL with a
    # credential in it gets pasted by mistake. `_import_odata_services`
    # validates every entry and reports field names and rules only.
    # None / absent / [] all mean "this bundle carries no catalogue".
    odata_services: Any = None
    # The InA queries, one `InaQuery.to_export()` each; untyped for the same
    # reason (`_import_ina_queries`). None / absent / [] carry none.
    ina_queries: Any = None
    # The connector catalogue, one `agents.connectors.store.to_export` each;
    # untyped for the same reason (`agents.connectors.bundle`).
    connectors: Any = None
    # if true, delete agents/skills/workflows/OData services/InA queries/
    # connectors not in the import
    replace: bool = False


# ---------------------------------------------------------------------------
# Router setup
# ---------------------------------------------------------------------------
router = APIRouter(prefix="/admin", tags=["admin"])


# ---------------------------------------------------------------------------
# Page routes
# ---------------------------------------------------------------------------
# The admin is the SAPUI5 app (`ui5-admin/`). Behind the approuter `/admin/`
# is served from the HTML5 Application Repository and never reaches this
# backend; these two routes only answer someone who reaches the backend
# directly (a local `python app.py`, the backend's own route).
ADMIN_HINT_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Agent administration</title>
</head>
<body>
<h1>Agent administration</h1>
<p>The admin is a SAPUI5 app. Behind the approuter it is served at /admin/
(and, for old bookmarks, at /ui5admin/).</p>
<p>Local development: run <code>npm start</code> in <code>ui5-admin/</code>.
It serves the app with <code>ui5 serve</code> and sends its backend calls
to this server's admin API at http://127.0.0.1:7932/admin/api.</p>
<p><a href="/">Back to the chat</a></p>
</body>
</html>
"""


@router.get("", include_in_schema=False, dependencies=[Depends(require_admin)])
async def admin_page_redirect() -> Response:
    """The address people use. The Location is relative and fixed, so the
    browser stays on the approuter's host and nothing of the request (its
    query included) is carried over."""
    return Response(status_code=307, headers={"Location": "/admin/"})


@router.get("/", include_in_schema=False, dependencies=[Depends(require_admin)])
async def admin_page_hint() -> HTMLResponse:
    """A fixed page: no template, no script, nothing of the request echoed."""
    return HTMLResponse(ADMIN_HINT_PAGE, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Agents CRUD
# ---------------------------------------------------------------------------
def _or_keep(value: Any) -> Any:
    """Translate an AgentPayload "not sent" (None) into upsert_agent's KEEP."""
    return KEEP if value is None else value


# --- deep agents ---
def _deep_json_or_keep(deep: DeepConfig | None) -> Any:
    """upsert_agent's ``deep_json`` for a payload: KEEP when the client sent
    no ``deep`` key; otherwise the JSON to store (None when it is all
    defaults, so an explicit reset clears the column)."""
    return KEEP if deep is None else dump_deep_config(deep)


def _unknown_model_note(agent_name: str, model_name: str | None) -> str | None:
    """Warn -- never reject -- when an override names an unavailable model.

    ``available_models()`` is not authoritative: it is an env override, else
    a live AI Core query, else a small static fallback. During an AI Core
    outage it shrinks to a handful of names, so rejecting on it would make an
    already-configured override unsaveable; and on import it would fail a
    whole bundle over one landscape-specific name -- the same property that
    keeps ``run_as_principal`` out of exports entirely. An override that
    cannot be loaded already degrades safely at build time in
    ``registry._model_for``, which falls back to the active model and logs.
    So this records the mismatch instead of blocking the write.
    """
    if not model_name:
        return None
    allowed = available_models()
    if allowed and model_name in allowed:
        return None
    note = (
        f"Agent {agent_name!r}: model {model_name!r} is not among this "
        f"landscape's available models; the agent will fall back to the "
        f"active model until that deployment exists."
    )
    logger.warning("%s", note)
    return note


@router.get("/api/agents", dependencies=[Depends(require_admin)])
async def api_list_agents() -> list[dict[str, Any]]:
    async with SessionLocal() as session:
        rows = await list_agents(session)
        # `share_tools` is the derived column; `offered_as` names the enabled
        # agent_tools entries behind it (agents/connectors/agent_links.py).
        offered = await offered_as_map(session)
        return [{**r.to_dict(), "offered_as": offered.get(r.name, [])} for r in rows]


async def _agent_answer(session: Any, row: Any) -> dict[str, Any]:
    """An agent as the admin API answers it: ``to_dict`` plus ``offered_as``."""
    offered = await offered_as_map(session)
    return {**row.to_dict(), "offered_as": offered.get(row.name, [])}


@router.post(
    "/api/agents",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
async def api_create_agent(payload: AgentPayload) -> dict[str, Any]:
    """Create an agent (or replace the one of that name: ``upsert_agent``).

    The answer is the agent plus ``reloaded`` and ``reload_failed``, both
    always present: see `_reload_after_agent_change`.
    """
    async with SessionLocal() as session:
        from agents.db import get_agent_by_name

        known = await get_agent_by_name(session, payload.name)
        before = _entry_signature(
            known.mcp_servers if known is not None else [], known is None or known.enabled
        )
        try:
            row = await upsert_agent(
                session,
                name=payload.name,
                description=payload.description,
                instructions=payload.instructions,
                mcp_servers=payload.to_servers_list(),
                skills=payload.skills,
                peers=_or_keep(payload.peers),
                enabled=payload.enabled,
                expose_chat=payload.expose_chat,
                expose_api=payload.expose_api,
                api_slug=payload.api_slug,
                run_as_principal=payload.run_as_principal,
                run_prompt=payload.run_prompt,
                run_timeout_seconds=payload.run_timeout_seconds,
                model_name=_or_keep(payload.model_name),
                deep_json=_deep_json_or_keep(payload.deep),
                **payload.invoke_kwargs(),
                **payload.tier_kwargs(),
                **payload.share_tools_kwargs(),
                **payload.joule_kwargs(),
                **payload.channel_safe_kwargs(),
                **payload.chat_memory_kwargs(),
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        _unknown_model_note(payload.name, payload.model_name)
        answer = await _agent_answer(session, row)
        after = _entry_signature(row.mcp_servers, row.enabled)
    _push_agents_to_register()
    answer.update(await _reload_after_agent_change(before, after, f"agent '{payload.name}' saved"))
    return answer


def _push_agents_to_register() -> None:
    """Ask the agent register for a push of the agent list.

    Called only AFTER the commit of a save, delete or import (the push reads
    the committed rows), never awaited: ``request_push`` is synchronous and a
    no-op while the integration is off. Nothing it does may fail the save.
    """
    try:
        from agents.nexus import register as nexus_register

        nexus_register.request_push()
    except Exception as e:  # noqa: BLE001 - the text of an error is never logged
        logger.warning("agent register: push request failed (%s)", type(e).__name__)


async def _reevaluate_agent_register() -> None:
    """Admin Reload / Restart: re-evaluate the register switch ("I fixed it").

    Never raises (the lifecycle's own contract; guarded again here)."""
    try:
        from agents.nexus import lifecycle as nexus_lifecycle

        await nexus_lifecycle.reevaluate()
    except Exception as e:  # noqa: BLE001
        logger.warning("agent register: re-evaluation failed (%s)", type(e).__name__)


def _entry_signature(servers: Any, enabled: Any = True) -> list[Any]:
    """What an agent's ``builtin:odata``, ``builtin:ina``, ``builtin:bitbucket``,
    ``builtin:git``, ``builtin:hana``, ``builtin:reconcile``,
    ``builtin:sharepoint`` and ``builtin:ariba`` entries (OData, InA, Bitbucket,
    Git, HANA, reconcile, the SharePoint upload folder, the Ariba event pins)
    let it do. Never a credential. ``[]`` for an agent with
    none of these entries. Every agent save rebuilds the running agents
    anyway (`_reload_after_agent_change`); the signature before and after a
    save decides whether the data catalogue graph is rebuilt too
    (`_catalogue_part`).

    Per OData entry the attached services (sorted) and whether it may write;
    order-free, so a save that only reorders is no change; per InA entry its
    queries (sorted) the same way, under ``builtin:ina``. Per Bitbucket
    entry the block as it is stored (`agents.bitbucket_config.clean_entry`:
    destination, workspace, repositories, branch and the three switches), so
    a block that only says its defaults out loud is no change either. A
    stored block the toolset would refuse (a row no gate has seen) gives no
    tool; it is compared as it stands, so repairing it reloads.

    Also ``[]`` for an agent that is not ``enabled``: the registry builds no
    such agent, so switching it off closes its access like removing the
    entry does (and switching it on opens it), and the save reloads."""
    if not enabled:
        return []
    servers = servers if isinstance(servers, list) else []
    odata = []
    for block in odata_entries(servers):
        services = block.get("services")
        names = sorted({n for n in services if isinstance(n, str)}) if isinstance(
            services, list
        ) else []
        odata.append((tuple(names), block.get("allow_write") is True))
    bitbucket = []
    for server in servers:
        if not isinstance(server, dict) or _server_key(server.get("url")) != BUILTIN_BITBUCKET_URL:
            continue
        block = server.get("oauth")
        try:
            if server.get("auth_mode") != AUTH_MODE_DESTINATION:
                raise ValueError("not a destination entry")
            stored = clean_bitbucket_entry(block)
        except ValueError:
            stored = {"refused": [server.get("auth_mode"), block]}
        bitbucket.append(
            (BUILTIN_BITBUCKET_URL, json.dumps(stored, sort_keys=True, default=str))
        )
    # A ``builtin:git`` entry the same way: repositories, branches and the two
    # switches are read from the build, so unticking "Allow pushing" must not
    # wait for a manual reload either (addendum h).
    git = []
    for server in servers:
        if not isinstance(server, dict) or _server_key(server.get("url")) != BUILTIN_GIT_URL:
            continue
        block = server.get("oauth")
        try:
            if server.get("auth_mode") != AUTH_MODE_DESTINATION:
                raise ValueError("not a destination entry")
            stored = clean_git_entry(block)
            # The cleaner keeps a default that was spelled out; the build does
            # not care, so neither does the signature.
            stored.setdefault("base_branch", git_config.DEFAULT_BASE_BRANCH)
            stored.setdefault("branch_prefix", git_config.DEFAULT_BRANCH_PREFIX)
        except ValueError:
            stored = {"refused": [server.get("auth_mode"), block]}
        git.append((BUILTIN_GIT_URL, json.dumps(stored, sort_keys=True, default=str)))
    # A ``builtin:hana`` entry the same way, read as the toolset reads it
    # (`agents.hana.config.pins_of`): the systems, Allow SELECT and
    # ``allow_select_all`` come from the build, so an unticked "Allow SELECT"
    # or a free SELECT switched off, a system taken out or a
    # changed destination must not wait for a manual reload. Systems sorted
    # by name: an edit that only reorders them is no change.
    hana = []
    for server in servers:
        if not isinstance(server, dict) or _server_key(server.get("url")) != BUILTIN_HANA_URL:
            continue
        block = server.get("oauth")
        try:
            if server.get("auth_mode") != AUTH_MODE_DESTINATION:
                raise ValueError("not a destination entry")
            pins = hana_pins_of(block)
            stored: Any = {"systems": sorted(pins.systems),
                           "allow_select": pins.allow_select,
                           "allow_select_all": pins.allow_select_all}
        except ValueError:
            stored = {"refused": [server.get("auth_mode"), block]}
        hana.append((BUILTIN_HANA_URL, json.dumps(stored, sort_keys=True, default=str)))
    # The queries an agent may run are read from the build as well: one taken
    # out of the entry must not stay runnable until a manual reload.
    ina = []
    for block in ina_entries(servers):
        queries = block.get("queries")
        names = sorted({n for n in queries if isinstance(n, str)}) if isinstance(
            queries, list
        ) else []
        ina.append((BUILTIN_INA_URL, tuple(names)))
    # A ``builtin:reconcile`` entry's config is read from the build too: a
    # changed ARC-1 target must not keep the old one until a manual reload.
    # The ARC-1 sibling itself is looked up at call time, so its URL is enough.
    reconcile = []
    for server in servers:
        if not isinstance(server, dict) or _server_key(server.get("url")) != BUILTIN_RECONCILE_URL:
            continue
        block = server.get("oauth")
        block = block if isinstance(block, dict) else {}
        reconcile.append(("reconcile", *(
            "" if block.get(k) is None else str(block.get(k))
            for k in ("arc1_server", "target", "batch_size", "mismatch_cap")
        )))
    # A ``builtin:sharepoint`` entry's upload folder and its switch, the
    # documents folder and the register, read as the toolset reads them
    # (`agents.sharepoint_views`): a switched-off upload must not stay open
    # until a manual reload. A false switch is the same as none.
    sharepoint = []
    for server in servers:
        if not isinstance(server, dict) \
                or _server_key(server.get("url")) != BUILTIN_SHAREPOINT_URL:
            continue
        block = server.get("oauth")
        try:
            cfg = block if isinstance(block, dict) else {}
            register = register_config(cfg)
            upload: Any = [
                *upload_config(cfg), documents_folder_of(cfg),
                register_stored(register) if register is not None else None,
            ]
        except ValueError:
            # A fixed marker: the block of an app_only entry holds its
            # client secret, which has no place in a signature.
            upload = "refused"
        sharepoint.append(
            (BUILTIN_SHAREPOINT_URL, json.dumps(upload, sort_keys=True, default=str))
        )
    # A ``builtin:ariba`` entry's event type / status pins, read as the
    # toolset reads them (`agents.ariba_filter.pins_of`), sorted: a pin taken
    # off must not stay in force until a manual reload. Pins only, never the
    # destination or anything else of the block; a refused block is a marker.
    ariba = []
    for server in servers:
        if not isinstance(server, dict) or _server_key(server.get("url")) != BUILTIN_ARIBA_URL:
            continue
        try:
            stored = ariba_pins_of(server.get("oauth")).stored()
            pins: Any = {k: sorted(v) for k, v in stored.items()}
        except ValueError:
            pins = "refused"
        ariba.append((BUILTIN_ARIBA_URL, json.dumps(pins, sort_keys=True)))
    return (sorted(odata) + sorted(bitbucket) + sorted(git) + sorted(hana) + sorted(ina)
            + sorted(reconcile) + sorted(sharepoint) + sorted(ariba))


async def _reload_after_agent_change(before: Any, after: Any, what: str) -> dict[str, bool]:
    """``{reloaded, reload_failed}`` of a successful agent create, update or
    delete, called once per request after the commit.

    A run takes its specialist from the running build, so every agent save
    rebuilds the registry at once: a new or renamed agent
    must be runnable (the web chat offers it right away), and a closed write,
    approval or data source (an agent's ``builtin:odata``,
    ``builtin:bitbucket``, ... entry, `_entry_signature`) must not stay open
    until somebody presses Reload. The data catalogue graph is rebuilt only
    when the agent's catalogue sources changed (``before`` / ``after`` are
    the `_entry_signature` of the row before and after the change).

    Nothing is reloaded while no build exists (``reloaded: false``); a
    rebuild that fails after the commit is answered ``reload_failed: true``,
    never a 500 (`agents.odata.admin_routes.reload_running_agents`, which
    logs the exception class only). The reload reaches only the app instance
    that served the request.
    """
    outcome = await reload_running_agents(what)
    await _rebuild_data_catalog(before, after, what)
    return outcome


async def _rebuild_data_catalog(before: Any, after: Any, what: str) -> None:
    """Bring the data catalogue graph up to date when an agent's
    ``builtin:odata`` services or ``builtin:ina`` queries changed
    (``agents.data_catalog``): the graph holds only sources an enabled agent
    attaches. Never raises."""
    if _catalogue_part(before) == _catalogue_part(after):
        return
    from agents.data_catalog.importer import rebuild_safely

    await rebuild_safely(None, what=what)


def _catalogue_part(signature: Any) -> list[Any]:
    """The items of an `_entry_signature` that name data catalogue sources:
    the OData ones (a tuple of services first) and the InA ones."""
    return [
        s for s in signature
        if s and (isinstance(s[0], tuple) or s[0] == BUILTIN_INA_URL)
    ]


@router.get("/api/agents/{agent_id}", dependencies=[Depends(require_admin)])
async def api_get_agent(agent_id: int) -> dict[str, Any]:
    async with SessionLocal() as session:
        row = await get_agent(session, agent_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Agent not found")
        return await _agent_answer(session, row)


@router.put("/api/agents/{agent_id}", dependencies=[Depends(require_admin)])
async def api_update_agent(agent_id: int, payload: AgentPayload) -> dict[str, Any]:
    async with SessionLocal() as session:
        row = await get_agent(session, agent_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Agent not found")
        old_name = row.name
        renamed = old_name != payload.name
        odata_before = _entry_signature(row.mcp_servers, row.enabled)
        if renamed:
            # Check uniqueness of new name
            from agents.db import get_agent_by_name

            clash = await get_agent_by_name(session, payload.name)
            if clash and clash.id != agent_id:
                raise HTTPException(
                    status_code=409, detail=f"Agent name '{payload.name}' already exists"
                )
        # The switch as the row will hold it: the payload's when it carries
        # one, else the stored one (an older client keeps it).
        invoke = payload.invoke_kwargs()
        invoke_on = invoke.get("expose_invoke", bool(row.expose_invoke))
        share_on = payload.share_tools_kwargs().get("share_tools", bool(row.share_tools))
        joule_on = payload.joule_kwargs().get("expose_joule", bool(row.expose_joule))
        channel_safe_on = payload.channel_safe_kwargs().get(
            "channel_safe", bool(row.channel_safe))
        chat_memory_on = payload.chat_memory_kwargs().get(
            "chat_memory", bool(row.chat_memory))
        try:
            primary, extras, primary_oauth_json = prepare_servers(
                payload.to_servers_list(), row
            )
            # `upsert_agent` does this for every other writer; this route
            # writes the row itself. Same session as the commit below, and
            # on the prepared entries: the ones the row is given further
            # down, not a second reading of the payload.
            prepared = prepared_server_list(primary, extras, primary_oauth_json)
            await check_odata_services(session, prepared)
            await check_ina_queries(session, prepared)
            # First for an agent the connector catalogue offers, so the
            # refusal names the connector (the share_tools column the checks
            # below read is its mirror).
            await check_connector_reach(
                session,
                name=payload.name,
                stored_name=old_name,
                servers=prepared,
                tier=payload.tier if payload.tier is not None else (row.tier or "basic"),
            )
            # As `upsert_agent` does. The other agents' peer lists still hold
            # the old name here: the rename below rewrites them.
            await check_bitbucket_approver_reach(
                session,
                name=payload.name,
                stored_name=old_name,
                servers=prepared_server_list(primary, extras, primary_oauth_json),
                expose_chat=payload.expose_chat,
                peers=list(row.peers) if payload.peers is None else payload.peers,
                expose_invoke=invoke_on,
                share_tools=share_on,
                expose_joule=joule_on,
            )
            # The builtin:hana rules on the tier the row will hold (an absent
            # tier keeps the stored one).
            await check_hana_reach(
                session,
                name=payload.name,
                stored_name=old_name,
                servers=prepared_server_list(primary, extras, primary_oauth_json),
                expose_chat=payload.expose_chat,
                tier=payload.tier if payload.tier is not None else (row.tier or "basic"),
                peers=list(row.peers) if payload.peers is None else payload.peers,
                expose_invoke=invoke_on,
                share_tools=share_on,
                expose_joule=joule_on,
            )
            skills_json = await normalize_skills_json(session, payload.skills)

            slug = validate_api_slug(payload.api_slug)
            if slug:
                clash = await get_agent_by_slug(session, slug)
                if clash is not None and clash.id != agent_id:
                    raise ValueError(
                        f"api_slug {slug!r} is already used by agent {clash.name!r}"
                    )
            if payload.expose_api and not slug:
                raise ValueError("expose_api requires an api_slug")
            if invoke_on and not slug:
                raise ValueError("expose_invoke requires an api_slug")
            if joule_on and not slug:
                raise ValueError("expose_joule requires an api_slug")
            if payload.enabled:
                await check_delegation_name_collision(
                    session, payload.name, exclude_id=agent_id
                )
            if row.enabled and not payload.enabled:
                # Disabling drops the agent from the build: peer tools vanish
                # with a log line and workflow steps fail at trigger time.
                # Refuse while anything enabled still depends on it.
                peers, wfs = await agent_referrers(session, old_name)
                if peers or wfs:
                    raise ValueError(
                        f"cannot disable agent {old_name!r}: it is "
                        f"{describe_referrers(peers, wfs)}. Remove those "
                        "references first."
                    )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        if renamed:
            # Keep peer lists and workflow steps pointing at the renamed agent
            await rename_agent_references(session, old_name, payload.name)
            # ... and the connector catalogue's agent_tools entries.
            await rename_agent_in_connectors(
                session, old_name, payload.name, principal=current_principal.get(None))
        row.name = payload.name
        row.description = payload.description
        row.instructions = payload.instructions
        row.mcp_url = primary["url"]
        row.auth_mode = primary["auth_mode"]
        row.extra_servers_json = json.dumps(extras) if extras else None
        row.oauth_json = primary_oauth_json
        row.skills_json = skills_json
        row.enabled = 1 if payload.enabled else 0
        row.expose_chat = 1 if payload.expose_chat else 0
        row.expose_api = 1 if payload.expose_api else 0
        row.api_slug = slug
        row.run_as_principal = payload.run_as_principal.strip() or None
        row.run_prompt = payload.run_prompt.strip() or None
        row.run_timeout_seconds = payload.run_timeout_seconds
        # None means the client carries no such field (an older client or
        # bundle), so the stored value stays; "" / [] still clear it.
        if payload.model_name is not None:
            row.model_name = payload.model_name.strip() or None
        if payload.peers is not None:
            row.peers_json = json.dumps(payload.peers) if payload.peers else None
        # --- deep agents ---
        if payload.deep is not None:
            row.deep_json = dump_deep_config(payload.deep)
        # --- access tier --- absent keeps; the orchestrator's gate reads the
        # tier of the build, so it applies at the next reload, as
        # expose_chat does.
        if payload.tier is not None:
            row.tier = payload.tier
        # --- tools usable by personal agents --- read by the next build
        # (`BuildResult.shared_toolsets`); a personal agent's turn re-reads the
        # row, so switching it off applies to the next turn.
        row.share_tools = 1 if share_on else 0
        # --- invoke API --- No registry reload for these: the invoke route
        # reads the row on every call (`agents.invoke.invoke_agent`). The
        # schema and limits were checked (and the limits cleaned) by the
        # payload's validators, the functions storage uses.
        row.expose_invoke = 1 if invoke_on else 0
        # --- SAP Joule --- read per request like the invoke switch.
        row.expose_joule = 1 if joule_on else 0
        # --- team channels --- read by the channel runner per turn.
        row.channel_safe = 1 if channel_safe_on else 0
        # --- agent memory --- read by the web chat turn (no reload needed).
        row.chat_memory = 1 if chat_memory_on else 0
        if "result_schema" in invoke:
            schema = invoke["result_schema"]
            row.result_schema_json = json.dumps(schema) if schema is not None else None
        if "invoke_limits" in invoke:
            limits = invoke["invoke_limits"]
            row.invoke_limits_json = json.dumps(limits) if limits is not None else None
        await session.commit()
        await session.refresh(row)
        _unknown_model_note(payload.name, payload.model_name)
        answer = await _agent_answer(session, row)
        odata_after = _entry_signature(row.mcp_servers, row.enabled)
    _push_agents_to_register()
    # `reloaded` / `reload_failed`, always present: `_reload_after_agent_change`.
    answer.update(
        await _reload_after_agent_change(
            odata_before, odata_after, f"agent '{payload.name}' saved"
        )
    )
    return answer


@router.delete(
    "/api/agents/{agent_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_admin)],
)
async def api_delete_agent(
    agent_id: int,
    response: Response,
    force: bool = Query(
        default=False,
        description="Also strip the agent from other agents' peer lists. A "
        "workflow step naming it still blocks the delete.",
    ),
) -> None:
    """Delete an agent nothing depends on.

    409 while an enabled agent lists it as a peer or an enabled workflow step
    names it, because deleting anyway would break those quietly (the registry
    logs and drops the peer tool; the workflow fails its preflight at
    trigger time). ``?force=true`` removes the peer references in the same
    transaction; a workflow step is never edited behind the operator's back,
    so it has to be changed first.

    The agent is taken out of the running build at once
    (`_reload_after_agent_change`). The 204 has no body: the
    outcome is in the headers ``X-OData-Reloaded`` and
    ``X-OData-Reload-Failed`` (``true`` / ``false``), always present.
    """
    async with SessionLocal() as session:
        row = await get_agent(session, agent_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Agent not found")
        # An agent_tools entry is never changed behind the admin's back,
        # `?force=true` or not (agents/connectors/agent_links.py).
        offering = await connectors_naming(session, row.name)
        if offering:
            raise HTTPException(status_code=409, detail=naming_refusal(row.name, offering))
        peers, wfs = await agent_referrers(session, row.name)
        if wfs or (peers and not force):
            hint = (
                " Edit those workflow steps first."
                if wfs
                else " Repeat with ?force=true to remove the peer references."
            )
            raise HTTPException(
                status_code=409,
                detail=f"Agent {row.name!r} is still referenced: "
                f"{describe_referrers(peers, wfs)}.{hint}",
            )
        # Strip stale peer entries (including those on disabled agents) in
        # the same transaction as the delete; delete_agent commits.
        name = row.name
        odata_before = _entry_signature(row.mcp_servers, row.enabled)
        await rename_agent_references(session, row.name, None)
        await delete_agent(session, agent_id)
    _push_agents_to_register()
    outcome = await _reload_after_agent_change(odata_before, [], f"agent '{name}' deleted")
    _reload_headers(response, outcome)


def _reload_headers(response: Response, outcome: dict[str, bool]) -> None:
    """The reload outcome of a 204 (no body): ``X-OData-Reloaded`` and
    ``X-OData-Reload-Failed``, ``true`` / ``false``, always both. The names
    are the catalogue routes' (the first deletes that reloaded) and are
    kept for every delete that reloads, so a client reads one pair."""
    response.headers["X-OData-Reloaded"] = str(outcome["reloaded"]).lower()
    response.headers["X-OData-Reload-Failed"] = str(outcome["reload_failed"]).lower()


# ---------------------------------------------------------------------------
# Identity helpers for run-as configuration
# ---------------------------------------------------------------------------
@router.get("/api/whoami")
async def api_whoami(payload: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    """The caller's own principal, so the admin UI can offer it for run-as.

    ``run_as_principal`` stores the opaque XSUAA principal (``user_uuid`` /
    ``sub``), which nobody can recall or type. Without the UI handing it over,
    the field is unusable: an admin naturally types an email address, which
    matches no row in the token store, and every run then fails claiming the
    service account needs re-authorization.
    """
    label = payload.get("email") or payload.get("user_name") or ""
    return {"principal": current_principal.get() or "", "label": str(label)}


@router.get("/api/credential-health", dependencies=[Depends(require_admin)])
async def api_credential_health() -> dict[str, Any]:
    """Whether the credentials scheduled runs depend on are still usable.

    Scheduled runs act as an agent's ``run_as_principal`` using a token that
    principal authorized once by hand. Refresh is lazy, so a token can lapse
    quietly between runs and the failure only shows up as a job that produced
    nothing at 03:00. The admin UI reads this to say so out loud instead.

    ``valid`` and ``refreshable`` are both healthy: the second only means the
    access token has expired and the stored refresh token will renew it on the
    next call, which is the normal steady state between runs.
    """
    from agents.oauth2 import scheduled_credentials, token_status_many

    entries = await scheduled_credentials()
    by_principal: dict[str, list[str]] = {}
    for e in entries:
        by_principal.setdefault(e["principal"], []).append(e["server_key"])

    statuses: dict[str, dict[str, tuple[str, Any]]] = {}
    for principal, keys in by_principal.items():
        try:
            statuses[principal] = await token_status_many(principal, keys)
        except Exception:  # noqa: BLE001 — a health check must not 500
            logger.warning(
                "Could not read token status for principal %s", principal, exc_info=True
            )
            statuses[principal] = {}

    problems: list[dict[str, Any]] = []
    for e in entries:
        state, expiry = statuses.get(e["principal"], {}).get(
            e["server_key"], ("unknown", None)
        )
        if state in ("valid", "refreshable"):
            continue
        problems.append({
            "agent": e["agent"],
            "server_key": e["server_key"],
            "principal": e["principal"],
            "token_state": state,
            "expires_at": expiry.isoformat() if expiry else None,
        })

    # Destination-mode servers hold no user token, so they are not among the
    # entries above; they are reported alongside, resolved with the app's
    # token, so a deleted or misconfigured destination shows up here rather
    # than as a failed run. See `_destination_health`.
    try:
        destinations = await _destination_health()
    except Exception:  # noqa: BLE001 — a health check must not 500
        logger.warning("Could not check destination health", exc_info=True)
        destinations = []

    return {
        "checked": len(entries),
        "healthy": len(entries) - len(problems),
        "problems": problems,
        "destinations": destinations,
    }


@router.get("/api/config", dependencies=[Depends(require_admin)])
async def api_config() -> dict[str, Any]:
    """Public host the UI5 admin needs for absolute OAuth sign-in links.

    `/oauth/login` and the OAuth callback live on the approuter host, outside
    the UI5 app's path. A relative link to them breaks the moment the app is
    served from a Work Zone site, so the app builds absolute URLs from this.

    Reports the same `current_base_url` the OAuth callback reads to build
    `redirect_uri` (`agents/oauth2.py`, `agents/oauth_routes.py`) — set once
    per request by `JWTBindingMiddleware` from `PUBLIC_BASE_URL` /
    `A2A_PUBLIC_URL` / the forwarded host headers, in that order — so the
    sign-in link and the callback can never disagree about the host.
    """
    return {"public_base_url": (current_base_url.get() or "").rstrip("/")}


@router.get("/api/agents/{agent_id}/credentials", dependencies=[Depends(require_admin)])
async def api_agent_credentials(
    agent_id: int, principal: str = Query(default="", max_length=255)
) -> list[dict[str, Any]]:
    """Per-MCP-server credential status for a principal, plus a sign-in link.

    Lets the agent form show whether the configured run-as identity actually
    holds a token for each oauth2 server *before* a run is triggered, instead
    of the mismatch surfacing hours later as a failed scheduled run.

    ``principal`` defaults to the agent's stored ``run_as_principal``.
    """
    from urllib.parse import quote

    from agents.oauth2 import normalize_mcp_url, token_status_many

    async with SessionLocal() as session:
        row = await get_agent(session, agent_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Agent not found")
        agent_name = row.name
        servers = row.mcp_servers
        stored_principal = row.run_as_principal

    who = (principal or "").strip() or (stored_principal or "")

    # One query for every server's token rather than one per server: the old
    # per-server `token_status` made opening an agent cost N sequential round
    # trips, which showed up as ~0.8-3.8s on this endpoint even with a warm
    # pool. A failure here is a database failure, which would have taken every
    # server's lookup down individually anyway, so the panel degrades to
    # "no token known" as a whole instead of per row.
    statuses: dict[str, tuple[str, Any]] = {}
    if who:
        keys = [
            normalize_mcp_url(str(spec.get("url") or ""))
            for spec in servers
            if str(spec.get("auth_mode") or "")
            in (AUTH_MODE_OAUTH2, AUTH_MODE_SESSION)
        ]
        try:
            statuses = await token_status_many(who, keys)
        except Exception:  # noqa: BLE001 — status display must not 500
            logger.warning(
                "Could not read token status for %s on %d server(s)",
                who, len(keys), exc_info=True,
            )

    out: list[dict[str, Any]] = []
    for spec in servers:
        url = str(spec.get("url") or "")
        auth_mode = str(spec.get("auth_mode") or "")
        needs_token = auth_mode in (AUTH_MODE_OAUTH2, AUTH_MODE_SESSION)
        has_token = False
        login_url = ""
        # "none" both for a server that needs no token and for one nobody has
        # signed into yet — the UI tells those apart by needs_token.
        state = "none"
        expires_at: str | None = None
        if needs_token:
            server_key = normalize_mcp_url(url)
            # Session mode has no authorization-code flow to send anyone
            # through: the cookie is written by POST /admin/api/sessions and
            # refreshed by scripts/sap_session.py, not by signing in here.
            # Advertising a login link for it would send an operator into a
            # flow that does not exist for this server.
            if auth_mode == AUTH_MODE_OAUTH2:
                login_url = (
                    f"/oauth/login?agent={quote(agent_name)}"
                    f"&server={quote(server_key, safe='')}"
                )
            if who and server_key in statuses:
                state, expiry = statuses[server_key]
                expires_at = expiry.isoformat() if expiry else None
                # Both states the live connection can use without an
                # interactive sign-in — the same rule has_usable_token
                # applies, kept in one place by deriving it here.
                has_token = state in ("valid", "refreshable")
        # An app-only or destination-backed server needs no user token, and
        # reporting has_token=False for it would render as "not connected"
        # forever with no way to fix it. It is connected by configuration, not
        # by anyone signing in.
        no_user_token = auth_mode in (AUTH_MODE_APP_ONLY, AUTH_MODE_DESTINATION)
        out.append({
            "url": url,
            "auth_mode": auth_mode,
            "needs_token": needs_token,
            "has_token": has_token or no_user_token,
            "login_url": login_url,
            "no_user_token": no_user_token,
            "token_state": "valid" if no_user_token else state,
            "expires_at": expires_at,
        })
    return out


@router.post("/api/sessions/{server_key:path}", dependencies=[Depends(require_admin)])
async def api_store_session(server_key: str, request: Request) -> dict[str, Any]:
    """Store a browser session cookie for a `session`-mode server.

    The response never echoes the cookie: it is a live credential, and an
    admin API that reflects one back has widened where it can leak to.

    The body is parsed by hand rather than declared as a ``SessionPayload``
    parameter: FastAPI's default 422 handler serializes
    ``pydantic.ValidationError.errors()`` verbatim, and that includes an
    ``input`` key holding the raw field value on a core-validation failure
    (e.g. a cookie over ``max_length`` -- entirely plausible for a real
    concatenated SAP session header). A ``SessionPayload`` parameter would
    reflect the cookie straight back in the error body, which is exactly the
    leak this docstring promises never happens. Reported errors carry only
    ``loc``/``msg``/``type``, never ``input``.
    """
    from agents.oauth2 import store_session_cookie
    from agents.sapnotedetail_tools import BUILTIN_SAPNOTEDETAIL_URL

    try:
        body = await request.json()
    except Exception as e:  # noqa: BLE001 - malformed JSON, not our business
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="body must be JSON",
        ) from e
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="body must be a JSON object",
        )
    try:
        payload = SessionPayload(**body)
    except ValidationError as e:
        # loc/msg/type only -- never `input`, which pydantic populates with
        # the raw field value (the cookie itself, on a length failure).
        detail = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
            for err in e.errors()
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=detail,
        ) from e

    key = server_key.strip().lower()
    if key != BUILTIN_SAPNOTEDETAIL_URL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{server_key!r} does not use a browser session",
        )

    who = (payload.principal or "").strip() or (current_principal.get() or "")
    if not who:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="no principal: pass one, or call this with a user token",
        )

    expires_at = await store_session_cookie(
        who, key, payload.cookie, payload.expires_in_hours
    )
    return {"server_key": key, "principal": who, "expires_at": expires_at.isoformat()}


# ---------------------------------------------------------------------------
# Runs (Run-now button + run listing)
# ---------------------------------------------------------------------------
@router.post(
    "/api/agents/{agent_id}/run",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_admin)],
)
async def api_run_now(agent_id: int) -> dict[str, str]:
    """Run-now button: same runner as the scheduler, no callback."""
    from agents.job_runner import RunRefused, start_run

    async with SessionLocal() as session:
        row = await get_agent(session, agent_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Agent not found")
    try:
        run_id = await start_run(
            row, trigger="manual", created_by=current_principal.get()
        )
    except RunRefused as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return {"run_id": run_id}


@router.get("/api/runs", dependencies=[Depends(require_admin)])
async def api_list_runs(
    agent_id: int | None = None,
    limit: int = Query(50, ge=1, le=500),
) -> list[dict[str, Any]]:
    from agents.db import list_job_runs

    async with SessionLocal() as session:
        rows = await list_job_runs(session, limit=limit, agent_id=agent_id)
        # The estimated cost of each run: one grouped ledger read per list.
        costs = await costs_for(session, "job", [r.id for r in rows])
        return [{**r.to_dict(), "cost": costs.get(r.id)} for r in rows]


@router.get("/api/runs/{run_id}", dependencies=[Depends(require_admin)])
async def api_get_run(run_id: str) -> dict[str, Any]:
    from agents.db import get_job_run

    async with SessionLocal() as session:
        row = await get_job_run(session, run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Run not found")
        data = row.to_dict()
        data["cost"] = (await costs_for(session, "job", [run_id])).get(run_id)
        data["report"] = row.report
        # A live run's activity is only in memory; a finished one's is stored.
        from agents.run_activity import live_activity

        data["activity"] = live_activity(run_id) or row.activity
        return data


@router.get("/api/runs/{run_id}/report.md", dependencies=[Depends(require_admin)])
async def api_get_run_markdown(run_id: str) -> PlainTextResponse:
    """The run's report as a downloadable .md file.

    Runs recorded before reports became markdown have no body_md; there is
    nothing to serve for those, so they 404 rather than returning an empty file.
    """
    from agents.db import get_job_run

    async with SessionLocal() as session:
        row = await get_job_run(session, run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Run not found")
        body = (row.report or {}).get("body_md")
        if not isinstance(body, str):
            raise HTTPException(status_code=404, detail="Run has no markdown report")
        return PlainTextResponse(
            body,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="run-{run_id}.md"'},
        )


# ---------------------------------------------------------------------------
# Skills CRUD
# ---------------------------------------------------------------------------
@router.get("/api/skills", dependencies=[Depends(require_admin)])
async def api_list_skills() -> list[dict[str, Any]]:
    async with SessionLocal() as session:
        rows = await list_skills(session)
        return [r.to_dict() for r in rows]


@router.post(
    "/api/skills",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
async def api_create_skill(payload: SkillPayload) -> dict[str, Any]:
    """Create a skill (or replace the one of that name). The answer adds
    ``reloaded`` / ``reload_failed``: every skill save rebuilds the running
    agents (`reload_running_agents`), since a specialist lists its skills
    from the build."""
    async with SessionLocal() as session:
        row = await upsert_skill(
            session,
            name=payload.name,
            description=payload.description,
            content=payload.content,
        )
        answer = row.to_dict()
    answer.update(await reload_running_agents(f"skill '{payload.name}' saved"))
    return answer


@router.get("/api/skills/{skill_id}", dependencies=[Depends(require_admin)])
async def api_get_skill(skill_id: int) -> dict[str, Any]:
    async with SessionLocal() as session:
        row = await get_skill(session, skill_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Skill not found")
        return row.to_dict()


@router.put("/api/skills/{skill_id}", dependencies=[Depends(require_admin)])
async def api_update_skill(skill_id: int, payload: SkillPayload) -> dict[str, Any]:
    async with SessionLocal() as session:
        row = await get_skill(session, skill_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Skill not found")
        if row.name != payload.name:
            clash = await get_skill_by_name(session, payload.name)
            if clash and clash.id != skill_id:
                raise HTTPException(
                    status_code=409, detail=f"Skill name '{payload.name}' already exists"
                )
            # Keep agent references pointing at the renamed skill
            await rename_skill_references(session, row.name, payload.name)
        row.name = payload.name
        row.description = payload.description
        row.content = payload.content
        await session.commit()
        await session.refresh(row)
        answer = row.to_dict()
    # A rename also changed the agents that attach it: one rebuild covers both.
    answer.update(await reload_running_agents(f"skill '{payload.name}' saved"))
    return answer


@router.delete(
    "/api/skills/{skill_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_admin)],
)
async def api_delete_skill(skill_id: int, response: Response) -> None:
    """Delete a skill and detach it from any agents that reference it, then
    rebuild the running agents once; the outcome is in the two headers of
    `_reload_headers`."""
    async with SessionLocal() as session:
        ok = await delete_skill(session, skill_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Skill not found")
    _reload_headers(response, await reload_running_agents(f"skill {skill_id} deleted"))


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------
async def _save_workflow(payload: WorkflowPayload, workflow_id: int | None):
    """Shared create/update body. ValueError from the DB layer is a 400.

    Every save-time rule lives in validate_workflow_parts, so surfacing its
    message verbatim is what tells an operator which step is wrong.
    """
    async with SessionLocal() as session:
        if workflow_id is not None:
            existing = await get_workflow(session, workflow_id)
            if existing is None:
                raise HTTPException(status_code=404, detail="Workflow not found")
            if existing.name != payload.name:
                clash = await get_workflow_by_name(session, payload.name)
                if clash is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Workflow name '{payload.name}' already exists",
                    )
                # Flush, not commit: upsert_workflow's own by-name lookup
                # below needs to see the rename within this transaction (it
                # is how it identifies "this is the same row" rather than
                # creating a second one), but nothing may become durable
                # until validate_workflow_parts, called inside
                # upsert_workflow, has actually accepted the save. If it
                # rejects the new branches/steps, the except block below
                # rolls this back -- otherwise a rejected save would still
                # rename the workflow out from under its unchanged, invalid
                # steps, and the operator would never know.
                existing.name = payload.name
                await session.flush()
        try:
            row = await upsert_workflow(
                session,
                name=payload.name,
                description=payload.description,
                api_slug=payload.api_slug,
                run_as_principal=payload.run_as_principal,
                run_timeout_seconds=payload.run_timeout_seconds,
                skip_seen_items=payload.skip_seen_items,
                max_parallel_items=payload.max_parallel_items,
                on_unknown_branch=payload.on_unknown_branch,
                enabled=payload.enabled,
                branches=[b.model_dump() for b in payload.branches],
                steps=[s.model_dump() for s in payload.steps],
            )
        except ValueError as e:
            await session.rollback()
            raise HTTPException(status_code=400, detail=str(e)) from e
        branches, steps = await get_workflow_parts(session, row.id)
        return {
            **row.to_dict(),
            "branches": [b.to_dict() for b in branches],
            "steps": [s.to_dict() for s in steps],
        }


@router.get("/api/workflows", dependencies=[Depends(require_admin)])
async def api_list_workflows() -> list[dict[str, Any]]:
    async with SessionLocal() as session:
        return [w.to_dict() for w in await list_workflows(session)]


@router.post("/api/workflows", status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(require_admin)])
async def api_create_workflow(payload: WorkflowPayload) -> dict[str, Any]:
    return await _save_workflow(payload, None)


@router.get("/api/workflows/{workflow_id}", dependencies=[Depends(require_admin)])
async def api_get_workflow(workflow_id: int) -> dict[str, Any]:
    async with SessionLocal() as session:
        row = await get_workflow(session, workflow_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Workflow not found")
        branches, steps = await get_workflow_parts(session, workflow_id)
        return {
            **row.to_dict(),
            "branches": [b.to_dict() for b in branches],
            "steps": [s.to_dict() for s in steps],
        }


@router.put("/api/workflows/{workflow_id}", dependencies=[Depends(require_admin)])
async def api_update_workflow(workflow_id: int, payload: WorkflowPayload) -> dict[str, Any]:
    return await _save_workflow(payload, workflow_id)


@router.delete("/api/workflows/{workflow_id}",
               status_code=status.HTTP_204_NO_CONTENT,
               dependencies=[Depends(require_admin)])
async def api_delete_workflow(workflow_id: int) -> None:
    async with SessionLocal() as session:
        if not await delete_workflow(session, workflow_id):
            raise HTTPException(status_code=404, detail="Workflow not found")


@router.post("/api/workflows/{workflow_id}/run", dependencies=[Depends(require_admin)])
async def api_run_workflow_now(workflow_id: int) -> dict[str, str]:
    async with SessionLocal() as session:
        row = await get_workflow(session, workflow_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Workflow not found")
    try:
        run_id = await start_workflow_run(row, trigger="manual")
    except WorkflowRunRefused as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return {"run_id": run_id}


@router.get("/api/workflow-runs", dependencies=[Depends(require_admin)])
async def api_list_workflow_runs(
    limit: int = Query(default=50, ge=1, le=200),
    workflow_id: int | None = Query(default=None),
) -> list[dict[str, Any]]:
    async with SessionLocal() as session:
        rows = await list_workflow_runs(session, limit=limit, workflow_id=workflow_id)
        # The token total of each run, summed from its step rows in one
        # grouped statement for the whole list.
        usage = await workflow_runs_usage(session, [r.id for r in rows])
        # Its estimated cost likewise, from the steps' ledger rows by run.
        costs = await costs_for(session, "workflow_step", [r.id for r in rows], by="parent")
        return [{**r.to_dict(), "usage": usage.get(r.id), "cost": costs.get(r.id)}
                for r in rows]


@router.get("/api/workflow-runs/{run_id}", dependencies=[Depends(require_admin)])
async def api_get_workflow_run(run_id: str) -> dict[str, Any]:
    async with SessionLocal() as session:
        row = await get_workflow_run(session, run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Run not found")
        items = await list_item_runs(session, run_id)
        steps = await list_step_runs(session, run_id)
        usage = await workflow_runs_usage(session, [run_id])
        book = await load_prices(session)
        run_cost = await costs_for(session, "workflow_step", [run_id], by="parent", book=book)
        step_costs = await costs_for(session, "workflow_step", [s.id for s in steps], book=book)
        # The run's approval steps, newest first, without what the approver
        # reads (text and note are behind /api/workflow-approvals/{id}).
        approvals = await list_workflow_approvals(session, run_id=run_id)
        return {
            "run": {**row.to_dict(), "usage": usage.get(run_id), "cost": run_cost.get(run_id)},
            "items": [i.to_dict() for i in items],
            "steps": [{**s.to_dict(), "cost": step_costs.get(s.id)} for s in steps],
            "approvals": [a.to_dict() for a in approvals],
        }


# ---------------------------------------------------------------------------
# Orchestrator instructions
# ---------------------------------------------------------------------------
@router.get("/api/orchestrator", dependencies=[Depends(require_admin)])
async def api_get_orchestrator() -> dict[str, str]:
    async with SessionLocal() as session:
        return {"instructions": await get_orchestrator_instructions(session)}


@router.put("/api/orchestrator", dependencies=[Depends(require_admin)])
async def api_update_orchestrator(payload: OrchestratorPayload) -> dict[str, Any]:
    """Store the orchestrator instructions and rebuild the running agents
    (the orchestrator is built with them); ``reloaded`` / ``reload_failed``
    next to the instructions."""
    async with SessionLocal() as session:
        await set_orchestrator_instructions(session, payload.instructions)
    return {
        "instructions": payload.instructions,
        **await reload_running_agents("orchestrator instructions saved"),
    }


# ---------------------------------------------------------------------------
# Active LLM model
# ---------------------------------------------------------------------------
@router.get("/api/model", dependencies=[Depends(require_admin)])
async def api_get_model() -> dict[str, Any]:
    async with SessionLocal() as session:
        active = await get_active_model_name(session)
    return {
        "model_name": active or default_model_name(),
        "available": available_models(),
        "default": default_model_name(),
    }


@router.put("/api/model", dependencies=[Depends(require_admin)])
async def api_update_model(payload: ModelPayload) -> dict[str, Any]:
    async with SessionLocal() as session:
        await set_active_model_name(session, payload.model_name)
    build = await registry.reload()
    return {
        "model_name": payload.model_name,
        "agents": len(build.configs),
        "enabled": len(build.specialists),
    }


# ---------------------------------------------------------------------------
# Reload & restart
# ---------------------------------------------------------------------------
def _forget_hana_logins() -> None:
    """builtin:hana: the admin's Reload and Restart are "I fixed it", so the
    login state is forgotten in full (failed credentials included). Before the
    registry reload, whose own soft reset only removes and so cannot bring a
    forgotten failure back."""
    from agents.hana.connection import reset_login_state

    reset_login_state()


@router.post("/api/reload", dependencies=[Depends(require_admin)])
async def api_reload() -> dict[str, Any]:
    """Rebuild the orchestrator from the database without restarting."""
    _forget_hana_logins()
    await _reevaluate_agent_register()
    build = await registry.reload()
    return {
        "status": "reloaded",
        "agents": len(build.configs),
        "enabled": len(build.specialists),
    }


@router.post("/api/restart", dependencies=[Depends(require_admin)])
async def api_restart() -> JSONResponse:
    """Reload in-memory and trigger a Cloud Foundry app restart.

    The CF API restart is a best-effort operation — it requires the
    `CF_API_URL`, `CF_USERNAME`, and `CF_PASSWORD` env vars (or a bound
    user-provided service `cf-api`) and the configured user to have the
    SpaceDeveloper role on the app's space. If CF restart is not
    configured, the in-memory reload alone is sufficient for newly added
    agents to take effect.
    """
    _forget_hana_logins()
    await _reevaluate_agent_register()
    build = await registry.reload()

    from agents.cf_api import restart_self

    cf_result = await restart_self()
    return JSONResponse(
        {
            "status": "reloaded",
            "agents": len(build.configs),
            "enabled": len(build.specialists),
            "cf_restart": cf_result,
        }
    )


# ---------------------------------------------------------------------------
# Export / import
# ---------------------------------------------------------------------------
@router.get("/api/export", dependencies=[Depends(require_admin)])
async def api_export() -> dict[str, Any]:
    async with SessionLocal() as session:
        rows = await list_agents(session)
        skills = await list_skills(session)
        orch = await get_orchestrator_instructions(session)
        # A workflow's branches and steps are the definition; exporting the
        # scalar row alone would produce a bundle that imports as an empty
        # workflow, which validate_workflow_parts rejects anyway.
        workflows = []
        for w in await list_workflows(session):
            branches, steps = await get_workflow_parts(session, w.id)
            workflows.append(w.to_export(branches, steps))
        # The catalogue travels with the agents that attach it. A service
        # holds a destination NAME, never a credential, so nothing is
        # redacted; `to_export` carries no id and no row timestamp, and
        # `metadata_fetched_at` in UTC with a `Z`, which is also what an
        # import stores, so export -> import -> export is byte-stable.
        services = await list_odata_services(session)
        # The InA queries likewise: a destination NAME and an identity flag,
        # the described names, no credential (`InaQuery.to_export`).
        queries = await list_ina_queries(session)
        # The connector catalogue by slug: never a secret, `has_secret` instead.
        connectors = await export_connectors(session)
        return {
            "version": 1,
            "orchestrator_instructions": orch,
            "skills": [s.to_export() for s in skills],
            "agents": [r.to_export() for r in rows],
            "workflows": workflows,
            "odata_services": [s.to_export() for s in services],
            "ina_queries": [q.to_export() for q in queries],
            "connectors": connectors,
        }


def _missing_secret_errors(agent: AgentPayload, existing: Any) -> list[str]:
    """Servers whose secret is neither in the bundle nor already stored.

    ``to_export`` redacts ``client_secret``, so a bundle promoted to another
    landscape carries none. Re-importing onto the same landscape is fine:
    prepare_servers keeps the stored secret for a server with the same URL on
    the same agent. Anywhere else the DB layer would refuse with a message
    that names neither the agent nor the server; this names both.
    """
    stored: dict[str, dict[str, Any]] = {}
    if existing is not None:
        for s in existing.mcp_servers:
            if isinstance(s.get("oauth"), dict):
                stored[s["url"]] = s["oauth"]
    errors: list[str] = []
    for server in agent.mcp_servers:
        if server.auth_mode not in (AUTH_MODE_OAUTH2, AUTH_MODE_APP_ONLY):
            continue
        cfg = server.oauth.to_config() if server.oauth else {}
        if cfg.get("dcr") or cfg.get("client_secret"):
            continue
        if (stored.get(server.url) or {}).get("client_secret"):
            continue
        errors.append(
            f"Agent '{agent.name}': server {server.url} ({server.auth_mode}) has "
            "no oauth.client_secret. Exports redact secrets, so add it to the "
            "bundle or save this server once in the admin UI before importing."
        )
    return errors


# One bundle may carry this many catalogue services. Each may be a definition
# of up to MAX_DEFINITION_BYTES that is validated in the request, so the
# count is bounded like the size of a single one is.
MAX_IMPORT_ODATA_SERVICES = 200
# ... and the section as a whole this many characters of JSON: four
# definitions of the maximum size (4 x 2 MB = 8 MB). Validating and
# re-serialising a definition costs about 60 ms per MB (measured on a
# 1.9 MB definition), so a full section is about half a second of CPU, done
# off the event loop one entry at a time. The count alone would allow
# 200 x 2 MB = 400 MB, i.e. the better part of a minute.
MAX_IMPORT_ODATA_CHARS = 4 * MAX_DEFINITION_BYTES
# What decides whose identity a call carries and which system it reaches
# (a catalogue service's and an InA query's alike).
_ODATA_SERVICE_IDENTITY_FIELDS = ("destination", "user_context")
# The InA queries of one bundle: as many as catalogue services. A query is
# small (at most 250 described members), so the section's ceiling in
# characters is the catalogue's, which no real section comes near.
MAX_IMPORT_INA_QUERIES = 200
MAX_IMPORT_INA_CHARS = MAX_IMPORT_ODATA_CHARS


class _CatalogueImport:
    """What `_import_odata_services` or `_import_ina_queries` did, for the
    replace step (`_finish_catalogue_import`) and the answer."""

    def __init__(self) -> None:
        self.carried = False  # the bundle has a non-empty section
        self.names: set[str] = set()  # stored by this import
        # Every record the bundle names, stored or refused: a refused entry
        # is not an absent one, so replace must not want to remove it.
        self.named: set[str] = set()
        self.existing: dict[str, Any] = {}  # name -> row, as before the import
        self.created = 0
        self.updated = 0
        # The records this import created or changed (not the unchanged).
        self.changed: set[str] = set()
        # name -> the identity fields an update changed
        self.identity: dict[str, list[str]] = {}


def _bounded_section(
    section: Any, *, key: str, items: str, max_count: int, max_chars: int, errors: list[str]
) -> list[Any] | None:
    """A bundle's catalogue section (``odata_services``, ``ina_queries``)
    when it carries entries, else None.

    Absent, ``null`` and ``[]`` all mean "no section". A section that is not
    a list, holds more than ``max_count`` entries or more than ``max_chars``
    characters of JSON is one fixed error line (``key`` and the rule, never
    a value), checked before any entry is validated.
    """
    if section is None:
        return None
    if not isinstance(section, list):
        errors.append(f"{key}: expected a list of {items}")
        return None
    if len(section) > max_count:
        errors.append(f"{key}: more than {max_count} {items} in one bundle")
        return None
    if not section:
        return None
    try:
        size = 0
        for entry in section:
            size += len(json.dumps(entry, ensure_ascii=False))
            if size > max_chars:
                errors.append(f"{key}: the section is too large for one import")
                return None
    except (TypeError, ValueError, RecursionError):
        errors.append(f"{key}: expected a list of {items}")
        return None
    return section


async def _import_odata_services(
    session: Any, section: Any, errors: list[str]
) -> _CatalogueImport:
    """Upsert a bundle's catalogue services by name, without committing.

    Runs before the agents of the same bundle: `upsert_agent` refuses a
    service name the catalogue lacks, and it reads this session, so a service
    carried by the bundle counts. Each entry goes through
    `validate_odata_service` as a whole -- an entry is stored as the bundle
    has it or not at all -- and a refusal is one line that names the service
    and the field, never a value: the name is repeated only when it has the
    form of a service name, otherwise the entry is called by its position.

    ``enabled`` must be present. The payload model defaults it to on, which
    for an import would switch on a service the bundle never said to switch
    on, or re-enable one an admin disabled on this landscape. Entity set
    operations and operation switches default to off and need no such rule.

    The catalogue rows are locked (all of them: a replace may delete any,
    and the catalogue is small) before this transaction takes a lock on any
    agent row or a shared lock on a service through an agent's existence
    check; the orchestrator instructions and the skills of the bundle were
    flushed before, and no catalogue or agent writer waits for those. See
    `agents.db.list_odata_services`.

    Cost: the section is bounded in count and in total size before anything
    is validated, and each entry is validated once, in a worker thread,
    together with the column values its row gets (`_checked_odata_entry`).
    """
    result = _CatalogueImport()
    section = _bounded_section(
        section,
        key="odata_services",
        items="services",
        max_count=MAX_IMPORT_ODATA_SERVICES,
        max_chars=MAX_IMPORT_ODATA_CHARS,
        errors=errors,
    )
    if section is None:
        return result
    result.carried = True
    result.existing = {r.name: r for r in await list_odata_services(session, lock=True)}
    for position, entry in enumerate(section, start=1):
        name = entry.get("name") if isinstance(entry, dict) else None
        if isinstance(name, str) and re.fullmatch(SERVICE_NAME_RE, name):
            label = f"OData service '{name}'"
            result.named.add(name)
        else:
            label = f"OData service #{position}"
        try:
            data, columns = await asyncio.to_thread(_checked_odata_entry, entry)
        except ValueError as e:
            errors.append(f"{label}: {e}")
            continue
        if "enabled" not in entry:
            errors.append(f"{label}: enabled: Field required")
            continue
        name = data["name"]
        if name in result.names:
            # The later entry would silently overwrite the earlier one.
            errors.append(f"{label}: listed more than once")
            continue
        result.names.add(name)
        row = result.existing.get(name)
        if row is None:
            try:
                await create_odata_service(session, data, commit=False, columns=columns)
            except ValueError as e:  # created by someone else since the read
                errors.append(f"{label}: {e}")
                continue
            result.created += 1
            result.changed.add(name)
            continue
        if odata_service_unchanged(row, columns):
            # Not written, so not restamped: `updated_at` is what an open
            # admin tab hands back, and a service this import left as it was
            # must not answer that tab's save with 409.
            continue
        # From the columns: `to_export` would parse the stored definition.
        before = {"destination": row.destination, "user_context": bool(row.user_context)}
        changed = [f for f in _ODATA_SERVICE_IDENTITY_FIELDS if before[f] != data[f]]
        # By name, so the name cannot differ: a rename is impossible here.
        await update_odata_service(session, row, data, commit=False, columns=columns)
        result.updated += 1
        result.changed.add(name)
        if changed:
            result.identity[name] = changed
    return result


async def _import_ina_queries(
    session: Any, section: Any, errors: list[str]
) -> _CatalogueImport:
    """Upsert a bundle's InA queries by name, without committing.

    `_import_odata_services` for ``ina_queries``, with its reasons: before
    the agents of the bundle (`upsert_agent` refuses a query name nobody
    registered, and reads this session), each entry validated whole by
    `validate_ina_query` in a worker thread, a refusal one line naming the
    query (or its position) and the field, never a value; ``enabled`` must
    be present; a name listed twice is refused; a query the bundle carries
    unchanged is not written and keeps its ``updated_at``
    (`agents.db.upsert_ina_query`). An entry without the ``definition`` key
    keeps the stored description.

    Serialised like a route's write, in the two ways a database offers:
    every query row is locked by the first read, after the catalogue's (the
    same order in every import; Postgres, HANA), and ``api_import`` made the
    whole transaction a writer at its first statement (SQLite,
    `begin_exclusive_write`). So an update here asks for no write lock of
    its own (``write_locked``), which in this open transaction could take
    none.
    """
    result = _CatalogueImport()
    section = _bounded_section(
        section,
        key="ina_queries",
        items="queries",
        max_count=MAX_IMPORT_INA_QUERIES,
        max_chars=MAX_IMPORT_INA_CHARS,
        errors=errors,
    )
    if section is None:
        return result
    result.carried = True
    result.existing = {r.name: r for r in await list_ina_queries(session, lock=True)}
    for position, entry in enumerate(section, start=1):
        name = entry.get("name") if isinstance(entry, dict) else None
        if isinstance(name, str) and re.fullmatch(QUERY_NAME_RE, name):
            label = f"InA query '{name}'"
            result.named.add(name)
        else:
            label = f"InA query #{position}"
        try:
            payload = await asyncio.to_thread(validate_ina_query, entry)
        except ValueError as e:
            errors.append(f"{label}: {e}")
            continue
        if "enabled" not in entry:
            errors.append(f"{label}: enabled: Field required")
            continue
        if payload.name in result.names:
            errors.append(f"{label}: listed more than once")
            continue
        result.names.add(payload.name)
        row = result.existing.get(payload.name)
        if row is None:
            try:
                await create_ina_query(session, payload, commit=False)
            except ValueError as e:  # created by someone else since the read
                errors.append(f"{label}: {e}")
                continue
            result.created += 1
            result.changed.add(payload.name)
            continue
        # Read before the write: the update re-reads the same row object.
        before = {"destination": row.destination, "user_context": bool(row.user_context)}
        changed = [f for f in _ODATA_SERVICE_IDENTITY_FIELDS if before[f] != getattr(payload, f)]
        outcome = await upsert_ina_query(
            session, payload, existing=row, commit=False, write_locked=True
        )
        if outcome == "unchanged":
            continue
        result.updated += 1
        result.changed.add(payload.name)
        if changed:
            result.identity[payload.name] = changed
    return result


async def _finish_catalogue_import(
    session: Any,
    result: _CatalogueImport,
    *,
    replace: bool,
    doomed: set[str],
    referrers: Any,
    delete: Any,
    noun: str,
    key: str,
    errors: list[str],
    warnings: list[str],
) -> tuple[list[str], list[dict[str, Any]]]:
    """The replace step and the identity report of one imported section:
    ``(removed names, identity changes)``.

    ``referrers`` is the section's ``*_referrers`` and ``delete`` its delete
    function; ``noun`` names a record in a message (``OData service``,
    ``InA query``) and ``key`` in an identity change (``service``,
    ``query``). Who names what is read once this import is in: the agents it
    wrote count, the ones it removes (``doomed``) do not.

    Replace applies only when the bundle carries the section, like skills.
    Unlike a skill, a record is not detached from its agents: one that lost
    its only service or query could not run, so a record still in use is an
    error. An identity change (another destination, or the other identity)
    of a record in use is allowed, as an admin's own act, but never unseen:
    field and agent names only.
    """
    removed: list[str] = []
    identity_changes: list[dict[str, Any]] = []
    if not (result.carried and (replace or result.identity)):
        return removed, identity_changes
    await session.flush()
    used_by = {
        name: [r["agent"] for r in users if r["agent"] not in doomed]
        for name, users in (await referrers(session)).items()
    }
    if replace:
        for name, row in sorted(result.existing.items()):
            if name in result.named:
                continue
            if used_by.get(name):
                agents = ", ".join(f"'{a}'" for a in used_by[name])
                errors.append(
                    f"{noun} '{name}' cannot be removed by replace: it is used by "
                    f"agent(s) {agents}"
                )
                continue
            await delete(session, row, commit=False)
            removed.append(name)
        if removed:
            # A curated record has no undo; say which went.
            names = ", ".join(f"'{n}'" for n in removed)
            warnings.append(f"{noun}(s) removed by replace: {names}")
    for name in sorted(result.identity):
        if not used_by.get(name):
            continue
        changed = result.identity[name]
        identity_changes.append({key: name, "changed": changed, "agents": used_by[name]})
        agents = ", ".join(f"'{a}'" for a in used_by[name])
        warnings.append(f"{noun} '{name}': {', '.join(changed)} changed; used by agent(s) {agents}")
    return removed, identity_changes


def _checked_odata_entry(entry: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """One bundle entry as ``(validated data, column values)``, or the
    ``ValueError`` of `validate_odata_service`. Pure and CPU-bound (up to a
    2 MB definition through the models), so the import runs it in a thread."""
    data = validate_odata_service(entry)
    return data, odata_service_columns(data)


@router.post("/api/import", dependencies=[Depends(require_admin)])
async def api_import(payload: ImportPayload = Body(...)) -> dict[str, Any]:
    """Import a bundle as one transaction.

    Every write below flushes rather than commits; the single commit at the
    end happens only when nothing was rejected, so a 422 leaves the database
    exactly as it was -- no half-imported agents and no skipped ``replace``
    deletions. Errors are collected across the whole bundle rather than
    stopping at the first, so the operator fixes them in one round.

    After the commit the registry is rebuilt at most once. First when the
    import created, changed or removed a catalogue service or InA query that
    is in use -- attached by an agent as the import leaves it, or held by
    the running build (`agents.odata.admin_routes.reload_after_catalogue_change`,
    `agents.ina.admin_routes.reload_if_in_use`); otherwise when it carried
    agents, skills or orchestrator instructions, or removed an agent or a
    skill (what the build reads). A workflow-only import does not rebuild: a
    workflow run reads its definition from the database when it starts.
    The answer says ``reloaded`` / ``reload_failed``; a rebuild that fails
    after the commit is logged and answered as ``reload_failed: true``, not
    as a 500. `scripts/import_bundle.py` runs outside the app and cannot
    rebuild it: press Reload (or restart) after it.

    ``updated_odata_services`` counts the existing catalogue services whose
    stored form this import changed. One the bundle carries unchanged is
    not written and keeps its ``updated_at`` (`odata_service_unchanged`): it
    is in ``imported_odata_services`` but in neither ``created_`` nor
    ``updated_odata_services``.

    ``ina_queries`` (the InA analytical queries) is taken the same way, right
    after the catalogue (`_import_ina_queries`), with the same replace rule
    and the ``imported_/created_/updated_/removed_ina_queries``,
    ``removed_ina_query_names`` and ``ina_identity_changes`` keys; a changed
    or removed query in use rebuilds the running agents too
    (`agents.ina.admin_routes.reload_if_in_use`).
    """
    errors: list[str] = []
    warnings: list[str] = []
    removed = removed_skills = removed_workflows = 0
    removed_services: list[str] = []
    identity_changes: list[dict[str, Any]] = []
    removed_queries: list[str] = []
    ina_identity_changes: list[dict[str, Any]] = []
    async with SessionLocal() as session:
        try:
            # On SQLite, which has no row locks, the whole import is one
            # writer from its first statement: what it reads (the catalogue,
            # the queries, the agents) cannot change before it writes. On
            # Postgres and HANA this does nothing; the row locks of the
            # sections' first reads serialise it there.
            await begin_exclusive_write(session)
            existing_agents = {r.name: r for r in await list_agents(session)}
            imported_names = {a.name for a in payload.agents}
            # Agents a replace import removes: they neither count as
            # delegation-tool collisions nor as referrers of what remains.
            doomed = set(existing_agents) - imported_names if payload.replace else set()

            if payload.orchestrator_instructions:
                await set_orchestrator_instructions(
                    session, payload.orchestrator_instructions, commit=False
                )

            # Skills first, so imported agents can reference them.
            imported_skill_names = set()
            for skill in payload.skills:
                await upsert_skill(
                    session,
                    name=skill.name,
                    description=skill.description,
                    content=skill.content,
                    commit=False,
                )
                imported_skill_names.add(skill.name)

            # The catalogue and the InA queries before the agents, for the
            # same reason; always in this order, which is the lock order.
            odata = await _import_odata_services(
                session, payload.odata_services, errors
            )
            ina = await _import_ina_queries(session, payload.ina_queries, errors)

            # Agents this bundle still writes: their stored peer lists are
            # about to be replaced, so they do not decide whether an agent
            # written before them may approve; their own write is checked
            # when its turn comes (`check_bitbucket_approver_reach`). A
            # bundle entry without a `peers` key keeps the stored list and
            # stays out of this set.
            rewrites_peers = {a.name for a in payload.agents if a.peers is not None}
            for agent in payload.agents:
                rewrites_peers.discard(agent.name)
                secret_errors = _missing_secret_errors(agent, existing_agents.get(agent.name))
                if secret_errors:
                    errors.extend(secret_errors)
                    continue
                try:
                    # run_as_principal is deliberately not carried by exports
                    # (it is a landscape-specific service identity), and is
                    # therefore omitted here so upsert_agent preserves whatever
                    # this landscape already has rather than wiping it.
                    # peers/model_name use the same KEEP semantics via _or_keep:
                    # a bundle exported before those fields existed carries
                    # neither key, and must not wipe what is configured here.
                    await upsert_agent(
                        session,
                        name=agent.name,
                        description=agent.description,
                        instructions=agent.instructions,
                        mcp_servers=agent.to_servers_list(),
                        skills=agent.skills,
                        peers=_or_keep(agent.peers),
                        enabled=agent.enabled,
                        expose_chat=agent.expose_chat,
                        expose_api=agent.expose_api,
                        api_slug=agent.api_slug,
                        run_prompt=agent.run_prompt,
                        run_timeout_seconds=agent.run_timeout_seconds,
                        model_name=_or_keep(agent.model_name),
                        commit=False,
                        ignore_collisions_with=doomed,
                        deep_json=_deep_json_or_keep(agent.deep),
                        ignore_peer_lists_of=doomed | rewrites_peers,
                        # A bundle without these keys keeps what is stored.
                        **agent.invoke_kwargs(),
                        **agent.tier_kwargs(),
                        # Only the JSON boolean true shares.
                        **agent.share_tools_kwargs(strict=True),
                        **agent.joule_kwargs(strict=True),
                        **agent.channel_safe_kwargs(strict=True),
                        **agent.chat_memory_kwargs(strict=True),
                    )
                except ValueError as e:
                    errors.append(f"Agent '{agent.name}': {e}")
                    continue
                note = _unknown_model_note(agent.name, agent.model_name)
                if note:
                    warnings.append(note)

            # The connector catalogue after the agents: an agent_tools entry
            # names an agent the bundle may bring (agents/connectors/bundle.py).
            connector_import = await import_connectors(
                session, payload.connectors, replace=payload.replace,
                principal=current_principal.get(None), errors=errors, warnings=warnings,
            )
            # An old bundle's `share_tools: true` (before 2.66.0) becomes an
            # agent_tools entry by the migration's rules.
            offered_slugs = await offer_old_sharers(
                session, [a.name for a in payload.agents if a.shares_in_old_bundle()],
                principal=current_principal.get(None), warnings=warnings,
            )

            # Workflows last: validate_workflow_parts resolves every step's
            # agent by name against the enabled agents in this session, so
            # the agents above must already be in place.
            imported_workflow_names = set()
            for workflow in payload.workflows:
                try:
                    # run_as_principal omitted for the same reason as the
                    # agents above: exports do not carry it, and passing the
                    # payload's default "" would wipe this landscape's
                    # service identity.
                    await upsert_workflow(
                        session,
                        name=workflow.name,
                        description=workflow.description,
                        api_slug=workflow.api_slug,
                        run_timeout_seconds=workflow.run_timeout_seconds,
                        skip_seen_items=workflow.skip_seen_items,
                        max_parallel_items=workflow.max_parallel_items,
                        on_unknown_branch=workflow.on_unknown_branch,
                        enabled=workflow.enabled,
                        branches=[b.model_dump() for b in workflow.branches],
                        steps=[s.model_dump() for s in workflow.steps],
                        commit=False,
                    )
                except ValueError as e:
                    errors.append(f"Workflow '{workflow.name}': {e}")
                    continue
                imported_workflow_names.add(workflow.name)

            if payload.replace:
                # Workflows go first so a removed workflow's steps no longer
                # count as referrers of an agent removed below. Only a bundle
                # that carries a workflows section may remove the ones it
                # does not name.
                if payload.workflows:
                    for wrow in await list_workflows(session):
                        if wrow.name not in imported_workflow_names:
                            # delete_workflow, not session.delete: the branch
                            # and step rows are not ORM-related to the
                            # workflow and would otherwise be orphaned.
                            await delete_workflow(session, wrow.id, commit=False)
                            removed_workflows += 1
                for name in sorted(doomed):
                    peers, wfs = await agent_referrers(
                        session, name, exclude_agent_names=doomed
                    )
                    if peers or wfs:
                        errors.append(
                            f"Agent '{name}' cannot be removed by replace: it is "
                            f"{describe_referrers(peers, wfs)}"
                        )
                        continue
                    # An entry the import kept (or brought) still names it.
                    offering = await connectors_naming(session, name)
                    if offering:
                        errors.append(naming_refusal(name, offering))
                        continue
                    await session.delete(existing_agents[name])
                    removed += 1
                # Replace applies to skills only when the import carries a
                # skills section, so older exports (without one) don't wipe
                # the library.
                if payload.skills:
                    for srow in await list_skills(session):
                        if srow.name not in imported_skill_names:
                            await rename_skill_references(session, srow.name, None)
                            await session.delete(srow)
                            removed_skills += 1

            removed_services, identity_changes = await _finish_catalogue_import(
                session,
                odata,
                replace=payload.replace,
                doomed=doomed,
                referrers=odata_service_referrers,
                delete=delete_odata_service,
                noun="OData service",
                key="service",
                errors=errors,
                warnings=warnings,
            )
            removed_queries, ina_identity_changes = await _finish_catalogue_import(
                session,
                ina,
                replace=payload.replace,
                doomed=doomed,
                referrers=ina_query_referrers,
                delete=delete_ina_query,
                noun="InA query",
                key="query",
                errors=errors,
                warnings=warnings,
            )

            if errors:
                await session.rollback()
                raise HTTPException(status_code=422, detail="\n".join(errors))
            await session.commit()
        except HTTPException:
            raise
        except Exception:
            await session.rollback()
            raise

    reload_outcome = dict(NOT_RELOADED)
    touched = sorted(odata.changed | set(removed_services))
    if touched:
        async with SessionLocal() as session:
            referrers = await odata_service_referrers(session)
        reload_outcome = await reload_after_catalogue_change(
            touched, referrers, f"import changed {len(touched)} service(s)"
        )
    touched_queries = sorted(ina.changed | set(removed_queries))
    if touched_queries and not (reload_outcome["reloaded"] or reload_outcome["reload_failed"]):
        # The same rule for an InA query in use; one rebuild at most.
        async with SessionLocal() as session:
            ina_referrers = await ina_query_referrers(session)
        reload_outcome = await reload_ina_if_in_use(
            touched_queries, ina_referrers, f"import changed {len(touched_queries)} InA query(s)"
        )
    build_read = bool(
        payload.agents or payload.skills or payload.orchestrator_instructions
        or removed or removed_skills
        # An agent_tools entry moves the share_tools mirror the build reads.
        or connector_import.agent_tools_changed or offered_slugs
    )
    if build_read and not (reload_outcome["reloaded"] or reload_outcome["reload_failed"]):
        # Agents, skills and the orchestrator instructions are what the
        # build reads: an import that carries any of them, or removed an
        # agent or a skill, rebuilds the running agents, as their own saves
        # do (`_reload_after_agent_change`). Whether a carried row actually
        # changed is not tracked (the upserts do not say), so carrying is
        # enough. One rebuild at most per import.
        reload_outcome = await reload_running_agents("import")

    # An import can attach, detach or change any source: the data catalogue
    # graph is brought up to date as a whole (rare, and never raises).
    from agents.data_catalog.importer import rebuild_safely

    await rebuild_safely(None, what="import")
    _push_agents_to_register()

    return {
        **reload_outcome,
        "status": "imported",
        "imported": len(payload.agents),
        "imported_skills": len(payload.skills),
        "imported_workflows": len(payload.workflows),
        # Every service the bundle carried and the import accepted, also
        # one it found unchanged (which is in neither count below).
        "imported_odata_services": len(odata.names),
        "created_odata_services": odata.created,
        "updated_odata_services": odata.updated,
        "removed": removed,
        "removed_skills": removed_skills,
        "removed_workflows": removed_workflows,
        "removed_odata_services": len(removed_services),
        "removed_odata_service_names": removed_services,
        # Catalogue services in use whose destination or identity
        # (`user_context`) this import changed: [{service, changed, agents}].
        "odata_identity_changes": identity_changes,
        # The InA queries alike; an identity change is [{query, changed, agents}].
        "imported_ina_queries": len(ina.names),
        "created_ina_queries": ina.created,
        "updated_ina_queries": ina.updated,
        "removed_ina_queries": len(removed_queries),
        "removed_ina_query_names": removed_queries,
        "ina_identity_changes": ina_identity_changes,
        # The connector catalogue (agents/connectors/bundle.py), and the
        # agent_tools entries made for an old bundle's `share_tools: true`.
        "imported_connectors": len(connector_import.named),
        "created_connectors": connector_import.created,
        "updated_connectors": connector_import.updated,
        "removed_connectors": len(connector_import.removed),
        "removed_connector_slugs": connector_import.removed,
        "offered_connectors": offered_slugs,
        # Model overrides this landscape cannot currently serve are imported
        # rather than rejected, so the operator is told about them here; so
        # is every entry of `odata_identity_changes`, as a line of text.
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Seed helper (called on startup)
# ---------------------------------------------------------------------------
_SEED_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}")


def _seed_entry_name(entry: Any) -> str:
    """The name of a seed entry for a log line: repeated only when it has
    the form of a name, else a placeholder. Never the entry itself, which
    holds client secrets, pins and free text."""
    name = entry.get("name") if isinstance(entry, dict) else None
    if isinstance(name, str) and _SEED_NAME_RE.fullmatch(name):
        return name
    return "<unnamed>"


def _seed_error(e: BaseException) -> str:
    """Why a seed entry was refused, for a log line: where and which kind of
    error, never what was typed. ``str()`` of a pydantic error carries
    ``input_value=...``, and a storage refusal may quote a name of the entry;
    so it is field locations and error types for the former (the reading of
    ``agents/validation_errors.py``) and the exception class for the rest."""
    if isinstance(e, ValidationError):
        items = [validation_item(err) for err in e.errors(
            include_input=False, include_context=False, include_url=False)]
        shown = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or '<entry>'}: {item['type']}"
            for item in items[:10]
        )
        more = f" (+{len(items) - 10} more)" if len(items) > 10 else ""
        return f"{len(items)} validation error(s): {shown}{more}"
    return type(e).__name__


async def seed_from_file_if_empty(seed_path: Path) -> None:
    """Seed the DB from a JSON file if no agents exist yet."""
    async with SessionLocal() as session:
        existing = await list_agents(session)
        if existing:
            return
        if not seed_path.exists():
            logger.info("No seed file at %s; starting with empty registry", seed_path)
            return

        try:
            data = json.loads(seed_path.read_text())
        except Exception:
            logger.exception("Failed to read seed file %s", seed_path)
            return

        # One transaction, committed only once an agent has actually seeded.
        # Committing the orchestrator instructions (or skills) alone would
        # leave a half-seeded database that still counts as empty by the
        # rule above, so the next start would seed on top of it -- and if
        # every agent is rejected there is nothing worth keeping anyway.
        if "orchestrator_instructions" in data and data["orchestrator_instructions"]:
            await set_orchestrator_instructions(
                session, data["orchestrator_instructions"], commit=False
            )

        # Skills first, so seeded agents can reference them.
        skill_count = 0
        for entry in data.get("skills", []):
            try:
                skill = SkillPayload.model_validate(entry)
            except Exception as e:
                logger.warning("Skipping invalid seed skill '%s': %s",
                               _seed_entry_name(entry), _seed_error(e))
                continue
            await upsert_skill(
                session,
                name=skill.name,
                description=skill.description,
                content=skill.content,
                commit=False,
            )
            skill_count += 1

        count = 0
        for entry in data.get("agents", []):
            try:
                # Validate via pydantic model
                payload = AgentPayload.model_validate(entry)
            except Exception as e:
                logger.warning("Skipping invalid seed entry '%s': %s",
                               _seed_entry_name(entry), _seed_error(e))
                continue
            try:
                await upsert_agent(
                    session,
                    name=payload.name,
                    description=payload.description,
                    instructions=payload.instructions,
                    mcp_servers=payload.to_servers_list(),
                    skills=payload.skills,
                    peers=_or_keep(payload.peers),
                    enabled=payload.enabled,
                    expose_chat=payload.expose_chat,
                    expose_api=payload.expose_api,
                    api_slug=payload.api_slug,
                    run_as_principal=payload.run_as_principal,
                    run_prompt=payload.run_prompt,
                    run_timeout_seconds=payload.run_timeout_seconds,
                    model_name=_or_keep(payload.model_name),
                    commit=False,
                    deep_json=_deep_json_or_keep(payload.deep),
                    **payload.invoke_kwargs(),
                    **payload.tier_kwargs(),
                    **payload.share_tools_kwargs(strict=True),
                    **payload.joule_kwargs(strict=True),
                    **payload.channel_safe_kwargs(strict=True),
                    **payload.chat_memory_kwargs(strict=True),
                )
            except ValueError as e:
                logger.warning("Skipping invalid seed entry '%s': %s",
                               _seed_entry_name(entry), _seed_error(e))
                continue
            count += 1

        if count == 0:
            await session.rollback()
            logger.warning(
                "No agent from %s could be seeded; nothing was written, so the "
                "seed is retried on the next start", seed_path,
            )
            return

        # Workflows last: every step names an agent that must already exist
        # and be enabled, or validate_workflow_parts rejects the definition.
        # Unlike the import path, the seed file IS landscape-local, so it may
        # carry run_as_principal -- same distinction the agents above make.
        workflow_count = 0
        for entry in data.get("workflows", []):
            try:
                wpayload = WorkflowPayload.model_validate(entry)
            except Exception as e:
                logger.warning("Skipping invalid seed workflow '%s': %s",
                               _seed_entry_name(entry), _seed_error(e))
                continue
            try:
                await upsert_workflow(
                    session,
                    name=wpayload.name,
                    description=wpayload.description,
                    api_slug=wpayload.api_slug,
                    run_as_principal=wpayload.run_as_principal,
                    run_timeout_seconds=wpayload.run_timeout_seconds,
                    skip_seen_items=wpayload.skip_seen_items,
                    max_parallel_items=wpayload.max_parallel_items,
                    on_unknown_branch=wpayload.on_unknown_branch,
                    enabled=wpayload.enabled,
                    branches=[b.model_dump() for b in wpayload.branches],
                    steps=[s.model_dump() for s in wpayload.steps],
                    commit=False,
                )
            except ValueError as e:
                logger.warning("Skipping invalid seed workflow '%s': %s",
                               _seed_entry_name(entry), _seed_error(e))
                continue
            workflow_count += 1
        await session.commit()
        logger.info("Seeded %d skills, %d agents and %d workflows from %s",
                    skill_count, count, workflow_count, seed_path)


# --- where used ---
@router.get("/api/agents/{agent_id}/where-used", dependencies=[Depends(require_admin)])
async def api_agent_where_used(agent_id: int) -> dict[str, Any]:
    """Who refers to this agent: peers that list it and workflows that run it.

    Read-only and for display, so unlike the delete/disable guard it includes
    disabled referrers, each flagged with ``enabled``; see ``agent_where_used``.
    """
    async with SessionLocal() as session:
        result = await agent_where_used(session, agent_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Agent not found")
        return result


# ---------------------------------------------------------------------------
# --- destinations ---
# ---------------------------------------------------------------------------
# What a BTP destination may be called. The service itself allows a little
# more, but this covers every real name and keeps the value out of any
# position where a stray character could be read as a path.
_DESTINATION_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,200}$")

# Built-ins whose destination may act as the signed-in user. Mirrors
# `_DEST_USER_CONTEXT_URLS` in agents/db.py.
_DESTINATION_USER_CONTEXT_URLS = frozenset({
    "builtin:gmail", "builtin:outlook", "builtin:teams",
})
# Built-ins that read a mailbox: without user context the destination's
# credential names no user, so the target mailbox has to be named.
_DESTINATION_MAILBOX_URLS = frozenset({"builtin:gmail", "builtin:outlook"})


def _validate_destination_config(url: str, cfg: dict[str, Any]) -> None:
    """The per-built-in rules of ``auth_mode=destination``, at save time.

    Each mirrors what the toolset factory refuses at build time, so the
    mistake is a 422 naming the field rather than an agent that vanishes at
    the next reload. The Jira and Slack auth-mode rules predate this and live
    in the branch that calls it (the Jira project pin is here); the Teams
    team-id rule is in `_validate_teams`.
    """
    key = str(url or "").strip().rstrip("/").lower()
    name = str(cfg.get("destination") or "")
    if not _DESTINATION_NAME_RE.match(name):
        raise ValueError(
            "oauth.destination must be a destination name of 1-200 letters, "
            "digits, '_', '.' or '-'"
        )
    user_context = cfg.get("user_context") is True
    if not is_builtin_url(key):
        # A remote MCP server: name and user context are all it has. With
        # user context the user's JWT goes to the destination service only.
        return
    if user_context and key not in _DESTINATION_USER_CONTEXT_URLS:
        raise ValueError(
            f"{key} has no signed-in user to act as; turn oauth.user_context off "
            "(only builtin:gmail, builtin:outlook and builtin:teams act as a user)"
        )
    if key == BUILTIN_SMTP_URL:
        _validate_smtp_config(cfg)
    if key == BUILTIN_JIRA_URL and not str(cfg.get("project") or "").strip():
        # Without the pin the JQL has no project clause and single-issue calls
        # accept any key: the agent would reach every issue the destination's
        # credential can see. Refused for every save (create, edit, import,
        # seed); a row stored before this rule still builds, with a WARNING
        # (`agents.jira_tools.jira_toolset`).
        raise ValueError(
            f"{BUILTIN_JIRA_URL} requires oauth.project: the Jira project key "
            "the agent is confined to"
        )
    if key == BUILTIN_CONFLUENCE_URL:
        try:
            normalize_spaces(cfg.get("spaces"))
        except ValueError:
            # The helper's text names the rule already; said again here
            # without the value, as the answer to a refused save.
            raise ValueError(
                "oauth.spaces must be comma-separated Confluence space keys of 1-255 "
                "letters, digits, '_', '~' or '-'"
            ) from None
    if key in _DESTINATION_MAILBOX_URLS and not user_context and not cfg.get("mailbox"):
        raise ValueError(
            f"{key} with auth_mode=destination requires oauth.mailbox unless "
            "oauth.user_context is on: the destination's app-level credential "
            "identifies no user, so the target mailbox has to be named"
        )


def _server_key(url: Any) -> str:
    """A server URL the way storage compares it: trimmed, no trailing slash,
    lower case (``agents.db.odata_entries`` and ``_clean_destination``)."""
    return str(url or "").strip().rstrip("/").lower()


# Every key an `OAuthClientPayload` knows, by its wire name. A closed set, so
# a refusal may name one of these; a key outside it is the client's own text
# and is not repeated.
_OAUTH_FIELD_NAMES = frozenset(
    field.alias or name for name, field in OAuthClientPayload.model_fields.items()
) | frozenset(OAuthClientPayload.model_fields)
# Added to every block by the API's own answers and exports (`_redact_servers`
# in agents/db.py); accepted back when false, never stored.
_ODATA_ECHOED_KEY = "has_client_secret"
_ODATA_IDENTITY_KEYS = frozenset({"destination", "user_context"})
_ODATA_CREDENTIAL_KEYS = frozenset({
    "client_id", "client_secret", "uaa_url", "authorize_url", "token_url", "scope", "dcr",
})


def _validate_odata_entry(cfg: dict[str, Any]) -> None:
    """The block of a ``builtin:odata`` entry: ``{services, allow_write?}``.

    This is the gate for which agent may use which OData service and whether
    it may write, so it allows by exact key and refuses the rest -- including
    a key sent with its default value: ``user_context: false`` reads as a
    choice of identity, and there is none to make here. The destination and
    the identity (signed-in user or technical user) belong to the catalogue
    service, so that no agent can run a service as someone else by editing
    its own entry.

    Messages name the field, never the value: a service name is repeated
    only when it has the form of one, a key only when it is a known field.
    Storage (`agents.db._clean_odata_entry`) keeps the same two keys.
    """
    keys = {str(k) for k in cfg}
    if cfg.get(_ODATA_ECHOED_KEY) is False:
        keys.discard(_ODATA_ECHOED_KEY)
    stray = keys - set(ODATA_ENTRY_KEYS)
    identity = sorted(stray & _ODATA_IDENTITY_KEYS)
    if identity:
        raise ValueError(
            f"{BUILTIN_ODATA_URL} takes no oauth.{', oauth.'.join(identity)}: the "
            "destination and identity belong to the catalogue service; duplicate "
            "the service to run it as another identity"
        )
    credential = sorted(stray & _ODATA_CREDENTIAL_KEYS)
    if credential:
        raise ValueError(
            f"{BUILTIN_ODATA_URL} stores no credential of its own; remove "
            f"oauth.{', oauth.'.join(credential)} (the credential lives in the "
            "destination of each catalogue service)"
        )
    if stray:
        known = sorted(stray & _OAUTH_FIELD_NAMES)
        named = f"oauth.{', oauth.'.join(known)}" if known else "the unknown keys"
        raise ValueError(
            f"a {BUILTIN_ODATA_URL} entry holds only oauth.services and "
            f"oauth.allow_write; remove {named}"
        )
    if cfg.get("allow_write") is not None and not isinstance(cfg["allow_write"], bool):
        raise ValueError(
            "oauth.allow_write must be the JSON boolean true or false; a string "
            "or a number does not open writes"
        )
    services = cfg.get("services")
    if services is None or services == []:
        raise ValueError(
            f"{BUILTIN_ODATA_URL} requires oauth.services: the names of the "
            "catalogue services this agent may use (at least one)"
        )
    if not isinstance(services, list):
        raise ValueError("oauth.services must be a list of catalogue service names")
    if len(services) > MAX_ODATA_ENTRY_SERVICES:
        raise ValueError(
            f"oauth.services lists more than {MAX_ODATA_ENTRY_SERVICES} services"
        )
    seen: set[str] = set()
    for name in services:
        if not isinstance(name, str) or not re.fullmatch(SERVICE_NAME_RE, name):
            raise ValueError(
                "oauth.services: invalid service name (lower-case letters, digits "
                "and '-', at most 64 characters)"
            )
        if name in seen:
            raise ValueError(f"oauth.services: duplicate service '{name}'")
        seen.add(name)


_INA_MODE_TEXT = (
    f"{BUILTIN_INA_URL} requires auth_mode=destination: every registered query is "
    "reached through the BTP destination it names, and the entry holds no "
    "credential of its own"
)
_HANA_MODE_TEXT = (
    f"{BUILTIN_HANA_URL} requires auth_mode=destination: it holds no credential of "
    "its own and reaches each database only through the BTP destination its system "
    "names"
)


def _validate_ina_entry(cfg: dict[str, Any]) -> None:
    """The block of a ``builtin:ina`` entry: exactly ``{queries}``.

    `_validate_odata_entry` for analytical queries: allowed by exact key,
    the rest refused -- ``user_context`` and ``destination`` too, also with
    their default values, because the destination and the identity belong
    to each registered query (design addendum (k), part 2 point 3) and no
    agent may run a query as someone else by editing its own entry.

    Messages name the field, never the value: a query name is repeated only
    when it has the slug form, a key only when it is a known field. Storage
    (`agents.db._clean_ina_entry`) keeps the same one key.
    """
    keys = {str(k) for k in cfg}
    if cfg.get(_ODATA_ECHOED_KEY) is False:
        keys.discard(_ODATA_ECHOED_KEY)
    stray = keys - set(INA_ENTRY_KEYS)
    identity = sorted(stray & _ODATA_IDENTITY_KEYS)
    if identity:
        raise ValueError(
            f"{BUILTIN_INA_URL} takes no oauth.{', oauth.'.join(identity)}: the "
            "destination and identity belong to each registered query; register "
            "the query again to run it as another identity"
        )
    credential = sorted(stray & _ODATA_CREDENTIAL_KEYS)
    if credential:
        raise ValueError(
            f"{BUILTIN_INA_URL} stores no credential of its own; remove "
            f"oauth.{', oauth.'.join(credential)} (the credential lives in the "
            "destination of each registered query)"
        )
    if stray:
        known = sorted(stray & _OAUTH_FIELD_NAMES)
        named = f"oauth.{', oauth.'.join(known)}" if known else "the unknown keys"
        raise ValueError(f"a {BUILTIN_INA_URL} entry holds only oauth.queries; remove {named}")
    # The entry's one slug-list rule; a repeat is refused here, so the admin
    # learns of it, where storage drops it.
    check_query_names(cfg.get("queries"), distinct=True)


# Built-ins that originate mail through agents/mail_render and so read a
# `theme`. Mirrors `_MAIL_THEME_URLS` in agents/db.py.
_MAIL_THEME_URLS = frozenset({BUILTIN_SMTP_URL, BUILTIN_OUTLOOK_URL})


def _validate_mail_theme(url: str, theme: Any) -> None:
    """``oauth.theme`` only where mail is originated, and only valid values."""
    key = str(url or "").strip().rstrip("/").lower()
    if key not in _MAIL_THEME_URLS:
        raise ValueError(
            f"oauth.theme is only supported for {', '.join(sorted(_MAIL_THEME_URLS))}; "
            f"{key if is_builtin_url(key) else 'this server'} sends no report mail"
        )
    MailTheme.from_config(theme)


def _validate_smtp_config(cfg: dict[str, Any]) -> None:
    """``builtin:smtp``'s pins, mirroring what ``smtp_toolset`` refuses."""
    from agents.jira_tools import normalize_csv_list

    recipients = normalize_csv_list(cfg.get("recipients"))
    bad = [str(i) for i, r in enumerate(recipients, 1) if not is_address(r)]
    if bad:
        # Which ones, by 1-based position in the list as stored (blanks and
        # repeats dropped); never the text, which is whatever was pasted.
        which = (
            f"entry {bad[0]} is"
            if len(bad) == 1
            else f"entries {', '.join(bad[:-1])} and {bad[-1]} are"
        )
        raise ValueError(
            f"oauth.recipients: {which} not a valid recipient address "
            f"({len(recipients)} listed)"
        )
    if cfg.get("allow_send") is True and not recipients:
        raise ValueError(
            f"{BUILTIN_SMTP_URL} with allow_send requires oauth.recipients: the "
            "audience of originated mail is fixed here, never chosen by the agent"
        )
    sender = str(cfg.get("from") or "").strip()
    if sender and not is_address(sender):
        raise ValueError("oauth.from must be a single email address")


async def _destination_health() -> list[dict[str, Any]]:
    """One entry per destination-mode server of an enabled agent.

    Each destination is resolved once with the app's own token -- never a
    user's, there is none on this request worth borrowing -- and reported as
    ``resolvable``, ``error`` (a fixed text ending in a code,
    `agents.odata.destinations.destination_failure`; the resolver's own text,
    which can quote the destination service's answer, goes to the log only,
    and no header or token ever reaches the response) or ``unbound`` when this app has no
    destination service binding at all. A destination meant to act as the
    signed-in user whose ``Authentication`` is an app-level type gets a
    warning, because that mismatch otherwise surfaces only as every user
    reading the same mailbox.

    A ``builtin:odata`` entry names no destination, so it is reported as one
    entry per attached service, with that service's destination and identity
    from the catalogue (``service`` and ``service_enabled`` are the extra
    keys). A name the catalogue does not have is a ``missing`` entry with
    ``service_enabled`` false; see `_odata_destination_health`. A
    ``builtin:ina`` entry likewise, one entry per query it names (``query``
    and ``query_enabled``; `_ina_destination_health`).
    """
    from agents.destination import (
        MISSING_BINDING_MESSAGE,
        USER_PROPAGATING_AUTH_TYPES,
        DestinationError,
        DestinationResolver,
        config_from_environment,
    )
    from agents.odata.destinations import destination_failure
    from agents.odata.preview import plain

    async with SessionLocal() as session:
        rows = await list_agents(session)
        catalogue: dict[str, Any] = {}
        if any(r.enabled and odata_entries(r.mcp_servers) for r in rows):
            # One read for every entry of every agent.
            catalogue = {s.name: s for s in await list_odata_services(session)}
        queries: dict[str, Any] = {}
        if any(r.enabled and ina_entries(r.mcp_servers) for r in rows):
            queries = {q.name: q for q in await list_ina_queries(session)}
    config = config_from_environment(os.environ)
    resolvers: dict[str, DestinationResolver] = {}
    out: list[dict[str, Any]] = []
    for row in rows:
        if not row.enabled:
            continue
        for srv in row.mcp_servers:
            if str(srv.get("auth_mode") or "") != AUTH_MODE_DESTINATION:
                continue
            oauth = srv.get("oauth") if isinstance(srv.get("oauth"), dict) else {}
            if _server_key(srv.get("url")) == BUILTIN_ODATA_URL:
                out.extend(
                    await _odata_destination_health(
                        row.name, oauth, catalogue, config, resolvers
                    )
                )
                continue
            if _server_key(srv.get("url")) == BUILTIN_INA_URL:
                # Its entry names no destination either; each registered query
                # does, and is reported like a catalogue service.
                out.extend(
                    await _ina_destination_health(row.name, oauth, queries, config, resolvers)
                )
                continue
            if _server_key(srv.get("url")) == BUILTIN_HANA_URL:
                # One destination per system: one entry per system.
                out.extend(
                    await _hana_destination_health(row.name, srv.get("oauth"), config, resolvers)
                )
                continue
            name = str(oauth.get("destination") or "").strip()
            user_context = oauth.get("user_context") is True
            entry: dict[str, Any] = {
                "agent": row.name,
                "server_key": str(srv.get("url") or ""),
                "destination": name,
                "user_context": user_context,
                "state": "error",
                "auth_type": "",
                "error": None,
            }
            if not name:
                entry["error"] = "no destination name configured"
            elif config is None:
                entry["state"] = "unbound"
                entry["error"] = MISSING_BINDING_MESSAGE
            else:
                resolver = resolvers.get(name)
                if resolver is None:
                    # A public target (NVD) legitimately hands back no
                    # credential; that is not what this check is for.
                    resolver = DestinationResolver(name, config, require_credential=False)
                    resolvers[name] = resolver
                try:
                    if str(srv.get("url") or "").strip().rstrip("/").lower() == BUILTIN_SMTP_URL:
                        # A MAIL destination has no URL; its properties are
                        # the resolution. Only the auth type is reported.
                        props = await resolver.resolve_properties()
                        entry["auth_type"] = props.auth_type
                    else:
                        resolved = await resolver.resolve()
                        entry["auth_type"] = resolved.auth_type
                    entry["state"] = "resolvable"
                except DestinationError as e:
                    # As in `_odata_destination_health`: the error's own text
                    # can quote the destination service's answer or a URL, so
                    # a fixed text ending in a code is answered and the detail
                    # is logged with URLs masked.
                    code, entry["error"] = destination_failure(str(e))
                    logger.warning(
                        "credential health: destination '%s' of agent '%s' failed (%s): %s",
                        name,
                        row.name,
                        code,
                        plain(str(e), 400),
                    )
                except Exception as e:  # noqa: BLE001 - a health check must not 500
                    entry["error"] = (
                        f"the destination could not be checked ({type(e).__name__})"
                    )
                    logger.warning(
                        "credential health: destination '%s' of agent '%s' failed (%s)",
                        name,
                        row.name,
                        type(e).__name__,
                    )
            auth_type = str(entry["auth_type"] or "")
            if user_context and auth_type and auth_type not in USER_PROPAGATING_AUTH_TYPES:
                entry["warning"] = (
                    f"configured to act as the signed-in user, but the destination's "
                    f"Authentication is {auth_type}, an app-level type; every user "
                    f"would share one credential. Use OAuth2UserTokenExchange, "
                    f"OAuth2JWTBearer or OAuth2SAMLBearerAssertion"
                )
            out.append(entry)
    return out


async def _hana_destination_health(
    agent: str,
    oauth: Any,
    config: Any,
    resolvers: dict[str, Any],
) -> list[dict[str, Any]]:
    """The `_destination_health` entries of one ``builtin:hana`` entry: one
    per system, ``{agent, server_key, system, destination, user_context,
    state, auth_type, error}``.

    The block is read as the toolset reads it (`agents.hana.config.pins_of`);
    a block it refuses is ONE entry in state ``error`` whose text is the
    reading's own (field and rule, never a value) and that names no system.
    A system's destination carries host, port and credential as properties
    (an HTTP carrier URL or a TCP address, never called): they are read with
    the application's token and then checked by
    `agents.hana.connection.settings_from_properties`, exactly as the toolset
    does before a login (ProxyType, the carrier, User and Password, the
    ``hana.*`` keys), so a destination the toolset would refuse is not
    reported ``resolvable``. No SQL login is made. Only the
    ``Authentication`` type is reported. A resolve failure is the fixed text
    ending in a code (`agents.odata.destinations.destination_failure`); a
    refusal of the reading is the fixed text of its code plus the code; the
    log names the system, the destination and that code (the reading's own
    WARNING names the rule) only; no host, user, resolver or driver text
    reaches the answer or the log."""
    from agents.destination import (
        MISSING_BINDING_MESSAGE,
        DestinationError,
        DestinationResolver,
    )
    from agents.hana.connection import settings_from_properties
    from agents.hana.errors import HanaError
    from agents.odata.destinations import destination_failure

    def _entry(system: str, destination: str) -> dict[str, Any]:
        return {
            "agent": agent,
            "server_key": BUILTIN_HANA_URL,
            "system": system,
            "destination": destination,
            "user_context": False,
            "state": "error",
            "auth_type": "",
            "error": None,
        }

    try:
        pins = hana_pins_of(oauth)
    except ValueError as refused:
        entry = _entry("", "")
        entry["error"] = str(refused)
        return [entry]
    out: list[dict[str, Any]] = []
    for system, name in pins.systems:
        entry = _entry(system, name)
        out.append(entry)
        if config is None:
            entry["state"] = "unbound"
            entry["error"] = MISSING_BINDING_MESSAGE
            continue
        resolver = resolvers.get(name)
        if resolver is None:
            resolver = DestinationResolver(name, config, require_credential=False)
            resolvers[name] = resolver
        try:
            props = await resolver.resolve_properties()
            entry["auth_type"] = str(getattr(props, "auth_type", "") or "")
            settings_from_properties(props, system)
            entry["state"] = "resolvable"
        except HanaError as e:
            entry["error"] = f"{e.message} ({e.code})"
            logger.warning(
                "credential health: destination '%s' of system '%s' of agent '%s' "
                "refused (%s)",
                name, system, agent, e.code,
            )
        except DestinationError as e:
            code, entry["error"] = destination_failure(str(e))
            # The code only: the resolver's text can quote the destination
            # service's answer.
            logger.warning(
                "credential health: destination '%s' of system '%s' of agent '%s' "
                "failed (%s)",
                name, system, agent, code,
            )
        except Exception as e:  # noqa: BLE001 - a health check must not 500
            entry["error"] = f"the destination could not be checked ({type(e).__name__})"
            logger.warning(
                "credential health: destination '%s' of system '%s' of agent '%s' "
                "failed (%s)",
                name, system, agent, type(e).__name__,
            )
    return out


class _HealthKind:
    """What tells a catalogue service's health entry from an InA query's:
    the server key, the entry's key for the record (``service`` / ``query``,
    with ``<key>_enabled``), the name rule and the noun of a message."""

    def __init__(self, server_key: str, key: str, name_re: str, noun: str) -> None:
        self.server_key = server_key
        self.key = key
        self.name_re = name_re
        self.noun = noun


_ODATA_HEALTH = _HealthKind(BUILTIN_ODATA_URL, "service", SERVICE_NAME_RE, "OData service")
_INA_HEALTH = _HealthKind(BUILTIN_INA_URL, "query", QUERY_NAME_RE, "InA query")


async def _odata_destination_health(
    agent: str,
    oauth: dict[str, Any],
    catalogue: dict[str, Any],
    config: Any,
    resolvers: dict[str, Any],
) -> list[dict[str, Any]]:
    """The `_destination_health` entries of one ``builtin:odata`` entry: one
    per service it lists (`_record_destination_health`)."""
    return await _record_destination_health(
        agent, oauth.get("services"), catalogue, config, resolvers, _ODATA_HEALTH
    )


async def _ina_destination_health(
    agent: str,
    oauth: dict[str, Any],
    queries: dict[str, Any],
    config: Any,
    resolvers: dict[str, Any],
) -> list[dict[str, Any]]:
    """The `_destination_health` entries of one ``builtin:ina`` entry: one
    per query it names, each with that query's destination and identity
    (``query``, ``query_enabled``; `_record_destination_health`)."""
    return await _record_destination_health(
        agent, oauth.get("queries"), queries, config, resolvers, _INA_HEALTH
    )


async def _record_destination_health(
    agent: str,
    names: Any,
    records: dict[str, Any],
    config: Any,
    resolvers: dict[str, Any],
    kind: _HealthKind,
) -> list[dict[str, Any]]:
    """One health entry per name an entry lists, checked through the
    destination of the record of that name (a catalogue service, an InA
    query; ``records`` by name). Written for the catalogue, in its words:

    ``{agent, server_key, service, service_enabled, destination,
    user_context, state, auth_type, error}`` plus ``warning`` on an identity
    mismatch. ``state`` is ``resolvable``, ``error``, ``unbound`` or
    ``missing``: a listed name the catalogue no longer has (the save gate
    refuses it, but a row can predate a delete), reported rather than left
    out because the agent silently works without that service.
    ``service_enabled`` is false for a disabled catalogue service -- its
    destination is still checked, but the agent cannot use it until it is
    switched on -- and for one that is missing.

    Resolved as the application, like every other entry -- never with a
    user's token. A destination of a user-propagating type hands the
    application no token (``PrincipalPropagation`` has no credential at all
    without a user), so for a service that runs as the signed-in user its
    properties are read instead, and it counts as resolvable when they name
    such a type. That makes ``resolvable`` weaker for these types: ANY failed
    app-level resolve is forgiven once the properties name one, so a
    transient destination-service failure on the resolve is not visible
    here, and nothing says the destination works for a user. The answer
    carries the service and destination names, the identity and the auth
    type: no host, no header. A failed resolve is answered as a fixed text
    ending in a code (`agents.odata.destinations.destination_failure`),
    never as the resolver's own text, which goes to the log with URLs masked.
    """
    from agents.destination import (
        MISSING_BINDING_MESSAGE,
        USER_PROPAGATING_AUTH_TYPES,
        DestinationError,
        DestinationResolver,
    )
    from agents.odata.destinations import destination_failure
    from agents.odata.preview import plain

    enabled_key = f"{kind.key}_enabled"
    out: list[dict[str, Any]] = []
    for name in names if isinstance(names, list) else []:
        entry: dict[str, Any] = {
            "agent": agent,
            "server_key": kind.server_key,
            kind.key: "",
            enabled_key: False,
            "destination": "",
            "user_context": False,
            "state": "error",
            "auth_type": "",
            "error": None,
        }
        out.append(entry)
        if not isinstance(name, str) or not re.fullmatch(kind.name_re, name):
            # A row written around the save gate; the value is not repeated.
            entry["error"] = f"invalid {kind.key} name"
            continue
        entry[kind.key] = name
        record = records.get(name)
        if record is None:
            entry["state"] = "missing"
            entry["error"] = f"unknown {kind.noun}"
            continue
        entry[enabled_key] = bool(record.enabled)
        destination = str(record.destination or "").strip()
        user_context = bool(record.user_context)
        entry["destination"] = destination
        entry["user_context"] = user_context
        if not destination:
            entry["error"] = "no destination name configured"
            continue
        if config is None:
            entry["state"] = "unbound"
            entry["error"] = MISSING_BINDING_MESSAGE
            continue
        resolver = resolvers.get(destination)
        if resolver is None:
            resolver = DestinationResolver(destination, config, require_credential=False)
            resolvers[destination] = resolver
        try:
            try:
                entry["auth_type"] = (await resolver.resolve()).auth_type
            except DestinationError:
                if not user_context:
                    raise
                try:
                    fallback = (await resolver.resolve_properties()).auth_type
                except Exception:  # noqa: BLE001 - the first error is the answer
                    fallback = ""
                if fallback not in USER_PROPAGATING_AUTH_TYPES:
                    raise
                entry["auth_type"] = fallback
            entry["state"] = "resolvable"
        except DestinationError as e:
            # The error's own text can quote the destination service's
            # answer: a code and a fixed text are answered, the detail is
            # logged with URLs masked.
            code, entry["error"] = destination_failure(str(e))
            logger.warning(
                "credential health: destination '%s' of %s '%s' failed (%s): %s",
                destination,
                kind.noun,
                name,
                code,
                plain(str(e), 400),
            )
        except Exception as e:  # noqa: BLE001 - a health check must not 500
            entry["error"] = f"the destination could not be checked ({type(e).__name__})"
            logger.warning(
                "credential health: destination '%s' of %s '%s' failed (%s)",
                destination,
                kind.noun,
                name,
                type(e).__name__,
            )
        auth_type = str(entry["auth_type"] or "")
        if user_context and auth_type and auth_type not in USER_PROPAGATING_AUTH_TYPES:
            entry["warning"] = (
                f"the {kind.key} runs as the signed-in user, but the destination's "
                f"Authentication is {auth_type}, an app-level type; every user "
                f"would share one credential. Use PrincipalPropagation (on-premise), "
                f"OAuth2UserTokenExchange, OAuth2JWTBearer or OAuth2SAMLBearerAssertion"
            )
    return out


# ---------------------------------------------------------------------------
# OData catalogue (/admin/api/odata/...)
#
# A late import: the routes live in their own module, which needs nothing
# from this one. Each of them carries `require_admin` itself.
# ---------------------------------------------------------------------------
from agents.odata.admin_routes import (  # noqa: E402
    NOT_RELOADED,
    reload_after_catalogue_change,
    reload_running_agents,
)
from agents.odata.admin_routes import router as _odata_router  # noqa: E402

router.include_router(_odata_router)

# Finished-run notifications (/admin/api/notifications), included the same way.
from agents.notifications import router as _notifications_router  # noqa: E402

router.include_router(_notifications_router)

# Workflow approvals (/admin/api/workflow-approvals), included the same way.
from agents.workflow_approval_routes import router as _workflow_approvals_router  # noqa: E402

router.include_router(_workflow_approvals_router)

# The data catalogue graph (/admin/api/data-catalog), included the same way.
from agents.data_catalog.embedding_routes import (  # noqa: E402
    router as _data_catalog_embeddings_router,
)
from agents.data_catalog.routes import router as _data_catalog_router  # noqa: E402

router.include_router(_data_catalog_router)
# Its embeddings (/admin/api/data-catalog/embeddings, design addendum (l)).
router.include_router(_data_catalog_embeddings_router)

# The InA analytical queries (/admin/api/ina), included the same way.
from agents.ina.admin_routes import reload_if_in_use as reload_ina_if_in_use  # noqa: E402
from agents.ina.admin_routes import router as _ina_router  # noqa: E402

router.include_router(_ina_router)

# The connector catalogue (/admin/api/connectors), included the same way.
from agents.connectors.admin_routes import router as _connectors_router  # noqa: E402

router.include_router(_connectors_router)

from agents.model_provider_routes import router as _model_providers_router  # noqa: E402

router.include_router(_model_providers_router)

# The cost in euros: the model price table (/admin/api/model-prices).
from agents.cost_routes import router as _cost_router  # noqa: E402

router.include_router(_cost_router)
