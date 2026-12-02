"""
Google Sheets MCP tools: sheets_batch_update (Phase 7).

See SHEETS_COVERAGE_PLAN.md. Tools follow the pattern in sheets_tools.py:
a thin @server.tool() wrapper around a _..._impl(service, ...) function.
"""

import logging

logger = logging.getLogger(__name__)
