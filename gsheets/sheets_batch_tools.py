"""
Google Sheets MCP tools: sheets_batch_update (Phase 7).

See SHEETS_COVERAGE_PLAN.md. Tools follow the pattern in sheets_tools.py:
a thin @server.tool() wrapper around a _..._impl(service, ...) function.
"""

import asyncio
import json
import logging
from typing import List, Union

from auth.service_decorator import require_google_service
from core.server import server
from core.utils import UserInputError, handle_http_errors
from gsheets.a1_resolver import (
    load_sheet_index,
    requests_need_sheet_index,
    resolve_a1_in_requests,
)

logger = logging.getLogger(__name__)

# Reply type -> (object key in the reply, ID field) for created objects.
_REPLY_IDS = {
    "addChart": ("chart", "chartId"),
    "addSheet": ("properties", "sheetId"),
    "duplicateSheet": ("properties", "sheetId"),
    "addFilterView": ("filter", "filterViewId"),
    "duplicateFilterView": ("filter", "filterViewId"),
    "addNamedRange": ("namedRange", "namedRangeId"),
    "addProtectedRange": ("protectedRange", "protectedRangeId"),
    "addBanding": ("bandedRange", "bandedRangeId"),
    "createDeveloperMetadata": ("developerMetadata", "metadataId"),
    "addSlicer": ("slicer", "slicerId"),
    "addTable": ("table", "tableId"),
    "addDataSource": ("dataSource", "dataSourceId"),
    "insertComment": ("commentThread", "commentId"),
    "addCommentReply": ("post", "postId"),
}

# Reply type -> count field worth reporting.
_REPLY_COUNTS = {
    "deleteDuplicates": ("duplicatesRemovedCount", "duplicates removed"),
    "trimWhitespace": ("cellsChangedCount", "cells changed"),
    "findReplace": ("occurrencesChanged", "occurrences changed"),
}


def _parse_requests(requests: Union[List[dict], str]) -> list[dict]:
    if isinstance(requests, str):
        try:
            requests = json.loads(requests)
            if isinstance(requests, str):  # JSON that was quoted twice
                requests = json.loads(requests)
        except json.JSONDecodeError as e:
            raise UserInputError(f"requests is not valid JSON: {e}") from e
    if isinstance(requests, dict):
        requests = requests.get("requests", [requests])
    if not isinstance(requests, list) or not requests:
        raise UserInputError("requests must be a non-empty list of request objects.")
    for i, req in enumerate(requests):
        if not isinstance(req, dict) or len(req) != 1:
            raise UserInputError(
                f"Request {i + 1} must be an object with exactly one request type "
                f'key, like {{"addChart": {{...}}}}.'
            )
    return requests


def _summarize(index: int, request: dict, reply: dict) -> str:
    req_type = next(iter(request))
    line = f"{index}. {req_type}"
    body = reply.get(req_type) if isinstance(reply, dict) else None
    if not isinstance(body, dict):
        return line
    if req_type in _REPLY_IDS:
        obj_key, id_key = _REPLY_IDS[req_type]
        obj = body.get(obj_key) or {}
        if id_key in obj:
            line += f": {id_key} {obj[id_key]}"
            if obj_key == "properties" and "title" in obj:
                line += f" ('{obj['title']}')"
    elif req_type in _REPLY_COUNTS:
        field, label = _REPLY_COUNTS[req_type]
        line += f": {body.get(field, 0)} {label}"
    elif req_type in ("deleteDeveloperMetadata", "updateDeveloperMetadata"):
        items = body.get("deletedDeveloperMetadata") or body.get("developerMetadata") or []
        ids = ", ".join(str(m.get("metadataId")) for m in items)
        line += f": metadataId {ids}" if ids else ": no metadata matched"
    return line


async def _sheets_batch_update_impl(
    service,
    spreadsheet_id: str,
    requests: Union[List[dict], str],
    include_replies: bool = False,
) -> str:
    parsed = _parse_requests(requests)
    if requests_need_sheet_index(parsed):
        index = await load_sheet_index(service, spreadsheet_id)
        parsed = resolve_a1_in_requests(parsed, index)
    response = await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": parsed})
        .execute
    )
    replies = response.get("replies") or []
    if include_replies:
        return json.dumps(replies, separators=(",", ":"))
    lines = [
        _summarize(i + 1, req, replies[i] if i < len(replies) else {})
        for i, req in enumerate(parsed)
    ]
    return f"Ran {len(parsed)} request(s) on spreadsheet {spreadsheet_id}:\n" + "\n".join(lines)


@server.tool()
@handle_http_errors("sheets_batch_update", service_type="sheets")
@require_google_service("sheets", "sheets_write")
async def sheets_batch_update(
    service,
    user_google_email: str,
    spreadsheet_id: str,
    requests: Union[List[dict], str],
    include_replies: bool = False,
) -> str:
    """
    Send raw Sheets API batchUpdate requests for anything the other Sheets tools don't cover (charts, pivot tables, slicers, filter views, data sources, developer metadata, embedded objects, comments). Anywhere a GridRange is expected you may pass an A1 string like "Tab!A1:C5"; anywhere a sheetId is expected you may pass {"sheet": "Tab"}.

    include_replies: return the API replies as JSON instead of one summary line per request.
    """
    logger.info(
        f"[sheets_batch_update] Email: '{user_google_email}', Spreadsheet: {spreadsheet_id}"
    )
    return await _sheets_batch_update_impl(
        service, spreadsheet_id, requests, include_replies
    )
