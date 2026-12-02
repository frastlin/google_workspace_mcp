# Plan: copy tabs between spreadsheets (`copy_sheet_to_spreadsheet`)

Delete this file when the work is merged:

```
git rm COPY_TAB_PLAN.md && git commit -m "Remove completed copy-tab plan"
```

## Goal

Copy one or more tabs (or, for values, a range) from one spreadsheet into
another existing spreadsheet, with no cell data passing through the model.
Fidelity is either **perfect** or **values only**. Nothing in between.
Copying a whole file into a new file is already covered by `copy_drive_file`.

## What Google offers (checked against the API and live on scratch files, 2026-12-02)

- `spreadsheets.sheets.copyTo` copies one tab into another file. Body is only
  `destinationSpreadsheetId`; the copy is named "Copy of X" (in the
  destination's language, e.g. "Kopie von X") and goes at the end.
- Live tests showed copyTo keeps: values, formulas, number formats,
  formatting, notes, hyperlinks, column widths, hidden rows, frozen rows, tab
  color, merges, banding, basic filter, filter views, conditional formats,
  data validation, row groups, developer metadata, charts, pivot tables,
  slicers, tables (renamed with a suffix on clash), and self-references
  (rewritten to the new tab name).
- copyTo loses or changes:
  1. Protected ranges: dropped.
  2. Named ranges: become tab-scoped ("'Copy of X'!NR"); formulas in the
     copy are rewritten to `X!NR`. `updateNamedRange` cannot rename them
     back (silently ignored). Delete + add works.
  3. Formulas pointing at other tabs keep their text and show `#REF!`, or
     silently bind to a same-named tab already in the destination. Renaming
     a tab later does NOT heal `#REF!`; re-entering the formula does.
     References to named ranges on other tabs become `#REF!` text.
  4. Comments: not copied. Re-adding them would change author and date.
  5. Locale: formulas are translated to the destination locale. Formula text
     read from or written through the API is locale-specific (a `,`
     separator in a de_DE file is an error), so re-entered formulas must be
     in the destination's syntax.
  6. One unexplained Google 500 on a second copy of a feature-heavy tab.
- `copyPaste` (PASTE_VALUES) works within one file only.
- The google-api-python-client static discovery doc lacks
  `commentsViewMode`; append it to the request URI by hand.

## Tool

One new tool in `gsheets/sheets_copy_tools.py` (about 250 tokens; Sheets stays
under the 30,000-character budget):

```
copy_sheet_to_spreadsheet(spreadsheet_id, destination_spreadsheet_id,
    source, mode="perfect"|"values", destination=None, insert_index=None,
    replace_existing=False, references="refuse"|"copy"|"use_destination")
```

- `source`: a tab name, a list of tab names, or "*" for every tab. In values
  mode, also an A1 range.
- `destination`: new tab name (one source only). Values mode also accepts
  "Tab!B5" to write starting at a cell of an existing tab.

### Perfect mode: exact copy or nothing

1. Preflight: one source read (tabs, named and protected ranges, charts,
   slicers, comment anchors, every formula and validation rule), one light
   destination read (locale, tabs, named ranges). If replacing tabs, a second
   destination read of formulas and objects on the other tabs.
2. Refuse, with every reason listed and nothing copied, when:
   - a formula, validation rule or named range uses a tab that isn't being
     copied (unless `references="copy"`, which pulls those tabs in, or
     `"use_destination"`, which binds to the destination's tab and named
     range of the same name, which must exist);
   - a chart, pivot table or slicer uses another tab (not supported yet);
   - the tab has comments;
   - the tab is a data source (Connected Sheets) tab or uses one;
   - formulas must be re-entered and the two files' locales differ;
   - a target tab name exists (unless `replace_existing`);
   - a named range name already exists in the destination;
   - replacing a tab would break a destination chart, pivot table, slicer or
     named range on another tab.
3. `copyTo` each tab, retrying once on a 5xx.
4. One fix-up batch on the destination: delete replaced tabs; rename and
   position the copies; swap tab-scoped named ranges for file-wide ones;
   recreate protected ranges; re-enter formulas and validation rules that
   reference other copied tabs or named ranges; re-enter destination
   formulas that referenced a replaced tab.
5. If the fix-up batch fails, delete the copies (the batch is atomic, so a
   replaced tab is untouched).
6. Warnings only: IMPORTRANGE (destination may need "Allow access" once),
   INDIRECT (tab names inside it aren't checked), locale or time zone
   difference.

### Values mode: computed values plus number formats only

1. Server reads `effectiveValue` and `effectiveFormat.numberFormat` in row
   chunks, writes `userEnteredValue` + `userEnteredFormat.numberFormat` with
   `updateCells` in pieces of 1.5 MB or less. No re-parsing: "007", "=text",
   booleans and dates keep their exact value.
2. Errors are written as their text ("#N/A") and counted. LOADING values are
   re-read once.
3. Target: a new tab (sized like the source), an existing tab with
   `replace_existing` (cleared in place so other tabs' references survive),
   or a cell of an existing tab (rows are padded so the pasted area is fully
   overwritten). The tab grows if needed.

## Tests

- Unit (`tests/gsheets/test_copy_sheet_to_spreadsheet.py`): formula
  reference parsing; each refusal reason; references copy/use_destination;
  fix-up batch contents and order; rollback; multiple tabs and "*";
  replace; values conversion (numbers, strings, bools, dates, errors,
  leading zeros, "=" text); chunking; padding.
- Live (scratch "MCP test - ..." files only): a feature-heavy tab copied
  perfectly, a two-tab cross-reference copied with `references="copy"`,
  a replace that heals destination references, and a values copy.
- Schema budget test passes; ruff clean; README Sheets table updated.
