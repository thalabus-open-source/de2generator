"""
Standalone example client for the Thalabus Query REST API (`/v1/query`).

This script is fully autonomous: it uses only the Python standard library, has no
dependency on the Thalabus codebase, and can be copied anywhere and run as-is.

It runs one query against a ThalabusWeb instance, polls the asynchronous job until
it finishes, then dereferences the ranked result fragments to their text:

    doc://docid-123-c4-p7 Bob's breakfast [rank=0.71]: `...`

Usage:
    python ThalabusQueryApiExample.py "What did Bob the Cat do in the kitchen?" \
        --base-url http://your-server \
        --token <bearer-token> \
        --user your-user \
        --level document --show-text \
        [--dataset thalabus-query-example] [--rerank] [--timeout 300]

Options:
    --base-url   ThalabusWeb root URL (http://your-server); the script appends
                 the endpoint paths. Plain http on the standard port 80 needs no
                 port suffix. Servers that 301-redirect http to https need
                 --ssl-cert-ignore when their certificate does not match the
                 hostname (default: http://localhost:5210)
    --token      Bearer token for authentication (env THALABUS_TOKEN or required)
    --user       Username the query runs as (required for platform tokens,
                 passed as effective_user_id in the execute body)
    --dataset    Name of the dataset the answer is stored under
                 (default: thalabus-query-example)
    --overwrite  Replace the dataset under that name if it already exists
                 (without it, an existing dataset is refused with HTTP 409)
    --rerank     Enable automated reranking (default: off, matching the REST contract)
    --level      Granularity to print: document, chapter or paragraph, or auto
                 for the fragment's own level (default: auto)
    --show-text  Print the fragment text after each line
    --max-chars  Truncate the printed text to this many characters (default: 400)
    --timeout    Max seconds to wait for the job to finish (default: 300)
    --poll       Polling interval in seconds (default: 5)
    --ssl-cert-ignore  Ignore TLS certificate problems (hostname mismatch,
                 self-signed certificates) on https servers

API flow (all endpoints relative to --base-url):
    1. POST /v1/query/execute               -> 202 with the job handle
    2. GET  /v1/query/jobs/{handle}         -> poll until status leaves pending/running
    3. GET  /v1/dataset/{handle}/contents   -> the ranked fragments with their text
"""

import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_BASE_URL = "http://localhost:5210"
DEFAULT_DATASET = "thalabus-query-example"
DEFAULT_TIMEOUT_SECONDS = 300
DEFAULT_POLL_SECONDS = 5.0
MAX_SNIPPET_CHARS = 400

# Set by main() when --ssl-cert-ignore is given; used by every request below.
_SSL_CONTEXT: Optional[ssl.SSLContext] = None


class _NoRedirectOpener(urllib.request.HTTPRedirectHandler):
    """Redirect handler that surfaces 301/302 instead of following them.

    urllib's default handler downgrades a redirected POST to GET, which turns
    an API call into the HTML app page; the caller needs to see the redirect
    and retry it itself over the https URL.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_request(url: str, token: str, method: str, data: Optional[bytes]) -> Tuple[int, Any]:
    """One HTTP attempt without following redirects; returns (status, payload).

    Connection and TLS problems are reported as status 0 with the error text as
    payload, so callers never see a raw traceback.
    """
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Content-Type", "application/json")

    opener = urllib.request.build_opener(_NoRedirectOpener, urllib.request.HTTPSHandler(context=_SSL_CONTEXT))

    try:
        with opener.open(request, timeout=60) as response:
            raw = response.read().decode("utf-8")
            try:
                payload: Any = json.loads(raw)
            except json.JSONDecodeError:
                payload = raw
            return response.status, payload
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
        return error.code, payload
    except (urllib.error.URLError, ssl.SSLError, OSError) as error:
        return 0, f"connection error: {error}"


def _https_equivalent(url: str) -> Optional[str]:
    """Return the https form of an http URL, or None when it is not http."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http":
        return None

    port = parsed.port
    netloc = parsed.hostname or ""
    if port is not None and port != 80:
        netloc = f"{netloc}:{port}"

    return urllib.parse.urlunparse(parsed._replace(scheme="https", netloc=netloc))


