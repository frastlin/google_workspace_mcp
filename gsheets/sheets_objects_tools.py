"""
Google Sheets MCP tools: get_sheet_details and manage_sheet_objects (Phase 6).

See SHEETS_COVERAGE_PLAN.md. Tools follow the pattern in sheets_tools.py:
a thin @server.tool() wrapper around a _..._impl(service, ...) function.
"""

import asyncio
import logging
from typing import Literal, Optional

from auth.service_decorator import require_google_service
from core.server import server
from core.utils import UserInputError, handle_http_errors
from gsheets.a1_resolver import (
    SheetIndex,
    a1_to_grid_range,
    load_sheet_index,
)
from gsheets.sheets_helpers import (
    _color_to_hex,
    _column_to_index,
    _grid_range_to_a1,
    _index_to_column,
    _parse_hex_color,
    _quote_sheet_title_for_a1,
    _split_sheet_and_range,
)
from gsheets.sheets_transform_tools import parse_sort_by

logger = logging.getLogger(__name__)

MAX_DETAIL_CELLS = 500

IncludeItem = Literal[
    "sheet",
    "merges",
    "formats",
    "notes",
    "validation",
    "named_ranges",
    "protected",
    "filters",
    "charts",
    "tables",
    "banding",
    "groups",
]
CELL_ITEMS = ("formats", "notes", "validation")

# Field masks for each sheet-level include item (inside sheets(...)).
_SHEET_FIELDS = {
    "sheet": [
        "properties(sheetId,title,index,hidden,rightToLeft,tabColorStyle,gridProperties)",
        "data(rowMetadata(hiddenByUser),columnMetadata(hiddenByUser))",
    ],
    "merges": ["merges"],
    "protected": [
        "protectedRanges(protectedRangeId,range,namedRangeId,tableId,description,"
        "warningOnly,editors,unprotectedRanges)"
    ],
    "filters": [
        "basicFilter(range,sortSpecs,filterSpecs,tableId)",
        "filterViews(filterViewId,title,range,sortSpecs,filterSpecs,namedRangeId,tableId)",
    ],
    "charts": ["charts(chartId,position,spec)"],
    "tables": ["tables(tableId,name,range,columnProperties)"],
    "banding": ["bandedRanges(bandedRangeId,range,rowProperties,columnProperties)"],
    "groups": ["rowGroups", "columnGroups"],
}

_CHART_KINDS = (
    "basicChart",
    "pieChart",
    "bubbleChart",
    "candlestickChart",
    "orgChart",
    "histogramChart",
    "waterfallChart",
    "treemapChart",
    "scorecardChart",
)


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------


def _style_to_hex(style: Optional[dict], plain: Optional[dict] = None) -> Optional[str]:
    """Hex for a ColorStyle (falling back to a plain Color); theme colors by name."""
    if style:
        if "rgbColor" in style:
            return _color_to_hex(style["rgbColor"]) or "#000000"
        if style.get("themeColor"):
            return f"theme {style['themeColor']}"
    if plain is not None:
        return _color_to_hex(plain) or "#000000"
    return None


def _a1(grid: dict, titles: dict[int, str]) -> str:
    """GridRange to A1 with tab names quoted when needed (usable in API calls).

    The API omits sheetId when it is 0 (proto default), so a missing ID means 0.
    """
    quoted = {sid: _quote_sheet_title_for_a1(t) for sid, t in titles.items()}
    return _grid_range_to_a1({"sheetId": 0, **grid}, quoted)


def _rows_label(start: int, end: int) -> str:
    return f"{start + 1}" if end - start == 1 else f"{start + 1}:{end}"


def _cols_label(start: int, end: int) -> str:
    a, b = _index_to_column(start), _index_to_column(end - 1)
    return a if a == b else f"{a}:{b}"


def _hidden_runs(meta: list[dict]) -> list[tuple[int, int]]:
    runs, start = [], None
    for i, m in enumerate(meta + [{}]):
        hidden = bool(m.get("hiddenByUser"))
        if hidden and start is None:
            start = i
        elif not hidden and start is not None:
            runs.append((start, i))
            start = None
    return runs


def _sort_text(specs: list[dict]) -> str:
    out = []
    for s in specs or []:
        col = _index_to_column(s.get("dimensionIndex", 0))
        out.append(("-" if s.get("sortOrder") == "DESCENDING" else "") + col)
    return ",".join(out)


def _condition_text(cond: Optional[dict]) -> str:
    if not cond:
        return ""
    vals = [
        v.get("userEnteredValue", v.get("relativeDate", ""))
        for v in cond.get("values", [])
    ]
    text = cond.get("type", "")
    if vals:
        text += " " + ", ".join(str(v) for v in vals)
    return text


def _filter_specs_text(specs: list[dict]) -> str:
    parts = []
    for spec in specs or []:
        col = _index_to_column(spec.get("columnIndex", 0))
        crit = spec.get("filterCriteria", {})
        bits = []
        if crit.get("hiddenValues"):
            bits.append("hide " + ", ".join(crit["hiddenValues"]))
        if crit.get("condition"):
            bits.append(_condition_text(crit["condition"]))
        for key, label in (
            ("visibleBackgroundColorStyle", "bg"),
            ("visibleForegroundColorStyle", "fg"),
        ):
            if crit.get(key):
                bits.append(f"{label} {_style_to_hex(crit[key])}")
        parts.append(f"{col}: {'; '.join(bits) or 'any'}")
    return " | ".join(parts)


