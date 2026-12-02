"""Tests for manage_sheet_objects (_manage_sheet_objects_impl): exact request bodies."""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gsheets.sheets_objects_tools import (
    _manage_sheet_objects_impl,
    _parse_criteria,
    _parse_sort_by,
)

INDEX = {
    "sheets": [
        {"properties": {"sheetId": 0, "title": "Sheet1", "gridProperties": {"rowCount": 1000, "columnCount": 26}}},
        {"properties": {"sheetId": 9, "title": "Data", "gridProperties": {"rowCount": 100, "columnCount": 10}}},
    ]
}
A1C10 = {"sheetId": 9, "startRowIndex": 0, "endRowIndex": 10, "startColumnIndex": 0, "endColumnIndex": 3}


def make_service(reply=None):
    svc = Mock()
    svc.spreadsheets().get().execute = Mock(return_value=INDEX)
    svc.spreadsheets().batchUpdate().execute = Mock(return_value={"replies": [reply or {}]})
    svc.spreadsheets().get.reset_mock()
    svc.spreadsheets().batchUpdate.reset_mock()
    return svc


def sent(svc) -> dict:
    return svc.spreadsheets().batchUpdate.call_args.kwargs["body"]["requests"][0]


async def run(reply=None, **kw):
    svc = make_service(reply)
    out = await _manage_sheet_objects_impl(svc, "sid", **kw)
    return svc, out


# named_range ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_named_range_add():
    reply = {"addNamedRange": {"namedRange": {"namedRangeId": "nr1", "name": "Totals", "range": A1C10}}}
    svc, out = await run(reply, object_type="named_range", action="add", range_name="Data!A1:C10", name="Totals")
    assert sent(svc) == {"addNamedRange": {"namedRange": {"name": "Totals", "range": A1C10}}}
    assert out == "Added named range 'Totals' Data!A1:C10 (ID nr1)."


@pytest.mark.asyncio
async def test_named_range_update():
    svc, out = await run(object_type="named_range", action="update", object_id="nr1", name="Sums")
    assert sent(svc) == {"updateNamedRange": {"namedRange": {"namedRangeId": "nr1", "name": "Sums"}, "fields": "name"}}
    svc.spreadsheets().get.assert_not_called()
    assert "Updated named range ID nr1" in out


@pytest.mark.asyncio
async def test_named_range_update_range():
    svc, _ = await run(object_type="named_range", action="update", object_id="nr1", range_name="Data!A1:C10")
    assert sent(svc) == {"updateNamedRange": {"namedRange": {"namedRangeId": "nr1", "range": A1C10}, "fields": "range"}}


@pytest.mark.asyncio
async def test_named_range_delete():
    svc, out = await run(object_type="named_range", action="delete", object_id="nr1")
    assert sent(svc) == {"deleteNamedRange": {"namedRangeId": "nr1"}}
    assert out == "Deleted named range ID nr1."


# protected_range -----------------------------------------------------------

@pytest.mark.asyncio
async def test_protected_add_warning_only():
    reply = {"addProtectedRange": {"protectedRange": {"protectedRangeId": 55, "range": A1C10, "warningOnly": True}}}
    svc, out = await run(reply, object_type="protected_range", action="add", range_name="Data!A1:C10",
                         options={"warning_only": True, "description": "hdr"})
    assert sent(svc) == {"addProtectedRange": {"protectedRange": {"range": A1C10, "description": "hdr", "warningOnly": True}}}
    assert out == "Protected Data!A1:C10, warning only (ID 55)."


@pytest.mark.asyncio
async def test_protected_add_editors():
    svc, _ = await run(object_type="protected_range", action="add", range_name="Data!A1:C10",
                       options={"editors": ["a@x.com", "b@x.com"]})
    assert sent(svc) == {"addProtectedRange": {"protectedRange": {"range": A1C10, "editors": {"users": ["a@x.com", "b@x.com"]}}}}


@pytest.mark.asyncio
async def test_protected_update():
    svc, out = await run(object_type="protected_range", action="update", object_id="55", options={"description": "new"})
    assert sent(svc) == {"updateProtectedRange": {"protectedRange": {"description": "new", "protectedRangeId": 55}, "fields": "description"}}
    assert out == "Updated protected range ID 55 (description)."


@pytest.mark.asyncio
async def test_protected_delete():
    svc, out = await run(object_type="protected_range", action="delete", object_id="55")
    assert sent(svc) == {"deleteProtectedRange": {"protectedRangeId": 55}}
    assert out == "Deleted protected range ID 55."


