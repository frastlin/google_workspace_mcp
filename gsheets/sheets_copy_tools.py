"""
Google Sheets MCP tool: copy_sheet_to_spreadsheet.

Copies tabs between spreadsheets on Google's side, so no cell data passes
through the model. Two modes only:

- perfect: sheets.copyTo, then one fix-up batch for what copyTo drops
  (tab-scoped named ranges, protected ranges, formulas that point at other
  copied tabs). Refuses, copying nothing, when an exact copy isn't possible.
- values: computed values plus number formats, read and written in chunks.

Behaviour of copyTo was established by live tests on scratch files; see
COPY_TAB_PLAN.md until it is deleted, and the git log after.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import List, Literal, Optional, Union

from googleapiclient.errors import HttpError

from auth.service_decorator import require_google_service
from core.server import server
from core.utils import UserInputError, handle_http_errors
from gsheets.a1_resolver import SheetIndex, a1_to_grid_range
from gsheets.sheets_helpers import (
    _column_to_index,
    _index_to_column,
    _quote_sheet_title_for_a1,
)

logger = logging.getLogger(__name__)

CopyMode = Literal["perfect", "values"]
ReferenceMode = Literal["refuse", "copy", "use_destination"]

# ---------------------------------------------------------------------------
# Formula reference parsing
# ---------------------------------------------------------------------------

_STRING_RE = re.compile(r'"(?:[^"]|"")*"')
_TAB_REF_RE = re.compile(r"(?:'((?:[^']|'')+)'|([A-Za-z0-9_.À-￿]+))!")
_NAME_RE = re.compile(
    r"(?<![A-Za-z0-9_.!'$\\])([A-Za-z_\\][A-Za-z0-9_.]*)(?![A-Za-z0-9_.(!])"
)


def formula_refs(formula: str) -> tuple[set[str], set[str]]:
    """
    Return (tab names, bare identifiers) referenced by a formula, casefolded.
    Text inside string literals is ignored. Identifiers include things that
    aren't named ranges (cell refs like A1); callers intersect with the
    spreadsheet's named range names.
    """
    body = _STRING_RE.sub('""', formula or "")
    tabs = {
        (q.replace("''", "'") if q else u).casefold()
        for q, u in _TAB_REF_RE.findall(body)
    }
    rest = _TAB_REF_RE.sub("\x00", body)
    # Drop the token right after a tab prefix (Tab!NR is scoped, Tab!A1 a cell).
    rest = re.sub(r"\x00[A-Za-z0-9_.$:]*", " ", rest)
    names = {m.casefold() for m in _NAME_RE.findall(rest)}
    return tabs, names


def _rule_formulas(rule: dict) -> list[str]:
    values = (rule or {}).get("condition", {}).get("values") or []
    return [
        v["userEnteredValue"]
        for v in values
        if isinstance(v.get("userEnteredValue"), str)
        and v["userEnteredValue"].startswith("=")
    ]


_RANGE_KEYS = frozenset(
    {
        "startRowIndex",
        "endRowIndex",
        "startColumnIndex",
        "endColumnIndex",
        "rowIndex",
        "columnIndex",
    }
)


def fill_sheet_ids(obj):
    """
    Google omits sheetId when it is 0, so a GridRange or GridCoordinate on the
    first tab arrives without one. Return a copy with sheetId 0 filled in on
    every dict that has row/column bounds but no sheetId.
    """
    if isinstance(obj, dict):
        out = {k: fill_sheet_ids(v) for k, v in obj.items()}
        if "sheetId" not in out and _RANGE_KEYS & out.keys():
            out["sheetId"] = 0
        return out
    if isinstance(obj, list):
        return [fill_sheet_ids(i) for i in obj]
    return obj


def _sheet_ids_in(obj) -> set[int]:
    """Every integer sheetId found anywhere inside a JSON object."""
    found: set[int] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "sheetId" and isinstance(v, int):
                found.add(v)
            else:
                found |= _sheet_ids_in(v)
    elif isinstance(obj, list):
        for item in obj:
            found |= _sheet_ids_in(item)
    return found


def _map_sheet_ids(obj, id_map: dict[int, int]):
    """Copy of a JSON object with sheetId values remapped."""
    if isinstance(obj, dict):
        return {
            k: (
                id_map.get(v, v)
                if k == "sheetId" and isinstance(v, int)
                else _map_sheet_ids(v, id_map)
            )
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_map_sheet_ids(i, id_map) for i in obj]
    return obj


def _iter_cells(sheet: dict):
    """Yield (row, col, cell) for every non-empty cell in a sheet's grid data."""
    for grid in sheet.get("data") or []:
        r0, c0 = grid.get("startRow", 0), grid.get("startColumn", 0)
        for ri, row in enumerate(grid.get("rowData") or []):
            for ci, cell in enumerate(row.get("values") or []):
                if cell:
                    yield r0 + ri, c0 + ci, cell


