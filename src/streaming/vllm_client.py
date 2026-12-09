"""vLLM streaming client for consuming SSE responses."""

import json
import math
import asyncio
import sys
import time
from typing import Optional, Tuple

import httpx

from core.constants import VLLM_PREFILL_TIMEOUT, VLLM_STALL_TIMEOUT
from utils import get_logger, trace
from utils.tls import shared_ssl_context
from ui import ui_logprobs_unsupported, ui_logprobs_supported

log = get_logger()


class BackendTimeoutError(RuntimeError):
    """The backend produced no first token (prefill) or went silent mid-stream."""


class BackendHTTPError(RuntimeError):
    """The backend answered with an HTTP error status.

    Carries the status and the raw body so the API layer can hand a 4xx (a
    request that can never succeed) back to the client instead of masking it.
    """

    def __init__(self, status_code: int, body: str, url: str = "") -> None:
        self.status_code = status_code
        self.body = body
        super().__init__(
            f"Backend returned HTTP {status_code}" + (f" for {url}" if url else "")
            + (f": {body[:500]}" if body else "")
        )


# Grace period for the trailing usage chunk / [DONE] line after finish_reason.
_POST_FINISH_GRACE = 5.0


def _softmax_top(entry: dict) -> tuple[float, float, list]:
    """Return (probability, margin, top_candidates) for one logprobs entry.

    Servers started with `--logprobs-mode raw_logits` report raw (positive,
    unnormalised) logits in the `logprob` field; anything else is treated as a
    log-probability. The probability is renormalised over the returned candidate
    set only, so it is an upper bound of the true softmax probability.
    """
    cands = entry.get("top_logprobs") or []
    if not cands:
        return 1.0, 0.0, []

    logits = [float(c.get("logprob") or 0.0) for c in cands]
    token = entry.get("token")
    try:
        idx = next(i for i, c in enumerate(cands) if c.get("token") == token)
    except StopIteration:
        idx = 0

    top = max(logits)
    exps = [math.exp(v - top) for v in logits]
    total = sum(exps)
    prob = exps[idx] / total if total > 0 else 0.0
    others = [v for i, v in enumerate(logits) if i != idx]
    margin = logits[idx] - (max(others) if others else logits[idx])
    ranked = sorted(
        ((c.get("token") or "", float(c.get("logprob") or 0.0)) for c in cands),
        key=lambda kv: -kv[1],
    )[:4]
    return prob, margin, ranked


def _trace_end(error: Optional[BaseException]) -> str:
    """How a stream ended, for the request trace."""
    if error is None:
        return "complete"
    if isinstance(error, GeneratorExit):
        return "closed by caller"
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    return "error"


def _entry_to_compact(entry: dict) -> Optional[dict]:
    """Convert a raw logprobs entry into the compact form sent to the UI."""
    token = entry.get("token")
    if token is None:
        return None
    prob, margin, ranked = _softmax_top(entry)
    return {
        "t": token,
        "p": round(prob, 4),
        "m": round(margin, 3),
        "x": [[t, round(v, 3)] for t, v in ranked],
    }


_THINK_OPEN, _THINK_CLOSE = "<think>", "</think>"


def _split_think(text: str, in_think: bool) -> Tuple[str, str, bool, str]:
    """Split content text at inline <think> / </think> tags.

    Returns ``(content, reasoning, in_think, carry)``: text outside a think block is
    content, inside it reasoning; the tags themselves are dropped. Some models stream a
    tag in pieces (``"<"``, ``"think"``, ``">"``), so a tail that may begin the next tag is
    held back as ``carry`` and prepended to the next event's text.
    """
    content, reasoning = [], []
    while text:
        tag = _THINK_CLOSE if in_think else _THINK_OPEN
        index = text.find(tag)
        if index >= 0:
            (reasoning if in_think else content).append(text[:index])
            text = text[index + len(tag):]
            in_think = not in_think
            continue
        hold = next((n for n in range(min(len(text), len(tag) - 1), 0, -1)
                     if tag.startswith(text[-n:])), 0)
        (reasoning if in_think else content).append(text[:len(text) - hold])
        return "".join(content), "".join(reasoning), in_think, text[len(text) - hold:]
    return "".join(content), "".join(reasoning), in_think, ""


