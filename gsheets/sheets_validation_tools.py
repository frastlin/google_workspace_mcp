"""
Google Sheets MCP tools: set_data_validation (Phase 5).

Also holds the Phase 5 formatting helpers used by format_sheet_range in
sheets_tools.py (border spec parser, rich-text cell builder), so that the
diff to sheets_tools.py stays small.

See SHEETS_COVERAGE_PLAN.md. Tools follow the pattern in sheets_tools.py:
a thin @server.tool() wrapper around a _..._impl(service, ...) function.
"""

import asyncio
import logging
from typing import List, Literal, Optional, get_args

from auth.service_decorator import require_google_service
from core.server import server
from core.utils import UserInputError, handle_http_errors
from gsheets.a1_resolver import a1_to_grid_range, load_sheet_index
from gsheets.sheets_helpers import (
    _parse_hex_color,
    _quote_sheet_title_for_a1,
    _split_sheet_and_range,
)

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# Border spec parser (used by format_sheet_range)
# --------------------------------------------------------------------------

BORDER_STYLES = {
    "solid": "SOLID",
    "solid_medium": "SOLID_MEDIUM",
    "solid_thick": "SOLID_THICK",
    "dashed": "DASHED",
    "dotted": "DOTTED",
    "double": "DOUBLE",
    "none": "NONE",
}

_BORDER_SIDES = {
    "top": ["top"],
    "bottom": ["bottom"],
    "left": ["left"],
    "right": ["right"],
    "inner_horizontal": ["innerHorizontal"],
    "inner_vertical": ["innerVertical"],
    "outer": ["top", "bottom", "left", "right"],
    "inner": ["innerHorizontal", "innerVertical"],
    "all": ["top", "bottom", "left", "right", "innerHorizontal", "innerVertical"],
    "none": ["top", "bottom", "left", "right", "innerHorizontal", "innerVertical"],
}


def parse_border_spec(spec: str) -> dict:
    """
    Parse a compact border spec into updateBorders fields (without range).

    Spec: comma-separated ``side[:style[:#hex]]`` items, applied left to
    right (later items override earlier ones for the same side). Style
    defaults to ``solid``. ``none`` alone removes every border.
    Example: ``"outer:solid_medium,inner:dotted:#999999"``.
    """
    if not isinstance(spec, str) or not spec.strip():
        raise UserInputError("borders must be a non-empty spec like 'outer:solid'.")
    result: dict = {}
    for raw in spec.split(","):
        item = raw.strip()
        if not item:
            continue
        parts = [p.strip() for p in item.split(":")]
        if len(parts) > 3:
            raise UserInputError(
                f"Border item '{item}' has too many parts; use side:style:#hex."
            )
        side = parts[0].lower()
        if side not in _BORDER_SIDES:
            raise UserInputError(
                f"Unknown border side '{parts[0]}'. Use one of: "
                f"{', '.join(_BORDER_SIDES)}."
            )
        style_key = parts[1].lower() if len(parts) > 1 and parts[1] else "solid"
        if side == "none":
            if len(parts) > 1:
                raise UserInputError("Border side 'none' takes no style or color.")
            style_key = "none"
        if style_key not in BORDER_STYLES:
            raise UserInputError(
                f"Unknown border style '{parts[1]}'. Use one of: "
                f"{', '.join(BORDER_STYLES)}."
            )
        border: dict = {"style": BORDER_STYLES[style_key]}
        if len(parts) == 3:
            if style_key == "none":
                raise UserInputError(f"Border item '{item}': style 'none' takes no color.")
            border["colorStyle"] = {"rgbColor": _parse_hex_color(parts[2])}
        for api_side in _BORDER_SIDES[side]:
            result[api_side] = dict(border)
    if not result:
        raise UserInputError("borders must be a non-empty spec like 'outer:solid'.")
    return result


# --------------------------------------------------------------------------
# Rich text (used by format_sheet_range)
# --------------------------------------------------------------------------

