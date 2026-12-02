"""Tests for get_sheet_details (_get_sheet_details_impl)."""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gsheets.sheets_objects_tools import (
    _get_sheet_details_impl,
    _group_cells,
)

INDEX = {
    "sheets": [
        {"properties": {"sheetId": 0, "title": "Sheet1", "gridProperties": {"rowCount": 1000, "columnCount": 26}}},
        {"properties": {"sheetId": 9, "title": "My Tab", "gridProperties": {"rowCount": 100, "columnCount": 10}}},
    ]
}

RED = {"red": 1}
BLUE_STYLE = {"rgbColor": {"blue": 1}}


def make_service(*responses):
    svc = Mock()
    svc.spreadsheets().get().execute = Mock(side_effect=list(responses))
    svc.spreadsheets().get.reset_mock()
    return svc


def get_kwargs(svc, n=0):
    return svc.spreadsheets().get.call_args_list[n].kwargs


SHEET_META = {
    "sheets": [
        {
            "properties": {
                "sheetId": 0,
                "title": "Sheet1",
                "index": 0,
                "gridProperties": {"rowCount": 1000, "columnCount": 26, "frozenRowCount": 1},
                "tabColorStyle": {"rgbColor": RED},
            },
            "data": [
                {
                    "rowMetadata": [{}, {}, {}, {}, {"hiddenByUser": True}, {"hiddenByUser": True}, {"hiddenByUser": True}, {}],
                    "columnMetadata": [{}, {}, {"hiddenByUser": True}, {}],
                }
            ],
        },
        {
            "properties": {
                "sheetId": 9,
                "title": "My Tab",
                "index": 1,
                "hidden": True,
                "rightToLeft": True,
                "gridProperties": {"rowCount": 100, "columnCount": 10},
            }
        },
    ]
}


@pytest.mark.asyncio
async def test_sheet_default_include():
    svc = make_service(SHEET_META)
    out = await _get_sheet_details_impl(svc, "sid")
    fields = get_kwargs(svc)["fields"]
    assert fields.startswith("sheets(properties(sheetId,title,index,hidden,rightToLeft,tabColorStyle,gridProperties)")
    assert "rowMetadata(hiddenByUser)" in fields
    assert "includeGridData" not in get_kwargs(svc)
    assert "Sheet1: ID 0, index 0, 1000 rows x 26 cols, frozen 1 rows, 0 cols, tab color #FF0000, hidden rows 5:7, hidden cols C" in out
    assert "My Tab: ID 9, index 1, 100 rows x 10 cols, hidden tab, right-to-left" in out


@pytest.mark.asyncio
async def test_sheet_name_limits_tabs():
    svc = make_service(SHEET_META)
    out = await _get_sheet_details_impl(svc, "sid", sheet_name="My Tab")
    assert "My Tab:" in out and "Sheet1:" not in out


@pytest.mark.asyncio
async def test_merges():
    meta = {"sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"}, "merges": [
        {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 2, "startColumnIndex": 0, "endColumnIndex": 3}]}]}
    svc = make_service(meta)
    out = await _get_sheet_details_impl(svc, "sid", include=["merges"])
    assert get_kwargs(svc)["fields"] == "sheets(properties(sheetId,title),merges)"
    assert out == "Merges:\n- Sheet1!A1:C2"


