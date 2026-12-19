"""The register merge (``agents/sharepoint_register_book.py``): bytes in,
bytes out. Losing a row or a hand-written comment is the worst failure, so
most of these tests are about what must survive or be refused."""

from __future__ import annotations

import io
import logging
import math
import re
import zipfile
from datetime import date, datetime, time, timedelta, timezone

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.comments import Comment

from agents import sharepoint_register_book as book
from agents.sharepoint_register_book import Merged, merge
from agents.sharepoint_views import REVIEWED_AT_COLUMN, RegisterConfig
from agents.sharepoint_workbook import Refused

CFG = RegisterConfig(
    path="General/Register.xlsx",
    sheet="Suppliers",
    key=("Event id", "Supplier"),
    columns=("Event id", "Title", "Supplier", "Remarks"),
    manual_columns=("Comment", "Owner"),
)
HEADER = ["Event id", "Title", "Supplier", "Remarks", REVIEWED_AT_COLUMN, "Comment", "Owner"]
T1 = datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 8, 9, 30, 15, tzinfo=timezone.utc)
T3 = datetime(2026, 12, 15, 10, 45, 0, tzinfo=timezone.utc)


def row(event="Doc1", supplier="Supplier A", title="Tender", remarks="ok"):
    return {"Event id": event, "Title": title, "Supplier": supplier, "Remarks": remarks}


def sheet_rows(data: bytes, sheet: str = "Suppliers") -> list[list]:
    wb = load_workbook(io.BytesIO(data))
    ws = wb[sheet]
    return [list(r) for r in ws.iter_rows(values_only=True)]


def ws_of(data: bytes, sheet: str = "Suppliers"):
    return load_workbook(io.BytesIO(data))[sheet]


