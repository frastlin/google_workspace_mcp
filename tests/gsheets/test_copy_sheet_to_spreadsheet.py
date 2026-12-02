"""Tests for gsheets.sheets_copy_tools (copy_sheet_to_spreadsheet)."""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gsheets import sheets_copy_tools as sct
from gsheets.sheets_copy_tools import (
    _copy_sheet_to_spreadsheet_impl as copy_impl,
    formula_refs,
    scan_tab,
    value_cell,
)

SRC, DST = "src", "dst"


class _Req:
    def __init__(self, fn):
        self._fn = fn
        self.uri = "https://example/get?alt=json"

    def execute(self):
        return self._fn(self)


class FakeSheets:
    """Minimal stand-in for the Sheets service; records every call."""

    def __init__(self, files):
        self.files = files  # id -> {"get": callable(fields, ranges) -> dict}
        self.calls = []
        self.batches = []  # (spreadsheet_id, requests)
        self.copies = []
        self.next_sheet_id = 1000
        self.fail_batch = False

    # service.spreadsheets()
    def spreadsheets(self):
        return self

    def sheets(self):
        return self

    def get(self, spreadsheetId, fields, ranges=None, includeGridData=False):
        def run(req):
            self.calls.append(("get", spreadsheetId, fields, ranges, req.uri))
            return self.files[spreadsheetId](fields, ranges)

        return _Req(run)

    def batchUpdate(self, spreadsheetId, body):
        def run(req):
            if self.fail_batch and any(
                "deleteSheet" not in r for r in body["requests"]
            ):
                raise RuntimeError("batch failed")
            self.batches.append((spreadsheetId, body["requests"]))
            replies = []
            for r in body["requests"]:
                if "addSheet" in r:
                    self.next_sheet_id += 1
                    replies.append(
                        {"addSheet": {"properties": {"sheetId": self.next_sheet_id}}}
                    )
                else:
                    replies.append({})
            return {"replies": replies}

        return _Req(run)

    def copyTo(self, spreadsheetId, sheetId, body):
        def run(req):
            self.next_sheet_id += 1
            self.copies.append(
                (spreadsheetId, sheetId, body["destinationSpreadsheetId"])
            )
            return {"sheetId": self.next_sheet_id, "title": f"Copy of {sheetId}"}

        return _Req(run)


def sheet(sid, title, cells=None, index=0, **extra):
    """cells: {(r, c): cell_dict}"""
    rows = {}
    for (r, c), cell in (cells or {}).items():
        rows.setdefault(r, {})[c] = cell
    row_data = []
    for r in range(max(rows) + 1 if rows else 0):
        vals = rows.get(r, {})
        row_data.append(
            {"values": [vals.get(c, {}) for c in range(max(vals) + 1 if vals else 0)]}
        )
    s = {
        "properties": {
            "sheetId": sid,
            "title": title,
            "index": index,
            "sheetType": "GRID",
            "gridProperties": {"rowCount": 10, "columnCount": 3},
        },
        "data": [{"rowData": row_data}],
    }
    s.update(extra)
    return s


def F(text):
    return {"userEnteredValue": {"formulaValue": text}}


def file_fn(sheets, named=None, locale="en_US", tz="America/Los_Angeles"):
    def fn(fields, ranges):
        return {
            "properties": {"locale": locale, "timeZone": tz},
            "namedRanges": named or [],
            "sheets": sheets,
        }

    return fn


def all_requests(svc):
    return [r for _, reqs in svc.batches for r in reqs]


# ---------------------------------------------------------------------------
# formula parsing
# ---------------------------------------------------------------------------


def test_formula_refs_tabs_and_names():
    tabs, names = formula_refs("=SUM(Other!A1:A3)+'My Tab'!B2+QtyRange+\"Fake!A1\"")
    assert tabs == {"other", "my tab"}
    assert "qtyrange" in names
    assert "fake" not in tabs


def test_formula_refs_ignores_functions_and_scoped_names():
    tabs, names = formula_refs("=SUM(Data!NR) + VLOOKUP(A1, B:C, 2)")
    assert tabs == {"data"}
    assert "nr" not in names
    assert "sum" not in names and "vlookup" not in names


def test_formula_refs_quoted_apostrophe():
    tabs, _ = formula_refs("='Bob''s'!A1")
    assert tabs == {"bob's"}


