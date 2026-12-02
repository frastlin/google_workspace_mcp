"""
Google Sheets MCP tools: transform_sheet_data (Phase 4).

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
    a1_to_grid_coordinate,
    a1_to_grid_range,
    load_sheet_index,
)
from gsheets.sheets_helpers import _column_to_index

logger = logging.getLogger(__name__)

TransformOperation = Literal[
    "copy",
    "cut",
    "find_replace",
    "sort",
    "shuffle",
    "trim",
    "dedupe",
    "autofill",
    "text_to_columns",
    "paste_data",
]
PasteTypeName = Literal[
    "all", "values", "formats", "formulas", "no_borders", "validation", "conditional"
]

PASTE_TYPES = {
    "all": "PASTE_NORMAL",
    "values": "PASTE_VALUES",
    "formats": "PASTE_FORMAT",
    "formulas": "PASTE_FORMULA",
    "no_borders": "PASTE_NO_BORDERS",
    "validation": "PASTE_DATA_VALIDATION",
    "conditional": "PASTE_CONDITIONAL_FORMATTING",
}

DELIMITER_TYPES = {
    ",": "COMMA",
    ";": "SEMICOLON",
    ".": "PERIOD",
    " ": "SPACE",
    "auto": "AUTODETECT",
}

_COLUMN_RE = re.compile(r"^[A-Za-z]{1,3}$")


def _column_index(letters: str, what: str) -> int:
    letters = (letters or "").strip()
    if not _COLUMN_RE.match(letters):
        raise UserInputError(
            f"{what} '{letters}' must be a column letter like 'B' or 'AA'."
        )
    return _column_to_index(letters.upper())


def _col_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def parse_sort_by(
    items: list[str],
    index_or_none: Optional[SheetIndex] = None,
    sheet_id: Optional[int] = None,
) -> list[dict]:
    """
    Turn ["B", "-C"] into Sheets API SortSpecs.

    Letters are sheet columns (absolute, not relative to the range). A leading
    "-" means descending; a leading "+" is allowed and means ascending. When a
    SheetIndex and sheet_id are given, columns past the tab's width are rejected.
    """
    if not items:
        raise UserInputError("sort_by needs at least one column, e.g. ['B', '-C'].")
    max_cols = None
    if index_or_none is not None and sheet_id is not None:
        max_cols = index_or_none.grid_size(sheet_id)[1] or None
    specs = []
    for raw in items:
        item = str(raw).strip()
        order = "ASCENDING"
        if item.startswith("-"):
            order, item = "DESCENDING", item[1:]
        elif item.startswith("+"):
            item = item[1:]
        col = _column_index(item, "sort_by column")
        if max_cols is not None and col >= max_cols:
            raise UserInputError(
                f"sort_by column '{item.upper()}' is outside the sheet "
                f"({max_cols} columns)."
            )
        specs.append({"dimensionIndex": col, "sortOrder": order})
    return specs


def _need(value, name: str, operation: str):
    if value is None or (isinstance(value, str) and not value.strip()):
        raise UserInputError(f"operation='{operation}' requires {name}.")
    return value


def _reply(response: dict, key: str) -> dict:
    replies = response.get("replies") or [{}]
    return (replies[0] or {}).get(key, {}) or {}


def _autofill_spec(src: dict, dst: dict) -> dict:
    """Build sourceAndDestination from a source block and a fill-to range."""
    if src.get("sheetId") != dst.get("sheetId"):
        raise UserInputError("autofill source and destination must be on the same tab.")
    keys = ("startRowIndex", "endRowIndex", "startColumnIndex", "endColumnIndex")
    if any(k not in src for k in keys) or any(k not in dst for k in keys):
        raise UserInputError(
            "autofill needs bounded ranges, e.g. range_name='A1:A2', destination='A3:A10'."
        )
    same_cols = (
        dst["startColumnIndex"] == src["startColumnIndex"]
        and dst["endColumnIndex"] == src["endColumnIndex"]
    )
    same_rows = (
        dst["startRowIndex"] == src["startRowIndex"]
        and dst["endRowIndex"] == src["endRowIndex"]
    )
    if same_cols and dst["endRowIndex"] > src["endRowIndex"]:
        dimension, length = "ROWS", dst["endRowIndex"] - src["endRowIndex"]
    elif same_cols and dst["startRowIndex"] < src["startRowIndex"]:
        dimension, length = "ROWS", dst["startRowIndex"] - src["startRowIndex"]
    elif same_rows and dst["endColumnIndex"] > src["endColumnIndex"]:
        dimension, length = "COLUMNS", dst["endColumnIndex"] - src["endColumnIndex"]
    elif same_rows and dst["startColumnIndex"] < src["startColumnIndex"]:
        dimension, length = "COLUMNS", dst["startColumnIndex"] - src["startColumnIndex"]
    else:
        raise UserInputError(
            "autofill destination must extend the source straight down, up, left "
            "or right, using the same columns (or rows) as the source."
        )
    return {"source": src, "dimension": dimension, "fillLength": length}


async def _transform_sheet_data_impl(
    service,
    spreadsheet_id: str,
    operation: str,
    range_name: Optional[str] = None,
    destination: Optional[str] = None,
    paste_type: str = "all",
    transpose: bool = False,
    find: Optional[str] = None,
    replace: Optional[str] = None,
    match_case: bool = False,
    whole_cell: bool = False,
    use_regex: bool = False,
    include_formulas: bool = False,
    scope: str = "range",
    sort_by: Optional[list[str]] = None,
    columns: Optional[list[str]] = None,
    delimiter: Optional[str] = None,
    data: Optional[str] = None,
    html: bool = False,
) -> str:
    if paste_type not in PASTE_TYPES:
        raise UserInputError(
            f"paste_type must be one of: {', '.join(PASTE_TYPES)}."
        )
    op = operation
    index = await load_sheet_index(service, spreadsheet_id)
    request: dict
    reply_key: Optional[str] = None

    def grid(a1: Optional[str], name: str = "range_name") -> dict:
        return a1_to_grid_range(_need(a1, name, op), index)

    if op == "copy":
        src, dst = grid(range_name), grid(destination, "destination")
        request = {
            "copyPaste": {
                "source": src,
                "destination": dst,
                "pasteType": PASTE_TYPES[paste_type],
                "pasteOrientation": "TRANSPOSE" if transpose else "NORMAL",
            }
        }
        done = (
            f"Copied {range_name} to {destination} (paste_type={paste_type}"
            f"{', transposed' if transpose else ''})."
        )
    elif op == "cut":
        src = grid(range_name)
        dst = a1_to_grid_coordinate(_need(destination, "destination", op), index)
        request = {
            "cutPaste": {
                "source": src,
                "destination": dst,
                "pasteType": PASTE_TYPES[paste_type],
            }
        }
        done = (
            f"Moved {range_name} to {destination} (paste_type={paste_type}). "
            f"The source cells {range_name} are now empty."
        )
    elif op == "find_replace":
        _need(find, "find", op)
        fr: dict = {
            "find": find,
            "replacement": replace or "",
            "matchCase": match_case,
            "matchEntireCell": whole_cell,
            "searchByRegex": use_regex,
            "includeFormulas": include_formulas,
        }
        if scope == "range":
            fr["range"] = grid(range_name)
            where = range_name
        elif scope == "sheet":
            sid = (
                a1_to_grid_range(range_name, index)["sheetId"]
                if range_name
                else index.first_sheet_id
            )
            fr["sheetId"] = sid
            where = f"sheet '{index.title(sid)}'"
        elif scope == "all":
            fr["allSheets"] = True
            where = "all sheets"
        else:
            raise UserInputError("scope must be 'range', 'sheet' or 'all'.")
        request = {"findReplace": fr}
        reply_key = "findReplace"
        done = f"Replaced '{find}' with '{replace or ''}' in {where}"
    elif op == "sort":
        src = grid(range_name)
        specs = parse_sort_by(_need(sort_by, "sort_by", op), index, src["sheetId"])
        request = {"sortRange": {"range": src, "sortSpecs": specs}}
        order = ", ".join(
            f"{_col_letter(s['dimensionIndex'])} "
            f"{'descending' if s['sortOrder'] == 'DESCENDING' else 'ascending'}"
            for s in specs
        )
        done = f"Sorted {range_name} by {order}."
    elif op == "shuffle":
        request = {"randomizeRange": {"range": grid(range_name)}}
        done = f"Shuffled the rows of {range_name}."
    elif op == "trim":
        request = {"trimWhitespace": {"range": grid(range_name)}}
        reply_key = "trimWhitespace"
        done = f"Trimmed whitespace in {range_name}"
    elif op == "dedupe":
        src = grid(range_name)
        dd: dict = {"range": src}
        if columns:
            dd["comparisonColumns"] = [
                {
                    "sheetId": src["sheetId"],
                    "dimension": "COLUMNS",
                    "startIndex": (c := _column_index(col, "columns item")),
                    "endIndex": c + 1,
                }
                for col in columns
            ]
        request = {"deleteDuplicates": dd}
        reply_key = "deleteDuplicates"
        compared = ", ".join(c.upper() for c in columns) if columns else "all columns"
        done = f"Removed duplicate rows from {range_name} (compared {compared})"
    elif op == "autofill":
        src, dst = grid(range_name), grid(destination, "destination")
        request = {"autoFill": {"sourceAndDestination": _autofill_spec(src, dst)}}
        done = f"Auto-filled {destination} from the pattern in {range_name}."
    elif op == "text_to_columns":
        src = grid(range_name)
        delim = delimiter or "auto"
        ttc: dict = {"source": src}
        if delim in DELIMITER_TYPES:
            ttc["delimiterType"] = DELIMITER_TYPES[delim]
        else:
            ttc["delimiterType"] = "CUSTOM"
            ttc["delimiter"] = delim
        request = {"textToColumns": ttc}
        done = f"Split {range_name} into columns (delimiter {delim!r})."
    elif op == "paste_data":
        coord = a1_to_grid_coordinate(_need(range_name, "range_name", op), index)
        _need(data, "data", op)
        pd: dict = {"coordinate": coord, "data": data, "type": PASTE_TYPES[paste_type]}
        if html:
            pd["html"] = True
        else:
            if delimiter == "auto":
                raise UserInputError(
                    "paste_data needs an explicit delimiter such as ',' or '\\t'."
                )
            pd["delimiter"] = delimiter or ","
        request = {"pasteData": pd}
        kind = "HTML" if html else f"text split on {pd.get('delimiter')!r}"
        done = f"Pasted {kind} at {range_name}."
    else:
        raise UserInputError(f"Unknown operation '{operation}'.")

    response = await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]})
        .execute
    )

    if reply_key == "findReplace":
        r = _reply(response, reply_key)
        return (
            f"{done}: {r.get('occurrencesChanged', 0)} occurrences in "
            f"{r.get('rowsChanged', 0)} rows on {r.get('sheetsChanged', 0)} sheets "
            f"({r.get('valuesChanged', 0)} values, {r.get('formulasChanged', 0)} formulas)."
        )
    if reply_key == "trimWhitespace":
        n = _reply(response, reply_key).get("cellsChangedCount", 0)
        return f"{done}: {n} cells changed."
    if reply_key == "deleteDuplicates":
        n = _reply(response, reply_key).get("duplicatesRemovedCount", 0)
        return f"{done}: {n} rows removed; remaining rows in the range moved up."
    return done


@server.tool()
@handle_http_errors("transform_sheet_data", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def transform_sheet_data(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    operation: TransformOperation,
    range_name: Optional[str] = None,
    destination: Optional[str] = None,
    paste_type: PasteTypeName = "all",
    transpose: bool = False,
    find: Optional[str] = None,
    replace: Optional[str] = None,
    match_case: bool = False,
    whole_cell: bool = False,
    use_regex: bool = False,
    include_formulas: bool = False,
    scope: Literal["range", "sheet", "all"] = "range",
    sort_by: Optional[list[str]] = None,
    columns: Optional[list[str]] = None,
    delimiter: Optional[str] = None,
    data: Optional[str] = None,
    html: bool = False,
) -> str:
    """
    Copy, cut and paste, find and replace, sort, shuffle, trim whitespace, remove duplicates, autofill, split text to columns, or paste delimited/HTML data in a sheet.

    range_name: A1 source or target. destination: copy/autofill range; cut top-left cell.
    paste_type "all" = values plus formatting.
    scope "sheet" = range_name's tab (else first tab).
    sort_by: column letters, "-C" = descending.
    columns: dedupe key columns (default all).
    delimiter: "," ";" "." " " "auto" or custom (paste_data default ",").
    """
    logger.info(
        f"[transform_sheet_data] {operation} Email: '{user_google_email}', "
        f"Spreadsheet: {spreadsheet_id}, Range: {range_name}"
    )
    return await _transform_sheet_data_impl(
        service,
        spreadsheet_id,
        operation,
        range_name=range_name,
        destination=destination,
        paste_type=paste_type,
        transpose=transpose,
        find=find,
        replace=replace,
        match_case=match_case,
        whole_cell=whole_cell,
        use_regex=use_regex,
        include_formulas=include_formulas,
        scope=scope,
        sort_by=sort_by,
        columns=columns,
        delimiter=delimiter,
        data=data,
        html=html,
    )
