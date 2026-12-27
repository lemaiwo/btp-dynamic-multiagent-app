"""Microsoft Teams and SharePoint doubles of the connector e2e server
(``tests/e2e/connectors_stream_server.py``), and the scripted model's steps
for them.

TEST-ONLY, like the server: nothing under ``agents/`` or ``app.py`` imports
this module, and the MTA build leaves ``tests/`` out of the archive
(``tests/test_connectors_stream_server.py`` checks both).

* :class:`FakeTeams` answers what ``agents/connectors/graph_teams.py`` and
  ``graph_teams_send.py`` ask Graph: two joined teams, a channel whose
  messages hold a system event and a deleted message (skipped), a reply,
  one group chat with its members; every ``POST`` is recorded (``posts``).
* :class:`FakeFiles` answers ``graph_files*.py``: search hits on two sites
  (``/sites/projects``, the one the e2e entry allows, and ``/sites/finance``)
  and one OneDrive hit, a library root with a folder, a Word file of two
  parts, a 3-page and a 25-page PDF, a site page with text web parts, and
  the pre-authenticated download host (``download_transport``, handed to
  ``graph_files_download.DOWNLOAD_TRANSPORT``). Every upload ``PUT`` is
  recorded (``puts``) with its ``conflictBehavior``; a ``PUT`` without
  ``fail`` is a 400, a second one of the same name in a folder a 409.
* :class:`MsFakes` holds both and is what the server's ``FakeGraph`` asks
  first (``route``); :func:`routes` are the ``/_e2e/ms/...`` read-backs.
* :func:`decide` is the scripted model's part for these two types; the
  server's ``decide`` calls it.

All names, ids and hosts are placeholders (``contoso.sharepoint.com``,
``example.com``). Texts carry ``*-MARKER`` words: :data:`SECRET_MARKERS`
must never reach a stored ``parts_json`` / ``model_json``.
"""

from __future__ import annotations

import io
import re
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx
from pydantic_ai.messages import BinaryContent, UserPromptPart
from pydantic_ai.models.function import AgentInfo
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

# ---------------------------------------------------------------------------
# Placeholders
# ---------------------------------------------------------------------------
HOST = "contoso.sharepoint.com"
ONEDRIVE_HOST = "contoso-my.sharepoint.com"
SITE = f"https://{HOST}/sites/projects"
OTHER_SITE = f"https://{HOST}/sites/finance"
ONEDRIVE = f"https://{ONEDRIVE_HOST}/personal/user_example_com"

TEAM_ID = "11111111-2222-4333-8444-555555555555"
TEAM_2 = "66666666-7777-4888-9999-aaaaaaaaaaaa"
CHANNEL_ID = "19:abc@thread.tacv2"
MSG_1 = "1700000000001"
MSG_2 = "1700000000002"
MSG_SYSTEM = "1700000000003"
MSG_DELETED = "1700000000004"
REPLY_1 = "1700000000011"
CHAT_ID = "19:chat-1@thread.v2"

DRIVE = "b!projects-drive"
OTHER_DRIVE = "b!finance-drive"
ONEDRIVE_DRIVE = "b!onedrive-drive"
ROOT_ITEM = "item-root"
FOLDER_ITEM = "item-reports"
DOCX_ITEM = "item-docx"
PDF3_ITEM = "item-pdf3"
PDF25_ITEM = "item-pdf25"
PAGE_ITEM = "item-page"
OTHER_ITEM = "item-budget"
ONEDRIVE_ITEM = "item-notes"
DOCX_ID = f"{DRIVE}:{DOCX_ITEM}"
PDF3_ID = f"{DRIVE}:{PDF3_ITEM}"
PDF25_ID = f"{DRIVE}:{PDF25_ITEM}"
PAGE_ID = f"{DRIVE}:{PAGE_ITEM}"
OTHER_ID = f"{OTHER_DRIVE}:{OTHER_ITEM}"
FOLDER_ID = f"{DRIVE}:{FOLDER_ITEM}"
PAGE_SITE_ID = "aaaaaaaa-0000-4000-8000-000000000001"
PAGE_LIST_ITEM = "aaaaaaaa-0000-4000-8000-000000000002"