def _http_request(url: str, token: str, method: str = "GET", body: Optional[Dict[str, Any]] = None) -> Tuple[int, Any]:
    """Perform one HTTP request and return (status_code, parsed_json_or_text).

    A 301/302 redirect from http to https is retried once against the https URL,
    because urllib would otherwise downgrade the POST to GET. Connection and TLS
    problems are reported as status 0 with the error text as payload, so callers
    never see a raw traceback.
    """
    data = json.dumps(body).encode("utf-8") if body is not None else None

    status_code, payload = _open_request(url, token, method, data)

    if status_code in (301, 302):
        https_url = _https_equivalent(url)
        if https_url is not None:
            status_code, payload = _open_request(https_url, token, method, data)

    return status_code, payload


def _submit_query(base_url: str, token: str, query: str, dataset: str, user: Optional[str], rerank: bool, overwrite: bool) -> Tuple[int, Any]:
    """POST /v1/query/execute and return (status, response body)."""
    url = f"{base_url.rstrip('/')}/v1/query/execute"
    body: Dict[str, Any] = {
        "query": query,
        "dataset": dataset,
        "rerank": rerank,
        "async": True,
    }
    if user:
        body["effective_user_id"] = user
    if overwrite:
        body["overwrite"] = True

    return _http_request(url, token, method="POST", body=body)


def _poll_job(base_url: str, token: str, handle: str, user: Optional[str], timeout_seconds: float, poll_seconds: float) -> Tuple[int, Any]:
    """Poll GET /v1/query/jobs/{handle} until the job leaves running/pending, or the timeout hits."""
    encoded_handle = urllib.parse.quote(handle, safe="")
    url = f"{base_url.rstrip('/')}/v1/query/jobs/{encoded_handle}"
    if user:
        url = f"{url}?{urllib.parse.urlencode({'user': user})}"

    status_code = 0
    payload: Any = None
    deadline = time.monotonic() + timeout_seconds

    while time.monotonic() < deadline:
        status_code, payload = _http_request(url, token)
        if status_code != 200:
            break

        status = payload.get("status") if isinstance(payload, dict) else None
        if status not in ("pending", "running"):
            break

        time.sleep(poll_seconds)

    return status_code, payload


def _fetch_contents(base_url: str, token: str, handle: str, user: Optional[str], level: str) -> List[Dict[str, Any]]:
    """GET /v1/dataset/{handle}/contents and return the dereferenced fragment list (empty on failure).

    The endpoint resolves each fragment's content URL to its text, so `level` picks
    the granularity the caller wants printed.
    """
    encoded_handle = urllib.parse.quote(handle, safe="")
    url = f"{base_url.rstrip('/')}/v1/dataset/{encoded_handle}/contents"
    params: Dict[str, str] = {}
    if user:
        params["user"] = user
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"

    status_code, payload = _http_request(url, token)

    contents: List[Dict[str, Any]] = []
    if status_code == 200 and isinstance(payload, dict):
        contents = payload.get("contents") or []

    return contents


def _content_level(content: Dict[str, Any]) -> str:
    """The level a content entry is answered at: document, chapter or paragraph.

    The hierarchy suffixes sit at the end of the path (doc-01-c0-p1), so they are
    matched at the tail to avoid misreading ids that merely contain '-c' or '-p'.
    """
    path = (content.get("path") or "").split("?")[0]
    tail = path.rsplit("-", 1)[-1] if "-" in path else ""

    if tail == "p" or tail.startswith("p"):
        resolved_level = "paragraph"
    elif tail.startswith("c"):
        resolved_level = "chapter"
    else:
        resolved_level = "document"

    return resolved_level


def _matches_level(content: Dict[str, Any], level: str) -> bool:
    """Whether a content entry belongs to the requested granularity.

    `auto` keeps every fragment at its own level; an explicit level filters to it.
    """
    return level == "auto" or _content_level(content) == level


def _fragment_text(fragment: Dict[str, Any]) -> str:
    """Best-effort extraction of the fragment text from a content entry."""
    for key in ("text", "enhanced_text", "content", "excerpt", "snippet"):
        value = fragment.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    return ""


