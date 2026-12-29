"""Thalabus query client for RAG calls with only an id and a query (async, httpx).

Ported from ``client/ThalabusQueryApiExample.py``: the same REST flow, one query per call,

    1. POST /v1/query/execute               -> 202 with the job handle
    2. GET  /v1/query/jobs/{handle}         -> poll until the status leaves pending/running
    3. GET  /v1/dataset/{handle}/contents   -> the ranked fragments with their text

``query()`` answers in the shape of the tool service's /rag (``{"sections": [...]}`` or
``{"error": ..., "message": ...}``), so ``instantrag.calls.rag_element`` turns it into the
<RAG> element unchanged. A section is one fragment: its full id (``content_url``, e.g.
``doc://docid-123-c4-p7``) as ``source`` and its text, untruncated. Fragments arrive
heaviest-first; duplicates by id are dropped. How many of them reach the model, and whether
fragments contained in another one are dropped, is decided by ``rag_element``
(INSTANTRAG_RAG_SECTIONS, INSTANTRAG_RAG_DEDUP).

Configuration comes from the environment, read on every call, and optionally from the chat
request (``de2generator`` block); no token goes into a file, a trace or a log:

- ``THALABUS_ENDPOINT``  comma-separated root URLs of the authorized ThalabusWeb instances,
                         the paths above are appended; the first one is the default
- ``THALABUS_TOKEN``     bearer token of the default instance, never sent to another one
- ``THALABUS_USER``      effective user id of the query (optional, only with THALABUS_TOKEN)
- ``THALABUS_PROJECT``   sent as ``project_id`` with every query when set; without it Thalabus
                         applies the project of the session named by ``session_guid``
- ``THALABUS_RERANK``    1 = automated reranking (default 1)
- ``THALABUS_TIMEOUT``   seconds to wait for the job (default 120)
- ``THALABUS_POLL``      polling interval in seconds (default 1)
- ``THALABUS_SSL_CERT_IGNORE``  1 = ignore TLS certificate problems (default 0)

The request may name ``thalabus_endpoint`` (one of the authorized URLs), ``thalabus_token``,
``session_guid`` and ``goal_id``; the last two are passed on with the query.

The dataset a query stores its answer under is named like the call's id; it is replaced
(``overwrite``) when it exists.

``query()`` can report where its time goes: a dict passed as ``timing`` is filled as far as the
query gets, with ``post_ms`` (the POST), ``job`` (the handle), ``pending_ms`` (from the POST's
answer until a job request first reports another status than pending; missing if it never does),
``job_ms`` (from the POST's answer to the last job answer), ``polls`` (job requests) and
``contents_ms`` (the contents request). The times include the polling interval.
"""

import asyncio
import os
import time
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from utils.tls import shared_ssl_context

ENDPOINT_ENV = "THALABUS_ENDPOINT"
TOKEN_ENV = "THALABUS_TOKEN"
USER_ENV = "THALABUS_USER"
PROJECT_ENV = "THALABUS_PROJECT"
RERANK_ENV = "THALABUS_RERANK"
TIMEOUT_ENV = "THALABUS_TIMEOUT"
POLL_ENV = "THALABUS_POLL"
SSL_IGNORE_ENV = "THALABUS_SSL_CERT_IGNORE"

DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_POLL_SECONDS = 1.0
DEFAULT_RERANK = True
REQUEST_TIMEOUT = httpx.Timeout(120.0, connect=5.0)
TEXT_KEYS = ("text", "enhanced_text", "content", "excerpt", "snippet")
DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class ThalabusCaller:
    """What a chat request says about the Thalabus instance that sent it."""

    endpoint: Optional[str] = None
    token: Optional[str] = field(default=None, repr=False)
    session_guid: Optional[str] = None
    goal_id: Optional[str] = None
    invalid: Optional[str] = None   # a present but unusable field; never replaced by the environment


@dataclass(frozen=True)
class ThalabusSettings:
    endpoint: str
    token: str
    user: Optional[str] = None
    rerank: bool = DEFAULT_RERANK
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    poll: float = DEFAULT_POLL_SECONDS
    ssl_ignore: bool = False
    session_guid: Optional[str] = None
    goal_id: Optional[str] = None
    project: Optional[str] = None


def _flag(name: str, default: bool) -> bool:
    value: bool = default
    text = os.environ.get(name, "").strip().lower()
    if text:
        value = text in ("1", "true", "yes", "on")
    return value


def _seconds(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(os.environ.get(name, "").strip() or default))
    except ValueError:
        return default