POST_TEXT = "POST-TEXT-MARKER The build is green."
CHAT_TEXT = "CHAT-TEXT-MARKER See you at ten."
REPLY_TEXT = "POST-TEXT-MARKER Thanks, noted."
SECRET_MARKERS = ("TEAM-NAME-MARKER", "CHANNEL-NAME-MARKER", "TEAMS-MSG-MARKER",
                  "SENDER-MARKER", "CHAT-MSG-MARKER", "CHAT-TOPIC-MARKER", "POST-TEXT-MARKER",
                  "CHAT-TEXT-MARKER", "FILE-TEXT-MARKER", "FILE-NAME-MARKER",
                  "PAGE-TEXT-MARKER", "SEARCH-SUMMARY-MARKER")

# The tools the scripted model knows (raw names; the turn prefixes the slug).
SUFFIXES = tuple("_" + n for n in (
    "teams_list_teams", "teams_list_channels", "teams_read_channel", "teams_read_replies",
    "teams_list_chats", "teams_read_chat", "teams_post_message", "teams_reply_message",
    "teams_send_chat_message", "files_search", "files_list_sites", "files_list_folder",
    "files_read", "files_read_page", "files_upload"))


def connector_bodies(tenant: str, client_id: str, secret: str) -> list[dict[str, Any]]:
    """The Teams and SharePoint entries of the run (on the mail entry's app
    registration: one sign-in for all), plus a second Teams entry without
    channel reads."""
    common = {"enabled": True, "audience": "everyone", "secret": {"client_secret": secret}}
    ms = {"tenant": tenant, "client_id": client_id}
    return [
        {**common, "slug": "work_teams", "type": "teams", "name": "Work Teams",
         "description": "The user's Microsoft Teams.",
         "config": {**ms, "allow_channel_post": True, "allow_chats": True,
                    "allow_chat_send": True}},
        {**common, "slug": "work_files", "type": "sharepoint", "name": "Work files",
         "description": "The user's SharePoint files.",
         "config": {**ms, "allow_upload": True, "sites": [SITE]}},
    ]


def chats_only_body(tenant: str, client_id: str, secret: str) -> dict[str, Any]:
    """A second ``teams`` entry with ``allow_channel_read`` off."""
    return {"enabled": True, "audience": "everyone", "secret": {"client_secret": secret},
            "slug": "chat_teams", "type": "teams", "name": "Teams chats",
            "description": "Teams chats only.",
            "config": {"tenant": tenant, "client_id": client_id, "allow_channel_read": False,
                       "allow_chats": True}}


def _json(status: int, data: Any) -> httpx.Response:
    return httpx.Response(status, json=data)


def _not_found() -> httpx.Response:
    return _json(404, {"error": {"code": "itemNotFound"}})


# ---------------------------------------------------------------------------
# Teams
# ---------------------------------------------------------------------------
def _message(mid: str, text: str, *, kind: str = "message", deleted: str | None = None,
             sender: str = "SENDER-MARKER Alice Example") -> dict[str, Any]:
    return {"id": mid, "messageType": kind, "createdDateTime": "2027-01-04T09:00:00Z",
            "deletedDateTime": deleted,
            "from": {"user": {"displayName": sender}} if kind == "message" else None,
            "body": {"contentType": "html", "content": f"<p>{text}</p>"},
            "attachments": [], "importance": "normal"}


