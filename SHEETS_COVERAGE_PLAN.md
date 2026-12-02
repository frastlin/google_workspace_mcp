# Plan: Full Google Sheets API coverage for workspace-mcp

Status: complete except deleting this file

Parallel-execution change (2026-12-01): instead of one `sheets_edit_tools.py`, each phase has its own module so parallel branches don't collide: `sheets_structure_tools.py` (3), `sheets_transform_tools.py` (4), `sheets_validation_tools.py` (5), `sheets_objects_tools.py` (6), `sheets_batch_tools.py` (7). The foundation branch already registers them at the bottom of `sheets_tools.py`, adds the tool_tiers.yaml entries, ships `a1_resolver.py` (all helpers except `resolve_a1_in_requests`, which Phase 7 adds), and adds `scripts/live_sheets.py` for live checks.
Written: 2026-12-01
Fork: https://github.com/frastlin/google_workspace_mcp (branch `main`)

This document is temporary. When every phase below is checked off, delete it with the command in "Deleting this plan" at the end.

## 1. Goal

The Sheets tools in `gsheets/sheets_tools.py` use only 9 of the Sheets API's roughly 75 `batchUpdate` request types and 3 of its 10 `spreadsheets.values` methods. This plan adds the missing features while keeping the token cost of the tool definitions close to what it is today.

Gaps to close (from the 2026-12-01 review):

Reading
- Read formulas instead of displayed values (`valueRenderOption=FORMULA`).
- Read unformatted numbers (`UNFORMATTED_VALUE`).
- Read several ranges in one call (`values.batchGet`).
- Page past the 50-row display cap.
- Read cell formatting, notes, data validation, merged areas.
- Read sheet details: frozen rows/columns, hidden rows/columns/tabs, tab colors, named ranges, protected ranges, filters, charts, tables.

Writing
- Append rows after the last row with data (`values.append`).
- Write several ranges in one call (`values.batchUpdate`).
- Clear only formatting, only notes, or everything (not just values).
- Find and replace (`findReplace`).
- Paste delimited or HTML data (`pasteData`), text to columns (`textToColumns`), autofill (`autoFill`).
- Cut and paste (`cutPaste`), copy and paste with paste type (`copyPaste`), move rows or columns (`moveDimension`).
- Sort (`sortRange`), shuffle (`randomizeRange`), trim whitespace (`trimWhitespace`), remove duplicates (`deleteDuplicates`).

Structure
- Insert or delete rows and columns (`insertDimension`, `deleteDimension`, `appendDimension`).
- Insert or delete cells with a shift (`insertRange`, `deleteRange`).
- Merge and unmerge (`mergeCells`, `unmergeCells`).
- Row heights, column widths, hide and unhide (`updateDimensionProperties`), auto-fit (`autoResizeDimensions`).
- Freeze rows and columns, tab color, hide a tab (`updateSheetProperties`).
- Group, ungroup, collapse, expand (`addDimensionGroup`, `deleteDimensionGroup`, `updateDimensionGroup`).
- Spreadsheet title, locale, time zone, recalculation interval (`updateSpreadsheetProperties`).

Formatting
- Font family, underline, strikethrough.
- Mixed formatting inside one cell (`updateCells` with `textFormatRuns`).
- Borders (`updateBorders`).
- Clear formatting.
- Banding / alternating colors (`addBanding`, `updateBanding`, `deleteBanding`).

Data tools and objects
- Data validation: dropdowns, checkboxes, rules (`setDataValidation`).
- Basic filter (`setBasicFilter`, `clearBasicFilter`) and filter views (`addFilterView`, `updateFilterView`, `deleteFilterView`, `duplicateFilterView`).
- Named ranges (`addNamedRange`, `updateNamedRange`, `deleteNamedRange`).
- Protected ranges (`addProtectedRange`, `updateProtectedRange`, `deleteProtectedRange`).
- Tables (`addTable`, `updateTable`, `deleteTable`).
- Charts (`addChart`, `updateChartSpec`), slicers (`addSlicer`, `updateSlicerSpec`), pivot tables (`updateCells` with `pivotTable`).
- Embedded objects (`updateEmbeddedObjectPosition`, `updateEmbeddedObjectBorder`, `deleteEmbeddedObject`).
- Developer metadata (`createDeveloperMetadata`, `updateDeveloperMetadata`, `deleteDeveloperMetadata`).
- Data sources (`addDataSource`, `updateDataSource`, `deleteDataSource`, `refreshDataSource`, `cancelDataSourceRefresh`).
- Delete comments and edit or delete comment replies (`deleteComment`, `deleteCommentReply`, `updateCommentPost`).

