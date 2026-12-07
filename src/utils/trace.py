"""Per-request trace files for debugging (off by default).

Switched on with ``--trace`` or ``DE2_TRACE=1``. Each request gets one JSON-lines file,
``logs/trace/<YYYY-MM-DD>/<HHMMSS>_<request_id>.jsonl`` below the working directory (like the
interaction logs). Every line is one event with the Europe/Berlin time (``ts``) and the
milliseconds since the request started (``ms``, monotonic). Lines are written and flushed one
by one, so an aborted request keeps everything up to that point.

A trace never affects a request: every failure in here is caught and only logged as a warning.
Never written: request headers (Authorization) and string values of keys that name
credentials. The host of a non-loopback LLM endpoint (the gateway) is written as <GATEWAY>;
loopback addresses (tool service, local backends) stay readable.
"""

import ipaddress
import json
import os
import re
import threading
import time
from datetime import datetime
from typing import Any, Optional
from urllib.parse import urlsplit

from utils.logging import get_logger

try:
    from zoneinfo import ZoneInfo
    _ZONE: Optional[Any] = ZoneInfo("Europe/Berlin")
except Exception:  # noqa: BLE001 - no time zone database: fall back to local time
    _ZONE = None

log = get_logger()

ENV_VAR = "DE2_TRACE"
GATEWAY = "<GATEWAY>"
REDACTED = "***"
TRACE_SUBDIR = "trace"
# String values of these keys are credentials; counters such as max_tokens are numbers or
# end in "tokens" and stay readable.
_CREDENTIAL_KEY = re.compile(r"(authorization|api[_-]?key|token|secret|password)$", re.IGNORECASE)
_BEARER = re.compile(r"(Bearer\s+)[^\s\"',]+", re.IGNORECASE)

_enabled: bool = os.environ.get(ENV_VAR, "").strip().lower() in ("1", "true", "yes", "on")
_traces: dict[str, "_Trace"] = {}
_traces_lock = threading.Lock()


class _Trace:
    """One open trace file and what its events share."""

    def __init__(self, request_id: str, relative: str, handle, masked_hosts: set[str]) -> None:
        self.request_id = request_id
        self.relative = relative          # below logs/, for the UI link
        self.handle = handle
        self.started = time.monotonic()
        self.lock = threading.Lock()
        self.attempt: dict[str, Any] = {}     # restart and attempt, added to every event
        self.request_info: dict[str, Any] = {}  # reason and endpoint source of the attempt
        self.mask = (re.compile("|".join(re.escape(host) for host in sorted(masked_hosts)), re.IGNORECASE)
                     if masked_hosts else None)
        self.warned = False


def set_trace_enabled(enabled: bool) -> None:
    """Switch tracing on or off for requests that start afterwards."""
    global _enabled
    _enabled = enabled


def trace_enabled() -> bool:
    return _enabled


def active(request_id: Optional[str]) -> bool:
    """True while the request has an open trace file."""
    return bool(request_id) and request_id in _traces


def relative_path(request_id: Optional[str]) -> str:
    """Path of the trace file below logs/ (for the UI link), or "" without a trace."""
    trace = _traces.get(request_id or "")
    return trace.relative if trace else ""