def _header_text(value: object) -> Optional[str]:
    text: str = value.strip() if isinstance(value, str) else ""
    return text if text and text.isascii() and text.isprintable() else None


def caller_from_extension(extension: Mapping) -> ThalabusCaller:
    """The Thalabus fields of the request's ``de2generator`` block."""
    keys: tuple = ("thalabus_endpoint", "thalabus_token", "session_guid", "goal_id")
    values: dict[str, Optional[str]] = {key: _header_text(extension.get(key)) for key in keys}
    invalid: Optional[str] = next((key for key in keys[:2]
                                   if extension.get(key) not in (None, "") and values[key] is None), None)
    return ThalabusCaller(values["thalabus_endpoint"], values["thalabus_token"], values["session_guid"],
                          values["goal_id"], invalid)


def allowed_endpoints() -> list[str]:
    entries: list[str] = os.environ.get(ENDPOINT_ENV, "").split(",")
    return [entry.strip().rstrip("/") for entry in entries if entry.strip()]


def _endpoint_key(url: str) -> Optional[tuple]:
    """What two spellings of the same endpoint share, or None for an unusable URL."""
    key: Optional[tuple] = None
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port or DEFAULT_PORTS.get(parts.scheme)
        extras = parts.username or parts.password or parts.query or parts.fragment
        if parts.scheme in DEFAULT_PORTS and parts.hostname and not extras:
            key = (parts.scheme, parts.hostname, port, parts.path.rstrip("/"))

    except ValueError:
        key = None
    return key


def _authorized(requested: str, allowed: list[str]) -> Optional[str]:
    """The configured entry matching ``requested``; the query goes to that entry's spelling."""
    key = _endpoint_key(requested)
    return next((entry for entry in allowed if key is not None and _endpoint_key(entry) == key), None)


def resolve_settings(caller: Optional[ThalabusCaller] = None) -> tuple[Optional[ThalabusSettings], str]:
    """(settings, "") for this call, or (None, why it must not be sent)."""
    caller = caller or ThalabusCaller()
    allowed: list[str] = allowed_endpoints()
    endpoint: Optional[str] = allowed[0] if allowed else None
    settings: Optional[ThalabusSettings] = None
    problem: str = ""
    if caller.invalid:
        problem = f"the request's {caller.invalid} is not usable"
    elif caller.endpoint:
        endpoint = _authorized(caller.endpoint, allowed)
        if endpoint is None:
            problem = f"the request's thalabus endpoint is not authorized ({ENDPOINT_ENV})"
    if not problem:
        token: Optional[str] = caller.token
        user: Optional[str] = None
        if token is None and endpoint is not None and endpoint == allowed[0]:
            token = os.environ.get(TOKEN_ENV, "").strip() or None
            user = os.environ.get(USER_ENV, "").strip() or None
        if endpoint is None or token is None:
            problem = f"thalabus is not configured ({ENDPOINT_ENV}, {TOKEN_ENV})"
        else:
            settings = ThalabusSettings(
                endpoint, token, user, _flag(RERANK_ENV, DEFAULT_RERANK),
                _seconds(TIMEOUT_ENV, DEFAULT_TIMEOUT_SECONDS, 1.0), _seconds(POLL_ENV, DEFAULT_POLL_SECONDS, 0.0),
                _flag(SSL_IGNORE_ENV, False), caller.session_guid, caller.goal_id,
                os.environ.get(PROJECT_ENV, "").strip() or None)
    return settings, problem


def _error(code: str, message: str) -> dict:
    return {"error": code, "message": message}


def unavailable(message: str) -> dict:
    return _error("tool_unavailable", message)