## 2. Token budget

### 2.1 Measurements (2026-12-01)

Schema sizes as Claude sees them, estimated at 4 characters per token:
- `rename_sheet`: about 230 tokens.
- `read_sheet_values`: about 270 tokens.
- `modify_sheet_values`: about 330 tokens.
- `add_conditional_formatting`: about 450 tokens.
- `format_sheet_range`: about 700 tokens.
- All 17 Sheets tools: roughly 6,000 tokens.

### 2.2 How the cost lands

- Claude Code defers workspace-mcp tools. Each tool costs only its name (10 to 15 tokens) per turn. The full schema is paid when ToolSearch loads it.
- Clients that load every schema up front (Claude Desktop, Codex, Claude Code with tool search off) pay the full size on every request.
- A tool per feature would add about 50 tools: 15,000 to 18,000 tokens in eager clients, about 700 tokens of names per turn in Claude Code.

### 2.3 Rules every new or changed tool must follow

1. Group related operations into one tool with an `operation` parameter typed as `Literal[...]`. Never add a tool for a single request type unless it has many unique options (data validation is the one exception).
2. Extend an existing tool with a parameter when the feature is a variation of what it already does.
3. Send everything rare through `sheets_batch_update` (Phase 7).
4. Docstrings: one or two summary sentences, then only the parameters whose meaning is not obvious from the name and type. No `Args:` block that repeats types. No `Returns:` line. Put allowed values in `Literal` types, not prose.
5. The first sentence of each grouped tool's docstring must list its actions in plain words ("Insert or delete rows, columns or cells, merge, unmerge, freeze, hide, resize, group"), so ToolSearch keyword matching finds it.
6. Replies are short plain text. Never return raw API JSON unless the caller asked for it.
7. Keep `user_google_email` required on every tool. Brandon uses more than one Google account.

### 2.4 Budget

- Target after all phases: total Sheets schema size no more than 7,500 tokens (about 30,000 characters of JSON).
- Phase 1 adds a test that enforces this. If a phase pushes the total over budget, trim before merging; do not raise the limit without a written reason in this file.

## 3. Tool design

Final tool list (existing tools not listed stay as they are, apart from docstring trimming):

Expanded
- `read_sheet_values`
- `modify_sheet_values`
- `format_sheet_range`

New
- `get_sheet_details`
- `edit_sheet_structure`
- `transform_sheet_data`
- `set_data_validation`
- `manage_sheet_objects`
- `sheets_batch_update`

### 3.1 `read_sheet_values` (expanded)

New parameters:
- `ranges: Optional[list[str]]`: read several ranges with `values.batchGet`. Mutually exclusive with `range_name`.
- `render: Literal["formatted", "raw", "formula"] = "formatted"`: maps to `FORMATTED_VALUE`, `UNFORMATTED_VALUE`, `FORMULA`.
- `start_row: int = 1` and `max_rows: int = 50`: which rows of the result to print. The reply ends with "Rows X to Y of Z. Use start_row=N for more." when rows remain.

Keep: `range_name`, `include_hyperlinks`. Error-detail and hyperlink lookups keep working for each range.

### 3.2 `modify_sheet_values` (expanded)

New parameters:
- `mode: Literal["write", "append", "clear"] = "write"`.
  - `append` uses `values.append` with `insertDataOption=INSERT_ROWS`. The reply gives the range actually written (`updates.updatedRange`).
- `clear_what: Literal["values", "formats", "notes", "all"] = "values"` (only with `mode="clear"`).
  - `values` uses `values.clear`. The others use a `batchUpdate` `updateCells` with `fields` set to `userEnteredFormat`, `note`, or `*`, and no row data.
- `data: Optional[list[dict]]`: list of `{"range": "...", "values": [[...]]}` for `values.batchUpdate`. Mutually exclusive with `range_name`/`values`.

Keep `clear_values` working as an alias for `mode="clear"` so existing skills (crm, timesheet, tiller) don't break. Mark it deprecated in a code comment only, not in the docstring.