def test_scan_tab_finds_objects_comments_validation():
    s = sheet(
        1,
        "Data",
        {
            (0, 0): F("=Other!A1"),
            (1, 0): {
                "dataValidation": {
                    "condition": {
                        "type": "ONE_OF_RANGE",
                        "values": [{"userEnteredValue": "=Lists!A1:A3"}],
                    }
                }
            },
            (2, 0): {"pivotTable": {"source": {"sheetId": 7}}},
        },
        charts=[{"chartId": 5, "spec": {"basicChart": {"domains": [{"sheetId": 1}]}}}],
        commentAnchors=[{"range": {}}],
    )
    scan = scan_tab(s)
    assert scan.ref_tabs == {"other", "lists"}
    assert scan.object_sheet_ids == {7}
    assert scan.comment_count == 1


# ---------------------------------------------------------------------------
# perfect mode
# ---------------------------------------------------------------------------


def make_perfect(src_sheets, dst_sheets=None, src_named=None, dst_named=None, **kw):
    dst_sheets = dst_sheets if dst_sheets is not None else [sheet(0, "Sheet1")]
    return FakeSheets(
        {
            SRC: file_fn(
                src_sheets,
                src_named,
                **{k: v for k, v in kw.items() if k in ("locale", "tz")},
            ),
            DST: file_fn(
                dst_sheets,
                dst_named,
                locale=kw.get("dst_locale", "en_US"),
                tz=kw.get("tz", "America/Los_Angeles"),
            ),
        }
    )


@pytest.mark.asyncio
async def test_perfect_simple_copy_renames_to_source_title():
    svc = make_perfect(
        [sheet(0, "Data", {(0, 0): {"userEnteredValue": {"numberValue": 1}}})]
    )
    out = await copy_impl(svc, SRC, DST, "Data")
    assert svc.copies == [(SRC, 0, DST)]
    reqs = all_requests(svc)
    assert reqs == [
        {
            "updateSheetProperties": {
                "properties": {"sheetId": 1001, "title": "Data"},
                "fields": "title",
            }
        }
    ]
    assert "'Data' -> 'Data'" in out
    # comments were requested through the URI
    assert "commentsViewMode=COMMENTS_VIEW_MODE_INCLUDED" in svc.calls[0][4]


@pytest.mark.asyncio
async def test_perfect_refuses_cross_tab_reference_and_copies_nothing():
    svc = make_perfect([sheet(0, "Data", {(0, 0): F("=Other!A1")}), sheet(1, "Other")])
    with pytest.raises(UserInputError) as e:
        await copy_impl(svc, SRC, DST, "Data")
    assert "uses tab 'Other'" in str(e.value)
    assert svc.copies == [] and svc.batches == []


@pytest.mark.asyncio
async def test_perfect_references_copy_pulls_in_and_heals():
    svc = make_perfect(
        [sheet(0, "Data", {(0, 0): F("=Other!A1")}), sheet(1, "Other", index=1)]
    )
    out = await copy_impl(svc, SRC, DST, "Data", references="copy")
    assert [c[1] for c in svc.copies] == [0, 1]
    reqs = all_requests(svc)
    titles = [
        r["updateSheetProperties"]["properties"]["title"]
        for r in reqs
        if "updateSheetProperties" in r
    ]
    assert titles == ["Data", "Other"]
    heal = [r for r in reqs if "updateCells" in r]
    assert heal == [
        {
            "updateCells": {
                "start": {"sheetId": 1001, "rowIndex": 0, "columnIndex": 0},
                "rows": [
                    {"values": [{"userEnteredValue": {"formulaValue": "=Other!A1"}}]}
                ],
                "fields": "userEnteredValue",
            }
        }
    ]
    # heal comes after the renames
    assert reqs.index(heal[0]) > max(
        reqs.index(r) for r in reqs if "updateSheetProperties" in r
    )
    assert "pulled in by references" in out


@pytest.mark.asyncio
async def test_perfect_use_destination_requires_tab():
    svc = make_perfect([sheet(0, "Data", {(0, 0): F("=Other!A1")}), sheet(1, "Other")])
    with pytest.raises(UserInputError, match="destination has no tab"):
        await copy_impl(svc, SRC, DST, "Data", references="use_destination")
    svc = make_perfect(
        [sheet(0, "Data", {(0, 0): F("=Other!A1")}), sheet(1, "Other")],
        dst_sheets=[sheet(0, "Other")],
    )
    await copy_impl(svc, SRC, DST, "Data", references="use_destination")
    assert len(svc.copies) == 1
    assert not [r for r in all_requests(svc) if "updateCells" in r]


