"""The config of a ``builtin:sharepoint`` entry (``agents/sharepoint_views.py``).

Covered: the pins (site, library, path), both kinds of view, the stored form,
and that a refusal names the field and the rule and never a value.

Run:  python -m pytest tests/test_sharepoint_views.py
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from agents.sharepoint_views import (  # noqa: E402
    CalendarView,
    TableView,
    ViewConfigError,
    check_pins,
    clean_views,
    column_index,
    parse_views,
    site_host,
)
from tests.sharepoint_helpers import VIEWS  # noqa: E402

PINS = {"site": "example.sharepoint.com:/sites/planning", "library": "Documents",
        "path": "Team/Planning 2026.xlsx"}


def _views(**change):
    views = copy.deepcopy(VIEWS)
    views["planning"].update(change)
    return views


def test_the_example_config_parses_into_both_kinds():
    views = parse_views(VIEWS)
    assert isinstance(views["team"], TableView)
    assert views["team"].columns == ("Name", "Team", "ID")
    planning = views["planning"]
    assert isinstance(planning, CalendarView)
    assert planning.codes["I"] == "unavailable"
    assert planning.lookup.add == ("ID",) and planning.conflict.when == ("unavailable", "half_day")
    assert column_index("A") == 1 and column_index("XFD") == 16384


def test_the_stored_form_is_stable_and_holds_only_known_keys():
    stored = clean_views(VIEWS)
    assert stored == VIEWS
    assert clean_views(stored) == stored


SECRET = "s3cret-value"


@pytest.mark.parametrize("views, field", [
    ({}, "oauth.views"),
    ([], "oauth.views"),
    ({"Bad Name": VIEWS["team"]}, "oauth.views"),
    ({"team": {"kind": "pivot"}}, "oauth.views.team.kind"),
    ({"team": {**VIEWS["team"], "range": SECRET}}, "oauth.views.team"),
    ({"team": {**VIEWS["team"], "table": "1 " + SECRET}}, "oauth.views.team.table"),
    ({"team": {**VIEWS["team"], "columns": []}}, "oauth.views.team.columns"),
    ({"team": {**VIEWS["team"], "columns": ["Name", "Name"]}}, "oauth.views.team.columns"),
    (_views(sheet="{year}{year}"), "oauth.views.planning.sheet"),
    (_views(sheet="a/" + SECRET), "oauth.views.planning.sheet"),
    (_views(date_row=True), "oauth.views.planning.date_row"),
    (_views(date_row="8"), "oauth.views.planning.date_row"),
    (_views(first_row=8), "oauth.views.planning.first_row"),
    (_views(first_date_column="d"), "oauth.views.planning.first_date_column"),
    (_views(first_date_column="XFE"), "oauth.views.planning.first_date_column"),
    (_views(labels={"team": "B"}), "oauth.views.planning.labels"),
    (_views(labels={"member": "A", "role": "B"}), "oauth.views.planning.labels"),
    (_views(labels={"member": "A", "team": "A"}), "oauth.views.planning.labels"),
    (_views(labels={"member": "D"}), "oauth.views.planning.labels"),
    (_views(codes={}), "oauth.views.planning.codes"),
    (_views(codes={"H": "not a status " + SECRET}), "oauth.views.planning.codes"),
    (_views(codes={"H": "unmapped"}), "oauth.views.planning.codes"),
    (_views(stop_at=""), "oauth.views.planning.stop_at"),
    (_views(lookup={"view": "planning", "on": "Name", "add": ["ID"]}),
     "oauth.views.planning.lookup.view"),
    (_views(lookup={"view": "team", "on": "UserID", "add": ["ID"]}),
     "oauth.views.planning.lookup"),
    (_views(lookup={"view": "team", "on": "Name", "add": ["UserID"]}),
     "oauth.views.planning.lookup"),
    (_views(conflict={"kind": "Guard", "against": "Presence", "when": ["busy"]}),
     "oauth.views.planning.conflict.when"),
    (_views(conflict={"kind": "Guard", "against": "guard", "when": ["half_day"]}),
     "oauth.views.planning.conflict"),
])
def test_a_refusal_names_the_field_and_never_a_value(views, field):
    with pytest.raises(ViewConfigError) as refused:
        parse_views(views)
    text = str(refused.value)
    assert text.startswith(field + ":"), text
    assert SECRET not in text and "Bad Name" not in text


def test_a_conflict_needs_the_kind_label():
    views = _views(labels={"member": "A"})
    del views["planning"]["kinds"]
    with pytest.raises(ViewConfigError, match="needs labels.kind"):
        parse_views(views)


def test_at_most_ten_views():
    many = {f"v{i}": VIEWS["team"] for i in range(11)}
    with pytest.raises(ViewConfigError, match="1 to 10 views"):
        parse_views(many)


def test_pins_are_accepted_and_name_the_download_host():
    check_pins(PINS)
    assert site_host(PINS["site"]) == "example.sharepoint.com"
    check_pins({**PINS, "site": "example.sharepoint.com:/teams/a/b"})


@pytest.mark.parametrize("change, field", [
    ({"site": ""}, "oauth.site"),
    ({"site": "https://example.sharepoint.com/sites/planning"}, "oauth.site"),
    ({"site": "Example.sharepoint.com:/sites/planning"}, "oauth.site"),
    ({"site": "example.sharepoint.com.evil.test:/sites/planning"}, "oauth.site"),
    ({"site": "example.sharepoint.com:/sites/../x"}, "oauth.site"),
    ({"site": "graph.microsoft.com:/sites/planning"}, "oauth.site"),
    ({"library": ""}, "oauth.library"),
    ({"library": "a/b"}, "oauth.library"),
    ({"path": ""}, "oauth.path"),
    ({"path": "/Team/Planning.xlsx"}, "oauth.path"),
    ({"path": "Team/../Planning.xlsx"}, "oauth.path"),
    ({"path": "Team/Planning.xlsx?x=1"}, "oauth.path"),
    ({"path": "Team/Planning%20.xlsx"}, "oauth.path"),
    ({"path": "Team/Planning.docx"}, "oauth.path"),
    ({"path": "Team/" + SECRET}, "oauth.path"),
])
def test_a_bad_pin_is_refused_by_field(change, field):
    with pytest.raises(ViewConfigError) as refused:
        check_pins({**PINS, **change})
    text = str(refused.value)
    assert text.startswith(field + ":"), text
    assert SECRET not in text and "evil" not in text


# --- fix round 1: the gate checks the value that is stored -------------------

NFD_PATH = "Team/Plané.xlsx"  # "e" + combining acute: not composed (NFC)


@pytest.mark.parametrize("change", [
    {"path": "Team/Plan.xlsx\n"},
    {"path": " Team/Plan.xlsx"},
    {"path": "Team/Plan.xlsx "},
    {"path": NFD_PATH},
    {"library": " Documents "},
    {"library": "Documents\n"},
    {"library": "Libraryé"},
    {"site": " example.sharepoint.com:/sites/planning"},
    {"site": "example.sharepoint.com:/sites/planning\n"},
])
def test_a_pin_that_is_not_in_its_checked_form_is_refused(change):
    """`check_pins` returns nothing and the caller stores the raw value, so a
    value the check would have trimmed or composed must not pass."""
    (key, value), = change.items()
    with pytest.raises(ViewConfigError) as refused:
        check_pins({**PINS, **change})
    text = str(refused.value)
    assert text.startswith(f"oauth.{key}:"), text
    assert value not in text and value.strip() not in text


@pytest.mark.parametrize("cfg", [None, [], "site", 0, [("site", "x")]])
def test_pins_that_are_not_an_object_are_refused(cfg):
    with pytest.raises(ViewConfigError) as refused:
        check_pins(cfg)
    assert str(refused.value).startswith("oauth:")


@pytest.mark.parametrize("separator", [" ", " "])
def test_a_line_or_paragraph_separator_is_not_one_line(separator):
    for change, field in [({"path": f"Team/Pl{separator}an.xlsx"}, "oauth.path"),
                          ({"library": f"Docu{separator}ments"}, "oauth.library")]:
        with pytest.raises(ViewConfigError) as refused:
            check_pins({**PINS, **change})
        assert str(refused.value).startswith(field + ":")
    for views, field in [
        ({"team": {**VIEWS["team"], "columns": ["Name", f"Te{separator}am"]}},
         "oauth.views.team.columns"),
        (_views(stop_at=f"Sum{separator}mary"), "oauth.views.planning.stop_at"),
    ]:
        with pytest.raises(ViewConfigError) as refused:
            parse_views(views)
        assert str(refused.value).startswith(field + ":")


@pytest.mark.parametrize("column", ["status", "member", "Team", "KIND", "from", "To"])
def test_a_lookup_cannot_add_a_column_named_like_a_run_field(column):
    """The added columns sit in the run object beside member, team, kind,
    status, from and to: a table column of such a name would replace one."""
    views = _views(lookup={"view": "team", "on": "Name", "add": [column]})
    views["team"] = {"kind": "table", "table": "TeamMembers", "columns": ["Name", column]}
    with pytest.raises(ViewConfigError) as refused:
        parse_views(views)
    text = str(refused.value)
    assert text.startswith("oauth.views.planning.lookup.add:"), text
    assert "run field" in text


# --- fix round 1: rules that had no test ------------------------------------

@pytest.mark.parametrize("change, field", [
    ({"path": "Team\\Planning.xlsx"}, "oauth.path"),
    ({"path": "Team/Planning#1.xlsx"}, "oauth.path"),
    ({"path": "Team/Planning:1.xlsx"}, "oauth.path"),
    ({"path": "Team/Planning*.xlsx"}, "oauth.path"),
    ({"path": 'Team/"Planning".xlsx'}, "oauth.path"),
    ({"path": "Team/<Planning.xlsx"}, "oauth.path"),
    ({"path": "Team/Planning>.xlsx"}, "oauth.path"),
    ({"path": "Team/Plan|ning.xlsx"}, "oauth.path"),
    ({"path": "Team/./Planning.xlsx"}, "oauth.path"),
    ({"path": "Team//Planning.xlsx"}, "oauth.path"),
    ({"path": "Team/ Planning.xlsx"}, "oauth.path"),
    ({"path": "Team/Plan\x07ning.xlsx"}, "oauth.path"),
    ({"path": "Team/Plan\tning.xlsx"}, "oauth.path"),
    ({"path": "a" * 396 + ".xlsx"}, "oauth.path"),
    ({"path": 7}, "oauth.path"),
    ({"site": "example.sharepoint.com:/a/b/c/d/e"}, "oauth.site"),
    ({"site": "example.sharepoint.com:/sites/..."}, "oauth.site"),
    ({"site": "example.sharepoint.com:/sites/planning/"}, "oauth.site"),
    ({"site": "example.sharepoint.com:"}, "oauth.site"),
    ({"site": None}, "oauth.site"),
    ({"library": "a\\" + SECRET}, "oauth.library"),
    ({"library": "a/" + SECRET}, "oauth.library"),
    ({"library": SECRET * 11}, "oauth.library"),
    ({"library": None}, "oauth.library"),
])
def test_more_bad_pins_are_refused_by_field(change, field):
    with pytest.raises(ViewConfigError) as refused:
        check_pins({**PINS, **change})
    text = str(refused.value)
    assert text.startswith(field + ":"), text
    assert SECRET not in text and "Planning" not in text


def test_pins_at_their_limits_are_accepted():
    check_pins({**PINS, "path": "a" * 395 + ".xlsx"})          # 400 characters
    check_pins({**PINS, "path": "Team/PLANNING.XLSX"})        # the suffix in any case
    check_pins({**PINS, "library": "L" * 128})
    check_pins({**PINS, "site": "example.sharepoint.com:/a/b/c/d"})  # four segments


def _codes(n):
    return {f"C{i}": "unavailable" for i in range(n)}


@pytest.mark.parametrize("views, field", [
    (_views(codes={"H": "unavailable", " H": "available"}), "oauth.views.planning.codes"),
    (_views(codes=_codes(101)), "oauth.views.planning.codes"),
    (_views(codes={"H" * 17: "unavailable"}), "oauth.views.planning.codes"),
    (_views(codes={"H": 1}), "oauth.views.planning.codes"),
    (_views(lookup=False), "oauth.views.planning.lookup"),
    (_views(lookup=0), "oauth.views.planning.lookup"),
    (_views(lookup={"view": "team", "on": "Name", "add": ["ID"], "more": SECRET}),
     "oauth.views.planning.lookup"),
    (_views(conflict=False), "oauth.views.planning.conflict"),
    (_views(conflict=0), "oauth.views.planning.conflict"),
    (_views(first_date_column=4), "oauth.views.planning.first_date_column"),
    (_views(first_date_column=None), "oauth.views.planning.first_date_column"),
    (_views(sheet="{year}" + "s" * 28), "oauth.views.planning.sheet"),
    (_views(sheet="s" * 32), "oauth.views.planning.sheet"),
    (_views(sheet="a[" + SECRET), "oauth.views.planning.sheet"),
    (_views(sheet="a]" + SECRET), "oauth.views.planning.sheet"),
    (_views(sheet="a:" + SECRET), "oauth.views.planning.sheet"),
    (_views(sheet="{month}"), "oauth.views.planning.sheet"),
    (_views(first_row=1.5), "oauth.views.planning.first_row"),
    (_views(date_row=0), "oauth.views.planning.date_row"),
    ({"team": {**VIEWS["team"], "columns": [f"c{i}" for i in range(51)]}},
     "oauth.views.team.columns"),
    ({"team": {**VIEWS["team"], "columns": "Name"}}, "oauth.views.team.columns"),
    ({"team": {**VIEWS["team"], "table": "Team " + SECRET}}, "oauth.views.team.table"),
    ({"team": {**VIEWS["team"], "table": "Team\x07Members"}}, "oauth.views.team.table"),
    ({"team": {**VIEWS["team"], "table": "TeamMembers\n"}}, "oauth.views.team.table"),
    ({"team": SECRET}, "oauth.views.team"),
])
def test_more_refusals_name_the_field_and_never_a_value(views, field):
    with pytest.raises(ViewConfigError) as refused:
        parse_views(views)
    text = str(refused.value)
    assert text.startswith(field + ":"), text
    assert SECRET not in text


def test_views_at_their_limits_are_accepted():
    assert parse_views(_views(sheet="{year}" + "s" * 27))["planning"].sheet.endswith("s")
    assert len(parse_views(_views(sheet="s" * 31))["planning"].sheet) == 31
    assert len(parse_views(_views(codes={**_codes(98), "H": "unavailable", "½H": "half_day"}))
               ["planning"].codes) == 100
    columns = [f"c{i}" for i in range(50)]
    assert parse_views({"team": {**VIEWS["team"], "columns": columns}})["team"].columns \
        == tuple(columns)


# --- AMENDMENT 1: pinned row kinds ------------------------------------------

def _without(*keys, **change):
    views = _views(**change)
    for key in keys:
        del views["planning"][key]
    return views


def test_the_kinds_of_a_calendar_view_are_parsed_and_stored():
    planning = parse_views(VIEWS)["planning"]
    assert planning.kinds == ("Presence", "Guard")
    assert clean_views(VIEWS)["planning"]["kinds"] == ["Presence", "Guard"]
    # Stored in the checked form, as every other configured name.
    assert clean_views(_views(kinds=[" Presence", "Guard "]))["planning"]["kinds"] \
        == ["Presence", "Guard"]


def test_a_view_without_a_kind_label_has_no_kinds():
    views = _without("kinds", "conflict", labels={"member": "A", "team": "B"})
    assert parse_views(views)["planning"].kinds == ()
    assert "kinds" not in clean_views(views)["planning"]
    assert clean_views(views) == views


@pytest.mark.parametrize("views, field", [
    (_without("kinds"), "oauth.views.planning.kinds"),
    (_views(kinds=None), "oauth.views.planning.kinds"),
    (_views(kinds=[]), "oauth.views.planning.kinds"),
    (_views(kinds="Guard " + SECRET), "oauth.views.planning.kinds"),
    (_views(kinds={"Guard": SECRET}), "oauth.views.planning.kinds"),
    (_views(kinds=["Presence", "Guard", 7]), "oauth.views.planning.kinds"),
    (_views(kinds=["Presence", "Guard", True]), "oauth.views.planning.kinds"),
    (_views(kinds=["Presence", "Guard", ""]), "oauth.views.planning.kinds"),
    (_views(kinds=["Presence", "Guard", "Guard"]), "oauth.views.planning.kinds"),
    (_views(kinds=["Presence", "Guard", " Guard "]), "oauth.views.planning.kinds"),
    (_views(kinds=["Presence", "Guard", "x" * 61]), "oauth.views.planning.kinds"),
    (_views(kinds=["Presence", "Guard", SECRET + "\nline"]), "oauth.views.planning.kinds"),
    (_views(kinds=["Presence", "Guard", SECRET + "\u2028"  + "x"]),
     "oauth.views.planning.kinds"),
    (_views(kinds=["Presence", "Guard"] + [f"k{i}" for i in range(9)]),
     "oauth.views.planning.kinds"),
    # No kind label: the list would pin nothing.
    (_without("conflict", labels={"member": "A", "team": "B"}), "oauth.views.planning.kinds"),
    (_without("conflict", labels={"member": "A"}, kinds=None), "oauth.views.planning.kinds"),
    # A conflict compares two pinned kinds.
    (_views(kinds=["Presence", SECRET]), "oauth.views.planning.conflict.kind"),
    (_views(kinds=["Guard", SECRET]), "oauth.views.planning.conflict.against"),
    (_views(kinds=["Presence", "guard"]), "oauth.views.planning.conflict.kind"),
])
def test_a_kinds_refusal_names_the_field_and_never_a_value(views, field):
    with pytest.raises(ViewConfigError) as refused:
        parse_views(views)
    text = str(refused.value)
    assert text.startswith(field + ":"), text
    assert SECRET not in text


def test_kinds_at_their_limits_are_accepted():
    kinds = ["Presence", "Guard"] + [f"{i}" + "k" * 59 for i in range(8)]
    assert parse_views(_views(kinds=kinds))["planning"].kinds == tuple(kinds)


# --- an upload folder: the entry without a workbook --------------------------

from agents.sharepoint_views import check_entry, upload_config  # noqa: E402

SITE = {"site": PINS["site"], "library": PINS["library"]}
FOLDER = "Reports/RFP 2026"


def test_an_entry_without_upload_keys_has_no_upload_folder():
    assert upload_config({**PINS, "views": VIEWS}) == (None, False)


def test_an_upload_folder_and_its_switch_are_read():
    assert upload_config({**SITE, "upload_folder": FOLDER}) == (FOLDER, False)
    assert upload_config({**SITE, "upload_folder": FOLDER, "allow_upload": True}) \
        == (FOLDER, True)
    assert upload_config({**SITE, "upload_folder": FOLDER, "allow_upload": False}) \
        == (FOLDER, False)
    # Not required to name a file, and a single folder below the root is one.
    assert upload_config({**SITE, "upload_folder": "Reports"}) == ("Reports", False)
    assert upload_config({**SITE, "upload_folder": "a" * 400}) == ("a" * 400, False)


@pytest.mark.parametrize("folder", [
    "", " Reports", "Reports ", "Reports/ RFP", "Reports /RFP", "/Reports", "Reports/",
    "Reports//RFP", "Reports/./RFP", "Reports/../RFP", ".", "..",
    "Reports\\RFP", "Reports%20", "Reports?x", "Reports#1", "Reports:1", "Reports*",
    'Reports"', "Reports<", "Reports>", "Reports|", "Rep\x07orts", "Rep\torts",
    "Rep orts", "Reports/Planning.xlsx", "Reports/PLANNING.XLSX",
    "Plane\u0301", "a" * 401, 7, True, ["Reports"], {"x": SECRET},
])
def test_a_bad_upload_folder_is_refused_by_field(folder):
    with pytest.raises(ViewConfigError) as refused:
        upload_config({**SITE, "upload_folder": folder})
    text = str(refused.value)
    assert text.startswith("oauth.upload_folder:"), text
    assert SECRET not in text and "Reports" not in text


@pytest.mark.parametrize("value", ["true", 1, 0, "yes", [True], {"x": True}])
def test_allow_upload_is_a_json_boolean(value):
    with pytest.raises(ViewConfigError) as refused:
        upload_config({**SITE, "upload_folder": FOLDER, "allow_upload": value})
    assert str(refused.value).startswith("oauth.allow_upload:")


def test_allow_upload_requires_an_upload_folder():
    with pytest.raises(ViewConfigError) as refused:
        upload_config({**PINS, "views": VIEWS, "allow_upload": True})
    assert str(refused.value) == "oauth.allow_upload: requires oauth.upload_folder"
    # Switched off it asks nothing.
    assert upload_config({**PINS, "views": VIEWS, "allow_upload": False}) == (None, False)


def test_an_entry_is_a_workbook_an_upload_folder_or_both():
    assert set(check_entry({**PINS, "views": VIEWS})) == {"team", "planning"}
    assert check_entry({**SITE, "upload_folder": FOLDER}) is None
    assert check_entry({**SITE, "upload_folder": FOLDER, "allow_upload": True}) is None
    both = check_entry({**PINS, "views": VIEWS, "upload_folder": FOLDER,
                        "allow_upload": True})
    assert set(both) == {"team", "planning"}


@pytest.mark.parametrize("cfg, text", [
    ({**PINS}, "oauth.views:"),
    ({**PINS, "upload_folder": FOLDER}, "oauth.views:"),
    ({**SITE, "views": VIEWS}, "oauth.path:"),
    ({**SITE, "views": VIEWS, "upload_folder": FOLDER}, "oauth.path:"),
    ({**SITE}, "oauth: needs a workbook (path and views) or an upload_folder"),
    ({**SITE, "allow_upload": False},
     "oauth: needs a workbook (path and views) or an upload_folder"),
    ({**SITE, "allow_upload": True}, "oauth.allow_upload: requires oauth.upload_folder"),
    ({"site": PINS["site"], "upload_folder": FOLDER}, "oauth.library:"),
    ({"library": "Documents", "upload_folder": FOLDER}, "oauth.site:"),
    ({**SITE, "upload_folder": "Team/" + SECRET + ".xlsx"}, "oauth.upload_folder:"),
    ({**PINS, "views": {"Bad Name": VIEWS["team"]}}, "oauth.views:"),
])
def test_an_entry_that_is_neither_is_refused_by_field(cfg, text):
    with pytest.raises(ViewConfigError) as refused:
        check_entry(cfg)
    assert str(refused.value).startswith(text), str(refused.value)
    assert SECRET not in str(refused.value)


def test_check_pins_still_checks_a_path_that_is_there():
    # Absent: the entry decides (check_entry); present: the rule of today.
    check_pins(SITE)
    for path in ("", "Team/Planning.docx", 7):
        with pytest.raises(ViewConfigError) as refused:
            check_pins({**SITE, "path": path})
        assert str(refused.value).startswith("oauth.path:")


# --- the register and the documents folder ------------------------------------

from agents.sharepoint_views import (  # noqa: E402
    REVIEWED_AT_COLUMN,
    RegisterConfig,
    documents_folder_of,
    register_config,
    register_stored,
)

UPLOADING = {**SITE, "upload_folder": FOLDER, "allow_upload": True}
DOCS = "Reports/RFP 2026/Supplier documents"
REGISTER = {
    "path": "Reports/RFP supplier register.xlsx",
    "sheet": "Suppliers",
    "key": ["Event id", "Supplier"],
    "columns": ["Event id", "Title", "Status", "Supplier", "Remarks"],
    "manual_columns": ["Comment"],
}


def test_an_entry_without_the_keys_has_neither():
    for cfg in ({**PINS, "views": VIEWS}, UPLOADING, {**SITE, "upload_folder": FOLDER}):
        assert register_config(cfg) is None
        assert documents_folder_of(cfg) is None
        check_entry(cfg)


def test_a_register_is_read_into_its_checked_form():
    reg = register_config({**UPLOADING, "register": REGISTER})
    assert reg == RegisterConfig(
        path=REGISTER["path"], sheet="Suppliers", key=("Event id", "Supplier"),
        columns=("Event id", "Title", "Status", "Supplier", "Remarks"),
        manual_columns=("Comment",))
    assert register_stored(reg) == REGISTER
    assert list(register_stored(reg)) == ["path", "sheet", "key", "columns", "manual_columns"]
    # manual_columns is optional; absent or empty, it is not stored.
    for manual in ({}, {"manual_columns": []}, {"manual_columns": None}):
        bare = {k: v for k, v in REGISTER.items() if k != "manual_columns"} | manual
        reg = register_config({**UPLOADING, "register": bare})
        assert reg.manual_columns == ()
        assert "manual_columns" not in register_stored(reg)
    assert check_entry({**UPLOADING, "register": REGISTER}) is None


def test_a_register_at_its_limits_is_accepted():
    columns = [f"Column {i}" for i in range(30)]
    reg = register_config({**UPLOADING, "register": {
        "path": "a/" + "b" * 390 + ".xlsx", "sheet": "S" * 31,
        "key": columns[:3], "columns": columns,
        "manual_columns": [f"Manual {i}" for i in range(10)]}})
    assert len(reg.columns) == 30 and len(reg.manual_columns) == 10
    assert register_config({**UPLOADING, "register": {
        "path": "R.xlsx", "sheet": "S", "key": ["c" * 60], "columns": ["c" * 60]}})


def _register(**change):
    reg = dict(REGISTER)
    for k, v in change.items():
        if v is _DROP:
            reg.pop(k)
        else:
            reg[k] = v
    return {**UPLOADING, "register": reg}


_DROP = object()


@pytest.mark.parametrize("cfg, field", [
    (_register(path="Reports/" + SECRET + ".docx"), "oauth.register.path:"),
    (_register(path=" Reports/R.xlsx"), "oauth.register.path:"),
    (_register(path="Reports/../R.xlsx"), "oauth.register.path:"),
    (_register(path="Reports/R%20.xlsx"), "oauth.register.path:"),
    (_register(path=7), "oauth.register.path:"),
    (_register(path=_DROP), "oauth.register.path:"),
    (_register(sheet=""), "oauth.register.sheet:"),
    (_register(sheet="S" * 32), "oauth.register.sheet:"),
    (_register(sheet=" Suppliers"), "oauth.register.sheet:"),
    (_register(sheet="Sup/pliers"), "oauth.register.sheet:"),
    (_register(sheet="Sup[1]"), "oauth.register.sheet:"),
    (_register(sheet="Sup:1"), "oauth.register.sheet:"),
    (_register(sheet="'Suppliers"), "oauth.register.sheet:"),
    (_register(sheet="Suppliers'"), "oauth.register.sheet:"),
    (_register(sheet="history"), "oauth.register.sheet:"),
    (_register(sheet="Sup\tpliers"), "oauth.register.sheet:"),
    (_register(sheet=_DROP), "oauth.register.sheet:"),
    (_register(columns=[]), "oauth.register.columns:"),
    (_register(columns=[f"C{i}" for i in range(31)]), "oauth.register.columns:"),
    (_register(columns="Event id"), "oauth.register.columns:"),
    (_register(columns=_DROP), "oauth.register.columns:"),
    (_register(columns=["Event id", "Supplier", " " + SECRET]), "oauth.register.columns[2]:"),
    (_register(columns=["Event id", "Supplier", SECRET + " "]), "oauth.register.columns[2]:"),
    (_register(columns=["Event id", "Supplier", "Plané"]), "oauth.register.columns[2]:"),
    (_register(columns=["Event id", "Supplier", "a\nb"]), "oauth.register.columns[2]:"),
    (_register(columns=["Event id", "Supplier", "a b"]), "oauth.register.columns[2]:"),
    (_register(columns=["Event id", "Supplier", "x" * 61]), "oauth.register.columns[2]:"),
    (_register(columns=["Event id", "Supplier", 7]), "oauth.register.columns[2]:"),
    (_register(columns=["Event id", "Supplier", ""]), "oauth.register.columns[2]:"),
    (_register(columns=["Event id", "Supplier", "event ID"]), "oauth.register.columns[2]:"),
    (_register(columns=["Event id", "Supplier", "Reviewed at (UTC)"]),
     "oauth.register.columns[2]:"),
    (_register(columns=["Event id", "Supplier", "REVIEWED AT (utc)"]),
     "oauth.register.columns[2]:"),
    (_register(manual_columns=["Supplier"]), "oauth.register.manual_columns[0]:"),
    (_register(manual_columns=["SUPPLIER"]), "oauth.register.manual_columns[0]:"),
    (_register(manual_columns=["Comment", "comment"]), "oauth.register.manual_columns[1]:"),
    (_register(manual_columns=["Reviewed at (UTC)"]), "oauth.register.manual_columns[0]:"),
    (_register(manual_columns=[f"M{i}" for i in range(11)]),
     "oauth.register.manual_columns:"),
    (_register(manual_columns="Comment"), "oauth.register.manual_columns:"),
    (_register(manual_columns=[" " + SECRET]), "oauth.register.manual_columns[0]:"),
    (_register(key=[]), "oauth.register.key:"),
    (_register(key=["Event id", "Supplier", "Title", "Status"]), "oauth.register.key:"),
    (_register(key="Event id"), "oauth.register.key:"),
    (_register(key=_DROP), "oauth.register.key:"),
    (_register(key=["Event id", SECRET]), "oauth.register.key[1]:"),
    (_register(key=["Event id", "supplier"]), "oauth.register.key[1]:"),
    (_register(key=["Event id", "Event id"]), "oauth.register.key[1]:"),
    (_register(key=["Comment"]), "oauth.register.key[0]:"),
    (_register(key=[7]), "oauth.register.key[0]:"),
    (_register(extra=SECRET), "oauth.register: unknown key"),
    ({**UPLOADING, "register": [SECRET]}, "oauth.register: must be an object"),
    ({**UPLOADING, "register": SECRET}, "oauth.register: must be an object"),
    ({**UPLOADING, "register": {}}, "oauth.register.path:"),
])
def test_a_bad_register_is_refused_by_field_and_never_a_value(cfg, field):
    for call in (register_config, check_entry):
        with pytest.raises(ViewConfigError) as refused:
            call(cfg)
        text = str(refused.value)
        assert text.startswith(field), text
        assert SECRET not in text and "Supplier" not in text and "Reports" not in text


def test_the_reviewed_column_is_the_apps_own():
    assert REVIEWED_AT_COLUMN == "Reviewed at (UTC)"


@pytest.mark.parametrize("cfg", [
    {**SITE, "upload_folder": FOLDER, "register": REGISTER},
    {**SITE, "upload_folder": FOLDER, "allow_upload": False, "register": REGISTER},
    {**PINS, "views": VIEWS, "register": REGISTER},
])
def test_a_register_needs_allow_upload(cfg):
    for call in (register_config, check_entry):
        with pytest.raises(ViewConfigError) as refused:
            call(cfg)
        assert str(refused.value) == "oauth.register: requires oauth.allow_upload"


def test_a_documents_folder_is_read_exactly_as_given():
    assert documents_folder_of({**UPLOADING, "documents_folder": DOCS}) == DOCS
    assert documents_folder_of({**UPLOADING, "documents_folder": None}) is None
    assert documents_folder_of({**UPLOADING, "documents_folder": "a" * 400}) == "a" * 400
    assert check_entry({**UPLOADING, "documents_folder": DOCS, "register": REGISTER}) is None


@pytest.mark.parametrize("folder", [
    "", " Reports", "Reports ", "Reports//RFP", "Reports/../RFP", "Reports%20",
    "Reports/Planning.xlsx", "Plané", "a" * 401, 7, True, ["Reports"], {"x": SECRET},
])
def test_a_bad_documents_folder_is_refused_by_field(folder):
    for call in (documents_folder_of, check_entry):
        with pytest.raises(ViewConfigError) as refused:
            call({**UPLOADING, "documents_folder": folder})
        text = str(refused.value)
        assert text.startswith("oauth.documents_folder:"), text
        assert SECRET not in text and "Reports" not in text


@pytest.mark.parametrize("cfg", [
    {**SITE, "upload_folder": FOLDER, "documents_folder": DOCS},
    {**SITE, "upload_folder": FOLDER, "allow_upload": False, "documents_folder": DOCS},
])
def test_a_documents_folder_needs_allow_upload(cfg):
    for call in (documents_folder_of, check_entry):
        with pytest.raises(ViewConfigError) as refused:
            call(cfg)
        assert str(refused.value) == "oauth.documents_folder: requires oauth.allow_upload"


@pytest.mark.parametrize("workbook", [REGISTER["path"], REGISTER["path"].upper(),
                                      "reports/rfp SUPPLIER register.XLSX"])
def test_the_register_is_never_the_entrys_own_workbook(workbook):
    cfg = {**PINS, "path": workbook, "views": VIEWS, "upload_folder": FOLDER,
           "allow_upload": True, "register": REGISTER}
    for call in (register_config, check_entry):
        with pytest.raises(ViewConfigError) as refused:
            call(cfg)
        assert str(refused.value) == \
            "oauth.register.path: must not be the workbook in oauth.path"
    # Another workbook next to it is fine.
    assert register_config({**cfg, "path": PINS["path"]}).path == REGISTER["path"]


def test_either_key_needs_the_upload_folder_through_allow_upload():
    # allow_upload asks for upload_folder: without it the entry is refused
    # whatever else it holds.
    for extra in ({"register": REGISTER}, {"documents_folder": DOCS}):
        cfg = {**PINS, "views": VIEWS, "allow_upload": True, **extra}
        with pytest.raises(ViewConfigError) as refused:
            check_entry(cfg)
        assert str(refused.value) == "oauth.allow_upload: requires oauth.upload_folder"


# --- identifier columns (2.57.0) -----------------------------------------------

def test_identifier_columns_are_read_and_stored():
    reg = register_config(_register(identifier_columns=["Event id", "Supplier"]))
    assert reg.identifier_columns == ("Event id", "Supplier")
    stored = register_stored(reg)
    assert stored["identifier_columns"] == ["Event id", "Supplier"]
    assert list(stored) == ["path", "sheet", "key", "columns", "manual_columns",
                            "identifier_columns"]
    # A non-key column may be one too.
    assert register_config(_register(identifier_columns=["Title"])).identifier_columns \
        == ("Title",)
    assert check_entry(_register(identifier_columns=["Event id"])) is None


def test_without_identifier_columns_nothing_changes():
    for change in ({}, {"identifier_columns": None}, {"identifier_columns": []}):
        reg = register_config(_register(**change))
        assert reg.identifier_columns == ()
        assert "identifier_columns" not in register_stored(reg)
    # The default keeps every existing construction valid.
    assert RegisterConfig("R.xlsx", "S", ("a",), ("a",), ()).identifier_columns == ()


@pytest.mark.parametrize("value, field", [
    ("Event id", "oauth.register.identifier_columns:"),
    ({"Event id": True}, "oauth.register.identifier_columns:"),
    ([f"C{i}" for i in range(6)], "oauth.register.identifier_columns:"),
    ([SECRET], "oauth.register.identifier_columns[0]:"),
    (["Event id", "event id"], "oauth.register.identifier_columns[1]:"),
    (["Event id", "Event id"], "oauth.register.identifier_columns[1]:"),
    (["Comment"], "oauth.register.identifier_columns[0]:"),
    (["Reviewed at (UTC)"], "oauth.register.identifier_columns[0]:"),
    ([7], "oauth.register.identifier_columns[0]:"),
    ([None], "oauth.register.identifier_columns[0]:"),
])
def test_bad_identifier_columns_are_refused_by_field_and_position(value, field):
    for call in (register_config, check_entry):
        with pytest.raises(ViewConfigError) as refused:
            call(_register(identifier_columns=value))
        text = str(refused.value)
        assert text.startswith(field), text
        assert SECRET not in text and "Supplier" not in text and "Comment" not in text