### 3.3 `format_sheet_range` (expanded)

New parameters:
- `font_family: Optional[str]`
- `underline: Optional[bool]`
- `strikethrough: Optional[bool]`
- `clear_format: bool = False`: resets `userEnteredFormat` on the range before applying anything else.
- `borders: Optional[str]`: compact spec, comma-separated `side:style[:#hex]` items. Sides: `top`, `bottom`, `left`, `right`, `inner_horizontal`, `inner_vertical`, plus shorthands `outer`, `inner`, `all`, `none`. Styles: `solid`, `solid_medium`, `solid_thick`, `dashed`, `dotted`, `double`, `none`. Example: `"outer:solid_medium,inner:dotted:#999999"`. Parsed into one `updateBorders` request.
- `rich_text: Optional[list[dict]]`: for a single cell, a list of `{"text": "...", "bold": true, "italic": ..., "color": "#hex", "link": "https://..."}` runs. Builds `updateCells` with `userEnteredValue.stringValue` and `textFormatRuns`. Fails with a clear error if `range_name` is more than one cell.

All requests from one call go in one `batchUpdate`.

### 3.4 `get_sheet_details` (new, read-only)

Signature:
- `spreadsheet_id`, `sheet_name: Optional[str]` (default: all tabs for sheet-level items, first tab for cell-level items).
- `range_name: Optional[str]`: required when `include` asks for cell-level items.
- `include: list[Literal["sheet", "merges", "formats", "notes", "validation", "named_ranges", "protected", "filters", "charts", "tables", "banding", "groups"]] = ["sheet"]`.

Behavior:
- Builds the narrowest `fields` mask for what was asked. Uses `includeGridData` only for `formats`, `notes`, `validation`, and only with a range.
- Caps cell-level output at 500 cells, like the hyperlink cap (`MAX_HYPERLINK_FETCH_CELLS`). Says so when the cap is hit.
- Output is compact text, one line per item, A1 notation, colors as hex. Reuse `_grid_range_to_a1` and `_color_to_hex` from `sheets_helpers.py`.
- `sheet` covers: title, ID, index, size, frozen rows and columns, hidden, tab color, right-to-left, hidden row and column ranges.
- Cell `formats` lists only cells whose format differs from the sheet default, grouped into ranges where neighbors match.

### 3.5 `edit_sheet_structure` (new)

Signature:
- `spreadsheet_id`
- `operation: Literal[...]` (list below)
- `range_name: Optional[str]`: A1 range. Row-only (`"Data!5:7"`) or column-only (`"Data!C:E"`) ranges for dimension operations.
- `count: Optional[int]`, `size: Optional[int]` (pixels), `destination: Optional[str]`, `inherit_from_before: bool = True`, `shift: Optional[Literal["rows", "columns"]]`, `merge_type: Literal["all", "rows", "columns"] = "all"`, `value: Optional[str]` (for tab color, title, locale, time zone, recalculation).

Operations and the requests they send:
- `insert_rows`, `insert_columns`: `insertDimension`. `range_name` gives the position and count, for example `"Data!5:7"` inserts 3 rows before row 5. `count` alone with `sheet_name` at the end uses `appendDimension`.
- `delete_rows`, `delete_columns`: `deleteDimension`.
- `insert_cells`: `insertRange` with `shiftDimension` from `shift` (default `rows`).
- `delete_cells`: `deleteRange` with `shiftDimension` from `shift` (default `rows`).
- `merge`: `mergeCells` with `MERGE_ALL`, `MERGE_ROWS`, or `MERGE_COLUMNS`.
- `unmerge`: `unmergeCells`.
- `move_rows`, `move_columns`: `moveDimension`. `destination` is the row number or column letter to move before.
- `resize`: `updateDimensionProperties` with `pixelSize` = `size`.
- `auto_fit`: `autoResizeDimensions`.
- `hide`, `unhide`: `updateDimensionProperties` with `hiddenByUser`.
- `freeze`: `updateSheetProperties` with `gridProperties.frozenRowCount` / `frozenColumnCount`. `range_name` like `"Data!1:2"` freezes 2 rows; `"Data!A:B"` freezes 2 columns; `count=0` with a row or column range unfreezes.
- `group`, `ungroup`: `addDimensionGroup`, `deleteDimensionGroup`.
- `collapse`, `expand`: `updateDimensionGroup` with `collapsed`.
- `tab_color`: `updateSheetProperties` `tabColorStyle` from hex `value`.
- `hide_tab`, `unhide_tab`: `updateSheetProperties` `hidden`.
- `set_spreadsheet_title`, `set_locale`, `set_time_zone`, `set_recalc`: `updateSpreadsheetProperties` with `title`, `locale`, `timeZone`, `autoRecalc` (`ON_CHANGE`, `MINUTE`, `HOUR`).