# banding -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_banding_add_defaults_and_header():
    reply = {"addBanding": {"bandedRange": {"bandedRangeId": 8, "range": A1C10}}}
    svc, out = await run(reply, object_type="banding", action="add", range_name="Data!A1:C10", options={"header_color": "#FF0000"})
    assert sent(svc) == {"addBanding": {"bandedRange": {"range": A1C10, "rowProperties": {
        "headerColorStyle": {"rgbColor": {"red": 1.0, "green": 0.0, "blue": 0.0}},
        "firstBandColorStyle": {"rgbColor": {"red": 1.0, "green": 1.0, "blue": 1.0}},
        "secondBandColorStyle": {"rgbColor": {"red": 243 / 255, "green": 243 / 255, "blue": 243 / 255}},
    }}}}
    assert out == "Added banding on Data!A1:C10 (ID 8)."


@pytest.mark.asyncio
async def test_banding_update():
    svc, _ = await run(object_type="banding", action="update", object_id="8", options={"second_color": "#000000"})
    assert sent(svc) == {"updateBanding": {
        "bandedRange": {"bandedRangeId": 8, "rowProperties": {"secondBandColorStyle": {"rgbColor": {"red": 0.0, "green": 0.0, "blue": 0.0}}}},
        "fields": "rowProperties.secondBandColorStyle"}}


@pytest.mark.asyncio
async def test_banding_delete():
    svc, _ = await run(object_type="banding", action="delete", object_id="8")
    assert sent(svc) == {"deleteBanding": {"bandedRangeId": 8}}


# basic_filter --------------------------------------------------------------

@pytest.mark.asyncio
async def test_basic_filter_add():
    svc, out = await run(object_type="basic_filter", action="add", range_name="Data!A1:C10",
                         options={"sort_by": ["-C"], "criteria": {"B": {"hidden": ["x"]}}})
    assert sent(svc) == {"setBasicFilter": {"filter": {
        "range": A1C10,
        "sortSpecs": [{"dimensionIndex": 2, "sortOrder": "DESCENDING"}],
        "filterSpecs": [{"columnIndex": 1, "filterCriteria": {"hiddenValues": ["x"]}}],
    }}}
    assert out == "Set basic filter on Data!A1:C10."


@pytest.mark.asyncio
async def test_basic_filter_update():
    svc, _ = await run(object_type="basic_filter", action="update", range_name="Data!A1:C10", options={"sort_by": ["A"]})
    assert sent(svc) == {"setBasicFilter": {"filter": {"range": A1C10, "sortSpecs": [{"dimensionIndex": 0, "sortOrder": "ASCENDING"}]}}}


@pytest.mark.asyncio
async def test_basic_filter_delete_by_tab():
    svc, out = await run(object_type="basic_filter", action="delete", range_name="Data")
    assert sent(svc) == {"clearBasicFilter": {"sheetId": 9}}
    assert out == "Removed the basic filter from Data."


@pytest.mark.asyncio
async def test_basic_filter_delete_defaults_first_tab():
    svc, _ = await run(object_type="basic_filter", action="delete")
    assert sent(svc) == {"clearBasicFilter": {"sheetId": 0}}


# filter_view ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_filter_view_add():
    reply = {"addFilterView": {"filter": {"filterViewId": 123, "title": "Big", "range": A1C10}}}
    svc, out = await run(reply, object_type="filter_view", action="add", range_name="Data!A1:C10", name="Big",
                         options={"criteria": {"C": {"condition": "number_greater", "values": [5]}}})
    assert sent(svc) == {"addFilterView": {"filter": {
        "title": "Big", "range": A1C10,
        "filterSpecs": [{"columnIndex": 2, "filterCriteria": {"condition": {"type": "NUMBER_GREATER", "values": [{"userEnteredValue": "5"}]}}}],
    }}}
    assert out == "Added filter view 'Big' on Data!A1:C10 (ID 123)."


@pytest.mark.asyncio
async def test_filter_view_update():
    svc, out = await run(object_type="filter_view", action="update", object_id="123", name="Small", options={"sort_by": ["B"]})
    assert sent(svc) == {"updateFilterView": {"filter": {
        "title": "Small", "sortSpecs": [{"dimensionIndex": 1, "sortOrder": "ASCENDING"}], "filterViewId": 123},
        "fields": "title,sortSpecs"}}
    assert out == "Updated filter view ID 123 (title,sortSpecs)."


@pytest.mark.asyncio
async def test_filter_view_delete():
    svc, _ = await run(object_type="filter_view", action="delete", object_id="123")
    assert sent(svc) == {"deleteFilterView": {"filterId": 123}}


