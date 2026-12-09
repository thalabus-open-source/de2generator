"""Optional InstantRAG module: spots <RAG .../> tags in a block. Active only with --instantrag.

Two backends answer a detected call, chosen per call by INSTANTRAG_BACKEND:

- ``http`` (default): the call's attributes go as JSON to the local tool service
  (``POST /rag``, tools/PROTOCOL.md section 8; address INSTANTRAG_URL, default
  http://127.0.0.1:8357). Its answer becomes the <RESULTS> message in the format of
  sections 3 and 5. Every detected call is answered, errors included.
- ``mock``: a tool call for the Bob the Cat series is answered from its existing story file
  instead of a real retrieval. Every other call is ignored.
"""

import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator, Optional

import httpx

from instantrag.calls import (
    ARITHMETIC_TOOLS, FoundCall, clean as _clean, error_element, rag_element,
)
from utils import get_logger, trace

log = get_logger()
_RAG_TAG = re.compile(r"<RAG\b[^<>]*>")
# A call carries arguments (query=...); a reference like <RAG id="rag-1"/> does not.
_RAG_CALL = re.compile(r'<RAG\b[^<>]*\bquery="[^"<>]*"[^<>]*/>')
# A well-formed call holds nothing but name="value" pairs (tools/PROTOCOL.md section 2).
_WELL_FORMED_CALL = re.compile(r'<RAG((?:\s+[a-z][a-z0-9_]*="[^"<>]*")*)\s*/>')
_ATTRIBUTE = re.compile(r'([a-z][a-z0-9_]*)="([^"<>]*)"')

MOCK_FILE = Path(__file__).resolve().parents[2] / "data" / "stories" / "S-bob_the_cat" / "B-1.md"
MOCK_SOURCE = "fiction/S-bob_the_cat/B-1"
MOCK_ID = "rag-1"

BACKEND_ENV = "INSTANTRAG_BACKEND"
URL_ENV = "INSTANTRAG_URL"
# How the attempt after the cut is built (read per call, like the backend)
RESUME_ENV = "INSTANTRAG_RESUME"            # continue | restart
PREFILL_ENV = "INSTANTRAG_PREFILL"          # think_content | reasoning_field | im_start
CONTINUE_FINAL_ENV = "INSTANTRAG_CONTINUE_FINAL"  # 1 | 0
CUT_ENV = "INSTANTRAG_CUT"                  # keep_call | replace_call
CONTENT_CALL_ENV = "INSTANTRAG_CONTENT_CALL"  # restart | into_think | as_content
# Several calls per request (tools/PROTOCOL.md section 11)
MAX_ROUNDS_ENV = "INSTANTRAG_MAX_ROUNDS"    # tool rounds per request (default 4)
BLOCK_WINDOW_ENV = "INSTANTRAG_BLOCK_WINDOW"  # chars without a new call that end a block (200; 0 = first call)
PARALLEL_ENV = "INSTANTRAG_PARALLEL"        # 1 = calls of a block at once, 0 = one after the other
RESUME_MODES = ("continue", "restart")
CONTENT_CALL_MODES = ("restart", "into_think", "as_content")
PREFILL_MODES = ("think_content", "reasoning_field", "im_start")
CUT_MODES = ("keep_call", "replace_call")
DEFAULT_URL = "http://127.0.0.1:8357"
RESULT_ID = "rag-1"            # one call per request, so always the first RAG id
# Short on purpose: an unreachable tool service must not stall the request.
HTTP_TIMEOUT = httpx.Timeout(5.0, connect=1.0)

_enabled: bool = False


def set_instantrag_enabled(enabled: bool) -> None:
    """Switch the module on for the lifetime of the process."""
    global _enabled
    _enabled = enabled


def instantrag_enabled() -> bool:
    return _enabled


def instantrag_backend() -> str:
    """'mock' when INSTANTRAG_BACKEND says so, otherwise 'http'."""
    return "mock" if os.environ.get(BACKEND_ENV, "").strip().lower() == "mock" else "http"


# Per-request switches (PROTOCOL.md 11.10): the "instantrag" object of the de2generator block may
# set these keys for one request; anything else is ignored. A ContextVar keeps them to the
# request's task, so concurrent requests never see each other's values.
OVERRIDE_KEYS = {"resume": RESUME_ENV, "content_call": CONTENT_CALL_ENV,
                 "block_window": BLOCK_WINDOW_ENV, "parallel": PARALLEL_ENV}
_overrides: ContextVar[dict] = ContextVar("instantrag_overrides", default={})


def _raw(env: str) -> str:
    """The request's override for ``env`` if there is one, otherwise the environment."""
    value = _overrides.get().get(env)
    return os.environ.get(env, "") if value is None else value


