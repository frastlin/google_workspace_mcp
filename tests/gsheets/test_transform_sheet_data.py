"""Unit tests for the transform_sheet_data tool (Phase 4)."""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gsheets.a1_resolver import SheetIndex
from gsheets.sheets_transform_tools import (
    PASTE_TYPES,
    _transform_sheet_data_impl,
    parse_sort_by,
)

SHEETS = {
    "sheets": [
        {"properties": {"sheetId": 0, "title": "Sheet1", "gridProperties": {"rowCount": 1000, "columnCount": 26}}},
        {"properties": {"sheetId": 42, "title": "Data", "gridProperties": {"rowCount": 100, "columnCount": 5}}},
    ]
}


def make_service(reply=None):
    svc = Mock()
    svc.spreadsheets().get().execute = Mock(return_value=SHEETS)
    svc.spreadsheets().batchUpdate().execute = Mock(
        return_value={"replies": [reply or {}]}
    )
    return svc


def sent_request(svc) -> dict:
    body = svc.spreadsheets().batchUpdate.call_args[1]["body"]
    assert len(body["requests"]) == 1
    return body["requests"][0]


async def run(svc=None, reply=None, **kwargs):
    svc = svc or make_service(reply)
    result = await _transform_sheet_data_impl(svc, "ssid", **kwargs)
    return svc, result


def grid(sheet_id, r0, r1, c0, c1):
    return {
        "sheetId": sheet_id,
        "startRowIndex": r0,
        "endRowIndex": r1,
        "startColumnIndex": c0,
        "endColumnIndex": c1,
    }


# copy -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("paste_type,api", list(PASTE_TYPES.items()))
async def test_copy_each_paste_type(paste_type, api):
    svc, result = await run(
        operation="copy", range_name="Data!A1:B2", destination="Sheet1!D5:E6",
        paste_type=paste_type,
    )
    assert sent_request(svc) == {
        "copyPaste": {
            "source": grid(42, 0, 2, 0, 2),
            "destination": grid(0, 4, 6, 3, 5),
            "pasteType": api,
            "pasteOrientation": "NORMAL",
        }
    }
    assert "Data!A1:B2" in result and paste_type in result


@pytest.mark.asyncio
async def test_copy_transpose():
    svc, result = await run(
        operation="copy", range_name="A1:B2", destination="D1", transpose=True
    )
    assert sent_request(svc)["copyPaste"]["pasteOrientation"] == "TRANSPOSE"
    assert "transposed" in result


@pytest.mark.asyncio
async def test_copy_needs_destination():
    with pytest.raises(UserInputError, match="destination"):
        await run(operation="copy", range_name="A1:B2")


# cut --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cut():
    svc, result = await run(operation="cut", range_name="Data!A1:B2", destination="Data!C3:D4")
    assert sent_request(svc) == {
        "cutPaste": {
            "source": grid(42, 0, 2, 0, 2),
            "destination": {"sheetId": 42, "rowIndex": 2, "columnIndex": 2},
            "pasteType": "PASTE_NORMAL",
        }
    }
    assert "now empty" in result and "Data!A1:B2" in result


# find_replace -----------------------------------------------------------

FR_REPLY = {
    "findReplace": {
        "valuesChanged": 3,
        "occurrencesChanged": 4,
        "rowsChanged": 2,
        "sheetsChanged": 1,
    }
}


@pytest.mark.asyncio
async def test_find_replace_scope_range():
    svc, result = await run(
        reply=FR_REPLY, operation="find_replace", range_name="Data!A1:C9",
        find="cat", replace="dog", match_case=True, whole_cell=True,
        use_regex=True, include_formulas=True,
    )
    assert sent_request(svc) == {
        "findReplace": {
            "find": "cat",
            "replacement": "dog",
            "matchCase": True,
            "matchEntireCell": True,
            "searchByRegex": True,
            "includeFormulas": True,
            "range": grid(42, 0, 9, 0, 3),
        }
    }
    assert "4 occurrences in 2 rows on 1 sheets" in result
    assert "Data!A1:C9" in result


