"""
Unit tests for read_sheet_values / modify_sheet_values (Phase 2 parameters).
"""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gsheets.sheets_tools import _modify_sheet_values_impl, _read_sheet_values_impl

SHEETS_META = {
    "sheets": [
        {"properties": {"sheetId": 0, "title": "Sheet1"}},
        {"properties": {"sheetId": 123, "title": "Data"}},
    ]
}


def make_service():
    svc = Mock()
    svc.spreadsheets().get().execute = Mock(return_value=SHEETS_META)
    svc.spreadsheets().batchUpdate().execute = Mock(return_value={})
    return svc


def values_api(svc):
    return svc.spreadsheets().values()


# ---------------------------------------------------------------- read


@pytest.mark.asyncio
async def test_read_default_range_and_formatted_render():
    svc = make_service()
    values_api(svc).get().execute = Mock(
        return_value={"range": "Sheet1!A1:B2", "values": [["a", "b"], ["c"]]}
    )
    out = await _read_sheet_values_impl(svc, "sid")
    kwargs = values_api(svc).get.call_args[1]
    assert kwargs["range"] == "A1:Z1000"
    assert kwargs["valueRenderOption"] == "FORMATTED_VALUE"
    assert "Row  1: ['a', 'b']" in out
    assert "Row  2: ['c', '']" in out
    assert "Use start_row" not in out


@pytest.mark.asyncio
async def test_read_render_formula_returns_formula():
    svc = make_service()
    values_api(svc).get().execute = Mock(
        return_value={"range": "Sheet1!A3", "values": [["=SUM(A1:A2)"]]}
    )
    out = await _read_sheet_values_impl(
        svc, "sid", range_name="Sheet1!A3", render="formula"
    )
    assert values_api(svc).get.call_args[1]["valueRenderOption"] == "FORMULA"
    assert "=SUM(A1:A2)" in out


@pytest.mark.asyncio
async def test_read_render_raw():
    svc = make_service()
    values_api(svc).get().execute = Mock(
        return_value={"range": "Sheet1!A1", "values": [[1234.5]]}
    )
    out = await _read_sheet_values_impl(svc, "sid", range_name="A1", render="raw")
    assert values_api(svc).get.call_args[1]["valueRenderOption"] == "UNFORMATTED_VALUE"
    assert "1234.5" in out


@pytest.mark.asyncio
async def test_read_ranges_batch_get_two_tabs():
    svc = make_service()
    values_api(svc).batchGet().execute = Mock(
        return_value={
            "valueRanges": [
                {"range": "Sheet1!A1:A2", "values": [["x"], ["y"]]},
                {"range": "Data!B1", "values": [["z"]]},
            ]
        }
    )
    out = await _read_sheet_values_impl(
        svc, "sid", ranges=["Sheet1!A1:A2", "Data!B1"], render="formula"
    )
    kwargs = values_api(svc).batchGet.call_args[1]
    assert kwargs["ranges"] == ["Sheet1!A1:A2", "Data!B1"]
    assert kwargs["valueRenderOption"] == "FORMULA"
    assert "Sheet1!A1:A2" in out and "Data!B1" in out
    assert "['z']" in out and "['y']" in out


@pytest.mark.asyncio
async def test_read_ranges_and_range_name_mutually_exclusive():
    with pytest.raises(UserInputError):
        await _read_sheet_values_impl(
            make_service(), "sid", range_name="A1", ranges=["B1"]
        )


@pytest.mark.asyncio
async def test_read_paging_message_and_start_row():
    svc = make_service()
    rows = [[str(i)] for i in range(1, 121)]
    values_api(svc).get().execute = Mock(
        return_value={"range": "Sheet1!A1:A120", "values": rows}
    )
    out = await _read_sheet_values_impl(svc, "sid", range_name="A1:A120")
    assert "Rows 1 to 50 of 120. Use start_row=51 for more." in out
    assert "Row 51" not in out

    out = await _read_sheet_values_impl(
        svc, "sid", range_name="A1:A120", start_row=51, max_rows=50
    )
    assert "Row 51: ['51']" in out
    assert "Row 100: ['100']" in out
    assert "Rows 51 to 100 of 120. Use start_row=101 for more." in out

    out = await _read_sheet_values_impl(
        svc, "sid", range_name="A1:A120", start_row=101
    )
    assert "Row 120: ['120']" in out
    assert "Use start_row" not in out


@pytest.mark.asyncio
async def test_read_max_rows():
    svc = make_service()
    values_api(svc).get().execute = Mock(
        return_value={"range": "Sheet1!A1:A5", "values": [["1"], ["2"], ["3"], ["4"], ["5"]]}
    )
    out = await _read_sheet_values_impl(svc, "sid", range_name="A1:A5", max_rows=2)
    assert "Row  2: ['2']" in out and "Row  3" not in out
    assert "Rows 1 to 2 of 5. Use start_row=3 for more." in out


@pytest.mark.asyncio
async def test_read_empty_range():
    svc = make_service()
    values_api(svc).get().execute = Mock(return_value={"range": "Sheet1!A1"})
    out = await _read_sheet_values_impl(svc, "sid", range_name="A1")
    assert "No data found" in out


# ---------------------------------------------------------------- modify


@pytest.mark.asyncio
async def test_write_default_mode_uses_values_update():
    svc = make_service()
    values_api(svc).update().execute = Mock(
        return_value={"updatedCells": 2, "updatedRows": 1, "updatedColumns": 2}
    )
    out = await _modify_sheet_values_impl(
        svc, "sid", range_name="A1:B1", values='[["1", "=A1*2"]]'
    )
    kwargs = values_api(svc).update.call_args[1]
    assert kwargs["body"] == {"values": [["1", "=A1*2"]]}
    assert kwargs["valueInputOption"] == "USER_ENTERED"
    assert "Updated: 2 cells" in out


