"""
Google Sheets MCP Tools

This module provides MCP tools for interacting with Google Sheets API.
"""

import logging
import asyncio
import json
import copy
from typing import List, Optional, Union

from auth.service_decorator import require_google_service
from core.server import server
from core.utils import handle_http_errors, UserInputError
from core.comments import create_comment_tools
from gsheets.sheets_helpers import (
    _a1_range_cell_count,
    CONDITION_TYPES,
    _a1_range_for_values,
    _build_boolean_rule,
    _build_gradient_rule,
    _fetch_detailed_sheet_errors,
    _fetch_sheet_hyperlinks,
    _fetch_sheets_with_rules,
    _format_conditional_rules_section,
    _format_sheet_hyperlink_section,
    _format_sheet_error_section,
    _parse_a1_range,
    _parse_condition_values,
    _parse_gradient_points,
    _parse_hex_color,
    _select_sheet,
    _values_contain_sheets_errors,
)

# Configure module logger
logger = logging.getLogger(__name__)
MAX_HYPERLINK_FETCH_CELLS = 5000


@server.tool()
@handle_http_errors("list_spreadsheets", is_read_only=True, service_type="sheets")
@require_google_service("drive", "drive_read")
async def list_spreadsheets(
    service,
    user_google_email: str,
    max_results: int = 25,
) -> str:
    """
    Lists spreadsheets from Google Drive that the user has access to.

    Args:
        user_google_email (str): The user's Google email address. Required.
        max_results (int): Maximum number of spreadsheets to return. Defaults to 25.

    Returns:
        str: A formatted list of spreadsheet files (name, ID, modified time).
    """
    logger.info(f"[list_spreadsheets] Invoked. Email: '{user_google_email}'")

    files_response = await asyncio.to_thread(
        service.files()
        .list(
            q="mimeType='application/vnd.google-apps.spreadsheet'",
            pageSize=max_results,
            fields="files(id,name,modifiedTime,webViewLink)",
            orderBy="modifiedTime desc",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute
    )

    files = files_response.get("files", [])
    if not files:
        return f"No spreadsheets found for {user_google_email}."

    spreadsheets_list = [
        f'- "{file["name"]}" (ID: {file["id"]}) | Modified: {file.get("modifiedTime", "Unknown")} | Link: {file.get("webViewLink", "No link")}'
        for file in files
    ]

    text_output = (
        f"Successfully listed {len(files)} spreadsheets for {user_google_email}:\n"
        + "\n".join(spreadsheets_list)
    )

    logger.info(
        f"Successfully listed {len(files)} spreadsheets for {user_google_email}."
    )
    return text_output


@server.tool()
@handle_http_errors("get_spreadsheet_info", is_read_only=True, service_type="sheets")
@require_google_service("sheets", "sheets_read")
async def get_spreadsheet_info(
    service,
    user_google_email: str,
    spreadsheet_id: str,
) -> str:
    """
    Gets information about a specific spreadsheet including its sheets.

    Args:
        user_google_email (str): The user's Google email address. Required.
        spreadsheet_id (str): The ID of the spreadsheet to get info for. Required.

    Returns:
        str: Formatted spreadsheet information including title, locale, and sheets list.
    """
    logger.info(
        f"[get_spreadsheet_info] Invoked. Email: '{user_google_email}', Spreadsheet ID: {spreadsheet_id}"
    )

    spreadsheet = await asyncio.to_thread(
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            fields="spreadsheetId,properties(title,locale),sheets(properties(title,sheetId,gridProperties(rowCount,columnCount)),conditionalFormats)",
        )
        .execute
    )

    properties = spreadsheet.get("properties", {})
    title = properties.get("title", "Unknown")
    locale = properties.get("locale", "Unknown")
    sheets = spreadsheet.get("sheets", [])

    sheet_titles = {}
    for sheet in sheets:
        sheet_props = sheet.get("properties", {})
        sid = sheet_props.get("sheetId")
        if sid is not None:
            sheet_titles[sid] = sheet_props.get("title", f"Sheet {sid}")

    sheets_info = []
    for sheet in sheets:
        sheet_props = sheet.get("properties", {})
        sheet_name = sheet_props.get("title", "Unknown")
        sheet_id = sheet_props.get("sheetId", "Unknown")
        grid_props = sheet_props.get("gridProperties", {})
        rows = grid_props.get("rowCount", "Unknown")
        cols = grid_props.get("columnCount", "Unknown")
        rules = sheet.get("conditionalFormats", []) or []

        sheets_info.append(
            f'  - "{sheet_name}" (ID: {sheet_id}) | Size: {rows}x{cols} | Conditional formats: {len(rules)}'
        )
        if rules:
            sheets_info.append(
                _format_conditional_rules_section(
                    sheet_name, rules, sheet_titles, indent="    "
                )
            )

    sheets_section = "\n".join(sheets_info) if sheets_info else "  No sheets found"
    text_output = "\n".join(
        [
            f'Spreadsheet: "{title}" (ID: {spreadsheet_id}) | Locale: {locale}',
            f"Sheets ({len(sheets)}):",
            sheets_section,
        ]
    )

    logger.info(
        f"Successfully retrieved info for spreadsheet {spreadsheet_id} for {user_google_email}."
    )
    return text_output


# --- read_sheet_values / modify_sheet_values (Phase 2) ---
# Imported here, next to the code that uses them, to keep this phase's diff
# away from the shared import block at the top of the file.
from typing import Literal  # noqa: E402

from gsheets.a1_resolver import a1_to_grid_range, load_sheet_index  # noqa: E402

_RENDER_OPTIONS = {
    "formatted": "FORMATTED_VALUE",
    "raw": "UNFORMATTED_VALUE",
    "formula": "FORMULA",
}
_CLEAR_FIELDS = {"formats": "userEnteredFormat", "notes": "note", "all": "*"}
_CLEAR_LABELS = {
    "formats": "formatting",
    "notes": "notes",
    "all": "values, formatting, notes and validation",
}