async def stream_from_vllm(
    request_data: dict,
    session_id: str,
    vllm_endpoint: str,
    authorization: Optional[str] = None,
    with_logprobs: bool = False,
    top_logprobs: int = 5,
    start_in_think: bool = False,
):
    """Yield content, reasoning, usage, logprobs, prompt tokens, cache hits,
    tool-call fragments and the backend's finish reason.

    ``tool_call_deltas`` is the raw ``delta.tool_calls`` list of the event (empty
    when there is none); fragments of one call share an ``index`` and are merged
    by the consumer.  ``finish_reason`` is set only on the event that carries it.

    ``start_in_think``: the request ends inside an open ``<think>`` (an InstantRAG
    continuation prefilled with ``<think>``), so content text up to a closing
    ``</think>`` is reasoning and the tag itself is dropped. A backend that already
    separates reasoning (a native reasoning field before any content) is trusted instead.

    ``logprobs`` is ``{"r": [...], "c": [...]}``: the per-token confidence entries
    consumed by this event's reasoning (``r``) and content (``c``) chunks. Each
    entry is ``{"t": token, "p": prob, "m": margin, "x": top_candidates}``.

    Thinking content is extracted from:
      - delta.reasoning  (vLLM native field for Qwen3 thinking)
      - Inline <think>…</think> blocks inside delta.content

    The caller can break out of the loop at any time; the httpx stream will be
    closed cleanly via the context-manager __aexit__ path.
    
    Args:
        request_data: The request payload to send to vLLM
        session_id: Session ID for logging
        vllm_endpoint: vLLM endpoint URL (e.g., "http://localhost:8000")
    
    Yields:
        Tupel aus Inhalt, Reasoning, Nutzungszaehlern, Logprobs, Eingabetokens,
        zwischengespeicherten Eingabetokens, Tool-Call-Fragmenten und
        finish_reason pro SSE-Ereignis.
    """
    # Pass through all client parameters (transparent proxy).
    # Only strip de2generator internal markers (keys starting with "_").
    payload = {k: v for k, v in request_data.items() if not k.startswith("_")}
    payload["stream"] = True

    # Ask the backend to include token usage in the stream. Without this, neither
    # sglang nor vLLM send a `usage` chunk while streaming, so input/reasoning
    # token counts would be unavailable (prompt/tokens show as 0).
    _existing_so = payload.get("stream_options")
    payload["stream_options"] = {**_existing_so, "include_usage": True} if isinstance(_existing_so, dict) else {"include_usage": True}

    # Logprobs feature: the global UI toggle decides whether the LLM is asked for them.
    _lp_cap = max(1, int(top_logprobs or 5))
    if with_logprobs:
        payload["logprobs"] = True
    if payload.get("logprobs") is True:
        # Clamp to the server's configured maximum: requests above it are rejected
        # outright (and the client may not know the limit).
        try:
            _lp_want = int(payload.get("top_logprobs") or _lp_cap)
        except (TypeError, ValueError):
            _lp_want = _lp_cap
        payload["top_logprobs"] = max(1, min(_lp_want, _lp_cap))
    asked_logprobs = bool(with_logprobs)
    # Logprobs may also have been requested by the client itself (transparent proxy).
    logprobs_active = asked_logprobs or payload.get("logprobs") is True
    
    # Verify chat_template_kwargs is in payload (critical for thinking control)
    if "chat_template_kwargs" not in payload:
        log.warning(f"[{session_id}] WARNING: chat_template_kwargs NOT in payload sent to vLLM. This may cause unexpected thinking behavior.")
    else:
        ctk = payload.get("chat_template_kwargs", {})
        log.debug(f"[{session_id}] Sending to vLLM with chat_template_kwargs: {ctk}")

    in_think_tag = start_in_think
    # start_in_think is only a default until the backend shows how it splits the stream
    think_start_open = start_in_think
    think_carry = ""  # tail that may be the start of a <think> / </think> split across events
    token_count  = 0
    reasoning_tokens = 0  # Track tokens consumed by thinking from vLLM usage
    prompt_tokens = 0     # Input tokens reported by the backend usage field
    cached_tokens: Optional[int] = None
    line_count   = 0
    cum_thinking = 0
    cum_response = 0
    lp_buf: list = []          # buffered per-token entries awaiting consumption
    saw_logprobs = False       # LLM did return logprobs

    headers = {"Content-Type": "application/json"}
    if authorization:
        headers["Authorization"] = authorization

    def _consume(n_chars: int) -> list:
        """Pop buffered tokens covering the next n_chars of generated text."""
        out: list = []
        taken = 0
        while lp_buf and taken < n_chars:
            out.append(lp_buf.pop(0))
            taken += len(out[-1].get("t") or "")
        return out

    # Optional request trace (--trace); nothing is collected while it is off
    tracing = trace.active(session_id)
    trace_text: dict[str, list] = {"reasoning": [], "content": []}
    # Own count per channel after the think split: non-empty stream deltas (about one token
    # each). The backend's reasoning_tokens is 0 for a continuation whose <think> is in the prefix.
    trace_deltas: dict[str, int] = {"reasoning": 0, "content": 0}
    trace_usage: Optional[dict] = None
    trace_finish: Optional[str] = None
    trace_status: Optional[int] = None
    trace_started = time.monotonic()

    try:
        # Deadlines are enforced per line below; the httpx read timeout only bounds the wait for headers.
        timeouts = httpx.Timeout(connect=10.0, read=max(VLLM_PREFILL_TIMEOUT, VLLM_STALL_TIMEOUT), write=30.0, pool=10.0)
        # One SSL context per process: building it per client costs up to a second (utils.tls)
        client_started = time.monotonic()
        async with httpx.AsyncClient(timeout=timeouts, verify=shared_ssl_context()) as client:
            trace.upstream_request(session_id, f"{vllm_endpoint}/v1/chat/completions", payload,
                                   client_ms=round((time.monotonic() - client_started) * 1000, 1))
            resp = await client.send(
                client.build_request(
                    "POST",
                    f"{vllm_endpoint}/v1/chat/completions",
                    json=payload,
                    headers=headers,
                ),
                stream=True,
            )
            trace_status = resp.status_code
            if resp.status_code >= 400 and logprobs_active:
                detail = (await resp.aread()).decode("utf-8", "replace")
                if "logprob" in detail.lower():
                    # LLM cannot serve logprobs -> flag it and retry transparently.
                    log.warning(
                        f"[{session_id}] LLM rejected logprobs ({resp.status_code}): "
                        f"{detail[:300]} — disabling for this request"
                    )
                    if asked_logprobs:
                        ui_logprobs_unsupported()
                    asked_logprobs = False
                    with_logprobs = False
                    logprobs_active = False
                    payload.pop("logprobs", None)
                    payload.pop("top_logprobs", None)
                    trace.upstream_request(session_id, f"{vllm_endpoint}/v1/chat/completions",
                                           payload, retry="without logprobs")
                    resp = await client.send(
                        client.build_request(
                            "POST",
                            f"{vllm_endpoint}/v1/chat/completions",
                            json=payload,
                            headers=headers,
                        ),
                        stream=True,
                    )
                    trace_status = resp.status_code

            try:
                if resp.status_code >= 400:
                    # A streamed body is unavailable until read; do it before raising.
                    detail = (await resp.aread()).decode("utf-8", "replace")
                    raise BackendHTTPError(resp.status_code, detail, str(resp.url))

                lines = resp.aiter_lines().__aiter__()
                first_data_seen = False
                finish_seen = False
                while True:
                    # After finish_reason we still read a short while to capture the
                    # trailing usage chunk and [DONE]; beyond that treat as stream end.
                    try:
                        raw_line = await asyncio.wait_for(
                            lines.__anext__(),
                            _POST_FINISH_GRACE if finish_seen
                            else (VLLM_STALL_TIMEOUT if first_data_seen else VLLM_PREFILL_TIMEOUT),
                        )
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError:
                        if finish_seen:
                            break
                        phase = "stalled mid-stream" if first_data_seen else "no first token (prefill)"
                        limit = VLLM_STALL_TIMEOUT if first_data_seen else VLLM_PREFILL_TIMEOUT
                        raise BackendTimeoutError(f"Backend {phase} for {limit:.0f}s — aborted") from None
                    line_count += 1
                    if tracing and raw_line:
                        trace.event(session_id, "upstream_sse", line=raw_line)
                    if not raw_line.startswith("data: "):
                        continue
                    first_data_seen = True
                    body = raw_line[6:]
                    if body.strip() == "[DONE]":
                        break

                    try:
                        chunk = json.loads(body)

                    except json.JSONDecodeError:
                        log.warning(f"[{session_id}] JSON decode error on line {line_count}: {body[:200]}")
                        continue

                    # A streaming backend reports errors as HTTP 200 + an error event,
                    # so they must be inspected here (they carry no "choices").
                    if isinstance(chunk.get("error"), dict):
                        err_msg = str(chunk["error"].get("message") or chunk["error"])[:300]
                        if "logprob" in err_msg.lower():
                            if asked_logprobs:
                                ui_logprobs_unsupported()
                            # Drop logprobs from the caller's request too, so the next
                            # supervisor attempt cannot fail the same way.
                            for _k in ("logprobs", "top_logprobs"):
                                payload.pop(_k, None)
                                request_data.pop(_k, None)
                            log.warning(
                                f"[{session_id}] LLM rejected logprobs: {err_msg} — "
                                f"stripped, retrying without them"
                            )
                            # End this attempt with no output: that is the signal the
                            # supervisor uses to retry, and the keys are gone by now.
                            break
                        raise RuntimeError(f"vLLM stream error: {err_msg}")

                    # Token usage arrives, when enabled, in a final chunk with NO
                    # choices — parse it before the empty-choices skip below.
                    usage = chunk.get("usage")
                    if usage:
                        token_count      = usage.get("completion_tokens", token_count)
                        reasoning_tokens = usage.get("reasoning_tokens", reasoning_tokens)
                        prompt_tokens    = usage.get("prompt_tokens", prompt_tokens)
                        trace_usage = usage
                        cached_tokens    = (
                            usage.get("prompt_tokens_details") or {}
                        ).get("cached_tokens", cached_tokens)

                    choices = chunk.get("choices", [])
                    if not choices and not usage:
                        continue

                    delta         = (choices[0].get("delta") or {}) if choices else {}
                    finish_reason = choices[0].get("finish_reason") if choices else None
                    if finish_reason:
                        trace_finish = finish_reason

                    # Collect per-token confidence data if the backend provided it.
                    if with_logprobs and choices:
                        for raw_entry in ((choices[0].get("logprobs") or {}).get("content") or []):
                            compact = _entry_to_compact(raw_entry)
                            if compact:
                                lp_buf.append(compact)
                                saw_logprobs = True

                    # Backends expose native reasoning as either field name.
                    reasoning_chunk: str = (
                        delta.get("reasoning")
                        or delta.get("reasoning_content")
                        or ""
                    )
                    content_chunk:   str = delta.get("content") or ""
                    tool_call_deltas = [
                        fragment for fragment in (delta.get("tool_calls") or [])
                        if isinstance(fragment, dict)
                    ]

                    if think_start_open and (reasoning_chunk or content_chunk):
                        think_start_open = False
                        if reasoning_chunk and not content_chunk:
                            in_think_tag = False  # the backend separates reasoning itself
                    # Inline <think>…</think> in content, also when a tag is split across events
                    if think_carry or content_chunk:
                        content_chunk, inline_reasoning, in_think_tag, think_carry = _split_think(
                            think_carry + content_chunk, in_think_tag)
                        reasoning_chunk += inline_reasoning

                    # Fallback token estimate when the backend sent no usage for it
                    if not usage and content_chunk:
                        token_count += len(content_chunk.split())

                    # Map the buffered tokens onto this event's reasoning/content text.
                    lp_items = {
                        "r": _consume(len(reasoning_chunk)) if reasoning_chunk else [],
                        "c": _consume(len(content_chunk)) if content_chunk else [],
                    }

                    cum_thinking += len(reasoning_chunk)
                    cum_response += len(content_chunk)
                    if tracing:
                        trace_text["reasoning"].append(reasoning_chunk)
                        trace_text["content"].append(content_chunk)
                        trace_deltas["reasoning"] += bool(reasoning_chunk)
                        trace_deltas["content"] += bool(content_chunk)

                    yield (
                        content_chunk,
                        reasoning_chunk,
                        token_count,
                        reasoning_tokens,
                        lp_items,
                        prompt_tokens,
                        cached_tokens,
                        tool_call_deltas,
                        finish_reason,
                    )

                    if finish_reason:
                        if usage:
                            break  # usage already arrived with the finish chunk
                        # Keep reading briefly: the usage chunk and [DONE] follow
                        # the finish chunk with include_usage enabled.
                        finish_seen = True
                if think_carry:
                    # A held tag prefix that never completed is plain text of its channel
                    tail_r, tail_c = (think_carry, "") if in_think_tag else ("", think_carry)
                    cum_thinking += len(tail_r)
                    cum_response += len(tail_c)
                    if tracing:
                        trace_text["reasoning"].append(tail_r)
                        trace_text["content"].append(tail_c)
                    # Same shape as every other event; the finish reason was already yielded
                    yield (tail_c, tail_r, token_count, reasoning_tokens, {"r": [], "c": []},
                           prompt_tokens, cached_tokens, [], None)
            finally:
                await resp.aclose()

    finally:
        if asked_logprobs:
            if saw_logprobs:
                ui_logprobs_supported()
            else:
                # Toggle is on but the LLM silently ignored the request.
                ui_logprobs_unsupported()
        log.info(f"[{session_id}] Stream closed ({line_count} lines) — thinking={cum_thinking} chars  response={cum_response} chars  tokens≈{token_count}  reasoning_tokens={reasoning_tokens}  prompt_tokens={prompt_tokens}  logprobs={'yes' if saw_logprobs else 'no'}")
        if tracing:
            ended_by = sys.exc_info()[1]  # the exception in flight, if any (GeneratorExit: cut)
            trace.event(
                session_id, "upstream_end",
                end=_trace_end(ended_by), status=trace_status, finish_reason=trace_finish,
                usage=trace_usage, lines=line_count,
                duration_ms=round((time.monotonic() - trace_started) * 1000, 1),
                error=None if ended_by is None or isinstance(ended_by, GeneratorExit) else trace.error_text(ended_by),
                reasoning="".join(trace_text["reasoning"]), content="".join(trace_text["content"]),
                deltas=trace_deltas,
            )