@pytest.mark.asyncio
async def test_perfect_refuses_comments_objects_data_source_and_name_clash():
    src = [
        sheet(
            0,
            "Data",
            {(0, 0): {"pivotTable": {"source": {"sheetId": 1}}}},
            commentAnchors=[{}, {}],
        ),
        sheet(1, "Raw"),
        sheet(2, "DS", sheetType="DATA_SOURCE"),
    ]
    src[2]["properties"]["sheetType"] = "DATA_SOURCE"
    svc = make_perfect(src, dst_sheets=[sheet(0, "Data")])
    with pytest.raises(UserInputError) as e:
        await copy_impl(svc, SRC, DST, ["Data", "DS"])
    msg = str(e.value)
    assert "2 comment(s)" in msg
    assert "uses another tab (Raw)" in msg
    assert "Connected Sheets" in msg
    assert "already has a tab named 'Data'" in msg
    assert svc.copies == []


@pytest.mark.asyncio
async def test_perfect_named_ranges_promoted_and_protected_restored():
    named = [
        {
            "namedRangeId": "n1",
            "name": "NR",
            "range": {"sheetId": 0, "startRowIndex": 1, "endRowIndex": 2},
        }
    ]
    src = [
        sheet(
            0,
            "Data",
            {(0, 1): F("=SUM(NR)")},
            protectedRanges=[
                {
                    "protectedRangeId": 9,
                    "range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 1},
                    "warningOnly": True,
                    "requestingUserCanEdit": True,
                    "editors": {"users": ["owner@example.com"]},
                }
            ],
        )
    ]
    svc = make_perfect(src, src_named=named)
    after_copy = {
        "namedRanges": [
            {
                "namedRangeId": "x",
                "name": "'Copy of Data'!NR",
                "range": {"sheetId": 1001},
            }
        ]
    }
    orig = svc.files[DST]
    svc.files[DST] = lambda f, r: (
        after_copy if f.startswith("namedRanges(") else orig(f, r)
    )
    out = await copy_impl(svc, SRC, DST, "Data")
    reqs = all_requests(svc)
    kinds = [next(iter(r)) for r in reqs]
    assert kinds == [
        "updateSheetProperties",
        "deleteNamedRange",
        "addNamedRange",
        "addProtectedRange",
        "updateCells",
    ]
    assert reqs[2]["addNamedRange"]["namedRange"] == {
        "name": "NR",
        "range": {"sheetId": 1001, "startRowIndex": 1, "endRowIndex": 2},
    }
    assert reqs[3]["addProtectedRange"]["protectedRange"] == {
        "range": {"sheetId": 1001, "startRowIndex": 0, "endRowIndex": 1},
        "warningOnly": True,
    }
    assert (
        "1 named range(s), 1 protected range(s), 1 formula(s)/rule(s) re-linked" in out
    )


@pytest.mark.asyncio
async def test_perfect_refuses_heal_across_locales():
    svc = make_perfect(
        [sheet(0, "Data", {(0, 0): F("=Other!A1")}), sheet(1, "Other")],
        dst_locale="de_DE",
    )
    with pytest.raises(UserInputError, match="different locales"):
        await copy_impl(svc, SRC, DST, "Data", references="copy")


@pytest.mark.asyncio
async def test_perfect_replace_existing_heals_destination_references():
    src = [sheet(0, "Data")]
    dst = [
        sheet(0, "Summary", {(0, 0): F("=Data!A1")}, index=0),
        sheet(5, "Data", index=1),
    ]
    svc = make_perfect(src, dst_sheets=dst)
    out = await copy_impl(svc, SRC, DST, "Data", replace_existing=True)
    reqs = all_requests(svc)
    assert reqs[0] == {"deleteSheet": {"sheetId": 5}}
    assert reqs[1]["updateSheetProperties"]["properties"] == {
        "sheetId": 1001,
        "title": "Data",
        "index": 1,
    }
    assert reqs[2]["updateCells"]["start"] == {
        "sheetId": 0,
        "rowIndex": 0,
        "columnIndex": 0,
    }
    assert (
        reqs[2]["updateCells"]["rows"][0]["values"][0]["userEnteredValue"][
            "formulaValue"
        ]
        == "=Data!A1"
    )
    assert "replaced the existing tab" in out


@pytest.mark.asyncio
async def test_perfect_rollback_deletes_copies_when_fixups_fail():
    svc = make_perfect([sheet(0, "Data")])
    svc.fail_batch = True
    with pytest.raises(RuntimeError):
        await copy_impl(svc, SRC, DST, "Data")
    assert svc.batches == [(DST, [{"deleteSheet": {"sheetId": 1001}}])]