def _filter_line(f: dict, titles: dict[int, str]) -> str:
    line = _a1(f.get("range", {}), titles)
    if f.get("tableId"):
        line += f" (table {f['tableId']})"
    if f.get("sortSpecs"):
        line += f", sort {_sort_text(f['sortSpecs'])}"
    if f.get("filterSpecs"):
        line += f", criteria {_filter_specs_text(f['filterSpecs'])}"
    return line


def _banding_text(props: Optional[dict]) -> str:
    if not props:
        return ""
    bits = []
    for key, label in (
        ("header", "header"),
        ("firstBand", "first"),
        ("secondBand", "second"),
        ("footer", "footer"),
    ):
        hexv = _style_to_hex(props.get(f"{key}ColorStyle"), props.get(f"{key}Color"))
        if hexv:
            bits.append(f"{label} {hexv}")
    return ", ".join(bits)


def _with_style_keys(fmt: dict) -> dict:
    """Add fooColorStyle twins for plain fooColor keys so either form compares."""
    out = dict(fmt)
    for key, val in fmt.items():
        if key.endswith("Color") and f"{key}Style" not in fmt and isinstance(val, dict):
            out[f"{key}Style"] = {"rgbColor": val}
    return out


def _strip_defaults(fmt: dict, default: dict) -> dict:
    """
    Remove keys of a CellFormat that equal the spreadsheet default.
    Only textFormat is compared key by key; every other value (colors,
    number formats, borders) is compared whole.
    """
    default = _with_style_keys(default or {})
    out = {}
    for key, val in fmt.items():
        if key == "textFormat" and isinstance(val, dict):
            dtf = _with_style_keys(default.get("textFormat", {}))
            tf = {k: v for k, v in val.items() if dtf.get(k) != v}
            if tf:
                out[key] = tf
        elif default.get(key) != val:
            out[key] = val
    return out


def _format_text(fmt: dict) -> str:
    """One-line summary of a (non-default) CellFormat."""
    bits = []
    tf = fmt.get("textFormat", {})
    for flag in ("bold", "italic", "underline", "strikethrough"):
        if flag in tf:
            bits.append(flag if tf[flag] else f"not {flag}")
    if "fontFamily" in tf:
        bits.append(f"font {tf['fontFamily']}")
    if "fontSize" in tf:
        bits.append(f"size {tf['fontSize']}")
    fg = _style_to_hex(tf.get("foregroundColorStyle"), tf.get("foregroundColor"))
    if fg:
        bits.append(f"color {fg}")
    if tf.get("link", {}).get("uri"):
        bits.append(f"link {tf['link']['uri']}")
    bg = _style_to_hex(fmt.get("backgroundColorStyle"), fmt.get("backgroundColor"))
    if bg:
        bits.append(f"bg {bg}")
    nf = fmt.get("numberFormat")
    if nf:
        bits.append(f"number {nf.get('type', '')} {nf.get('pattern', '')}".strip())
    for key, label in (
        ("horizontalAlignment", "align"),
        ("verticalAlignment", "valign"),
        ("wrapStrategy", "wrap"),
        ("textDirection", "direction"),
        ("hyperlinkDisplayType", "links"),
    ):
        if key in fmt:
            bits.append(f"{label} {fmt[key]}")
    rot = fmt.get("textRotation")
    if rot:
        bits.append(
            "vertical text" if rot.get("vertical") else f"rotate {rot.get('angle', 0)}"
        )
    borders = fmt.get("borders", {})
    for side in ("top", "bottom", "left", "right"):
        b = borders.get(side)
        if b:
            color = _style_to_hex(b.get("colorStyle"), b.get("color"))
            bits.append(
                f"border-{side} {b.get('style', '')}".rstrip()
                + (f" {color}" if color else "")
            )
    pad = fmt.get("padding")
    if pad:
        bits.append("padding " + ",".join(str(pad.get(k, 0)) for k in ("top", "right", "bottom", "left")))
    return ", ".join(bits)


def _validation_text(rule: dict) -> str:
    text = _condition_text(rule.get("condition"))
    flags = []
    if rule.get("strict"):
        flags.append("strict")
    if rule.get("showCustomUi"):
        flags.append("dropdown")
    if rule.get("inputMessage"):
        flags.append(f"help '{rule['inputMessage']}'")
    return text + (f" ({', '.join(flags)})" if flags else "")


def _group_cells(cells: dict[tuple[int, int], str]) -> list[tuple[int, int, int, int, str]]:
    """
    Group (row, col) -> text into rectangles of equal text.
    Merges horizontal runs per row, then stacks identical runs down rows.
    Returns (row0, col0, row1_excl, col1_excl, text), sorted by position.
    """
    runs: dict[int, list[list]] = {}
    for (r, c) in sorted(cells):
        text = cells[(r, c)]
        row_runs = runs.setdefault(r, [])
        if row_runs and row_runs[-1][1] == c and row_runs[-1][2] == text:
            row_runs[-1][1] = c + 1
        else:
            row_runs.append([c, c + 1, text])
    open_blocks: dict[tuple[int, int, str], list] = {}
    done = []
    for r in sorted(runs):
        still_open = {}
        for c0, c1, text in runs[r]:
            key = (c0, c1, text)
            block = open_blocks.get(key)
            if block and block[2] == r:
                block[2] = r + 1
            else:
                block = [r, c0, r + 1, c1, text]
                done.append(block)
            still_open[key] = block
        open_blocks = still_open
    return sorted((tuple(b) for b in done), key=lambda b: (b[0], b[1]))