@pytest.mark.asyncio
async def test_named_ranges_quoted_and_filtered():
    meta = {
        "sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"}}, {"properties": {"sheetId": 9, "title": "My Tab"}}],
        "namedRanges": [
            {"namedRangeId": "abc", "name": "Totals", "range": {"sheetId": 9, "startRowIndex": 0, "endRowIndex": 5, "startColumnIndex": 1, "endColumnIndex": 2}},
            {"namedRangeId": "def", "name": "Other", "range": {"startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 1}},
        ],
    }
    svc = make_service(meta)
    out = await _get_sheet_details_impl(svc, "sid", include=["named_ranges"])
    assert get_kwargs(svc)["fields"] == "sheets(properties(sheetId,title)),namedRanges(namedRangeId,name,range)"
    assert "- Totals: 'My Tab'!B1:B5 (ID abc)" in out
    assert "- Other: Sheet1!A1 (ID def)" in out  # API omits sheetId 0
    svc = make_service(meta)
    out = await _get_sheet_details_impl(svc, "sid", sheet_name="My Tab", include=["named_ranges"])
    assert "Totals" in out and "Other" not in out


@pytest.mark.asyncio
async def test_protected():
    meta = {"sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"}, "protectedRanges": [
        {"protectedRangeId": 11, "range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 1}, "warningOnly": True, "description": "hdr"},
        {"protectedRangeId": 12, "range": {"sheetId": 0}, "editors": {"users": ["a@x.com"]},
         "unprotectedRanges": [{"sheetId": 0, "startColumnIndex": 3, "endColumnIndex": 4}]},
    ]}]}
    svc = make_service(meta)
    out = await _get_sheet_details_impl(svc, "sid", include=["protected"])
    assert "protectedRanges(" in get_kwargs(svc)["fields"]
    assert "- ID 11: Sheet1!1, warning only 'hdr'" in out
    assert "- ID 12: Sheet1, editors a@x.com, except Sheet1!D" in out


@pytest.mark.asyncio
async def test_filters():
    meta = {"sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"},
        "basicFilter": {"range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 10, "startColumnIndex": 0, "endColumnIndex": 3},
                        "sortSpecs": [{"dimensionIndex": 2, "sortOrder": "DESCENDING"}],
                        "filterSpecs": [{"columnIndex": 1, "filterCriteria": {"hiddenValues": ["x"]}}]},
        "filterViews": [{"filterViewId": 77, "title": "Big", "range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 10, "startColumnIndex": 0, "endColumnIndex": 3},
                         "filterSpecs": [{"columnIndex": 2, "filterCriteria": {"condition": {"type": "NUMBER_GREATER", "values": [{"userEnteredValue": "5"}]}}}]}],
    }]}
    svc = make_service(meta)
    out = await _get_sheet_details_impl(svc, "sid", include=["filters"])
    f = get_kwargs(svc)["fields"]
    assert "basicFilter(" in f and "filterViews(" in f
    assert "- basic filter Sheet1!A1:C10, sort -C, criteria B: hide x" in out
    assert "- filter view ID 77 'Big': Sheet1!A1:C10, criteria C: NUMBER_GREATER 5" in out


@pytest.mark.asyncio
async def test_charts():
    meta = {"sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"}, "charts": [
        {"chartId": 5, "spec": {"title": "Sales", "basicChart": {"chartType": "COLUMN"}},
         "position": {"overlayPosition": {"anchorCell": {"sheetId": 0, "rowIndex": 1, "columnIndex": 4}}}},
        {"chartId": 6, "spec": {"pieChart": {}}, "position": {"sheetId": 3, "newSheet": False}},
    ]}]}
    svc = make_service(meta)
    out = await _get_sheet_details_impl(svc, "sid", include=["charts"])
    assert "charts(chartId,position,spec)" in get_kwargs(svc)["fields"]
    assert "- ID 5: COLUMN 'Sales', at Sheet1!E2" in out
    assert "- ID 6: pieChart, own sheet 3" in out


@pytest.mark.asyncio
async def test_tables():
    meta = {"sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"}, "tables": [
        {"tableId": "t1", "name": "Orders", "range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 5, "startColumnIndex": 0, "endColumnIndex": 2},
         "columnProperties": [{"columnIndex": 0, "columnName": "Item", "columnType": "TEXT"}, {"columnIndex": 1, "columnName": "Qty", "columnType": "DOUBLE"}]}]}]}
    svc = make_service(meta)
    out = await _get_sheet_details_impl(svc, "sid", include=["tables"])
    assert "tables(tableId,name,range,columnProperties)" in get_kwargs(svc)["fields"]
    assert out == "Tables:\n- ID t1 'Orders': Sheet1!A1:B5, columns Item TEXT, Qty DOUBLE"


