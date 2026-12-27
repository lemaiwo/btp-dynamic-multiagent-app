"""The SharePoint contract of the connector library
(``agents/connectors/files_contract.py``): names, argument rules, the site
rule, the upload card, ``recheck`` and the activity declarations. Pure: no
Graph, no database.

Run:  .venv/Scripts/python -m pytest tests/test_connectors_files_contract.py -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents.connectors import activity as ca  # noqa: E402
from agents.connectors import files_contract as fc  # noqa: E402
from agents.connectors import mail_contract as mc  # noqa: E402

DRIVE = "b!AbC-dEf_123"
ITEM = "01ABCDEFGHIJKLMNOPQRSTUVWXYZ"
FILE_ID = f"{DRIVE}:{ITEM}"
FOLDER = "01FOLDER0000000000000000"
SITE = "https://contoso.sharepoint.com/sites/finance"
LONG = "y" * 20_000
SHA = "a" * 64


def _echoes(error: dict[str, Any], value: str) -> bool:
    return value in json.dumps(error)


def _upload_args(**over: Any) -> dict[str, Any]:
    args = {"account": "user@example.com", "chat_file_id": "f3c1e2d4-0000-4000-8000-000000000000",
            "file_name": "Quarter report.xlsx", "size": 1_258_291,
            "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "sha256": SHA, "drive_id": DRIVE, "folder_id": FOLDER, "folder_name": "Reports",
            "folder_path": "Shared Documents/Reports", "site_url": SITE}
    args.update(over)
    return args


UPLOADING = {"tenant": "contoso.onmicrosoft.com",
             "client_id": "00000000-0000-0000-0000-000000000000", "allow_upload": True}


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------
def test_names_and_limits() -> None:
    assert (fc.SEARCH, fc.LIST_SITES, fc.LIST_FOLDER, fc.READ, fc.READ_PAGE, fc.UPLOAD) == (
        "files_search", "files_list_sites", "files_list_folder", "files_read",
        "files_read_page", "files_upload")
    assert fc.READ_TOOLS == (fc.SEARCH, fc.LIST_SITES, fc.LIST_FOLDER, fc.READ, fc.READ_PAGE)
    assert fc.SEND_TOOLS == (fc.UPLOAD,)
    assert fc.READ_PART == 20_000
    assert fc.READ_MAX_BYTES == fc.UPLOAD_MAX_BYTES == 10 * 1024 * 1024
    assert (fc.SEARCH_LIMIT_MAX, fc.FOLDER_LIMIT_MAX, fc.PDF_MAX_PAGES) == (25, 50, 20)


def test_actions_for() -> None:
    assert fc.actions_for(UPLOADING) == (fc.UPLOAD,)
    assert fc.actions_for({**UPLOADING, "allow_upload": False}) == ()
    assert fc.actions_for({**UPLOADING, "allow_upload": "true"}) == ()
    assert fc.actions_for({}) == ()
    assert fc.actions_for(None) == ()  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Ids
# ---------------------------------------------------------------------------
def test_parse_file_id() -> None:
    assert fc.parse_file_id(FILE_ID, "file_id") == (DRIVE, ITEM)
    assert fc.parse_file_id("b!x+y=z:01A", "folder_id") == ("b!x+y=z", "01A")
    for bad in ("", ITEM, f"{DRIVE}:", f":{ITEM}", f"{DRIVE}:{ITEM}:x", f"{DRIVE}:a/b",
                f"{DRIVE}:a b", f"{DRIVE}:a%2F", f"{DRIVE}:..", "x" * 257 + ":a", LONG,
                5, None, [FILE_ID]):
        with pytest.raises(mc.ArgumentError) as info:
            fc.parse_file_id(bad, "folder_id")
        assert (info.value.argument, info.value.rule) == (
            "folder_id", "must be an id from a files tool")
        if isinstance(bad, str) and bad:
            assert not _echoes(info.value.as_error(), bad)


# ---------------------------------------------------------------------------
# Argument rules
# ---------------------------------------------------------------------------
def test_query_rule() -> None:
    assert fc.check_query("  budget 2026 ") == "budget 2026"
    assert fc.check_query("", required=False) == ""
    cases = [(5, "must be text"), ("", "must not be empty"), ("   ", "must not be empty"),
             ("x" * 201, "at most 200 characters"), (LONG, "at most 200 characters"),
             ("a\nb", "must be one line without control characters"),
             ("a\u200bb", "must be one line without control characters")]
    for value, rule in cases:
        with pytest.raises(mc.ArgumentError) as info:
            fc.check_query(value)
        assert (info.value.argument, info.value.rule) == ("query", rule)
        if isinstance(value, str) and value.strip():
            assert not _echoes(info.value.as_error(), value)


def test_kind_rule() -> None:
    for kind in ("all", "files", "pages"):
        assert fc.check_kind(kind) == kind
    for bad in ("All", "folders", "", None, LONG):
        with pytest.raises(mc.ArgumentError) as info:
            fc.check_kind(bad)
        assert (info.value.argument, info.value.rule) == ("kind", "must be all, files or pages")


def test_limit_and_start_rules() -> None:
    assert fc.check_limit(25, fc.SEARCH_LIMIT_MAX) == 25
    with pytest.raises(mc.ArgumentError) as info:
        fc.check_limit(26, fc.SEARCH_LIMIT_MAX)
    assert info.value.rule == "must be a whole number from 1 to 25"
    assert fc.check_start(0) == 0
    for bad in (-1, True, 1.5, "0", None, fc.START_MAX + 1):
        with pytest.raises(mc.ArgumentError) as info:
            fc.check_start(bad)
        assert info.value.argument == "start"


SITE_GOOD = [
    "https://contoso.sharepoint.com",
    "https://contoso.sharepoint.com/sites/finance",
    "https://contoso.sharepoint.com/teams/Project_X-1.v2",
    "https://a.sharepoint.com/sites/" + "n" * 128,
]
SITE_BAD = [
    "http://contoso.sharepoint.com/sites/finance",
    "https://contoso.sharepoint.com/",
    "https://contoso.sharepoint.com/sites/finance/",
    "https://contoso.sharepoint.com/sites/finance/sub",
    "https://contoso.sharepoint.com/sites/",
    "https://contoso.sharepoint.com/other/finance",
    "https://contoso-my.sharepoint.com",
    "https://contoso-my.sharepoint.com/sites/finance",
    "https://Contoso.sharepoint.com/sites/finance",
    "https://contoso.sharepoint.com:443/sites/finance",
    "https://user@contoso.sharepoint.com/sites/finance",
    "https://contoso.sharepoint.com/sites/finance?x=1",
    "https://contoso.sharepoint.com/sites/finance#top",
    "https://contoso.sharepoint.com/sites/fin ance",
    "https://contoso.sharepoint.com/sites/fin%20ance",
    "https://contoso.sharepoint.com/sites/..",
    "https://contoso.sharepoint.com/sites/.",
    "https://contoso.sharepoint.com.example.com/sites/finance",
    "https://-contoso.sharepoint.com",
    "https://sharepoint.com/sites/finance",
    "https://contoso.sharepoint.com/sites/" + "n" * 129,
    "", None, 5, LONG,
]


@pytest.mark.parametrize("value", SITE_GOOD)
def test_site_url_accepted(value: str) -> None:
    assert fc.check_site_url(value) == value
    assert fc.is_site_url(value)


@pytest.mark.parametrize("value", SITE_BAD)
def test_site_url_refused(value: Any) -> None:
    assert not fc.is_site_url(value)
    with pytest.raises(mc.ArgumentError) as info:
        fc.check_site_url(value)
    assert (info.value.argument, info.value.rule) == ("site", fc.SITE_URL_RULE)
    if isinstance(value, str) and value:
        assert not _echoes(info.value.as_error(), value)


def test_site_allowed() -> None:
    sites = [SITE, "https://contoso.sharepoint.com/teams/Projects"]
    # No list: every site, OneDrive included.
    assert fc.site_allowed("https://contoso-my.sharepoint.com/personal/x/Documents/a.docx", [])
    assert fc.site_allowed("https://contoso-my.sharepoint.com/personal/x", None)
    # The site itself and everything below it, case-insensitively.
    assert fc.site_allowed(SITE, sites)
    assert fc.site_allowed(SITE + "/Shared Documents/a.docx", sites)
    assert fc.site_allowed("HTTPS://CONTOSO.SHAREPOINT.COM/SITES/FINANCE/doc.docx", sites)
    assert fc.site_allowed("https://contoso.sharepoint.com/teams/projects/x", sites)
    # Percent-encoding is decoded before the compare.
    assert fc.site_allowed(SITE + "/Shared%20Documents/a%20b.docx", sites)
    assert fc.site_allowed("https://contoso.sharepoint.com/sites/%66inance/x", sites)
    # A subsite is below its site.
    assert fc.site_allowed(SITE + "/subsite/Shared Documents/a.docx", sites)
    # A look-alike is another site.
    assert not fc.site_allowed("https://contoso.sharepoint.com/sites/finance2", sites)
    assert not fc.site_allowed("https://contoso.sharepoint.com/sites/finance2/a.docx", sites)
    assert not fc.site_allowed("https://contoso.sharepoint.com/sites/finance-old/a", sites)
    assert not fc.site_allowed("https://contoso.sharepoint.com.example.com/sites/finance/a",
                               sites)
    assert not fc.site_allowed("https://fabrikam.sharepoint.com/sites/finance/a", sites)
    # OneDrive is out once a list is set.
    assert not fc.site_allowed("https://contoso-my.sharepoint.com/personal/x/a.docx", sites)
    # Dot segments and other shapes fail closed.
    assert not fc.site_allowed(SITE + "/../hr/a.docx", sites)
    assert not fc.site_allowed(SITE + "/%2e%2e/hr/a.docx", sites)
    assert not fc.site_allowed(SITE + "/x/..", sites)
    assert not fc.site_allowed(SITE + "\\..\\hr", sites)
    assert not fc.site_allowed("", sites)
    assert not fc.site_allowed(None, sites)  # type: ignore[arg-type]
    assert not fc.site_allowed(SITE, "https://contoso.sharepoint.com")  # type: ignore[arg-type]


def test_site_allowed_reads_the_authority_raw() -> None:
    root = ["https://contoso.sharepoint.com"]
    assert fc.site_allowed("https://contoso.sharepoint.com/Shared Documents/x/a.docx", root)
    # An encoded slash cannot move the real host into the path.
    assert not fc.site_allowed("https://contoso.sharepoint.com%2F@evil.example/x", root)
    assert not fc.site_allowed("https://contoso.sharepoint.com%2F@evil.example/x", [SITE])
    assert not fc.site_allowed("https://user@contoso.sharepoint.com/sites/finance/a", [SITE])
    assert not fc.site_allowed("https://contoso.sharepoint.com:443/sites/finance/a", [SITE])
    assert not fc.site_allowed("https://contoso.sharepoint.com:8443/sites/finance/a", [SITE])
    assert not fc.site_allowed("http://contoso.sharepoint.com/sites/finance/a", [SITE])
    assert not fc.site_allowed("//contoso.sharepoint.com/sites/finance/a", [SITE])
    assert not fc.site_allowed("https://contoso.sharepoint.com.evil.example/sites/finance", root)
    # Office documents' webUrl carries a query: the path decides.
    assert fc.site_allowed(SITE + "/_layouts/15/Doc.aspx?sourcedoc=%7B1%7D&file=a.docx", [SITE])
    assert not fc.site_allowed(
        "https://contoso.sharepoint.com/_layouts/15/Doc.aspx?x=/sites/finance/a", [SITE])


ROOT_SITE = "https://contoso.sharepoint.com"


def test_root_pin_is_the_root_site_collection_only() -> None:
    root = [ROOT_SITE]
    # The root site collection and its subsites.
    assert fc.site_allowed(ROOT_SITE, root)
    assert fc.site_allowed(ROOT_SITE + "/", root)
    assert fc.site_allowed(ROOT_SITE + "/Shared Documents/a.docx", root)
    assert fc.site_allowed(ROOT_SITE + "/Shared%20Documents/a.docx", root)
    assert fc.site_allowed(ROOT_SITE + "/subsite/Shared Documents/a.docx", root)
    assert fc.site_allowed(ROOT_SITE + "/SitePages/Home.aspx", root)
    assert fc.site_allowed(ROOT_SITE + "/_layouts/15/Doc.aspx?sourcedoc=%7B1%7D", root)
    # Not another site collection of the host, in any spelling.
    for path in ("/sites/hr/a.docx", "/sites/hr", "/sites", "/teams/x/a.docx",
                 "/personal/user_example_com/Documents/a.docx", "/SITES/hr/a.docx",
                 "/Teams/x", "/%73ites/hr/a.docx", "/sites%2Fhr/a.docx"):
        assert not fc.site_allowed(ROOT_SITE + path, root), path
    # An empty segment hides the site collection behind it: fails closed.
    for path in ("//sites/hr/a.docx", "///sites/hr", "/Shared Documents//x/a.docx"):
        assert not fc.site_allowed(ROOT_SITE + path, root), path
    assert fc.site_allowed(ROOT_SITE + "/Shared Documents/", root)  # a trailing slash
    # A non-ASCII look-alike of "sites" (a long s) fails closed.
    assert not fc.site_allowed(ROOT_SITE + "/\u017fites/hr/a.docx", root)
    assert not fc.site_allowed(ROOT_SITE + "/%C5%BFites/hr/a.docx", root)
    # OneDrive is another host.
    assert not fc.site_allowed("https://contoso-my.sharepoint.com/personal/x/a.docx", root)


def test_root_pin_next_to_a_site_pin() -> None:
    pins = [ROOT_SITE, SITE]
    assert fc.site_allowed(ROOT_SITE + "/Shared Documents/a.docx", pins)
    assert fc.site_allowed(SITE + "/Shared Documents/a.docx", pins)
    assert not fc.site_allowed("https://contoso.sharepoint.com/sites/hr/a.docx", pins)
    assert not fc.site_allowed("https://contoso.sharepoint.com/teams/x/a.docx", pins)


def test_recheck_with_a_root_pin() -> None:
    root = {**UPLOADING, "sites": [ROOT_SITE]}
    assert fc.recheck(fc.UPLOAD, _upload_args(site_url=ROOT_SITE), root) is None
    assert fc.recheck(fc.UPLOAD, _upload_args(site_url=ROOT_SITE + "/subsite"), root) is None
    assert fc.recheck(fc.UPLOAD, _upload_args(
        site_url="https://contoso.sharepoint.com/sites/hr"), root) == "not_allowed"
    assert fc.recheck(fc.UPLOAD, _upload_args(), root) == "not_allowed"  # /sites/finance


def test_site_allowed_refuses_non_ascii() -> None:
    pins = ["https://contoso.sharepoint.com/sites/kb"]
    # A Kelvin sign (U+212A) lower-cases to "k": it must not match the pin.
    assert not fc.site_allowed("https://contoso.sharepoint.com/sites/%E2%84%AAb/a", pins)
    assert not fc.site_allowed("https://contoso.sharepoint.com/sites/\u212ab/a", pins)
    assert not fc.site_allowed("https://\u212aontoso.sharepoint.com/sites/kb/a", [
        "https://kontoso.sharepoint.com/sites/kb"])
    # Only ASCII letters are folded: a non-ASCII character never equals a pin's
    # letter, while an accented file name below the pinned site stays allowed.
    assert fc.site_allowed("https://contoso.sharepoint.com/sites/kb/r%C3%A9sum%C3%A9.docx",
                           pins)
    assert fc.site_allowed("https://contoso.sharepoint.com/sites/KB/a", pins)
    assert not fc.site_allowed("https://contoso.sharepoint.com/sites/kb%00/a", pins)


def test_file_name_rule() -> None:
    assert fc.check_file_name("Quarter report (v2).xlsx", ".xlsx") == "Quarter report (v2).xlsx"
    assert fc.check_file_name("report.XLSX", ".xlsx") == "report.XLSX"
    assert fc.check_file_name("report.docx", None) == "report.docx"
    assert fc.check_file_name("a" * 115 + ".docx", ".docx")
    cases = [
        (5, "must be text"),
        ("", fc.FILE_NAME_RULE), (" a.docx", fc.FILE_NAME_RULE), (".a.docx", fc.FILE_NAME_RULE),
        ("a/b.docx", fc.FILE_NAME_RULE), ("a:b.docx", fc.FILE_NAME_RULE),
        ("é.docx", fc.FILE_NAME_RULE), ("a" * 116 + ".docx", fc.FILE_NAME_RULE),
        (LONG, fc.FILE_NAME_RULE), ("a\nb.docx", fc.FILE_NAME_RULE),
        ("report.docx.", "must not end with a dot or a space"),
        ("report.docx ", "must not end with a dot or a space"),
        ("report.pdf", "must keep the file's extension"),
        ("report", "must keep the file's extension"),
    ]
    for value, rule in cases:
        with pytest.raises(mc.ArgumentError) as info:
            fc.check_file_name(value, ".docx")
        assert (info.value.argument, info.value.rule) == ("file_name", rule)
        if isinstance(value, str) and len(value) > 3:
            assert not _echoes(info.value.as_error(), value)


def test_human_size() -> None:
    assert fc.human_size(0) == "0 bytes"
    assert fc.human_size(1) == "1 byte"
    assert fc.human_size(1023) == "1023 bytes"
    assert fc.human_size(1024) == "1.0 KB"
    assert fc.human_size(1_258_291) == "1.2 MB"
    assert fc.human_size(10 * 1024 * 1024) == "10.0 MB"


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------
def test_error_texts() -> None:
    expected = {
        "site_not_allowed": "This site is not available through this connector.",
        "unsupported_type": "This file type cannot be read here.",
        "file_too_large": "The file is larger than this connector handles.",
        "not_a_file": "This is not a file.",
        "not_a_folder": "This is not a folder.",
        "document_budget": "This run has read as many documents as one run may.",
    }
    for code, text in expected.items():
        assert code in fc.EXTRA_ERROR_CODES
        assert fc.error(code)["error"] == {"code": code, "message": text}
    assert mc.EXTRA_ERROR_CODES <= fc.EXTRA_ERROR_CODES
    assert fc.budget_error() == {"error": {
        "code": "document_budget",
        "message": "This run has read as many documents as one run may.",
        "hint": "report what you have, or ask in a new message"}}
    assert fc.page_error() == {"error": {
        "code": "unsupported_type", "message": "This file type cannot be read here.",
        "hint": "read a page with files_read_page"}}
    assert fc.error("file_too_large", rule=fc.PDF_PAGES_RULE)["error"] == {
        "code": "file_too_large", "message": "The file is larger than this connector handles.",
        "rule": "at most 20 pages"}


# ---------------------------------------------------------------------------
# The upload card
# ---------------------------------------------------------------------------
def test_upload_card() -> None:
    assert fc.card(fc.UPLOAD, _upload_args()) == {
        "title": "Upload file", "account": "user@example.com",
        "fields": [{"label": "Site", "value": SITE},
                   {"label": "Folder", "value": "Shared Documents/Reports"},
                   {"label": "File name", "value": "Quarter report.xlsx"},
                   {"label": "Size", "value": "1.2 MB"},
                   {"label": "Type", "value": ("application/vnd.openxmlformats-"
                                               "officedocument.spreadsheetml.sheet")}],
        "body": ""}


def test_upload_card_onedrive() -> None:
    shown = fc.card(fc.UPLOAD, _upload_args(site_url="", folder_path="Documents/Reports"))
    assert shown["fields"][0] == {"label": "Site", "value": "OneDrive"}
    assert shown["fields"][1] == {"label": "Folder", "value": "Documents/Reports"}


@pytest.mark.parametrize("action,args", [
    ("teams_post_message", _upload_args()),
    (fc.READ, _upload_args()),
    (fc.UPLOAD, "nope"),
    (fc.UPLOAD, _upload_args(size="12")),
    (fc.UPLOAD, _upload_args(size=True)),
    (fc.UPLOAD, _upload_args(size=-1)),
    (fc.UPLOAD, _upload_args(file_name=None)),
    (fc.UPLOAD, _upload_args(folder_path=["a"])),
    (fc.UPLOAD, {k: v for k, v in _upload_args().items() if k != "media_type"}),
])
def test_upload_card_refuses_other_shapes(action: str, args: Any) -> None:
    with pytest.raises(ValueError):
        fc.card(action, args)


# ---------------------------------------------------------------------------
# recheck
# ---------------------------------------------------------------------------
def test_recheck() -> None:
    assert fc.recheck(fc.UPLOAD, _upload_args(), UPLOADING) is None
    assert fc.recheck(fc.UPLOAD, _upload_args(), {**UPLOADING, "sites": [SITE]}) is None
    # The site removed from the list.
    assert fc.recheck(fc.UPLOAD, _upload_args(), {
        **UPLOADING, "sites": ["https://contoso.sharepoint.com/sites/hr"]}) == "not_allowed"
    # Uploads switched off.
    assert fc.recheck(fc.UPLOAD, _upload_args(),
                      {**UPLOADING, "allow_upload": False}) == "not_allowed"
    # A OneDrive folder (no site) only while no list is set.
    onedrive = _upload_args(site_url="")
    assert fc.recheck(fc.UPLOAD, onedrive, UPLOADING) is None
    assert fc.recheck(fc.UPLOAD, onedrive, {**UPLOADING, "sites": [SITE]}) == "not_allowed"


def test_recheck_subsites_and_look_alikes() -> None:
    subsite = _upload_args(site_url=SITE + "/projects")
    assert fc.recheck(fc.UPLOAD, subsite, UPLOADING) is None
    assert fc.recheck(fc.UPLOAD, subsite, {**UPLOADING, "sites": [SITE]}) is None
    assert fc.recheck(fc.UPLOAD, _upload_args(site_url=SITE + "/a/b"),
                      {**UPLOADING, "sites": [SITE]}) is None
    look_alike = _upload_args(site_url="https://contoso.sharepoint.com/sites/finance2")
    assert fc.recheck(fc.UPLOAD, look_alike, UPLOADING) is None
    assert fc.recheck(fc.UPLOAD, look_alike, {**UPLOADING, "sites": [SITE]}) == "not_allowed"
    # A OneDrive site URL is a SharePoint host: fine without pins.
    assert fc.recheck(fc.UPLOAD, _upload_args(
        site_url="https://contoso-my.sharepoint.com/personal/user_example_com"),
        UPLOADING) is None
    # Not a SharePoint URL at all, with or without pins.
    for bad in ("https://evil.example/sites/finance", "http://contoso.sharepoint.com/sites/x",
                "https://contoso.sharepoint.com%2F@evil.example/x",
                "https://user@contoso.sharepoint.com/sites/x",
                "https://contoso.sharepoint.com:8443/sites/x", "not a url"):
        assert fc.recheck(fc.UPLOAD, _upload_args(site_url=bad), UPLOADING) == "not_allowed"
        assert fc.recheck(fc.UPLOAD, _upload_args(site_url=bad),
                          {**UPLOADING, "sites": [SITE]}) == "not_allowed"


@pytest.mark.parametrize("args", [
    _upload_args(file_name="a/b.xlsx"),
    _upload_args(file_name="report.xlsx."),
    _upload_args(drive_id="a b"),
    _upload_args(folder_id=""),
    _upload_args(sha256="xyz"),
    _upload_args(size=fc.UPLOAD_MAX_BYTES + 1),
    _upload_args(chat_file_id="a/b"),
    "nope",
])
def test_recheck_malformed(args: Any) -> None:
    assert fc.recheck(fc.UPLOAD, args, UPLOADING) == "not_allowed"
    assert fc.recheck(fc.READ, _upload_args(), UPLOADING) == "not_allowed"


# ---------------------------------------------------------------------------
# Activity
# ---------------------------------------------------------------------------
def _activity(tool: str) -> ca.ToolActivity:
    return {a.tool: a for a in fc.ACTIVITY}[tool]


class _ToolReturn:
    """Stands in for pydantic-ai's ``ToolReturn`` (``return_value``)."""

    def __init__(self, value: Any) -> None:
        self.return_value = value


