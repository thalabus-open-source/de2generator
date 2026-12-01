"""LLM-IN record: what each attempt sends upstream, summarized for log and UI.

Run: pytest src/test/test_llm_input.py
"""

import sys
import uuid
from pathlib import Path
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import ui.events as events_module  # noqa: E402
from orchestration.telemetry import summarize_messages  # noqa: E402
from ui import _ui_find, ui_add_llm_input, ui_start_interaction  # noqa: E402


def test_short_messages_keep_their_text() -> None:
    question = "Where  does\nBob live?"
    summary = summarize_messages([
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": question},
    ])
    assert summary == [
        {"role": "system", "chars": 9, "preview": "Be brief."},
        {"role": "user", "chars": len(question), "preview": "Where does Bob live?"},
    ]


def test_long_message_is_shortened_to_head_and_tail() -> None:
    text = "<RESULTS>" + "x" * 500 + "</RESULTS>"
    (item,) = summarize_messages([{"role": "user", "content": text}], head=20, tail=10)
    assert item["chars"] == len(text)
    assert item["preview"] == text[:20] + " … " + text[-10:]


def test_content_parts_and_odd_entries() -> None:
    summary = summarize_messages([
        {"role": "user", "content": [
            {"type": "text", "text": "Look:"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]},
        {"role": "assistant", "content": None},
        "not a message",
    ])
    assert summary == [
        {"role": "user", "chars": len("Look: [image_url]"), "preview": "Look: [image_url]"},
        {"role": "assistant", "chars": 0, "preview": ""},
    ]
    assert summarize_messages(None) == []


def test_ui_record_hides_previews_when_content_is_hidden() -> None:
    request_id = f"llm-input-{uuid.uuid4()}"
    ui_start_interaction(request_id, "test-model")
    summary = summarize_messages([{"role": "user", "content": "secret question"}])
    with patch.object(events_module, "UI_SHOW_CONTENT", False):
        ui_add_llm_input(request_id, 0, 1, "instantrag", summary)
    (entry,) = _ui_find(request_id)["llm_inputs"]
    assert (entry["restart"], entry["attempt"], entry["reason"]) == (0, 1, "instantrag")
    assert entry["messages"] == [{"role": "user", "chars": 15, "preview": "[...] OMITTED [...]"}]