# ---------------------------------------------------------------------------
# Scanning a tab
# ---------------------------------------------------------------------------


@dataclass
class CellRef:
    row: int
    col: int
    text: str  # formula text, or JSON of the validation rule
    tabs: set[str]
    names: set[str]
    is_rule: bool = False
    rule: Optional[dict] = None


@dataclass
class TabScan:
    sheet_id: int
    title: str
    index: int
    sheet_type: str
    cells: list[CellRef] = field(default_factory=list)
    object_sheet_ids: set[int] = field(default_factory=set)  # charts/pivots/slicers
    uses_data_source: bool = False
    uses_indirect: bool = False
    uses_importrange: bool = False
    comment_count: int = 0

    @property
    def ref_tabs(self) -> set[str]:
        return set().union(*(c.tabs for c in self.cells)) if self.cells else set()

    @property
    def ref_names(self) -> set[str]:
        return set().union(*(c.names for c in self.cells)) if self.cells else set()


def scan_tab(sheet: dict) -> TabScan:
    props = sheet["properties"]
    sid = props["sheetId"]
    scan = TabScan(
        sheet_id=sid,
        title=props.get("title", ""),
        index=props.get("index", 0),
        sheet_type=props.get("sheetType", "GRID"),
    )
    for r, c, cell in _iter_cells(sheet):
        formula = (cell.get("userEnteredValue") or {}).get("formulaValue")
        if formula:
            upper = formula.upper()
            scan.uses_indirect |= "INDIRECT(" in upper
            scan.uses_importrange |= "IMPORTRANGE(" in upper
            tabs, names = formula_refs(formula)
            scan.cells.append(CellRef(r, c, formula, tabs, names))
        rule = cell.get("dataValidation")
        if rule:
            tabs, names = set(), set()
            for f in _rule_formulas(rule):
                t, n = formula_refs(f)
                tabs |= t
                names |= n
            if tabs or names:
                scan.cells.append(
                    CellRef(r, c, json.dumps(rule), tabs, names, True, rule)
                )
        pivot = cell.get("pivotTable")
        if pivot:
            if pivot.get("dataSourceId"):
                scan.uses_data_source = True
            scan.object_sheet_ids |= _sheet_ids_in(pivot.get("source"))
        if cell.get("dataSourceFormula") or cell.get("dataSourceTable"):
            scan.uses_data_source = True
    for chart in sheet.get("charts") or []:
        spec = chart.get("spec") or {}
        if spec.get("dataSourceChartProperties"):
            scan.uses_data_source = True
        scan.object_sheet_ids |= _sheet_ids_in(spec)
    for slicer in sheet.get("slicers") or []:
        scan.object_sheet_ids |= _sheet_ids_in(
            (slicer.get("spec") or {}).get("dataRange")
        )
    scan.object_sheet_ids.discard(sid)
    scan.comment_count = len(sheet.get("commentAnchors") or [])
    if scan.sheet_type == "DATA_SOURCE":
        scan.uses_data_source = True
    return scan


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

_GRID_CELL_FIELDS = "userEnteredValue(formulaValue),dataValidation,pivotTable(source,dataSourceId),dataSourceFormula(dataSourceId),dataSourceTable(dataSourceId)"

SOURCE_FIELDS = (
    "properties(locale,timeZone),namedRanges(namedRangeId,name,range),"
    "sheets(properties(sheetId,title,index,sheetType),protectedRanges,"
    "charts(chartId,spec),slicers(slicerId,spec(dataRange)),commentAnchors(range),"
    f"data(startRow,startColumn,rowData(values({_GRID_CELL_FIELDS}))))"
)
DEST_LIGHT_FIELDS = (
    "properties(locale,timeZone),namedRanges(namedRangeId,name,range),"
    "sheets(properties(sheetId,title,index,gridProperties))"
)
DEST_REF_FIELDS = (
    "sheets(properties(sheetId,title),charts(chartId,spec),slicers(slicerId,spec(dataRange)),"
    f"data(startRow,startColumn,rowData(values({_GRID_CELL_FIELDS}))))"
)


async def _execute(request):
    return await asyncio.to_thread(request.execute)


async def _get(
    service, spreadsheet_id: str, fields: str, ranges=None, comments=False
) -> dict:
    kwargs = {"spreadsheetId": spreadsheet_id, "fields": fields}
    if ranges:
        kwargs["ranges"] = ranges
    if "data(" in fields:
        kwargs["includeGridData"] = True
    request = service.spreadsheets().get(**kwargs)
    if comments and hasattr(request, "uri") and isinstance(request.uri, str):
        # The client's static discovery doc predates commentsViewMode.
        request.uri += "&commentsViewMode=COMMENTS_VIEW_MODE_INCLUDED"
    return await _execute(request)


