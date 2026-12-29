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

import html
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
# end in "tokens" and stay readable. The Thalabus address of a request is not traced either.
_CREDENTIAL_KEY = re.compile(r"(authorization|api[_-]?key|token|secret|password|thalabus_endpoint)$", re.IGNORECASE)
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
                     retry: Optional[str] = None, client_ms: Optional[float] = None) -> None:
    """The exact payload sent upstream, with the attempt's reason and endpoint source.

    ``client_ms``: time spent building the HTTP client before the send (overhead, not LLM).
    """
    trace = _traces.get(request_id or "")
    if trace is None:
        return
    fields: dict[str, Any] = {**trace.request_info, "url": url, "payload": payload}
    if retry:
        fields["retry"] = retry
    if client_ms is not None:
        fields["client_ms"] = client_ms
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


# ── HTML view (served by /logs/trace/…) ──────────────────────────────────────

_PAGE_STYLE = (
    "body{background:#12131a;color:#cdd6f4;font-family:'Segoe UI',sans-serif;margin:16px}"
    "h1,h2{font-size:1rem;color:#89b4fa}table{border-collapse:collapse;width:100%;font-size:.82rem}"
    "th,td{border-bottom:1px solid #313244;padding:3px 6px;text-align:left;vertical-align:top}"
    "th{color:#6c7086}td.ms{text-align:right;white-space:nowrap}td.ev{white-space:nowrap}"
    "pre{background:#1e2030;border:1px solid #313244;padding:8px;white-space:pre-wrap;"
    "word-break:break-all;font-size:.75rem}"
    "pre.answer{word-break:normal;overflow-wrap:anywhere;font-size:.85rem}"
)


def summary(event: dict) -> str:
    """The key field of one event for the timeline (upstream_sse is not shown there)."""
    kind = event.get("event")
    if kind == "upstream_request":
        roles = ",".join(str(m.get("role")) for m in (event.get("payload") or {}).get("messages") or []
                         if isinstance(m, dict))
        client = f" client={event['client_ms']} ms" if event.get("client_ms") is not None else ""
        return f"reason={event.get('reason')} roles=[{roles}] url={event.get('url')}{client}"
    if kind == "upstream_end":
        usage = event.get("usage") or {}
        seconds = (event.get("duration_ms") or 0) / 1000
        tokens = usage.get("completion_tokens") if isinstance(usage, dict) else None
        rate = f"{tokens / seconds:.1f} tok/s" if tokens and seconds else "– tok/s"
        deltas = event.get("deltas") or {}
        own = f" deltas r={deltas.get('reasoning')} c={deltas.get('content')}" if deltas else ""
        return (f"end={event.get('end')} finish={event.get('finish_reason')} usage={json.dumps(usage)} "
                f"{event.get('duration_ms')} ms {rate}{own}")
    if kind == "checkpoint":
        return f"{event.get('label')} | {str(event.get('text') or '')[:120]}"
    if kind == "instantrag":
        return f"where={event.get('where')} outcome={event.get('outcome')} {event.get('call')}"
    if kind == "instantrag_placeholder":
        return f"ignored placeholder where={event.get('where')} {event.get('call')}"
    if kind == "instantrag_settings":
        return " ".join(f"{key}={value}" for key, value in event.items()
                        if key not in ("event", "ms", "ts", "restart", "attempt"))
    if kind == "instantrag_forged":
        action = "cut" if event.get("cut") else "no block, not cut"
        return (f"forged results round={event.get('round')} channel={event.get('channel')} "
                f"at={event.get('at')} {action} | {event.get('text')}")
    if kind == "instantrag_dependencies":
        parts = []
        for call in event.get("calls") or []:
            values = call.get("values") or {}
            references = ", ".join(f"{ref}={values[ref]}" if ref in values else ref
                                   for ref in call.get("references") or [])
            parts.append(f"id {call.get('dep')} {call.get('id')} <- {references} {call.get('status')}")
        return f"round={event.get('round')} dependencies: " + "; ".join(parts)
    if kind == "instantrag_block":
        calls = event.get("calls") or []
        return (f"round={event.get('round')} channel={event.get('channel')} end={event.get('reason')} "
                f"calls={len(calls)} window wait={event.get('window_wait_ms')} ms "
                f"(first call {event.get('first_call_ms')} ms, cut {event.get('cut_ms')} ms) "
                f"cut to first tool={event.get('pre_tool_ms')} ms "
                f"tools {'parallel' if event.get('parallel') else 'serial'}: wall={event.get('wall_ms')} ms "
                f"sum={event.get('sum_ms')} ms")
    if kind == "tool_batch":
        return (f"round={event.get('round')} calls={event.get('calls')} executed={event.get('executed')} "
                f"cached={event.get('cached')} local errors={event.get('local_errors')} "
                f"{'parallel' if event.get('parallel') else 'serial'} wall={event.get('wall_ms')} ms "
                f"sum={event.get('sum_ms')} ms client={event.get('client_ms')} ms "
                f"| {str(event.get('results') or '')[:120]}")
    if kind == "instantrag_resume":
        fields = ("mode", "round", "channel", "prefill", "content_call", "fallback")
        return " ".join(f"{key}={event[key]}" for key in fields if event.get(key) not in (None, ""))
    if kind == "tool_request":
        target = event.get("url") or event.get("backend")
        return f"{event.get('id', '')} {target} {json.dumps(event.get('arguments'), ensure_ascii=False)}"
    if kind == "tool_response":
        cached = " cached" if event.get("cached") else ""
        return (f"{event.get('id', '')} status={event.get('status')} {event.get('duration_ms')} ms{cached} "
                f"{str(event.get('results') or '')[:120]}")
    if kind == "decision":
        return f"verdict={event.get('verdict')} reason={event.get('reason')}"
    if kind in ("client_request", "client_response"):
        return f"status={event.get('status')}" if kind == "client_response" else \
            f"model={(event.get('body') or {}).get('model')}"
    return ""


def _final_answer(event: dict) -> str:
    """The answer text of a client_response; empty for errors and replies without text."""
    try:
        content = event["body"]["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return ""
    return content if isinstance(content, str) else ""


def render_html(raw: str, name: str) -> str:
    """A trace as a page: readable timeline on top, then the final answer in full (if there
    is one), the raw JSON lines unchanged below."""
    rows, answer = [], ""
    for line in raw.split("\n"):  # not splitlines(): an answer may contain U+2028 or U+0085
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("event") == "upstream_sse":
            continue
        if event.get("event") == "client_response":
            answer = _final_answer(event)
        attempt = f"{event.get('restart')}/{event.get('attempt')}" if "attempt" in event else ""
        cells = (event.get("ms", ""), attempt, event.get("event", ""), summary(event))
        rows.append("<tr><td class='ms'>{}</td><td>{}</td><td class='ev'>{}</td><td>{}</td></tr>".format(
            *(html.escape(str(cell)) for cell in cells)))
    title = html.escape(name)
    final = f"<h2>Final answer</h2><pre class='answer'>{html.escape(answer)}</pre>" if answer.strip() else ""
    return (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><title>Trace {title}</title>"
            f"<style>{_PAGE_STYLE}</style></head><body><h1>Trace {title}</h1>"
            "<table><thead><tr><th>ms</th><th>restart/attempt</th><th>event</th><th>details</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>{final}<h2>Raw JSON lines</h2>"
            f"<pre>{html.escape(raw)}</pre></body></html>")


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