class FakeTeams:
    """``/me/joinedTeams``, ``/teams/...`` and ``/chats/...`` of one user."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.teams = {
            TEAM_ID: {"id": TEAM_ID, "displayName": "TEAM-NAME-MARKER Project team",
                      "description": "The project team"},
            TEAM_2: {"id": TEAM_2, "displayName": "TEAM-NAME-MARKER Social", "description": ""},
        }
        self.channel = {"id": CHANNEL_ID, "displayName": "CHANNEL-NAME-MARKER General",
                        "description": "", "membershipType": "standard"}
        self.messages = [
            _message(MSG_1, "TEAMS-MSG-MARKER-1 The release is on <b>Friday</b>."),
            _message(MSG_2, "TEAMS-MSG-MARKER-2 Who reviews the plan?"),
            _message(MSG_SYSTEM, "<systemEventMessage/>", kind="systemEventMessage"),
            _message(MSG_DELETED, "", deleted="2027-01-04T10:00:00Z"),
        ]
        self.replies = [_message(REPLY_1, "TEAMS-MSG-MARKER-3 I do.",
                                 sender="SENDER-MARKER Bob Example")]
        self.members = [{"displayName": "SENDER-MARKER Alice Example"},
                        {"displayName": "SENDER-MARKER Bob Example"},
                        {"displayName": "User Example"}]
        self.chat = {"id": CHAT_ID, "topic": "CHAT-TOPIC-MARKER Lunch", "chatType": "group",
                     "lastUpdatedDateTime": "2027-01-04T09:30:00Z", "members": self.members}
        self.chat_messages = [_message("1700000000021", "CHAT-MSG-MARKER Ten o'clock?")]
        self._made = 0

    def _created(self, path: str, body: Any) -> httpx.Response:
        content = body.get("body") if isinstance(body, dict) else None
        content = content if isinstance(content, dict) else {}
        text, kind = content.get("content"), content.get("contentType")
        # Graph refuses a message without content or of another content type.
        if not isinstance(text, str) or not text or kind not in ("text", "html"):
            return _json(400, {"error": {"code": "BadRequest"}})
        self._made += 1
        self.posts.append({"path": path, "content_type": kind, "text": text})
        return _json(201, {"id": f"17000000009{self._made:02d}", "messageType": "message"})

    def route(self, method: str, path: str, params: dict[str, str],
              body: Any) -> httpx.Response | None:
        top = int(params.get("$top") or 50)
        if method == "GET" and path == "/me/joinedTeams":
            return _json(200, {"value": list(self.teams.values())})
        if method == "GET" and path == "/me/chats":
            return _json(200, {"value": [self.chat][:top]})
        found = re.fullmatch(r"/chats/([^/]+)(?:/(members|messages))?", path)
        if found:
            if found.group(1) != CHAT_ID:
                return _not_found()
            part = found.group(2)
            if method == "GET" and part is None:
                return _json(200, {k: self.chat[k] for k in ("id", "topic", "chatType")})
            if method == "GET" and part == "members":
                return _json(200, {"value": self.members})
            if method == "GET" and part == "messages":
                return _json(200, {"value": self.chat_messages[:top]})
            if method == "POST" and part == "messages":
                return self._created(path, body)
            return None
        found = re.fullmatch(r"/teams/([^/]+)(?:/channels(?:/([^/]+)(?:/messages"
                             r"(?:/([^/]+)(?:/(replies))?)?)?)?)?", path)
        if not found:
            return None
        team, channel, message, replies = found.groups()
        if team not in self.teams:
            return _not_found()
        if channel is None:
            if path.endswith("/channels"):
                return _json(200, {"value": [self.channel]}) if method == "GET" else None
            return _json(200, self.teams[team]) if method == "GET" else None
        if channel != CHANNEL_ID:
            return _not_found()
        if not path.endswith(("/messages", "/replies")) and message is None:
            return _json(200, self.channel) if method == "GET" else None
        if message is None:
            if method == "POST":
                return self._created(path, body)
            return _json(200, {"value": self.messages[:top]})
        node = next((m for m in self.messages if m["id"] == message), None)
        if node is None:
            return _not_found()
        if replies is None:
            return _json(200, node) if method == "GET" else None
        if method == "POST":
            return self._created(path, body)
        return _json(200, {"value": self.replies[:top]})


# ---------------------------------------------------------------------------
# SharePoint and OneDrive
# ---------------------------------------------------------------------------
def make_pdf(pages: int) -> bytes:
    """An unsigned PDF of ``pages`` pages (reportlab, uncompressed)."""
    from reportlab.pdfgen import canvas

    out = io.BytesIO()
    pdf = canvas.Canvas(out, pageCompression=0)
    for n in range(pages):
        pdf.drawString(72, 720, f"FILE-TEXT-MARKER page {n + 1}")
        pdf.showPage()
    pdf.save()
    return out.getvalue()


def make_docx() -> bytes:
    """A Word file whose text is more than one ``files_read`` part (20,000)."""
    from agents.webchat.docgen import build_docx

    line = "FILE-TEXT-MARKER " + "The plan covers scope, budget and risks. " * 4
    return build_docx("\n\n".join(f"{n}. {line}" for n in range(150)), "Project plan")


def _web(base: str, *parts: str) -> str:
    return base + "".join("/" + quote(p) for p in parts)


def _item(drive: str, item: str, name: str, web: str, *, size: int = 0,
          folder: bool = False, root: bool = False, path: str | None = None) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": item, "name": name, "webUrl": web, "size": size,
        "lastModifiedDateTime": "2027-01-03T08:00:00Z",
        "lastModifiedBy": {"user": {"displayName": "SENDER-MARKER Alice Example"}},
        "parentReference": {"driveId": drive, "path": path or f"/drives/{drive}/root:"},
        "eTag": f'"{{{item}}},1"',
    }
    if folder:
        node["folder"] = {"childCount": 0}
    else:
        node["file"] = {"mimeType": "application/octet-stream"}
    if root:
        node["root"] = {}
    return node


class FakeFiles:
    """Drives, items, the search, the site page and the download host."""

    def __init__(self) -> None:
        self.puts: list[dict[str, Any]] = []
        self.downloads: list[str] = []
        library = _web(SITE, "Shared Documents")
        self.content = {DOCX_ITEM: make_docx(), PDF3_ITEM: make_pdf(3),
                        PDF25_ITEM: make_pdf(25), OTHER_ITEM: make_docx(),
                        ONEDRIVE_ITEM: make_docx()}
        items = [
            _item(DRIVE, ROOT_ITEM, "Shared Documents", library, folder=True, root=True),
            _item(DRIVE, FOLDER_ITEM, "Reports", library + "/Reports", folder=True),
            _item(DRIVE, DOCX_ITEM, "FILE-NAME-MARKER Project plan.docx",
                  _web(SITE, "Shared Documents", "Project plan.docx")),
            _item(DRIVE, PDF3_ITEM, "FILE-NAME-MARKER Brief.pdf",
                  _web(SITE, "Shared Documents", "Brief.pdf")),
            _item(DRIVE, PDF25_ITEM, "FILE-NAME-MARKER Manual.pdf",
                  _web(SITE, "Shared Documents", "Manual.pdf")),
            _item(DRIVE, PAGE_ITEM, "News.aspx", _web(SITE, "SitePages", "News.aspx")),
            _item(OTHER_DRIVE, OTHER_ITEM, "FILE-NAME-MARKER Budget.docx",
                  _web(OTHER_SITE, "Shared Documents", "Budget.docx")),
            _item(ONEDRIVE_DRIVE, ONEDRIVE_ITEM, "FILE-NAME-MARKER Notes.docx",
                  _web(ONEDRIVE, "Documents", "Notes.docx")),
        ]
        self.items = {(n["parentReference"]["driveId"], n["id"]): n for n in items}
        for (drive, item), node in self.items.items():
            if item in self.content:
                node["size"] = len(self.content[item])
        self.items[(DRIVE, PAGE_ITEM)]["sharepointIds"] = {
            "siteId": PAGE_SITE_ID, "listItemUniqueId": PAGE_LIST_ITEM}
        self.children = {ROOT_ITEM: [FOLDER_ITEM, DOCX_ITEM, PDF3_ITEM, PDF25_ITEM, PAGE_ITEM],
                         FOLDER_ITEM: []}
        self.download_transport = httpx.MockTransport(self.download)

    # -- answers ------------------------------------------------------------
    def _node(self, drive: str, item: str) -> dict[str, Any]:
        node = dict(self.items[(drive, item)])
        if item in self.content:
            host = urlsplit(node["webUrl"]).netloc
            node["@microsoft.graph.downloadUrl"] = (
                f"https://{host}/_layouts/15/download.aspx?UniqueId={item}"
                f"&tempauth=fake-{item}")
        return node

    def _search(self) -> httpx.Response:
        hits = [{"hitId": item, "summary": f"SEARCH-SUMMARY-MARKER <c0>{item}</c0><ddd/>",
                 "resource": self._node(drive, item)}
                for drive, item in ((DRIVE, DOCX_ITEM), (DRIVE, PDF3_ITEM), (DRIVE, PAGE_ITEM),
                                    (OTHER_DRIVE, OTHER_ITEM), (ONEDRIVE_DRIVE, ONEDRIVE_ITEM))]
        return _json(200, {"value": [{"searchTerms": [], "hitsContainers": [
            {"hits": hits, "total": len(hits), "moreResultsAvailable": False}]}]})

    def _page(self) -> httpx.Response:
        text = {"@odata.type": "#microsoft.graph.textWebPart"}
        return _json(200, {
            "id": PAGE_LIST_ITEM, "title": "PAGE-TEXT-MARKER Team news",
            "webUrl": _web(SITE, "SitePages", "News.aspx"),
            "canvasLayout": {"horizontalSections": [{"columns": [
                {"webparts": [{**text, "innerHtml": "<h2>PAGE-TEXT-MARKER Welcome</h2>"
                                                    "<p>The office opens on Monday.</p>"}]},
                {"webparts": [{"@odata.type": "#microsoft.graph.standardWebPart",
                               "webPartType": "image", "data": {}},
                              {**text, "innerHtml": "<p>PAGE-TEXT-MARKER Parking is free."
                                                    "<script>x()</script></p>"}]},
            ]}]},
        })

    def _put(self, drive: str, folder: str, name: str, params: dict[str, str],
             content: bytes, content_type: str | None) -> httpx.Response:
        conflict = params.get("@microsoft.graph.conflictBehavior")
        record = {"drive": drive, "folder": folder, "name": name, "conflict": conflict,
                  "size": len(content), "content_type": content_type}
        self.puts.append(record)
        if conflict != "fail":
            record["status"] = 400
            return _json(400, {"error": {"code": "invalidRequest"}})
        if folder not in self.children or (drive, folder) not in self.items:
            record["status"] = 404
            return _not_found()
        taken = {self.items[(drive, c)]["name"] for c in self.children[folder]}
        if name in taken:
            record["status"] = 409
            return _json(409, {"error": {"code": "nameAlreadyExists"}})
        item = f"item-up-{len(self.puts)}"
        parent = self.items[(drive, folder)]
        node = _item(drive, item, name, parent["webUrl"] + "/" + quote(name),
                     size=len(content))
        self.items[(drive, item)] = node
        self.children[folder].append(item)
        record["status"] = 201
        return _json(201, node)

    def route(self, method: str, path: str, params: dict[str, str], body: Any,
              content: bytes, content_type: str | None) -> httpx.Response | None:
        if method == "POST" and path == "/search/query":
            return self._search()
        if method == "GET" and path == "/sites":
            return _json(200, {"value": [
                {"id": "site-1", "displayName": "Projects", "webUrl": SITE},
                {"id": "site-2", "displayName": "Finance", "webUrl": OTHER_SITE}]})
        if method == "GET" and path == f"/sites/{HOST}:/sites/projects":
            return _json(200, {"id": "site-1", "displayName": "Projects", "webUrl": SITE})
        if method == "GET" and path == f"/sites/{HOST}:/sites/projects:/drive/root":
            return _json(200, self._node(DRIVE, ROOT_ITEM))
        if method == "GET" and path == (f"/sites/{PAGE_SITE_ID}/pages/{PAGE_LIST_ITEM}"
                                        "/microsoft.graph.sitePage"):
            return self._page()
        found = re.fullmatch(r"/drives/([^/]+)/items/([^/:]+):/(.+):/content", path)
        if found and method == "PUT":
            return self._put(*found.groups(), params, content, content_type)
        found = re.fullmatch(r"/drives/([^/]+)/items/([^/:]+)(/children)?", path)
        if not found or method != "GET":
            return None
        drive, item, children = found.groups()
        if (drive, item) not in self.items:
            return _not_found()
        if children is None:
            return _json(200, self._node(drive, item))
        top = int(params.get("$top") or 50)
        listed = [self._node(drive, c) for c in self.children.get(item, [])]
        return _json(200, {"value": listed[:top]})

    async def download(self, request: httpx.Request) -> httpx.Response:
        """The pre-authenticated download host: no ``Authorization`` expected."""
        unique = parse_qs(request.url.query.decode("ascii")).get("UniqueId", [""])[0]
        self.downloads.append(unique)
        if (request.url.host not in (HOST, ONEDRIVE_HOST) or "authorization" in request.headers
                or unique not in self.content):
            return httpx.Response(404)
        return httpx.Response(200, content=self.content[unique])


class MsFakes:
    """Both doubles behind one ``route`` for the server's ``FakeGraph``."""

    def __init__(self) -> None:
        self.teams = FakeTeams()
        self.files = FakeFiles()

    @property
    def download_transport(self) -> httpx.MockTransport:
        return self.files.download_transport

    def route(self, request: httpx.Request, path: str, body: Any) -> httpx.Response | None:
        params = dict(request.url.params)
        answer = self.teams.route(request.method, path, params, body)
        if answer is None:
            answer = self.files.route(request.method, path, params, body, request.content,
                                      request.headers.get("content-type"))
        if answer is None and path.startswith(("/teams/", "/drives/")):
            # A path of these doubles they do not handle: Graph's 404, never
            # the server's other routes.
            answer = _not_found()
        return answer

    def reset(self) -> None:
        self.teams.posts.clear()
        self.files.puts.clear()
        self.files.downloads.clear()


