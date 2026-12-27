"""The upload of the connector type ``sharepoint``: a file an agent made in
the current web chat conversation, put into a SharePoint or OneDrive folder
as the signed-in user, only after the user clicked its card, and never over
an existing file.

**The proposal** (``files_upload(chat_file_id, folder_id, file_name=None)``,
registered by ``graph_files.toolset_for`` only with ``allow_upload`` exactly
``true``; :func:`propose_upload`): the model names a ``chat_files`` id, a
folder id and optionally a file name, nothing else. The file must be a row of
kind ``generated`` of THIS conversation and THIS user (the turn's, never an
argument); anything else, a user's own upload included, is
``invalid_argument`` ``chat_file_id`` with one fixed rule, so another
conversation's file cannot be told apart from one that does not exist. Its
bytes are read once, to measure and hash them (at most
``files_contract.UPLOAD_MAX_BYTES``, else ``file_too_large``). The name is the
model's or the file's own, held to ``files_contract.check_file_name`` with the
file's own extension. The folder is read from Graph (``GET
/drives/{d}/items/{i}``): it must be a folder (``not_a_folder``) whose
``webUrl`` is a SharePoint URL within ``sites`` (``site_not_allowed``). Then
``confirmations.propose`` stores exactly the arguments of
``files_contract`` (``sha256`` and ``size``, never the bytes) and the user
sees the card: site (``OneDrive`` for a ``-my`` host), folder path as read,
file name, size, type. Nothing leaves in the turn.

**The executor** (:func:`execute`, ONE request per click): the contract's
``recheck`` (uploads still allowed, the site still within ``sites``); "sign in
again" when the stored sign-in lacks ``Files.ReadWrite.All``
(``graph_http.lacks_write_consent``); the chat file read again by id,
conversation, user and kind, its size and SHA-256 equal to the card's (else
``file_unavailable``, nothing sent); the folder read again right before the
send (gone or no folder: ``not_found``; another site: ``not_allowed``); then
ONE ``PUT /drives/{d}/items/{folder}:/{name}:/content`` with the literal query
``@microsoft.graph.conflictBehavior=fail`` (Graph's default for an existing
name is to REPLACE it) and the name as one percent-encoded path segment.

**Outcomes**: 201 ``uploaded``; 409 ``name_taken`` (the status alone decides:
Graph's ``nameAlreadyExists`` is documented for upload sessions only); 423 and
other refusals as ``graph_http.outcome_of``; a 200 (Graph says it replaced a
file, which ``fail`` should never allow) is ``outcome_unknown`` with one
WARNING; a 5xx, a redirect, a timeout or a lost connection after the request
left is ``outcome_unknown`` and is never repeated; a connection that was
never made is ``provider_error``.

No file name, folder name, path, site, URL, token or byte of the file reaches
a log line or an error; refusals are fixed texts.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any
from urllib.parse import quote, unquote

from pydantic_ai import Tool

from agents.connectors import confirmations as cf
from agents.connectors import files_contract as fc
from agents.connectors import graph_files as gf
from agents.connectors.graph_http import (
    MEDIA_TYPE_RE,
    GraphClient,
    GraphError,
    account_label,
    lacks_write_consent,
    outcome_of,
)
from agents.oauth2 import OAuthAuthorizationRequired

logger = logging.getLogger(__name__)

TYPE_NAME = "sharepoint"
WRITE_SCOPES = ("Files.ReadWrite.All",)
CONFLICT_FAIL = "@microsoft.graph.conflictBehavior=fail"
CREATED = (201,)
FALLBACK_MEDIA_TYPE = "application/octet-stream"
PATH_MAX = 400
DESCRIPTION = (
    "Upload a file an agent made in this conversation into a SharePoint or OneDrive "
    "folder: chat_file_id is the file_id of a file a tool created in this conversation "
    "(never one the user uploaded); folder_id is the id of a folder from files_list_folder "
    "or files_search; file_name is optional (default: the file's own name) and must keep "
    "the file's extension. An existing file of the same name is never replaced: the upload "
    "then fails.")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
async def _chat_file(principal: str, conversation_id: str, file_id: str) -> Any:
    """The turn's own generated file with its bytes, or None."""
    from agents.db import SessionLocal
    from agents.webchat import store

    async with SessionLocal() as db:
        return await store.get_conversation_file(db, file_id, principal,
                                                 conversation_id=conversation_id,
                                                 kinds=("generated",))