@pytest.mark.asyncio
async def test_perfect_star_and_insert_index_and_range_rejected():
    svc = make_perfect([sheet(0, "A"), sheet(1, "B", index=1)])
    await copy_impl(svc, SRC, DST, "*", insert_index=0)
    props = [r["updateSheetProperties"]["properties"] for r in all_requests(svc)]
    assert [(p["title"], p["index"]) for p in props] == [("A", 0), ("B", 1)]
    with pytest.raises(UserInputError, match="mode='values'"):
        await copy_impl(make_perfect([sheet(0, "A")]), SRC, DST, "A!A1:B2")
    with pytest.raises(UserInputError, match="only works when copying one tab"):
        await copy_impl(
            make_perfect([sheet(0, "A"), sheet(1, "B")]),
            SRC,
            DST,
            ["A", "B"],
            destination="X",
        )


@pytest.mark.asyncio
async def test_copy_to_retries_once_on_5xx(monkeypatch):
    from googleapiclient.errors import HttpError

    class Resp(dict):
        status = 500
        reason = "x"

    svc = make_perfect([sheet(0, "Data")])
    real = svc.copyTo
    attempts = []

    def flaky(**kw):
        def run(req):
            attempts.append(1)
            if len(attempts) == 1:
                raise HttpError(Resp(), b"{}")
            return real(**kw).execute()

        return _Req(run)

    svc.copyTo = flaky

    async def no_sleep(_):
        return None

    monkeypatch.setattr(sct.asyncio, "sleep", no_sleep)
    await copy_impl(svc, SRC, DST, "Data")
    assert len(attempts) == 2


# ---------------------------------------------------------------------------
# values mode
# ---------------------------------------------------------------------------


def test_value_cell_conversions():
    assert value_cell(
        {
            "effectiveValue": {"numberValue": 46027},
            "effectiveFormat": {
                "numberFormat": {"type": "DATE", "pattern": "yyyy-mm-dd"}
            },
        }
    ) == (
        {
            "userEnteredValue": {"numberValue": 46027},
            "userEnteredFormat": {
                "numberFormat": {"type": "DATE", "pattern": "yyyy-mm-dd"}
            },
        },
        False,
    )
    assert value_cell({"effectiveValue": {"stringValue": "007"}})[0] == {
        "userEnteredValue": {"stringValue": "007"}
    }
    assert value_cell({"effectiveValue": {"stringValue": "=notformula"}})[0][
        "userEnteredValue"
    ] == {"stringValue": "=notformula"}
    assert value_cell({"effectiveValue": {"boolValue": True}})[0][
        "userEnteredValue"
    ] == {"boolValue": True}
    assert value_cell({"effectiveValue": {"errorValue": {"type": "N_A"}}}) == (
        {"userEnteredValue": {"stringValue": "#N/A"}},
        True,
    )
    assert value_cell({}) == ({}, False)


def values_file(rows, title="Data"):
    def fn(fields, ranges):
        if "effectiveValue" in fields:
            return {
                "sheets": [
                    {
                        "data": [
                            {
                                "rowData": [
                                    {"values": [{"effectiveValue": v} for v in row]}
                                    for row in rows
                                ]
                            }
                        ]
                    }
                ]
            }
        return {
            "sheets": [
                {
                    "properties": {
                        "sheetId": 0,
                        "title": title,
                        "index": 0,
                        "gridProperties": {"rowCount": len(rows), "columnCount": 2},
                    }
                }
            ]
        }

    return fn


@pytest.mark.asyncio
async def test_values_new_tab():
    rows = [
        [{"stringValue": "a"}, {"numberValue": 1}],
        [{"stringValue": "b"}, {"errorValue": {"type": "REF"}}],
    ]
    svc = FakeSheets(
        {SRC: values_file(rows), DST: lambda f, r: {"sheets": [sheet(0, "Sheet1")]}}
    )
    out = await copy_impl(svc, SRC, DST, "Data", mode="values")
    reqs = all_requests(svc)
    assert reqs[0]["addSheet"]["properties"]["title"] == "Data"
    write = reqs[1]["updateCells"]
    assert write["fields"] == "userEnteredValue,userEnteredFormat.numberFormat"
    assert write["start"] == {"sheetId": 1001, "rowIndex": 0, "columnIndex": 0}
    assert write["rows"][1]["values"][1] == {
        "userEnteredValue": {"stringValue": "#REF!"}
    }
    assert "4 cell(s), 1 error value(s) written as text" in out


@pytest.mark.asyncio
async def test_values_existing_tab_needs_replace_or_cell():
    rows = [[{"numberValue": 1}]]
    svc = FakeSheets(
        {SRC: values_file(rows), DST: lambda f, r: {"sheets": [sheet(3, "Data")]}}
    )
    with pytest.raises(UserInputError, match="replace_existing"):
        await copy_impl(svc, SRC, DST, "Data", mode="values")
    await copy_impl(svc, SRC, DST, "Data", mode="values", replace_existing=True)
    reqs = all_requests(svc)
    assert reqs[0] == {"unmergeCells": {"range": {"sheetId": 3}}}
    assert reqs[1] == {"updateCells": {"range": {"sheetId": 3}, "fields": "*"}}