Validation: each operation checks that it got the arguments it needs and that the range has the right shape (rows-only, columns-only, or cells). Raise `UserInputError` with a one-line fix.

### 3.6 `transform_sheet_data` (new)

Signature:
- `spreadsheet_id`
- `operation: Literal["copy", "cut", "find_replace", "sort", "shuffle", "trim", "dedupe", "autofill", "text_to_columns", "paste_data"]`
- `range_name: Optional[str]` (source or target range)
- `destination: Optional[str]`
- `paste_type: Literal["all", "values", "formats", "formulas", "no_borders", "validation", "conditional"] = "all"` (maps to `PASTE_NORMAL`, `PASTE_VALUES`, `PASTE_FORMAT`, `PASTE_FORMULA`, `PASTE_NO_BORDERS`, `PASTE_DATA_VALIDATION`, `PASTE_CONDITIONAL_FORMATTING`)
- `transpose: bool = False`
- `find`, `replace`, `match_case: bool = False`, `whole_cell: bool = False`, `use_regex: bool = False`, `include_formulas: bool = False`, `scope: Literal["range", "sheet", "all"] = "range"`
- `sort_by: Optional[list[str]]`: items like `"B"`, `"-C"` (minus means descending)
- `columns: Optional[list[str]]`: dedupe comparison columns
- `delimiter: Optional[str]`: `","`, `";"`, `"."`, `" "`, `"auto"`, or a custom string
- `data: Optional[str]`: text for `paste_data`; `html: bool = False`

Operations:
- `copy`: `copyPaste` with `pasteType` and `pasteOrientation` (`TRANSPOSE` when `transpose`). This covers "copy formatting along with values".
- `cut`: `cutPaste`.
- `find_replace`: `findReplace` with `range`, `sheetId`, or `allSheets` from `scope`. Reply reports `occurrencesChanged`, `rowsChanged`, `sheetsChanged`.
- `sort`: `sortRange` with `sortSpecs`.
- `shuffle`: `randomizeRange`.
- `trim`: `trimWhitespace`. Reply reports `cellsChangedCount`.
- `dedupe`: `deleteDuplicates` with `comparisonColumns`. Reply reports `duplicateRowsRemovedCount`.
- `autofill`: `autoFill` with `sourceAndDestination` (source = `range_name`, fill to `destination`).
- `text_to_columns`: `textToColumns`.
- `paste_data`: `pasteData` at the top-left of `range_name`, with `delimiter` or `html`.

### 3.7 `set_data_validation` (new)

Signature:
- `spreadsheet_id`, `range_name`
- `rule: Literal["list", "range_list", "checkbox", "number", "date", "text", "email", "url", "formula", "clear"]`
- `values: Optional[list[str]]` (list items, bounds, or a formula)
- `operator: Optional[str]` (for number/date/text: `between`, `greater`, `less`, `equal`, `contains`, `before`, `after`, and so on; map to `ConditionType`)
- `strict: bool = True`, `show_dropdown: bool = True`, `help_text: Optional[str]`

Sends one `setDataValidation`. `clear` sends it with no `rule`. `checkbox` with two `values` sets custom checked/unchecked values.

### 3.8 `manage_sheet_objects` (new)

