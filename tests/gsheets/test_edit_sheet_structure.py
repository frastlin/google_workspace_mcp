"""Unit tests for edit_sheet_structure (Phase 3)."""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gsheets.sheets_structure_tools import _edit_sheet_structure_impl

SHEETS = {
    "sheets": [
        {"properties": {"sheetId": 0, "title": "Sheet1", "gridProperties": {"rowCount": 1000, "columnCount": 26}}},
        {
            "properties": {"sheetId": 42, "title": "Data", "gridProperties": {"rowCount": 100, "columnCount": 10}},
            "rowGroups": [{"range": {"dimension": "ROWS", "startIndex": 4, "endIndex": 7}, "depth": 1}],
        },
        {"properties": {"sheetId": 7, "title": "My Tab", "gridProperties": {"rowCount": 10, "columnCount": 3}}},
    ]
}


def make_service():
    svc = Mock()
    svc.spreadsheets().get().execute = Mock(return_value=SHEETS)
    svc.spreadsheets().batchUpdate().execute = Mock(return_value={})
    return svc


async def run(operation, **kwargs):
    svc = make_service()
    result = await _edit_sheet_structure_impl(svc, "ssid", operation, **kwargs)
    body = svc.spreadsheets().batchUpdate.call_args[1]["body"]
    assert len(body["requests"]) == 1
    return body["requests"][0], result


async def bad(operation, **kwargs):
    svc = make_service()
    with pytest.raises(UserInputError):
        await _edit_sheet_structure_impl(svc, "ssid", operation, **kwargs)
    svc.spreadsheets().batchUpdate().execute.assert_not_called()


DATA_5_7 = {"sheetId": 42, "dimension": "ROWS", "startIndex": 4, "endIndex": 7}
DATA_C_E = {"sheetId": 42, "dimension": "COLUMNS", "startIndex": 2, "endIndex": 5}


# --- insert / delete dimensions -------------------------------------------


@pytest.mark.asyncio
async def test_insert_rows():
    req, result = await run("insert_rows", range_name="Data!5:7")
    assert req == {"insertDimension": {"range": DATA_5_7, "inheritFromBefore": True}}
    assert "3 rows" in result and "Data!5:7" in result


@pytest.mark.asyncio
async def test_insert_rows_at_top_does_not_inherit():
    req, _ = await run("insert_rows", range_name="Data!1:2", inherit_from_before=True)
    assert req["insertDimension"]["inheritFromBefore"] is False


@pytest.mark.asyncio
async def test_insert_rows_sheet_name_and_count_with_range():
    req, _ = await run("insert_rows", range_name="5:5", sheet_name="Data", count=3)
    assert req["insertDimension"]["range"] == DATA_5_7


@pytest.mark.asyncio
async def test_insert_rows_append():
    req, result = await run("insert_rows", sheet_name="Data", count=5)
    assert req == {"appendDimension": {"sheetId": 42, "dimension": "ROWS", "length": 5}}
    assert "5 rows" in result and "Data" in result


@pytest.mark.asyncio
async def test_insert_columns():
    req, _ = await run("insert_columns", range_name="Data!C:E", inherit_from_before=False)
    assert req == {"insertDimension": {"range": DATA_C_E, "inheritFromBefore": False}}


@pytest.mark.asyncio
async def test_insert_columns_append():
    req, _ = await run("insert_columns", sheet_name="Data", count=2)
    assert req == {"appendDimension": {"sheetId": 42, "dimension": "COLUMNS", "length": 2}}


@pytest.mark.asyncio
async def test_delete_rows():
    req, result = await run("delete_rows", range_name="Data!5:7")
    assert req == {"deleteDimension": {"range": DATA_5_7}}
    assert "Data!5:7" in result and "3 rows" in result


@pytest.mark.asyncio
async def test_delete_columns():
    req, result = await run("delete_columns", range_name="'My Tab'!B:B")
    assert req == {
        "deleteDimension": {"range": {"sheetId": 7, "dimension": "COLUMNS", "startIndex": 1, "endIndex": 2}}
    }
    assert "'My Tab'!B:B" in result and "1 column" in result