@pytest.mark.asyncio
async def test_values_range_to_cell_pads_and_grows():
    rows = [[{"numberValue": 1}], []]
    svc = FakeSheets(
        {SRC: values_file(rows), DST: lambda f, r: {"sheets": [sheet(3, "Out")]}}
    )
    await copy_impl(svc, SRC, DST, "Data!A1:B2", mode="values", destination="Out!C10")
    reqs = all_requests(svc)
    assert {
        "appendDimension": {"sheetId": 3, "dimension": "ROWS", "length": 1}
    } in reqs[0:1] or any("appendDimension" in r for r in reqs)
    write = [r for r in reqs if "updateCells" in r][0]["updateCells"]
    assert write["start"] == {"sheetId": 3, "rowIndex": 9, "columnIndex": 2}
    assert [len(r["values"]) for r in write["rows"]] == [2, 2]


@pytest.mark.asyncio
async def test_values_chunked_writes(monkeypatch):
    monkeypatch.setattr(sct, "MAX_WRITE_BYTES", 60)
    rows = [[{"stringValue": "x" * 20}] for _ in range(4)]
    svc = FakeSheets(
        {SRC: values_file(rows), DST: lambda f, r: {"sheets": [sheet(0, "Sheet1")]}}
    )
    await copy_impl(svc, SRC, DST, "Data", mode="values")
    writes = [r["updateCells"] for r in all_requests(svc) if "updateCells" in r]
    assert len(writes) > 1
    assert [w["start"]["rowIndex"] for w in writes] == sorted(
        w["start"]["rowIndex"] for w in writes
    )
    assert sum(len(w["rows"]) for w in writes) == 4


def test_fill_sheet_ids_only_on_ranges():
    from gsheets.sheets_copy_tools import fill_sheet_ids

    data = {
        "range": {"startRowIndex": 1},
        "other": {"title": "x"},
        "anchor": {"rowIndex": 2, "sheetId": 5},
    }
    assert fill_sheet_ids(data) == {
        "range": {"startRowIndex": 1, "sheetId": 0},
        "other": {"title": "x"},
        "anchor": {"rowIndex": 2, "sheetId": 5},
    }


@pytest.mark.asyncio
async def test_perfect_protected_range_on_first_tab_without_sheet_id():
    # Google omits sheetId 0; the copy must still land on the new tab.
    src = [
        sheet(
            0,
            "Data",
            protectedRanges=[
                {"protectedRangeId": 1, "range": {}, "description": "all"}
            ],
        )
    ]
    svc = make_perfect(src)
    await copy_impl(svc, SRC, DST, "Data")
    added = [r for r in all_requests(svc) if "addProtectedRange" in r]
    assert added[0]["addProtectedRange"]["protectedRange"]["range"] == {"sheetId": 1001}


@pytest.mark.asyncio
async def test_perfect_cross_tab_chart_on_tab_zero_detected():
    src = [
        sheet(0, "Raw"),
        sheet(
            3,
            "Report",
            charts=[
                {
                    "chartId": 1,
                    "spec": {
                        "basicChart": {"domains": [{"sources": [{"startRowIndex": 0}]}]}
                    },
                }
            ],
        ),
    ]
    with pytest.raises(UserInputError, match=r"uses another tab \(Raw\)"):
        await copy_impl(make_perfect(src), SRC, DST, "Report")


@pytest.mark.asyncio
async def test_perfect_replace_drops_destination_named_range_first():
    named = [
        {
            "namedRangeId": "n1",
            "name": "NR",
            "range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 1},
        }
    ]
    dst_named = [{"namedRangeId": "d1", "name": "NR", "range": {"sheetId": 5}}]
    svc = make_perfect(
        [sheet(0, "Data")],
        dst_sheets=[sheet(0, "Sheet1"), sheet(5, "Data", index=1)],
        src_named=named,
        dst_named=dst_named,
    )
    await copy_impl(svc, SRC, DST, "Data", replace_existing=True)
    kinds = [next(iter(r)) for r in all_requests(svc)]
    assert kinds[:2] == ["deleteNamedRange", "deleteSheet"]
    assert all_requests(svc)[0] == {"deleteNamedRange": {"namedRangeId": "d1"}}
    assert "addNamedRange" in kinds