Signature:
- `spreadsheet_id`
- `object_type: Literal["named_range", "protected_range", "banding", "basic_filter", "filter_view", "table"]`
- `action: Literal["add", "update", "delete", "duplicate"]`
- `range_name: Optional[str]`, `name: Optional[str]`, `object_id: Optional[str]` (numeric IDs passed as strings; named ranges use string IDs)
- `options: Optional[dict]`: object-specific settings, documented in one sentence each in the docstring:
  - protected_range: `editors` (emails), `warning_only`, `description`
  - banding: `header_color`, `first_color`, `second_color`, `footer_color` (hex)
  - basic_filter / filter_view: `sort_by` (same format as 3.6), `criteria` (`{"C": {"hidden": ["x"]}}` or `{"C": {"condition": "NUMBER_GREATER", "values": ["5"]}}`)
  - table: `columns` (`[{"name": "...", "type": "TEXT|DOUBLE|CURRENCY|PERCENT|DATE|TIME|DATE_TIME|BOOLEAN|DROPDOWN"}]`)

Request mapping:
- named_range: `addNamedRange`, `updateNamedRange`, `deleteNamedRange`
- protected_range: `addProtectedRange`, `updateProtectedRange`, `deleteProtectedRange`
- banding: `addBanding`, `updateBanding`, `deleteBanding`
- basic_filter: `setBasicFilter` (add/update), `clearBasicFilter` (delete)
- filter_view: `addFilterView`, `updateFilterView`, `deleteFilterView`, `duplicateFilterView`
- table: `addTable`, `updateTable`, `deleteTable`

Replies include the new object's ID so later calls can update or delete it.

### 3.9 `sheets_batch_update` (new, catch-all)

Signature:
- `spreadsheet_id`
- `requests: list[dict] | str` (JSON string accepted, like `modify_sheet_values`)
- `include_replies: bool = False`

Behavior:
- Runs every request through `resolve_a1_in_requests` (section 4.1) and sends one `batchUpdate`.
- Without `include_replies`, returns one line per request: its type and any ID it created. With it, returns the replies as compact JSON.
- Docstring (keep it short): "Send raw Sheets API batchUpdate requests for anything the other Sheets tools don't cover (charts, pivot tables, slicers, filter views, data sources, developer metadata, embedded objects, comments). Anywhere a GridRange is expected you may pass an A1 string like "Tab!A1:C5"; anywhere a sheetId is expected you may pass {"sheet": "Tab"}."

## 4. Shared code

### 4.1 `gsheets/a1_resolver.py` (new)

- `async def load_sheet_index(service, spreadsheet_id) -> SheetIndex`: one `spreadsheets.get` with `fields="sheets(properties(sheetId,title,index,gridProperties))"`. Gives name to ID, ID to name, grid sizes, first sheet.
- `def a1_to_grid_range(a1: str, index) -> dict`: wraps the existing `_parse_a1_range` in `sheets_helpers.py`. Must handle full rows (`"5:7"`), full columns (`"C:E"`), single cells, and quoted tab names with spaces or apostrophes. Add tests for each.
- `def a1_to_dimension_range(a1: str, index) -> dict`: `{"sheetId", "dimension": "ROWS"|"COLUMNS", "startIndex", "endIndex"}`. Errors if the range is not rows-only or columns-only.
- `def resolve_a1_in_requests(requests: list[dict], index) -> list[dict]`: walks each request recursively. Replaces:
  - a string value under keys that hold a GridRange (`range`, `ranges` items, `source`, `destination`, `sourceAndDestination.source`, `cell` targets for `pasteData.coordinate` / `updateCells.start`) with the GridRange or GridCoordinate;
  - any `{"sheet": "Tab"}` object, or a string under `sheetId`, with the numeric sheet ID.
  - Keep the list of GridRange keys in one constant with a comment linking to the API reference, so it is easy to extend.
- Every new tool uses this module. Nothing new calls `_parse_a1_range` directly.

### 4.2 `gsheets/sheets_edit_tools.py` (new)

- Holds the new tools from 3.4 through 3.9. Each tool is a thin `@server.tool()` wrapper around a `_..._impl` function that takes `service` and returns text, matching the pattern in `sheets_tools.py` (`_rename_sheet_impl` and so on). Tests call the `_impl` functions.
- Decorators, in this order, as the existing tools do:
  - `@server.tool()`
  - `@handle_http_errors("<name>", service_type="sheets")` (add `is_read_only=True` for `get_sheet_details`)
  - `@require_google_service("sheets", "sheets_write")` (or `"sheets_read"`)