def _block_a1(title: str, r0: int, c0: int, r1: int, c1: int) -> str:
    start = f"{_index_to_column(c0)}{r0 + 1}"
    end = f"{_index_to_column(c1 - 1)}{r1}"
    ref = start if start == end else f"{start}:{end}"
    return f"{_quote_sheet_title_for_a1(title)}!{ref}"


def _chart_line(chart: dict, titles: dict[int, str]) -> str:
    spec = chart.get("spec", {})
    kind = next((k for k in _CHART_KINDS if k in spec), "chart")
    if kind == "basicChart":
        kind = spec["basicChart"].get("chartType", "BASIC")
    line = f"ID {chart.get('chartId')}: {kind}"
    if spec.get("title"):
        line += f" '{spec['title']}'"
    pos = chart.get("position", {})
    if pos.get("newSheet") or pos.get("sheetId") is not None:
        line += f", own sheet {titles.get(pos.get('sheetId'), pos.get('sheetId'))}"
    anchor = pos.get("overlayPosition", {}).get("anchorCell")
    if anchor:
        line += ", at " + _a1(
            {
                "sheetId": anchor.get("sheetId", 0),
                "startRowIndex": anchor.get("rowIndex", 0),
                "endRowIndex": anchor.get("rowIndex", 0) + 1,
                "startColumnIndex": anchor.get("columnIndex", 0),
                "endColumnIndex": anchor.get("columnIndex", 0) + 1,
            },
            titles,
        )
    return line


# ---------------------------------------------------------------------------
# get_sheet_details
# ---------------------------------------------------------------------------


def _sheet_level_sections(
    sheets: list[dict],
    named_ranges: list[dict],
    include: list[str],
    titles: dict[int, str],
    only_sheet_id: Optional[int],
) -> list[str]:
    lines: list[str] = []
    selected = [
        s
        for s in sheets
        if only_sheet_id is None or s["properties"]["sheetId"] == only_sheet_id
    ]

    def section(header: str, items: list[str]) -> None:
        lines.append(f"{header}:" if items else f"{header}: none")
        lines.extend(f"- {i}" for i in items)

    if "sheet" in include:
        items = []
        for s in selected:
            p = s["properties"]
            g = p.get("gridProperties", {})
            bits = [
                f"ID {p.get('sheetId')}",
                f"index {p.get('index', 0)}",
                f"{g.get('rowCount', 0)} rows x {g.get('columnCount', 0)} cols",
            ]
            if g.get("frozenRowCount") or g.get("frozenColumnCount"):
                bits.append(
                    f"frozen {g.get('frozenRowCount', 0)} rows, {g.get('frozenColumnCount', 0)} cols"
                )
            if p.get("hidden"):
                bits.append("hidden tab")
            tab = _style_to_hex(p.get("tabColorStyle"))
            if tab:
                bits.append(f"tab color {tab}")
            if p.get("rightToLeft"):
                bits.append("right-to-left")
            if g.get("hideGridlines"):
                bits.append("gridlines hidden")
            hidden_rows, hidden_cols = [], []
            for gd in s.get("data", []):
                r0 = gd.get("startRow", 0)
                c0 = gd.get("startColumn", 0)
                hidden_rows += [
                    _rows_label(a + r0, b + r0) for a, b in _hidden_runs(gd.get("rowMetadata", []))
                ]
                hidden_cols += [
                    _cols_label(a + c0, b + c0)
                    for a, b in _hidden_runs(gd.get("columnMetadata", []))
                ]
            if hidden_rows:
                bits.append("hidden rows " + ", ".join(hidden_rows))
            if hidden_cols:
                bits.append("hidden cols " + ", ".join(hidden_cols))
            items.append(f"{p.get('title')}: " + ", ".join(bits))
        section("Sheets", items)

    if "named_ranges" in include:
        items = [
            f"{nr.get('name')}: {_a1(nr.get('range', {}), titles)} (ID {nr.get('namedRangeId')})"
            for nr in named_ranges
            if only_sheet_id is None
            or nr.get("range", {}).get("sheetId", 0) == only_sheet_id
        ]
        section("Named ranges", items)

    per_sheet = []
    if "merges" in include:
        per_sheet.append(
            ("Merges", lambda s: [_a1(m, titles) for m in s.get("merges", [])])
        )
    if "protected" in include:

        def protected(s):
            out = []
            for pr in s.get("protectedRanges", []):
                if pr.get("range"):
                    where = _a1(pr["range"], titles)
                elif pr.get("namedRangeId"):
                    where = f"named range {pr['namedRangeId']}"
                elif pr.get("tableId"):
                    where = f"table {pr['tableId']}"
                else:
                    where = titles.get(s["properties"]["sheetId"], "")
                line = f"ID {pr.get('protectedRangeId')}: {where}"
                if pr.get("warningOnly"):
                    line += ", warning only"
                editors = pr.get("editors", {})
                people = editors.get("users", []) + editors.get("groups", [])
                if people:
                    line += ", editors " + ", ".join(people)
                if editors.get("domainUsersCanEdit"):
                    line += ", domain can edit"
                if pr.get("unprotectedRanges"):
                    line += ", except " + ", ".join(
                        _a1(u, titles) for u in pr["unprotectedRanges"]
                    )
                if pr.get("description"):
                    line += f" '{pr['description']}'"
                out.append(line)
            return out

        per_sheet.append(("Protected ranges", protected))
    if "filters" in include:

        def filters(s):
            out = []
            if s.get("basicFilter"):
                out.append("basic filter " + _filter_line(s["basicFilter"], titles))
            for fv in s.get("filterViews", []):
                title = f" '{fv['title']}'" if fv.get("title") else ""
                out.append(
                    f"filter view ID {fv.get('filterViewId')}{title}: {_filter_line(fv, titles)}"
                )
            return out

        per_sheet.append(("Filters", filters))
    if "charts" in include:
        per_sheet.append(
            ("Charts", lambda s: [_chart_line(c, titles) for c in s.get("charts", [])])
        )
    if "tables" in include:

        def tables(s):
            out = []
            for t in s.get("tables", []):
                cols = ", ".join(
                    f"{c.get('columnName', '?')} {c.get('columnType', '')}".strip()
                    for c in t.get("columnProperties", [])
                )
                out.append(
                    f"ID {t.get('tableId')} '{t.get('name', '')}': {_a1(t.get('range', {}), titles)}"
                    + (f", columns {cols}" if cols else "")
                )
            return out

        per_sheet.append(("Tables", tables))
    if "banding" in include:

        def banding(s):
            out = []
            for b in s.get("bandedRanges", []):
                line = f"ID {b.get('bandedRangeId')}: {_a1(b.get('range', {}), titles)}"
                rows = _banding_text(b.get("rowProperties"))
                cols = _banding_text(b.get("columnProperties"))
                if rows:
                    line += f", rows {rows}"
                if cols:
                    line += f", cols {cols}"
                out.append(line)
            return out

        per_sheet.append(("Banding", banding))
    if "groups" in include:

        def groups(s):
            out = []
            for key, kind in (("rowGroups", "rows"), ("columnGroups", "cols")):
                for g in s.get(key, []):
                    rng = g.get("range", {})
                    a, b = rng.get("startIndex", 0), rng.get("endIndex", 0)
                    label = _rows_label(a, b) if kind == "rows" else _cols_label(a, b)
                    out.append(
                        f"{kind} {label}, depth {g.get('depth', 1)}"
                        + (", collapsed" if g.get("collapsed") else "")
                    )
            return out

        per_sheet.append(("Groups", groups))

    for header, fn in per_sheet:
        items = []
        for s in selected:
            title = s["properties"].get("title", "")
            found = fn(s)
            if len(selected) > 1:
                found = [f"[{title}] {f}" for f in found]
            items.extend(found)
        section(header, items)
    return lines