async def _batch(service, spreadsheet_id: str, requests: list[dict]) -> dict:
    return await _execute(
        service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id, body={"requests": requests}
        )
    )


async def _copy_to(
    service, spreadsheet_id: str, sheet_id: int, destination_id: str
) -> dict:
    """sheets.copyTo with one retry on a Google 5xx (seen live on busy tabs)."""

    def request():
        return (
            service.spreadsheets()
            .sheets()
            .copyTo(
                spreadsheetId=spreadsheet_id,
                sheetId=sheet_id,
                body={"destinationSpreadsheetId": destination_id},
            )
        )

    try:
        return await _execute(request())
    except HttpError as e:
        status = getattr(getattr(e, "resp", None), "status", 0)
        if int(status or 0) < 500:
            raise
        logger.warning(
            f"[copy_sheet_to_spreadsheet] copyTo returned {status}; retrying once"
        )
        await asyncio.sleep(2)
        return await _execute(request())


def _cell_request(sheet_id: int, ref: CellRef, text: Optional[str] = None) -> dict:
    if ref.is_rule:
        cell, fields = {"dataValidation": ref.rule}, "dataValidation"
    else:
        cell, fields = (
            {"userEnteredValue": {"formulaValue": text or ref.text}},
            "userEnteredValue",
        )
    return {
        "updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": ref.row, "columnIndex": ref.col},
            "rows": [{"values": [cell]}],
            "fields": fields,
        }
    }


def _normalize_sources(source: Union[str, List[str], None]) -> list[str]:
    if source is None:
        raise UserInputError(
            "source is required: a tab name, a list of tab names, or '*'."
        )
    if isinstance(source, str):
        text = source.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as e:
                raise UserInputError(f"source is not valid JSON: {e}") from e
            return _normalize_sources(parsed)
        return [text]
    if isinstance(source, list) and source and all(isinstance(s, str) for s in source):
        return [s.strip() for s in source]
    raise UserInputError("source must be a tab name, a list of tab names, or '*'.")


def _locale_note(src_props: dict, dst_props: dict) -> Optional[str]:
    notes = []
    if src_props.get("locale") != dst_props.get("locale"):
        notes.append(
            f"locale differs ({src_props.get('locale')} vs {dst_props.get('locale')}): numbers "
            "and dates display the destination's way; values are unchanged"
        )
    if src_props.get("timeZone") != dst_props.get("timeZone"):
        notes.append(
            f"time zone differs ({src_props.get('timeZone')} vs {dst_props.get('timeZone')}): "
            "NOW() and TODAY() follow the destination"
        )
    return "; ".join(notes) or None


# ---------------------------------------------------------------------------
# Perfect mode
# ---------------------------------------------------------------------------


