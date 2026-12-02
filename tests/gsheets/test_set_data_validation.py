"""Tests for set_data_validation (Phase 5)."""

from unittest.mock import Mock

import pytest

from core.utils import UserInputError
from gsheets.sheets_validation_tools import _set_data_validation_impl


def make_service():
    svc = Mock()
    svc.spreadsheets().get().execute = Mock(
        return_value={
            "sheets": [
                {"properties": {"sheetId": 0, "title": "Sheet1"}},
                {"properties": {"sheetId": 42, "title": "My Lists"}},
            ]
        }
    )
    svc.spreadsheets().batchUpdate().execute = Mock(return_value={})
    svc.spreadsheets().batchUpdate.reset_mock()
    return svc


def sent(svc):
    assert svc.spreadsheets().batchUpdate.call_count == 1
    reqs = svc.spreadsheets().batchUpdate.call_args[1]["body"]["requests"]
    assert len(reqs) == 1
    return reqs[0]["setDataValidation"]


async def run(svc, rule, range_name="Sheet1!A2:A10", **kw):
    return await _set_data_validation_impl(svc, "sid", range_name, rule, **kw)


@pytest.mark.asyncio
async def test_list():
    svc = make_service()
    msg = await run(svc, "list", values=["Yes", "No", "Maybe"], help_text="Pick one")
    req = sent(svc)
    assert req["range"] == {
        "sheetId": 0,
        "startRowIndex": 1,
        "endRowIndex": 10,
        "startColumnIndex": 0,
        "endColumnIndex": 1,
    }
    rule = req["rule"]
    assert rule["condition"] == {
        "type": "ONE_OF_LIST",
        "values": [{"userEnteredValue": v} for v in ("Yes", "No", "Maybe")],
    }
    assert rule["strict"] is True
    assert rule["showCustomUi"] is True
    assert rule["inputMessage"] == "Pick one"
    assert "dropdown list (3 items)" in msg


@pytest.mark.asyncio
async def test_list_not_strict_no_dropdown():
    svc = make_service()
    msg = await run(svc, "list", values=["a"], strict=False, show_dropdown=False)
    rule = sent(svc)["rule"]
    assert rule["strict"] is False
    assert rule["showCustomUi"] is False
    assert "warns on" in msg