_RUN_KEYS = {
    "text",
    "bold",
    "italic",
    "underline",
    "strikethrough",
    "color",
    "link",
    "font_family",
    "font_size",
}


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def build_rich_text_request(rich_text: List[dict], grid_range: dict) -> dict:
    """
    Build an updateCells request that writes one cell's text as formatted runs.

    Each run: {"text", "bold", "italic", "underline", "strikethrough",
    "color": "#hex", "link": "https://...", "font_family", "font_size"}.
    """
    rows = grid_range.get("endRowIndex", 0) - grid_range.get("startRowIndex", 0)
    cols = grid_range.get("endColumnIndex", 0) - grid_range.get("startColumnIndex", 0)
    if "endRowIndex" not in grid_range or "endColumnIndex" not in grid_range or rows != 1 or cols != 1:
        raise UserInputError("rich_text needs range_name to be a single cell, like 'Sheet1!B2'.")
    if not isinstance(rich_text, list) or not rich_text:
        raise UserInputError("rich_text must be a non-empty list of runs like [{'text': 'Hi', 'bold': true}].")

    full_text = ""
    runs = []
    for i, run in enumerate(rich_text):
        if not isinstance(run, dict) or not isinstance(run.get("text"), str):
            raise UserInputError(f"rich_text run {i} must be an object with a 'text' string.")
        unknown = set(run) - _RUN_KEYS
        if unknown:
            raise UserInputError(
                f"rich_text run {i} has unknown keys {sorted(unknown)}. "
                f"Allowed: {sorted(_RUN_KEYS)}."
            )
        if not run["text"]:
            continue
        fmt: dict = {}
        for key, api_key in (
            ("bold", "bold"),
            ("italic", "italic"),
            ("underline", "underline"),
            ("strikethrough", "strikethrough"),
            ("font_family", "fontFamily"),
            ("font_size", "fontSize"),
        ):
            if run.get(key) is not None:
                fmt[api_key] = run[key]
        if run.get("color"):
            fmt["foregroundColorStyle"] = {"rgbColor": _parse_hex_color(run["color"])}
        if run.get("link"):
            fmt["link"] = {"uri": run["link"]}
        runs.append({"startIndex": _utf16_len(full_text), "format": fmt})
        full_text += run["text"]

    if not full_text:
        raise UserInputError("rich_text runs contain no text.")

    return {
        "updateCells": {
            "range": grid_range,
            "rows": [
                {
                    "values": [
                        {
                            "userEnteredValue": {"stringValue": full_text},
                            "textFormatRuns": runs,
                        }
                    ]
                }
            ],
            "fields": "userEnteredValue,textFormatRuns",
        }
    }


# --------------------------------------------------------------------------
# set_data_validation
# --------------------------------------------------------------------------

ValidationRule = Literal[
    "list", "range_list", "checkbox", "number", "date", "text",
    "email", "url", "formula", "clear",
]
_VALID_RULES = get_args(ValidationRule)
ValidationOperator = Literal[
    "between", "not_between", "greater", "greater_or_equal", "less",
    "less_or_equal", "equal", "not_equal", "before", "after",
    "on_or_before", "on_or_after", "is_valid", "contains", "not_contains",
]

# rule -> operator -> (ConditionType, number of values)
_OPERATOR_MAP = {
    "number": {
        "between": ("NUMBER_BETWEEN", 2),
        "not_between": ("NUMBER_NOT_BETWEEN", 2),
        "greater": ("NUMBER_GREATER", 1),
        "greater_or_equal": ("NUMBER_GREATER_THAN_EQ", 1),
        "less": ("NUMBER_LESS", 1),
        "less_or_equal": ("NUMBER_LESS_THAN_EQ", 1),
        "equal": ("NUMBER_EQ", 1),
        "not_equal": ("NUMBER_NOT_EQ", 1),
    },
    "date": {
        "between": ("DATE_BETWEEN", 2),
        "not_between": ("DATE_NOT_BETWEEN", 2),
        "before": ("DATE_BEFORE", 1),
        "after": ("DATE_AFTER", 1),
        "on_or_before": ("DATE_ON_OR_BEFORE", 1),
        "on_or_after": ("DATE_ON_OR_AFTER", 1),
        "equal": ("DATE_EQ", 1),
        "is_valid": ("DATE_IS_VALID", 0),
    },
    "text": {
        "contains": ("TEXT_CONTAINS", 1),
        "not_contains": ("TEXT_NOT_CONTAINS", 1),
        "equal": ("TEXT_EQ", 1),
    },
}


def _cond_values(values: List[str]) -> list:
    return [{"userEnteredValue": str(v)} for v in values]