def routes(fakes: MsFakes, prefix: str) -> list[Route]:
    """``GET <prefix>/ms/posts`` (the Teams POSTs) and ``GET <prefix>/ms/puts``
    (the upload PUTs, with their ``conflictBehavior``)."""

    async def posts(request: Request) -> Response:
        return JSONResponse({"posts": fakes.teams.posts})

    async def puts(request: Request) -> Response:
        return JSONResponse({"puts": fakes.files.puts, "downloads": len(fakes.files.downloads)})

    return [Route(f"{prefix}/ms/posts", posts, methods=["GET"]),
            Route(f"{prefix}/ms/puts", puts, methods=["GET"])]


# ---------------------------------------------------------------------------
# The scripted model's part
# ---------------------------------------------------------------------------
def is_tool_content(part: Any) -> bool:
    """The user message pydantic-ai adds after a tool's ``ToolReturn``
    content (a PDF a tool read): not the user's prompt."""
    if not isinstance(part, UserPromptPart) or isinstance(part.content, str):
        return False
    first = next(iter(part.content), None)
    return any(isinstance(x, BinaryContent) and str(x.identifier or "").startswith("tool:")
               for x in part.content) or (isinstance(first, str)
                                          and first.startswith("files_read "))


def tool_pdfs(messages: list[Any]) -> int:
    """The PDFs a tool handed to the model in ``messages``."""
    count = 0
    for message in messages:
        for part in getattr(message, "parts", ()):
            if isinstance(part, UserPromptPart) and not isinstance(part.content, str):
                count += sum(1 for x in part.content if isinstance(x, BinaryContent)
                             and str(x.identifier or "").startswith("tool:sharepoint:"))
    return count