def _print_results(contents: List[Dict[str, Any]], level: str, show_text: bool, max_chars: int) -> None:
    """Print one line per fragment at the requested level, deduplicated by URI.

    Fragments arrive heaviest-first, so the first occurrence keeps the best rank.
    """
    seen: Dict[str, Dict[str, Any]] = {}

    for index, content in enumerate(contents):
        if not _matches_level(content, level):
            continue

        # An entry without any URI is never dropped: it gets a positional key so it is still printed.
        content_url = content.get("content_url") or content.get("path") or f"<entry {index}>"
        if content_url not in seen:
            seen[content_url] = content

    if not seen:
        print(f"No fragment at level '{level}' ({len(contents)} fragments at other levels; try --level auto).", file=sys.stderr)

    for content_url, content in seen.items():
        rank = content.get("rank")
        rank_text = f"{rank:.2f}" if isinstance(rank, (int, float)) else "?"
        title = content.get("title") or ""
        resolved = content.get("resolved", False)
        text = _fragment_text(content)
        detail = f" `{text[:max_chars]}`" if show_text and text else ""
        note = "" if resolved else f" [unresolved: {content.get('reason')}]"
        title_part = f" {title}" if title else ""
        print(f"{content_url}{title_part} [rank={rank_text}]{detail}{note}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a Thalabus query via the REST API and print the ranked fragments.")
    parser.add_argument("query", help="The query text (thalabus query language or plain sentence).")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help=f"ThalabusWeb base URL (default: {DEFAULT_BASE_URL}).")
    parser.add_argument("--token", default=os.environ.get("THALABUS_TOKEN"), help="Bearer token (env THALABUS_TOKEN).")
    parser.add_argument("--user", default=None, help="Username the query runs as (effective_user_id).")
    parser.add_argument("--dataset", default=DEFAULT_DATASET, help=f"Dataset name for the answer (default: {DEFAULT_DATASET}).")
    parser.add_argument("--overwrite", action="store_true", help="Replace the dataset under that name if it already exists.")
    parser.add_argument("--rerank", action="store_true", help="Enable automated reranking.")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help=f"Max wait seconds for the job (default: {DEFAULT_TIMEOUT_SECONDS}).")
    parser.add_argument("--poll", type=float, default=DEFAULT_POLL_SECONDS, help=f"Polling interval seconds (default: {DEFAULT_POLL_SECONDS}).")
    parser.add_argument("--ssl-cert-ignore", action="store_true", help="Ignore TLS certificate problems (hostname mismatch, self-signed certificates).")
    parser.add_argument("--level", default="auto", choices=("auto", "document", "chapter", "paragraph"),
                        help="Granularity to print: the fragment's own level, or one of the three (default: auto).")
    parser.add_argument("--show-text", action="store_true", help="Print the fragment text after each line.")
    parser.add_argument("--max-chars", type=int, default=MAX_SNIPPET_CHARS,
                        help=f"Truncate the printed text to this many characters (default: {MAX_SNIPPET_CHARS}).")
    args = parser.parse_args()

    global _SSL_CONTEXT
    if args.ssl_cert_ignore:
        _SSL_CONTEXT = ssl.create_default_context()
        _SSL_CONTEXT.check_hostname = False
        _SSL_CONTEXT.verify_mode = ssl.CERT_NONE

    exit_code = 0

    if not args.token:
        print("Error: no token. Pass --token or set THALABUS_TOKEN.", file=sys.stderr)
        exit_code = 2
    else:
        submit_status, submit_body = _submit_query(args.base_url, args.token, args.query, args.dataset, args.user, args.rerank, args.overwrite)

        if submit_status != 202:
            print(f"Error: query submission failed with HTTP {submit_status}: {submit_body}", file=sys.stderr)
            exit_code = 1
        else:
            handle = submit_body.get("handle") if isinstance(submit_body, dict) else None
            print(f"Job submitted, handle: {handle}", file=sys.stderr)

            poll_status, poll_body = _poll_job(args.base_url, args.token, handle or "", args.user, args.timeout, args.poll)

            if poll_status != 200:
                print(f"Error: job polling failed with HTTP {poll_status}: {poll_body}", file=sys.stderr)
                exit_code = 1
            else:
                job_status = poll_body.get("status") if isinstance(poll_body, dict) else None
                message = poll_body.get("message") if isinstance(poll_body, dict) else None
                hit_count = poll_body.get("hit_count") if isinstance(poll_body, dict) else None
                print(f"Job {job_status} (hits: {hit_count}){': ' + message if message else ''}", file=sys.stderr)

                if job_status == "succeeded" and handle:
                    contents = _fetch_contents(args.base_url, args.token, handle, args.user, args.level)
                    if contents:
                        _print_results(contents, args.level, args.show_text, args.max_chars)
                    else:
                        print("Query succeeded but the dataset holds no fragments.", file=sys.stderr)
                elif job_status == "empty":
                    print("Query matched nothing; no dataset was created.", file=sys.stderr)

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
