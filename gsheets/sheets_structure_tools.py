"""
Google Sheets MCP tools: edit_sheet_structure (Phase 3).

See SHEETS_COVERAGE_PLAN.md. Tools follow the pattern in sheets_tools.py:
a thin @server.tool() wrapper around a _..._impl(service, ...) function.
"""

import asyncio
import logging
import re
from typing import Literal, Optional

from auth.service_decorator import require_google_service
from core.server import server
from core.utils import UserInputError, handle_http_errors
from gsheets.a1_resolver import (
    SheetIndex,
    a1_to_dimension_range,
    a1_to_grid_range,
    grid_range_shape,
    load_sheet_index,
)
from gsheets.sheets_helpers import (
    _column_to_index,
    _index_to_column,
    _parse_hex_color,
    _quote_sheet_title_for_a1,
    _split_sheet_and_range,
)

logger = logging.getLogger(__name__)

StructureOperation = Literal[
    "insert_rows",
    "insert_columns",
    "delete_rows",
    "delete_columns",
    "insert_cells",
    "delete_cells",
    "merge",
    "unmerge",
    "move_rows",
    "move_columns",
    "resize",
    "auto_fit",
    "hide",
    "unhide",
    "freeze",
    "group",
    "ungroup",
    "collapse",
    "expand",
    "tab_color",
    "hide_tab",
    "unhide_tab",
    "set_spreadsheet_title",
    "set_locale",
    "set_time_zone",
    "set_recalc",
]

_DIM_OPS = {
    "insert_rows": "ROWS",
    "insert_columns": "COLUMNS",
    "delete_rows": "ROWS",
    "delete_columns": "COLUMNS",
    "move_rows": "ROWS",
    "move_columns": "COLUMNS",
}
_ANY_DIM_OPS = {"resize", "auto_fit", "hide", "unhide", "group", "ungroup", "collapse", "expand"}
_TAB_OPS = {"tab_color", "hide_tab", "unhide_tab"}
_SPREADSHEET_PROPS = {
    "set_spreadsheet_title": "title",
    "set_locale": "locale",
    "set_time_zone": "timeZone",
    "set_recalc": "autoRecalc",
}
_RECALC_VALUES = ("ON_CHANGE", "MINUTE", "HOUR")
_MERGE_TYPES = {"all": "MERGE_ALL", "rows": "MERGE_ROWS", "columns": "MERGE_COLUMNS"}
_SHIFT = {"rows": "ROWS", "columns": "COLUMNS"}


# ---------------------------------------------------------------------------
# A1 helpers
# ---------------------------------------------------------------------------


def _qualify(range_name: Optional[str], sheet_name: Optional[str]) -> Optional[str]:
    """Prefix a bare range ("5:7") with sheet_name when both are given."""
    if range_name and sheet_name and "!" not in range_name:
        return f"{_quote_sheet_title_for_a1(sheet_name)}!{range_name}"
    return range_name


def _sheet_prefix(sheet_id: int, index: SheetIndex) -> str:
    return f"{_quote_sheet_title_for_a1(index.title(sheet_id))}!"


def _dim_label(dim: dict, index: SheetIndex) -> str:
    """'Data!5:7' or 'Data!C:E' for a DimensionRange."""
    start, end = dim["startIndex"], dim["endIndex"]
    if dim["dimension"] == "ROWS":
        part = f"{start + 1}:{end}"
    else:
        part = f"{_index_to_column(start)}:{_index_to_column(end - 1)}"
    return _sheet_prefix(dim["sheetId"], index) + part