def _parse_json_list(raw, label: str) -> list:
    """Accept a list or a JSON string holding a list (MCP clients send both)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise UserInputError(f"Invalid JSON format for {label}: {e}")
    if not isinstance(raw, list):
        raise UserInputError(
            f"Invalid {label} structure: must be a list, got {type(raw).__name__}"
        )
    return raw


def _parse_values_matrix(raw, label: str = "values") -> list:
    rows = _parse_json_list(raw, label)
    for i, row in enumerate(rows):
        if not isinstance(row, list):
            raise UserInputError(
                f"Invalid {label} structure: Row {i} must be a list, got {type(row).__name__}"
            )
    return rows


async def _format_value_range(
    service,
    spreadsheet_id: str,
    requested_range: str,
    value_range: dict,
    include_hyperlinks: bool,
    start_row: int,
    max_rows: int,
) -> str:
    """Format one ValueRange as numbered rows, plus hyperlink/error sections."""
    values = value_range.get("values", [])
    if not values:
        return f"No data found in range '{requested_range}'."

    resolved_range = value_range.get("range", requested_range)
    detailed_range = _a1_range_for_values(resolved_range, values) or resolved_range

    hyperlink_section = ""
    if include_hyperlinks:
        # Use a tight A1 range for includeGridData fetches to avoid expensive
        # open-ended requests (e.g., A:Z).
        hyperlink_range = _a1_range_for_values(resolved_range, values)
        if not hyperlink_range:
            logger.info(
                "[read_sheet_values] Skipping hyperlink fetch for range '%s': unable to determine tight bounds",
                resolved_range,
            )
        else:
            cell_count = _a1_range_cell_count(hyperlink_range) or sum(
                len(row) for row in values
            )
            if cell_count <= MAX_HYPERLINK_FETCH_CELLS:
                try:
                    hyperlinks = await _fetch_sheet_hyperlinks(
                        service, spreadsheet_id, hyperlink_range
                    )
                    hyperlink_section = _format_sheet_hyperlink_section(
                        hyperlinks=hyperlinks, range_label=hyperlink_range
                    )
                except Exception as exc:
                    logger.warning(
                        "[read_sheet_values] Failed fetching hyperlinks for range '%s': %s",
                        hyperlink_range,
                        exc,
                    )
            else:
                logger.info(
                    "[read_sheet_values] Skipping hyperlink fetch for large range '%s' (%d cells > %d limit)",
                    hyperlink_range,
                    cell_count,
                    MAX_HYPERLINK_FETCH_CELLS,
                )

    detailed_errors_section = ""
    if _values_contain_sheets_errors(values):
        try:
            errors = await _fetch_detailed_sheet_errors(
                service, spreadsheet_id, detailed_range
            )
            detailed_errors_section = _format_sheet_error_section(
                errors=errors, range_label=detailed_range
            )
        except Exception as exc:
            logger.warning(
                "[read_sheet_values] Failed fetching detailed error messages for range '%s': %s",
                detailed_range,
                exc,
            )

    total = len(values)
    width = len(values[0])
    last = min(total, start_row + max_rows - 1)
    text = f"Read {total} rows from range '{resolved_range}':\n"
    if start_row > total:
        text += f"start_row={start_row} is past the last row ({total})."
    else:
        formatted_rows = []
        for i in range(start_row, last + 1):
            row = values[i - 1]
            # Pad row with empty strings to show structure
            padded_row = row + [""] * max(0, width - len(row))
            formatted_rows.append(f"Row {i:2d}: {padded_row}")
        text += "\n".join(formatted_rows)
        if last < total:
            text += (
                f"\nRows {start_row} to {last} of {total}. "
                f"Use start_row={last + 1} for more."
            )
    return text + hyperlink_section + detailed_errors_section


async def _read_sheet_values_impl(
    service,
    spreadsheet_id: str,
    range_name: Optional[str] = None,
    ranges: Optional[List[str]] = None,
    render: str = "formatted",
    include_hyperlinks: bool = False,
    start_row: int = 1,
    max_rows: int = 50,
) -> str:
    if ranges and range_name:
        raise UserInputError("Use either 'range_name' or 'ranges', not both.")
    if render not in _RENDER_OPTIONS:
        raise UserInputError(
            f"render must be one of {', '.join(_RENDER_OPTIONS)}; got '{render}'."
        )
    if start_row < 1:
        raise UserInputError("start_row must be 1 or more.")
    if max_rows < 1:
        raise UserInputError("max_rows must be 1 or more.")
    render_option = _RENDER_OPTIONS[render]

    if ranges:
        ranges = _parse_json_list(ranges, "ranges")
        result = await asyncio.to_thread(
            service.spreadsheets()
            .values()
            .batchGet(
                spreadsheetId=spreadsheet_id,
                ranges=ranges,
                valueRenderOption=render_option,
            )
            .execute
        )
        value_ranges = result.get("valueRanges", [])
        sections = []
        for i, requested in enumerate(ranges):
            vr = value_ranges[i] if i < len(value_ranges) else {}
            sections.append(
                await _format_value_range(
                    service,
                    spreadsheet_id,
                    requested,
                    vr,
                    include_hyperlinks,
                    start_row,
                    max_rows,
                )
            )
        return "\n\n".join(sections)

    range_name = range_name or "A1:Z1000"
    result = await asyncio.to_thread(
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=spreadsheet_id,
            range=range_name,
            valueRenderOption=render_option,
        )
        .execute
    )
    return await _format_value_range(
        service,
        spreadsheet_id,
        range_name,
        result,
        include_hyperlinks,
        start_row,
        max_rows,
    )


@server.tool()
@handle_http_errors("read_sheet_values", is_read_only=True, service_type="sheets")
@require_google_service("sheets", "sheets_read")
async def read_sheet_values(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    range_name: Optional[str] = None,
    ranges: Optional[List[str]] = None,
    render: Literal["formatted", "raw", "formula"] = "formatted",
    include_hyperlinks: bool = False,
    start_row: int = 1,
    max_rows: int = 50,
) -> str:
    """
    Read cell values from one or more ranges of a Google Sheet.

    range_name: A1 range like "Sheet1!A1:D10" (default "A1:Z1000").
    ranges: several A1 ranges read in one call; use instead of range_name.
    render: "raw" gives unformatted numbers, "formula" gives formulas.
    start_row, max_rows: which rows of each result to show (1-based).
    """
    logger.info(
        f"[read_sheet_values] Invoked. Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}, Range: {ranges or range_name}"
    )
    return await _read_sheet_values_impl(
        service,
        spreadsheet_id,
        range_name=range_name,
        ranges=ranges,
        render=render,
        include_hyperlinks=include_hyperlinks,
        start_row=start_row,
        max_rows=max_rows,
    )


async def _detailed_errors_for(
    service, spreadsheet_id: str, updated_range: str, updated_values: list
) -> str:
    """Error-detail section for values echoed back by a write, or ''."""
    if not updated_values or not _values_contain_sheets_errors(updated_values):
        return ""
    detailed_range = (
        _a1_range_for_values(updated_range, updated_values) or updated_range
    )
    try:
        errors = await _fetch_detailed_sheet_errors(
            service, spreadsheet_id, detailed_range
        )
        return _format_sheet_error_section(errors=errors, range_label=detailed_range)
    except Exception as exc:
        logger.warning(
            "[modify_sheet_values] Failed fetching detailed error messages for range '%s': %s",
            detailed_range,
            exc,
        )
        return ""


def _echoed_values(response: dict) -> list:
    return (response.get("updatedData") or {}).get("values", []) or []


async def _modify_sheet_values_impl(
    service,
    spreadsheet_id: str,
    range_name: Optional[str] = None,
    values=None,
    value_input_option: str = "USER_ENTERED",
    clear_values: bool = False,
    mode: str = "write",
    clear_what: str = "values",
    data=None,
) -> str:
    # clear_values is deprecated: kept as an alias for mode="clear" because
    # existing skills (crm, timesheet, tiller) still pass it.
    if clear_values:
        if mode == "append":
            raise UserInputError(
                "clear_values=True cannot be combined with mode='append'."
            )
        mode = "clear"
    if mode not in ("write", "append", "clear"):
        raise UserInputError(f"mode must be write, append or clear; got '{mode}'.")
    if clear_what not in ("values", "formats", "notes", "all"):
        raise UserInputError(
            f"clear_what must be values, formats, notes or all; got '{clear_what}'."
        )
    if clear_what != "values" and mode != "clear":
        raise UserInputError("clear_what only applies with mode='clear'.")

    # --- several ranges in one values.batchUpdate ---
    if data is not None:
        if range_name or values is not None:
            raise UserInputError(
                "Use either 'data' or 'range_name'/'values', not both."
            )
        if mode != "write":
            raise UserInputError("'data' only works with mode='write'.")
        items = _parse_json_list(data, "data")
        if not items:
            raise UserInputError("'data' must contain at least one range.")
        batch = []
        for i, item in enumerate(items):
            if not isinstance(item, dict) or "range" not in item or "values" not in item:
                raise UserInputError(
                    f"data[{i}] must be an object with 'range' and 'values'."
                )
            batch.append(
                {
                    "range": item["range"],
                    "values": _parse_values_matrix(
                        item["values"], f"data[{i}].values"
                    ),
                }
            )
        result = await asyncio.to_thread(
            service.spreadsheets()
            .values()
            .batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={
                    "valueInputOption": value_input_option,
                    "data": batch,
                    "includeValuesInResponse": True,
                    "responseValueRenderOption": "FORMATTED_VALUE",
                },
            )
            .execute
        )
        responses = result.get("responses", [])
        lines = [
            f"Updated {result.get('totalUpdatedCells', 0)} cells in "
            f"{len(batch)} ranges of spreadsheet {spreadsheet_id}:"
        ]
        errors = ""
        for i, item in enumerate(batch):
            resp = responses[i] if i < len(responses) else {}
            updated_range = resp.get("updatedRange", item["range"])
            lines.append(f"- {updated_range}: {resp.get('updatedCells', 0)} cells")
            errors += await _detailed_errors_for(
                service, spreadsheet_id, updated_range, _echoed_values(resp)
            )
        return "\n".join(lines) + errors

    if not range_name:
        raise UserInputError("'range_name' is required unless 'data' is given.")

    # --- clear ---
    if mode == "clear":
        if clear_what == "values":
            result = await asyncio.to_thread(
                service.spreadsheets()
                .values()
                .clear(spreadsheetId=spreadsheet_id, range=range_name)
                .execute
            )
            cleared_range = result.get("clearedRange", range_name)
            return f"Successfully cleared range '{cleared_range}' in spreadsheet {spreadsheet_id}."
        index = await load_sheet_index(service, spreadsheet_id)
        grid = a1_to_grid_range(range_name, index)
        request = {"updateCells": {"range": grid, "fields": _CLEAR_FIELDS[clear_what]}}
        await asyncio.to_thread(
            service.spreadsheets()
            .batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]})
            .execute
        )
        return (
            f"Cleared {_CLEAR_LABELS[clear_what]} in range '{range_name}' "
            f"in spreadsheet {spreadsheet_id}."
        )

    # --- write / append ---
    if values is not None:
        values = _parse_values_matrix(values)
    if not values:
        raise UserInputError(
            "Either 'values' must be provided or 'clear_values' must be True."
        )

    if mode == "append":
        result = await asyncio.to_thread(
            service.spreadsheets()
            .values()
            .append(
                spreadsheetId=spreadsheet_id,
                range=range_name,
                valueInputOption=value_input_option,
                insertDataOption="INSERT_ROWS",
                includeValuesInResponse=True,
                responseValueRenderOption="FORMATTED_VALUE",
                body={"values": values},
            )
            .execute
        )
        updates = result.get("updates", {}) or {}
        updated_range = updates.get("updatedRange", range_name)
        text = (
            f"Appended {updates.get('updatedRows', 0)} rows to '{updated_range}' "
            f"in spreadsheet {spreadsheet_id} ({updates.get('updatedCells', 0)} cells)."
        )
        return text + await _detailed_errors_for(
            service, spreadsheet_id, updated_range, _echoed_values(updates)
        )

    result = await asyncio.to_thread(
        service.spreadsheets()
        .values()
        .update(
            spreadsheetId=spreadsheet_id,
            range=range_name,
            valueInputOption=value_input_option,
            # NOTE: This increases response payload/shape by including `updatedData`, but lets
            # us detect Sheets error tokens (e.g. "#VALUE!", "#REF!") without an extra read.
            includeValuesInResponse=True,
            responseValueRenderOption="FORMATTED_VALUE",
            body={"values": values},
        )
        .execute
    )
    text = (
        f"Successfully updated range '{range_name}' in spreadsheet {spreadsheet_id}. "
        f"Updated: {result.get('updatedCells', 0)} cells, "
        f"{result.get('updatedRows', 0)} rows, {result.get('updatedColumns', 0)} columns."
    )
    return text + await _detailed_errors_for(
        service,
        spreadsheet_id,
        result.get("updatedRange", range_name),
        _echoed_values(result),
    )


@server.tool()
@handle_http_errors("modify_sheet_values", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def modify_sheet_values(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    range_name: Optional[str] = None,
    values: Optional[Union[str, List[List[str]]]] = None,
    value_input_option: Literal["USER_ENTERED", "RAW"] = "USER_ENTERED",
    mode: Literal["write", "append", "clear"] = "write",
    clear_what: Literal["values", "formats", "notes", "all"] = "values",
    data: Optional[List[dict]] = None,
    clear_values: bool = False,
) -> str:
    """
    Write, append, or clear cells in a Google Sheet.

    values: 2D list (or JSON string) of rows.
    mode: "append" adds rows after the last row with data in range_name.
    clear_what: what mode="clear" removes.
    data: [{"range": "A1:B2", "values": [[...]]}, ...] writes several ranges; use instead of range_name/values.
    """
    logger.info(
        f"[modify_sheet_values] Invoked. Mode: {'clear' if clear_values else mode}, Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}, Range: {range_name}"
    )
    return await _modify_sheet_values_impl(
        service,
        spreadsheet_id,
        range_name=range_name,
        values=values,
        value_input_option=value_input_option,
        clear_values=clear_values,
        mode=mode,
        clear_what=clear_what,
        data=data,
    )


# Internal implementation function for testing
async def _format_sheet_range_impl(
    service,
    spreadsheet_id: str,
    range_name: str,
    background_color: Optional[str] = None,
    text_color: Optional[str] = None,
    number_format_type: Optional[str] = None,
    number_format_pattern: Optional[str] = None,
    wrap_strategy: Optional[str] = None,
    horizontal_alignment: Optional[str] = None,
    vertical_alignment: Optional[str] = None,
    bold: Optional[bool] = None,
    italic: Optional[bool] = None,
    font_size: Optional[int] = None,
    font_family: Optional[str] = None,
    underline: Optional[bool] = None,
    strikethrough: Optional[bool] = None,
    clear_format: bool = False,
    borders: Optional[str] = None,
    rich_text: Optional[List[dict]] = None,
) -> dict:
    """Internal implementation for format_sheet_range.

    Applies formatting to a Google Sheets range including colors, number formats,
    text wrapping, alignment, and text styling.

    Args:
        service: Google Sheets API service client.
        spreadsheet_id: The ID of the spreadsheet.
        range_name: A1-style range (optionally with sheet name).
        background_color: Hex background color (e.g., "#FFEECC").
        text_color: Hex text color (e.g., "#000000").
        number_format_type: Sheets number format type (e.g., "DATE").
        number_format_pattern: Optional custom pattern for the number format.
        wrap_strategy: Text wrap strategy (WRAP, CLIP, OVERFLOW_CELL).
        horizontal_alignment: Horizontal alignment (LEFT, CENTER, RIGHT).
        vertical_alignment: Vertical alignment (TOP, MIDDLE, BOTTOM).
        bold: Whether to apply bold formatting.
        italic: Whether to apply italic formatting.
        font_size: Font size in points.
        font_family: Font family name (e.g., "Roboto").
        underline / strikethrough: Text decoration toggles.
        clear_format: Reset userEnteredFormat on the range first.
        borders: Compact border spec (see parse_border_spec).
        rich_text: Formatted text runs for a single cell.

    All requests go in one batchUpdate (clear_format first).

    Returns:
        Dictionary with keys: range_name, spreadsheet_id, summary.
    """
    # Local imports keep this phase's diff away from the shared import block.
    from gsheets.a1_resolver import a1_to_grid_range, load_sheet_index
    from gsheets.sheets_validation_tools import (
        build_rich_text_request,
        parse_border_spec,
    )

    # Validate at least one formatting option is provided
    has_any_format = any(
        [
            background_color,
            text_color,
            number_format_type,
            wrap_strategy,
            horizontal_alignment,
            vertical_alignment,
            bold is not None,
            italic is not None,
            font_size is not None,
            font_family,
            underline is not None,
            strikethrough is not None,
            clear_format,
            borders,
            rich_text,
        ]
    )
    if not has_any_format:
        raise UserInputError(
            "Provide at least one formatting option (background_color, text_color, "
            "number_format_type, wrap_strategy, horizontal_alignment, vertical_alignment, "
            "bold, italic, font_size, font_family, underline, strikethrough, "
            "clear_format, borders, or rich_text)."
        )
    border_fields = parse_border_spec(borders) if borders else None

    # Parse colors
    bg_color_parsed = _parse_hex_color(background_color)
    text_color_parsed = _parse_hex_color(text_color)

    # Validate and normalize number format
    number_format = None
    if number_format_type:
        allowed_number_formats = {
            "NUMBER",
            "NUMBER_WITH_GROUPING",
            "CURRENCY",
            "PERCENT",
            "SCIENTIFIC",
            "DATE",
            "TIME",
            "DATE_TIME",
            "TEXT",
        }
        normalized_type = number_format_type.upper()
        if normalized_type not in allowed_number_formats:
            raise UserInputError(
                f"number_format_type must be one of {sorted(allowed_number_formats)}."
            )
        number_format = {"type": normalized_type}
        if number_format_pattern:
            number_format["pattern"] = number_format_pattern

    # Validate and normalize wrap_strategy
    wrap_strategy_normalized = None
    if wrap_strategy:
        allowed_wrap_strategies = {"WRAP", "CLIP", "OVERFLOW_CELL"}
        wrap_strategy_normalized = wrap_strategy.upper()
        if wrap_strategy_normalized not in allowed_wrap_strategies:
            raise UserInputError(
                f"wrap_strategy must be one of {sorted(allowed_wrap_strategies)}."
            )

    # Validate and normalize horizontal_alignment
    h_align_normalized = None
    if horizontal_alignment:
        allowed_h_alignments = {"LEFT", "CENTER", "RIGHT"}
        h_align_normalized = horizontal_alignment.upper()
        if h_align_normalized not in allowed_h_alignments:
            raise UserInputError(
                f"horizontal_alignment must be one of {sorted(allowed_h_alignments)}."
            )

    # Validate and normalize vertical_alignment
    v_align_normalized = None
    if vertical_alignment:
        allowed_v_alignments = {"TOP", "MIDDLE", "BOTTOM"}
        v_align_normalized = vertical_alignment.upper()
        if v_align_normalized not in allowed_v_alignments:
            raise UserInputError(
                f"vertical_alignment must be one of {sorted(allowed_v_alignments)}."
            )

    # Get sheet metadata for range parsing
    sheet_index = await load_sheet_index(service, spreadsheet_id)
    grid_range = a1_to_grid_range(range_name, sheet_index)
    rich_text_request = (
        build_rich_text_request(rich_text, grid_range) if rich_text else None
    )

    # Build userEnteredFormat and fields list
    user_entered_format = {}
    fields = []

    # Background color
    if bg_color_parsed:
        user_entered_format["backgroundColor"] = bg_color_parsed
        fields.append("userEnteredFormat.backgroundColor")

    # Text format (color, bold, italic, fontSize)
    text_format = {}
    text_format_fields = []

    if text_color_parsed:
        text_format["foregroundColor"] = text_color_parsed
        text_format_fields.append("userEnteredFormat.textFormat.foregroundColor")

    if bold is not None:
        text_format["bold"] = bold
        text_format_fields.append("userEnteredFormat.textFormat.bold")

    if italic is not None:
        text_format["italic"] = italic
        text_format_fields.append("userEnteredFormat.textFormat.italic")

    if font_size is not None:
        text_format["fontSize"] = font_size
        text_format_fields.append("userEnteredFormat.textFormat.fontSize")

    if font_family:
        text_format["fontFamily"] = font_family
        text_format_fields.append("userEnteredFormat.textFormat.fontFamily")

    if underline is not None:
        text_format["underline"] = underline
        text_format_fields.append("userEnteredFormat.textFormat.underline")

    if strikethrough is not None:
        text_format["strikethrough"] = strikethrough
        text_format_fields.append("userEnteredFormat.textFormat.strikethrough")

    if text_format:
        user_entered_format["textFormat"] = text_format
        fields.extend(text_format_fields)

    # Number format
    if number_format:
        user_entered_format["numberFormat"] = number_format
        fields.append("userEnteredFormat.numberFormat")

    # Wrap strategy
    if wrap_strategy_normalized:
        user_entered_format["wrapStrategy"] = wrap_strategy_normalized
        fields.append("userEnteredFormat.wrapStrategy")

    # Horizontal alignment
    if h_align_normalized:
        user_entered_format["horizontalAlignment"] = h_align_normalized
        fields.append("userEnteredFormat.horizontalAlignment")

    # Vertical alignment
    if v_align_normalized:
        user_entered_format["verticalAlignment"] = v_align_normalized
        fields.append("userEnteredFormat.verticalAlignment")

    # Build requests: clear first, then cell format, rich text, borders.
    requests = []
    if clear_format:
        requests.append(
            {"repeatCell": {"range": grid_range, "cell": {}, "fields": "userEnteredFormat"}}
        )
    if user_entered_format:
        requests.append(
            {
                "repeatCell": {
                    "range": grid_range,
                    "cell": {"userEnteredFormat": user_entered_format},
                    "fields": ",".join(fields),
                }
            }
        )
    if rich_text_request:
        requests.append(rich_text_request)
    if border_fields:
        requests.append({"updateBorders": {"range": grid_range, **border_fields}})

    if not requests:
        raise UserInputError(
            "No formatting applied. Verify provided formatting options."
        )

    request_body = {"requests": requests}

    await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body=request_body)
        .execute
    )

    # Build confirmation message
    applied_parts = []
    if clear_format:
        applied_parts.append("cleared existing formatting")
    if bg_color_parsed:
        applied_parts.append(f"background {background_color}")
    if text_color_parsed:
        applied_parts.append(f"text color {text_color}")
    if number_format:
        nf_desc = number_format["type"]
        if number_format_pattern:
            nf_desc += f" (pattern: {number_format_pattern})"
        applied_parts.append(f"number format {nf_desc}")
    if wrap_strategy_normalized:
        applied_parts.append(f"wrap {wrap_strategy_normalized}")
    if h_align_normalized:
        applied_parts.append(f"horizontal align {h_align_normalized}")
    if v_align_normalized:
        applied_parts.append(f"vertical align {v_align_normalized}")
    if bold is not None:
        applied_parts.append("bold" if bold else "not bold")
    if italic is not None:
        applied_parts.append("italic" if italic else "not italic")
    if font_size is not None:
        applied_parts.append(f"font size {font_size}")
    if font_family:
        applied_parts.append(f"font {font_family}")
    if underline is not None:
        applied_parts.append("underline" if underline else "no underline")
    if strikethrough is not None:
        applied_parts.append("strikethrough" if strikethrough else "no strikethrough")
    if rich_text_request:
        run_count = len(
            rich_text_request["updateCells"]["rows"][0]["values"][0]["textFormatRuns"]
        )
        applied_parts.append(f"rich text ({run_count} runs)")
    if border_fields:
        applied_parts.append(f"borders {borders}")

    summary = ", ".join(applied_parts)

    # Return structured data for the wrapper to format
    return {
        "range_name": range_name,
        "spreadsheet_id": spreadsheet_id,
        "summary": summary,
    }


@server.tool()
@handle_http_errors("format_sheet_range", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def format_sheet_range(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    range_name: str,
    background_color: Optional[str] = None,
    text_color: Optional[str] = None,
    number_format_type: Optional[str] = None,
    number_format_pattern: Optional[str] = None,
    wrap_strategy: Optional[str] = None,
    horizontal_alignment: Optional[str] = None,
    vertical_alignment: Optional[str] = None,
    bold: Optional[bool] = None,
    italic: Optional[bool] = None,
    font_size: Optional[int] = None,
    font_family: Optional[str] = None,
    underline: Optional[bool] = None,
    strikethrough: Optional[bool] = None,
    clear_format: bool = False,
    borders: Optional[str] = None,
    rich_text: Optional[List[dict]] = None,
) -> str:
    """
    Format a range: colors, number format, wrap, alignment, font, bold/italic/underline/strikethrough, borders, rich text, or clear formatting.

    Colors are #RRGGBB. number_format_type: NUMBER, CURRENCY, PERCENT, DATE, TIME, DATE_TIME, TEXT, SCIENTIFIC, NUMBER_WITH_GROUPING. wrap_strategy: WRAP, CLIP, OVERFLOW_CELL. horizontal_alignment: LEFT, CENTER, RIGHT. vertical_alignment: TOP, MIDDLE, BOTTOM.
    clear_format: reset existing formatting first.
    borders: comma-separated side:style[:#hex]. Sides top, bottom, left, right, inner_horizontal, inner_vertical, outer, inner, all, none. Styles solid, solid_medium, solid_thick, dashed, dotted, double, none. E.g. "outer:solid_medium,inner:dotted:#999999".
    rich_text: single cell only; runs like [{"text": "Hi ", "bold": true}, {"text": "docs", "link": "https://...", "color": "#1155CC"}]; also italic, underline, strikethrough, font_family, font_size.
    """
    logger.info(
        "[format_sheet_range] Invoked. Email: '%s', Spreadsheet: %s, Range: %s",
        user_google_email,
        spreadsheet_id,
        range_name,
    )

    result = await _format_sheet_range_impl(
        service=service,
        spreadsheet_id=spreadsheet_id,
        range_name=range_name,
        background_color=background_color,
        text_color=text_color,
        number_format_type=number_format_type,
        number_format_pattern=number_format_pattern,
        wrap_strategy=wrap_strategy,
        horizontal_alignment=horizontal_alignment,
        vertical_alignment=vertical_alignment,
        bold=bold,
        italic=italic,
        font_size=font_size,
        font_family=font_family,
        underline=underline,
        strikethrough=strikethrough,
        clear_format=clear_format,
        borders=borders,
        rich_text=rich_text,
    )

    # Build confirmation message with user email
    return (
        f"Applied formatting to range '{result['range_name']}' in spreadsheet "
        f"{result['spreadsheet_id']} for {user_google_email}: {result['summary']}."
    )


@server.tool()
@handle_http_errors("add_conditional_formatting", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def add_conditional_formatting(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    range_name: str,
    condition_type: str,
    condition_values: Optional[Union[str, List[Union[str, int, float]]]] = None,
    background_color: Optional[str] = None,
    text_color: Optional[str] = None,
    rule_index: Optional[int] = None,
    gradient_points: Optional[Union[str, List[dict]]] = None,
) -> str:
    """
    Adds a conditional formatting rule to a range.

    Args:
        user_google_email (str): The user's Google email address. Required.
        spreadsheet_id (str): The ID of the spreadsheet. Required.
        range_name (str): A1-style range (optionally with sheet name). Required.
        condition_type (str): Sheets condition type (e.g., NUMBER_GREATER, TEXT_CONTAINS, DATE_BEFORE, CUSTOM_FORMULA).
        condition_values (Optional[Union[str, List[Union[str, int, float]]]]): Values for the condition; accepts a list or a JSON string representing a list. Depends on condition_type.
        background_color (Optional[str]): Hex background color to apply when condition matches.
        text_color (Optional[str]): Hex text color to apply when condition matches.
        rule_index (Optional[int]): Optional position to insert the rule (0-based) within the sheet's rules.
        gradient_points (Optional[Union[str, List[dict]]]): List (or JSON list) of gradient points for a color scale. If provided, a gradient rule is created and boolean parameters are ignored.

    Returns:
        str: Confirmation of the added rule.
    """
    logger.info(
        "[add_conditional_formatting] Invoked. Email: '%s', Spreadsheet: %s, Range: %s, Type: %s, Values: %s",
        user_google_email,
        spreadsheet_id,
        range_name,
        condition_type,
        condition_values,
    )

    if rule_index is not None and (not isinstance(rule_index, int) or rule_index < 0):
        raise UserInputError("rule_index must be a non-negative integer when provided.")

    condition_values_list = _parse_condition_values(condition_values)
    gradient_points_list = _parse_gradient_points(gradient_points)

    sheets, sheet_titles = await _fetch_sheets_with_rules(service, spreadsheet_id)
    grid_range = _parse_a1_range(range_name, sheets)

    target_sheet = None
    for sheet in sheets:
        if sheet.get("properties", {}).get("sheetId") == grid_range.get("sheetId"):
            target_sheet = sheet
            break
    if target_sheet is None:
        raise UserInputError(
            "Target sheet not found while adding conditional formatting."
        )

    current_rules = target_sheet.get("conditionalFormats", []) or []

    insert_at = rule_index if rule_index is not None else len(current_rules)
    if insert_at > len(current_rules):
        raise UserInputError(
            f"rule_index {insert_at} is out of range for sheet '{target_sheet.get('properties', {}).get('title', 'Unknown')}' "
            f"(current count: {len(current_rules)})."
        )

    if gradient_points_list:
        new_rule = _build_gradient_rule([grid_range], gradient_points_list)
        rule_desc = "gradient"
        values_desc = ""
        applied_parts = [f"gradient points {len(gradient_points_list)}"]
    else:
        rule, cond_type_normalized = _build_boolean_rule(
            [grid_range],
            condition_type,
            condition_values_list,
            background_color,
            text_color,
        )
        new_rule = rule
        rule_desc = cond_type_normalized
        values_desc = ""
        if condition_values_list:
            values_desc = f" with values {condition_values_list}"
        applied_parts = []
        if background_color:
            applied_parts.append(f"background {background_color}")
        if text_color:
            applied_parts.append(f"text {text_color}")

    new_rules_state = copy.deepcopy(current_rules)
    new_rules_state.insert(insert_at, new_rule)

    add_rule_request = {"rule": new_rule}
    if rule_index is not None:
        add_rule_request["index"] = rule_index

    request_body = {"requests": [{"addConditionalFormatRule": add_rule_request}]}

    await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body=request_body)
        .execute
    )

    format_desc = ", ".join(applied_parts) if applied_parts else "format applied"

    sheet_title = target_sheet.get("properties", {}).get("title", "Unknown")
    state_text = _format_conditional_rules_section(
        sheet_title, new_rules_state, sheet_titles, indent=""
    )

    return "\n".join(
        [
            f"Added conditional format on '{range_name}' in spreadsheet {spreadsheet_id} "
            f"for {user_google_email}: {rule_desc}{values_desc}; format: {format_desc}.",
            state_text,
        ]
    )


@server.tool()
@handle_http_errors("update_conditional_formatting", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def update_conditional_formatting(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    rule_index: int,
    range_name: Optional[str] = None,
    condition_type: Optional[str] = None,
    condition_values: Optional[Union[str, List[Union[str, int, float]]]] = None,
    background_color: Optional[str] = None,
    text_color: Optional[str] = None,
    sheet_name: Optional[str] = None,
    gradient_points: Optional[Union[str, List[dict]]] = None,
) -> str:
    """
    Updates an existing conditional formatting rule by index on a sheet.

    Args:
        user_google_email (str): The user's Google email address. Required.
        spreadsheet_id (str): The ID of the spreadsheet. Required.
        range_name (Optional[str]): A1-style range to apply the updated rule (optionally with sheet name). If omitted, existing ranges are preserved.
        rule_index (int): Index of the rule to update (0-based).
        condition_type (Optional[str]): Sheets condition type. If omitted, the existing rule's type is preserved.
        condition_values (Optional[Union[str, List[Union[str, int, float]]]]): Values for the condition.
        background_color (Optional[str]): Hex background color when condition matches.
        text_color (Optional[str]): Hex text color when condition matches.
        sheet_name (Optional[str]): Sheet name to locate the rule when range_name is omitted. Defaults to first sheet.
        gradient_points (Optional[Union[str, List[dict]]]): If provided, updates the rule to a gradient color scale using these points.

    Returns:
        str: Confirmation of the updated rule and the current rule state.
    """
    logger.info(
        "[update_conditional_formatting] Invoked. Email: '%s', Spreadsheet: %s, Range: %s, Rule Index: %s",
        user_google_email,
        spreadsheet_id,
        range_name,
        rule_index,
    )

    if not isinstance(rule_index, int) or rule_index < 0:
        raise UserInputError("rule_index must be a non-negative integer.")

    condition_values_list = _parse_condition_values(condition_values)
    gradient_points_list = _parse_gradient_points(gradient_points)

    sheets, sheet_titles = await _fetch_sheets_with_rules(service, spreadsheet_id)

    target_sheet = None
    grid_range = None
    if range_name:
        grid_range = _parse_a1_range(range_name, sheets)
        for sheet in sheets:
            if sheet.get("properties", {}).get("sheetId") == grid_range.get("sheetId"):
                target_sheet = sheet
                break
    else:
        target_sheet = _select_sheet(sheets, sheet_name)

    if target_sheet is None:
        raise UserInputError(
            "Target sheet not found while updating conditional formatting."
        )

    sheet_props = target_sheet.get("properties", {})
    sheet_id = sheet_props.get("sheetId")
    sheet_title = sheet_props.get("title", f"Sheet {sheet_id}")

    rules = target_sheet.get("conditionalFormats", []) or []
    if rule_index >= len(rules):
        raise UserInputError(
            f"rule_index {rule_index} is out of range for sheet '{sheet_title}' (current count: {len(rules)})."
        )

    existing_rule = rules[rule_index]
    ranges_to_use = existing_rule.get("ranges", [])
    if range_name:
        ranges_to_use = [grid_range]
    if not ranges_to_use:
        ranges_to_use = [{"sheetId": sheet_id}]

    new_rule = None
    rule_desc = ""
    values_desc = ""
    format_desc = ""

    if gradient_points_list is not None:
        new_rule = _build_gradient_rule(ranges_to_use, gradient_points_list)
        rule_desc = "gradient"
        format_desc = f"gradient points {len(gradient_points_list)}"
    elif "gradientRule" in existing_rule:
        if any([background_color, text_color, condition_type, condition_values_list]):
            raise UserInputError(
                "Existing rule is a gradient rule. Provide gradient_points to update it, or omit formatting/condition parameters to keep it unchanged."
            )
        new_rule = {
            "ranges": ranges_to_use,
            "gradientRule": existing_rule.get("gradientRule", {}),
        }
        rule_desc = "gradient"
        format_desc = "gradient (unchanged)"
    else:
        existing_boolean = existing_rule.get("booleanRule", {})
        existing_condition = existing_boolean.get("condition", {})
        existing_format = copy.deepcopy(existing_boolean.get("format", {}))

        cond_type = (condition_type or existing_condition.get("type", "")).upper()
        if not cond_type:
            raise UserInputError("condition_type is required for boolean rules.")
        if cond_type not in CONDITION_TYPES:
            raise UserInputError(
                f"condition_type must be one of {sorted(CONDITION_TYPES)}."
            )

        if condition_values_list is not None:
            cond_values = [
                {"userEnteredValue": str(val)} for val in condition_values_list
            ]
        else:
            cond_values = existing_condition.get("values")

        new_format = copy.deepcopy(existing_format) if existing_format else {}
        if background_color is not None:
            bg_color_parsed = _parse_hex_color(background_color)
            if bg_color_parsed:
                new_format["backgroundColor"] = bg_color_parsed
            elif "backgroundColor" in new_format:
                del new_format["backgroundColor"]
        if text_color is not None:
            text_color_parsed = _parse_hex_color(text_color)
            text_format = copy.deepcopy(new_format.get("textFormat", {}))
            if text_color_parsed:
                text_format["foregroundColor"] = text_color_parsed
            elif "foregroundColor" in text_format:
                del text_format["foregroundColor"]
            if text_format:
                new_format["textFormat"] = text_format
            elif "textFormat" in new_format:
                del new_format["textFormat"]

        if not new_format:
            raise UserInputError("At least one format option must remain on the rule.")

        new_rule = {
            "ranges": ranges_to_use,
            "booleanRule": {
                "condition": {"type": cond_type},
                "format": new_format,
            },
        }
        if cond_values:
            new_rule["booleanRule"]["condition"]["values"] = cond_values

        rule_desc = cond_type
        if condition_values_list:
            values_desc = f" with values {condition_values_list}"
        format_parts = []
        if "backgroundColor" in new_format:
            format_parts.append("background updated")
        if "textFormat" in new_format and new_format["textFormat"].get(
            "foregroundColor"
        ):
            format_parts.append("text color updated")
        format_desc = ", ".join(format_parts) if format_parts else "format preserved"

    new_rules_state = copy.deepcopy(rules)
    new_rules_state[rule_index] = new_rule

    request_body = {
        "requests": [
            {
                "updateConditionalFormatRule": {
                    "index": rule_index,
                    "sheetId": sheet_id,
                    "rule": new_rule,
                }
            }
        ]
    }

    await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body=request_body)
        .execute
    )

    state_text = _format_conditional_rules_section(
        sheet_title, new_rules_state, sheet_titles, indent=""
    )

    return "\n".join(
        [
            f"Updated conditional format at index {rule_index} on sheet '{sheet_title}' in spreadsheet {spreadsheet_id} "
            f"for {user_google_email}: {rule_desc}{values_desc}; format: {format_desc}.",
            state_text,
        ]
    )


@server.tool()
@handle_http_errors("delete_conditional_formatting", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def delete_conditional_formatting(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    rule_index: int,
    sheet_name: Optional[str] = None,
) -> str:
    """
    Deletes an existing conditional formatting rule by index on a sheet.

    Args:
        user_google_email (str): The user's Google email address. Required.
        spreadsheet_id (str): The ID of the spreadsheet. Required.
        rule_index (int): Index of the rule to delete (0-based).
        sheet_name (Optional[str]): Name of the sheet that contains the rule. Defaults to the first sheet if not provided.

    Returns:
        str: Confirmation of the deletion and the current rule state.
    """
    logger.info(
        "[delete_conditional_formatting] Invoked. Email: '%s', Spreadsheet: %s, Sheet: %s, Rule Index: %s",
        user_google_email,
        spreadsheet_id,
        sheet_name,
        rule_index,
    )

    if not isinstance(rule_index, int) or rule_index < 0:
        raise UserInputError("rule_index must be a non-negative integer.")

    sheets, sheet_titles = await _fetch_sheets_with_rules(service, spreadsheet_id)
    target_sheet = _select_sheet(sheets, sheet_name)

    sheet_props = target_sheet.get("properties", {})
    sheet_id = sheet_props.get("sheetId")
    target_sheet_name = sheet_props.get("title", f"Sheet {sheet_id}")
    rules = target_sheet.get("conditionalFormats", []) or []
    if rule_index >= len(rules):
        raise UserInputError(
            f"rule_index {rule_index} is out of range for sheet '{target_sheet_name}' (current count: {len(rules)})."
        )

    new_rules_state = copy.deepcopy(rules)
    del new_rules_state[rule_index]

    request_body = {
        "requests": [
            {
                "deleteConditionalFormatRule": {
                    "index": rule_index,
                    "sheetId": sheet_id,
                }
            }
        ]
    }

    await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body=request_body)
        .execute
    )

    state_text = _format_conditional_rules_section(
        target_sheet_name, new_rules_state, sheet_titles, indent=""
    )

    return "\n".join(
        [
            f"Deleted conditional format at index {rule_index} on sheet '{target_sheet_name}' in spreadsheet {spreadsheet_id} for {user_google_email}.",
            state_text,
        ]
    )


@server.tool()
@handle_http_errors("create_spreadsheet", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def create_spreadsheet(
    service,
    user_google_email: str,
    title: str,
    sheet_names: Optional[List[str]] = None,
) -> str:
    """
    Creates a new Google Spreadsheet.

    Args:
        user_google_email (str): The user's Google email address. Required.
        title (str): The title of the new spreadsheet. Required.
        sheet_names (Optional[List[str]]): List of sheet names to create. If not provided, creates one sheet with default name.

    Returns:
        str: Information about the newly created spreadsheet including ID, URL, and locale.
    """
    logger.info(
        f"[create_spreadsheet] Invoked. Email: '{user_google_email}', Title: {title}"
    )

    spreadsheet_body = {"properties": {"title": title}}

    if sheet_names:
        spreadsheet_body["sheets"] = [
            {"properties": {"title": sheet_name}} for sheet_name in sheet_names
        ]

    spreadsheet = await asyncio.to_thread(
        service.spreadsheets()
        .create(
            body=spreadsheet_body,
            fields="spreadsheetId,spreadsheetUrl,properties(title,locale)",
        )
        .execute
    )

    properties = spreadsheet.get("properties", {})
    spreadsheet_id = spreadsheet.get("spreadsheetId")
    spreadsheet_url = spreadsheet.get("spreadsheetUrl")
    locale = properties.get("locale", "Unknown")

    text_output = (
        f"Successfully created spreadsheet '{title}' for {user_google_email}. "
        f"ID: {spreadsheet_id} | URL: {spreadsheet_url} | Locale: {locale}"
    )

    logger.info(
        f"Successfully created spreadsheet for {user_google_email}. ID: {spreadsheet_id}"
    )
    return text_output


@server.tool()
@handle_http_errors("create_sheet", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def create_sheet(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    sheet_name: str,
) -> str:
    """
    Creates a new sheet within an existing spreadsheet.

    Args:
        user_google_email (str): The user's Google email address. Required.
        spreadsheet_id (str): The ID of the spreadsheet. Required.
        sheet_name (str): The name of the new sheet. Required.

    Returns:
        str: Confirmation message of the successful sheet creation.
    """
    logger.info(
        f"[create_sheet] Invoked. Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}, Sheet: {sheet_name}"
    )

    request_body = {"requests": [{"addSheet": {"properties": {"title": sheet_name}}}]}

    response = await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body=request_body)
        .execute
    )

    sheet_id = response["replies"][0]["addSheet"]["properties"]["sheetId"]

    text_output = f"Successfully created sheet '{sheet_name}' (ID: {sheet_id}) in spreadsheet {spreadsheet_id} for {user_google_email}."

    logger.info(
        f"Successfully created sheet for {user_google_email}. Sheet ID: {sheet_id}"
    )
    return text_output


async def _resolve_sheet_id(
    service,
    spreadsheet_id: str,
    sheet_name: Optional[str],
    sheet_id: Optional[int],
) -> int:
    """Resolve a sheet to its numeric sheetId. sheet_id wins when both are provided."""
    if sheet_id is None and sheet_name is None:
        raise UserInputError("Either sheet_name or sheet_id must be provided.")
    if sheet_id is not None:
        return sheet_id
    sheets, _ = await _fetch_sheets_with_rules(service, spreadsheet_id)
    sheet = _select_sheet(sheets, sheet_name)
    return sheet["properties"]["sheetId"]


async def _delete_sheet_impl(
    service,
    spreadsheet_id: str,
    sheet_name: Optional[str] = None,
    sheet_id: Optional[int] = None,
) -> str:
    resolved_id = await _resolve_sheet_id(service, spreadsheet_id, sheet_name, sheet_id)
    request_body = {"requests": [{"deleteSheet": {"sheetId": resolved_id}}]}
    await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body=request_body)
        .execute
    )
    label = f"'{sheet_name}' (ID: {resolved_id})" if sheet_name else f"ID {resolved_id}"
    return f"Successfully deleted sheet {label} from spreadsheet {spreadsheet_id}."


@server.tool()
@handle_http_errors("delete_sheet", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def delete_sheet(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    sheet_name: Optional[str] = None,
    sheet_id: Optional[int] = None,
) -> str:
    """
    Deletes a sheet (tab) from an existing spreadsheet.

    Args:
        user_google_email (str): The user's Google email address. Required.
        spreadsheet_id (str): The ID of the spreadsheet. Required.
        sheet_name (str): Name of the sheet to delete. Optional if sheet_id is given.
        sheet_id (int): Numeric sheetId of the sheet to delete. Optional if sheet_name is given. Wins if both are provided.

    Returns:
        str: Confirmation message of the successful deletion.
    """
    logger.info(
        f"[delete_sheet] Invoked. Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}, Name: {sheet_name}, Id: {sheet_id}"
    )
    result = await _delete_sheet_impl(service, spreadsheet_id, sheet_name, sheet_id)
    logger.info(f"Successfully deleted sheet for {user_google_email}.")
    return result


async def _rename_sheet_impl(
    service,
    spreadsheet_id: str,
    new_name: str,
    sheet_name: Optional[str] = None,
    sheet_id: Optional[int] = None,
) -> str:
    resolved_id = await _resolve_sheet_id(service, spreadsheet_id, sheet_name, sheet_id)
    request_body = {
        "requests": [
            {
                "updateSheetProperties": {
                    "properties": {"sheetId": resolved_id, "title": new_name},
                    "fields": "title",
                }
            }
        ]
    }
    await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body=request_body)
        .execute
    )
    old_label = f"'{sheet_name}'" if sheet_name else f"ID {resolved_id}"
    return (
        f"Successfully renamed sheet {old_label} to '{new_name}' "
        f"(ID: {resolved_id}) in spreadsheet {spreadsheet_id}."
    )


@server.tool()
@handle_http_errors("rename_sheet", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def rename_sheet(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    new_name: str,
    sheet_name: Optional[str] = None,
    sheet_id: Optional[int] = None,
) -> str:
    """
    Renames a sheet (tab) within an existing spreadsheet.

    Args:
        user_google_email (str): The user's Google email address. Required.
        spreadsheet_id (str): The ID of the spreadsheet. Required.
        new_name (str): The new title for the sheet. Required.
        sheet_name (str): Current name of the sheet. Optional if sheet_id is given.
        sheet_id (int): Numeric sheetId of the sheet. Optional if sheet_name is given. Wins if both are provided.

    Returns:
        str: Confirmation message of the successful rename.
    """
    logger.info(
        f"[rename_sheet] Invoked. Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}, From: {sheet_name or sheet_id} To: {new_name}"
    )
    result = await _rename_sheet_impl(
        service, spreadsheet_id, new_name, sheet_name, sheet_id
    )
    logger.info(f"Successfully renamed sheet for {user_google_email}.")
    return result


async def _duplicate_sheet_impl(
    service,
    spreadsheet_id: str,
    sheet_name: Optional[str] = None,
    sheet_id: Optional[int] = None,
    new_sheet_name: Optional[str] = None,
    insert_index: Optional[int] = None,
) -> str:
    resolved_id = await _resolve_sheet_id(service, spreadsheet_id, sheet_name, sheet_id)
    duplicate_request: dict = {"sourceSheetId": resolved_id}
    if new_sheet_name is not None:
        duplicate_request["newSheetName"] = new_sheet_name
    if insert_index is not None:
        duplicate_request["insertSheetIndex"] = insert_index
    request_body = {"requests": [{"duplicateSheet": duplicate_request}]}
    response = await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body=request_body)
        .execute
    )
    new_props = response["replies"][0]["duplicateSheet"]["properties"]
    new_id = new_props.get("sheetId")
    new_title = new_props.get("title")
    return (
        f"Successfully duplicated sheet (source ID: {resolved_id}) to "
        f"'{new_title}' (ID: {new_id}) in spreadsheet {spreadsheet_id}."
    )


@server.tool()
@handle_http_errors("duplicate_sheet", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def duplicate_sheet(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    sheet_name: Optional[str] = None,
    sheet_id: Optional[int] = None,
    new_sheet_name: Optional[str] = None,
    insert_index: Optional[int] = None,
) -> str:
    """
    Duplicates a sheet (tab) within an existing spreadsheet.

    Args:
        user_google_email (str): The user's Google email address. Required.
        spreadsheet_id (str): The ID of the spreadsheet. Required.
        sheet_name (str): Name of the source sheet. Optional if sheet_id is given.
        sheet_id (int): Numeric sheetId of the source sheet. Optional if sheet_name is given. Wins if both are provided.
        new_sheet_name (str): Title for the duplicated sheet. Optional; if omitted, Sheets auto-names it ("Copy of <original>").
        insert_index (int): Zero-based index at which to insert the new sheet. Optional; if omitted, it is appended.

    Returns:
        str: Confirmation message including the new sheet's name and ID.
    """
    logger.info(
        f"[duplicate_sheet] Invoked. Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}, Source: {sheet_name or sheet_id}, NewName: {new_sheet_name}"
    )
    result = await _duplicate_sheet_impl(
        service,
        spreadsheet_id,
        sheet_name,
        sheet_id,
        new_sheet_name,
        insert_index,
    )
    logger.info(f"Successfully duplicated sheet for {user_google_email}.")
    return result


async def _reorder_sheet_impl(
    service,
    spreadsheet_id: str,
    new_index: int,
    sheet_name: Optional[str] = None,
    sheet_id: Optional[int] = None,
) -> str:
    resolved_id = await _resolve_sheet_id(service, spreadsheet_id, sheet_name, sheet_id)
    request_body = {
        "requests": [
            {
                "updateSheetProperties": {
                    "properties": {"sheetId": resolved_id, "index": new_index},
                    "fields": "index",
                }
            }
        ]
    }
    await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body=request_body)
        .execute
    )
    label = f"'{sheet_name}'" if sheet_name else f"ID {resolved_id}"
    return (
        f"Successfully moved sheet {label} (ID: {resolved_id}) to index {new_index} "
        f"in spreadsheet {spreadsheet_id}."
    )


@server.tool()
@handle_http_errors("reorder_sheet", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def reorder_sheet(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    new_index: int,
    sheet_name: Optional[str] = None,
    sheet_id: Optional[int] = None,
) -> str:
    """
    Moves a sheet (tab) to a particular zero-based index within an existing spreadsheet.

    Note: Google's updateSheetProperties interprets `new_index` as the position
    *before* the move is applied. To make a sheet visually appear at position N
    after a sheet currently at index N, pass new_index=N+1. The value is sent to
    Google unchanged so semantics match the Sheets API documentation.

    Args:
        user_google_email (str): The user's Google email address. Required.
        spreadsheet_id (str): The ID of the spreadsheet. Required.
        new_index (int): Zero-based target index for the sheet (before-the-move semantics). Required.
        sheet_name (str): Name of the sheet to move. Optional if sheet_id is given.
        sheet_id (int): Numeric sheetId of the sheet to move. Optional if sheet_name is given. Wins if both are provided.

    Returns:
        str: Confirmation message of the successful reorder.
    """
    logger.info(
        f"[reorder_sheet] Invoked. Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}, Sheet: {sheet_name or sheet_id}, NewIndex: {new_index}"
    )
    result = await _reorder_sheet_impl(
        service, spreadsheet_id, new_index, sheet_name, sheet_id
    )
    logger.info(f"Successfully reordered sheet for {user_google_email}.")
    return result


# Create comment management tools for sheets
_comment_tools = create_comment_tools("spreadsheet", "spreadsheet_id")

# Extract and register the functions
read_sheet_comments = _comment_tools["read_comments"]
create_sheet_comment = _comment_tools["create_comment"]
reply_to_sheet_comment = _comment_tools["reply_to_comment"]
resolve_sheet_comment = _comment_tools["resolve_comment"]

# Register the extended Sheets tools (see SHEETS_COVERAGE_PLAN.md).
from gsheets import sheets_structure_tools  # noqa: F401,E402
from gsheets import sheets_transform_tools  # noqa: F401,E402
from gsheets import sheets_validation_tools  # noqa: F401,E402
from gsheets import sheets_objects_tools  # noqa: F401,E402
from gsheets import sheets_batch_tools  # noqa: F401,E402