@pytest.mark.asyncio
async def test_clear_values_alias_still_works():
    svc = make_service()
    values_api(svc).clear().execute = Mock(return_value={"clearedRange": "Sheet1!A1:B2"})
    out = await _modify_sheet_values_impl(
        svc, "sid", range_name="A1:B2", clear_values=True
    )
    assert values_api(svc).clear.call_args[1]["range"] == "A1:B2"
    assert "cleared range 'Sheet1!A1:B2'" in out


@pytest.mark.asyncio
async def test_mode_clear_values():
    svc = make_service()
    values_api(svc).clear().execute = Mock(return_value={"clearedRange": "Data!A1"})
    svc.spreadsheets().batchUpdate.reset_mock()
    out = await _modify_sheet_values_impl(svc, "sid", range_name="Data!A1", mode="clear")
    assert "Data!A1" in out
    svc.spreadsheets().batchUpdate.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "clear_what,fields",
    [("formats", "userEnteredFormat"), ("notes", "note"), ("all", "*")],
)
async def test_clear_what_uses_update_cells(clear_what, fields):
    svc = make_service()
    out = await _modify_sheet_values_impl(
        svc, "sid", range_name="Data!B2:C3", mode="clear", clear_what=clear_what
    )
    body = svc.spreadsheets().batchUpdate.call_args[1]["body"]
    req = body["requests"][0]["updateCells"]
    assert req["fields"] == fields
    assert req["range"] == {
        "sheetId": 123,
        "startRowIndex": 1,
        "endRowIndex": 3,
        "startColumnIndex": 1,
        "endColumnIndex": 3,
    }
    assert "rows" not in req
    assert "Data!B2:C3" in out


@pytest.mark.asyncio
async def test_clear_what_requires_mode_clear():
    with pytest.raises(UserInputError):
        await _modify_sheet_values_impl(
            make_service(), "sid", range_name="A1", values=[["x"]], clear_what="formats"
        )


@pytest.mark.asyncio
async def test_append_reports_actual_range():
    svc = make_service()
    values_api(svc).append().execute = Mock(
        return_value={
            "tableRange": "Sheet1!A1:B4",
            "updates": {
                "updatedRange": "Sheet1!A5:B6",
                "updatedRows": 2,
                "updatedCells": 4,
            },
        }
    )
    out = await _modify_sheet_values_impl(
        svc, "sid", range_name="Sheet1!A1", values=[["a", "b"], ["c", "d"]], mode="append"
    )
    kwargs = values_api(svc).append.call_args[1]
    assert kwargs["insertDataOption"] == "INSERT_ROWS"
    assert kwargs["body"] == {"values": [["a", "b"], ["c", "d"]]}
    assert "Sheet1!A5:B6" in out
    assert "Appended 2 rows" in out


@pytest.mark.asyncio
async def test_append_with_clear_values_conflict():
    with pytest.raises(UserInputError):
        await _modify_sheet_values_impl(
            make_service(), "sid", range_name="A1", mode="append", clear_values=True
        )


@pytest.mark.asyncio
async def test_data_batch_update():
    svc = make_service()
    values_api(svc).batchUpdate().execute = Mock(
        return_value={
            "totalUpdatedCells": 3,
            "responses": [
                {"updatedRange": "Sheet1!A1:B1", "updatedCells": 2},
                {"updatedRange": "Data!C3", "updatedCells": 1},
            ],
        }
    )
    out = await _modify_sheet_values_impl(
        svc,
        "sid",
        data=[
            {"range": "Sheet1!A1:B1", "values": [["1", "2"]]},
            {"range": "Data!C3", "values": '[["x"]]'},
        ],
        value_input_option="RAW",
    )
    body = values_api(svc).batchUpdate.call_args[1]["body"]
    assert body["valueInputOption"] == "RAW"
    assert body["data"] == [
        {"range": "Sheet1!A1:B1", "values": [["1", "2"]]},
        {"range": "Data!C3", "values": [["x"]]},
    ]
    assert "Updated 3 cells in 2 ranges" in out
    assert "- Data!C3: 1 cells" in out


@pytest.mark.asyncio
async def test_data_mutually_exclusive_with_range_name():
    with pytest.raises(UserInputError):
        await _modify_sheet_values_impl(
            make_service(),
            "sid",
            range_name="A1",
            data=[{"range": "A1", "values": [["x"]]}],
        )


@pytest.mark.asyncio
async def test_data_mutually_exclusive_with_values():
    with pytest.raises(UserInputError):
        await _modify_sheet_values_impl(
            make_service(),
            "sid",
            values=[["y"]],
            data=[{"range": "A1", "values": [["x"]]}],
        )


@pytest.mark.asyncio
async def test_data_item_missing_values():
    with pytest.raises(UserInputError):
        await _modify_sheet_values_impl(make_service(), "sid", data=[{"range": "A1"}])


@pytest.mark.asyncio
async def test_write_requires_values():
    with pytest.raises(UserInputError):
        await _modify_sheet_values_impl(make_service(), "sid", range_name="A1")


@pytest.mark.asyncio
async def test_write_requires_range_name():
    with pytest.raises(UserInputError):
        await _modify_sheet_values_impl(make_service(), "sid", values=[["x"]])
