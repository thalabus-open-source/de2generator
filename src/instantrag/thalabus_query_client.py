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

Configuration comes from the environment only, read on every call; the token never goes into a
file, a trace or a log:

- ``THALABUS_ENDPOINT``  root URL of ThalabusWeb (required), the paths above are appended
- ``THALABUS_TOKEN``     bearer token (required)
- ``THALABUS_USER``      effective user id of the query (optional)
- ``THALABUS_RERANK``    1 = automated reranking (default 1)
- ``THALABUS_TIMEOUT``   seconds to wait for the job (default 120)
- ``THALABUS_POLL``      polling interval in seconds (default 1)
- ``THALABUS_SSL_CERT_IGNORE``  1 = ignore TLS certificate problems (default 0)

The dataset a query stores its answer under is named like the call's id; it is replaced
(``overwrite``) when it exists.
"""

import asyncio
import os
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from utils.tls import shared_ssl_context

ENDPOINT_ENV = "THALABUS_ENDPOINT"
TOKEN_ENV = "THALABUS_TOKEN"
USER_ENV = "THALABUS_USER"
RERANK_ENV = "THALABUS_RERANK"
TIMEOUT_ENV = "THALABUS_TIMEOUT"
POLL_ENV = "THALABUS_POLL"
SSL_IGNORE_ENV = "THALABUS_SSL_CERT_IGNORE"

DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_POLL_SECONDS = 1.0
DEFAULT_RERANK = True
REQUEST_TIMEOUT = httpx.Timeout(120.0, connect=5.0)
TEXT_KEYS = ("text", "enhanced_text", "content", "excerpt", "snippet")


@dataclass(frozen=True)
class ThalabusSettings:
    endpoint: str
    token: str
    user: Optional[str] = None
    rerank: bool = DEFAULT_RERANK
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    poll: float = DEFAULT_POLL_SECONDS
    ssl_ignore: bool = False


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


def settings_from_env() -> Optional[ThalabusSettings]:
    """The settings in effect, or None when the endpoint or the token is missing."""
    endpoint = os.environ.get(ENDPOINT_ENV, "").strip().rstrip("/")
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not endpoint or not token:
        return None
    return ThalabusSettings(endpoint, token, os.environ.get(USER_ENV, "").strip() or None,
                            _flag(RERANK_ENV, DEFAULT_RERANK), _seconds(TIMEOUT_ENV, DEFAULT_TIMEOUT_SECONDS, 1.0),
                            _seconds(POLL_ENV, DEFAULT_POLL_SECONDS, 0.0), _flag(SSL_IGNORE_ENV, False))


def _error(code: str, message: str) -> dict:
    return {"error": code, "message": message}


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


async def query(text: str, dataset: str, settings: Optional[ThalabusSettings] = None,
                client: Optional[httpx.AsyncClient] = None) -> dict:
    """Run one query and answer like the tool service's /rag (see the module docstring)."""
    settings = settings or settings_from_env()
    if settings is None:
        return _error("tool_unavailable", f"thalabus is not configured ({ENDPOINT_ENV}, {TOKEN_ENV})")
    if client is not None:
        return await _query(client, settings, text, dataset)
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, trust_env=False,
                                 verify=False if settings.ssl_ignore else shared_ssl_context()) as own:
        return await _query(own, settings, text, dataset)


async def _query(client: httpx.AsyncClient, settings: ThalabusSettings, text: str, dataset: str) -> dict:
    base = settings.endpoint
    body: dict[str, Any] = {"query": text, "dataset": dataset, "rerank": settings.rerank,
                            "async": True, "overwrite": True}
    if settings.user:
        body["effective_user_id"] = settings.user
    status, payload = await _send(client, settings.token, "POST", f"{base}/v1/query/execute", body)
    handle = payload.get("handle") if isinstance(payload, dict) else None
    if status != 202 or not handle:
        return _error("tool_unavailable", "thalabus not reachable" if status == 0
                      else f"thalabus answered HTTP {status} to the query")

    user_part = f"?{urllib.parse.urlencode({'user': settings.user})}" if settings.user else ""
    quoted = urllib.parse.quote(str(handle), safe="")
    deadline = time.monotonic() + settings.timeout
    job_status: Any = None
    while True:
        status, payload = await _send(client, settings.token, "GET", f"{base}/v1/query/jobs/{quoted}{user_part}")
        if status != 200 or not isinstance(payload, dict):
            # status 0 carries the exception type as payload ("connection error (ReadTimeout)")
            detail = payload if status == 0 and isinstance(payload, str) else f"HTTP {status}"
            return _error("tool_unavailable", f"thalabus job request failed: {detail}")
        job_status = payload.get("status")
        if job_status not in ("pending", "running"):
            break
        if time.monotonic() >= deadline:
            return _error("tool_unavailable", "thalabus query timed out")
        await asyncio.sleep(settings.poll)

    if job_status == "empty":
        return _error("no_results", "no matching section")
    if job_status != "succeeded":
        return _error("tool_unavailable", f"thalabus job {job_status}")

    status, payload = await _send(client, settings.token, "GET", f"{base}/v1/dataset/{quoted}/contents{user_part}")
    if status != 200 or not isinstance(payload, dict):
        # status 0 carries the exception type as payload ("connection error (ReadTimeout)")
        detail = payload if status == 0 and isinstance(payload, str) else f"HTTP {status}"
        return _error("tool_unavailable", f"thalabus contents request failed: {detail}")
    contents = payload.get("contents")
    return {"sections": sections_from_contents(contents if isinstance(contents, list) else [])}


__all__ = ["ThalabusSettings", "query", "sections_from_contents", "settings_from_env"]