def is_loopback_url(url: Optional[str]) -> bool:
    host = _host(url)
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def start(request_id: str, body: Any, default_endpoint: Optional[str] = None) -> None:
    """Open the trace file for a request and write the client request."""
    if not _enabled:
        return
    try:
        now = _now()
        relative = "/".join((TRACE_SUBDIR, now.strftime("%Y-%m-%d"),
                             f"{now.strftime('%H%M%S')}_{request_id}.jsonl"))
        path = os.path.join(os.getcwd(), "logs", *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        endpoints = (default_endpoint, _model_endpoint(body))
        masked = {_host(url) for url in endpoints if url and not is_loopback_url(url)} - {None, ""}
        # Line-buffered; "\n" on every platform, as JSON Lines expects
        handle = open(path, "a", encoding="utf-8", newline="\n", buffering=1)
        with _traces_lock:
            _traces[request_id] = _Trace(request_id, relative, handle, masked)
    except Exception as exc:  # noqa: BLE001 - a trace must never break the request
        log.warning(f"[{request_id}] Trace not started: {type(exc).__name__}: {exc}")
        return
    event(request_id, "client_request", body=body)


def set_attempt(request_id: Optional[str], *, restart: int, attempt: int, reason: str,
                endpoint_source: str) -> None:
    """Remember which attempt the following events belong to and why it was sent."""
    trace = _traces.get(request_id or "")
    if trace is None:
        return
    trace.attempt = {"restart": restart, "attempt": attempt}
    trace.request_info = {"reason": reason, "endpoint_source": endpoint_source}


def upstream_request(request_id: Optional[str], url: str, payload: dict,
                     retry: Optional[str] = None) -> None:
    """The exact payload sent upstream, with the attempt's reason and endpoint source."""
    trace = _traces.get(request_id or "")
    if trace is None:
        return
    fields: dict[str, Any] = {**trace.request_info, "url": url, "payload": payload}
    if retry:
        fields["retry"] = retry
    event(request_id, "upstream_request", **fields)


def event(request_id: Optional[str], kind: str, **fields: Any) -> None:
    """Write one event line; does nothing without an open trace."""
    trace = _traces.get(request_id or "")
    if trace is None:
        return
    try:
        record = {
            "ts": _now().isoformat(timespec="milliseconds"),
            "ms": round((time.monotonic() - trace.started) * 1000, 1),
            "event": kind,
            **trace.attempt,
            **fields,
        }
        line = json.dumps(_clean(record, trace.mask), ensure_ascii=False, default=str)
        with trace.lock:
            trace.handle.write(line + "\n")
            trace.handle.flush()
    except Exception as exc:  # noqa: BLE001 - a trace must never break the request
        _warn(trace, exc)


def finish(request_id: Optional[str], response: Any = None) -> None:
    """Write the client response (status and JSON body) and close the trace file."""
    trace = _traces.get(request_id or "")
    if trace is None:
        return
    try:
        if response is None:
            event(request_id, "client_response", status=None, note="no response (request ended early)")
        else:
            raw = getattr(response, "body", b"") or b""
            try:
                body: Any = json.loads(raw)
            except ValueError:
                body = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            event(request_id, "client_response", status=getattr(response, "status_code", None), body=body)
    except Exception as exc:  # noqa: BLE001 - a trace must never break the request
        _warn(trace, exc)
    finally:
        with _traces_lock:
            _traces.pop(request_id or "", None)
        try:
            trace.handle.close()
        except Exception as exc:  # noqa: BLE001
            _warn(trace, exc)


def error_text(exc: Optional[BaseException]) -> Optional[str]:
    """Short description of an exception for an event (masked like every value)."""
    if exc is None:
        return None
    message = str(exc)
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


# ── helpers ──────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(_ZONE) if _ZONE is not None else datetime.now().astimezone()


def _host(url: Optional[str]) -> Optional[str]:
    if not url or not isinstance(url, str):
        return None
    try:
        return urlsplit(url if "://" in url else f"//{url}").hostname
    except ValueError:
        return None


def _model_endpoint(body: Any) -> Optional[str]:
    extension = body.get("de2generator") if isinstance(body, dict) else None
    endpoint = extension.get("model_endpoint") if isinstance(extension, dict) else None
    return endpoint if isinstance(endpoint, str) else None


def _clean(value: Any, mask: Optional[re.Pattern], key: str = "") -> Any:
    """Copy of ``value`` without credentials and with the gateway host masked."""
    if isinstance(value, dict):
        return {k: _clean(v, mask, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item, mask) for item in value]
    if isinstance(value, str):
        if key and _CREDENTIAL_KEY.search(key):
            return REDACTED
        value = _BEARER.sub(r"\g<1>" + REDACTED, value)
        return mask.sub(GATEWAY, value) if mask is not None else value
    return value


def _warn(trace: _Trace, exc: BaseException) -> None:
    if not trace.warned:  # once per request, so a broken disk does not flood the log
        trace.warned = True
        log.warning(f"[{trace.request_id}] Trace write failed: {type(exc).__name__}: {exc}")
