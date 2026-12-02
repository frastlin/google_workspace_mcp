"""Tests for gsheets.a1_resolver."""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gsheets.a1_resolver import (
    SheetIndex,
    a1_to_dimension_range,
    a1_to_grid_coordinate,
    a1_to_grid_range,
    grid_range_shape,
    load_sheet_index,
)

SHEETS = [
    {"properties": {"sheetId": 0, "title": "Sheet1", "gridProperties": {"rowCount": 1000, "columnCount": 26}}},
    {"properties": {"sheetId": 42, "title": "My Tab", "gridProperties": {"rowCount": 50, "columnCount": 5}}},
    {"properties": {"sheetId": 7, "title": "Bob's", "gridProperties": {"rowCount": 10, "columnCount": 3}}},
]
IDX = SheetIndex(sheets=SHEETS)


def test_single_cell():
    assert a1_to_grid_range("Sheet1!B2", IDX) == {
        "sheetId": 0, "startRowIndex": 1, "endRowIndex": 2,
        "startColumnIndex": 1, "endColumnIndex": 2,
    }


def test_block_default_first_sheet():
    assert a1_to_grid_range("A1:C5", IDX) == {
        "sheetId": 0, "startRowIndex": 0, "endRowIndex": 5,
        "startColumnIndex": 0, "endColumnIndex": 3,
    }


def test_full_rows_quoted_tab():
    assert a1_to_grid_range("'My Tab'!5:7", IDX) == {
        "sheetId": 42, "startRowIndex": 4, "endRowIndex": 7,
    }


def test_full_columns():
    assert a1_to_grid_range("My Tab!C:E", IDX) == {
        "sheetId": 42, "startColumnIndex": 2, "endColumnIndex": 5,
    }


def test_apostrophe_tab():
    assert a1_to_grid_range("'Bob''s'!A1", IDX)["sheetId"] == 7


def test_bare_tab_name_is_whole_sheet():
    assert a1_to_grid_range("My Tab", IDX) == {"sheetId": 42}
    assert a1_to_grid_range("'Bob''s'", IDX) == {"sheetId": 7}


def test_unknown_tab():
    with pytest.raises(UserInputError, match="not found"):
        a1_to_grid_range("Nope!A1", IDX)


def test_empty_range():
    with pytest.raises(UserInputError):
        a1_to_grid_range("  ", IDX)


def test_dimension_rows_and_columns():
    assert a1_to_dimension_range("Sheet1!5:7", IDX) == {
        "sheetId": 0, "dimension": "ROWS", "startIndex": 4, "endIndex": 7,
    }
    assert a1_to_dimension_range("'My Tab'!C:E", IDX) == {
        "sheetId": 42, "dimension": "COLUMNS", "startIndex": 2, "endIndex": 5,
    }


def test_dimension_rejects_cells():
    with pytest.raises(UserInputError, match="whole rows"):
        a1_to_dimension_range("A1:B2", IDX)


def test_grid_coordinate():
    assert a1_to_grid_coordinate("My Tab!C4:D9", IDX) == {
        "sheetId": 42, "rowIndex": 3, "columnIndex": 2,
    }


def test_shape():
    assert grid_range_shape({"sheetId": 0, "startRowIndex": 1, "endRowIndex": 2}) == "rows"
    assert grid_range_shape({"sheetId": 0, "startColumnIndex": 1, "endColumnIndex": 2}) == "columns"
    assert grid_range_shape({"sheetId": 0}) == "sheet"
    assert grid_range_shape(a1_to_grid_range("A1", IDX)) == "cells"


def test_index_lookups():
    assert IDX.sheet_id(None) == 0
    assert IDX.sheet_id("My Tab") == 42
    assert IDX.title(7) == "Bob's"
    assert IDX.grid_size(42) == (50, 5)


@pytest.mark.asyncio
async def test_load_sheet_index():
    service = Mock()
    service.spreadsheets().get().execute = Mock(return_value={"sheets": SHEETS})
    idx = await load_sheet_index(service, "abc")
    assert idx.sheet_id("Bob's") == 7