@pytest.mark.asyncio
async def test_find_replace_scope_sheet():
    svc, result = await run(
        reply=FR_REPLY, operation="find_replace", range_name="Data",
        find="cat", replace="dog", scope="sheet",
    )
    fr = sent_request(svc)["findReplace"]
    assert fr["sheetId"] == 42
    assert "range" not in fr and "allSheets" not in fr
    assert fr["matchCase"] is False and fr["searchByRegex"] is False
    assert "sheet 'Data'" in result


@pytest.mark.asyncio
async def test_find_replace_scope_sheet_defaults_to_first_tab():
    svc, _ = await run(operation="find_replace", find="x", scope="sheet")
    assert sent_request(svc)["findReplace"]["sheetId"] == 0


@pytest.mark.asyncio
async def test_find_replace_scope_all():
    svc, result = await run(
        reply={"findReplace": {}}, operation="find_replace", find="cat", scope="all"
    )
    fr = sent_request(svc)["findReplace"]
    assert fr["allSheets"] is True and fr["replacement"] == ""
    assert "all sheets" in result and "0 occurrences" in result


@pytest.mark.asyncio
async def test_find_replace_needs_find_and_range():
    with pytest.raises(UserInputError, match="find"):
        await run(operation="find_replace", range_name="A1:B2")
    with pytest.raises(UserInputError, match="range_name"):
        await run(operation="find_replace", find="x")


# sort -------------------------------------------------------------------


def test_parse_sort_by_descending():
    assert parse_sort_by(["-C"], None) == [
        {"dimensionIndex": 2, "sortOrder": "DESCENDING"}
    ]


def test_parse_sort_by_mixed():
    assert parse_sort_by(["B", "+aa", " -c "]) == [
        {"dimensionIndex": 1, "sortOrder": "ASCENDING"},
        {"dimensionIndex": 26, "sortOrder": "ASCENDING"},
        {"dimensionIndex": 2, "sortOrder": "DESCENDING"},
    ]


def test_parse_sort_by_errors():
    with pytest.raises(UserInputError):
        parse_sort_by([])
    with pytest.raises(UserInputError):
        parse_sort_by(["2"])
    idx = SheetIndex(sheets=SHEETS["sheets"])
    with pytest.raises(UserInputError, match="outside"):
        parse_sort_by(["F"], idx, 42)


@pytest.mark.asyncio
async def test_sort():
    svc, result = await run(operation="sort", range_name="Data!A2:E50", sort_by=["B", "-C"])
    assert sent_request(svc) == {
        "sortRange": {
            "range": grid(42, 1, 50, 0, 5),
            "sortSpecs": [
                {"dimensionIndex": 1, "sortOrder": "ASCENDING"},
                {"dimensionIndex": 2, "sortOrder": "DESCENDING"},
            ],
        }
    }
    assert "B ascending, C descending" in result


@pytest.mark.asyncio
async def test_sort_needs_sort_by():
    with pytest.raises(UserInputError, match="sort_by"):
        await run(operation="sort", range_name="A1:B5")


# shuffle / trim ---------------------------------------------------------


@pytest.mark.asyncio
async def test_shuffle():
    svc, _ = await run(operation="shuffle", range_name="A2:C10")
    assert sent_request(svc) == {"randomizeRange": {"range": grid(0, 1, 10, 0, 3)}}


@pytest.mark.asyncio
async def test_trim():
    svc, result = await run(
        reply={"trimWhitespace": {"cellsChangedCount": 7}},
        operation="trim", range_name="Data!A:A",
    )
    assert sent_request(svc) == {
        "trimWhitespace": {
            "range": {"sheetId": 42, "startColumnIndex": 0, "endColumnIndex": 1}
        }
    }
    assert "7 cells changed" in result


# dedupe -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_dedupe_with_columns():
    svc, result = await run(
        reply={"deleteDuplicates": {"duplicatesRemovedCount": 3}},
        operation="dedupe", range_name="Data!A1:D20", columns=["A", "c"],
    )
    assert sent_request(svc) == {
        "deleteDuplicates": {
            "range": grid(42, 0, 20, 0, 4),
            "comparisonColumns": [
                {"sheetId": 42, "dimension": "COLUMNS", "startIndex": 0, "endIndex": 1},
                {"sheetId": 42, "dimension": "COLUMNS", "startIndex": 2, "endIndex": 3},
            ],
        }
    }
    assert "3 rows removed" in result and "compared A, C" in result


