"""The supervision state machine.

``GenerationSupervisor`` owns one client request from parsing to response.  It
drives three nested loops, each with a single responsibility:

``run()``             outer *full restarts* — discard everything, start over
  ``_run_attempt()``  inner *recovery attempts* — stream once, then decide
    ``_ingest()``     per chunk — checkpoint healthy text, abort on degeneration

What happens after a stream ends is a short ordered list of recovery checks
(``_decide_*``): each either retries with a specific strategy or falls through.
Keeping them as separate methods means every strategy can be read, tested and
tuned on its own — the ordering in ``_post_stream`` is the contract.

Failure modes handled:

1. Thinking-budget exhaustion — thinking only, no answer → retry with thinking
   disabled and the interrupted reasoning injected as context.
2. Repetition/entropy degeneration — abort mid-stream, roll back to the last
   healthy checkpoint, continue from there.
3. Thinking loop — the same reasoning block verbatim, repeatedly → keep the
   reasoning up to the loop point and answer without thinking.
4. Semantic degeneration — the async verifier's three-strike rule pins the
   rollback checkpoint.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Tuple

from core.config import get_config_value
from core.constants import (
    ENTROPY_MAX_HEALTHY,
    ENTROPY_MIN_HEALTHY,
    MAX_FULL_RESTARTS,
    MAX_RECOVERY_ATTEMPTS,
    THINKING_BUDGET_EXHAUSTION_THRESHOLD,
    THINKING_CHARS_PER_TOKEN,
    THINKING_LOOP_MAX_REPEATS,
    THINKING_LOOP_MIN_CHARS,
)
from core.models import Checkpoint, DetectionResult, GenerationSession
from detection import SemanticProgressDetector, detect_content_type, ends_inside_tag
from instantrag.calls import (
    FORGED_RESULTS_RE, HOLD_MESSAGE_RE, CallRegistry, FoundCall, ends_in_open_call, find_calls, is_placeholder,
    results_line,
)
from instantrag.execution import run_block
from instantrag.instantrag import (
    backend_answers, block_window, content_call_mode, continue_final, cut_mode, dep_mode, effective_settings,
    instantrag_backend, overrides_applied, request_overrides,
    instantrag_enabled, max_rounds, parallel_calls, prefill_mode, resume_mode,
)
from instantrag.resume import ResumePrefix, build_resume_request, build_round_prefix
from instantrag.thalabus_query_client import caller_from_extension
from recovery import (
    CheckpointManager,
    build_continuation_messages,
    build_nothink_request,
    is_thinking_exhausted,
)
from response import build_response, clip_logprobs, estimate_token_split
from streaming import BackendHTTPError, ToolCallAccumulator, stream_from_vllm
from translation import TranslationService, apply_translations
from ui import (
    ui_add_checkpoint,
    ui_add_llm_input,
    ui_add_thalabus_time,
    ui_logprobs_requested,
    ui_mark_checkpoint_instantrag,
    ui_relabel_last_checkpoint,
    ui_start_interaction,
    ui_update_checkpoint_semantic,
    ui_update_thinking_tokens,
    ui_update_token_counts,
    ui_update_ttft,
)
from utils import get_logger, print_block, print_thinking_block, trace

from .request_context import RequestContext, parse_request
from .telemetry import log_llm_input, log_telemetry, message_texts, summarize_messages

log = get_logger()

DEFAULT_MAX_TOKENS = 32768
MAX_TOKENS_CEILING = 36768
THINKING_SNIPPET_CHARS = 2000
REJECT_EXCERPT_CHARS = 1000
REJECT_EXCERPT_TAIL = 500


class _Action(Enum):
    FINISH = "finish"
    RETRY_ATTEMPT = "retry_attempt"
    RESUME = "resume"  # InstantRAG: next attempt carries the results, uses no recovery slot


@dataclass
class _Verdict:
    """What the supervisor does next."""

    action: _Action
    content: str = ""

    @property
    def is_final(self) -> bool:
        return self.action is _Action.FINISH


@dataclass
class _Event:
    """One streamed backend event."""

    content: str = ""
    reasoning: str = ""
    tokens: int = 0
    reasoning_tokens: int = 0
    lp: dict = field(default_factory=dict)
    prompt_tokens: int = 0
    cached_tokens: Optional[int] = None
    tool_call_deltas: list = field(default_factory=list)
    finish_reason: Optional[str] = None


@dataclass
class _Attempt:
    """Mutable state of a single streaming attempt."""

    checkpoint_start:    int = 0            # session checkpoints when the attempt began
    start_tokens:        int = 0            # session token count when the attempt began
    prompt_tokens:       int = 0            # input tokens reported by this attempt
    cached_tokens:       Optional[int] = None
    token_count:         int = 0            # output tokens reported by this attempt
    thinking_text:       str = ""
    response_text:       str = ""
    candidate_text:      str = ""           # accumulated text + this attempt's response
    thinking_char_count: int = 0            # thinking length while content is still empty
    first_token_seen:    bool = False
    aborted:             Optional[DetectionResult] = None
    detection:           Optional[DetectionResult] = None
    prev_cp_len:         int = 0            # char offset for slice-printing
    prev_thinking_len:   int = 0            # thinking offset for thinking checkpoints
    thinking_cp_deferred: bool = False      # reasoning boundary reached inside a tag
    thinking_flushed:    bool = False       # reasoning tail already shown once the answer began
    block:               Optional["_Block"] = None  # tool calls collected in this attempt (11.2)
    scan_from:           dict = field(default_factory=lambda: {"reasoning": 0, "content": 0})
    forged_from:         dict = field(default_factory=lambda: {"reasoning": 0, "content": 0})
    resumed:             bool = False       # continues the previous round (INSTANTRAG_RESUME=continue)
    thinking_start_wall: Optional[float] = None
    thinking_elapsed:    float = 0.0
    pending_lp_r:        list = field(default_factory=list)  # thinking tokens awaiting a checkpoint
    pending_lp_c:        list = field(default_factory=list)  # content tokens awaiting a checkpoint
    lp_c_all:            list = field(default_factory=list)  # every accepted content token
    nothink:             bool = False       # thinking already disabled for this attempt
    thinking_loop:       Optional[Tuple[str, int]] = None    # (reason, thinking chars to keep)
    thinking_cp_ends:    list = field(default_factory=list)  # len(thinking_text) at each checkpoint
    chunk_seen:          dict = field(default_factory=dict)  # normalized block -> (first end, count)
    tool_calls:          ToolCallAccumulator = field(default_factory=ToolCallAccumulator)
    finish_reason:       Optional[str] = None   # backend's reason for this attempt


@dataclass
class _Block:
    """The tool calls of one block (tools/PROTOCOL.md 11.2): from the first new call until the
    hold message, a channel switch, the end of the stream or the collection window."""

    channel: str                    # "reasoning" or "content"
    calls: list                     # FoundCall; content positions refer to accumulated + response text
    first_at: float                 # time.time() of the first and the last call
    last_at: float
    last_end: int                   # end of the last call in its channel's text
    other_len: int                  # length of the other channel when the block began
    done: bool = False
    reason: str = ""                # hold, channel, end, window or forged
    cut_at: Optional[float] = None


def _entropy_display(entropy: Optional[float]) -> str:
    return "N/A" if entropy is None else f"{entropy:.2f}"


def _entropy_suffix(entropy: Optional[float]) -> str:
    return "" if entropy is None else f" | entropy: {entropy:.2f}"


def _chunk_label(attempt: int, max_attempts: int) -> str:
    """Suffix shared by every rejection message, e.g. ``attempt 2/4``."""
    return f"attempt {attempt + 1}/{max_attempts}"


class GenerationSupervisor:
    """Supervises one generation from parsed request to final response."""

    def __init__(
        self,
        context: RequestContext,
        request_id: Optional[str] = None,
        *,
        request: Optional[object] = None,
        authorization: Optional[str] = None,
    ) -> None:
        self.context = context
        self.request = request
        self.authorization = authorization

        self.session = GenerationSession(
            request_id=request_id or str(uuid.uuid4()),
            model=context.model,
            messages=list(context.messages),
            original_request=dict(context.request_data),
            thinking_was_requested=bool(
                context.thinking_budget_tokens is not None and context.thinking_budget_tokens > 0
            ),
            translation_language=context.translate_to or "",
        )

        log.info(
            f"[{self.session.request_id}] Starting generation — model={self.session.model}  "
            f"enable_thinking={context.enable_thinking}  "
            f"thinking_budget={context.thinking_budget_tokens}  "
            f"reasoning_effort={context.reasoning_effort}"
        )
        ui_start_interaction(
            self.session.request_id, self.session.model,
            context.thinking_budget_tokens, context.enable_thinking,
            context.model_parameters, context.agent_name, context.goal_id,
            self.session.messages,
        )

        self.semantic = SemanticProgressDetector(self.session.request_id)
        self.translation_svc: Optional[TranslationService] = (
            TranslationService(self.session.request_id, context.translate_to)
            if context.translate_to else None
        )

        # State that is reset on every full restart
        self.cp_manager = CheckpointManager()
        self.accumulated_text: str = ""
        self.current_request: dict = dict(context.request_data)
        self.initial_thinking_text: str = ""
        self.thinking_exhausted: bool = False
        self.last_checkpoint_token: int = 0
        self.attempt_index: int = 0
        self._attempt_label = ""
        self._registry = CallRegistry()     # ids and results of this request's tool calls
        self._calls_closed = False          # round limit used up: no more cuts (11.8)
        self._client_messages = list(self.session.messages)  # without any <RESULTS> message
        self._resume_prefix: Optional[ResumePrefix] = None   # prefix of the last continued round
        self._resume_fallback_used = False  # a rejected continuation (4xx) was restarted once
        self._resume_rejected_status: Optional[int] = None  # its status: the rest stays restart
        self._attempt_cards: list = []      # (channel, start, end, ui index) of this attempt's cards
        self._resume_pending = False        # the next attempt continues block 1
        self._resume_reasoning = ""         # block 1 up to the call + results, shown before the continuation
        self._resume_in_think = False       # the continuation starts inside an open <think>
        self._close_think_used = False      # a think left open was closed once (11.6)
        self.restart_index: int = 0         # full restart the current attempt belongs to
        self._request_reason = "initial"    # why current_request was built (LLM-IN record)

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def run(self) -> Tuple[dict, GenerationSession]:
        """Supervise the generation and return ``(response, session)``; per-request InstantRAG
        switches from the de2generator block apply to this request only (PROTOCOL.md 11.10)."""
        accepted, ignored = ({}, [])
        if instantrag_enabled():
            accepted, ignored = request_overrides(self.context.extension.get("instantrag"))
        with overrides_applied(accepted):
            return await self._supervise(accepted, ignored)

    async def _supervise(self, overrides: dict, ignored: list) -> Tuple[dict, GenerationSession]:
        owner_task = asyncio.current_task()
        if owner_task is not None:
            owner_task.add_done_callback(self._shutdown_background_services)

        max_attempts = MAX_RECOVERY_ATTEMPTS
        max_restarts = MAX_FULL_RESTARTS
        if instantrag_enabled():  # the condition of this request, for measurements
            trace.event(self.session.request_id, "instantrag_settings", **effective_settings(),
                        overrides=overrides, ignored=ignored)
            # The dependency rule of this request: v2.1 (<DEP>) or v2.2 (<DEP:id>, section 12)
            self._registry = CallRegistry(dep_mode())

        for full_restart in range(max_restarts + 1):
            self._begin_restart(full_restart)

            # ``attempt`` numbers every upstream call; ``used`` counts recovery slots.
            # An InstantRAG resume is not a recovery: its attempt takes no slot.
            attempt = 0
            used = 0
            while used <= max_attempts:
                self.attempt_index = attempt
                self._attempt_label = _chunk_label(used, max_attempts)
                verdict = await self._run_attempt(attempt)
                if verdict.is_final:
                    return await self._finalize(verdict.content)
                attempt += 1
                if verdict.action is not _Action.RESUME:
                    used += 1

            # All recovery attempts failed; a full restart is still a distinct option
            if full_restart < max_restarts:
                continue

            log.error(
                f"[{self.session.request_id}] Max full restarts ({max_restarts}) "
                f"reached after {max_attempts + 1} recovery attempts each. "
                f"Returning best available output."
            )
            print_block("max full restarts reached — returning best output",
                        False, self.accumulated_text)
            ui_add_checkpoint(
                self.session.request_id, "error",
                "max full restarts reached — returning best output",
                self.accumulated_text[-REJECT_EXCERPT_TAIL:],
            )
            return await self._finalize_incomplete()

        log.error(
            f"[{self.session.request_id}] Unexpected: outer loop completed without "
            f"returning. This should never happen."
        )
        if self.translation_svc is not None:
            self.translation_svc.shutdown()
        return await self._finalize_incomplete()

    def _shutdown_background_services(self, _task: "asyncio.Task") -> None:
        """Stop the verifier/translator thread pools when the owning task goes away."""
        self.semantic.shutdown()
        if self.translation_svc is not None:
            self.translation_svc.shutdown()

    async def _finalize_incomplete(self) -> Tuple[dict, GenerationSession]:
        """Return the best output when recovery gave up: no attempt was accepted.

        The text is whatever healthy checkpoints survived, so it is cut short by
        de²generator, not finished by the model — reported as ``length``.  Tool
        calls of discarded attempts are not returned.
        """
        self.session.tool_calls = []
        self.session.finish_reason = "length"
        return await self._finalize(self.accumulated_text)

    async def _finalize(self, content: str) -> Tuple[dict, GenerationSession]:
        """Close background services, flush translations and build the response."""
        self.semantic.shutdown()
        await apply_translations(self.session, self.translation_svc)
        return build_response(self.session, content, self.thinking_exhausted), self.session

    def _begin_restart(self, full_restart: int) -> None:
        """Reset all generation state and rebuild the per-restart services."""
        if full_restart > 0:
            log.warning(
                f"[{self.session.request_id}] Full restart {full_restart}/{MAX_FULL_RESTARTS} "
                f"— clearing all checkpoints and starting from original request"
            )
            print_block(
                f"full restart {full_restart}/{MAX_FULL_RESTARTS} "
                f"— clearing state and restarting from original request", False, "",
            )
            ui_add_checkpoint(
                self.session.request_id, "error",
                f"max recovery attempts reached — full restart "
                f"{full_restart}/{MAX_FULL_RESTARTS} from original request", "",
            )
            self.session.checkpoints.clear()
            self.session.token_count = 0
            self.session.recovery_attempts = 0
            self.session.rejected_checkpoints_count = 0
            self.session.rejected_checkpoints_tokens = 0
            self._restart_semantic_detector()
            self._restart_translation_service()

        self.cp_manager = CheckpointManager()
        self.last_checkpoint_token = 0
        self.accumulated_text = ""
        self.current_request = self._original_request()
        self.restart_index = full_restart
        self._request_reason = "initial" if full_restart == 0 else "full_restart"
        self.initial_thinking_text = ""
        self.thinking_exhausted = False
        self._resume_pending = False        # a full restart starts from the original request
        self._resume_prefix = None

    def _original_request(self) -> dict:
        """A fresh copy of the (sanitised) client request.

        ``chat_template_kwargs`` is copied deeply enough that one attempt can never
        modify the client's request or a later attempt's payload by accident.
        """
        request = dict(self.context.request_data)
        request["messages"] = list(self.session.messages)  # includes injected RAG results
        if isinstance(request.get("chat_template_kwargs"), dict):
            request["chat_template_kwargs"] = dict(request["chat_template_kwargs"])
        return request

    def _client_request(self) -> dict:
        """The original request with the client's messages only (no <RESULTS> message): the
        base of a continued round, whose results sit in the partial assistant turn instead."""
        request = self._original_request()
        request["messages"] = list(self._client_messages)
        return request

    def _continuation_request(self, checkpoint_text: str) -> dict:
        """The original request, asking the model to continue from ``checkpoint_text``."""
        request = self._original_request()
        request["messages"] = build_continuation_messages(self.session.messages, checkpoint_text)
        return request

    def _restart_semantic_detector(self) -> None:
        """A fresh three-strike count: the old one belongs to discarded output."""
        self.semantic.shutdown()
        self.semantic = SemanticProgressDetector(self.session.request_id)

    def _restart_translation_service(self) -> None:
        """Pending translations of a rejected attempt are worthless — start over."""
        if self.translation_svc is not None:
            self.translation_svc.shutdown()
            self.translation_svc = (
                TranslationService(self.session.request_id, self.context.translate_to)
                if self.context.translate_to else None
            )

    # ── one streaming attempt ────────────────────────────────────────────────

    async def _run_attempt(self, attempt: int) -> _Verdict:
        """Stream once, ingest every chunk, then decide what happens next."""
        state = self._begin_attempt()
        try:
            async for event in self._stream(start_in_think=state.resumed and self._resume_in_think):
                if await self._client_gone():
                    break
                if await self._ingest(event, state):
                    break
        except BackendHTTPError as exc:
            verdict = self._continuation_rejected(state, exc)
            if verdict is None:
                raise
            return verdict
        return await self._post_stream(attempt, state)

    def _continuation_rejected(self, state: _Attempt, exc: BackendHTTPError) -> Optional[_Verdict]:
        """A backend that rejects a continued round (4xx, e.g. an unknown field) gets the same
        round once more in the restart form (PROTOCOL.md 11.1); every other error propagates.
        The rest of the request stays in the restart form (sticky, see _decide_tool_round)."""
        if not (state.resumed and 400 <= exc.status_code < 500) or self._resume_fallback_used:
            return None
        session = self.session
        self._resume_fallback_used = True
        self._resume_rejected_status = exc.status_code
        log.warning(f"[{session.request_id}] InstantRAG: continuation rejected with HTTP "
                    f"{exc.status_code} — same round once more as a restart")
        trace.event(session.request_id, "instantrag_resume", mode="restart",
                    fallback=f"continuation rejected with HTTP {exc.status_code}")
        self._resume_prefix = None
        self._resume_reasoning = ""
        self.initial_thinking_text = ""
        self.current_request = self._original_request()   # client messages + all results
        self._request_reason = "instantrag:fallback_4xx"
        return _Verdict(_Action.RESUME)

    def _begin_attempt(self) -> _Attempt:
        chat_template_kwargs = self.current_request.get("chat_template_kwargs") or {}
        if self.attempt_index == 0:
            log.debug(
                f"[{self.session.request_id}] Initial attempt: "
                f"chat_template_kwargs present="
                f"{('chat_template_kwargs' in self.current_request)}, "
                f"enable_thinking={chat_template_kwargs.get('enable_thinking', True)}, "
                f"content={chat_template_kwargs}"
            )
        resumed, self._resume_pending = self._resume_pending, False
        self._attempt_cards = []
        return _Attempt(
            checkpoint_start=len(self.session.checkpoints),
            start_tokens=self.session.token_count,
            first_token_seen=self.session.ttft_seconds is not None,
            prev_cp_len=len(self.accumulated_text),
            nothink=chat_template_kwargs.get("enable_thinking") is False,
            resumed=resumed,
            # content positions refer to accumulated + response text; older text is not scanned
            scan_from={"reasoning": 0, "content": len(self.accumulated_text)},
            forged_from={"reasoning": 0, "content": len(self.accumulated_text)},
        )

    async def _client_gone(self) -> bool:
        """True once the client has disconnected; the stream is then abandoned."""
        if self.request is None or not await self.request.is_disconnected():
            return False
        log.warning(f"[{self.session.request_id}] Client disconnected; aborting stream")
        return True

    def _record_llm_input(self) -> None:
        """Log and broadcast what this attempt sends upstream: roles, lengths, previews.

        The log gets the previews only; the UI also gets the full message texts for
        its expanded view. Only ``current_request``'s messages and two settings are
        read — never the authorization header, keys, endpoints or environment values.
        """
        messages = self.current_request.get("messages")
        summary = summarize_messages(messages)
        log_llm_input(
            self.session, restart=self.restart_index, attempt=self.attempt_index,
            reason=self._request_reason, request=self.current_request, summary=summary,
        )
        ui_add_llm_input(
            self.session.request_id, self.restart_index, self.attempt_index,
            self._request_reason, summary, full_texts=message_texts(messages),
        )
        # Request trace (--trace): the stream client writes the exact payload with this
        trace.set_attempt(
            self.session.request_id, restart=self.restart_index, attempt=self.attempt_index,
            reason=self._request_reason,
            endpoint_source="model_endpoint" if self.context.extension.get("model_endpoint") else "default",
        )

    async def _stream(self, start_in_think: bool = False) -> AsyncIterator[_Event]:
        """Yield backend events for the request currently held in ``current_request``.

        ``start_in_think``: the request ends inside an open ``<think>`` (InstantRAG
        continuation), so the stream client reads content up to ``</think>`` as reasoning.
        """
        self._record_llm_input()
        # Passed only when set, so stand-in stream functions without it keep working
        extra = {"start_in_think": True} if start_in_think else {}
        async for (
            content_chunk, reasoning_chunk, tokens, reasoning_tokens, lp_items,
            prompt_tokens, cached_tokens, tool_call_deltas, finish_reason,
        ) in stream_from_vllm(
            self.current_request,
            self.session.request_id,
            vllm_endpoint=self.context.endpoint,
            authorization=self.authorization,
            with_logprobs=ui_logprobs_requested(),
            top_logprobs=int(get_config_value("logprobs.top_logprobs", default=5) or 5),
            **extra,
        ):
            yield _Event(
                content=content_chunk,
                reasoning=reasoning_chunk,
                tokens=tokens,
                reasoning_tokens=reasoning_tokens,
                lp=lp_items or {},
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                tool_call_deltas=tool_call_deltas or [],
                finish_reason=finish_reason,
            )

    # ── per-chunk ingestion ──────────────────────────────────────────────────

    async def _ingest(self, event: _Event, state: _Attempt) -> bool:
        """Fold one event into the attempt state.

        Returns True when the stream must be aborted (degeneration, thinking loop,
        thinking-budget exhaustion) — the reason is recorded on ``state``.
        """
        session = self.session

        state.thinking_text += event.reasoning
        state.response_text += event.content
        state.tool_calls.add(event.tool_call_deltas)
        if event.finish_reason:
            state.finish_reason = event.finish_reason
        state.pending_lp_r += event.lp.get("r") or []
        state.pending_lp_c += event.lp.get("c") or []
        state.lp_c_all += event.lp.get("c") or []

        if event.reasoning and state.thinking_start_wall is None:
            state.thinking_start_wall = time.time()
        if event.content and state.thinking_start_wall is not None:
            state.thinking_elapsed += time.time() - state.thinking_start_wall
            state.thinking_start_wall = None

        state.token_count = event.tokens
        session.token_count = state.start_tokens + event.tokens
        session.thinking_tokens = event.reasoning_tokens
        ui_update_thinking_tokens(session.request_id, event.reasoning_tokens)
        if event.prompt_tokens:
            state.prompt_tokens = max(state.prompt_tokens, int(event.prompt_tokens))
        if event.cached_tokens is not None:
            state.cached_tokens = int(event.cached_tokens)

        # Live input/reasoning/answer estimates for the header token pill
        est_reasoning, est_answer = estimate_token_split(
            session.token_count,
            len(session.thinking_text or ""),
            len(self.accumulated_text) + len(state.response_text),
        )
        ui_update_token_counts(
            session.request_id,
            session.input_tokens + state.prompt_tokens,
            session.token_count,
            est_reasoning,
            est_answer,
        )

        if not state.first_token_seen and (
            event.content or event.reasoning or event.tool_call_deltas
            or event.tokens > 0 or event.reasoning_tokens > 0
        ):
            session.ttft_seconds = time.time() - session.start_time
            state.first_token_seen = True
            ui_update_ttft(session.request_id, session.ttft_seconds)

        # Track the character count during the thinking phase (until real tokens arrive)
        if not state.response_text.strip() and event.reasoning:
            state.thinking_char_count = len(state.thinking_text)

        # Preserve thinking across recovery: only the first attempt defines it; a resumed
        # attempt extends block 1 (up to the call + results) with its continuation
        if self.attempt_index == 0:
            session.thinking_text = state.thinking_text
        elif state.resumed:
            session.thinking_text = self._resume_reasoning + state.thinking_text

        if self._thinking_budget_reached(state):
            return True

        stop = await self._checkpoint_event(event, state)
        # --instantrag: collect tool calls after the cards of this event exist (pills, verdicts);
        # the stream stops once their block has ended
        return self._scan_calls(event, state) or stop

    async def _checkpoint_event(self, event: _Event, state: _Attempt) -> bool:
        """Checkpoints of one event; True when the stream must be aborted."""
        session = self.session
        candidate_text = self.accumulated_text + state.response_text

        # The answer begins: show the reasoning tail first, so no blue block lands after a green one
        if (event.content and not state.thinking_flushed and self.context.enable_thinking
                and state.thinking_text[state.prev_thinking_len:].strip()):
            state.thinking_flushed = True
            if self._take_thinking_checkpoint(state):
                return True
        # ── thinking phase: reasoning exists but no content yet ──────────────
        if not state.response_text.strip() and state.thinking_text.strip():
            return await self._checkpoint_thinking(event, state)

        if not self.cp_manager.should_checkpoint(
            candidate_text, event.content, session.token_count,
            self.last_checkpoint_token, state.prev_cp_len,
        ):
            return False

        detection = self.cp_manager.health_check(candidate_text)
        if detection.severity == "critical" and session.checkpoints:
            # Abort early — the post-stream block performs the rollback
            state.aborted = detection
            return True
        if detection.severity != "critical":
            return await self._checkpoint_content(candidate_text, state, detection)
        return False

    def _thinking_budget_reached(self, state: _Attempt) -> bool:
        """Abort early instead of waiting for a stream that will never answer."""
        budget = self.context.thinking_budget_tokens
        if (budget is None or state.response_text.strip() or state.tool_calls
                or not state.thinking_text.strip()):
            return False
        estimate = len(state.thinking_text) / THINKING_CHARS_PER_TOKEN
        if estimate < budget * THINKING_BUDGET_EXHAUSTION_THRESHOLD:
            return False
        log.warning(
            f"[{self.session.request_id}] Thinking budget reached during streaming: "
            f"{len(state.thinking_text)} chars ≈ {estimate:.0f} tokens "
            f"(budget: {budget} tokens) — aborting stream early"
        )
        return True

    async def _checkpoint_thinking(self, event: _Event, state: _Attempt) -> bool:
        """Checkpoint reasoning on a paragraph break, and watch for a thinking loop.

        Returns True when a thinking loop was detected (the stream must stop).
        """
        thinking_delta = len(state.thinking_text) - state.prev_thinking_len
        thinking_budget = self.context.thinking_budget_tokens
        # Checkpoints are created when thinking was requested OR when thinking happens
        # unexpectedly (enable_thinking=True without an explicit budget leaves the
        # budget None, so the first condition alone would miss it).
        thinking_requested = (
            (thinking_budget is not None and thinking_budget > 0) or self.context.enable_thinking
        )
        if not (thinking_requested and thinking_delta > 0):
            return False
        if not ("\n\n" in event.reasoning or state.thinking_cp_deferred):
            return False
        # Never cut between '<' and '>': hold the boundary until the tag is complete
        state.thinking_cp_deferred = ends_inside_tag(state.thinking_text)
        if state.thinking_cp_deferred:
            return False
        return self._take_thinking_checkpoint(state)

    def _take_thinking_checkpoint(self, state: _Attempt) -> bool:
        """Checkpoint the reasoning not yet shown; True when a thinking loop was detected."""
        session = self.session
        entropy = self.cp_manager.get_last_checkpoint_entropy(state.thinking_text)
        session.checkpoints.append(Checkpoint(
            token_position   = state.thinking_char_count,
            generated_text   = self.accumulated_text + state.thinking_text,
            metrics_snapshot = {"thinking_checkpoint": True},
            entropy          = entropy,
        ))

        # Show the thinking added since the last checkpoint, not the tail of all of it
        thinking_chunk = state.thinking_text[state.prev_thinking_len:]
        snippet = thinking_chunk[:THINKING_SNIPPET_CHARS]
        state.prev_thinking_len = len(state.thinking_text)
        self.last_checkpoint_token = state.thinking_char_count

        print_thinking_block("checkpoint", snippet)
        label = f"thinking @ CHAR- {state.thinking_char_count}{_entropy_suffix(entropy)}"
        ui_cp_idx = ui_add_checkpoint(
            session.request_id, "thinking", label,
            snippet, entropy, token_lps=state.pending_lp_r, full_text=thinking_chunk,
        )
        self._trace_card(ui_cp_idx, "thinking", label, state.prev_thinking_len - len(thinking_chunk),
                         state.prev_thinking_len, thinking_chunk)
        state.pending_lp_r = []
        log.info(f"[{session.request_id}] Checkpoint saved (entropy={_entropy_display(entropy)})")

        global_cp_idx = len(session.checkpoints) - 1
        local_cp_idx = global_cp_idx - state.checkpoint_start
        context_text = (
            state.thinking_text[:state.prev_thinking_len - len(thinking_chunk)]
            if state.prev_thinking_len > 0 else ""
        )
        if state.resumed:  # the continuation is judged against block 1, not in isolation
            context_text = self._resume_reasoning + context_text
        # Verdicts go to this card: UI-only cards make UI and session indices differ
        self.semantic.submit(
            local_cp_idx, thinking_chunk, context_text, ui_cp_idx,
            ui_update_checkpoint_semantic,
        )

        self._detect_thinking_loop(thinking_chunk, state)
        if state.thinking_loop is not None:
            log.warning(
                f"[{session.request_id}] Thinking loop detected: {state.thinking_loop[0]} "
                f"at {len(state.thinking_text)} chars — aborting stream"
            )
            return True
        return False

    # ── tool calls (--instantrag, tools/PROTOCOL.md section 11) ─────────────

    def _scan_calls(self, event: _Event, state: _Attempt) -> bool:
        """Collect new tool calls into the attempt's block; True once the block has ended.

        Calls are found in the text of each channel (not at checkpoints): a tag can only
        complete with ">", so the texts are scanned only then; the end conditions are checked
        on every event while a block is open.
        """
        if not instantrag_enabled() or self._calls_closed:
            return False
        if state.block is not None and state.block.done:
            return True
        if ">" in event.reasoning or ">" in event.content:
            self._collect_calls(state, "reasoning", state.thinking_text)
            self._collect_calls(state, "content", self.accumulated_text + state.response_text)
        self._note_forged_results(state)
        return self._block_ended(state)

    def _note_forged_results(self, state: _Attempt) -> None:
        """<RESULTS> written by the model outside a block (before its first call, or with no
        call at all): traced, not cut (11.2). After a call of the block _block_ended cuts."""
        block = state.block
        for channel, text in (("reasoning", state.thinking_text),
                              ("content", self.accumulated_text + state.response_text)):
            if block is not None and channel == block.channel:
                text = text[:block.calls[0].start]
            start = state.forged_from[channel]
            match = FORGED_RESULTS_RE.search(text, start)
            if match is None:  # keep a short tail: the tag may arrive split over events
                state.forged_from[channel] = max(start, len(text) - 12)
                continue
            state.forged_from[channel] = match.end()
            self._trace_forged(channel, text, match.start(), cut=False)

    def _trace_forged(self, channel: str, text: str, at: int, cut: bool) -> None:
        trace.event(self.session.request_id, "instantrag_forged", round=self._registry.round + 1,
                    channel=channel, at=at, cut=cut, text=text[at:at + 60])

    def _collect_calls(self, state: _Attempt, channel: str, text: str) -> None:
        start = state.scan_from[channel]
        found = find_calls(text[start:], base=start, mode=self._registry.mode)
        if not found:
            return
        state.scan_from[channel] = found[-1].end
        for call in found:
            self._consider_call(state, channel, call, text)

    def _consider_call(self, state: _Attempt, channel: str, call: FoundCall, text: str) -> None:
        """Placeholder, unanswerable, already answered or part of the block."""
        session = self.session
        where = "thinking" if channel == "reasoning" else "content"
        if is_placeholder(call):  # e.g. a quoted prompt example: never run, no pill, no error
            trace.event(session.request_id, "instantrag_placeholder", where=where, call=call.raw)
            return
        if not backend_answers(call):
            self._trace_instantrag(where, call.raw, None, "ignored: the backend has no answer")
            return
        block = state.block
        now = time.time()
        if block is None:
            # Also a repeated call starts a block: it is cut, answered from the cache and counts
            # as a round (PROTOCOL.md 11.13 Q20)
            other = state.response_text if channel == "reasoning" else state.thinking_text
            state.block = _Block(channel, [call], now, now, call.end, len(other))
        elif block.done:
            self._trace_instantrag(where, call.raw, None, "ignored: after the cut")
            return
        elif channel != block.channel:
            self._trace_instantrag(where, call.raw, None, "ignored: other channel than the block")
            return
        elif block_window() == 0:  # one round per call: the cut follows the first call
            self._trace_instantrag(where, call.raw, None, "ignored: after the cut")
            return
        elif FORGED_RESULTS_RE.search(text, block.last_end, call.start):
            # forged results before this call (same event): the block ends there (11.2)
            self._trace_instantrag(where, call.raw, None, "ignored: after forged results")
            return
        elif reason := self._ended_before(block, text, call.start, self._registry.mode):
            # the hold message or the full window came before this call, in the same event: the
            # block ended there, whatever the size of the backend's deltas (11.13 Q6, Q7)
            self._end_block(state, reason)
            self._trace_instantrag(where, call.raw, None, "ignored: after the cut")
            return
        else:
            block.calls.append(call)
            block.last_at, block.last_end = now, call.end
        self._trace_instantrag(where, call.raw, None, "collected")

    @staticmethod
    def _ended_before(block: _Block, text: str, start: int, mode: str = "v2.1") -> str:
        """Why the block ended in the text between its last call and ``start``: the hold message
        or the full window (11.13 Q6, Q7); empty while it is still open there."""
        gap = text[block.last_end:start]
        if HOLD_MESSAGE_RE.search(gap):
            return "hold"
        window = block_window()
        for length in range(window, len(gap) + 1):  # the first point where the window is full
            if not ends_in_open_call(gap[:length], mode) or length >= window + 200:
                return "window"
        return ""

    def _block_ended(self, state: _Attempt) -> bool:
        """End of the block (11.2): window 0 right after the first call; otherwise <RESULTS>
        written by the model, the hold message, a channel switch, or the window after the last
        call, never inside a tag."""
        block = state.block
        if block is None:
            return False
        if block.done:  # ended while its calls were collected (_ended_before)
            return True
        window = block_window()
        if block.channel == "reasoning":
            text, other = state.thinking_text, state.response_text
        else:
            text, other = self.accumulated_text + state.response_text, state.thinking_text
        after = text[block.last_end:]
        reason = ""
        forged = FORGED_RESULTS_RE.search(after)
        if window == 0:
            reason = "window"
        elif forged is not None:  # the model wrote results itself: cut now, they are dropped
            reason = "forged"
            self._trace_forged(block.channel, text, block.last_end + forged.start(), cut=True)
        elif HOLD_MESSAGE_RE.search(after):
            reason = "hold"
        elif other[block.other_len:].strip():
            reason = "channel"
        elif len(after) >= window and (not ends_in_open_call(after, self._registry.mode)
                                       or len(after) >= window + 200):
            reason = "window"
        if reason:
            self._end_block(state, reason)
        return bool(reason)

    @staticmethod
    def _end_block(state: _Attempt, reason: str) -> None:
        state.block.done, state.block.reason, state.block.cut_at = True, reason, time.time()

    def _instantrag_unchecked_tails(self, state: _Attempt) -> None:
        """--instantrag: a card for text no checkpoint has covered when it holds a call of the
        block, so every collected call shows in the UI. A short answer never reaches a content
        checkpoint, and reasoning cut after the last thinking checkpoint is never checkpointed;
        a content tail is never health-checked, so its card is "content", not "ok"."""
        block = state.block
        if block is None:
            return
        content_text = self.accumulated_text + state.response_text
        tails = (
            ("thinking", "reasoning", state.thinking_text, state.prev_thinking_len),
            ("content", "content", content_text, state.prev_cp_len),
        )
        for kind, channel, text, start in tails:
            tail = text[start:]
            if not tail.strip() or not any(call.start >= start for call in block.calls
                                           if block.channel == channel):
                continue
            label = f"{kind} (tail)"
            shown = tail[:THINKING_SNIPPET_CHARS] if kind == "thinking" else tail
            ui_cp_idx = ui_add_checkpoint(self.session.request_id, kind, label, shown, full_text=tail)
            self._trace_card(ui_cp_idx, kind, label, start, len(text), tail)

    def _mark_block_cards(self, block: _Block) -> None:
        """The InstantRAG pill only on cards holding calls of the executed block."""
        channel_kind = "thinking" if block.channel == "reasoning" else "content"
        for kind, start, end, ui_cp_idx in self._attempt_cards:
            if ui_cp_idx is None or kind != channel_kind:
                continue
            inside = [call.raw for call in block.calls if start <= call.start < end]
            if inside:
                ui_mark_checkpoint_instantrag(self.session.request_id, ui_cp_idx, " ".join(inside))

    def _trace_card(self, ui_cp_idx: Optional[int], channel: str, label: str,
                    start: int, end: int, text: str) -> None:
        """Request trace (--trace): a card with the character range of its block; the range
        is kept for the InstantRAG pills of this attempt."""
        self._attempt_cards.append(("content" if channel == "content" else "thinking",
                                    start, end, ui_cp_idx))
        trace.event(self.session.request_id, "checkpoint", channel=channel, label=label,
                    ui_index=ui_cp_idx, start=start, end=end, text=text)

    def _trace_instantrag(self, where: str, call: str, ui_cp_idx: Optional[int],
                          outcome: str) -> None:
        """Request trace (--trace): where a <RAG/> call was found and what became of it."""
        trace.event(self.session.request_id, "instantrag", where=where, call=call,
                    ui_index=ui_cp_idx, outcome=outcome)

    def _detect_thinking_loop(self, thinking_chunk: str, state: _Attempt) -> None:
        """Detect verbatim repeats, repetition-detector hits or verifier three-strike.

        Records how much thinking is worth keeping, so a retry can answer without
        redoing the reasoning that was still healthy.
        """
        state.thinking_cp_ends.append(len(state.thinking_text))

        normalized = " ".join(thinking_chunk.split())
        if len(normalized) >= THINKING_LOOP_MIN_CHARS:
            first_end, seen = state.chunk_seen.get(normalized, (len(state.thinking_text), 0))
            state.chunk_seen[normalized] = (first_end, seen + 1)
            if seen + 1 >= THINKING_LOOP_MAX_REPEATS:
                state.thinking_loop = (f"same thinking block repeated {seen + 1} times", first_end)

        if state.thinking_loop is None and self.cp_manager.repetition_critical(state.thinking_text):
            state.thinking_loop = (
                "repetition detector",
                state.thinking_cp_ends[max(0, len(state.thinking_cp_ends) - 4)],
            )

        if state.thinking_loop is None and self.semantic.rollback_triggered:
            keep_idx = min(
                self.semantic.rollback_local_idx or 0, len(state.thinking_cp_ends) - 1
            )
            state.thinking_loop = ("semantic verifier 3-strike", state.thinking_cp_ends[keep_idx])

    async def _checkpoint_content(
        self, candidate_text: str, state: _Attempt, detection: DetectionResult
    ) -> bool:
        """Commit a healthy checkpoint and fan it out to the UI, translator, verifier.

        Returns True when the verifier's three-strike rule aborts the stream.
        """
        session = self.session
        entropy = self.cp_manager.get_last_checkpoint_entropy(candidate_text)
        entropy_status = "ok"
        if entropy is not None and (entropy < ENTROPY_MIN_HEALTHY or entropy > ENTROPY_MAX_HEALTHY):
            entropy_status = "warning"

        session.checkpoints.append(Checkpoint(
            token_position   = session.token_count,
            generated_text   = candidate_text,
            metrics_snapshot = {"health_score": detection.score},
            entropy          = entropy,
            entropy_status   = entropy_status,
        ))
        self.cp_manager.increment_checkpoint_count()

        chunk_text = candidate_text[state.prev_cp_len:]
        state.prev_cp_len = len(candidate_text)
        self.last_checkpoint_token = session.token_count

        checkpoint_label = (
            f"checkpoint @ token {session.token_count}  "
            f"score={detection.score:.1f}{_entropy_suffix(entropy)}"
        )
        print_block(checkpoint_label, True, chunk_text)

        global_cp_idx = len(session.checkpoints) - 1
        ui_cp_idx = ui_add_checkpoint(
            session.request_id, "ok", checkpoint_label, chunk_text, entropy,
            token_lps=state.pending_lp_c,
        )
        self._trace_card(ui_cp_idx, "content", checkpoint_label, state.prev_cp_len - len(chunk_text),
                         state.prev_cp_len, chunk_text)
        state.pending_lp_c = []
        log.info(f"[{session.request_id}] Checkpoint saved (entropy={_entropy_display(entropy)})")

        # Content checkpoints only — thinking is never translated
        if self.translation_svc is not None:
            content_type = detect_content_type(chunk_text)
            log.debug(
                f"[{session.request_id}] Submitting checkpoint {global_cp_idx} for translation "
                f"({len(chunk_text)} chars, type={content_type})"
            )
            self.translation_svc.submit(global_cp_idx, chunk_text, content_type)

        # Async semantic validation runs in parallel and never blocks the stream
        local_cp_idx = global_cp_idx - state.checkpoint_start
        context_text = candidate_text[:state.prev_cp_len - len(chunk_text)]
        self.semantic.submit(
            local_cp_idx, chunk_text, context_text, ui_cp_idx,
            ui_update_checkpoint_semantic,
        )

        # A verifier result from an earlier checkpoint may already force a rollback
        if self.semantic.rollback_triggered:
            local_rollback = self.semantic.rollback_local_idx or 0
            global_rollback = state.checkpoint_start + local_rollback
            state.aborted = DetectionResult(
                score=0.0, severity="critical",
                reason=f"semantic 3-strike rollback to cp[{global_rollback}]",
            )
            log.warning(
                f"[{session.request_id}] Semantic rollback triggered mid-stream "
                f"→ cp[{global_rollback}]"
            )
            return True
        return False

    # ── after the stream ended ───────────────────────────────────────────────

    async def _post_stream(self, attempt: int, state: _Attempt) -> _Verdict:
        """Account for the attempt, then run the ordered recovery checks."""
        session = self.session
        log.warning(
            f"[{session.request_id}] POST-STREAM: thinking={len(state.thinking_text)} "
            f"response={len(state.response_text)} attempt={attempt}"
        )
        session.token_count = state.start_tokens + state.token_count
        session.input_tokens += state.prompt_tokens
        # Sum the cache hits over all attempts, matching input_tokens.
        if state.cached_tokens is not None:
            session.cached_input_tokens = (
                (session.cached_input_tokens or 0) + state.cached_tokens
            )

        if state.thinking_text.strip():
            log.info(
                f"[{session.request_id}] Full thinking text (attempt {attempt + 1}):\n"
                f"{state.thinking_text}"
            )
        if state.thinking_start_wall is not None:
            state.thinking_elapsed += time.time() - state.thinking_start_wall
        session.thinking_phase_duration += state.thinking_elapsed
        if state.response_text.strip():
            log.info(
                f"[{session.request_id}] Full response text (attempt {attempt + 1}):\n"
                f"{state.response_text}"
            )

        if state.block is not None and not state.block.done:
            self._end_block(state, "end")  # the stream ended inside the block
        self._preserve_thinking(attempt, state)
        self._checkpoint_unseen_thinking(attempt, state)
        self._instantrag_unchecked_tails(state)

        # A stream cut at an InstantRAG call ends in reasoning with no content by design;
        # that is no exhausted thinking phase (it would add a stall marker to the reply).
        if state.block is None and not state.tool_calls and is_thinking_exhausted(
                state.thinking_text, state.response_text, self.context.thinking_budget_tokens):
            self.thinking_exhausted = True
            log.info(
                f"[{session.request_id}] Thinking budget exhausted: "
                f"{len(state.thinking_text)} chars of thinking consumed"
            )

        decision: Optional[_Verdict] = (
            await self._decide_tool_round(state)
            or await self._decide_aborted(state)
            or await self._decide_thinking_loop(state)
            or await self._decide_close_think(state)
            or await self._decide_thinking_exhausted(state)
            or await self._decide_empty_after_thinking(state)
            or await self._decide_degenerated(state)
            or await self._decide_empty_final(state)
        )
        if decision is not None:
            # Request trace (--trace); a retry's or resume's reason is the one its check just set
            trace.event(session.request_id, "decision", verdict=decision.action.value,
                        reason=self._request_reason if decision.action is not _Action.FINISH else None)
            return decision
        trace.event(session.request_id, "decision", verdict="complete", reason=None)
        return await self._complete(attempt, state)

    def _preserve_thinking(self, attempt: int, state: _Attempt) -> None:
        """Keep the first attempt's reasoning, or adopt a later one if the first had none."""
        session = self.session
        if state.resumed:
            # Block 1 up to the call + results, then the continuation: later retries keep it
            self.initial_thinking_text = self._resume_reasoning + state.thinking_text
            session.thinking_text = self.initial_thinking_text
            log.info(
                f"[{session.request_id}] Attempt {attempt}: continuation of block 1 "
                f"({len(state.thinking_text)} new chars of thinking)"
            )
        elif attempt == 0:
            self.initial_thinking_text = state.thinking_text
            session.thinking_text = state.thinking_text
            log.info(
                f"[{session.request_id}] Attempt 0: captured thinking_text "
                f"({len(state.thinking_text)} chars)"
            )
        elif state.thinking_text.strip() and not self.initial_thinking_text.strip():
            session.thinking_text = state.thinking_text
            log.info(
                f"[{session.request_id}] Attempt {attempt}: using new thinking from recovery "
                f"({len(state.thinking_text)} chars)"
            )
        elif self.initial_thinking_text.strip():
            session.thinking_text = self.initial_thinking_text
            log.info(
                f"[{session.request_id}] Attempt {attempt}: preserving original thinking "
                f"({len(session.thinking_text)} chars)"
            )

    def _checkpoint_unseen_thinking(self, attempt: int, state: _Attempt) -> None:
        """Broadcast thinking the stream never checkpointed, so retries show it too.

        Short tool-call thoughts never contain "\\n\\n", so mid-stream thinking
        checkpoints are never created — without this the reasoning would be
        invisible on every retry and failure.
        """
        session = self.session
        if not (state.thinking_text.strip() and self.context.enable_thinking):
            log.info(f"[{session.request_id}] Attempt {attempt}: no thinking to preserve")
            return

        scoped = session.checkpoints[state.checkpoint_start:]
        has_thinking_checkpoint = any(
            getattr(cp, "metrics_snapshot", {}).get("thinking_checkpoint", False) for cp in scoped
        )
        if has_thinking_checkpoint:
            return

        snippet = state.thinking_text[:THINKING_SNIPPET_CHARS]
        session.checkpoints.insert(state.checkpoint_start, Checkpoint(
            token_position   = len(state.thinking_text),
            generated_text   = self.accumulated_text,
            metrics_snapshot = {"thinking_checkpoint": True},
        ))
        label = f"thinking @ CHAR-{len(state.thinking_text)} (attempt {attempt + 1})"
        ui_cp_idx = ui_add_checkpoint(
            session.request_id, "thinking", label, snippet,
            full_text=state.thinking_text,
        )
        self._trace_card(ui_cp_idx, "thinking", label, 0, len(state.thinking_text), state.thinking_text)
        log.info(
            f"[{session.request_id}] Early thinking checkpoint added "
            f"(attempt {attempt + 1}, {len(state.thinking_text)} chars)"
        )
        self.semantic.submit(0, snippet, "", ui_cp_idx, ui_update_checkpoint_semantic)

    def _thinking_tokens_emitted(self, state: _Attempt) -> int:
        return int(len((state.thinking_text or "").strip()) / THINKING_CHARS_PER_TOKEN)

    def _nothink_request(self, state: _Attempt) -> dict:
        """Retry request: prior reasoning injected as context, thinking switched off.

        After a resumed attempt the injected reasoning is block 1 plus its continuation.
        """
        thinking = (self._resume_reasoning + state.thinking_text) if state.resumed else state.thinking_text
        return build_nothink_request(self.context.request_data, self.session.messages, thinking)

    # ── ordered recovery checks ──────────────────────────────────────────────

    async def _decide_tool_round(self, state: _Attempt) -> Optional[_Verdict]:
        """0. InstantRAG: the stream was cut after a block of tool calls (PROTOCOL.md 11);
        run them, then continue the round (partial assistant turn) or restart with the results."""
        block = state.block
        if block is None:
            return None
        session = self.session
        limit_reached = session.instantrag_rounds >= max_rounds()
        plan = self._registry.plan(block.calls, limit_reached=limit_reached)
        parallel = parallel_calls()
        # Run here, after the cut: the stream loop that collected the calls is synchronous
        outcome = await run_block(plan, self._registry, backend=instantrag_backend(),
                                  parallel=parallel, request_id=session.request_id,
                                  caller=caller_from_extension(self.context.extension))
        results = outcome.line
        ui_add_thalabus_time(session.request_id,
                             [t.thalabus_ms for t in outcome.timings if t.thalabus_ms is not None])

        def since_start(moment: Optional[float]) -> Optional[float]:
            return None if moment is None else round((moment - session.start_time) * 1000, 1)

        trace.event(session.request_id, "instantrag_block", round=outcome.round,
                    channel=block.channel, reason=block.reason, calls=[c.raw for c in block.calls],
                    first_call_ms=since_start(block.first_at), last_call_ms=since_start(block.last_at),
                    cut_ms=since_start(block.cut_at),
                    window_wait_ms=round(((block.cut_at or block.last_at) - block.last_at) * 1000, 1),
                    pre_tool_ms=(round((outcome.first_start - block.cut_at) * 1000, 1)
                                 if outcome.first_start is not None and block.cut_at is not None else None),
                    parallel=parallel, wall_ms=outcome.wall_ms, sum_ms=outcome.sum_ms,
                    client_ms=outcome.client_ms)
        self._mark_block_cards(block)
        detail = (f"InstantRAG round {outcome.round} — {len(outcome.elements)} result(s), "
                  f"{'parallel' if parallel else 'serial'}, {outcome.wall_ms:.0f} ms; "
                  f"stream cut ({block.reason}) after {block.calls[-1].raw}")
        print_block(detail, False, results, note=self._attempt_label)
        ui_add_checkpoint(session.request_id, "instantrag_result", detail, results)
        if outcome.dependencies:          # mode v2.2: references of the block and their values (12.7)
            lines = [f"id {entry['dep']} ({entry['id']}) <- "
                     + ", ".join(f"{ref} = {entry['values'][ref]}" if ref in entry["values"] else ref
                                 for ref in entry["references"])
                     + f": {entry['status']}" for entry in outcome.dependencies]
            ui_add_checkpoint(session.request_id, "instantrag_dependencies",
                              f"InstantDEP round {outcome.round} — {len(lines)} call(s) with references",
                              "\n".join(lines))
        log.warning(f"[{session.request_id}] {detail}. {self._attempt_label}")
        log_telemetry(session, session.token_count, "InstantRAG", 0.0, "rag_resume")

        mode = resume_mode()
        content_call = content_call_mode() if block.channel == "content" else None
        previous = self._resume_prefix if state.resumed else None
        if mode == "continue" and self._resume_rejected_status is not None:
            # The backend rejected a continuation earlier in this request (live 2026-12-14:
            # HTTP 400 for continue_final_message): every later round restarts as well
            trace.event(session.request_id, "instantrag_resume", mode="restart", channel=block.channel,
                        round=outcome.round, sticky=True,
                        fallback=f"sticky: continuation rejected with HTTP {self._resume_rejected_status}")
            mode = "restart"
        elif mode == "continue" and content_call == "restart":
            # A call the model wrote in its visible answer: continuing after it ended in the
            # hold message (2026-12-07), a fresh attempt with the results answered
            trace.event(session.request_id, "instantrag_resume", mode="restart", channel="content",
                        fallback="INSTANTRAG_CONTENT_CALL=restart")
            mode = "restart"
        elif (mode == "continue" and block.channel == "reasoning" and previous is not None
              and previous.content is not None):
            trace.event(session.request_id, "instantrag_resume", mode="restart", channel="reasoning",
                        fallback="reasoning block after a closed think")
            mode = "restart"
        resume_request: Optional[dict] = None
        prefix: Optional[ResumePrefix] = None
        prefill = prefill_mode()
        if mode == "continue":
            # [system, user, assistant(prefix of the earlier rounds + this block + results)]
            # Every occurrence in the block, also a repeated one: the cut follows the last (11.13 Q20)
            if self._registry.mode == "v2.2":    # one element per call, with its number (12.5)
                spans = [(call.start, call.end, results_line([element]))
                         for call, element in zip(block.calls, outcome.elements)]
            else:
                elements = {entry.tool_id: entry.element for entry in self._registry.entries}
                spans = [(call.start, call.end, results_line([elements[item.tool_id]]))
                         for call, item in zip(block.calls, plan.items)]
            prefix = build_round_prefix(
                previous=previous, channel=block.channel, thinking=state.thinking_text,
                content=self.accumulated_text + state.response_text, spans=spans,
                results=results, cut=cut_mode(), content_call=content_call or "as_content",
            )
            with_params = continue_final()
            base = self._client_request()
            resume_request = build_resume_request(base, base["messages"], prefix,
                                                  prefill=prefill, continue_final=with_params)
            trace.event(session.request_id, "instantrag_resume", mode=mode, prefill=prefill,
                        continue_final=with_params, cut=cut_mode(), channel=prefix.channel,
                        content_call=content_call, round=outcome.round,
                        prefix_chars=len(prefix.visible_reasoning))

        # All results of the request as one user message (11.5): the restart form, and what
        # every later recovery (rollback, no-think retry, full restart) keeps
        session.messages = self._client_messages + [
            {"role": "user", "content": self._registry.all_results_line()}
        ]
        self.accumulated_text = ""
        self._restart_semantic_detector()
        self._restart_translation_service()
        if resume_request is not None:
            self._resume_prefix = prefix
            self._resume_reasoning = prefix.visible_reasoning
            self._resume_pending = True
            # Only think_content with the turn still inside <think> leaves it open in the
            # prompt; the model then writes its continued reasoning and </think> as content
            self._resume_in_think = prefill == "think_content" and prefix.content is None
            self.initial_thinking_text = self._resume_reasoning
            session.thinking_text = self._resume_reasoning
            self.current_request = resume_request
            self._request_reason = "instantrag:continue"
        else:
            self._resume_prefix = None
            self._resume_reasoning = ""
            self.initial_thinking_text = ""
            self.current_request = self._original_request()
            self._request_reason = "instantrag"
        session.instantrag_rounds += 1  # its own counter: a round is not a recovery
        if limit_reached:
            self._calls_closed = True     # the model writes on once more, then no more cuts
        return _Verdict(_Action.RESUME)

    async def _decide_aborted(self, state: _Attempt) -> Optional[_Verdict]:
        """1. Degeneration detected mid-stream: roll back to a healthy checkpoint."""
        if state.aborted is None:
            return None
        session = self.session

        if "semantic 3-strike" in state.aborted.reason and self.semantic.rollback_triggered:
            local_rollback = self.semantic.rollback_local_idx or 0
            global_rollback = state.checkpoint_start + local_rollback
            rollback_cp = (
                session.checkpoints[global_rollback]
                if global_rollback < len(session.checkpoints) else session.checkpoints[-1]
            )
            detector_name = "SemanticProgressDetector"
        else:
            rollback_cp = session.checkpoints[-1]
            detector_name = "RepetitionDetector"

        label = (
            f"degeneration ({detector_name}) score={state.aborted.score:.1f} "
            f"— rolling back to token {rollback_cp.token_position}"
        )
        print_block(label, False, state.response_text, note=self._attempt_label)
        log.warning(
            f"[{session.request_id}] Degeneration detected mid-stream ({detector_name}, "
            f"score={state.aborted.score:.1f}). Rolling back to checkpoint. "
            f"{self._attempt_label}"
        )
        log_telemetry(session, rollback_cp.token_position, detector_name,
                      state.aborted.score, "rollback")
        session.rejected_checkpoints_count += 1
        session.rejected_checkpoints_tokens += len(state.response_text.split())
        self.accumulated_text = rollback_cp.generated_text
        self.current_request = self._continuation_request(self.accumulated_text)
        self._request_reason = "continuation:rollback"
        session.recovery_attempts += 1
        self._restart_translation_service()
        ui_add_checkpoint(session.request_id, "reject", label,
                          state.response_text[:REJECT_EXCERPT_CHARS])
        return _Verdict(_Action.RETRY_ATTEMPT)

    async def _decide_thinking_loop(self, state: _Attempt) -> Optional[_Verdict]:
        """1b. Keep the reasoning up to where it looped, then answer without thinking."""
        if state.thinking_loop is None:
            return None
        session = self.session
        loop_reason, keep_chars = state.thinking_loop
        dropped = len(state.thinking_text) - keep_chars
        state.thinking_text = state.thinking_text[:keep_chars]
        self.initial_thinking_text = state.thinking_text
        session.thinking_text = state.thinking_text

        detail = (
            f"thinking loop ({loop_reason}) — dropped {dropped} chars, "
            f"retrying without thinking"
        )
        excerpt = state.thinking_text[-REJECT_EXCERPT_TAIL:]
        print_block(detail, False, excerpt, note=self._attempt_label)
        ui_add_checkpoint(session.request_id, "reject", detail, excerpt)
        log.warning(f"[{session.request_id}] {detail}. {self._attempt_label}")
        log_telemetry(session, session.token_count, "ThinkingLoop", 0.0, "nothink_retry")
        session.rejected_checkpoints_count += 1
        session.should_log_interaction = True
        self.thinking_exhausted = True
        # A triggered rollback flag would otherwise abort the retry's first checkpoint
        self._restart_semantic_detector()
        self.current_request = self._nothink_request(state)
        self._request_reason = "nothink:thinking_loop"
        session.recovery_attempts += 1
        return _Verdict(_Action.RETRY_ATTEMPT)

    async def _decide_close_think(self, state: _Attempt) -> Optional[_Verdict]:
        """1c. InstantRAG: a continuation inside the open think stopped without </think> and
        without an answer (the model may have written the answer into its reasoning). Once per
        request, continue after the closed think instead of retrying without thinking, so the
        model writes only the visible answer with the whole context (PROTOCOL.md 11.6)."""
        previous = self._resume_prefix
        if (self._close_think_used or self._resume_rejected_status is not None
                or not state.resumed or not self._resume_in_think
                or previous is None or previous.content is not None or state.block is not None
                or state.tool_calls or state.finish_reason != "stop"
                or state.response_text.strip() or not state.thinking_text.strip()):
            return None
        session = self.session
        self._close_think_used = True
        self.thinking_exhausted = False   # an answer is still expected: no stall marker
        prefix = ResumePrefix("reasoning", previous.reasoning + state.thinking_text, "")
        prefill, with_params = prefill_mode(), continue_final()
        base = self._client_request()
        self.current_request = build_resume_request(base, base["messages"], prefix,
                                                    prefill=prefill, continue_final=with_params)
        self._resume_prefix = prefix
        self._resume_reasoning = prefix.visible_reasoning
        self._resume_pending = True
        self._resume_in_think = False
        self.initial_thinking_text = self._resume_reasoning
        session.thinking_text = self._resume_reasoning
        self.accumulated_text = ""
        self._request_reason = "instantrag:close_think"
        detail = "continuation ended inside the open think without an answer — closing the think"
        print_block(detail, False, state.thinking_text[-REJECT_EXCERPT_TAIL:], note=self._attempt_label)
        ui_add_checkpoint(session.request_id, "reject", detail,
                          state.thinking_text[-REJECT_EXCERPT_TAIL:])
        log.warning(f"[{session.request_id}] {detail}. {self._attempt_label}")
        trace.event(session.request_id, "instantrag_resume", mode="close_think", prefill=prefill,
                    continue_final=with_params, round=session.instantrag_rounds,
                    prefix_chars=len(prefix.visible_reasoning))
        session.recovery_attempts += 1
        return _Verdict(_Action.RETRY_ATTEMPT)

    async def _decide_thinking_exhausted(self, state: _Attempt) -> Optional[_Verdict]:
        """2. Reasoning filled the budget and no answer arrived → think no further."""
        if state.tool_calls or not is_thinking_exhausted(
                state.thinking_text, state.response_text, self.context.thinking_budget_tokens):
            return None
        session = self.session
        request_data = self.context.request_data
        budget = self.context.thinking_budget_tokens
        emitted = self._thinking_tokens_emitted(state)
        thinking_was_requested = (
            self.context.enable_thinking or (budget is not None and budget > 0)
        )
        if thinking_was_requested:
            session.should_log_interaction = True

        if state.nothink and thinking_was_requested:
            detail = (
                f"model kept thinking despite no-think retry "
                f"({emitted} tokens emitted, no answer) — retrying"
            )
        elif not thinking_was_requested:
            detail = (
                f"thinking disabled — model produced thinking when not requested "
                f"({emitted} tokens emitted)"
            )
        elif budget:
            detail = (
                f"thinking budget exhausted ({emitted}/{budget} tokens) "
                f"— retrying without thinking"
            )
        else:
            detail = (
                f"thinking consumed the whole token limit "
                f"({emitted} tokens, no answer) — retrying without thinking"
            )

        print_block(detail, False, state.thinking_text, note=self._attempt_label)
        ui_add_checkpoint(session.request_id, "reject", detail,
                          (state.thinking_text or "")[-REJECT_EXCERPT_TAIL:])
        log.warning(
            f"[{session.request_id}] {detail}. Switching to no-think retry. "
            f"{self._attempt_label}"
        )
        log_telemetry(session, session.token_count, "ThinkingMonitor", 0.0, "nothink_retry")

        # Inject the reasoning as context and retry with thinking disabled; give the
        # request a little more room, since reading the injected thinking costs tokens.
        original_max = request_data.get("max_tokens", DEFAULT_MAX_TOKENS)
        new_max = max(original_max, min(original_max + 4000, MAX_TOKENS_CEILING))
        self.current_request = self._nothink_request(state)
        self._request_reason = "nothink:thinking_exhausted"
        self.current_request["max_tokens"] = new_max
        self.current_request["max_completion_tokens"] = new_max
        session.recovery_attempts += 1
        return _Verdict(_Action.RETRY_ATTEMPT)

    async def _decide_empty_after_thinking(self, state: _Attempt) -> Optional[_Verdict]:
        """3. Thinking with no answer is wrong by definition — always retry."""
        if state.tool_calls or not (state.thinking_text.strip() and not state.response_text.strip()):
            return None  # a tool call is the answer, however short the text
        session = self.session
        print_block("empty content after thinking — must retry", False, state.response_text,
                    note=self._attempt_label)
        ui_add_checkpoint(session.request_id, "reject",
                          "empty content after thinking — must retry",
                          state.response_text[:REJECT_EXCERPT_CHARS])
        log.warning(
            f"[{session.request_id}] Empty content after thinking "
            f"(char_count={len(state.thinking_text)} thinking chars, 0 response chars). "
            f"Retrying. {self._attempt_label}"
        )
        session.rejected_checkpoints_count += 1
        self.current_request = self._nothink_request(state)
        self._request_reason = "nothink:empty_after_thinking"
        session.recovery_attempts += 1
        return _Verdict(_Action.RETRY_ATTEMPT)

    async def _decide_degenerated(self, state: _Attempt) -> Optional[_Verdict]:
        """4. End-of-stream health check. Critical plus a checkpoint means roll back."""
        session = self.session
        state.candidate_text = self.accumulated_text + state.response_text
        state.detection = self.cp_manager.health_check(state.candidate_text)
        log.info(
            f"[{session.request_id}] Health score={state.detection.score:.1f} "
            f"({state.detection.severity}) — {state.detection.reason}"
        )
        if state.detection.severity != "critical":
            return None

        if session.checkpoints:
            last_cp = session.checkpoints[-1]
            label = (
                f"degeneration score={state.detection.score:.1f} "
                f"— rolling back to token {last_cp.token_position}"
            )
            print_block(label, False, state.response_text, note=self._attempt_label)
            ui_add_checkpoint(session.request_id, "reject", label,
                              state.response_text[:REJECT_EXCERPT_CHARS])
            log.warning(
                f"[{session.request_id}] Degeneration detected at end of stream "
                f"(score={state.detection.score:.1f}). Rolling back to checkpoint. "
                f"{self._attempt_label}"
            )
            log_telemetry(session, last_cp.token_position, "RepetitionDetector",
                          state.detection.score, "rollback")
            session.rejected_checkpoints_count += 1
            session.rejected_checkpoints_tokens += len(state.response_text.split())
            self.accumulated_text = last_cp.generated_text
            self.current_request = self._continuation_request(self.accumulated_text)
            self._request_reason = "continuation:degenerated"
            session.recovery_attempts += 1
            return _Verdict(_Action.RETRY_ATTEMPT)

        # Degenerated but nothing healthy to roll back to: the best effort available
        # is the text we already have, so fall through to finishing instead of retrying.
        no_checkpoint_label = (
            f"degeneration score={state.detection.score:.1f} "
            f"— no checkpoint, returning best output"
        )
        print_block(no_checkpoint_label, False, state.response_text)
        ui_add_checkpoint(session.request_id, "error", no_checkpoint_label,
                          state.response_text[:REJECT_EXCERPT_CHARS])
        log.warning(
            f"[{session.request_id}] Degeneration detected but no checkpoint available. "
            f"Returning best available output."
        )
        return None

    async def _decide_empty_final(self, state: _Attempt) -> Optional[_Verdict]:
        """5. Nothing usable came back at all."""
        if state.candidate_text.strip() or state.tool_calls:
            return None
        session = self.session
        print_block("empty final output — must retry", False, state.response_text,
                    note=self._attempt_label)
        ui_add_checkpoint(session.request_id, "reject", "empty final output — must retry",
                          state.response_text[:REJECT_EXCERPT_CHARS])
        log.warning(f"[{session.request_id}] Empty final output. Retrying. {self._attempt_label}")
        session.rejected_checkpoints_count += 1
        # Nothing came back at all: resend the original request, unless the model
        # already burned a thinking phase — then keep the reasoning and drop thinking.
        self.current_request = (
            self._original_request() if not state.thinking_text.strip()
            else self._nothink_request(state)
        )
        self._request_reason = (
            "original:empty_final" if not state.thinking_text.strip() else "nothink:empty_final"
        )
        session.recovery_attempts += 1
        return _Verdict(_Action.RETRY_ATTEMPT)

    # ── success ──────────────────────────────────────────────────────────────

    async def _complete(self, attempt: int, state: _Attempt) -> _Verdict:
        """Accept the generated text and finish."""
        session = self.session
        detection = state.detection or DetectionResult(score=100.0, severity="ok", reason="accepted")
        self.accumulated_text = state.candidate_text
        # Only the accepted attempt's calls count: those of a rolled-back attempt
        # were discarded with it, so a recovery can neither duplicate nor cut them.
        session.tool_calls = state.tool_calls.build()
        session.finish_reason = state.finish_reason
        label = (
            f"generation complete  attempts={attempt + 1}  "
            f"checkpoints={len(session.checkpoints)}  score={detection.score:.1f}"
        )
        print_block(label, True, state.response_text)

        self._consolidate_thinking(state)

        # If the last checkpoint already holds exactly this text, relabel it in place
        # instead of adding a duplicate: the client received the original checkpoint
        # over SSE already, so popping and re-adding would show two entries.
        if session.checkpoints:
            last_cp = session.checkpoints[-1]
            if getattr(last_cp, "generated_text", "").strip() == state.candidate_text.strip():
                ui_relabel_last_checkpoint(session.request_id, label, full_text=state.candidate_text)
                log.info(
                    f"[{session.request_id}] Generation complete "
                    f"(attempts={attempt + 1}, checkpoints={len(session.checkpoints)}) "
                    f"— relabeled last checkpoint"
                )
                return _Verdict(_Action.FINISH, self.accumulated_text)

        ui_add_checkpoint(
            session.request_id, "ok",
            f"generation complete  attempts={attempt + 1}  "
            f"checkpoints={len(session.checkpoints) + 1}  score={detection.score:.1f}",
            state.response_text[:REJECT_EXCERPT_CHARS],
            token_lps=clip_logprobs(state.lp_c_all, REJECT_EXCERPT_CHARS),
            full_text=state.candidate_text,  # the whole answer, also after a rollback
        )
        log.info(
            f"[{session.request_id}] Generation complete "
            f"(attempts={attempt + 1}, checkpoints={len(session.checkpoints)})"
        )
        return _Verdict(_Action.FINISH, self.accumulated_text)

    def _consolidate_thinking(self, state: _Attempt) -> None:
        """Add a single thinking checkpoint when the stream never produced one.

        Covers requests with thinking enabled whose reasoning has no intermediate
        "\\n\\n" boundary to checkpoint on.
        """
        session = self.session
        if not (state.thinking_text.strip() and self.context.enable_thinking):
            return
        if any(getattr(cp, "metrics_snapshot", {}).get("thinking_checkpoint", False)
               for cp in session.checkpoints):
            return

        snippet = state.thinking_text[:THINKING_SNIPPET_CHARS]
        session.checkpoints.insert(0, Checkpoint(
            token_position   = len(state.thinking_text),
            generated_text   = self.accumulated_text,
            metrics_snapshot = {"thinking_checkpoint": True},
        ))
        print_thinking_block("checkpoint (consolidated)", snippet)
        ui_cp_idx = ui_add_checkpoint(
            session.request_id, "thinking",
            f"thinking @ CHAR- {len(state.thinking_text)} (consolidated)", snippet,
            full_text=state.thinking_text,
        )
        log.info(
            f"[{session.request_id}] Consolidated thinking checkpoint added "
            f"(thinking_len={len(state.thinking_text)} chars)"
        )
        self.semantic.submit(0, snippet, "", ui_cp_idx, ui_update_checkpoint_semantic)


async def supervise_generation(
    request_data: dict,
    request: Optional[object] = None,
    request_id: Optional[str] = None,
) -> Tuple[dict, GenerationSession]:
    """Parse ``request_data`` and supervise the resulting generation.

    The HTTP layer's single seam into the supervisor — also the point tests replace.
    """
    context = parse_request(request_data)
    supervisor = GenerationSupervisor(
        context,
        request_id=request_id,
        request=request,
        authorization=getattr(request, "headers", {}).get("authorization")
        if request is not None else None,
    )
    return await supervisor.run()
