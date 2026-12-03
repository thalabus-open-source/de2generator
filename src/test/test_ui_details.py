"""UI record details: full text of shortened cards, the detected InstantRAG call and the
attempts (llm_inputs), live and in the history a (re)connecting UI receives first.

Run: pytest src/test/test_ui_details.py
"""

import asyncio
import json
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import ui.events as events_module  # noqa: E402
from ui import (  # noqa: E402
    _ui_find,
    ui_add_checkpoint,
    ui_add_llm_input,
    ui_events_endpoint,
    ui_mark_checkpoint_instantrag,
    ui_start_interaction,
)

CALL = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'


class Capture(list):
    """Stands in for a UI subscriber queue and keeps every broadcast event."""

    def put_nowait(self, event) -> None:
        self.append(event)


def new_interaction() -> str:
    request_id = f"ui-details-{uuid.uuid4()}"
    ui_start_interaction(request_id, "test-model")
    return request_id


def test_full_text_is_kept_only_for_shortened_cards() -> None:
    request_id = new_interaction()
    full = f"The keeper checked the tide tables. I must obtain {CALL} now."
    ui_add_checkpoint(request_id, "thinking", "thinking @ CHAR- 99", full[:20], full_text=full)
    ui_add_checkpoint(request_id, "ok", "checkpoint", "complete text", full_text="complete text")
    ui_add_checkpoint(request_id, "ok", "checkpoint", "no full text given")
    cards = _ui_find(request_id)["checkpoints"]
    assert (cards[0]["text"], cards[0]["full_text"]) == (full[:20], full)
    assert "full_text" not in cards[1] and "full_text" not in cards[2]


def test_instantrag_call_is_stored_and_broadcast() -> None:
    request_id = new_interaction()
    index = ui_add_checkpoint(request_id, "thinking", "thinking", f"I must obtain {CALL}")
    events = Capture()
    events_module._ui_subscribers.append(events)
    try:
        ui_mark_checkpoint_instantrag(request_id, index, CALL)
    finally:
        events_module._ui_subscribers.remove(events)
    card = _ui_find(request_id)["checkpoints"][index]
    assert card["instantrag"] is True and card["instantrag_call"] == CALL
    assert events == [{"type": "checkpoint_instantrag_update", "request_id": request_id,
                       "cp_idx": index, "call": CALL}]


def test_hidden_content_sends_neither_full_text_nor_call() -> None:
    request_id = new_interaction()
    events = Capture()
    events_module._ui_subscribers.append(events)
    try:
        with patch.object(events_module, "UI_SHOW_CONTENT", False):
            index = ui_add_checkpoint(request_id, "thinking", "thinking", "secret",
                                      full_text=f"secret thought {CALL}")
            ui_mark_checkpoint_instantrag(request_id, index, CALL)
    finally:
        events_module._ui_subscribers.remove(events)
    card = _ui_find(request_id)["checkpoints"][index]
    assert card["text"] == "[...] OMITTED [...]" and card["instantrag"] is True
    assert "full_text" not in card and "instantrag_call" not in card
    sent = json.dumps(events)
    assert "secret" not in sent and "where does Bob live" not in sent


def test_history_carries_attempts_full_text_and_call() -> None:
    """A UI that connects later gets attempts, full text and call with the first message."""
    request_id = new_interaction()
    ui_add_llm_input(request_id, 0, 0, "initial",
                     [{"role": "user", "chars": 28, "preview": "Where does Bob the Cat live?"}])
    index = ui_add_checkpoint(request_id, "thinking", "thinking", "I must",
                              full_text=f"I must obtain {CALL}")
    ui_mark_checkpoint_instantrag(request_id, index, CALL)
    ui_add_llm_input(request_id, 0, 1, "instantrag",
                     [{"role": "user", "chars": 1300, "preview": '<RESULTS><RAG id="rag-1"> … </RAG></RESULTS>'}])

    async def first_message() -> dict:
        response = await ui_events_endpoint(None)
        stream = response.body_iterator
        try:
            chunk = await stream.__anext__()
        finally:
            await stream.aclose()
        return json.loads(chunk.removeprefix("data: "))

    history = asyncio.run(first_message())
    assert history["type"] == "history"
    item = next(entry for entry in history["interactions"] if entry["id"] == request_id)
    assert [entry["reason"] for entry in item["llm_inputs"]] == ["initial", "instantrag"]
    assert item["llm_inputs"][1]["messages"][0]["preview"].startswith("<RESULTS>")
    card = item["checkpoints"][index]
    assert (card["full_text"], card["instantrag_call"]) == (f"I must obtain {CALL}", CALL)