def _clamp_cell_range(grid: dict, index: SheetIndex) -> tuple[dict, int, Optional[int]]:
    """Fill open ends from the grid size and cap to MAX_DETAIL_CELLS cells."""
    rows, cols = index.grid_size(grid["sheetId"])
    r0 = grid.get("startRowIndex", 0)
    c0 = grid.get("startColumnIndex", 0)
    r1 = min(grid.get("endRowIndex", rows), rows) if rows else grid.get("endRowIndex", r0 + 1)
    c1 = min(grid.get("endColumnIndex", cols), cols) if cols else grid.get("endColumnIndex", c0 + 1)
    r1, c1 = max(r1, r0 + 1), max(c1, c0 + 1)
    total = (r1 - r0) * (c1 - c0)
    capped = None
    if total > MAX_DETAIL_CELLS:
        width = min(c1 - c0, MAX_DETAIL_CELLS)
        c1 = c0 + width
        r1 = r0 + max(1, MAX_DETAIL_CELLS // width)
        capped = total
    clamped = {
        "sheetId": grid["sheetId"],
        "startRowIndex": r0,
        "endRowIndex": r1,
        "startColumnIndex": c0,
        "endColumnIndex": c1,
    }
    return clamped, total, capped


async def _get_sheet_details_impl(
    service,
    spreadsheet_id: str,
    sheet_name: Optional[str] = None,
    range_name: Optional[str] = None,
    include: Optional[list[str]] = None,
) -> str:
    include = list(dict.fromkeys(include or ["sheet"]))
    unknown = [i for i in include if i not in IncludeItem.__args__]
    if unknown:
        raise UserInputError(
            f"Unknown include value(s): {', '.join(unknown)}. "
            f"Use any of: {', '.join(IncludeItem.__args__)}."
        )
    cell_items = [i for i in include if i in CELL_ITEMS]
    sheet_items = [i for i in include if i not in CELL_ITEMS]
    if cell_items and not range_name:
        raise UserInputError(
            f"include {', '.join(cell_items)} needs range_name, e.g. 'Sheet1!A1:D20'."
        )

    out: list[str] = []

    if sheet_items:
        inner = ["properties(sheetId,title)"]
        for item in sheet_items:
            inner += _SHEET_FIELDS.get(item, [])
        inner = list(dict.fromkeys(inner))
        if "sheet" in sheet_items:
            inner.remove("properties(sheetId,title)")
        fields = f"sheets({','.join(inner)})"
        if "named_ranges" in sheet_items:
            fields += ",namedRanges(namedRangeId,name,range)"
        resp = await asyncio.to_thread(
            service.spreadsheets().get(spreadsheetId=spreadsheet_id, fields=fields).execute
        )
        sheets = resp.get("sheets", [])
        titles = {
            s["properties"]["sheetId"]: s["properties"].get("title", "") for s in sheets
        }
        only_id = None
        if sheet_name is not None:
            only_id = SheetIndex(sheets=sheets).sheet_id(sheet_name)
        out += _sheet_level_sections(
            sheets, resp.get("namedRanges", []), sheet_items, titles, only_id
        )

    if cell_items:
        index = await load_sheet_index(service, spreadsheet_id)
        range_text = range_name
        tab, _part = _split_sheet_and_range(range_name)
        if tab is None and sheet_name and range_name not in index.id_to_title.values():
            range_text = f"{_quote_sheet_title_for_a1(sheet_name)}!{range_name}"
        grid = a1_to_grid_range(range_text, index)
        grid, total, capped = _clamp_cell_range(grid, index)
        titles = index.id_to_title
        title = titles.get(grid["sheetId"], "")
        fetch_a1 = _a1(grid, titles)

        cell_fields = []
        if "formats" in cell_items:
            cell_fields.append("userEnteredFormat")
        if "notes" in cell_items:
            cell_fields.append("note")
        if "validation" in cell_items:
            cell_fields.append("dataValidation")
        fields = (
            "sheets(data(startRow,startColumn,rowData(values("
            + ",".join(cell_fields)
            + "))))"
        )
        if "formats" in cell_items:
            fields += ",properties(defaultFormat)"
        resp = await asyncio.to_thread(
            service.spreadsheets()
            .get(
                spreadsheetId=spreadsheet_id,
                ranges=[fetch_a1],
                includeGridData=True,
                fields=fields,
            )
            .execute
        )
        default_fmt = resp.get("properties", {}).get("defaultFormat", {})
        formats: dict[tuple[int, int], str] = {}
        notes: list[tuple[int, int, str]] = []
        rules: dict[tuple[int, int], str] = {}
        for s in resp.get("sheets", []):
            for gd in s.get("data", []):
                r0, c0 = gd.get("startRow", 0), gd.get("startColumn", 0)
                for ri, row in enumerate(gd.get("rowData", [])):
                    for ci, cell in enumerate(row.get("values", [])):
                        pos = (r0 + ri, c0 + ci)
                        fmt = cell.get("userEnteredFormat")
                        if fmt:
                            fmt = _strip_defaults(fmt, default_fmt)
                            text = _format_text(fmt) if fmt else ""
                            if text:
                                formats[pos] = text
                        if cell.get("note"):
                            notes.append((pos[0], pos[1], cell["note"]))
                        if cell.get("dataValidation"):
                            rules[pos] = _validation_text(cell["dataValidation"])

        if out:
            out.append("")
        out.append(f"Cells {fetch_a1}:")
        if capped:
            out.append(
                f"Range has {capped} cells; showing the first {MAX_DETAIL_CELLS}-cell block "
                f"({fetch_a1}). Narrow range_name to see the rest."
            )
        if "formats" in cell_items:
            blocks = _group_cells(formats)
            out.append("Formats (non-default only):" if blocks else "Formats: all default")
            out += [f"- {_block_a1(title, *b[:4])}: {b[4]}" for b in blocks]
        if "notes" in cell_items:
            out.append("Notes:" if notes else "Notes: none")
            for r, c, note in notes:
                flat = note.replace("\r", "").replace("\n", " / ")
                out.append(f"- {_block_a1(title, r, c, r + 1, c + 1)}: {flat}")
        if "validation" in cell_items:
            blocks = _group_cells(rules)
            out.append("Validation:" if blocks else "Validation: none")
            out += [f"- {_block_a1(title, *b[:4])}: {b[4]}" for b in blocks]

    return "\n".join(out)


@server.tool()
@handle_http_errors("get_sheet_details", service_type="sheets", is_read_only=True)
@require_google_service("sheets", "sheets_read")
async def get_sheet_details(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    sheet_name: Optional[str] = None,
    range_name: Optional[str] = None,
    include: Optional[list[IncludeItem]] = None,
) -> str:
    """
    Get sheet details: tab properties (size, frozen, hidden rows/columns, tab color), merges, cell formats, notes, data validation, named ranges, protected ranges, filters and filter views, charts, tables, banding, row/column groups.

    sheet_name: limit tab-level items to one tab (default all tabs).
    range_name: A1 range, required for formats, notes, validation (max 500 cells).
    include: default ["sheet"].
    """
    logger.info(
        f"[get_sheet_details] Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}, include={include}"
    )
    return await _get_sheet_details_impl(
        service, spreadsheet_id, sheet_name, range_name, include
    )


# ---------------------------------------------------------------------------
# manage_sheet_objects
# ---------------------------------------------------------------------------

ObjectType = Literal[
    "named_range", "protected_range", "banding", "basic_filter", "filter_view", "table"
]
ObjectAction = Literal["add", "update", "delete", "duplicate"]

TABLE_COLUMN_TYPES = {
    "TEXT",
    "DOUBLE",
    "CURRENCY",
    "PERCENT",
    "DATE",
    "TIME",
    "DATE_TIME",
    "BOOLEAN",
    "DROPDOWN",
}


def _col_index(letter: str) -> int:
    text = str(letter).strip().upper() if letter is not None else ""
    idx = _column_to_index(text) if text.isalpha() and text.isascii() else None
    if idx is None:
        raise UserInputError(f"'{letter}' is not a column letter (use A, B, ... AA).")
    return idx


def _parse_sort_by(sort_by: Optional[list[str]]) -> list[dict]:
    """["B", "-C"] -> SortSpecs; a leading minus means descending."""
    if not sort_by:
        return []
    if isinstance(sort_by, str):
        sort_by = [s for s in sort_by.split(",") if s.strip()]
    return parse_sort_by(sort_by)


def _parse_criteria(criteria: Optional[dict]) -> list[dict]:
    """{"C": {"hidden": [...]}} / {"C": {"condition": "...", "values": [...]}} -> FilterSpecs."""
    if not criteria:
        return []
    if not isinstance(criteria, dict):
        raise UserInputError(
            'criteria must be a dict like {"C": {"hidden": ["x"]}} or '
            '{"C": {"condition": "NUMBER_GREATER", "values": ["5"]}}.'
        )
    specs = []
    for col, crit in criteria.items():
        if not isinstance(crit, dict):
            raise UserInputError(f"criteria for column {col} must be a dict.")
        fc: dict = {}
        if crit.get("hidden"):
            fc["hiddenValues"] = [str(v) for v in crit["hidden"]]
        if crit.get("condition"):
            cond = {"type": str(crit["condition"]).upper()}
            if crit.get("values"):
                cond["values"] = [{"userEnteredValue": str(v)} for v in crit["values"]]
            fc["condition"] = cond
        if not fc:
            raise UserInputError(
                f"criteria for column {col} needs 'hidden' or 'condition'."
            )
        specs.append({"columnIndex": _col_index(col), "filterCriteria": fc})
    return specs


def _color_style(hex_color: str) -> dict:
    return {"rgbColor": _parse_hex_color(hex_color)}


def _banding_props(options: dict, defaults: bool) -> dict:
    props = {}
    for opt, key in (
        ("header_color", "headerColorStyle"),
        ("first_color", "firstBandColorStyle"),
        ("second_color", "secondBandColorStyle"),
        ("footer_color", "footerColorStyle"),
    ):
        if options.get(opt):
            props[key] = _color_style(options[opt])
    if defaults:
        props.setdefault("firstBandColorStyle", _color_style("#FFFFFF"))
        props.setdefault("secondBandColorStyle", _color_style("#F3F3F3"))
    return props


def _table_columns(columns: list) -> list[dict]:
    out = []
    for i, col in enumerate(columns or []):
        if isinstance(col, str):
            col = {"name": col}
        if not isinstance(col, dict) or not col.get("name"):
            raise UserInputError(
                'Each table column must be {"name": "...", "type": "TEXT"}.'
            )
        prop = {"columnIndex": i, "columnName": col["name"]}
        if col.get("type"):
            ctype = str(col["type"]).upper()
            if ctype not in TABLE_COLUMN_TYPES:
                raise UserInputError(
                    f"Column type '{col['type']}' must be one of {', '.join(sorted(TABLE_COLUMN_TYPES))}."
                )
            prop["columnType"] = ctype
            if ctype == "DROPDOWN" and col.get("values"):
                prop["dataValidationRule"] = {
                    "condition": {
                        "type": "ONE_OF_LIST",
                        "values": [{"userEnteredValue": str(v)} for v in col["values"]],
                    }
                }
        out.append(prop)
    return out


def _int_id(object_id: Optional[str], what: str) -> int:
    if object_id is None or str(object_id).strip() == "":
        raise UserInputError(f"object_id is required to {what}.")
    try:
        return int(str(object_id).strip())
    except ValueError as exc:
        raise UserInputError(f"object_id for {what} must be numeric, got '{object_id}'.") from exc


def _str_id(object_id: Optional[str], what: str) -> str:
    if object_id is None or str(object_id).strip() == "":
        raise UserInputError(f"object_id is required to {what}.")
    return str(object_id).strip()


def _need(value, label: str, what: str):
    if value in (None, "", [], {}):
        raise UserInputError(f"{label} is required to {what}.")
    return value


def _fields(obj: dict, skip: tuple = ()) -> str:
    return ",".join(k for k in obj if k not in skip)


def _build_object_request(
    object_type: str,
    action: str,
    grid: Optional[dict],
    name: Optional[str],
    object_id: Optional[str],
    options: dict,
    index_first_sheet: Optional[int],
) -> dict:
    what = f"{action} a {object_type.replace('_', ' ')}"
    if action == "duplicate" and object_type != "filter_view":
        raise UserInputError("action 'duplicate' only works with object_type 'filter_view'.")

    if object_type == "named_range":
        if action == "add":
            return {
                "addNamedRange": {
                    "namedRange": {
                        "name": _need(name, "name", what),
                        "range": _need(grid, "range_name", what),
                    }
                }
            }
        if action == "update":
            nr: dict = {"namedRangeId": _str_id(object_id, what)}
            if name:
                nr["name"] = name
            if grid:
                nr["range"] = grid
            if len(nr) == 1:
                raise UserInputError(f"Give name and/or range_name to {what}.")
            return {"updateNamedRange": {"namedRange": nr, "fields": _fields(nr, ("namedRangeId",))}}
        return {"deleteNamedRange": {"namedRangeId": _str_id(object_id, what)}}

    if object_type == "protected_range":
        if action == "delete":
            return {"deleteProtectedRange": {"protectedRangeId": _int_id(object_id, what)}}
        pr: dict = {}
        if grid:
            pr["range"] = grid
        if options.get("description") is not None:
            pr["description"] = str(options["description"])
        if options.get("warning_only") is not None:
            pr["warningOnly"] = bool(options["warning_only"])
        if options.get("editors") is not None:
            editors = options["editors"]
            if isinstance(editors, str):
                editors = [e.strip() for e in editors.split(",") if e.strip()]
            pr["editors"] = {"users": list(editors)}
        if action == "add":
            _need(grid, "range_name", what)
            return {"addProtectedRange": {"protectedRange": pr}}
        if not pr:
            raise UserInputError(
                f"Give range_name or options (editors, warning_only, description) to {what}."
            )
        fields = _fields(pr)
        pr["protectedRangeId"] = _int_id(object_id, what)
        return {"updateProtectedRange": {"protectedRange": pr, "fields": fields}}

    if object_type == "banding":
        if action == "delete":
            return {"deleteBanding": {"bandedRangeId": _int_id(object_id, what)}}
        if action == "add":
            return {
                "addBanding": {
                    "bandedRange": {
                        "range": _need(grid, "range_name", what),
                        "rowProperties": _banding_props(options, defaults=True),
                    }
                }
            }
        br: dict = {"bandedRangeId": _int_id(object_id, what)}
        field_list = []
        if grid:
            br["range"] = grid
            field_list.append("range")
        props = _banding_props(options, defaults=False)
        if props:
            br["rowProperties"] = props
            field_list += [f"rowProperties.{k}" for k in props]
        if not field_list:
            raise UserInputError(f"Give range_name or color options to {what}.")
        return {"updateBanding": {"bandedRange": br, "fields": ",".join(field_list)}}

    sort_specs = _parse_sort_by(options.get("sort_by"))
    filter_specs = _parse_criteria(options.get("criteria"))

    if object_type == "basic_filter":
        if action == "delete":
            sheet_id = grid["sheetId"] if grid else index_first_sheet
            return {"clearBasicFilter": {"sheetId": sheet_id}}
        bf: dict = {"range": _need(grid, "range_name", what)}
        if sort_specs:
            bf["sortSpecs"] = sort_specs
        if filter_specs:
            bf["filterSpecs"] = filter_specs
        return {"setBasicFilter": {"filter": bf}}

    if object_type == "filter_view":
        if action == "delete":
            return {"deleteFilterView": {"filterId": _int_id(object_id, what)}}
        if action == "duplicate":
            return {"duplicateFilterView": {"filterId": _int_id(object_id, what)}}
        fv: dict = {}
        if name:
            fv["title"] = name
        if grid:
            fv["range"] = grid
        if sort_specs:
            fv["sortSpecs"] = sort_specs
        if filter_specs:
            fv["filterSpecs"] = filter_specs
        if action == "add":
            _need(grid, "range_name", what)
            return {"addFilterView": {"filter": fv}}
        if not fv:
            raise UserInputError(
                f"Give name, range_name, sort_by or criteria to {what}."
            )
        fields = _fields(fv)
        fv["filterViewId"] = _int_id(object_id, what)
        return {"updateFilterView": {"filter": fv, "fields": fields}}

    if object_type == "table":
        if action == "delete":
            return {"deleteTable": {"tableId": _str_id(object_id, what)}}
        table: dict = {}
        if name:
            table["name"] = name
        if grid:
            table["range"] = grid
        if options.get("columns"):
            table["columnProperties"] = _table_columns(options["columns"])
        if action == "add":
            _need(grid, "range_name", what)
            return {"addTable": {"table": table}}
        if not table:
            raise UserInputError(f"Give name, range_name or columns to {what}.")
        fields = _fields(table)
        table["tableId"] = _str_id(object_id, what)
        return {"updateTable": {"table": table, "fields": fields}}

    raise UserInputError(f"Unknown object_type '{object_type}'.")


def _describe_reply(request: dict, reply: dict, titles: dict[int, str]) -> str:
    kind = next(iter(request))
    body = request[kind]
    if kind == "addNamedRange":
        nr = reply.get("addNamedRange", {}).get("namedRange", {})
        return f"Added named range '{nr.get('name')}' {_a1(nr.get('range', body['namedRange']['range']), titles)} (ID {nr.get('namedRangeId')})."
    if kind == "addProtectedRange":
        pr = reply.get("addProtectedRange", {}).get("protectedRange", {})
        extra = ", warning only" if pr.get("warningOnly") else ""
        return f"Protected {_a1(pr.get('range', body['protectedRange']['range']), titles)}{extra} (ID {pr.get('protectedRangeId')})."
    if kind == "addBanding":
        br = reply.get("addBanding", {}).get("bandedRange", {})
        return f"Added banding on {_a1(br.get('range', body['bandedRange']['range']), titles)} (ID {br.get('bandedRangeId')})."
    if kind in ("addFilterView", "duplicateFilterView"):
        fv = reply.get(kind, {}).get("filter", {})
        verb = "Added" if kind == "addFilterView" else f"Duplicated filter view {body['filterId']} as"
        title = f" '{fv['title']}'" if fv.get("title") else ""
        rng = f" on {_a1(fv['range'], titles)}" if fv.get("range") else ""
        return f"{verb} filter view{title}{rng} (ID {fv.get('filterViewId')})."
    if kind == "addTable":
        t = reply.get("addTable", {}).get("table", {})
        return f"Added table '{t.get('name', body['table'].get('name', ''))}' on {_a1(t.get('range', body['table']['range']), titles)} (ID {t.get('tableId')})."
    if kind == "setBasicFilter":
        return f"Set basic filter on {_a1(body['filter']['range'], titles)}."
    if kind == "clearBasicFilter":
        return f"Removed the basic filter from {titles.get(body['sheetId'], body['sheetId'])}."
    if kind.startswith("update"):
        obj = next(v for k, v in body.items() if k != "fields")
        obj_id = next(
            (obj[k] for k in ("namedRangeId", "protectedRangeId", "bandedRangeId", "filterViewId", "tableId") if k in obj),
            "",
        )
        label = {
            "updateNamedRange": "named range",
            "updateProtectedRange": "protected range",
            "updateBanding": "banding",
            "updateFilterView": "filter view",
            "updateTable": "table",
        }[kind]
        return f"Updated {label} ID {obj_id} ({body['fields']})."
    if kind.startswith("delete"):
        label = {
            "deleteNamedRange": "named range",
            "deleteProtectedRange": "protected range",
            "deleteBanding": "banding",
            "deleteFilterView": "filter view",
            "deleteTable": "table",
        }[kind]
        obj_id = next(iter(body.values()))
        return f"Deleted {label} ID {obj_id}."
    return f"Done: {kind}."


async def _manage_sheet_objects_impl(
    service,
    spreadsheet_id: str,
    object_type: str,
    action: str,
    range_name: Optional[str] = None,
    name: Optional[str] = None,
    object_id: Optional[str] = None,
    options: Optional[dict] = None,
) -> str:
    options = options or {}
    if not isinstance(options, dict):
        raise UserInputError("options must be a dict.")
    if action not in ObjectAction.__args__:
        raise UserInputError(f"action must be one of {', '.join(ObjectAction.__args__)}.")
    if object_type not in ObjectType.__args__:
        raise UserInputError(f"object_type must be one of {', '.join(ObjectType.__args__)}.")

    # The index gives tab titles for the reply; deletes by ID and updates
    # without a range skip that extra call.
    needs_index = (
        bool(range_name)
        or action == "duplicate"
        or (object_type == "basic_filter" and action == "delete")
    )
    index = await load_sheet_index(service, spreadsheet_id) if needs_index else None
    grid = a1_to_grid_range(range_name, index) if range_name else None
    first_sheet = index.first_sheet_id if index else None

    request = _build_object_request(
        object_type, action, grid, name, object_id, options, first_sheet
    )
    header = _table_header_workaround(request)
    requests = header + [request] + header
    resp = await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests})
        .execute
    )
    replies = resp.get("replies") or []
    kind = next(iter(request))
    reply = next(
        (r for r in replies if r and kind in r),
        replies[len(header)] if len(replies) > len(header) else {},
    )
    titles = index.id_to_title if index else {}
    return _describe_reply(request, reply or {}, titles)