@pytest.mark.asyncio
async def test_banding():
    meta = {"sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"}, "bandedRanges": [
        {"bandedRangeId": 3, "range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 9, "startColumnIndex": 0, "endColumnIndex": 4},
         "rowProperties": {"headerColor": RED, "headerColorStyle": {"rgbColor": RED}, "firstBandColorStyle": {"themeColor": "ACCENT1"}, "secondBandColor": {"red": 1, "green": 1, "blue": 1}}}]}]}
    svc = make_service(meta)
    out = await _get_sheet_details_impl(svc, "sid", include=["banding"])
    assert out == "Banding:\n- ID 3: Sheet1!A1:D9, rows header #FF0000, first theme ACCENT1, second #FFFFFF"


@pytest.mark.asyncio
async def test_groups_and_multi_sheet_prefix():
    meta = {"sheets": [
        {"properties": {"sheetId": 0, "title": "Sheet1"},
         "rowGroups": [{"range": {"dimension": "ROWS", "startIndex": 1, "endIndex": 4}, "depth": 1, "collapsed": True}],
         "columnGroups": [{"range": {"dimension": "COLUMNS", "startIndex": 2, "endIndex": 3}, "depth": 2}]},
        {"properties": {"sheetId": 9, "title": "My Tab"}},
    ]}
    svc = make_service(meta)
    out = await _get_sheet_details_impl(svc, "sid", include=["groups"])
    assert get_kwargs(svc)["fields"] == "sheets(properties(sheetId,title),rowGroups,columnGroups)"
    assert "- [Sheet1] rows 2:4, depth 1, collapsed" in out
    assert "- [Sheet1] cols C, depth 2" in out


@pytest.mark.asyncio
async def test_empty_section_says_none():
    svc = make_service({"sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"}}]})
    out = await _get_sheet_details_impl(svc, "sid", include=["charts", "tables"])
    assert out == "Charts: none\nTables: none"


def _cells_resp(rows, default=None, start_row=0, start_col=0):
    resp = {"sheets": [{"data": [{"startRow": start_row, "startColumn": start_col,
                                  "rowData": [{"values": r} for r in rows]}]}]}
    if default is not None:
        resp["properties"] = {"defaultFormat": default}
    return resp


@pytest.mark.asyncio
async def test_formats_grouped_and_defaults_stripped():
    default = {"backgroundColor": {"red": 1, "green": 1, "blue": 1},
               "textFormat": {"fontFamily": "arial,sans,sans-serif", "fontSize": 10, "bold": False}}
    bold = {"userEnteredFormat": {"textFormat": {"bold": True, "fontSize": 10}}}
    same_as_default = {"userEnteredFormat": {"textFormat": {"fontSize": 10}}}
    yellow = {"userEnteredFormat": {"backgroundColorStyle": {"rgbColor": {"red": 1, "green": 1}},
                                    "backgroundColor": {"red": 1, "green": 1},
                                    "numberFormat": {"type": "DATE", "pattern": "yyyy-mm-dd"}}}
    rows = [
        [bold, bold, bold],
        [yellow, same_as_default, {}],
        [yellow, {}, {}],
    ]
    svc = make_service(INDEX, _cells_resp(rows, default))
    out = await _get_sheet_details_impl(svc, "sid", range_name="A1:C3", include=["formats"])
    kw = get_kwargs(svc, 1)
    assert kw["ranges"] == ["Sheet1!A1:C3"]
    assert kw["includeGridData"] is True
    assert kw["fields"] == "sheets(data(startRow,startColumn,rowData(values(userEnteredFormat)))),properties(defaultFormat)"
    assert "- Sheet1!A1:C1: bold" in out
    assert "- Sheet1!A2:A3: bg #FFFF00, number DATE yyyy-mm-dd" in out
    assert "B2" not in out


