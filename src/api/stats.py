"""Token-usage statistics and interaction-log download.

``/logs/{filename}`` serves the files ``utils.logging.log_llm_interaction`` writes
(overthinking incidents captured for tuning).  The endpoint is deliberately
narrow: a fixed filename prefix, no subdirectories, and a canonical-path check.
``/logs/trace/{day}/{name}`` serves the request traces ``utils.trace`` writes
(``--trace``), equally narrow, and only while the UI shows content.
"""

import os
import re

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from core.constants import UI_SHOW_CONTENT
from ui import ui_get_hourly_usage, ui_get_token_totals, ui_reset_token_totals
from utils import get_logger
from utils.trace import render_html as render_trace_html

from .paths import LOGS_DIR, STATIC_DIR

log = get_logger()
router = APIRouter()

LOG_FILE_PREFIX = "log_llm_interaction_"
# Trace files: logs/trace/<YYYY-MM-DD>/<HHMMSS>_<request id>.jsonl
_TRACE_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_TRACE_NAME = re.compile(r"\d{6}_[A-Za-z0-9-]{1,64}\.jsonl")


@router.get("/ui/stats")
async def serve_stats_page() -> FileResponse:
    """Serve the hourly token statistics page."""
    return FileResponse(os.path.join(STATIC_DIR, "stats.html"), media_type="text/html")


@router.get("/ui/stats/hourly")
async def get_hourly_stats() -> JSONResponse:
    """Return hourly token usage statistics for the latest 240 hours."""
    return JSONResponse(ui_get_hourly_usage())


@router.get("/ui/stats/totals")
async def get_token_totals() -> JSONResponse:
    """Return accumulated token totals shown in the header pill."""
    return JSONResponse(ui_get_token_totals())


@router.post("/ui/stats/reset-totals")
async def reset_token_totals() -> JSONResponse:
    """Reset accumulated token totals (hourly history is kept)."""
    return JSONResponse(ui_reset_token_totals())


@router.get("/logs/{filename}")
async def read_log_file(filename: str) -> Response:
    """Download one LLM interaction log from the logs directory."""
    if not _is_allowed_log_file(filename):
        return JSONResponse(status_code=403, content={"error": "Access denied"})

    filepath = os.path.abspath(os.path.join(LOGS_DIR, filename))
    log_dir_abs = os.path.abspath(LOGS_DIR)
    if not filepath.startswith(log_dir_abs):
        return JSONResponse(status_code=403, content={"error": "Access denied"})
    if not os.path.isfile(filepath):
        return JSONResponse(status_code=404, content={"error": "Log file not found"})
    return FileResponse(filepath, media_type="text/plain", filename=filename)


@router.get("/logs/trace/{day}/{name}")
async def read_trace_file(day: str, name: str) -> Response:
    """Show one request trace: trace files only, and only while the UI shows content."""
    if not UI_SHOW_CONTENT or not (_TRACE_DAY.fullmatch(day) and _TRACE_NAME.fullmatch(name)):
        return JSONResponse(status_code=403, content={"error": "Access denied"})
    trace_dir = os.path.abspath(os.path.join(LOGS_DIR, "trace"))
    filepath = os.path.abspath(os.path.join(trace_dir, day, name))
    if not filepath.startswith(trace_dir + os.sep):
        return JSONResponse(status_code=403, content={"error": "Access denied"})
    if not os.path.isfile(filepath):
        return JSONResponse(status_code=404, content={"error": "Trace file not found"})
    with open(filepath, encoding="utf-8", newline="") as handle:
        raw = handle.read()
    return HTMLResponse(render_trace_html(raw, name))


def _is_allowed_log_file(filename: str) -> bool:
    """Only interaction logs, never anything with a path component."""
    if filename.startswith(LOG_FILE_PREFIX):
        return ".." not in filename and "/" not in filename
    return False