async def _copy_perfect(
    service,
    spreadsheet_id: str,
    destination_id: str,
    sources: list[str],
    destination: Optional[str],
    insert_index: Optional[int],
    replace_existing: bool,
    references: str,
) -> str:
    src = fill_sheet_ids(
        await _get(service, spreadsheet_id, SOURCE_FIELDS, comments=True)
    )
    dst = await _get(service, destination_id, DEST_LIGHT_FIELDS)
    src_props, dst_props = src.get("properties") or {}, dst.get("properties") or {}
    sheets = src.get("sheets") or []
    by_id = {s["properties"]["sheetId"]: s for s in sheets}
    by_title_cf = {s["properties"]["title"].casefold(): s for s in sheets}

    # --- selection ---------------------------------------------------------
    if sources == ["*"]:
        selected = [s["properties"]["sheetId"] for s in sheets]
    else:
        selected = []
        for name in sources:
            if "!" in name and name.casefold() not in by_title_cf:
                raise UserInputError(
                    f"'{name}' looks like a range. Perfect mode copies whole tabs; "
                    "use mode='values' to copy a range."
                )
            sheet = by_title_cf.get(name.casefold())
            if sheet is None:
                available = ", ".join(s["properties"]["title"] for s in sheets)
                raise UserInputError(
                    f"Tab '{name}' not found in the source. Available tabs: {available}."
                )
            if sheet["properties"]["sheetId"] not in selected:
                selected.append(sheet["properties"]["sheetId"])
    if destination and len(selected) != 1:
        raise UserInputError(
            "destination (a new tab name) only works when copying one tab."
        )
    if destination and "!" in destination:
        raise UserInputError("In perfect mode destination is a tab name, not a cell.")

    src_names = {
        nr["name"].casefold(): nr
        for nr in src.get("namedRanges") or []
        if "!" not in nr["name"]
    }
    scans = {sid: scan_tab(by_id[sid]) for sid in by_id}

    def deps(sid: int) -> set[int]:
        scan = scans[sid]
        out = {
            by_title_cf[t]["properties"]["sheetId"]
            for t in scan.ref_tabs
            if t in by_title_cf
        }
        for n in scan.ref_names & src_names.keys():
            out.add(src_names[n]["range"].get("sheetId", 0))
        out |= scan.object_sheet_ids & by_id.keys()
        out.discard(sid)
        return out

    pulled_in: list[int] = []
    if references == "copy":
        queue = list(selected)
        while queue:
            for dep in sorted(deps(queue.pop(0))):
                if dep not in selected and dep not in pulled_in:
                    pulled_in.append(dep)
                    queue.append(dep)
    copy_ids = selected + pulled_in
    copy_set = set(copy_ids)

    # --- preflight ---------------------------------------------------------
    reasons: list[str] = []
    warnings: list[str] = []
    dst_titles_cf = {
        s["properties"]["title"].casefold(): s["properties"]
        for s in dst.get("sheets") or []
    }
    dst_names_cf = {
        nr["name"].casefold(): nr
        for nr in dst.get("namedRanges") or []
        if "!" not in nr["name"]
    }

    final_title = {
        sid: (destination if destination else by_id[sid]["properties"]["title"])
        for sid in copy_ids
    }
    replaced: dict[
        int, dict
    ] = {}  # source sid -> destination tab properties it replaces
    for sid in copy_ids:
        existing = dst_titles_cf.get(final_title[sid].casefold())
        if existing is None:
            continue
        if replace_existing:
            replaced[sid] = existing
        else:
            reasons.append(
                f"The destination already has a tab named '{final_title[sid]}'. "
                "Pass replace_existing=true to replace it, or choose another name."
            )
    if destination_id == spreadsheet_id and replaced:
        reasons.append(
            "replace_existing can't replace a tab in the spreadsheet it is copied from."
        )

    promoted = {
        n: nr
        for n, nr in src_names.items()
        if nr["range"].get("sheetId", 0) in copy_set
    }
    replaced_dst_ids = {p["sheetId"] for p in replaced.values()}
    for n, nr in promoted.items():
        clash = dst_names_cf.get(n)
        if clash and clash["range"].get("sheetId", 0) not in replaced_dst_ids:
            reasons.append(f"The destination already has a named range '{nr['name']}'.")

    missing: dict[str, set[str]] = {}
    for sid in copy_ids:
        scan = scans[sid]
        if scan.uses_data_source:
            reasons.append(
                f"Tab '{scan.title}' is or uses a Connected Sheets data source, which can't be copied exactly."
            )
        if scan.comment_count:
            reasons.append(
                f"Tab '{scan.title}' has {scan.comment_count} comment(s). Google doesn't copy comments, "
                "and re-adding them would change their author and date."
            )
        other_objects = scan.object_sheet_ids
        if other_objects:
            names = ", ".join(
                sorted(
                    by_id[i]["properties"]["title"] for i in other_objects if i in by_id
                )
            )
            reasons.append(
                f"A chart, pivot table or slicer on '{scan.title}' uses another tab ({names}); "
                "that isn't supported yet. copy_drive_file copies the whole file exactly."
            )
        for dep in deps(sid) - copy_set:
            if dep in other_objects:
                continue
            missing.setdefault(by_id[dep]["properties"]["title"], set()).add(scan.title)
        if scan.uses_importrange:
            warnings.append(
                f"'{scan.title}' uses IMPORTRANGE; the destination may need 'Allow access' once"
            )
        if scan.uses_indirect:
            warnings.append(
                f"'{scan.title}' uses INDIRECT; tab names inside it weren't checked"
            )

    for tab, users in sorted(missing.items()):
        who = ", ".join(sorted(users))
        if references == "refuse":
            reasons.append(
                f"'{who}' uses tab '{tab}', which isn't being copied. Pass references='copy' to copy it "
                "too, or references='use_destination' to use the destination's own tab of that name."
            )
        elif references == "use_destination":
            if tab.casefold() not in dst_titles_cf:
                reasons.append(
                    f"'{who}' uses tab '{tab}', and the destination has no tab with that name."
                )
            for n, nr in src_names.items():
                if (
                    nr["range"].get("sheetId", 0)
                    == by_title_cf[tab.casefold()]["properties"]["sheetId"]
                ):
                    used = any(n in scans[s].ref_names for s in copy_ids)
                    if used and n not in dst_names_cf:
                        reasons.append(
                            f"Named range '{nr['name']}' (on '{tab}') is used but the destination has no named range of that name."
                        )

    # Cells to re-enter after the copy: references to other copied tabs, to
    # promoted named ranges, and (use_destination) to destination named ranges.
    copied_titles_cf = {by_id[s]["properties"]["title"].casefold() for s in copy_ids}
    dest_bound_names = set()
    if references == "use_destination":
        dest_bound_names = {
            n for n in src_names if n not in promoted and n in dst_names_cf
        }
    heal: dict[int, list[CellRef]] = {}
    for sid in copy_ids:
        own = scans[sid].title.casefold()
        for ref in scans[sid].cells:
            if (ref.tabs & (copied_titles_cf - {own})) or (
                ref.names & (promoted.keys() | dest_bound_names)
            ):
                heal.setdefault(sid, []).append(ref)
    needs_formula_heal = any(not r.is_rule for refs in heal.values() for r in refs)
    if needs_formula_heal and src_props.get("locale") != dst_props.get("locale"):
        reasons.append(
            f"Some formulas must be re-entered after the copy, and the files use different locales "
            f"({src_props.get('locale')} vs {dst_props.get('locale')}), so their syntax would not match."
        )

    # Replacing tabs: destination formulas, objects and named ranges that use them.
    dest_heal: list[tuple[int, CellRef]] = []
    if replaced and not reasons:
        replaced_titles_cf = {p["title"].casefold() for p in replaced.values()}
        dref = fill_sheet_ids(await _get(service, destination_id, DEST_REF_FIELDS))
        for sheet in dref.get("sheets") or []:
            dscan = scan_tab(sheet)
            if dscan.sheet_id in replaced_dst_ids:
                continue
            if dscan.object_sheet_ids & replaced_dst_ids:
                reasons.append(
                    f"A chart, pivot table or slicer on destination tab '{dscan.title}' uses a tab being replaced."
                )
            for ref in dscan.cells:
                if ref.tabs & replaced_titles_cf:
                    dest_heal.append((dscan.sheet_id, ref))
        for n, nr in dst_names_cf.items():
            if nr["range"].get("sheetId", 0) in replaced_dst_ids and n not in promoted:
                reasons.append(
                    f"Destination named range '{nr['name']}' is on a tab being replaced and would be deleted."
                )

    if reasons:
        unique = list(dict.fromkeys(reasons))
        raise UserInputError(
            "Nothing was copied; an exact copy isn't possible:\n- "
            + "\n- ".join(unique)
            + "\nUse mode='values' to copy values and number formats only."
        )

    # --- copy --------------------------------------------------------------
    new_ids: dict[int, int] = {}
    try:
        for sid in copy_ids:
            props = await _copy_to(service, spreadsheet_id, sid, destination_id)
            new_ids[sid] = props["sheetId"]

        requests: list[dict] = []
        # Named ranges survive deleteSheet, so drop the ones on replaced tabs
        # that a promoted name is about to take over.
        for n in promoted:
            clash = dst_names_cf.get(n)
            if clash and clash["range"].get("sheetId", 0) in replaced_dst_ids:
                requests.append(
                    {"deleteNamedRange": {"namedRangeId": clash["namedRangeId"]}}
                )
        for props in replaced.values():
            requests.append({"deleteSheet": {"sheetId": props["sheetId"]}})

        # Positions: replaced tabs keep theirs; others go to insert_index, or
        # stay at the end where copyTo put them.
        positions = []
        next_index = insert_index
        for sid in copy_ids:
            if sid in replaced:
                positions.append((replaced[sid].get("index", 0), sid))
            elif next_index is not None:
                positions.append((next_index, sid))
                next_index += 1
            else:
                positions.append((None, sid))
        for index, sid in sorted(positions, key=lambda p: (p[0] is None, p[0] or 0)):
            props = {"sheetId": new_ids[sid], "title": final_title[sid]}
            if index is not None:
                props["index"] = index
            requests.append(
                {
                    "updateSheetProperties": {
                        "properties": props,
                        "fields": "title,index" if index is not None else "title",
                    }
                }
            )

        if promoted:
            after = await _get(
                service, destination_id, "namedRanges(namedRangeId,name,range(sheetId))"
            )
            new_id_set = set(new_ids.values())
            for nr in after.get("namedRanges") or []:
                base = nr["name"].rsplit("!", 1)[-1].casefold()
                if (
                    "!" in nr["name"]
                    and nr["range"].get("sheetId", 0) in new_id_set
                    and base in promoted
                ):
                    requests.append(
                        {"deleteNamedRange": {"namedRangeId": nr["namedRangeId"]}}
                    )
            for nr in promoted.values():
                rng = _map_sheet_ids(nr["range"], new_ids)
                rng.setdefault("sheetId", new_ids.get(0, 0))
                requests.append(
                    {
                        "addNamedRange": {
                            "namedRange": {"name": nr["name"], "range": rng}
                        }
                    }
                )

        protected_count = 0
        for sid in copy_ids:
            for pr in by_id[sid].get("protectedRanges") or []:
                body = {
                    k: v
                    for k, v in pr.items()
                    if k
                    not in ("protectedRangeId", "requestingUserCanEdit", "namedRangeId")
                }
                if pr.get("namedRangeId") and "range" not in body:
                    named = next(
                        (
                            n
                            for n in src.get("namedRanges") or []
                            if n["namedRangeId"] == pr["namedRangeId"]
                        ),
                        None,
                    )
                    if named:
                        body["range"] = named["range"]
                # A protected range always lives on its own tab.
                if "range" in body:
                    body["range"] = {**body["range"], "sheetId": sid}
                body["unprotectedRanges"] = [
                    {**u, "sheetId": sid} for u in body.get("unprotectedRanges") or []
                ] or None
                if body["unprotectedRanges"] is None:
                    body.pop("unprotectedRanges")
                if body.get("warningOnly"):
                    # Google reads back editors on warning-only ranges but
                    # rejects them on add.
                    body.pop("editors", None)
                body = _map_sheet_ids(body, new_ids)
                requests.append({"addProtectedRange": {"protectedRange": body}})
                protected_count += 1

        healed = 0
        for sid, refs in heal.items():
            for ref in refs:
                requests.append(_cell_request(new_ids[sid], ref))
                healed += 1
        for dsid, ref in dest_heal:
            requests.append(_cell_request(dsid, ref))
            healed += 1

        if requests:
            await _batch(service, destination_id, requests)
    except Exception:
        if new_ids:
            try:
                await _batch(
                    service,
                    destination_id,
                    [{"deleteSheet": {"sheetId": i}} for i in new_ids.values()],
                )
            except Exception as cleanup_error:  # pragma: no cover - best effort
                logger.error(
                    f"[copy_sheet_to_spreadsheet] rollback failed: {cleanup_error}"
                )
        raise

    # --- report ------------------------------------------------------------
    lines = [
        f"Copied {len(copy_ids)} tab(s) exactly from {spreadsheet_id} to {destination_id}:"
    ]
    for sid in copy_ids:
        tag = " (replaced the existing tab)" if sid in replaced else ""
        tag += " (pulled in by references)" if sid in pulled_in else ""
        lines.append(
            f"- '{by_id[sid]['properties']['title']}' -> '{final_title[sid]}' (sheetId {new_ids[sid]}){tag}"
        )
    fixed = []
    if promoted:
        fixed.append(f"{len(promoted)} named range(s)")
    if protected_count:
        fixed.append(f"{protected_count} protected range(s)")
    if healed:
        fixed.append(f"{healed} formula(s)/rule(s) re-linked")
    if fixed:
        lines.append("Restored what Google's copy drops: " + ", ".join(fixed) + ".")
    note = _locale_note(src_props, dst_props)
    if note:
        warnings.append(note)
    if warnings:
        lines.append("Notes: " + "; ".join(dict.fromkeys(warnings)) + ".")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Values mode
