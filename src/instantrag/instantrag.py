"""Optional InstantRAG module: switches and backends of the proxy mode. Active only with --instantrag.

Detection, planning and execution of the calls live in ``instantrag.calls`` and
``instantrag.execution`` (tools/PROTOCOL.md section 11). Two backends answer a call, chosen by
INSTANTRAG_BACKEND:

- ``http`` (default): the call's attributes go as JSON to the local tool service
  (tools/PROTOCOL.md section 8; address INSTANTRAG_URL, default http://127.0.0.1:8357).
- ``mock``: MUL/ADD are computed locally; a RAG call for the Bob the Cat series is answered
  from its existing story file instead of a real retrieval. Every other RAG call is ignored.

A RAG call with only an id and a query (mode v2.2) goes to Thalabus in both backends, see
``instantrag.thalabus_query_client`` and tools/PROTOCOL.md section 12.10.
"""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator, Optional

import httpx

from instantrag.calls import ARITHMETIC_TOOLS, DEFAULT_RAG_SECTIONS, FoundCall, clean as _clean, is_thalabus_call
from utils import get_logger

log = get_logger()

MOCK_FILE = Path(__file__).resolve().parents[2] / "data" / "stories" / "S-bob_the_cat" / "B-1.md"
MOCK_SOURCE = "fiction/S-bob_the_cat/B-1"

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
# Which sections of a search reach the model (tools/PROTOCOL.md section 11.10)
RAG_SECTIONS_ENV = "INSTANTRAG_RAG_SECTIONS"  # sections per search (default 2)
RAG_DEDUP_ENV = "INSTANTRAG_RAG_DEDUP"      # 1 = drop sections contained in another one, 0 = keep all
# Dependency references (tools/PROTOCOL.md section 12): v2.1 = <DEP> as before, v2.2 = <DEP:id>
DEP_ENV = "INSTANTRAG_DEP"
DEP_MODES = ("v2.1", "v2.2")
RESUME_MODES = ("continue", "restart")
CONTENT_CALL_MODES = ("restart", "into_think", "as_content")
PREFILL_MODES = ("think_content", "reasoning_field", "im_start")
CUT_MODES = ("keep_call", "replace_call")
DEFAULT_URL = "http://127.0.0.1:8357"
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
                 "block_window": BLOCK_WINDOW_ENV, "parallel": PARALLEL_ENV, "dep": DEP_ENV}
_overrides: ContextVar[dict] = ContextVar("instantrag_overrides", default={})


def _raw(env: str) -> str:
    """The request's override for ``env`` if there is one, otherwise the environment."""
    value = _overrides.get().get(env)
    return os.environ.get(env, "") if value is None else value


def _override_value(key: str, value: object) -> Optional[str]:
    """The value as the environment would carry it, or None when it is not allowed."""
    if key in ("resume", "content_call", "dep"):
        allowed = {"resume": RESUME_MODES, "content_call": CONTENT_CALL_MODES, "dep": DEP_MODES}[key]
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
    """Send continue_final_message=true and add_generation_prompt=false (vLLM); default off:
    a user message 'Please continue your reasoning' follows the partial assistant turn instead."""
    return _choice(CONTINUE_FINAL_ENV, ("1", "0", "true", "false", "on", "off"), "0") in ("1", "true", "on")


def cut_mode() -> str:
    """'keep_call' (default): the call stays, <RESULTS> follows on its own line;
    'replace_call': <RESULTS> takes the call's place."""
    return _choice(CUT_ENV, CUT_MODES, "keep_call")


def content_call_mode() -> str:
    """A call found in the content (after the thinking phase), with INSTANTRAG_RESUME=continue:
    'into_think' (default; content part moved into the open think, so the model continues its
    reasoning), 'as_content' (after a closed think) or 'restart' (results as a user message;
    continuing after the model's own visible tag ended in the hold message in the 2026-12-07 runs)."""
    return _choice(CONTENT_CALL_ENV, CONTENT_CALL_MODES, "into_think")


def dep_mode() -> str:
    """'v2.2' (default): dependency references <DEP:id> run as a graph (PROTOCOL.md section 12);
    'v2.1': <DEP> as in PROTOCOL.md 11.7, exactly as before."""
    return _choice(DEP_ENV, DEP_MODES, "v2.2")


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


def rag_sections() -> int:
    """Sections of one search that reach the model, at least 1 (section 11.10)."""
    return _int_setting(RAG_SECTIONS_ENV, DEFAULT_RAG_SECTIONS, minimum=1)


def rag_dedup() -> bool:
    """Drop sections whose text is part of another one of the same search (section 11.10);
    default off."""
    return _choice(RAG_DEDUP_ENV, ("1", "0", "true", "false", "on", "off"), "0") in ("1", "true", "on")


def effective_settings() -> dict:
    """The switches in effect for this request (trace event instantrag_settings)."""
    return {"resume": resume_mode(), "prefill": prefill_mode(), "continue_final": continue_final(),
            "cut": cut_mode(), "content_call": content_call_mode(), "block_window": block_window(),
            "parallel": parallel_calls(), "max_rounds": max_rounds(), "backend": instantrag_backend(),
            "dep": dep_mode(), "rag_sections": rag_sections(), "rag_dedup": rag_dedup()}


def instantrag_url() -> str:
    """Base address of the tool service (INSTANTRAG_URL, default 127.0.0.1:8357)."""
    return (os.environ.get(URL_ENV, "").strip() or DEFAULT_URL).rstrip("/")


def mock_passage(call: str) -> Optional[str]:
    """The Bob the Cat story as the mock's passage for a Bob call, otherwise None."""
    if "bob" in call.lower() and MOCK_FILE.is_file():
        return _clean(MOCK_FILE.read_text(encoding="utf-8").strip())
    return None



def backend_answers(call: FoundCall) -> bool:
    """Whether the active backend answers a call of any tool: http every call; the mock
    computes MUL/ADD and answers RAG only for the Bob the Cat series. A Thalabus call (only id
    and query) is always answered, by Thalabus."""
    if is_thalabus_call(call):
        return True
    if instantrag_backend() == "mock" and call.name not in ARITHMETIC_TOOLS:
        return call.name == "RAG" and mock_passage(call.raw) is not None
    return True