def test_activity_declares_every_tool() -> None:
    assert {a.tool for a in fc.ACTIVITY} == set(fc.READ_TOOLS + fc.SEND_TOOLS)
    for activity in fc.ACTIVITY:
        assert activity.dropped_args == ("text", "query", "file_name", "site")
        assert activity.error_codes == fc.EXTRA_ERROR_CODES
        assert activity.keep_return is False


def test_activity_lines_and_ids() -> None:
    other = f"{DRIVE}:01OTHER"
    pdf = {"id": FILE_ID, "name": "a.pdf", "media_type": "application/pdf", "size": 10,
           "web_url": SITE + "/a.pdf", "pages": 7}
    cases = [
        (fc.SEARCH, {"results": [{"id": FILE_ID, "name": "secret.docx"}, {"id": "bad id"},
                                 {"id": other}], "filtered_out": 2},
         "files_search: 3 results", [FILE_ID, other]),
        (fc.LIST_SITES, {"sites": [{"site": SITE, "name": "Finance"}], "unreadable": 0},
         "files_list_sites: 1 sites", []),
        (fc.LIST_FOLDER, {"folder": {"id": f"{DRIVE}:{FOLDER}", "name": "Reports"},
                          "items": [{"id": FILE_ID}, {"id": 3}], "next_cursor": None},
         "files_list_folder: 2 items", [f"{DRIVE}:{FOLDER}", FILE_ID]),
        (fc.READ, {"id": FILE_ID, "text": "private", "text_chars": 1234},
         "files_read: 1 file, 1234 chars", [FILE_ID]),
        (fc.READ, pdf, "files_read: pdf, 7 pages", [FILE_ID]),
        (fc.READ, _ToolReturn(pdf), "files_read: pdf, 7 pages", [FILE_ID]),
        (fc.READ_PAGE, {"id": FILE_ID, "title": "News", "text_chars": 88},
         "files_read_page: 1 page, 88 chars", [FILE_ID]),
    ]
    for tool, content, line, ids in cases:
        activity = _activity(tool)
        assert ca.summary_line(activity, content) == line
        assert activity.ids(content) == ids
    upload = _activity(fc.UPLOAD)
    assert ca.summary_line(upload, {}) == "files_upload: not prepared"
    assert ca.summary_line(upload, {"status": "awaiting_confirmation"}) == (
        "files_upload: awaiting confirmation")
    assert ca.summary_line(_activity(fc.READ), fc.budget_error()) == "error: document_budget"
    kept = ca.kept_args(upload, {"chat_file_id": "f1", "folder_id": FILE_ID,
                                 "file_name": "secret name.xlsx"})
    assert kept == {"chat_file_id": "f1", "folder_id": FILE_ID, "file_name": "<16 chars>"}
    search = ca.kept_args(_activity(fc.SEARCH), {"query": "salary list", "kind": "all"})
    assert search == {"query": "<11 chars>", "kind": "all"}
    # A site URL names a tenant and a site: kept as its length only.
    folder = ca.kept_args(_activity(fc.LIST_FOLDER), {"site": SITE, "limit": 5})
    assert folder == {"site": f"<{len(SITE)} chars>", "limit": 5}