# --- cells ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_insert_cells_shift_right():
    req, result = await run("insert_cells", range_name="Data!B2:C3", shift="columns")
    assert req == {
        "insertRange": {
            "range": {"sheetId": 42, "startRowIndex": 1, "endRowIndex": 3, "startColumnIndex": 1, "endColumnIndex": 3},
            "shiftDimension": "COLUMNS",
        }
    }
    assert "right" in result


@pytest.mark.asyncio
async def test_delete_cells_default_shift_rows():
    req, result = await run("delete_cells", range_name="Data!B2")
    assert req == {
        "deleteRange": {
            "range": {"sheetId": 42, "startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 1, "endColumnIndex": 2},
            "shiftDimension": "ROWS",
        }
    }
    assert "Data!B2" in result


@pytest.mark.asyncio
async def test_merge():
    req, result = await run("merge", range_name="Data!A1:C1", merge_type="rows")
    assert req == {
        "mergeCells": {
            "range": {"sheetId": 42, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 3},
            "mergeType": "MERGE_ROWS",
        }
    }
    assert "Data!A1:C1" in result


@pytest.mark.asyncio
async def test_unmerge():
    req, _ = await run("unmerge", range_name="Data!A1:C1")
    assert req == {
        "unmergeCells": {
            "range": {"sheetId": 42, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 3}
        }
    }


# --- move / resize / hide ----------------------------------------------------


@pytest.mark.asyncio
async def test_move_rows():
    req, result = await run("move_rows", range_name="Data!5:7", destination="2")
    assert req == {"moveDimension": {"source": DATA_5_7, "destinationIndex": 1}}
    assert "row 2" in result


@pytest.mark.asyncio
async def test_move_columns():
    req, _ = await run("move_columns", range_name="Data!C:E", destination="H")
    assert req == {"moveDimension": {"source": DATA_C_E, "destinationIndex": 7}}


@pytest.mark.asyncio
async def test_resize():
    req, _ = await run("resize", range_name="Data!C:E", size=150)
    assert req == {
        "updateDimensionProperties": {"range": DATA_C_E, "properties": {"pixelSize": 150}, "fields": "pixelSize"}
    }


@pytest.mark.asyncio
async def test_auto_fit():
    req, _ = await run("auto_fit", range_name="Data!C:E")
    assert req == {"autoResizeDimensions": {"dimensions": DATA_C_E}}


@pytest.mark.asyncio
async def test_hide():
    req, _ = await run("hide", range_name="Data!C:E")
    assert req == {
        "updateDimensionProperties": {"range": DATA_C_E, "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}
    }


@pytest.mark.asyncio
async def test_unhide():
    req, _ = await run("unhide", range_name="Data!5:7")
    assert req == {
        "updateDimensionProperties": {
            "range": DATA_5_7,
            "properties": {"hiddenByUser": False},
            "fields": "hiddenByUser",
        }
    }


# --- freeze -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_freeze_rows():
    req, result = await run("freeze", range_name="Data!1:2")
    assert req == {
        "updateSheetProperties": {
            "properties": {"sheetId": 42, "gridProperties": {"frozenRowCount": 2}},
            "fields": "gridProperties.frozenRowCount",
        }
    }
    assert "2 rows" in result


@pytest.mark.asyncio
async def test_freeze_columns():
    req, _ = await run("freeze", range_name="Data!A:B")
    assert req["updateSheetProperties"]["properties"]["gridProperties"] == {"frozenColumnCount": 2}
    assert req["updateSheetProperties"]["fields"] == "gridProperties.frozenColumnCount"


@pytest.mark.asyncio
async def test_unfreeze_with_count_zero():
    req, result = await run("freeze", range_name="Data!1:1", count=0)
    assert req["updateSheetProperties"]["properties"]["gridProperties"] == {"frozenRowCount": 0}
    assert "Unfroze" in result


# --- groups -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_group():
    req, _ = await run("group", range_name="Data!5:7")
    assert req == {"addDimensionGroup": {"range": DATA_5_7}}


@pytest.mark.asyncio
async def test_ungroup():
    req, _ = await run("ungroup", range_name="Data!5:7")
    assert req == {"deleteDimensionGroup": {"range": DATA_5_7}}


@pytest.mark.asyncio
async def test_collapse():
    req, _ = await run("collapse", range_name="Data!5:7")
    assert req == {
        "updateDimensionGroup": {
            "dimensionGroup": {"range": DATA_5_7, "depth": 1, "collapsed": True},
            "fields": "collapsed",
        }
    }


@pytest.mark.asyncio
async def test_expand():
    req, _ = await run("expand", range_name="Data!5:7")
    assert req["updateDimensionGroup"]["dimensionGroup"]["collapsed"] is False


@pytest.mark.asyncio
async def test_collapse_without_matching_group():
    await bad("collapse", range_name="Data!8:9")


# --- tabs -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tab_color():
    req, _ = await run("tab_color", sheet_name="Data", value="#FF0000")
    assert req == {
        "updateSheetProperties": {
            "properties": {"sheetId": 42, "tabColorStyle": {"rgbColor": {"red": 1.0, "green": 0.0, "blue": 0.0}}},
            "fields": "tabColorStyle",
        }
    }


@pytest.mark.asyncio
async def test_hide_tab():
    req, _ = await run("hide_tab", sheet_name="My Tab")
    assert req == {
        "updateSheetProperties": {"properties": {"sheetId": 7, "hidden": True}, "fields": "hidden"}
    }


@pytest.mark.asyncio
async def test_unhide_tab_from_range_sheet():
    req, _ = await run("unhide_tab", range_name="'My Tab'!A1")
    assert req == {
        "updateSheetProperties": {"properties": {"sheetId": 7, "hidden": False}, "fields": "hidden"}
    }


# --- spreadsheet properties --------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,value,field,expected",
    [
        ("set_spreadsheet_title", "Budget", "title", "Budget"),
        ("set_locale", "en_GB", "locale", "en_GB"),
        ("set_time_zone", "America/New_York", "timeZone", "America/New_York"),
        ("set_recalc", "minute", "autoRecalc", "MINUTE"),
    ],
)
async def test_spreadsheet_properties(operation, value, field, expected):
    req, _ = await run(operation, value=value)
    assert req == {"updateSpreadsheetProperties": {"properties": {field: expected}, "fields": field}}


# --- shape errors -----------------------------------------------------------


@pytest.mark.asyncio
async def test_insert_rows_with_cell_range_errors():
    await bad("insert_rows", range_name="Data!A5:C7")


@pytest.mark.asyncio
async def test_insert_rows_with_column_range_errors():
    await bad("insert_rows", range_name="Data!C:E")


@pytest.mark.asyncio
async def test_merge_single_cell_errors():
    await bad("merge", range_name="Data!B2")


@pytest.mark.asyncio
async def test_freeze_cell_range_errors():
    await bad("freeze", range_name="Data!A1:B2")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,kwargs",
    [
        ("insert_rows", {}),
        ("delete_rows", {}),
        ("insert_cells", {"range_name": "Data!5:7"}),
        ("move_rows", {"range_name": "Data!5:7"}),
        ("move_rows", {"range_name": "Data!5:7", "destination": "6"}),
        ("move_columns", {"range_name": "Data!C:E", "destination": "3"}),
        ("resize", {"range_name": "Data!C:E"}),
        ("tab_color", {"value": "#FF0000"}),
        ("tab_color", {"sheet_name": "Data", "value": "red"}),
        ("set_recalc", {"value": "sometimes"}),
        ("set_time_zone", {}),
    ],
)
async def test_missing_or_bad_arguments(operation, kwargs):
    await bad(operation, **kwargs)