def _named(info: AgentInfo, raw: str, prefix: str | None = None) -> str | None:
    for tool in info.function_tools:
        if prefix is not None and tool.name == prefix + raw:
            return tool.name
        if prefix is None and tool.name.endswith("_" + raw):
            return tool.name
    return None


def _got(outcomes: list[tuple[str, Any]], raw: str) -> list[Any]:
    return [r for n, r in outcomes if n.endswith("_" + raw) or n == raw]


def _teams(low: str, outcomes: list[tuple[str, Any]], info: AgentInfo) -> tuple | None:
    if "channel messages" in low or ("post" in low and "channel" in low) \
            or "channel reply" in low:
        read = _named(info, "teams_read_channel")
        if read is None:
            return ("text", "No Teams channel reads are available in this turn.", None)
        prefix = read[:-len("teams_read_channel")]
        teams = _got(outcomes, "teams_list_teams")
        if not teams:
            return ("call", prefix + "teams_list_teams", {})
        team = teams[-1]["teams"][0]["id"]
        channels = _got(outcomes, "teams_list_channels")
        if not channels:
            return ("call", prefix + "teams_list_channels", {"team_id": team})
        channel = channels[-1]["channels"][0]["id"]
        if "post" in low and "channel" in low:
            if not _got(outcomes, "teams_post_message"):
                return ("call", prefix + "teams_post_message",
                        {"team_id": team, "channel_id": channel, "text": POST_TEXT})
            return ("text", "The post is ready: confirm it in the card.", None)
        read_back = _got(outcomes, "teams_read_channel")
        if not read_back:
            return ("call", read, {"team_id": team, "channel_id": channel, "limit": 10})
        listed = read_back[-1]
        if "channel reply" in low:
            if not _got(outcomes, "teams_reply_message"):
                return ("call", prefix + "teams_reply_message",
                        {"team_id": team, "channel_id": channel,
                         "message_id": listed["messages"][0]["id"], "text": REPLY_TEXT})
            return ("text", "The reply is ready: confirm it in the card.", None)
        return ("text", f"Read {len(listed['messages'])} channel messages "
                        f"({listed['skipped']} skipped).", None)
    if "chat message" in low:
        send = _named(info, "teams_send_chat_message")
        if send is None:
            return ("text", "Sending chat messages is not available in this turn.", None)
        chats = send[:-len("teams_send_chat_message")] + "teams_list_chats"
        listed = _got(outcomes, "teams_list_chats")
        if not listed:
            return ("call", chats, {})
        if not _got(outcomes, "teams_send_chat_message"):
            return ("call", send, {"chat_id": listed[-1]["chats"][0]["id"], "text": CHAT_TEXT})
        return ("text", "The chat message is ready: confirm it in the card.", None)
    return None