@pytest.mark.asyncio
async def test_dedupe_all_columns():
    svc, result = await run(operation="dedupe", range_name="A1:D20")
    assert "comparisonColumns" not in sent_request(svc)["deleteDuplicates"]
    assert "all columns" in result and "0 rows removed" in result


# autofill ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_autofill_down():
    svc, result = await run(operation="autofill", range_name="A1:A2", destination="A3:A10")
    assert sent_request(svc) == {
        "autoFill": {
            "sourceAndDestination": {
                "source": grid(0, 0, 2, 0, 1),
                "dimension": "ROWS",
                "fillLength": 8,
            }
        }
    }


@pytest.mark.asyncio
async def test_autofill_whole_range_right_and_up():
    svc, _ = await run(operation="autofill", range_name="A1:B1", destination="A1:F1")
    sd = sent_request(svc)["autoFill"]["sourceAndDestination"]
    assert sd["dimension"] == "COLUMNS" and sd["fillLength"] == 4
    svc, _ = await run(operation="autofill", range_name="A5:A6", destination="A2:A4")
    sd = sent_request(svc)["autoFill"]["sourceAndDestination"]
    assert sd["dimension"] == "ROWS" and sd["fillLength"] == -3


@pytest.mark.asyncio
async def test_autofill_bad_destination():
    with pytest.raises(UserInputError, match="extend"):
        await run(operation="autofill", range_name="A1:A2", destination="B3:B9")


# text_to_columns --------------------------------------------------------


@pytest.mark.asyncio
async def test_text_to_columns_default_auto():
    svc, _ = await run(operation="text_to_columns", range_name="A1:A10")
    assert sent_request(svc) == {
        "textToColumns": {"source": grid(0, 0, 10, 0, 1), "delimiterType": "AUTODETECT"}
    }


@pytest.mark.asyncio
async def test_text_to_columns_named_and_custom():
    svc, _ = await run(operation="text_to_columns", range_name="A1:A10", delimiter=";")
    assert sent_request(svc)["textToColumns"]["delimiterType"] == "SEMICOLON"
    svc, _ = await run(operation="text_to_columns", range_name="A1:A10", delimiter="|")
    ttc = sent_request(svc)["textToColumns"]
    assert ttc["delimiterType"] == "CUSTOM" and ttc["delimiter"] == "|"


# paste_data -------------------------------------------------------------


@pytest.mark.asyncio
async def test_paste_data_delimited():
    svc, _ = await run(
        operation="paste_data", range_name="Data!B3", data="a,b\nc,d",
        paste_type="values",
    )
    assert sent_request(svc) == {
        "pasteData": {
            "coordinate": {"sheetId": 42, "rowIndex": 2, "columnIndex": 1},
            "data": "a,b\nc,d",
            "type": "PASTE_VALUES",
            "delimiter": ",",
        }
    }


@pytest.mark.asyncio
async def test_paste_data_html():
    svc, _ = await run(
        operation="paste_data", range_name="A1", data="<table><tr><td>x</td></tr></table>",
        html=True,
    )
    pd = sent_request(svc)["pasteData"]
    assert pd["html"] is True and "delimiter" not in pd


@pytest.mark.asyncio
async def test_paste_data_errors():
    with pytest.raises(UserInputError, match="data"):
        await run(operation="paste_data", range_name="A1")
    with pytest.raises(UserInputError, match="delimiter"):
        await run(operation="paste_data", range_name="A1", data="x", delimiter="auto")


# general errors ---------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_range_name():
    with pytest.raises(UserInputError, match="range_name"):
        await run(operation="trim")


@pytest.mark.asyncio
async def test_unknown_sheet():
    with pytest.raises(UserInputError, match="not found"):
        await run(operation="shuffle", range_name="Nope!A1:B2")


@pytest.mark.asyncio
async def test_bad_paste_type_and_operation():
    with pytest.raises(UserInputError, match="paste_type"):
        await run(operation="copy", range_name="A1", destination="B1", paste_type="bogus")
    with pytest.raises(UserInputError, match="Unknown operation"):
        await run(operation="explode", range_name="A1")