def _build_condition(rule: str, values: List[str], operator: Optional[str], target_title: str) -> tuple[dict, str]:
    """Return (BooleanCondition, short description) for a rule."""
    if rule == "list":
        if not values:
            raise UserInputError("rule='list' needs values: the dropdown items.")
        return (
            {"type": "ONE_OF_LIST", "values": _cond_values(values)},
            f"dropdown list ({len(values)} items)",
        )
    if rule == "range_list":
        if len(values) != 1:
            raise UserInputError("rule='range_list' needs exactly one value: an A1 range like 'Lists!A1:A9'.")
        src = values[0].strip().lstrip("=")
        sheet_name, _ = _split_sheet_and_range(src)
        if sheet_name is None:
            src = f"{_quote_sheet_title_for_a1(target_title)}!{src}"
        return (
            {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": f"={src}"}]},
            f"dropdown from range {src}",
        )
    if rule == "checkbox":
        if len(values) > 2:
            raise UserInputError("rule='checkbox' takes 0 values, or 2: checked and unchecked values.")
        cond: dict = {"type": "BOOLEAN"}
        if values:
            cond["values"] = _cond_values(values)
        desc = "checkbox" + (f" ({' / '.join(values)})" if values else "")
        return cond, desc
    if rule == "email":
        return {"type": "TEXT_IS_EMAIL"}, "valid email"
    if rule == "url":
        return {"type": "TEXT_IS_URL"}, "valid URL"
    if rule == "formula":
        if len(values) != 1:
            raise UserInputError("rule='formula' needs exactly one value: a formula like '=A1>0'.")
        formula = values[0].strip()
        if not formula.startswith("="):
            formula = "=" + formula
        return (
            {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": formula}]},
            f"custom formula {formula}",
        )

    # number / date / text
    ops = _OPERATOR_MAP[rule]
    if operator is None:
        if rule == "text":
            operator = "contains"
        elif len(values) == 2:
            operator = "between"
        else:
            raise UserInputError(
                f"rule='{rule}' needs an operator: one of {', '.join(ops)}."
            )
    if operator not in ops:
        raise UserInputError(
            f"Operator '{operator}' is not valid for rule='{rule}'. Use one of: {', '.join(ops)}."
        )
    ctype, count = ops[operator]
    if len(values) != count:
        raise UserInputError(
            f"rule='{rule}' with operator '{operator}' needs {count} value(s), got {len(values)}."
        )
    cond = {"type": ctype}
    if values:
        cond["values"] = _cond_values(values)
    desc = f"{rule} {operator.replace('_', ' ')}" + (f" {' and '.join(values)}" if values else "")
    return cond, desc


async def _set_data_validation_impl(
    service,
    spreadsheet_id: str,
    range_name: str,
    rule: str,
    values: Optional[List[str]] = None,
    operator: Optional[str] = None,
    strict: bool = True,
    show_dropdown: bool = True,
    help_text: Optional[str] = None,
) -> str:
    if rule not in _VALID_RULES:
        raise UserInputError(f"rule must be one of: {', '.join(_VALID_RULES)}.")
    values = [str(v) for v in (values or [])]
    index = await load_sheet_index(service, spreadsheet_id)
    grid_range = a1_to_grid_range(range_name, index)
    request: dict = {"range": grid_range}

    if rule == "clear":
        desc = None
    else:
        condition, desc = _build_condition(
            rule, values, operator, index.title(grid_range["sheetId"])
        )
        data_rule: dict = {"condition": condition, "strict": bool(strict)}
        if rule in ("list", "range_list"):
            data_rule["showCustomUi"] = bool(show_dropdown)
        if help_text:
            data_rule["inputMessage"] = help_text
        request["rule"] = data_rule

    await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": [{"setDataValidation": request}]},
        )
        .execute
    )
    if desc is None:
        return f"Cleared data validation on '{range_name}'."
    mode = "rejects" if strict else "warns on"
    return f"Set data validation on '{range_name}': {desc}; {mode} invalid input."


@server.tool()
@handle_http_errors("set_data_validation", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def set_data_validation(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    range_name: str,
    rule: ValidationRule,
    values: Optional[List[str]] = None,
    operator: Optional[ValidationOperator] = None,
    strict: bool = True,
    show_dropdown: bool = True,
    help_text: Optional[str] = None,
) -> str:
    """
    Set or clear data validation on a range: dropdown list, dropdown from a range, checkbox, number, date or text rules, email, URL, or custom formula.

    values: list items; for range_list one A1 range ("Lists!A1:A9"); for checkbox optional checked and unchecked values; for number/date/text the bound(s); for formula the formula.
    operator: for number, date and text rules (number/date default to between with 2 values; text defaults to contains).
    strict: reject invalid input (False only warns).
    """
    logger.info(
        "[set_data_validation] Email: '%s', Spreadsheet: %s, Range: %s, Rule: %s",
        user_google_email,
        spreadsheet_id,
        range_name,
        rule,
    )
    return await _set_data_validation_impl(
        service,
        spreadsheet_id,
        range_name,
        rule,
        values=values,
        operator=operator,
        strict=strict,
        show_dropdown=show_dropdown,
        help_text=help_text,
    )