def _grid_label(grid: dict, index: SheetIndex) -> str:
    """A1 label for a GridRange that has both row and column bounds."""
    shape = grid_range_shape(grid)
    prefix = _sheet_prefix(grid["sheetId"], index)
    if shape == "sheet":
        return prefix.rstrip("!")
    sr = grid.get("startRowIndex", 0)
    sc = grid.get("startColumnIndex", 0)
    if shape == "rows":
        return f"{prefix}{sr + 1}:{grid['endRowIndex']}"
    if shape == "columns":
        return f"{prefix}{_index_to_column(sc)}:{_index_to_column(grid['endColumnIndex'] - 1)}"
    start = f"{_index_to_column(sc)}{sr + 1}"
    end = f"{_index_to_column(grid['endColumnIndex'] - 1)}{grid['endRowIndex']}"
    return prefix + (start if start == end else f"{start}:{end}")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _dim_count_label(dim: dict) -> str:
    n = dim["endIndex"] - dim["startIndex"]
    return _plural(n, "row" if dim["dimension"] == "ROWS" else "column")


def _require(value, name: str, operation: str, example: str):
    if value is None or value == "":
        raise UserInputError(f"{operation} needs {name}, e.g. {example}.")
    return value


def _dimension_range(
    range_name: Optional[str], index: SheetIndex, operation: str, want: Optional[str]
) -> dict:
    example = "range_name='Sheet1!5:7'" if want != "COLUMNS" else "range_name='Sheet1!C:E'"
    _require(range_name, "range_name", operation, example)
    dim = a1_to_dimension_range(range_name, index)
    if want and dim["dimension"] != want:
        kind = "whole rows like 'Sheet1!5:7'" if want == "ROWS" else "whole columns like 'Sheet1!C:E'"
        raise UserInputError(f"{operation} needs {kind}; got '{range_name}'.")
    return dim


def _cell_range(range_name: Optional[str], index: SheetIndex, operation: str) -> dict:
    _require(range_name, "range_name", operation, "range_name='Sheet1!B2:D4'")
    grid = a1_to_grid_range(range_name, index)
    if grid_range_shape(grid) != "cells":
        raise UserInputError(
            f"{operation} needs a cell range like 'Sheet1!B2:D4'; got '{range_name}'. "
            "Use insert_rows/delete_rows or insert_columns/delete_columns for whole rows or columns."
        )
    return grid


def _destination_index(destination: Optional[str], dimension: str, operation: str) -> int:
    example = "destination='10'" if dimension == "ROWS" else "destination='F'"
    raw = str(_require(destination, "destination", operation, example)).strip()
    if "!" in raw:
        raw = raw.split("!", 1)[1]
    if dimension == "ROWS":
        if not raw.isdigit() or int(raw) < 1:
            raise UserInputError(f"{operation} destination must be a row number like '10'; got '{destination}'.")
        return int(raw) - 1
    if not re.fullmatch(r"[A-Za-z]+", raw):
        raise UserInputError(f"{operation} destination must be a column letter like 'F'; got '{destination}'.")
    return _column_to_index(raw)


def _tab_sheet_id(
    sheet_name: Optional[str], range_name: Optional[str], index: SheetIndex, operation: str
) -> int:
    if sheet_name:
        return index.sheet_id(sheet_name)
    if range_name:
        parsed_sheet, part = _split_sheet_and_range(range_name.strip())
        if parsed_sheet is not None:
            return index.sheet_id(parsed_sheet)
        return a1_to_grid_range(range_name, index)["sheetId"]
    raise UserInputError(f"{operation} needs sheet_name, e.g. sheet_name='Sheet1'.")


async def _find_dimension_group(service, spreadsheet_id: str, dim: dict, index: SheetIndex) -> dict:
    """Return the existing row/column group whose range matches dim exactly."""
    resp = await asyncio.to_thread(
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            fields="sheets(properties(sheetId),rowGroups,columnGroups)",
        )
        .execute
    )
    key = "rowGroups" if dim["dimension"] == "ROWS" else "columnGroups"
    groups: list[dict] = []
    for sheet in resp.get("sheets", []):
        if sheet.get("properties", {}).get("sheetId") == dim["sheetId"]:
            groups = sheet.get(key, [])
            break
    matches = [
        g
        for g in groups
        if g.get("range", {}).get("startIndex", 0) == dim["startIndex"]
        and g.get("range", {}).get("endIndex") == dim["endIndex"]
    ]
    if not matches:
        existing = ", ".join(
            _dim_label({**g["range"], "sheetId": dim["sheetId"], "startIndex": g["range"].get("startIndex", 0)}, index)
            for g in groups
        ) or "none"
        raise UserInputError(
            f"No group matches {_dim_label(dim, index)}. Existing groups: {existing}. "
            "Use the exact range of a group, or run 'group' first."
        )
    return max(matches, key=lambda g: g.get("depth", 0))