def _https_equivalent(url: str) -> Optional[str]:
    """The https form of an http URL, or None when it is not http."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http":
        return None
    netloc = parsed.hostname or ""
    if parsed.port is not None and parsed.port != 80:
        netloc = f"{netloc}:{parsed.port}"
    return urllib.parse.urlunparse(parsed._replace(scheme="https", netloc=netloc))


async def _send(client: httpx.AsyncClient, token: str, method: str, url: str,
                body: Optional[dict] = None) -> tuple[int, Any]:
    """One request, (status, parsed JSON or text). A 301/302 from http to https is retried once
    against the https URL, because a redirect would turn the POST into a GET. Connection and TLS
    problems are status 0 with the error type as payload; the token never appears in it."""
    headers = {"Authorization": f"Bearer {token}"}
    try:
        response = await client.request(method, url, json=body, headers=headers)
        if response.status_code in (301, 302):
            https_url = _https_equivalent(url)
            if https_url is not None:
                response = await client.request(method, https_url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        return 0, f"connection error ({type(exc).__name__})"
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, response.text


def _fragment_text(fragment: dict) -> str:
    """Best-effort extraction of the fragment text from a content entry."""
    for key in TEXT_KEYS:
        value = fragment.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def sections_from_contents(contents: list) -> list[dict]:
    """One section per fragment, in the order received, first occurrence of an id wins.
    A fragment without text (unresolved) is left out."""
    seen: dict[str, dict] = {}
    for index, content in enumerate(contents):
        if not isinstance(content, dict):
            continue
        source = str(content.get("content_url") or content.get("path") or f"fragment-{index}")
        text = _fragment_text(content)
        if text and source not in seen:
            seen[source] = {"source": source, "text": text}
    return list(seen.values())


def _since(started: float) -> float:
    return round((time.monotonic() - started) * 1000, 1)


async def query(text: str, dataset: str, settings: ThalabusSettings,
                client: Optional[httpx.AsyncClient] = None, timing: Optional[dict] = None) -> dict:
    """Run one query and answer like the tool service's /rag (see the module docstring)."""
    timing = {} if timing is None else timing
    if client is not None:
        return await _query(client, settings, text, dataset, timing)
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, trust_env=False,
                                 verify=False if settings.ssl_ignore else shared_ssl_context()) as own:
        return await _query(own, settings, text, dataset, timing)


async def _query(client: httpx.AsyncClient, settings: ThalabusSettings, text: str, dataset: str,
                 timing: dict) -> dict:
    base = settings.endpoint
    body: dict[str, Any] = {"query": text, "dataset": dataset, "rerank": settings.rerank,
                            "async": True, "overwrite": True}
    if settings.user:
        body["effective_user_id"] = settings.user
    if settings.session_guid:
        body["session_guid"] = settings.session_guid
    if settings.goal_id:
        body["goal_id"] = settings.goal_id
    if settings.project:
        body["project_id"] = settings.project
    started = time.monotonic()
    status, payload = await _send(client, settings.token, "POST", f"{base}/v1/query/execute", body)
    timing["post_ms"] = _since(started)
    handle = payload.get("handle") if isinstance(payload, dict) else None
    if status != 202 or not handle:
        return _error("tool_unavailable", "thalabus not reachable" if status == 0
                      else f"thalabus answered HTTP {status} to the query")

    user_part = f"?{urllib.parse.urlencode({'user': settings.user})}" if settings.user else ""
    quoted = urllib.parse.quote(str(handle), safe="")
    timing["job"] = str(handle)
    posted = time.monotonic()
    deadline = time.monotonic() + settings.timeout
    job_status: Any = None
    while True:
        status, payload = await _send(client, settings.token, "GET", f"{base}/v1/query/jobs/{quoted}{user_part}")
        timing["polls"] = timing.get("polls", 0) + 1
        timing["job_ms"] = _since(posted)
        if status != 200 or not isinstance(payload, dict):
            # status 0 carries the exception type as payload ("connection error (ReadTimeout)")
            detail = payload if status == 0 and isinstance(payload, str) else f"HTTP {status}"
            return _error("tool_unavailable", f"thalabus job request failed: {detail}")
        job_status = payload.get("status")
        if job_status != "pending":
            timing.setdefault("pending_ms", timing["job_ms"])
        if job_status not in ("pending", "running"):
            break
        if time.monotonic() >= deadline:
            return _error("tool_unavailable", "thalabus query timed out")
        await asyncio.sleep(settings.poll)

    if job_status == "empty":
        return _error("no_results", "no matching section")
    if job_status != "succeeded":
        return _error("tool_unavailable", f"thalabus job {job_status}")

    started = time.monotonic()
    status, payload = await _send(client, settings.token, "GET", f"{base}/v1/dataset/{quoted}/contents{user_part}")
    timing["contents_ms"] = _since(started)
    if status != 200 or not isinstance(payload, dict):
        # status 0 carries the exception type as payload ("connection error (ReadTimeout)")
        detail = payload if status == 0 and isinstance(payload, str) else f"HTTP {status}"
        return _error("tool_unavailable", f"thalabus contents request failed: {detail}")
    contents = payload.get("contents")
    return {"sections": sections_from_contents(contents if isinstance(contents, list) else [])}


__all__ = ["ThalabusCaller", "ThalabusSettings", "allowed_endpoints", "caller_from_extension", "query",
           "resolve_settings", "sections_from_contents", "unavailable"]