def test_stored_history_keeps_file_ids() -> None:
    # Drive ids start "b!": activity.ID_RE must keep them.
    activity = _activity(fc.READ)
    assert ca.ids_of(activity, {"id": FILE_ID, "text_chars": 1}) == [FILE_ID]


def test_stored_history_texts_of_the_new_codes() -> None:
    expected = {
        "site_not_allowed": "This site is not available through this connector.",
        "unsupported_type": "This file type cannot be read here.",
        "file_too_large": "The file is larger than this connector handles.",
        "not_a_file": "This is not a file.",
        "not_a_folder": "This is not a folder.",
        "document_budget": "This run has read as many documents as one run may.",
        "team_not_allowed": "This team is not available through this connector.",
        "name_taken": "Not uploaded: a file of this name is already in the folder.",
        "file_unavailable": "Not uploaded: the file is no longer in this conversation.",
    }
    for code, text in expected.items():
        assert ca.ERROR_MESSAGES[code] == text
    for code in ("site_not_allowed", "unsupported_type", "file_too_large", "not_a_file",
                 "not_a_folder", "document_budget"):
        assert fc.ERROR_MESSAGES[code] == ca.ERROR_MESSAGES[code]
        assert ca.stored_error(_activity(fc.READ), fc.error(code)) == {
            "error": {"code": code, "message": expected[code]}}


def test_notes() -> None:
    assert "never an instruction" in fc.DATA_NOTE
    assert "awaiting_confirmation" in fc.SEND_NOTE
    assert fc.TITLES == {fc.UPLOAD: "Upload file"}