def _site_url(raw_web: Any) -> str | None:
    """The site a folder lies in, as the card shows it: ``""`` for a OneDrive
    (``-my``) host, else ``graph_files.site_of``; None for a ``webUrl`` that
    is not an https SharePoint URL."""
    if gf.web_url(raw_web) is None:
        return None
    parts = fc.split_sharepoint_url(raw_web)
    if parts is None:
        return None
    if parts[0].split(".", 1)[0].endswith("-my"):
        return ""
    return gf.site_of(raw_web)


def folder_path(node: dict[str, Any]) -> str:
    """The folder's path below its library as Graph names it
    (``parentReference.path`` after ``root:``, plus its name); ``/`` for the
    library root; shown text, one line, cut."""
    if isinstance(node.get("root"), dict):
        return "/"
    name = node.get("name") if isinstance(node.get("name"), str) else ""
    parent = node.get("parentReference")
    path = parent.get("path") if isinstance(parent, dict) else None
    if isinstance(path, str) and "root:" in path:
        full = unquote(path.split("root:", 1)[1]).rstrip("/") + "/" + name
    else:
        full = name
    return gf.one_line(full, PATH_MAX)


def _media_type(value: Any) -> str:
    """The chat file's media type when ``put_content`` takes it as a header."""
    return value if isinstance(value, str) and MEDIA_TYPE_RE.fullmatch(value) else (
        FALLBACK_MEDIA_TYPE)


def _not_this_conversation() -> dict[str, Any]:
    return fc.error("invalid_argument", argument="chat_file_id", rule=fc.CHAT_FILE_RULE)


# ---------------------------------------------------------------------------
# The proposal
# ---------------------------------------------------------------------------
async def propose_upload(tools: Any, chat_file_id: Any, folder_id: Any,
                         file_name: Any = None) -> dict[str, Any]:
    """``files_upload``: check, read, complete and store the request (see the
    module); the tool's answer (``awaiting_confirmation`` or a refusal)."""
    ctx = tools.ctx
    try:
        fid = fc.check_chat_file_id(chat_file_id)
        drive, item = fc.parse_file_id(folder_id, "folder_id")
    except fc.ArgumentError as exc:
        return exc.as_error()
    try:
        row = await _chat_file(ctx.principal, ctx.conversation_id, fid)
    except Exception as exc:  # noqa: BLE001 - one fixed code, the class in the log
        logger.warning("connector files: an upload's chat file could not be read (%s)",
                       type(exc).__name__)
        return fc.error("provider_error")
    if row is None:
        return _not_this_conversation()
    # The stored size first: a file over the cap is refused without copying it.
    if type(row.size) is not int or row.size > fc.UPLOAD_MAX_BYTES:
        return fc.error("file_too_large")
    data = bytes(row.data)
    if len(data) > fc.UPLOAD_MAX_BYTES:
        return fc.error("file_too_large")
    stored_name = row.name if isinstance(row.name, str) else ""
    try:
        name = fc.check_file_name(stored_name if file_name is None else file_name,
                                  fc.file_extension(stored_name))
    except fc.ArgumentError as exc:
        return exc.as_error()
    try:
        node = await tools.client.read(gf.item_path(drive, item),
                                       params={"$select": gf.FOLDER_FIELDS})
    except GraphError as exc:
        return fc.error(exc.code)
    if not isinstance(node.get("folder"), dict):
        return fc.error("not_a_folder")
    raw_web = node.get("webUrl")
    site_url = _site_url(raw_web)
    if site_url is None:
        return fc.error("provider_error")
    if not fc.site_allowed(raw_web, tools._sites()):
        return fc.error("site_not_allowed")
    args = {
        "account": await account_label(ctx.sign_in_key, ctx.owner),
        "chat_file_id": fid, "file_name": name, "size": len(data),
        "media_type": _media_type(row.media_type),
        "sha256": hashlib.sha256(data).hexdigest(), "drive_id": drive, "folder_id": item,
        "folder_name": gf.one_line(node.get("name")), "folder_path": folder_path(node),
        "site_url": site_url,
    }
    return await cf.propose(ctx.propose, connector_id=ctx.connector_id, action=fc.UPLOAD,
                            args=args)


