"""Tests for the sheets_batch_update tool (_sheets_batch_update_impl)."""

import json
import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gsheets.sheets_batch_tools import _sheets_batch_update_impl


def make_service(replies):
    svc = Mock()
    svc.spreadsheets().get().execute = Mock(
        return_value={"sheets": [
            {"properties": {"sheetId": 0, "title": "Sheet1"}},
            {"properties": {"sheetId": 77, "title": "Data"}},
        ]}
    )
    svc.spreadsheets().batchUpdate().execute = Mock(return_value={"replies": replies})
    svc.spreadsheets().get.reset_mock()
    svc.spreadsheets().batchUpdate.reset_mock()
    return svc


def sent_requests(svc):
    return svc.spreadsheets().batchUpdate.call_args.kwargs["body"]["requests"]


@pytest.mark.asyncio
async def test_json_string_input_is_resolved():
    svc = make_service([{}])
    reqs = json.dumps([{"repeatCell": {"range": "Data!A1:B2", "cell": {}, "fields": "*"}}])
    out = await _sheets_batch_update_impl(svc, "ssid", reqs)
    assert sent_requests(svc)[0]["repeatCell"]["range"]["sheetId"] == 77
    assert "1. repeatCell" in out
    svc.spreadsheets().get.assert_called_once()


@pytest.mark.asyncio
async def test_no_index_fetch_when_nothing_to_resolve():
    svc = make_service([{}])
    await _sheets_batch_update_impl(svc, "ssid", [{"deleteEmbeddedObject": {"objectId": 5}}])
    svc.spreadsheets().get.assert_not_called()
    assert sent_requests(svc) == [{"deleteEmbeddedObject": {"objectId": 5}}]


@pytest.mark.asyncio
async def test_reply_summary_lines():
    replies = [
        {"addChart": {"chart": {"chartId": 111, "position": {}}}},
        {"addSheet": {"properties": {"sheetId": 9, "title": "New"}}},
        {"addFilterView": {"filter": {"filterViewId": 222, "namedRangeId": "x"}}},
        {"createDeveloperMetadata": {"developerMetadata": {"metadataId": 333}}},
        {"addSlicer": {"slicer": {"slicerId": 444}}},
        {},
        {"deleteDuplicates": {"duplicatesRemovedCount": 3}},
        {"insertComment": {"commentThread": {"commentId": "c1"}}},
    ]
    reqs = [
        {"addChart": {"chart": {}}},
        {"addSheet": {"properties": {"title": "New"}}},
        {"addFilterView": {"filter": {}}},
        {"createDeveloperMetadata": {"developerMetadata": {}}},
        {"addSlicer": {"slicer": {}}},
        {"deleteEmbeddedObject": {"objectId": 111}},
        {"deleteDuplicates": {}},
        {"insertComment": {"content": "hi"}},
    ]
    out = await _sheets_batch_update_impl(make_service(replies), "ssid", reqs)
    lines = out.splitlines()
    assert lines[0] == "Ran 8 request(s) on spreadsheet ssid:"
    assert lines[1:] == [
        "1. addChart: chartId 111",
        "2. addSheet: sheetId 9 ('New')",
        "3. addFilterView: filterViewId 222",
        "4. createDeveloperMetadata: metadataId 333",
        "5. addSlicer: slicerId 444",
        "6. deleteEmbeddedObject",
        "7. deleteDuplicates: 3 duplicates removed",
        "8. insertComment: commentId c1",
    ]


@pytest.mark.asyncio
async def test_include_replies_returns_compact_json():
    replies = [{"addChart": {"chart": {"chartId": 1}}}]
    out = await _sheets_batch_update_impl(
        make_service(replies), "ssid", [{"addChart": {"chart": {}}}], include_replies=True
    )
    assert out == '[{"addChart":{"chart":{"chartId":1}}}]'


@pytest.mark.asyncio
async def test_bad_input_errors():
    svc = make_service([])
    with pytest.raises(UserInputError):
        await _sheets_batch_update_impl(svc, "ssid", "not json")
    with pytest.raises(UserInputError):
        await _sheets_batch_update_impl(svc, "ssid", [])
    with pytest.raises(UserInputError):
        await _sheets_batch_update_impl(svc, "ssid", [{"a": {}, "b": {}}])


def test_parse_requests_accepts_double_encoded_json():
    import json as _json
    from gsheets.sheets_batch_tools import _parse_requests

    reqs = [{"deleteSheet": {"sheetId": 1}}]
    assert _parse_requests(_json.dumps(_json.dumps(reqs))) == reqs