- Registration: `main.py` loads Sheets with `import_module("gsheets.sheets_tools")`, and `fastmcp_server.py` also imports Sheets. Add `from gsheets import sheets_edit_tools  # noqa: F401` at the bottom of `sheets_tools.py` so both entry points register the new tools without touching `main.py`. Check `fastmcp_server.py` after the change and confirm the new tools appear.
- Add the new names to `gsheets/__init__.py` `__all__`.
- Keeping new code in a new file limits merge conflicts with the original upstream project (taylorwilsdon/google_workspace_mcp).

### 4.3 `core/tool_tiers.yaml`

Add under `sheets:`
- `core`: (no change; `read_sheet_values` and `modify_sheet_values` are already there)
- `extended`: `edit_sheet_structure`, `transform_sheet_data`, `get_sheet_details`, `set_data_validation`
- `complete`: `manage_sheet_objects`, `sheets_batch_update`
- Also add the conditional formatting tools if they are still missing from the file.

The current launch command (in `~/.claude.json`, server `workspace-mcp`) has no `--tool-tier`, so all tiers load. Leave it that way unless Brandon asks.

### 4.4 OAuth scopes

The existing `sheets_write` scope (`https://www.googleapis.com/auth/spreadsheets`) covers every request in this plan. No new scopes. Data source requests (BigQuery) also need BigQuery access on the account; `sheets_batch_update` should pass the API's error through unchanged if it is missing.

## 5. Phases

Each phase is one branch, one PR to the fork, merged before the next starts. Branch names are given. After each merge, restart the MCP server (`/mcp` reconnect in Claude Code) and run the live check.

### Phase 1: Measurement and docstring trimming
Branch: `sheets/phase1-budget`

- [x] Write `scripts/measure_tool_schemas.py`. Start the server over stdio with the `fastmcp` or `mcp` Python client, call `list_tools`, print each tool's name and JSON schema size in characters and estimated tokens (characters / 4), sorted, with a total per service. Note: importing `core.server` and calling `server.list_tools()` directly hung on 2026-12-01, so go through a real client session.
- [x] Add `tests/gsheets/test_schema_budget.py`: builds the Sheets tool schemas in-process (or with the stdio client if in-process hangs), fails if the total exceeds 30,000 characters. Print the current total in the failure message.
- [x] Trim docstrings on all 17 existing Sheets tools to the rules in 2.3. Record the before and after totals in section 7 of this file.
- [x] Check that nothing in the skills folder (`~/.claude/skills`) relies on docstring text. Search for tool names there and read each hit.
- [x] Live check: run `list_spreadsheets`, `read_sheet_values`, `format_sheet_range` once each.

### Phase 2: Reading and writing
Branch: `sheets/phase2-values`

- [x] `a1_resolver.py` with `load_sheet_index` and `a1_to_grid_range` (needed by `clear_what`), plus tests.
- [x] `read_sheet_values`: `ranges`, `render`, `start_row`, `max_rows` (3.1).
- [x] `modify_sheet_values`: `mode`, `clear_what`, `data`, `clear_values` alias (3.2).
- [x] Tests: one per new parameter, plus: formula render returns `=SUM(...)`; append reply shows the actual range; batchGet with two tabs; paging message text; `clear_values=True` still works.
- [x] Live check on a scratch spreadsheet: write a formula, read it back with each render mode, append two rows, clear formats only.

### Phase 3: Structure
Branch: `sheets/phase3-structure`

- [x] `a1_to_dimension_range` and tests.
- [x] `sheets_edit_tools.py` created, registered (4.2), `edit_sheet_structure` with every operation in 3.5.
- [x] Tests: one per operation checking the exact request body; argument-shape errors for at least insert_rows with a cell range, merge with a single cell, freeze with a cell range.
- [x] tool_tiers.yaml entry.
- [x] Live check: insert 3 rows, delete them, insert cells shifting right, merge and unmerge, freeze 1 row, hide and unhide a column, group and collapse rows, set a tab color.

### Phase 4: Data operations
Branch: `sheets/phase4-transform`

- [x] `transform_sheet_data` with every operation in 3.6.
- [x] Tests: one per operation; `copy` with each `paste_type`; `find_replace` with each `scope`; `sort_by` parsing of `"-C"`.
- [x] tool_tiers.yaml entry.
- [x] Live check: copy a formatted block with `paste_type="all"` and confirm formats came across (use `get_sheet_details` if Phase 6 is done, otherwise a read with Apps Script or a manual look); sort; find and replace; remove duplicates.

