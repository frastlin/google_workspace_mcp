"""Tests for the Phase 5 format_sheet_range additions: font_family, underline,
strikethrough, clear_format, borders and rich_text."""

from unittest.mock import Mock

import pytest

from core.utils import UserInputError
from gsheets.sheets_tools import _format_sheet_range_impl


def make_service():
    svc = Mock()
    svc.spreadsheets().get().execute = Mock(
        return_value={"sheets": [{"properties": {"sheetId": 7, "title": "Data"}}]}
    )
    svc.spreadsheets().batchUpdate().execute = Mock(return_value={})
    svc.spreadsheets().batchUpdate.reset_mock()
    return svc


def sent_requests(svc):
    assert svc.spreadsheets().batchUpdate.call_count == 1
    return svc.spreadsheets().batchUpdate.call_args[1]["body"]["requests"]


async def run(svc, range_name="A1:B2", **kwargs):
    return await _format_sheet_range_impl(
        service=svc, spreadsheet_id="sid", range_name=range_name, **kwargs
    )


@pytest.mark.asyncio
async def test_font_family_underline_strikethrough():
    svc = make_service()
    result = await run(svc, font_family="Roboto Mono", underline=True, strikethrough=False)
    req = sent_requests(svc)
    assert len(req) == 1
    rc = req[0]["repeatCell"]
    tf = rc["cell"]["userEnteredFormat"]["textFormat"]
    assert tf == {"fontFamily": "Roboto Mono", "underline": True, "strikethrough": False}
    fields = rc["fields"].split(",")
    assert "userEnteredFormat.textFormat.fontFamily" in fields
    assert "userEnteredFormat.textFormat.underline" in fields
    assert "userEnteredFormat.textFormat.strikethrough" in fields
    assert rc["range"]["sheetId"] == 7
    assert "font Roboto Mono" in result["summary"]
    assert "no strikethrough" in result["summary"]


@pytest.mark.asyncio
async def test_clear_format_alone():
    svc = make_service()
    result = await run(svc, clear_format=True)
    req = sent_requests(svc)
    assert req == [
        {
            "repeatCell": {
                "range": {
                    "sheetId": 7,
                    "startRowIndex": 0,
                    "endRowIndex": 2,
                    "startColumnIndex": 0,
                    "endColumnIndex": 2,
                },
                "cell": {},
                "fields": "userEnteredFormat",
            }
        }
    ]
    assert "cleared" in result["summary"]


@pytest.mark.asyncio
async def test_clear_format_goes_first_and_single_batch():
    svc = make_service()
    await run(svc, clear_format=True, bold=True, borders="outer:solid")
    req = sent_requests(svc)
    assert [next(iter(r)) for r in req] == ["repeatCell", "repeatCell", "updateBorders"]
    assert req[0]["repeatCell"]["fields"] == "userEnteredFormat"
    assert req[1]["repeatCell"]["cell"]["userEnteredFormat"]["textFormat"]["bold"] is True


@pytest.mark.asyncio
async def test_borders_request():
    svc = make_service()
    result = await run(svc, borders="outer:solid_medium,inner:dotted:#999999")
    req = sent_requests(svc)
    assert len(req) == 1
    ub = req[0]["updateBorders"]
    assert ub["range"]["sheetId"] == 7
    assert ub["top"]["style"] == "SOLID_MEDIUM"
    assert ub["innerVertical"]["style"] == "DOTTED"
    assert "colorStyle" in ub["innerHorizontal"]
    assert "borders outer:solid_medium" in result["summary"]


@pytest.mark.asyncio
async def test_bad_border_spec_sends_nothing():
    svc = make_service()
    with pytest.raises(UserInputError):
        await run(svc, borders="outer:wavy")
    assert svc.spreadsheets().batchUpdate.call_count == 0


@pytest.mark.asyncio
async def test_rich_text_bold_word_and_link():
    svc = make_service()
    result = await run(
        svc,
        range_name="Data!B3",
        rich_text=[
            {"text": "See "},
            {"text": "bold", "bold": True},
            {"text": " and "},
            {"text": "docs", "link": "https://example.com", "color": "#1155CC", "underline": True},
        ],
    )
    req = sent_requests(svc)
    assert len(req) == 1
    uc = req[0]["updateCells"]
    assert uc["fields"] == "userEnteredValue,textFormatRuns"
    assert uc["range"] == {
        "sheetId": 7,
        "startRowIndex": 2,
        "endRowIndex": 3,
        "startColumnIndex": 1,
        "endColumnIndex": 2,
    }
    cell = uc["rows"][0]["values"][0]
    assert cell["userEnteredValue"] == {"stringValue": "See bold and docs"}
    runs = cell["textFormatRuns"]
    assert [r["startIndex"] for r in runs] == [0, 4, 8, 13]
    assert runs[0]["format"] == {}
    assert runs[1]["format"] == {"bold": True}
    link_fmt = runs[3]["format"]
    assert link_fmt["link"] == {"uri": "https://example.com"}
    assert link_fmt["underline"] is True
    assert link_fmt["foregroundColorStyle"]["rgbColor"]["blue"] == pytest.approx(0xCC / 255)
    assert "rich text (4 runs)" in result["summary"]


@pytest.mark.asyncio
async def test_rich_text_font_options_and_utf16_offsets():
    svc = make_service()
    await run(
        svc,
        range_name="C1",
        rich_text=[
            {"text": "\U0001F600 "},
            {"text": "x", "italic": True, "strikethrough": True, "font_family": "Arial", "font_size": 14},
        ],
    )
    runs = sent_requests(svc)[0]["updateCells"]["rows"][0]["values"][0]["textFormatRuns"]
    # The emoji is two UTF-16 code units, plus the space.
    assert runs[1]["startIndex"] == 3
    assert runs[1]["format"] == {
        "italic": True,
        "strikethrough": True,
        "fontFamily": "Arial",
        "fontSize": 14,
    }


@pytest.mark.asyncio
async def test_rich_text_with_cell_format_in_same_batch():
    svc = make_service()
    await run(svc, range_name="A1", background_color="#FFFF00", rich_text=[{"text": "hi"}])
    req = sent_requests(svc)
    assert [next(iter(r)) for r in req] == ["repeatCell", "updateCells"]


@pytest.mark.asyncio
@pytest.mark.parametrize("range_name", ["A1:B1", "A1:A2", "A:A", "3:3", "Data"])
async def test_rich_text_rejects_multi_cell(range_name):
    svc = make_service()
    with pytest.raises(UserInputError, match="single cell"):
        await run(svc, range_name=range_name, rich_text=[{"text": "x"}])
    assert svc.spreadsheets().batchUpdate.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runs",
    [
        [{"bold": True}],
        [{"text": 5}],
        ["plain string"],
        [{"text": "x", "colour": "#000000"}],
        [{"text": ""}],
        [{"text": "x", "color": "red"}],
    ],
)
async def test_rich_text_bad_runs(runs):
    svc = make_service()
    with pytest.raises(UserInputError):
        await run(svc, range_name="A1", rich_text=runs)


@pytest.mark.asyncio
async def test_no_options_still_rejected():
    svc = make_service()
    with pytest.raises(UserInputError, match="at least one formatting option"):
        await run(svc)