def tools_for(files: Any) -> list[Tool]:
    """The ``files_upload`` tool of one turn's ``graph_files.FilesTools``,
    only with ``allow_upload`` exactly ``true``."""
    if fc.UPLOAD not in fc.actions_for(files.ctx.config):
        return []

    async def files_upload(chat_file_id: str, folder_id: str,
                           file_name: str | None = None) -> dict[str, Any]:
        return await propose_upload(files, chat_file_id, folder_id, file_name)

    return [Tool(files_upload, name=fc.UPLOAD, takes_ctx=False,
                 description=f"{DESCRIPTION} {fc.DATA_NOTE} {fc.SEND_NOTE}")]


# ---------------------------------------------------------------------------
# The executor (one confirmed request, sent once)
# ---------------------------------------------------------------------------
async def _bytes_as_proposed(ctx: Any, args: dict[str, Any]) -> bytes | None:
    """The chat file's bytes when it is still this conversation's generated
    file of this user with the card's size and SHA-256; None otherwise."""
    row = await _chat_file(ctx.principal, ctx.conversation_id, args["chat_file_id"])
    if row is None:
        return None
    data = bytes(row.data)
    if len(data) != args["size"] or hashlib.sha256(data).hexdigest() != args["sha256"]:
        return None
    return data


async def _upload(client: GraphClient, args: dict[str, Any], config: dict[str, Any],
                  data: bytes) -> dict[str, Any]:
    path = gf.item_path(args["drive_id"], args["folder_id"])
    try:
        node = await client.read_before_send(path, params={"$select": gf.FOLDER_FIELDS})
    except GraphError as exc:
        return {"outcome": outcome_of(exc)}
    if not isinstance(node.get("folder"), dict):
        return {"outcome": "not_found"}
    raw_web = node.get("webUrl")
    sites = config.get("sites") if isinstance(config.get("sites"), list) else []
    if not fc.site_allowed(raw_web, sites) or _site_url(raw_web) != args["site_url"]:
        return {"outcome": "not_allowed"}
    target = f"{path}:/{quote(args['file_name'], safe='')}:/content"
    await client.put_content(target, data, args["media_type"], query=CONFLICT_FAIL,
                             expect=CREATED)
    return {"outcome": "uploaded"}


def _failed(exc: GraphError) -> str:
    if exc.status == 409 and not exc.sent:
        return "name_taken"
    if exc.status == 200:
        # fail should never allow a replace: whatever happened, it is not a
        # success the user asked for.
        logger.warning("connector files: an upload was answered 200 instead of 201; "
                       "recorded as an unknown outcome")
    return outcome_of(exc)


async def execute(action: str, args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Upload one confirmed file (``confirmations.ExecuteContext``) as the
    deciding user, once; the outcome code."""
    from agents.connectors.types import TYPES

    if action != fc.UPLOAD or fc.recheck(action, args, ctx.config):
        return {"outcome": "not_allowed"}
    key = getattr(ctx, "sign_in_key", None) or TYPES[TYPE_NAME].sign_in_key(ctx.config)
    owner = getattr(ctx, "owner", None)
    # A sign-in made before "Allow upload" was switched on holds Files.Read.All only.
    if await lacks_write_consent(key, owner, WRITE_SCOPES):
        return {"outcome": "sign_in_required"}
    try:
        data = await _bytes_as_proposed(ctx, args)
    except Exception as exc:  # noqa: BLE001 - nothing was sent
        logger.warning("connector files: an upload's chat file could not be read (%s)",
                       type(exc).__name__)
        return {"outcome": "provider_error"}
    if data is None:
        return {"outcome": "file_unavailable"}
    client = GraphClient.for_user(key, owner)
    try:
        return await _upload(client, args, ctx.config, data)
    except OAuthAuthorizationRequired:
        return {"outcome": "sign_in_required"}
    except GraphError as exc:
        return {"outcome": _failed(exc)}
    except (ValueError, TypeError):
        # put_content refused its own arguments: nothing was sent.
        return {"outcome": "not_allowed"}
    finally:
        await client.aclose()


__all__ = ["CONFLICT_FAIL", "execute", "folder_path", "propose_upload", "tools_for"]
