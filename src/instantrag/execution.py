"""Runs a planned block of tool calls (instantrag.calls) and measures it (PROTOCOL.md 11.4, 11.11).

``http`` sends MUL/ADD/RAG to the tool service (``POST /mul``, ``/add``, ``/rag``), all calls of
the block at once over one client (``parallel=True``) or one after the other. ``mock`` computes
MUL/ADD locally like the tool service and answers RAG for the Bob the Cat series from its story
file. Identical calls are cache hits: not run, duration 0, not counted in the sum of durations.

Trace (--trace): ``tool_request`` when a call starts and ``tool_response`` when it ends (their
``ms`` are start and end since the request began), and one ``tool_batch`` per block with wall
time and the sum of the single durations, the basis of the efficiency measurements. The wall time
runs from the first call's start to the last call's end; building the HTTP client before it is
``client_ms``, reported apart.
"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional

import httpx

from instantrag.calls import (
    ARITHMETIC_TOOLS, BlockPlan, CallRegistry, PlannedCall, arithmetic_element, compute,
    error_element, rag_element, results_line,
)
from instantrag.instantrag import HTTP_TIMEOUT, MOCK_SOURCE, instantrag_url, mock_passage
from utils import trace
from utils.tls import shared_ssl_context

ENDPOINTS = {"MUL": "/mul", "ADD": "/add", "RAG": "/rag"}


@dataclass
class CallTiming:
    tool_id: str
    name: str
    duration_ms: float
    cached: bool = False
    local: bool = False   # answered without the backend (error element)
    started_at: Optional[float] = None   # time.time() of start and end, executed calls only
    ended_at: Optional[float] = None


@dataclass
class BlockOutcome:
    """One finished round: its <RESULTS> line and the measurements."""

    round: int
    elements: list[str]
    timings: list[CallTiming] = field(default_factory=list)
    wall_ms: float = 0.0          # first start to last end of the executed calls
    sum_ms: float = 0.0
    parallel: bool = True
    client_ms: Optional[float] = None    # building the HTTP client (http backend only)
    first_start: Optional[float] = None  # time.time() of the first call's start

    @property
    def line(self) -> str:
        return results_line(self.elements)


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


async def _run_http(client: httpx.AsyncClient, item: PlannedCall, request_id: Optional[str],
                    base_url: str) -> tuple[str, Optional[str], CallTiming]:
    """One call against the tool service: (element, number, timing)."""
    path = ENDPOINTS[item.call.name]
    trace.event(request_id, "tool_request", backend="http", id=item.tool_id, name=item.call.name,
                url=f"{base_url}{path}", arguments=item.arguments)
    started_at = time.time()
    started = time.monotonic()
    status: Optional[int] = None
    answer: object = None
    try:
        response = await client.post(path, json=item.arguments)
        status = response.status_code
        if status != 200:
            element = error_element(item.call.name, item.tool_id, "tool_unavailable",
                                    f"tool service answered HTTP {status}")
            number = None
        else:
            try:
                answer = response.json()
            except ValueError:
                answer = None
            element, number = _element(item, answer)
    except httpx.HTTPError as exc:
        element, number = error_element(item.call.name, item.tool_id, "tool_unavailable",
                                         f"tool service not reachable ({type(exc).__name__})"), None
    duration = _ms(time.monotonic() - started)
    trace.event(request_id, "tool_response", backend="http", id=item.tool_id, name=item.call.name,
                status=status, answer=answer, results=element, duration_ms=duration, cached=False)
    return element, number, CallTiming(item.tool_id, item.call.name, duration,
                                       started_at=started_at, ended_at=time.time())


async def _run_mock(item: PlannedCall, request_id: Optional[str]) -> tuple[str, Optional[str], CallTiming]:
    """One call answered locally: MUL/ADD like the tool service, RAG from the Bob story file."""
    trace.event(request_id, "tool_request", backend="mock", id=item.tool_id, name=item.call.name,
                arguments=item.arguments)
    started_at = time.time()
    started = time.monotonic()
    if item.call.name in ARITHMETIC_TOOLS:
        element, number = arithmetic_element(item.call.name, item.tool_id,
                                             compute(item.call.name, item.arguments))
    else:
        passage = mock_passage(item.call.raw)
        number = None
        element = (f'<RAG id="{item.tool_id}" source="{MOCK_SOURCE}">{passage}</RAG>' if passage
                   else error_element("RAG", item.tool_id, "no_results", "no matching section"))
    await asyncio.sleep(0)  # a real await, like the http backend
    duration = _ms(time.monotonic() - started)
    trace.event(request_id, "tool_response", backend="mock", id=item.tool_id, name=item.call.name,
                results=element, duration_ms=duration, cached=False)
    return element, number, CallTiming(item.tool_id, item.call.name, duration,
                                       started_at=started_at, ended_at=time.time())


def _element(item: PlannedCall, answer: object) -> tuple[str, Optional[str]]:
    if item.call.name in ARITHMETIC_TOOLS:
        return arithmetic_element(item.call.name, item.tool_id, answer)
    return rag_element(item.tool_id, answer), None


async def run_block(plan: BlockPlan, registry: CallRegistry, *, backend: str = "http",
                    parallel: bool = True, request_id: Optional[str] = None,
                    timeout: httpx.Timeout = HTTP_TIMEOUT) -> BlockOutcome:
    """Execute the block's new calls, commit the round to ``registry`` and measure it."""
    timings: list[CallTiming] = []
    listed: set[str] = set()
    for item in plan.items:
        if item.kind == "execute" or item.tool_id in listed:
            continue
        listed.add(item.tool_id)
        cached = item.kind == "cached"
        timings.append(CallTiming(item.tool_id, item.call.name, 0.0, cached=cached, local=not cached))
        trace.event(request_id, "tool_response", backend="cache" if cached else "local",
                    id=item.tool_id, name=item.call.name, results=item.element, duration_ms=0.0,
                    cached=cached)

    to_run = plan.to_execute
    outcomes: dict[str, tuple[str, Optional[str]]] = {}
    client_ms: Optional[float] = None
    if to_run:
        if backend == "mock":
            runs = [lambda item=item: _run_mock(item, request_id) for item in to_run]
            results = await _gather(runs, parallel)
        else:
            base_url = instantrag_url()
            building = time.monotonic()
            client = httpx.AsyncClient(base_url=base_url, timeout=timeout, trust_env=False,
                                       verify=shared_ssl_context())
            client_ms = _ms(time.monotonic() - building)
            async with client:
                runs = [lambda item=item: _run_http(client, item, request_id, base_url) for item in to_run]
                results = await _gather(runs, parallel)
        for item, (element, number, timing) in zip(to_run, results):
            outcomes[item.tool_id] = (element, number)
            timings.append(timing)

    elements = registry.commit(plan, outcomes)
    executed = [timing for timing in timings if not timing.cached and not timing.local]
    starts = [timing.started_at for timing in executed if timing.started_at is not None]
    ends = [timing.ended_at for timing in executed if timing.ended_at is not None]
    outcome = BlockOutcome(round=registry.round, elements=elements, timings=timings,
                           wall_ms=_ms(max(ends) - min(starts)) if starts and ends else 0.0,
                           sum_ms=round(sum(timing.duration_ms for timing in executed), 1),
                           parallel=parallel, client_ms=client_ms,
                           first_start=min(starts) if starts else None)
    trace.event(request_id, "tool_batch", round=outcome.round, calls=len(elements),
                executed=len(executed), cached=sum(1 for t in timings if t.cached),
                local_errors=sum(1 for t in timings if t.local), parallel=parallel,
                wall_ms=outcome.wall_ms, sum_ms=outcome.sum_ms, client_ms=client_ms,
                results=outcome.line)
    return outcome


async def _gather(runs: list, parallel: bool) -> list:
    """All at once or one after the other, in the order of the block."""
    if parallel:
        return list(await asyncio.gather(*(run() for run in runs)))
    return [await run() for run in runs]


__all__ = ["BlockOutcome", "CallTiming", "ENDPOINTS", "run_block"]