def _table_header_workaround(request: dict) -> list[dict]:
    """
    The Sheets API writes TableColumnProperties.columnName into row 1 starting
    at column A of the sheet, not at the table's own header row, when the table
    doesn't start in column A (seen live 2026-12-01). Write the names into the
    table's header row ourselves and drop columnName from the request; the
    table then picks the names up from its header cells. The header write is
    sent again after the table request because the first table added to a tab
    resets its first header cell to "Column 1"; rewriting the cell renames it.
    """
    kind = next(iter(request))
    if kind not in ("addTable", "updateTable"):
        return []
    table = request[kind]["table"]
    grid = table.get("range")
    props = table.get("columnProperties") or []
    if not grid or not any("columnName" in p for p in props):
        return []
    cells = []
    for p in sorted(props, key=lambda p: p["columnIndex"]):
        while len(cells) < p["columnIndex"]:
            cells.append({})
        name = p.pop("columnName", None)
        cells.append(
            {"userEnteredValue": {"stringValue": name}} if name is not None else {}
        )
    return [
        {
            "updateCells": {
                "start": {
                    "sheetId": grid.get("sheetId", 0),
                    "rowIndex": grid.get("startRowIndex", 0),
                    "columnIndex": grid.get("startColumnIndex", 0),
                },
                "rows": [{"values": cells}],
                "fields": "userEnteredValue",
            }
        }
    ]


