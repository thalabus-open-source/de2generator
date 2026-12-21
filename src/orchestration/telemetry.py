"""Supervision telemetry.

Every detector verdict that changes the fate of a checkpoint is recorded here so
it can later be aggregated (the TODO is a durable sink, e.g. Elasticsearch).

``summarize_messages`` and ``log_llm_input`` record what each attempt sends
upstream: role, length and a shortened preview per message, nothing else.
``message_texts`` gives the full message texts for the UI's expanded LLM-IN
view; they are never logged.
"""

import json
from typing import Any, Optional

from core.models import GenerationSession
from utils import get_logger

log = get_logger()

# Preview of one message in the LLM-IN record: head … tail of the whitespace-collapsed text
LLM_INPUT_HEAD_CHARS = 80
LLM_INPUT_TAIL_CHARS = 40


def log_telemetry(session: GenerationSession, token_position: int,
                  detector: str, score: float, action: str) -> None:
    """Log a supervision event.  TODO: persist to Elasticsearch."""
    record = {
        "model":          session.model,
        "request_id":     session.request_id,
        "token_position": token_position,
        "detector":       detector,
        "score":          round(score, 4),
        "action":         action,
    }
    log.warning(f"[TELEMETRY] {json.dumps(record)}")


def _message_text(content: Any) -> str:
    """Plain text of a message: strings as they are, content parts joined."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
            else:
                kind = part.get("type") if isinstance(part, dict) else None
                parts.append(f"[{kind or 'part'}]")
        return " ".join(parts)
    return "" if content is None else str(content)


def summarize_messages(
    messages: Optional[list],
    head: int = LLM_INPUT_HEAD_CHARS,
    tail: int = LLM_INPUT_TAIL_CHARS,
) -> list[dict]:
    """Role, length and a shortened preview per message — never the full text."""
    summary = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        text = _message_text(message.get("content"))
        flat = " ".join(text.split())
        preview = flat if len(flat) <= head + tail else f"{flat[:head]} … {flat[-tail:]}"
        summary.append({"role": str(message.get("role") or "?"), "chars": len(text), "preview": preview})
    return summary


def message_texts(messages: Optional[list]) -> list[str]:
    """Full text per message, aligned with ``summarize_messages`` (same entries skipped).

    Only the message content is read; non-text parts stay placeholders such as
    ``[image_url]``, so no embedded data is copied.
    """
    return [_message_text(message.get("content")) for message in messages or []
            if isinstance(message, dict)]


def log_llm_input(
    session: GenerationSession,
    *,
    restart: int,
    attempt: int,
    reason: str,
    request: dict,
    summary: list[dict],
) -> None:
    """Log what one attempt sends upstream (``attempt``/``restart`` are 0-based).

    Only the message summary and two request settings are written; headers,
    keys, endpoints and environment values are never read here. Logged at
    WARNING like the [TELEMETRY] records, since the server shows no INFO records.
    """
    template = request.get("chat_template_kwargs")
    enable_thinking = template.get("enable_thinking") if isinstance(template, dict) else None
    log.warning(
        f"[{session.request_id}] LLM-IN attempt {attempt + 1} (restart {restart}, {reason}): "
        f"{len(summary)} messages, enable_thinking={enable_thinking}, "
        f"max_tokens={request.get('max_tokens')}"
    )
    for index, item in enumerate(summary):
        log.warning(
            f"[{session.request_id}]   [{index}] {item['role']} ({item['chars']} chars): "
            f"{item['preview']}"
        )