@pytest.mark.asyncio
async def test_notes_with_sheet_name():
    rows = [[{}, {"note": "line1\nline2"}]]
    svc = make_service(INDEX, _cells_resp(rows, start_row=4))
    out = await _get_sheet_details_impl(svc, "sid", sheet_name="My Tab", range_name="A5:B5", include=["notes"])
    assert get_kwargs(svc, 1)["ranges"] == ["'My Tab'!A5:B5"]
    assert "properties(defaultFormat)" not in get_kwargs(svc, 1)["fields"]
    assert "- 'My Tab'!B5: line1 / line2" in out


@pytest.mark.asyncio
async def test_validation_grouped():
    rule = {"dataValidation": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "Yes"}, {"userEnteredValue": "No"}]},
                               "strict": True, "showCustomUi": True}}
    svc = make_service(INDEX, _cells_resp([[rule], [rule], [{}]], start_col=3))
    out = await _get_sheet_details_impl(svc, "sid", range_name="Sheet1!D1:D3", include=["validation"])
    assert "dataValidation" in get_kwargs(svc, 1)["fields"]
    assert "- Sheet1!D1:D2: ONE_OF_LIST Yes, No (strict, dropdown)" in out


@pytest.mark.asyncio
async def test_cell_cap_500():
    svc = make_service(INDEX, _cells_resp([]))
    out = await _get_sheet_details_impl(svc, "sid", range_name="Sheet1!A1:J100", include=["notes"])
    assert get_kwargs(svc, 1)["ranges"] == ["Sheet1!A1:J50"]
    assert "Range has 1000 cells; showing the first 500-cell block (Sheet1!A1:J50)" in out


@pytest.mark.asyncio
async def test_open_range_clamped_to_grid():
    svc = make_service(INDEX, _cells_resp([]))
    await _get_sheet_details_impl(svc, "sid", range_name="'My Tab'!A:B", include=["formats"])
    # 100 rows x 2 cols = 200 cells, no cap
    assert get_kwargs(svc, 1)["ranges"] == ["'My Tab'!A1:B100"]


@pytest.mark.asyncio
async def test_cell_items_need_range():
    with pytest.raises(UserInputError, match="range_name"):
        await _get_sheet_details_impl(Mock(), "sid", include=["formats"])


@pytest.mark.asyncio
async def test_unknown_include():
    with pytest.raises(UserInputError, match="Unknown include"):
        await _get_sheet_details_impl(Mock(), "sid", include=["bogus"])


@pytest.mark.asyncio
async def test_sheet_and_cells_together_two_calls():
    svc = make_service(SHEET_META, INDEX, _cells_resp([[{"note": "hi"}]]))
    out = await _get_sheet_details_impl(svc, "sid", range_name="A1", include=["sheet", "notes"])
    assert svc.spreadsheets().get.call_count == 3
    assert "Sheets:" in out and "- Sheet1!A1: hi" in out


def test_group_cells_rectangles():
    cells = {(0, 0): "x", (0, 1): "x", (1, 0): "x", (1, 1): "x", (1, 2): "y"}
    assert _group_cells(cells) == [(0, 0, 2, 2, "x"), (1, 2, 2, 3, "y")]


def test_strip_defaults_keeps_colors_whole():
    from gsheets.sheets_objects_tools import _strip_defaults

    default = {"backgroundColor": {"red": 1, "green": 1, "blue": 1}, "textFormat": {"bold": False, "fontSize": 10}}
    yellow = {"backgroundColor": {"red": 1, "green": 1}, "backgroundColorStyle": {"rgbColor": {"red": 1, "green": 1}}}
    assert _strip_defaults(yellow, default) == yellow
    white = {"backgroundColor": {"red": 1, "green": 1, "blue": 1},
             "backgroundColorStyle": {"rgbColor": {"red": 1, "green": 1, "blue": 1}},
             "textFormat": {"bold": False, "fontSize": 12}}
    assert _strip_defaults(white, default) == {"textFormat": {"fontSize": 12}}