def _upload(outcomes: list[tuple[str, Any]], info: AgentInfo) -> tuple:
    upload = _named(info, "files_upload")
    if upload is None:
        return ("text", "Uploading is not available in this turn.", None)
    prefix = upload[:-len("files_upload")]
    made = _got(outcomes, "create_excel_workbook")
    if not made:
        return ("call", "create_excel_workbook", {
            "filename": "Budget overview",
            "sheets": [{"name": "Budget", "columns": ["Item", "Amount"],
                        "rows": [["Travel", 1200], ["Hardware", 800]]}]})
    listed = _got(outcomes, "files_list_folder")
    if not listed:
        return ("call", prefix + "files_list_folder", {"site": SITE})
    if not _got(outcomes, "files_upload"):
        folder = next(i["id"] for i in listed[-1]["items"] if i["kind"] == "folder")
        return ("call", upload, {"chat_file_id": made[-1]["file_id"], "folder_id": folder})
    return ("text", "The upload is ready: confirm it in the card.", None)


def _files(low: str, outcomes: list[tuple[str, Any]], messages: list[Any],
           info: AgentInfo) -> tuple | None:
    wants = [(w, f) for w, f in (("other site", OTHER_ID), ("long pdf", PDF25_ID),
                                 ("short pdf", PDF3_ID), ("docx", DOCX_ID)) if w in low]
    if not (wants or "upload" in low or "site page" in low or "search files" in low):
        return None
    read = _named(info, "files_read")
    if read is None:
        return ("text", "No SharePoint connector is available in this turn.", None)
    prefix = read[:-len("files_read")]
    if "upload" in low:
        return _upload(outcomes, info)
    if "site page" in low:
        page = _got(outcomes, "files_read_page")
        if not page:
            return ("call", prefix + "files_read_page", {"file_id": PAGE_ID})
        return ("text", f"Read the page: {page[-1]['text_chars']} characters, "
                        f"{page[-1]['skipped']} web parts skipped.", None)
    if "search files" in low:
        found = _got(outcomes, "files_search")
        if not found:
            return ("call", prefix + "files_search", {"query": "project"})
        return ("text", f"Found {len(found[-1]['results'])} files; "
                        f"{found[-1]['filtered_out']} outside the allowed sites.", None)
    word, file_id = wants[0]
    parts = _got(outcomes, "files_read")
    if not parts:
        return ("call", read, {"file_id": file_id})
    last = parts[-1]
    if word == "short pdf":
        return ("text", f"I received {tool_pdfs(messages)} PDF file(s) with "
                        f"{last.get('pages')} pages.", None)
    if last.get("next_start") is not None:
        return ("call", read, {"file_id": file_id, "start": last["next_start"]})
    return ("text", f"Read the document: {last.get('text_chars')} characters in "
                    f"{len(parts)} parts.", None)


def decide(low: str, outcomes: list[tuple[str, Any]], messages: list[Any],
           info: AgentInfo) -> tuple | None:
    """The script's step for a Teams or SharePoint request, or None when the
    prompt asks for neither. Trigger words: "channel messages", "post ... in
    the channel", "channel reply", "chat message", "search files", "docx",
    "short pdf", "long pdf", "site page", "other site", "upload"."""
    return _files(low, outcomes, messages, info) or _teams(low, outcomes, info)


__all__ = ["CHANNEL_ID", "CHAT_ID", "DOCX_ID", "FOLDER_ID", "FakeFiles", "FakeTeams", "MsFakes",
           "OTHER_ID", "PAGE_ID", "PDF25_ID", "PDF3_ID", "SECRET_MARKERS", "SITE", "SUFFIXES",
           "TEAM_ID", "chats_only_body", "connector_bodies", "decide", "is_tool_content",
           "routes", "tool_pdfs"]