# ---------------------------------------------------------------------------

ERROR_TEXT = {
    "ERROR": "#ERROR!",
    "NULL_VALUE": "#NULL!",
    "DIVIDE_BY_ZERO": "#DIV/0!",
    "VALUE": "#VALUE!",
    "REF": "#REF!",
    "NAME": "#NAME?",
    "NUM": "#NUM!",
    "N_A": "#N/A",
    "LOADING": "#LOADING",
}
_VALUE_FIELDS = "sheets(data(startRow,startColumn,rowData(values(effectiveValue,effectiveFormat(numberFormat)))))"
_WRITE_FIELDS = "userEnteredValue,userEnteredFormat.numberFormat"
MAX_READ_CELLS = 100_000
MAX_WRITE_BYTES = 1_500_000


def value_cell(cell: dict) -> tuple[dict, bool]:
    """Convert a read cell into a write cell. Returns (cell, was_error)."""
    out: dict = {}
    ev = (cell or {}).get("effectiveValue")
    is_error = False
    if ev:
        if "errorValue" in ev:
            is_error = True
            out["userEnteredValue"] = {
                "stringValue": ERROR_TEXT.get(ev["errorValue"].get("type"), "#ERROR!")
            }
        else:
            key = next(
                (k for k in ("numberValue", "stringValue", "boolValue") if k in ev),
                None,
            )
            if key:
                out["userEnteredValue"] = {key: ev[key]}
    nf = ((cell or {}).get("effectiveFormat") or {}).get("numberFormat")
    if nf:
        out["userEnteredFormat"] = {"numberFormat": nf}
    return out, is_error


