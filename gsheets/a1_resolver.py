"""
A1 notation resolution shared by the newer Sheets tools.

Every new Sheets tool converts user-facing A1 strings ("Data!B2:D9",
"'My Tab'!5:7", "C:E") into Sheets API GridRange / DimensionRange /
GridCoordinate objects through this module. Nothing new should call
``_parse_a1_range`` directly.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Optional

from core.utils import UserInputError
from gsheets.sheets_helpers import _parse_a1_range, _split_sheet_and_range


@dataclass
class SheetIndex:
    """Name/ID lookup for the tabs of one spreadsheet."""

    sheets: list[dict] = field(default_factory=list)

    @property
    def first_sheet_id(self) -> int:
        if not self.sheets:
            raise UserInputError("Spreadsheet has no sheets.")
        return self.sheets[0]["properties"]["sheetId"]

    @property
    def id_to_title(self) -> dict[int, str]:
        return {
            s["properties"]["sheetId"]: s["properties"].get("title", "")
            for s in self.sheets
        }

    def sheet_id(self, title: Optional[str]) -> int:
        """Return the sheetId for a tab title (first tab when title is None)."""
        if title is None:
            return self.first_sheet_id
        for s in self.sheets:
            if s["properties"].get("title") == title:
                return s["properties"]["sheetId"]
        available = ", ".join(self.id_to_title.values()) or "none"
        raise UserInputError(
            f"Sheet '{title}' not found in spreadsheet. Available sheets: {available}."
        )

    def title(self, sheet_id: int) -> str:
        return self.id_to_title.get(sheet_id, f"Sheet {sheet_id}")

    def grid_size(self, sheet_id: int) -> tuple[int, int]:
        """(rowCount, columnCount) for a tab."""
        for s in self.sheets:
            props = s["properties"]
            if props["sheetId"] == sheet_id:
                grid = props.get("gridProperties", {})
                return grid.get("rowCount", 0), grid.get("columnCount", 0)
        raise UserInputError(f"No sheet with ID {sheet_id}.")


async def load_sheet_index(service, spreadsheet_id: str) -> SheetIndex:
    """Fetch tab names, IDs and grid sizes with one narrow spreadsheets.get."""
    response = await asyncio.to_thread(
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            fields="sheets(properties(sheetId,title,index,gridProperties))",
        )
        .execute
    )
    return SheetIndex(sheets=response.get("sheets", []))


def a1_to_grid_range(a1: str, index: SheetIndex) -> dict:
    """
    Convert an A1 string to a GridRange.

    Handles single cells ("B2"), blocks ("A1:C5"), full rows ("5:7"),
    full columns ("C:E"), a bare tab name ("Data" or "'My Tab'") meaning
    the whole tab, and quoted tab names with spaces or apostrophes.
    """
    if not isinstance(a1, str) or not a1.strip():
        raise UserInputError("Range must be a non-empty A1 string, e.g. 'Sheet1!A1:C5'.")
    a1 = a1.strip()
    sheet_name, part = _split_sheet_and_range(a1)
    if sheet_name is None and _looks_like_tab_name(a1, index):
        title = a1[1:-1].replace("''", "'") if a1.startswith("'") else a1
        return {"sheetId": index.sheet_id(title)}
    if sheet_name is not None and not part:
        return {"sheetId": index.sheet_id(sheet_name)}
    return _parse_a1_range(a1, index.sheets)


def _looks_like_tab_name(text: str, index: SheetIndex) -> bool:
    if text.startswith("'") and text.endswith("'") and len(text) > 1:
        return True
    return text in index.id_to_title.values()


def a1_to_dimension_range(a1: str, index: SheetIndex) -> dict:
    """
    Convert a rows-only ("Data!5:7") or columns-only ("Data!C:E") A1 range
    into a DimensionRange. Raises UserInputError for anything else.
    """
    grid = a1_to_grid_range(a1, index)
    has_rows = "startRowIndex" in grid or "endRowIndex" in grid
    has_cols = "startColumnIndex" in grid or "endColumnIndex" in grid
    if has_rows and not has_cols:
        return {
            "sheetId": grid["sheetId"],
            "dimension": "ROWS",
            "startIndex": grid.get("startRowIndex", 0),
            "endIndex": grid["endRowIndex"],
        }
    if has_cols and not has_rows:
        return {
            "sheetId": grid["sheetId"],
            "dimension": "COLUMNS",
            "startIndex": grid.get("startColumnIndex", 0),
            "endIndex": grid["endColumnIndex"],
        }
    raise UserInputError(
        f"'{a1}' must be whole rows (like 'Sheet1!5:7') or whole columns "
        f"(like 'Sheet1!C:E'), not a cell range."
    )


def a1_to_grid_coordinate(a1: str, index: SheetIndex) -> dict:
    """Top-left cell of an A1 range as a GridCoordinate."""
    grid = a1_to_grid_range(a1, index)
    return {
        "sheetId": grid["sheetId"],
        "rowIndex": grid.get("startRowIndex", 0),
        "columnIndex": grid.get("startColumnIndex", 0),
    }


def grid_range_shape(grid: dict) -> str:
    """Return 'rows', 'columns', 'cells', or 'sheet' for a GridRange."""
    has_rows = "startRowIndex" in grid or "endRowIndex" in grid
    has_cols = "startColumnIndex" in grid or "endColumnIndex" in grid
    if has_rows and has_cols:
        return "cells"
    if has_rows:
        return "rows"
    if has_cols:
        return "columns"
    return "sheet"


# Phase 7 appends resolve_a1_in_requests() below this line.