@pytest.mark.asyncio
async def test_range_list_with_quoted_tab():
    svc = make_service()
    await run(svc, "range_list", values=["'My Lists'!A1:A9"])
    cond = sent(svc)["rule"]["condition"]
    assert cond == {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": "='My Lists'!A1:A9"}]}


@pytest.mark.asyncio
async def test_range_list_without_tab_uses_target_tab():
    svc = make_service()
    await run(svc, "range_list", range_name="'My Lists'!C1:C5", values=["=A1:A9"])
    req = sent(svc)
    assert req["range"]["sheetId"] == 42
    assert req["rule"]["condition"]["values"][0]["userEnteredValue"] == "='My Lists'!A1:A9"


@pytest.mark.asyncio
async def test_checkbox_default():
    svc = make_service()
    msg = await run(svc, "checkbox")
    rule = sent(svc)["rule"]
    assert rule["condition"] == {"type": "BOOLEAN"}
    assert "showCustomUi" not in rule
    assert "checkbox" in msg


@pytest.mark.asyncio
async def test_checkbox_custom_values():
    svc = make_service()
    await run(svc, "checkbox", values=["Done", "Open"])
    assert sent(svc)["rule"]["condition"] == {
        "type": "BOOLEAN",
        "values": [{"userEnteredValue": "Done"}, {"userEnteredValue": "Open"}],
    }


@pytest.mark.asyncio
async def test_number_between_default_operator():
    svc = make_service()
    msg = await run(svc, "number", values=["1", "10"])
    cond = sent(svc)["rule"]["condition"]
    assert cond["type"] == "NUMBER_BETWEEN"
    assert [v["userEnteredValue"] for v in cond["values"]] == ["1", "10"]
    assert "number between 1 and 10" in msg


@pytest.mark.parametrize(
    "op,ctype",
    [
        ("greater", "NUMBER_GREATER"),
        ("greater_or_equal", "NUMBER_GREATER_THAN_EQ"),
        ("less", "NUMBER_LESS"),
        ("less_or_equal", "NUMBER_LESS_THAN_EQ"),
        ("equal", "NUMBER_EQ"),
        ("not_equal", "NUMBER_NOT_EQ"),
    ],
)
@pytest.mark.asyncio
async def test_number_single_value_operators(op, ctype):
    svc = make_service()
    await run(svc, "number", values=["5"], operator=op)
    assert sent(svc)["rule"]["condition"]["type"] == ctype


@pytest.mark.asyncio
async def test_number_not_between():
    svc = make_service()
    await run(svc, "number", values=["0", "5"], operator="not_between")
    assert sent(svc)["rule"]["condition"]["type"] == "NUMBER_NOT_BETWEEN"


@pytest.mark.parametrize(
    "op,vals,ctype",
    [
        ("before", ["2026-01-01"], "DATE_BEFORE"),
        ("after", ["2026-01-01"], "DATE_AFTER"),
        ("on_or_before", ["2026-01-01"], "DATE_ON_OR_BEFORE"),
        ("on_or_after", ["2026-01-01"], "DATE_ON_OR_AFTER"),
        ("equal", ["2026-01-01"], "DATE_EQ"),
        ("between", ["2026-01-01", "2026-12-31"], "DATE_BETWEEN"),
        ("not_between", ["2026-01-01", "2026-12-31"], "DATE_NOT_BETWEEN"),
        ("is_valid", [], "DATE_IS_VALID"),
    ],
)
@pytest.mark.asyncio
async def test_date_operators(op, vals, ctype):
    svc = make_service()
    await run(svc, "date", values=vals, operator=op)
    cond = sent(svc)["rule"]["condition"]
    assert cond["type"] == ctype
    assert len(cond.get("values", [])) == len(vals)


@pytest.mark.parametrize(
    "op,ctype",
    [(None, "TEXT_CONTAINS"), ("contains", "TEXT_CONTAINS"),
     ("not_contains", "TEXT_NOT_CONTAINS"), ("equal", "TEXT_EQ")],
)
@pytest.mark.asyncio
async def test_text_operators(op, ctype):
    svc = make_service()
    await run(svc, "text", values=["abc"], operator=op)
    assert sent(svc)["rule"]["condition"] == {"type": ctype, "values": [{"userEnteredValue": "abc"}]}


@pytest.mark.asyncio
async def test_email():
    svc = make_service()
    await run(svc, "email")
    assert sent(svc)["rule"]["condition"] == {"type": "TEXT_IS_EMAIL"}


@pytest.mark.asyncio
async def test_url():
    svc = make_service()
    await run(svc, "url")
    assert sent(svc)["rule"]["condition"] == {"type": "TEXT_IS_URL"}


@pytest.mark.asyncio
async def test_formula_adds_equals():
    svc = make_service()
    await run(svc, "formula", values=["A2>0"])
    assert sent(svc)["rule"]["condition"] == {
        "type": "CUSTOM_FORMULA",
        "values": [{"userEnteredValue": "=A2>0"}],
    }


@pytest.mark.asyncio
async def test_clear_sends_no_rule():
    svc = make_service()
    msg = await run(svc, "clear", range_name="B:B")
    req = sent(svc)
    assert "rule" not in req
    assert req["range"] == {"sheetId": 0, "startColumnIndex": 1, "endColumnIndex": 2}
    assert msg.startswith("Cleared data validation")


@pytest.mark.parametrize(
    "rule,kw,match",
    [
        ("list", {}, "dropdown items"),
        ("range_list", {}, "exactly one value"),
        ("range_list", {"values": ["A1:A2", "B1:B2"]}, "exactly one value"),
        ("checkbox", {"values": ["a", "b", "c"]}, "checkbox"),
        ("number", {"values": ["5"]}, "needs an operator"),
        ("number", {"values": ["5"], "operator": "contains"}, "not valid"),
        ("number", {"values": ["5"], "operator": "between"}, "needs 2 value"),
        ("date", {"values": ["x", "y"], "operator": "before"}, "needs 1 value"),
        ("text", {"values": ["x"], "operator": "greater"}, "not valid"),
        ("formula", {}, "exactly one value"),
        ("bogus", {}, "rule must be one of"),
    ],
)
@pytest.mark.asyncio
async def test_errors(rule, kw, match):
    svc = make_service()
    with pytest.raises(UserInputError, match=match):
        await run(svc, rule, **kw)
    assert svc.spreadsheets().batchUpdate.call_count == 0


@pytest.mark.asyncio
async def test_unknown_tab():
    svc = make_service()
    with pytest.raises(UserInputError, match="not found"):
        await run(svc, "email", range_name="Nope!A1")
