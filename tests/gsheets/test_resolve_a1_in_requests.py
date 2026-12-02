"""Tests for gsheets.a1_resolver.resolve_a1_in_requests."""

import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gsheets.a1_resolver import (
    SheetIndex,
    requests_need_sheet_index,
    resolve_a1_in_requests,
)


@pytest.fixture
def index():
    return SheetIndex(
        sheets=[
            {"properties": {"sheetId": 0, "title": "Sheet1"}},
            {"properties": {"sheetId": 77, "title": "Data"}},
            {"properties": {"sheetId": 88, "title": "My Tab"}},
        ]
    )


def test_nested_grid_ranges(index):
    reqs = [
        {"repeatCell": {"range": "Data!A1:B2", "cell": {}, "fields": "*"}},
        {
            "addConditionalFormatRule": {
                "rule": {"ranges": ["Data!A1:A5", "'My Tab'!C:C"], "booleanRule": {}}
            }
        },
        {"addProtectedRange": {"protectedRange": {"range": "Data!A1:D9", "unprotectedRanges": ["Data!B2"]}}},
    ]
    out = resolve_a1_in_requests(reqs, index)
    assert out[0]["repeatCell"]["range"] == {
        "sheetId": 77, "startRowIndex": 0, "endRowIndex": 2,
        "startColumnIndex": 0, "endColumnIndex": 2,
    }
    ranges = out[1]["addConditionalFormatRule"]["rule"]["ranges"]
    assert ranges[0]["sheetId"] == 77 and ranges[0]["endRowIndex"] == 5
    assert ranges[1] == {"sheetId": 88, "startColumnIndex": 2, "endColumnIndex": 3}
    pr = out[2]["addProtectedRange"]["protectedRange"]
    assert pr["unprotectedRanges"][0]["startRowIndex"] == 1
    assert out[0]["repeatCell"]["fields"] == "*"


def test_chart_sources_and_anchor(index):
    reqs = [{
        "addChart": {"chart": {
            "spec": {"basicChart": {
                "chartType": "COLUMN",
                "domains": [{"domain": {"sourceRange": {"sources": ["Data!A1:A5"]}}}],
                "series": [{"series": {"sourceRange": {"sources": ["Data!B1:B5"]}}}],
            }},
            "position": {"overlayPosition": {"anchorCell": "Sheet1!E2"}},
        }}
    }]
    out = resolve_a1_in_requests(reqs, index)
    chart = out[0]["addChart"]["chart"]
    dom = chart["spec"]["basicChart"]["domains"][0]["domain"]["sourceRange"]["sources"][0]
    ser = chart["spec"]["basicChart"]["series"][0]["series"]["sourceRange"]["sources"][0]
    assert dom["startColumnIndex"] == 0 and dom["sheetId"] == 77
    assert ser["startColumnIndex"] == 1
    assert chart["position"]["overlayPosition"]["anchorCell"] == {
        "sheetId": 0, "rowIndex": 1, "columnIndex": 4,
    }
    assert chart["spec"]["basicChart"]["chartType"] == "COLUMN"


def test_coordinates_and_context_overrides(index):
    reqs = [
        {"updateCells": {"start": "Data!C3", "rows": [], "fields": "*"}},
        {"pasteData": {"coordinate": "Data!B2", "data": "a,b", "delimiter": ","}},
        {"cutPaste": {"source": "Data!A1:A3", "destination": "Data!D1"}},
        {"copyPaste": {"source": "Data!A1:A3", "destination": "Data!D1:D3"}},
        {"insertDimension": {"range": "Data!5:7"}},
        {"moveDimension": {"source": "Data!C:D", "destinationIndex": 0}},
        {"updatePivot": {"pivotTable": {"source": "Data!A1:C9"}}},
    ]
    out = resolve_a1_in_requests(reqs, index)
    assert out[0]["updateCells"]["start"] == {"sheetId": 77, "rowIndex": 2, "columnIndex": 2}
    assert out[1]["pasteData"]["coordinate"] == {"sheetId": 77, "rowIndex": 1, "columnIndex": 1}
    assert out[2]["cutPaste"]["destination"] == {"sheetId": 77, "rowIndex": 0, "columnIndex": 3}
    assert out[3]["copyPaste"]["destination"]["endRowIndex"] == 3
    assert out[4]["insertDimension"]["range"] == {
        "sheetId": 77, "dimension": "ROWS", "startIndex": 4, "endIndex": 7,
    }
    assert out[5]["moveDimension"]["source"]["dimension"] == "COLUMNS"
    assert out[6]["updatePivot"]["pivotTable"]["source"]["endRowIndex"] == 9


def test_sheet_shorthand_and_string_sheet_id(index):
    reqs = [
        {"deleteSheet": {"sheetId": "Data"}},
        {"updateSheetProperties": {"properties": {"sheetId": {"sheet": "My Tab"}, "title": "X"}, "fields": "title"}},
        {"setBasicFilter": {"filter": {"range": {"sheet": "Data"}}}},
        {"repeatCell": {"range": {"sheet": "Data", "startRowIndex": 1}, "fields": "*"}},
        {"duplicateSheet": {"sourceSheetId": "Data"}},
    ]
    out = resolve_a1_in_requests(reqs, index)
    assert out[0]["deleteSheet"]["sheetId"] == 77
    assert out[1]["updateSheetProperties"]["properties"]["sheetId"] == 88
    assert out[2]["setBasicFilter"]["filter"]["range"] == {"sheetId": 77}
    assert out[3]["repeatCell"]["range"] == {"sheetId": 77, "startRowIndex": 1}
    assert out[4]["duplicateSheet"]["sourceSheetId"] == 77


def test_unknown_tab_raises(index):
    with pytest.raises(UserInputError, match="Nope"):
        resolve_a1_in_requests([{"repeatCell": {"range": "Nope!A1"}}], index)
    with pytest.raises(UserInputError, match="Nope"):
        resolve_a1_in_requests([{"deleteSheet": {"sheetId": {"sheet": "Nope"}}}], index)


def test_numeric_ids_pass_through_unchanged(index):
    reqs = [
        {"repeatCell": {"range": {"sheetId": 77, "startRowIndex": 0, "endRowIndex": 1}, "fields": "*"}},
        {"deleteEmbeddedObject": {"objectId": 12345}},
        {"addChart": {"chart": {"spec": {"basicChart": {"series": [{"series": {"sourceRange": {"sources": [{"sheetId": 0, "startColumnIndex": 1}]}}}]}}}}},
        {"histogram": {"histogramRule": {"start": 1.5}}},
        {"refreshDataSource": {"references": {"references": [{"sheetId": "abc123"}]}}},
    ]
    original = copy.deepcopy(reqs)
    assert not requests_need_sheet_index(reqs)
    assert resolve_a1_in_requests(reqs, index) == original
    assert reqs == original


def test_need_index_detection():
    assert requests_need_sheet_index([{"repeatCell": {"range": "A1:B2"}}])
    assert requests_need_sheet_index([{"deleteSheet": {"sheetId": {"sheet": "Data"}}}])
    assert requests_need_sheet_index([{"deleteSheet": {"sheetId": "Data"}}])
    assert not requests_need_sheet_index([{"deleteSheet": {"sheetId": 5}}])