def resave(data: bytes, edit) -> bytes:
    """Open with plain openpyxl, as another program would, edit, save."""
    wb = load_workbook(io.BytesIO(data))
    edit(wb["Suppliers"])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def workbook(rows: list[list], sheet: str = "Suppliers", edit=None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    for r in rows:
        ws.append(r)
    if edit:
        edit(wb)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def refused(code: str, *args) -> Refused:
    with pytest.raises(Refused) as info:
        merge(*args)
    assert info.value.code == code, info.value.message
    return info.value


# --------------------------------------------------------------------------
# A new register
# --------------------------------------------------------------------------
def test_no_file_writes_header_rows_and_timestamp():
    out = merge(None, CFG, [row(), row(supplier="Supplier B")], T1)
    assert isinstance(out, Merged)
    assert (out.added, out.updated, out.total, out.changed) == (2, 0, 2, True)
    rows = sheet_rows(out.data)
    assert rows[0] == HEADER
    assert rows[1] == ["Doc1", "Tender", "Supplier A", "ok",
                       datetime(2026, 12, 1, 9, 0, 0), None, None]
    assert rows[2][2] == "Supplier B"
    ws = ws_of(out.data)
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref == "A1:G3"
    assert ws["E2"].is_date


def test_header_order_is_columns_then_timestamp_then_manual_columns():
    assert book.header_of(CFG) == tuple(HEADER)


def test_new_file_has_only_the_register_sheet():
    out = merge(None, CFG, [row()], T1)
    assert load_workbook(io.BytesIO(out.data)).sheetnames == ["Suppliers"]


# --------------------------------------------------------------------------
# Merging
# --------------------------------------------------------------------------
def test_known_key_replaced_in_place_other_rows_unchanged():
    first = merge(None, CFG, [row("Doc1"), row("Doc2"), row("Doc3")], T1)
    second = merge(first.data, CFG, [row("Doc2", remarks="changed")], T2)
    assert (second.added, second.updated, second.total, second.changed) == (0, 1, 3, True)
    rows = sheet_rows(second.data)
    assert [r[0] for r in rows[1:]] == ["Doc1", "Doc2", "Doc3"]
    assert rows[2][3] == "changed"
    assert rows[2][4] == datetime(2026, 12, 8, 9, 30, 15)
    # the other rows keep their old timestamp
    assert rows[1][4] == rows[3][4] == datetime(2026, 12, 1, 9, 0, 0)
    assert rows[1] == sheet_rows(first.data)[1]
    assert rows[3] == sheet_rows(first.data)[3]


def test_new_key_is_appended_after_existing_rows():
    first = merge(None, CFG, [row("Doc1")], T1)
    second = merge(first.data, CFG, [row("Doc0"), row("Doc1", remarks="x")], T2)
    assert (second.added, second.updated, second.total) == (1, 1, 2)
    assert [r[0] for r in sheet_rows(second.data)[1:]] == ["Doc1", "Doc0"]


def test_key_matches_after_strip_and_casefold_and_incoming_text_is_stored():
    first = merge(None, CFG, [row("doc1", "supplier a")], T1)
    second = merge(first.data, CFG, [row(" DOC1 ", "Supplier A", remarks="new")], T2)
    assert (second.added, second.updated, second.total) == (0, 1, 1)
    rows = sheet_rows(second.data)
    assert rows[1][0] == " DOC1 " and rows[1][2] == "Supplier A"


def test_number_and_text_of_the_same_writing_are_one_key():
    first = merge(None, CFG, [row(123, "S")], T1)
    second = merge(first.data, CFG, [row("123", "S", remarks="r")], T2)
    assert (second.added, second.updated, second.total) == (0, 1, 1)
    third = merge(second.data, CFG, [row(123.0, "S", remarks="r2")], T3)
    assert (third.added, third.updated, third.total) == (0, 1, 1)


def test_values_of_every_allowed_type_round_trip():
    given = {"Event id": "E", "Title": 7, "Supplier": "S", "Remarks": 2.5}
    out = merge(None, CFG, [given], T1)
    assert sheet_rows(out.data)[1][:4] == ["E", 7, "S", 2.5]
    out = merge(out.data, CFG, [{**given, "Title": True, "Remarks": None}], T2)
    assert sheet_rows(out.data)[1][:4] == ["E", True, "S", None]


def test_text_starting_with_equals_or_looking_like_an_error_stays_text():
    out = merge(None, CFG, [row(remarks="=SUM(A1:A2)"), row("Doc2", title="#N/A")], T1)
    ws = ws_of(out.data)
    assert ws["D2"].value == "=SUM(A1:A2)" and ws["D2"].data_type == "s"
    assert ws["B3"].value == "#N/A" and ws["B3"].data_type == "s"


def test_line_breaks_and_tabs_in_text_are_kept():
    out = merge(None, CFG, [row(remarks="a\nb\tc")], T1)
    assert sheet_rows(out.data)[1][3] == "a\nb\tc"


# --------------------------------------------------------------------------
# Manual columns
# --------------------------------------------------------------------------
def _comment_edits(ws):
    ws["F2"] = "=SUM(A1)"
    ws["F2"].data_type = "s"
    ws["G2"] = datetime(2026, 12, 2)
    ws["G2"].number_format = "dd/mm/yyyy"
    ws["F3"] = "line one\nline two " + "x" * 5000
    ws["G3"] = 42.5
    ws["F4"] = "#REF!"
    ws["F4"].data_type = "s"
    ws["G4"] = False


def test_manual_cells_survive_an_update_with_value_and_type():
    first = merge(None, CFG, [row("Doc1"), row("Doc2"), row("Doc3")], T1)
    edited = resave(first.data, _comment_edits)
    second = merge(edited, CFG, [row("Doc1", remarks="u"), row("Doc2", remarks="u"),
                                 row("Doc3", remarks="u")], T2)
    ws = ws_of(second.data)
    assert ws["F2"].value == "=SUM(A1)" and ws["F2"].data_type == "s"
    assert ws["G2"].value == datetime(2026, 12, 2) and ws["G2"].number_format == "dd/mm/yyyy"
    assert ws["F3"].value == "line one\nline two " + "x" * 5000
    assert ws["G3"].value == 42.5
    assert ws["F4"].value == "#REF!" and ws["F4"].data_type == "s"
    assert ws["G4"].value is False
    assert [ws[f"D{i}"].value for i in (2, 3, 4)] == ["u", "u", "u"]


def test_rows_never_set_manual_columns():
    with pytest.raises(Refused) as info:
        merge(None, CFG, [{**row(), "Comment": "x"}], T1)
    assert info.value.code == "invalid_rows"


def test_untouched_rows_keep_every_cell_and_its_format():
    first = merge(None, CFG, [row("Doc1"), row("Doc2")], T1)

    def edit(ws):
        ws["B2"] = date(2026, 1, 5)
        ws["B2"].number_format = "d mmm yyyy"
        ws["D2"] = 0.125
        ws["D2"].number_format = "0.0%"
    edited = resave(first.data, edit)
    second = merge(edited, CFG, [row("Doc2", remarks="new")], T2)
    ws = ws_of(second.data)
    assert ws["B2"].value == datetime(2026, 1, 5) and ws["B2"].number_format == "d mmm yyyy"
    assert ws["D2"].value == 0.125 and ws["D2"].number_format == "0.0%"


def test_round_trip_of_three_merges_with_comments_in_between():
    one = merge(None, CFG, [row("Doc1", "A"), row("Doc1", "B")], T1)

    def comment_a(ws):
        ws["F2"] = "call back\nnext week"
        ws["G2"] = "Ann"
    two_in = resave(one.data, comment_a)
    two = merge(two_in, CFG, [row("Doc1", "A", remarks="second"), row("Doc2", "C")], T2)

    def comment_c(ws):
        ws["F4"] = "new supplier"
        ws["F2"] = ws["F2"].value + "\ndone"
    three_in = resave(two.data, comment_c)
    three = merge(three_in, CFG, [row("Doc1", "B", remarks="third"),
                                  row("Doc2", "C", remarks="third")], T3)
    rows = sheet_rows(three.data)
    assert rows[0] == HEADER
    assert [(r[0], r[2], r[3], r[5], r[6]) for r in rows[1:]] == [
        ("Doc1", "A", "second", "call back\nnext week\ndone", "Ann"),
        ("Doc1", "B", "third", None, None),
        ("Doc2", "C", "third", "new supplier", None),
    ]
    assert [r[4] for r in rows[1:]] == [
        datetime(2026, 12, 8, 9, 30, 15),
        datetime(2026, 12, 15, 10, 45),
        datetime(2026, 12, 15, 10, 45),
    ]
    assert (three.added, three.updated, three.total) == (0, 2, 3)


def test_file_resaved_by_plain_openpyxl_is_merged():
    first = merge(None, CFG, [row("Doc1")], T1)
    plain = resave(first.data, lambda ws: None)
    assert plain != first.data
    second = merge(plain, CFG, [row("Doc1"), row("Doc2")], T2)
    assert (second.added, second.updated, second.total) == (1, 1, 2)


def test_empty_existing_sheet_is_an_empty_register():
    out = merge(workbook([]), CFG, [row()], T1)
    assert sheet_rows(out.data)[0] == HEADER
    assert out.total == 1


# --------------------------------------------------------------------------
# changed / timestamp
# --------------------------------------------------------------------------
def test_same_rows_again_are_not_a_change_and_keep_their_timestamp():
    first = merge(None, CFG, [row("Doc1"), row("Doc2")], T1)
    again = merge(first.data, CFG, [row("Doc2"), row("Doc1")], T2)
    assert again.changed is False
    assert (again.added, again.updated, again.total) == (0, 2, 2)
    assert again.data == first.data


def test_a_change_of_key_case_is_a_change():
    first = merge(None, CFG, [row("doc1")], T1)
    assert merge(first.data, CFG, [row("DOC1")], T2).changed is True


def test_empty_text_and_none_are_equal():
    first = merge(None, CFG, [row(remarks="")], T1)
    assert sheet_rows(first.data)[1][3] is None
    assert merge(first.data, CFG, [row(remarks=None)], T2).changed is False


def test_bool_and_number_are_not_equal():
    first = merge(None, CFG, [row(remarks=1)], T1)
    assert merge(first.data, CFG, [row(remarks=True)], T2).changed is True


def test_one_changed_row_marks_the_merge_changed_but_not_the_others():
    first = merge(None, CFG, [row("Doc1"), row("Doc2")], T1)
    second = merge(first.data, CFG, [row("Doc1"), row("Doc2", remarks="x")], T2)
    assert second.changed is True
    rows = sheet_rows(second.data)
    assert rows[1][4] == datetime(2026, 12, 1, 9) and rows[2][4] == datetime(2026, 12, 8, 9, 30, 15)


def test_now_is_the_only_source_of_the_timestamp():
    out = merge(None, CFG, [row()], datetime(2020, 2, 3, 4, 5, 6, 789000, tzinfo=timezone.utc))
    assert sheet_rows(out.data)[1][4] == datetime(2020, 2, 3, 4, 5, 6)
    plus_two = timezone(timedelta(hours=2))
    out = merge(None, CFG, [row()], datetime(2020, 2, 3, 6, 5, 6, tzinfo=plus_two))
    assert sheet_rows(out.data)[1][4] == datetime(2020, 2, 3, 4, 5, 6)


def test_naive_now_is_a_programming_error():
    with pytest.raises(ValueError):
        merge(None, CFG, [row()], datetime(2026, 1, 1))


# --------------------------------------------------------------------------
# invalid_rows
# --------------------------------------------------------------------------
SECRET = "S3cr3t-value"


@pytest.mark.parametrize("rows", [
    [],
    [row(str(i)) for i in range(201)],
    "not a list",
    [["Doc1"]],
    [row(), row()],
    [row("Doc1", "a"), row(" doc1", "A ")],
    [row(123, "S"), row("123", "S")],
    [{**row(), SECRET: "x"}],
    [{k: v for k, v in row().items() if k != "Remarks"}],
    [row(event=None)],
    [row(event="")],
    [row(supplier="   ")],
    [row(remarks=[SECRET])],
    [row(remarks=math.nan)],
    [row(remarks=math.inf)],
    [row(remarks=datetime(2026, 1, 1))],
    [row(remarks="x" * 1001)],
    [row(remarks=SECRET + "\x07")],
    [row(remarks=SECRET + "\r\n")],
    [row(remarks="\ud800")],
    [row(remarks=2 ** 53 + 1)],
])
def test_invalid_rows_are_refused_without_echoing_a_value(rows):
    err = refused("invalid_rows", None, CFG, rows, T1)
    assert SECRET not in err.message and "Doc1" not in err.message


def test_invalid_rows_name_the_row_position():
    err = refused("invalid_rows", None, CFG, [row(), row(remarks="x" * 1001)], T1)
    assert "rows[1]" in err.message


def test_invalid_rows_are_checked_before_the_file_is_read():
    refused("invalid_rows", b"not a workbook", CFG, [row(event="")], T1)


IDS = RegisterConfig(
    path=CFG.path, sheet=CFG.sheet, key=CFG.key, columns=CFG.columns,
    manual_columns=CFG.manual_columns, identifier_columns=("Event id",),
)


@pytest.mark.parametrize("event", [
    "Doc123", "ACM_42680131", "s0123456789ab", "a", "x" * 64, "A.b-c_9",
])
def test_identifier_columns_accept_plain_ids(event):
    assert merge(None, IDS, [row(event=event)], T1).added == 1


@pytest.mark.parametrize("event", [
    "Doc1@20261214T150153Z", 123, 1.5, True, None, "", "x" * 65, "Doc 1",
    " Doc1", "Doc1\n", "Docé1", "Doc/1", "Doc1:", "\u0661",
])
def test_identifier_columns_refuse_anything_else_without_echoing_it(event):
    err = refused("invalid_rows", None, IDS, [row(), row(event=event, supplier="B")], T1)
    assert err.message == (
        'rows[1] column "Event id": must be an identifier (letters, digits, _ . -)'
    )
    if isinstance(event, str) and event:
        assert event.strip() not in err.message.replace("Event id", "")


def test_identifier_columns_are_checked_before_the_file_is_read():
    refused("invalid_rows", b"not a workbook", IDS, [row(event="Doc1@x")], T1)


def test_without_identifier_columns_any_text_still_goes():
    assert merge(None, CFG, [row(event="Doc1@20261214T150153Z")], T1).added == 1


def test_a_file_value_in_an_identifier_column_is_not_rechecked():
    # Rows already in the file are not validated again: only rows sent are.
    first = merge(None, CFG, [row(event="Doc1@20261214T150153Z")], T1).data
    merged = merge(first, IDS, [row(event="Doc2", supplier="B")], T2)
    assert merged.added == 1 and merged.total == 2


def test_exactly_200_rows_and_1000_characters_are_allowed():
    rows = [row(str(i), remarks="x" * 1000) for i in range(200)]
    assert merge(None, CFG, rows, T1).total == 200


# --------------------------------------------------------------------------
# register_layout
# --------------------------------------------------------------------------
def _with_data(*data_rows):
    return workbook([HEADER, *data_rows])


DATA = ["Doc9", "T", "S", "r", datetime(2026, 1, 1), "keep me", None]


@pytest.mark.parametrize("header", [
    HEADER[:-1],
    [*HEADER, "Extra"],
    [HEADER[1], HEADER[0], *HEADER[2:]],
    [h.upper() for h in HEADER],
    ["Event id", "Title", "Supplier", "Remarks", "Comment", REVIEWED_AT_COLUMN, "Owner"],
])
def test_other_header_is_register_layout(header):
    refused("register_layout", workbook([header, DATA]), CFG, [row()], T1)


def test_missing_sheet_is_register_layout():
    refused("register_layout", workbook([HEADER], sheet="Other"), CFG, [row()], T1)


def test_same_key_twice_in_the_file_is_register_layout():
    data = _with_data(DATA, ["DOC9 ", "T", "s", "r", None, None, None])
    refused("register_layout", data, CFG, [row()], T1)


def _formula_in(cell):
    def edit(wb):
        wb.active[cell] = "=1+1"
    return edit


@pytest.mark.parametrize("cell", ["F2", "A2", "C2", "D2", "E2"])
def test_formula_in_a_data_row_is_register_layout(cell):
    refused("register_layout", workbook([HEADER, DATA], edit=_formula_in(cell)),
            CFG, [row()], T1)


def test_error_value_in_a_manual_cell_is_register_layout():
    def edit(wb):
        wb.active["F2"] = "#N/A"  # openpyxl stores this as an error value
        assert wb.active["F2"].data_type == "e"
    refused("register_layout", workbook([HEADER, DATA], edit=edit), CFG, [row()], T1)


def test_value_right_of_the_header_is_register_layout():
    refused("register_layout", _with_data([*DATA, "lost?"]), CFG, [row()], T1)


def test_row_with_empty_key_but_other_content_is_register_layout():
    refused("register_layout", _with_data([None, None, "S", None, None, "note", None]),
            CFG, [row()], T1)
    refused("register_layout", _with_data(["Doc9", None, None, None, None, None, None]),
            CFG, [row()], T1)


def test_cell_note_is_register_layout():
    def edit(wb):
        wb.active["F2"].comment = Comment("a note", "someone")
    refused("register_layout", workbook([HEADER, DATA], edit=edit), CFG, [row()], T1)


def test_layout_messages_hold_nothing_of_the_file():
    secret_header = [*HEADER[:-1], SECRET]
    err = refused("register_layout", workbook([secret_header]), CFG, [row()], T1)
    assert SECRET not in err.message
    err = refused("register_layout", _with_data([SECRET, "T", "S", "r", None, None, None],
                                                [SECRET, "T", "S", "r", None, None, None]),
                  CFG, [row()], T1)
    assert SECRET not in err.message


# --------------------------------------------------------------------------
# Blank rows, dimensions, other sheets
# --------------------------------------------------------------------------
def test_blank_rows_between_and_after_data_rows_are_dropped():
    data = _with_data(DATA, [None] * 7, ["   ", None, None, None, None, None, None],
                      ["Doc8", "T", "S", "r", None, "c8", None], [None] * 7)
    out = merge(data, CFG, [row("Doc1")], T1)
    rows = sheet_rows(out.data)
    assert [r[0] for r in rows[1:]] == ["Doc9", "Doc8", "Doc1"]
    assert rows[1][5] == "keep me" and rows[2][5] == "c8"
    assert out.total == 3


def _rewrite(data: bytes, change) -> bytes:
    """The package with each part passed through ``change(name, body)``."""
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            dst.writestr(info, change(info.filename, src.read(info.filename)))
    return out.getvalue()


def _shrink_dimension(data: bytes) -> bytes:
    def change(name, body):
        if name.startswith("xl/worksheets/sheet"):
            body, n = re.subn(rb'<dimension ref="[^"]*"\s*/>', b'<dimension ref="A1"/>', body)
            assert n == 1
        return body
    return _rewrite(data, change)


def test_a_wrong_dimension_in_the_file_loses_no_row_or_cell():
    data = _shrink_dimension(_with_data(DATA, ["Doc8", "T", "S", "r", None, "c8", "o8"]))
    out = merge(data, CFG, [row("Doc1")], T1)
    rows = sheet_rows(out.data)
    assert [(r[0], r[5], r[6]) for r in rows[1:]] == [
        ("Doc9", "keep me", None), ("Doc8", "c8", "o8"), ("Doc1", None, None)]


def _other_sheet(kind):
    def edit(wb):
        if kind == "plain":
            wb.create_sheet("Notes")["A1"] = "x"
        elif kind == "empty":
            wb.create_sheet("Sheet2")
        elif kind == "hidden":
            wb.create_sheet("Hidden").sheet_state = "hidden"
        elif kind == "very_hidden":
            wb.create_sheet("Gone").sheet_state = "veryHidden"
        else:
            chart = BarChart()
            chart.add_data(Reference(wb.active, min_col=1, max_col=3, min_row=1))
            wb.create_chartsheet("Chart").add_chart(chart)
    return edit


@pytest.mark.parametrize("kind", ["plain", "empty", "hidden", "very_hidden", "chart"])
def test_any_other_sheet_is_register_layout(kind):
    refused("register_layout", workbook([HEADER, DATA], edit=_other_sheet(kind)),
            CFG, [row()], T1)


def test_a_sheet_openpyxl_does_not_list_is_still_counted():
    data = workbook([HEADER, DATA])

    def add_entry(name, body):
        if name == "xl/workbook.xml":
            body, n = re.subn(rb"</sheets>", b'<sheet name="Macro1" sheetId="9" '
                              b'r:id="rIdX"/></sheets>', body)
            assert n == 1
        return body
    refused("register_layout", _rewrite(data, add_entry), CFG, [row()], T1)


# --------------------------------------------------------------------------
# Limits
# --------------------------------------------------------------------------
def test_limits_are_stated():
    assert book.MAX_ROWS_PER_CALL == 200
    assert book.MAX_REGISTER_ROWS == 10_000
    assert book.MAX_OUTPUT_BYTES == 4 * 1024 * 1024
    assert book.MAX_TEXT_CHARS == 1000


def _many(n: int) -> bytes:
    return workbook([HEADER] + [[f"E{i}", None, "S", None, None, None, None] for i in range(n)])


def test_register_of_10000_rows_is_read_and_one_more_is_too_large():
    full = _many(10_000)
    assert merge(full, CFG, [row("E5", "S")], T1).total == 10_000
    refused("too_large", full, CFG, [row("New", "S")], T1)


def test_a_file_over_10000_rows_is_too_large_on_reading():
    refused("too_large", _many(10_001), CFG, [row("E5", "S")], T1)


def test_output_over_the_byte_limit_is_too_large(monkeypatch):
    monkeypatch.setattr(book, "MAX_OUTPUT_BYTES", 6000)
    first = merge(None, CFG, [row(str(i)) for i in range(5)], T1)
    refused("too_large", first.data, CFG,
            [row(f"{i}-{j}", remarks=f"{i * j:x}" * 100) for i in range(10) for j in range(20)],
            T2)


def test_the_guarded_readers_caps_apply():
    refused("too_large", b"x" * (20 * 1024 * 1024 + 1), CFG, [row()], T1)
    refused("not_a_workbook", b"not a workbook", CFG, [row()], T1)


def test_too_many_scanned_rows_is_too_large(monkeypatch):
    monkeypatch.setattr(book, "MAX_SCANNED_ROWS", 50)
    # Row 60 is far below the data: every row up to it is read (none is
    # assumed to be the end), and that reading is bounded.
    data = workbook([HEADER, DATA],
                    edit=lambda wb: wb.active.cell(row=60, column=1, value="Doc7"))
    refused("too_large", data, CFG, [row()], T1)


def test_edge_whitespace_and_times_survive():
    first = merge(None, CFG, [row(remarks="  padded  ")], T1)

    def edit(ws):
        ws["F2"] = "  indented note "
        ws["G2"] = time(14, 30)
    edited = resave(first.data, edit)
    second = merge(edited, CFG, [row(remarks="  padded  ")], T2)
    assert second.changed is False
    third = merge(edited, CFG, [row(remarks="other")], T2)
    ws = ws_of(third.data)
    assert ws["F2"].value == "  indented note "
    assert ws["G2"].value == time(14, 30)


def test_data_without_a_header_row_is_register_layout():
    refused("register_layout", workbook([[None] * 7, DATA]), CFG, [row()], T1)


ODD_NAMES = ("=Total", "+Plus", "-Minus", "@At", "'Quoted", "123", "1.5", "2026-01-31",
             "31/01/2026", "TRUE", "#N/A")
ODD = RegisterConfig(
    path="General/Odd.xlsx", sheet="Suppliers", key=("=Total", "123"),
    columns=ODD_NAMES[:-2], manual_columns=ODD_NAMES[-2:],
)


def _odd_row(key="k1", value="v"):
    return {name: (key if name in ODD.key else value) for name in ODD.columns}


def test_config_accepts_the_odd_column_names():
    from agents.sharepoint_views import register_config
    cfg = register_config({"allow_upload": True, "register": {
        "path": ODD.path, "sheet": ODD.sheet, "key": list(ODD.key),
        "columns": list(ODD.columns), "manual_columns": list(ODD.manual_columns)}})
    assert cfg == ODD


def test_odd_column_names_are_text_and_survive_merge_resave_merge():
    expected = list(book.header_of(ODD))
    first = merge(None, ODD, [_odd_row()], T1)
    ws = ws_of(first.data)
    assert [c.value for c in ws[1]] == expected
    assert all(c.data_type == "s" for c in ws[1])

    def edit(ws):
        ws.cell(row=2, column=len(expected) - 1, value="a comment")
    plain = resave(first.data, edit)
    ws = ws_of(plain)
    assert [c.value for c in ws[1]] == expected
    assert all(c.data_type == "s" for c in ws[1])
    second = merge(plain, ODD, [_odd_row(value="w"), _odd_row("k2")], T2)
    assert (second.added, second.updated, second.total) == (1, 1, 2)
    rows = sheet_rows(second.data)
    assert rows[0] == expected
    assert rows[1][-2] == "a comment"


def test_a_header_cell_stored_as_a_number_is_not_the_text_name():
    def edit(wb):
        wb.active.cell(row=1, column=ODD.columns.index("123") + 1, value=123)
    data = workbook([list(book.header_of(ODD))], edit=edit)
    refused("register_layout", data, ODD, [_odd_row()], T1)


# --------------------------------------------------------------------------
# Leading zeros in a numeric key cell
# --------------------------------------------------------------------------
def _numeric_key(fmt=None, supplier="S"):
    def edit(wb):
        ws = wb.active
        ws["A2"] = 123
        if fmt:
            ws["A2"].number_format = fmt
    return workbook([HEADER, ["x", "T", supplier, "r", None, "keep me", None]], edit=edit)


@pytest.mark.parametrize("fmt", [None, "00000"])
def test_zero_padded_key_against_a_numeric_key_cell_is_register_layout(fmt):
    err = refused("register_layout", _numeric_key(fmt), CFG, [row("00123", "S")], T1)
    assert "00123" not in err.message


def test_the_numeric_key_cell_itself_still_matches():
    out = merge(_numeric_key("00000"), CFG, [row("123", "S", remarks="new")], T1)
    assert (out.added, out.updated, out.total) == (0, 1, 1)
    ws = ws_of(out.data)
    assert ws["A2"].value == "123" and ws["F2"].value == "keep me"


def test_text_keys_differing_only_in_leading_zeros_stay_two_keys():
    data = _with_data(["123", "T", "S", "r", None, "c", None])
    out = merge(data, CFG, [row("00123", "S")], T1)
    assert (out.added, out.updated, out.total) == (1, 0, 2)
    data = _with_data(["00123", "T", "S", "r", None, "c", None])
    out = merge(data, CFG, [row("123", "S")], T1)
    assert (out.added, out.updated, out.total) == (1, 0, 2)


@pytest.mark.parametrize("number", [123, 123.0])
def test_numeric_incoming_key_against_zero_padded_text_in_the_file_is_register_layout(number):
    data = _with_data(["00123", "T", "S", "r", None, "keep me", None])
    err = refused("register_layout", data, CFG, [row(number, "S")], T1)
    assert "00123" not in err.message and "123" not in err.message
    # The same key part sent as text "123" is another key, as before.
    out = merge(data, CFG, [row("123", "S")], T1)
    assert (out.added, out.updated, out.total) == (1, 0, 2)
    # And text "00123" is that row.
    out = merge(data, CFG, [row("00123", "S", remarks="new")], T1)
    assert (out.added, out.updated) == (0, 1)


def test_numeric_incoming_supplier_part_against_zero_padded_text():
    data = _with_data(["Doc1", "T", "007", "r", None, "c", None])
    refused("register_layout", data, CFG, [row("Doc1", 7)], T1)
    # The other part differs: a new key, appended.
    out = merge(data, CFG, [row("Doc2", 7)], T1)
    assert (out.added, out.total) == (1, 2)


def test_a_number_and_zero_padded_text_in_one_call_are_refused():
    refused("register_layout", None, CFG, [row("00123", "S"), row(123, "S")], T1)


def test_composite_key_with_one_numeric_part():
    data = _numeric_key(supplier="Supplier A")
    refused("register_layout", data, CFG, [row("00123", "supplier a")], T1)
    # The text part differs: a new key, appended.
    out = merge(data, CFG, [row("00123", "Supplier B")], T1)
    assert (out.added, out.total) == (1, 2)
    # A numeric SUPPLIER cell, text event id.
    def edit(wb):
        wb.active["C2"] = 7
    data = workbook([HEADER, ["Doc1", "T", None, "r", None, "c", None]], edit=edit)
    refused("register_layout", data, CFG, [row("Doc1", "007")], T1)
    out = merge(data, CFG, [row("Doc01", "007")], T1)
    assert out.added == 1


# --------------------------------------------------------------------------
# Characters openpyxl cannot write back
# --------------------------------------------------------------------------
def _with_comment_part(text: bytes) -> bytes:
    first = merge(None, CFG, [row()], T1)
    commented = resave(first.data, lambda ws: ws.__setitem__("F2", "MARKERtext"))
    found = []

    def change(name, body):
        body, n = re.subn(rb"MARKERtext", text, body)
        found.extend([name] * n)
        return body
    data = _rewrite(commented, change)
    assert len(found) == 1
    return data


def test_an_escaped_control_character_is_carried_as_the_same_text():
    # openpyxl 3.1.5 does not unescape _xHHHH_ in cell text: it reads and
    # writes the seven characters, so Excel sees the same escape as before.
    out = merge(_with_comment_part(b"a_x000B_b"), CFG, [row(remarks="other")], T2)
    assert ws_of(out.data)["F2"].value == "a_x000B_b"


@pytest.mark.parametrize("text", [b"a&#11;b", b"a\x0bb", b"a&#x1F;b"])
def test_a_raw_control_character_in_a_part_is_refused_not_a_crash(text):
    # Not well-formed XML 1.0: the parser refuses the part.
    refused("not_a_workbook", _with_comment_part(text), CFG, [row(remarks="other")], T2)


@pytest.mark.parametrize("value", ["a\x0bb", "a\x00b", "a\x1fb"])
def test_a_cell_openpyxl_cannot_write_is_register_layout(value):
    class Cell:
        data_type = "s"
        number_format = "General"
    cell = Cell()
    cell.value = value
    with pytest.raises(Refused) as info:
        book._carried(cell)
    assert info.value.code == "register_layout"


def test_only_refused_leaves_merge_when_the_writer_fails(monkeypatch, caplog):
    first = merge(None, CFG, [row()], T1)

    def boom(*a, **k):
        raise RuntimeError("anything")
    monkeypatch.setattr(book, "_write", boom)
    with caplog.at_level(logging.WARNING, logger=book.__name__):
        refused("register_layout", first.data, CFG, [row(remarks="other")], T1)
    # One WARNING naming the exception class only: a programming error is
    # not hidden behind the layout code.
    lines = [r.getMessage() for r in caplog.records if r.name == book.__name__]
    assert len(lines) == 1 and "RuntimeError" in lines[0] and "anything" not in lines[0]


# --------------------------------------------------------------------------
# Header cells stored as inline or formula-result text
# --------------------------------------------------------------------------
def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@pytest.mark.parametrize("form", ["inlineStr", "str"])
def test_header_as_inline_or_str_text_is_accepted(form):
    first = merge(None, CFG, [row("Doc1")], T1)
    cols = "ABCDEFG"
    if form == "inlineStr":
        cells = "".join(f'<c r="{c}1" t="inlineStr"><is><t>{_escape(h)}</t></is></c>'
                        for c, h in zip(cols, HEADER))
    else:
        cells = "".join(f'<c r="{c}1" t="str"><v>{_escape(h)}</v></c>'
                        for c, h in zip(cols, HEADER))

    def change(name, body):
        if name.startswith("xl/worksheets/sheet"):
            body, n = re.subn(rb'<row r="1"[^>]*>.*?</row>',
                              f'<row r="1">{cells}</row>'.encode(), body, flags=re.S)
            assert n == 1
        return body
    data = _rewrite(first.data, change)
    out = merge(data, CFG, [row("Doc1", remarks="u"), row("Doc2")], T2)
    assert (out.added, out.updated, out.total) == (1, 1, 2)
    assert sheet_rows(out.data)[0] == HEADER


# --------------------------------------------------------------------------
# The kind of layout problem, shared by check_file and merge
# --------------------------------------------------------------------------
def _note(wb):
    wb.active["F2"].comment = Comment("a note", "someone")


def _error_value(wb):
    wb.active["F2"] = "#N/A"


LAYOUT_CASES = {
    "header": lambda: workbook([HEADER[:-1], DATA]),
    "missing_sheet": lambda: workbook([HEADER], sheet="Other"),
    "other_sheet": lambda: workbook([HEADER, DATA], edit=_other_sheet("plain")),
    "note": lambda: workbook([HEADER, DATA], edit=_note),
    "formula": lambda: workbook([HEADER, DATA], edit=_formula_in("A2")),
    "error_value": lambda: workbook([HEADER, DATA], edit=_error_value),
    "key_empty": lambda: _with_data(["Doc9", None, None, None, None, None, None]),
    "key_twice": lambda: _with_data(DATA, ["DOC9 ", "T", "s", "r", None, None, None]),
}
EXPECTED_KIND = {"missing_sheet": "header", "error_value": "formula"}


@pytest.mark.parametrize("case", sorted(LAYOUT_CASES))
def test_check_file_and_merge_name_the_same_kind_of_layout_problem(case):
    data = LAYOUT_CASES[case]()
    with pytest.raises(Refused) as checked:
        book.check_file(data, CFG)
    merged = refused("register_layout", data, CFG, [row()], T1)
    expected = book.layout_problem(EXPECTED_KIND.get(case, case), CFG)
    for err in (checked.value, merged):
        assert err.code == "register_layout"
        assert (err.message, err.hint) == (expected.message, expected.hint)
        assert "nothing was written" in err.hint


def test_the_layout_problems_are_a_closed_list_of_distinct_texts():
    assert set(book.LAYOUT_PROBLEMS) == {"header", "other_sheet", "note", "formula",
                                         "key_empty", "key_twice", "outside", "text"}
    texts = [(book.layout_problem(k, CFG).message, book.layout_problem(k, CFG).hint)
             for k in book.LAYOUT_PROBLEMS]
    assert len(set(texts)) == len(texts)


def test_the_note_hint_names_the_first_manual_column():
    hint = book.layout_problem("note", CFG).hint
    assert 'use the "Comment" column, not Excel\'s own notes or comments' in hint
    bare = RegisterConfig(path=CFG.path, sheet=CFG.sheet, key=CFG.key, columns=CFG.columns,
                          manual_columns=())
    hint = book.layout_problem("note", bare).hint
    assert "not Excel's own notes or comments" in hint and "use the" not in hint


def test_kind_hints_hold_nothing_of_the_file():
    data = _with_data([SECRET, "T", "S", "r", None, None, None],
                      [SECRET, "T", "S", "r", None, None, None])
    with pytest.raises(Refused) as info:
        book.check_file(data, CFG)
    assert SECRET not in info.value.message + info.value.hint


def test_check_file_counts_the_data_rows():
    data = _with_data(DATA, [None] * 7, ["Doc8", "T", "S", "r", None, "c8", None])
    assert book.check_file(data, CFG) == 2
    assert book.check_file(workbook([HEADER]), CFG) == 0