### Phase 5: Formatting and validation
Branch: `sheets/phase5-format`

- [x] `format_sheet_range` additions (3.3), including the border spec parser with its own tests (every side, every style, shorthands, bad input).
- [x] `rich_text` with tests (single cell only, links, colors).
- [x] `set_data_validation` (3.7) with one test per rule.
- [x] tool_tiers.yaml entry.
- [x] Live check: borders on a block, a cell with a bold word and a link, a dropdown list, checkboxes, then clear validation.

### Phase 6: Details and objects
Branch: `sheets/phase6-objects`

- [x] `get_sheet_details` (3.4) with tests for each `include` value and the 500-cell cap.
- [x] `manage_sheet_objects` (3.8) with one test per object type and action.
- [x] tool_tiers.yaml entries.
- [x] Live check: add a named range, a protected range (warning only), banding, a basic filter, a filter view, a table; read them all back with `get_sheet_details`; delete them.

### Phase 7: Catch-all
Branch: `sheets/phase7-batch`

- [x] `resolve_a1_in_requests` with tests: nested GridRanges, `{"sheet": "Tab"}`, string sheetId, unknown tab error, requests that already use numeric IDs pass through unchanged.
- [x] `sheets_batch_update` (3.9).
- [x] tool_tiers.yaml entry.
- [x] Live check: add a column chart from A1 ranges, add a pivot table with `updateCells`, add a slicer, delete the chart by ID, add and delete developer metadata, delete a comment.

### Phase 8: Wrap-up
Branch: `sheets/phase8-wrapup`

- [x] Run `scripts/measure_tool_schemas.py`; record final totals in section 7; confirm the budget test passes.
- [x] Update `README.md` Sheets tool list (short entries).
- [x] Update the memory or skills that describe Sheets limits, if any mention "can't insert rows" or similar. Search `~/.claude/skills` and `~/.claude/projects/C--Users-brandon/memory` for Sheets workarounds that use Apps Script and note which can now use the tools instead. Do not rewrite skills without asking Brandon.
- [x] Full test run: `.venv/Scripts/python.exe -m pytest tests/gsheets -q`.
- [ ] Delete this plan (section 8).

## 6. Test spreadsheet and safety

- Create one scratch spreadsheet per phase with `create_spreadsheet`, titled `MCP test - phase N - delete me`, on the XR Navigation account. Delete it from Drive at the end of the phase.
- Never run live checks against real sheets (CRM, timesheets, Tiller).
- Destructive operations (`delete_rows`, `delete_columns`, `delete_cells`, `dedupe`, `find_replace` with `scope="all"`, `cut`) must say in their reply exactly what was removed or changed, so a mistake is visible right away.

## 7. Measurements log

- 2026-12-01 baseline (estimated from 5 loaded schemas): about 6,000 tokens for 17 Sheets tools.
- After Phase 1 (measured with `scripts/measure_tool_schemas.py`, 18 Sheets tools incl. 4 comment tools; `start_google_auth` excluded): before 17,667 chars (~4,416 tokens), after 13,091 chars (~3,272 tokens). Trimmed 11 tools; `read_sheet_values`, `modify_sheet_values` and `format_sheet_range` left for Phases 2 and 5; the comment tools in `core/comments.py` were already one line.
- After Phase 8: 24 Sheets tools (incl. 4 comment tools), 22,210 chars (~5,552 tokens), under the 30,000-char budget. Net change from the measured baseline: +4,543 chars (~1,136 tokens) for 6 new tools and 3 expanded ones.

## 8. Deleting this plan

When every box in section 5 is checked, delete this file and commit, from the fork folder.

Bash (Git Bash):

```bash
cd /c/Users/brandon/.claude/mcp/google_workspace_mcp && git rm SHEETS_COVERAGE_PLAN.md && git commit -m "Remove completed Sheets coverage plan" && git push
```

PowerShell:

```powershell
Set-Location C:\Users\brandon\.claude\mcp\google_workspace_mcp; git rm SHEETS_COVERAGE_PLAN.md; git commit -m "Remove completed Sheets coverage plan"; git push
```

If the file was never committed, use `rm SHEETS_COVERAGE_PLAN.md` (Bash) or `Remove-Item SHEETS_COVERAGE_PLAN.md` (PowerShell) instead.