def _override_value(key: str, value: object) -> Optional[str]:
    """The value as the environment would carry it, or None when it is not allowed."""
    if key in ("resume", "content_call"):
        allowed = RESUME_MODES if key == "resume" else CONTENT_CALL_MODES
        text = value.strip().lower() if isinstance(value, str) else ""
        return text if text in allowed else None
    if key == "block_window":
        if isinstance(value, bool):
            return None
        if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
            number = int(value)
            return str(number) if number >= 0 else None
        return None
    if key == "parallel":
        if isinstance(value, bool) or value in (0, 1):
            return "1" if value else "0"
        text = value.strip().lower() if isinstance(value, str) else ""
        return {"1": "1", "true": "1", "on": "1", "0": "0", "false": "0", "off": "0"}.get(text)
    return None


def request_overrides(block: object) -> tuple[dict, list]:
    """``de2generator.instantrag`` of a request: (accepted key -> value, ignored entries)."""
    if block is None:
        return {}, []
    if not isinstance(block, dict):
        return {}, [f"instantrag={str(block)[:40]!r}"]
    accepted, ignored = {}, []
    for key, value in block.items():
        normalized = _override_value(key, value) if key in OVERRIDE_KEYS else None
        if normalized is None:
            ignored.append(f"{str(key)[:30]}={str(value)[:30]!r}")
        else:
            accepted[key] = normalized
    if ignored:
        log.warning(f"InstantRAG: ignored per-request switches {ignored} (allowed: "
                    f"{', '.join(OVERRIDE_KEYS)})")
    return accepted, ignored


@contextmanager
def overrides_applied(accepted: dict) -> Iterator[None]:
    """The accepted per-request switches in effect for the code inside the block."""
    token = _overrides.set({OVERRIDE_KEYS[key]: value for key, value in accepted.items()})
    try:
        yield
    finally:
        _overrides.reset(token)


def _choice(env: str, allowed: tuple[str, ...], default: str) -> str:
    """The request's or environment's value when it is one of ``allowed``, else ``default``."""
    value = _raw(env).strip().lower()
    if value and value not in allowed:
        log.warning(f"{env}={value!r} is unknown; using {default!r} ({', '.join(allowed)})")
    return value if value in allowed else default


def resume_mode() -> str:
    """'continue' (default): the next attempt continues block 1 as a partial assistant turn;
    'restart': the results go as a user message and block 1 is dropped (former behaviour)."""
    return _choice(RESUME_ENV, RESUME_MODES, "continue")


def prefill_mode() -> str:
    """How the partial assistant turn carries block 1 (see instantrag.resume)."""
    return _choice(PREFILL_ENV, PREFILL_MODES, "think_content")


def continue_final() -> bool:
    """Send continue_final_message=true and add_generation_prompt=false (default on)."""
    return _choice(CONTINUE_FINAL_ENV, ("1", "0", "true", "false", "on", "off"), "1") in ("1", "true", "on")


def cut_mode() -> str:
    """'keep_call' (default): the call stays, <RESULTS> follows on its own line;
    'replace_call': <RESULTS> takes the call's place."""
    return _choice(CUT_ENV, CUT_MODES, "keep_call")


def content_call_mode() -> str:
    """A call found in the content (after the thinking phase), with INSTANTRAG_RESUME=continue:
    'restart' (default; continuing after the model's own visible tag ended in the hold message),
    'into_think' (content part moved into the open think) or 'as_content' (after a closed think)."""
    return _choice(CONTENT_CALL_ENV, CONTENT_CALL_MODES, "restart")


def _int_setting(env: str, default: int, minimum: int = 0) -> int:
    """A whole number from the request or the environment, at least ``minimum``; else ``default``."""
    raw = _raw(env).strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = minimum - 1
    if value < minimum:
        log.warning(f"{env}={raw!r} is not a whole number >= {minimum}; using {default}")
        return default
    return value


def max_rounds() -> int:
    """Tool rounds per request (section 11.8); after them new calls get round_limit errors."""
    return _int_setting(MAX_ROUNDS_ENV, 4)


def block_window() -> int:
    """Characters after the last call without a new one that end a block (section 11.2);
    0 cuts right after the first complete call (one round per call)."""
    return _int_setting(BLOCK_WINDOW_ENV, 200)


def parallel_calls() -> bool:
    """Run the new calls of a block at once (default) or one after the other (section 11.4)."""
    return _choice(PARALLEL_ENV, ("1", "0", "true", "false", "on", "off"), "1") in ("1", "true", "on")


def effective_settings() -> dict:
    """The switches in effect for this request (trace event instantrag_settings)."""
    return {"resume": resume_mode(), "prefill": prefill_mode(), "continue_final": continue_final(),
            "cut": cut_mode(), "content_call": content_call_mode(), "block_window": block_window(),
            "parallel": parallel_calls(), "max_rounds": max_rounds(), "backend": instantrag_backend()}