# ---------------------------------------------------------------------------
# Implementation
# ---------------------------------------------------------------------------


async def _edit_sheet_structure_impl(
    service,
    spreadsheet_id: str,
    operation: str,
    range_name: Optional[str] = None,
    sheet_name: Optional[str] = None,
    count: Optional[int] = None,
    size: Optional[int] = None,
    destination: Optional[str] = None,
    inherit_from_before: bool = True,
    shift: Optional[str] = None,
    merge_type: str = "all",
    value: Optional[str] = None,
) -> str:
    op = operation

    # Spreadsheet-wide properties need no sheet lookup.
    if op in _SPREADSHEET_PROPS:
        field = _SPREADSHEET_PROPS[op]
        examples = {
            "title": "value='Budget 2027'",
            "locale": "value='en_US'",
            "timeZone": "value='America/Los_Angeles'",
            "autoRecalc": "value='ON_CHANGE'",
        }
        val = str(_require(value, "value", op, examples[field])).strip()
        if field == "autoRecalc":
            val = val.upper()
            if val not in _RECALC_VALUES:
                raise UserInputError(f"set_recalc value must be one of {', '.join(_RECALC_VALUES)}; got '{value}'.")
        request = {"updateSpreadsheetProperties": {"properties": {field: val}, "fields": field}}
        await _send(service, spreadsheet_id, request)
        return f"Set spreadsheet {field} to '{val}' in {spreadsheet_id}."

    if op not in _DIM_OPS and op not in _ANY_DIM_OPS and op not in _TAB_OPS and op not in (
        "insert_cells", "delete_cells", "merge", "unmerge", "freeze"
    ):
        raise UserInputError(f"Unknown operation '{operation}'.")

    range_name = _qualify(range_name, sheet_name)
    index = await load_sheet_index(service, spreadsheet_id)

    if op in ("insert_rows", "insert_columns"):
        want = _DIM_OPS[op]
        noun = "row" if want == "ROWS" else "column"
        if range_name:
            dim = _dimension_range(range_name, index, op, want)
            if count is not None:
                if count < 1:
                    raise UserInputError(f"{op} count must be 1 or more.")
                dim["endIndex"] = dim["startIndex"] + count
            inherit = inherit_from_before and dim["startIndex"] > 0
            request = {"insertDimension": {"range": dim, "inheritFromBefore": inherit}}
            await _send(service, spreadsheet_id, request)
            return f"Inserted {_dim_count_label(dim)} at {_dim_label(dim, index)}."
        if count is None:
            raise UserInputError(
                f"{op} needs range_name (e.g. 'Sheet1!5:7') or count with sheet_name to add at the end."
            )
        if count < 1:
            raise UserInputError(f"{op} count must be 1 or more.")
        sheet_id = index.sheet_id(sheet_name)
        request = {"appendDimension": {"sheetId": sheet_id, "dimension": want, "length": count}}
        await _send(service, spreadsheet_id, request)
        return f"Added {_plural(count, noun)} at the end of '{index.title(sheet_id)}'."

    if op in ("delete_rows", "delete_columns"):
        dim = _dimension_range(range_name, index, op, _DIM_OPS[op])
        await _send(service, spreadsheet_id, {"deleteDimension": {"range": dim}})
        return f"Deleted {_dim_count_label(dim)}: {_dim_label(dim, index)}. Data in them was removed."

    if op in ("insert_cells", "delete_cells"):
        grid = _cell_range(range_name, index, op)
        shift_key = shift or "rows"
        if shift_key not in _SHIFT:
            raise UserInputError(f"shift must be 'rows' or 'columns'; got '{shift}'.")
        shift_dim = _SHIFT[shift_key]
        label = _grid_label(grid, index)
        if op == "insert_cells":
            request = {"insertRange": {"range": grid, "shiftDimension": shift_dim}}
            await _send(service, spreadsheet_id, request)
            moved = "down" if shift_dim == "ROWS" else "right"
            return f"Inserted blank cells at {label}; existing cells shifted {moved}."
        request = {"deleteRange": {"range": grid, "shiftDimension": shift_dim}}
        await _send(service, spreadsheet_id, request)
        moved = "below shifted up" if shift_dim == "ROWS" else "to the right shifted left"
        return f"Deleted cells {label} (data removed); cells {moved}."

    if op == "merge":
        grid = _cell_range(range_name, index, op)
        if (
            grid["endRowIndex"] - grid["startRowIndex"] == 1
            and grid["endColumnIndex"] - grid["startColumnIndex"] == 1
        ):
            raise UserInputError(f"merge needs at least two cells, like 'Sheet1!A1:C1'; got '{range_name}'.")
        if merge_type not in _MERGE_TYPES:
            raise UserInputError(f"merge_type must be all, rows or columns; got '{merge_type}'.")
        request = {"mergeCells": {"range": grid, "mergeType": _MERGE_TYPES[merge_type]}}
        await _send(service, spreadsheet_id, request)
        return f"Merged {_grid_label(grid, index)} ({_MERGE_TYPES[merge_type]})."

    if op == "unmerge":
        _require(range_name, "range_name", op, "range_name='Sheet1!A1:C1'")
        grid = a1_to_grid_range(range_name, index)
        await _send(service, spreadsheet_id, {"unmergeCells": {"range": grid}})
        return f"Unmerged all merged cells in {_grid_label(grid, index)}."

    if op in ("move_rows", "move_columns"):
        dim = _dimension_range(range_name, index, op, _DIM_OPS[op])
        dest = _destination_index(destination, dim["dimension"], op)
        if dim["startIndex"] <= dest <= dim["endIndex"]:
            raise UserInputError(
                f"{op} destination must be outside {_dim_label(dim, index)} (it is where the block goes before)."
            )
        request = {"moveDimension": {"source": dim, "destinationIndex": dest}}
        await _send(service, spreadsheet_id, request)
        target = str(dest + 1) if dim["dimension"] == "ROWS" else _index_to_column(dest)
        noun = "row" if dim["dimension"] == "ROWS" else "column"
        return f"Moved {_dim_label(dim, index)} to before {noun} {target}."

    if op == "freeze":
        _require(range_name, "range_name", op, "range_name='Sheet1!1:1' or 'Sheet1!A:B'")
        grid = a1_to_grid_range(range_name, index)
        shape = grid_range_shape(grid)
        if shape not in ("rows", "columns"):
            raise UserInputError(
                f"freeze needs whole rows like 'Sheet1!1:2' or whole columns like 'Sheet1!A:B'; got '{range_name}'."
            )
        dim = a1_to_dimension_range(range_name, index)
        n = dim["endIndex"] if count is None else count
        if n < 0:
            raise UserInputError("freeze count must be 0 or more.")
        field = "frozenRowCount" if shape == "rows" else "frozenColumnCount"
        request = {
            "updateSheetProperties": {
                "properties": {"sheetId": dim["sheetId"], "gridProperties": {field: n}},
                "fields": f"gridProperties.{field}",
            }
        }
        await _send(service, spreadsheet_id, request)
        noun = "row" if shape == "rows" else "column"
        title = index.title(dim["sheetId"])
        if n == 0:
            return f"Unfroze {noun}s on '{title}'."
        return f"Froze the first {_plural(n, noun)} on '{title}'."

    if op in _ANY_DIM_OPS:
        dim = _dimension_range(range_name, index, op, None)
        label = _dim_label(dim, index)
        if op == "resize":
            if size is None or size < 0:
                raise UserInputError("resize needs size in pixels, e.g. size=120.")
            request = {
                "updateDimensionProperties": {
                    "range": dim,
                    "properties": {"pixelSize": size},
                    "fields": "pixelSize",
                }
            }
            await _send(service, spreadsheet_id, request)
            return f"Resized {label} to {size} px."
        if op == "auto_fit":
            await _send(service, spreadsheet_id, {"autoResizeDimensions": {"dimensions": dim}})
            return f"Auto-fit {label} to its contents."
        if op in ("hide", "unhide"):
            hidden = op == "hide"
            request = {
                "updateDimensionProperties": {
                    "range": dim,
                    "properties": {"hiddenByUser": hidden},
                    "fields": "hiddenByUser",
                }
            }
            await _send(service, spreadsheet_id, request)
            return f"{'Hid' if hidden else 'Unhid'} {label}."
        if op == "group":
            await _send(service, spreadsheet_id, {"addDimensionGroup": {"range": dim}})
            return f"Grouped {label}."
        if op == "ungroup":
            await _send(service, spreadsheet_id, {"deleteDimensionGroup": {"range": dim}})
            return f"Removed one group level from {label}."
        # collapse / expand
        group = await _find_dimension_group(service, spreadsheet_id, dim, index)
        collapsed = op == "collapse"
        request = {
            "updateDimensionGroup": {
                "dimensionGroup": {
                    "range": dim,
                    "depth": group.get("depth", 1),
                    "collapsed": collapsed,
                },
                "fields": "collapsed",
            }
        }
        await _send(service, spreadsheet_id, request)
        return f"{'Collapsed' if collapsed else 'Expanded'} group {label}."

    # Tab operations
    sheet_id = _tab_sheet_id(sheet_name, range_name, index, op)
    title = index.title(sheet_id)
    if op == "tab_color":
        color = _parse_hex_color(_require(value, "value", op, "value='#FF0000'"))
        request = {
            "updateSheetProperties": {
                "properties": {"sheetId": sheet_id, "tabColorStyle": {"rgbColor": color}},
                "fields": "tabColorStyle",
            }
        }
        await _send(service, spreadsheet_id, request)
        return f"Set tab color of '{title}' to {value}."
    hidden = op == "hide_tab"
    request = {
        "updateSheetProperties": {
            "properties": {"sheetId": sheet_id, "hidden": hidden},
            "fields": "hidden",
        }
    }
    await _send(service, spreadsheet_id, request)
    return f"{'Hid' if hidden else 'Unhid'} tab '{title}'."