@server.tool()
@handle_http_errors("manage_sheet_objects", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def manage_sheet_objects(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    object_type: ObjectType,
    action: ObjectAction,
    range_name: Optional[str] = None,
    name: Optional[str] = None,
    object_id: Optional[str] = None,
    options: Optional[dict] = None,
) -> str:
    """
    Add, update, delete or duplicate named ranges, protected ranges, banding (alternating colors), the basic filter, filter views and tables. Duplicate is for filter views only; basic_filter delete clears the filter on range_name's tab.

    name: named range name, filter view title or table name.
    object_id: ID from the add reply or get_sheet_details (required for update/delete).
    options by object_type:
    - protected_range: editors (list of emails), warning_only (bool), description.
    - banding: header_color, first_color, second_color, footer_color (hex).
    - basic_filter/filter_view: sort_by (["B", "-C"], minus = descending), criteria ({"C": {"hidden": ["x"]}} or {"C": {"condition": "NUMBER_GREATER", "values": ["5"]}}).
    - table: columns ([{"name": "Qty", "type": "DOUBLE"}]; types TEXT, DOUBLE, CURRENCY, PERCENT, DATE, TIME, DATE_TIME, BOOLEAN, DROPDOWN with "values").
    """
    logger.info(
        f"[manage_sheet_objects] Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}, {action} {object_type}"
    )
    return await _manage_sheet_objects_impl(
        service, spreadsheet_id, object_type, action, range_name, name, object_id, options
    )