@pytest.mark.asyncio
async def test_filter_view_duplicate():
    reply = {"duplicateFilterView": {"filter": {"filterViewId": 456, "title": "Big copy"}}}
    svc, out = await run(reply, object_type="filter_view", action="duplicate", object_id="123")
    assert sent(svc) == {"duplicateFilterView": {"filterId": 123}}
    assert out == "Duplicated filter view 123 as filter view 'Big copy' (ID 456)."


# table ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_table_add():
    reply = {"addTable": {"table": {"tableId": "tbl1", "name": "Orders", "range": A1C10}}}
    svc, out = await run(reply, object_type="table", action="add", range_name="Data!A1:C10", name="Orders",
                         options={"columns": [{"name": "Item", "type": "text"}, {"name": "Qty", "type": "DOUBLE"},
                                              {"name": "Status", "type": "DROPDOWN", "values": ["Open", "Done"]}]})
    reqs = svc.spreadsheets().batchUpdate.call_args.kwargs["body"]["requests"]
    # Column names are written to the header row first (API places columnName
    # at column A otherwise), then the table is added without columnName.
    assert reqs[0] == {"updateCells": {
        "start": {"sheetId": 9, "rowIndex": 0, "columnIndex": 0},
        "rows": [{"values": [{"userEnteredValue": {"stringValue": n}} for n in ("Item", "Qty", "Status")]}],
        "fields": "userEnteredValue"}}
    assert reqs[1] == {"addTable": {"table": {"name": "Orders", "range": A1C10, "columnProperties": [
        {"columnIndex": 0, "columnType": "TEXT"},
        {"columnIndex": 1, "columnType": "DOUBLE"},
        {"columnIndex": 2, "columnType": "DROPDOWN", "dataValidationRule": {"condition": {
            "type": "ONE_OF_LIST", "values": [{"userEnteredValue": "Open"}, {"userEnteredValue": "Done"}]}}},
    ]}}}
    # Header rewritten after the table: the first table on a tab resets its
    # first header cell to "Column 1".
    assert reqs[2] == reqs[0] and len(reqs) == 3
    assert out == "Added table 'Orders' on Data!A1:C10 (ID tbl1)."


@pytest.mark.asyncio
async def test_table_update():
    svc, out = await run(object_type="table", action="update", object_id="tbl1", name="Orders2")
    assert sent(svc) == {"updateTable": {"table": {"name": "Orders2", "tableId": "tbl1"}, "fields": "name"}}
    assert out == "Updated table ID tbl1 (name)."


@pytest.mark.asyncio
async def test_table_delete():
    svc, out = await run(object_type="table", action="delete", object_id="tbl1")
    assert sent(svc) == {"deleteTable": {"tableId": "tbl1"}}
    assert out == "Deleted table ID tbl1."


# errors and parsers --------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("otype", ["named_range", "protected_range", "banding", "basic_filter", "table"])
async def test_duplicate_only_filter_view(otype):
    with pytest.raises(UserInputError, match="duplicate"):
        await run(object_type=otype, action="duplicate", object_id="1")


@pytest.mark.asyncio
async def test_missing_object_id():
    with pytest.raises(UserInputError, match="object_id is required"):
        await run(object_type="banding", action="delete")


@pytest.mark.asyncio
async def test_non_numeric_id():
    with pytest.raises(UserInputError, match="numeric"):
        await run(object_type="filter_view", action="delete", object_id="abc")


@pytest.mark.asyncio
async def test_add_needs_range():
    with pytest.raises(UserInputError, match="range_name is required"):
        await run(object_type="table", action="add", name="T")


@pytest.mark.asyncio
async def test_update_needs_something():
    with pytest.raises(UserInputError, match="Give"):
        await run(object_type="named_range", action="update", object_id="nr1")


@pytest.mark.asyncio
async def test_bad_table_type():
    with pytest.raises(UserInputError, match="Column type"):
        await run(object_type="table", action="add", range_name="A1:B2", options={"columns": [{"name": "x", "type": "BLOB"}]})


def test_parse_sort_by():
    assert _parse_sort_by(["B", "-C", "aa"]) == [
        {"dimensionIndex": 1, "sortOrder": "ASCENDING"},
        {"dimensionIndex": 2, "sortOrder": "DESCENDING"},
        {"dimensionIndex": 26, "sortOrder": "ASCENDING"},
    ]
    assert _parse_sort_by("A,-B") == [
        {"dimensionIndex": 0, "sortOrder": "ASCENDING"},
        {"dimensionIndex": 1, "sortOrder": "DESCENDING"},
    ]
    with pytest.raises(UserInputError):
        _parse_sort_by(["1"])


def test_parse_criteria_errors():
    with pytest.raises(UserInputError):
        _parse_criteria({"C": {}})
    with pytest.raises(UserInputError):
        _parse_criteria(["C"])