def _a1(title: str, r0: int, c0: int, r1: int, c1: int) -> str:
    """A1 for 0-based [r0, r1) x [c0, c1)."""
    return (
        f"{_quote_sheet_title_for_a1(title)}!{_index_to_column(c0)}{r0 + 1}:"
        f"{_index_to_column(c1 - 1)}{r1}"
    )


def _has_loading(resp: dict) -> bool:
    for sheet in resp.get("sheets") or []:
        for _, _, cell in _iter_cells(sheet):
            if ((cell.get("effectiveValue") or {}).get("errorValue") or {}).get(
                "type"
            ) == "LOADING":
                return True
    return False


async def _copy_values(
    service,
    spreadsheet_id: str,
    destination_id: str,
    sources: list[str],
    destination: Optional[str],
    insert_index: Optional[int],
    replace_existing: bool,
) -> str:
    src = await _get(
        service,
        spreadsheet_id,
        "sheets(properties(sheetId,title,index,gridProperties))",
    )
    src_index = SheetIndex(sheets=src.get("sheets") or [])
    titles_cf = {
        s["properties"]["title"].casefold(): s["properties"] for s in src_index.sheets
    }

    # Resolve sources into (title, r0, c0, r1, c1, whole_tab)
    jobs = []
    names = (
        [s["properties"]["title"] for s in src_index.sheets]
        if sources == ["*"]
        else sources
    )
    for name in names:
        props = titles_cf.get(name.casefold())
        if props:
            grid = props.get("gridProperties") or {}
            jobs.append(
                (
                    props["title"],
                    0,
                    0,
                    grid.get("rowCount", 0),
                    grid.get("columnCount", 0),
                    True,
                )
            )
            continue
        rng = a1_to_grid_range(name, src_index)
        props = next(
            s["properties"]
            for s in src_index.sheets
            if s["properties"]["sheetId"] == rng["sheetId"]
        )
        grid = props.get("gridProperties") or {}
        jobs.append(
            (
                props["title"],
                rng.get("startRowIndex", 0),
                rng.get("startColumnIndex", 0),
                rng.get("endRowIndex", grid.get("rowCount", 0)),
                rng.get("endColumnIndex", grid.get("columnCount", 0)),
                False,
            )
        )
    if destination and len(jobs) != 1:
        raise UserInputError("destination only works when copying one tab or range.")

    dst = await _get(
        service,
        destination_id,
        "sheets(properties(sheetId,title,index,gridProperties))",
    )
    dst_tabs = {
        s["properties"]["title"].casefold(): s["properties"]
        for s in dst.get("sheets") or []
    }

    lines = [
        f"Copied values and number formats from {spreadsheet_id} to {destination_id}:"
    ]
    next_index = insert_index
    for title, r0, c0, r1, c1, whole in jobs:
        rows, cols = max(r1 - r0, 1), max(c1 - c0, 1)
        target_title, start_row, start_col, at_cell = title, 0, 0, False
        if destination:
            tab, sep, cell = destination.partition("!")
            target_title = (
                tab.strip().strip("'").replace("''", "'")
                if tab.startswith("'")
                else tab.strip()
            )
            if sep:
                at_cell = True
                m = re.fullmatch(r"\$?([A-Za-z]+)\$?(\d+)", cell.split(":")[0].strip())
                if not m:
                    raise UserInputError(
                        f"destination cell '{cell}' must look like B5."
                    )
                start_col = _column_to_index(m.group(1).upper())
                start_row = int(m.group(2)) - 1
        existing = dst_tabs.get(target_title.casefold())
        setup: list[dict] = []
        if existing is None:
            add = {
                "title": target_title,
                "gridProperties": {
                    "rowCount": max(start_row + rows, 1),
                    "columnCount": max(start_col + cols, 1),
                },
            }
            if next_index is not None:
                add["index"] = next_index
                next_index += 1
            reply = await _batch(
                service, destination_id, [{"addSheet": {"properties": add}}]
            )
            target_id = reply["replies"][0]["addSheet"]["properties"]["sheetId"]
            pad = False
        else:
            target_id = existing["sheetId"]
            if not at_cell and not replace_existing:
                raise UserInputError(
                    f"The destination already has a tab named '{target_title}'. Pass replace_existing=true "
                    f"to clear and overwrite it, or destination='{target_title}!A1' to write at a cell."
                )
            if replace_existing and not at_cell:
                setup += [
                    {"unmergeCells": {"range": {"sheetId": target_id}}},
                    {"updateCells": {"range": {"sheetId": target_id}, "fields": "*"}},
                ]
            grid = existing.get("gridProperties") or {}
            need_rows = start_row + rows - grid.get("rowCount", 0)
            need_cols = start_col + cols - grid.get("columnCount", 0)
            if need_rows > 0:
                setup.append(
                    {
                        "appendDimension": {
                            "sheetId": target_id,
                            "dimension": "ROWS",
                            "length": need_rows,
                        }
                    }
                )
            if need_cols > 0:
                setup.append(
                    {
                        "appendDimension": {
                            "sheetId": target_id,
                            "dimension": "COLUMNS",
                            "length": need_cols,
                        }
                    }
                )
            pad = at_cell
            if setup:
                await _batch(service, destination_id, setup)

        cells = errors = 0
        chunk_rows = max(1, MAX_READ_CELLS // cols)
        for start in range(r0, max(r1, r0 + 1), chunk_rows):
            end = min(start + chunk_rows, max(r1, r0 + 1))
            rng = _a1(title, start, c0, end, c0 + cols)
            resp = await _get(service, spreadsheet_id, _VALUE_FIELDS, ranges=[rng])
            if _has_loading(resp):
                await asyncio.sleep(2)
                resp = await _get(service, spreadsheet_id, _VALUE_FIELDS, ranges=[rng])
            grid_rows = []
            for grid in (resp.get("sheets") or [{}])[0].get("data") or []:
                grid_rows = grid.get("rowData") or []
            if pad:
                grid_rows = grid_rows + [{}] * (end - start - len(grid_rows))
            pending, size, pending_start = [], 0, start
            for offset, row in enumerate(grid_rows):
                values = []
                for cell in row.get("values") or []:
                    converted, was_error = value_cell(cell)
                    values.append(converted)
                    cells += 1 if converted.get("userEnteredValue") else 0
                    errors += was_error
                if pad:
                    values += [{}] * (cols - len(values))
                encoded = {"values": values}
                row_size = len(json.dumps(encoded, separators=(",", ":")))
                if pending and size + row_size > MAX_WRITE_BYTES:
                    await _write_rows(
                        service,
                        destination_id,
                        target_id,
                        start_row + pending_start - r0,
                        start_col,
                        pending,
                    )
                    pending, size, pending_start = [], 0, start + offset
                pending.append(encoded)
                size += row_size
            if pending and any(r["values"] for r in pending):
                await _write_rows(
                    service,
                    destination_id,
                    target_id,
                    start_row + pending_start - r0,
                    start_col,
                    pending,
                )

        where = f"'{target_title}'" + (
            f"!{_index_to_column(start_col)}{start_row + 1}" if at_cell else ""
        )
        src_label = f"'{title}'" if whole else _a1(title, r0, c0, r1, c1)
        line = f"- {src_label} -> {where}: {cells} cell(s)"
        if errors:
            line += f", {errors} error value(s) written as text"
        lines.append(line)
    lines.append(
        "Formulas, formatting other than number formats, merges, validation and links were not copied."
    )
    return "\n".join(lines)


async def _write_rows(service, destination_id, sheet_id, row, col, rows):
    await _batch(
        service,
        destination_id,
        [
            {
                "updateCells": {
                    "start": {"sheetId": sheet_id, "rowIndex": row, "columnIndex": col},
                    "rows": rows,
                    "fields": _WRITE_FIELDS,
                }
            }
        ],
    )


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------


async def _copy_sheet_to_spreadsheet_impl(
    service,
    spreadsheet_id: str,
    destination_spreadsheet_id: str,
    source: Union[str, List[str]],
    mode: str = "perfect",
    destination: Optional[str] = None,
    insert_index: Optional[int] = None,
    replace_existing: bool = False,
    references: str = "refuse",
) -> str:
    sources = _normalize_sources(source)
    if mode not in ("perfect", "values"):
        raise UserInputError("mode must be 'perfect' or 'values'.")
    if references not in ("refuse", "copy", "use_destination"):
        raise UserInputError(
            "references must be 'refuse', 'copy' or 'use_destination'."
        )
    if mode == "perfect":
        return await _copy_perfect(
            service,
            spreadsheet_id,
            destination_spreadsheet_id,
            sources,
            destination,
            insert_index,
            replace_existing,
            references,
        )
    return await _copy_values(
        service,
        spreadsheet_id,
        destination_spreadsheet_id,
        sources,
        destination,
        insert_index,
        replace_existing,
    )


@server.tool()
@handle_http_errors("copy_sheet_to_spreadsheet", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def copy_sheet_to_spreadsheet(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    destination_spreadsheet_id: str,
    source: Union[str, List[str]],
    mode: CopyMode = "perfect",
    destination: Optional[str] = None,
    insert_index: Optional[int] = None,
    replace_existing: bool = False,
    references: ReferenceMode = "refuse",
) -> str:
    """
    Copy tabs into another spreadsheet server-side (no cell data passes through you). perfect: an exact copy (named and protected ranges restored, cross-tab formulas re-linked) or nothing, with the reasons. values: values plus number formats only.

    source: tab name, list of tabs, "*" for all; values mode also an A1 range.
    destination: new tab name (one source); values mode also "Tab!B5".
    references: when formulas use tabs not being copied: refuse, copy them too, or use_destination (bind to the destination's same-named tabs).
    """
    logger.info(
        f"[copy_sheet_to_spreadsheet] Email: '{user_google_email}', From: {spreadsheet_id}, "
        f"To: {destination_spreadsheet_id}, Source: {source}, Mode: {mode}"
    )
    return await _copy_sheet_to_spreadsheet_impl(
        service,
        spreadsheet_id,
        destination_spreadsheet_id,
        source,
        mode,
        destination,
        insert_index,
        replace_existing,
        references,
    )