def instantrag_url() -> str:
    """Base address of the tool service (INSTANTRAG_URL, default 127.0.0.1:8357)."""
    return (os.environ.get(URL_ENV, "").strip() or DEFAULT_URL).rstrip("/")


def contains_rag_tag(text: str) -> bool:
    """True when the block holds a complete <RAG ...> or <RAG .../> tag."""
    return bool(_RAG_TAG.search(text))


def find_rag_call(text: str) -> Optional[str]:
    """The first complete <RAG .../> call (not a reference) in the text, or None."""
    match = _RAG_CALL.search(text)
    return match.group(0) if match else None


def mock_passage(call: str) -> Optional[str]:
    """The Bob the Cat story as the mock's passage for a Bob call, otherwise None."""
    if "bob" in call.lower() and MOCK_FILE.is_file():
        return _clean(MOCK_FILE.read_text(encoding="utf-8").strip())
    return None


def mock_rag_results(call: str) -> Optional[str]:
    """The <RESULTS> message for a supported call, or None when the mockup has no answer."""
    passage = mock_passage(call)
    if passage is None:
        return None
    return f'<RESULTS><RAG id="{MOCK_ID}" source="{MOCK_SOURCE}">{passage}</RAG></RESULTS>'


def answers_call(call: str) -> bool:
    """True when the active backend answers this call (http: every call; mock: Bob only)."""
    if instantrag_backend() == "mock":
        return mock_rag_results(call) is not None
    return True


def backend_answers(call: FoundCall) -> bool:
    """Whether the active backend answers a call of any tool: http every call; the mock
    computes MUL/ADD and answers RAG only for the Bob the Cat series."""
    if instantrag_backend() == "mock" and call.name not in ARITHMETIC_TOOLS:
        return call.name == "RAG" and mock_passage(call.raw) is not None
    return True


async def rag_results(call: str, request_id: Optional[str] = None) -> str:
    """The <RESULTS> message for a call the active backend answers (see answers_call).

    ``request_id`` only feeds the request trace (--trace): tool_request and tool_response.
    """
    if instantrag_backend() == "mock":
        results = mock_rag_results(call) or ""
        trace.event(request_id, "tool_response", backend="mock", results=results)
        return results
    return await http_rag_results(call, request_id)


def call_arguments(call: str) -> Optional[dict[str, str]]:
    """The call's attributes, or None when its attribute syntax is broken or repeats a name."""
    match = _WELL_FORMED_CALL.fullmatch(call)
    if match is None:
        return None
    pairs = _ATTRIBUTE.findall(match.group(1))
    arguments = dict(pairs)
    return arguments if len(arguments) == len(pairs) else None


def _error_results(code: str, message: str) -> str:
    """tools/PROTOCOL.md section 5: an element with id, error code and a short hint."""
    return f"<RESULTS>{error_element('RAG', RESULT_ID, code, message)}</RESULTS>"


def _http_client() -> httpx.AsyncClient:
    """Client for the tool service: short timeout, no proxy settings from the environment."""
    return httpx.AsyncClient(base_url=instantrag_url(), timeout=HTTP_TIMEOUT, trust_env=False)


async def http_rag_results(call: str, request_id: Optional[str] = None) -> str:
    """Ask the tool service for the call and build the <RESULTS> message from its answer.

    With a request trace (--trace), the arguments go to it as tool_request and the
    service's answer with the resulting message as tool_response.
    """
    arguments = call_arguments(call)
    if arguments is None or "id" in arguments:
        hint = "malformed attributes in the RAG tag" if arguments is None else "id together with arguments"
        results = _error_results("invalid_tag", hint)
        trace.event(request_id, "tool_response", backend="http", sent=False, results=results)
        return results
    trace.event(request_id, "tool_request", backend="http", url=f"{instantrag_url()}/rag",
                arguments=arguments)
    started = time.monotonic()
    status: Optional[int] = None
    answer: object = None
    try:
        async with _http_client() as client:
            response = await client.post("/rag", json=arguments)
        status = response.status_code
        if status != 200:
            results = _error_results("tool_unavailable", f"tool service answered HTTP {status}")
        else:
            try:
                answer = response.json()
            except ValueError:
                answer = None
            results = _results_from_answer(answer)
    except httpx.HTTPError as exc:
        results = _error_results("tool_unavailable", f"tool service not reachable ({type(exc).__name__})")
    trace.event(request_id, "tool_response", backend="http", status=status, answer=answer,
                results=results, duration_ms=round((time.monotonic() - started) * 1000, 1))
    return results


def _results_from_answer(answer: object) -> str:
    """{"sections": [...]} or {"error": ..., "message": ...} as the <RESULTS> message."""
    return f"<RESULTS>{rag_element(RESULT_ID, answer)}</RESULTS>"