async def _send(service, spreadsheet_id: str, request: dict) -> dict:
    """One batchUpdate per tool call."""
    return await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]})
        .execute
    )


@server.tool()
@handle_http_errors("edit_sheet_structure", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def edit_sheet_structure(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    operation: StructureOperation,
    range_name: Optional[str] = None,
    sheet_name: Optional[str] = None,
    count: Optional[int] = None,
    size: Optional[int] = None,
    destination: Optional[str] = None,
    inherit_from_before: bool = True,
    shift: Optional[Literal["rows", "columns"]] = None,
    merge_type: Literal["all", "rows", "columns"] = "all",
    value: Optional[str] = None,
) -> str:
    """
    Insert or delete rows, columns or cells, merge, unmerge, move, resize, auto-fit, hide, unhide, freeze, group, collapse, expand rows/columns; set tab color, hide tabs, spreadsheet title, locale, time zone, recalc.

    range_name: whole rows ("Data!5:7" inserts 3 rows before row 5) or columns ("Data!C:E"); cells ("Data!B2:D4") for insert_cells, delete_cells, merge.
    count: with sheet_name, appends rows/columns at the end. freeze: "Data!1:2" freezes 2 rows; count=0 unfreezes.
    destination: row number or column letter to move before.
    value: hex color, title, locale, time zone, or ON_CHANGE/MINUTE/HOUR.
    """
    logger.info(
        f"[edit_sheet_structure] Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}, "
        f"Operation: {operation}, Range: {range_name}"
    )
    return await _edit_sheet_structure_impl(
        service,
        spreadsheet_id,
        operation,
        range_name=range_name,
        sheet_name=sheet_name,
        count=count,
        size=size,
        destination=destination,
        inherit_from_before=inherit_from_before,
        shift=shift,
        merge_type=merge_type,
        value=value,
    )
