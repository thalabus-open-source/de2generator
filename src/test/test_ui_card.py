"""The completion card of the live view, drawn by the real scripts (src/static/scripts) in Node.

Server events go through handleEvent as in the browser, clicks run the onclick of the button.
Skipped when Node is not installed.

Run: pytest src/test/test_ui_card.py
"""

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "static" / "scripts"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")

DONE = "generation complete  attempts=1  checkpoints=3  score=96.4"
FULL, COLLAPSE = "▼ full answer", "▲ collapse"
ANSWER = ("The keeper logged every <ship> & every storm.\n\n" + "He climbed the ninety steps. " * 45
          + "\n\n- first item\n- last item")

# Just enough of a page for the scripts: every element exists and keeps its innerHTML
PLAYER = """
import { readFileSync, writeFileSync } from 'node:fs';

class Element {
  innerHTML = '';
  parts = {};
  classList = { add() {}, remove() {}, contains: () => false };
  querySelector(selector) { return (this.parts[selector] ??= new Element()); }
  addEventListener() {}
  appendChild() {}
  remove() {}
}
const elements = {};
globalThis.document = {
  getElementById: id => (elements[id] ??= new Element()),
  createElement: () => new Element(),
  querySelector: () => null,
  querySelectorAll: () => [],
};
globalThis.window = { getSelection: () => '' };

const { handleEvent } = await import('./events/handlers.js');
const { toggleCard, toggleCheckpointText } = await import('./rendering/card.js');
Object.assign(window, { toggleCard, toggleCheckpointText });
const body = () => document.getElementById('card-r1').querySelector('.card-body').innerHTML;

function click(label) {
  const button = [...body().matchAll(/<button [^>]*onclick="([^"]*)">([^<]*)</g)].find(m => m[2] === label);
  if (!button) throw new Error(`no button "${label}"`);
  new Function('event', button[1])({ stopPropagation() {}, target: { tagName: 'BUTTON' } });
}

const steps = JSON.parse(readFileSync(0, 'utf8'));
const header = () => document.getElementById('card-r1').querySelector('.card-hdr').innerHTML;
const pages = steps.map(step => {
  if (step.header) return header();
  if (step.click) click(step.click);
  else if (step.toggleCard) toggleCard('r1');
  else handleEvent(step);
  return body();
});
writeFileSync('pages.json', JSON.stringify(pages));
process.exit(0);
"""


@pytest.fixture(scope="module")
def play(tmp_path_factory):
    """Run events and clicks for one request; returns the card's HTML after every step."""
    folder = tmp_path_factory.mktemp("scripts")
    for source in SCRIPTS.rglob("*.js"):
        copy = folder / source.relative_to(SCRIPTS)
        copy.parent.mkdir(parents=True, exist_ok=True)
        text = source.read_text(encoding="utf-8")
        copy.write_text(text.replace("'/ui/scripts/", f"'{folder.as_uri()}/"), encoding="utf-8")
    (folder / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    (folder / "player.js").write_text(PLAYER, encoding="utf-8")

    def run(*steps: dict) -> list[str]:
        start = {"type": "interaction_start", "interaction": {
            "id": "r1", "number": 1, "model": "m", "status": "in_progress", "checkpoints": [], "stats": {}}}
        done = subprocess.run([NODE, "player.js"], cwd=folder, input=json.dumps([start, *steps]),
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert done.returncode == 0, done.stderr
        return json.loads((folder / "pages.json").read_text(encoding="utf-8"))[1:]

    return run


def checkpoint(text: str, label: str = DONE, kind: str = "ok", **fields) -> dict:
    return {"type": "checkpoint", "request_id": "r1",
            "checkpoint": {"kind": kind, "label": label, "text": text, "time": 1, "entropy": None, **fields}}


def shown(page: str, kind: str = "ok") -> tuple[str, list[str], list[str]]:
    """The last card of a kind: its text, the buttons in its header, the buttons in its text."""
    header, content = re.findall(
        rf'<div class="cp {kind}[^>]*><div class="cp-hdr">(.*?)</div></div>(.*?)</div>', page, re.S)[-1]
    button = re.compile(r"<button[^>]*>(.*?)</button>", re.S)
    text = html.unescape(re.sub(r"<[^>]*>", "", button.sub("", content)))
    return text, button.findall(header), button.findall(content)


def test_collapsed_card_shows_the_beginning_and_opens_to_the_whole_answer(play) -> None:
    before, opened, closed = play(checkpoint(ANSWER[:1000], full_text=ANSWER), {"click": FULL}, {"click": COLLAPSE})
    text, header, more = shown(before)
    assert len(text) <= 400 and ANSWER.startswith(text) and ANSWER[len(text)].isspace(), "cut after a word"
    assert header == [FULL] and more == [f"… +{len(ANSWER) - len(text):,} chars"]
    assert shown(opened) == (ANSWER, [COLLAPSE], []), "everything, line breaks included"
    assert closed == before
    assert '<div class="cp ok">' in before, "only the buttons react, not the whole card"
    assert 'class="toggle-btn attempt-toggle"' in before, "styled like the LLM-IN button"


def test_the_character_count_opens_the_answer_too(play) -> None:
    before = play(checkpoint(ANSWER))[-1]
    count = shown(before)[2][0]
    assert shown(play(checkpoint(ANSWER), {"click": count})[-1]) == (ANSWER, [COLLAPSE], [])


@pytest.mark.parametrize("answer, preview", [
    ("word " * 79 + "overlong tail", 394),       # the 400th character lies inside a word
    ("word " * 79 + "abcde tail", 400),          # a word ends exactly there
    ("word " * 80 + "tail", 399),                # a space is there
    ("word " * 30 + "x" * 400, 400),             # the last word alone fills more than half of it
    ("x" * 1000, 400),                           # no space at all
])
def test_the_cut_is_at_the_end_of_a_word(play, answer, preview) -> None:
    text, header, more = shown(play(checkpoint(answer))[-1])
    assert text == answer[:preview]
    assert header == [FULL] and more == [f"… +{len(answer) - preview} chars"]


@pytest.mark.parametrize("answer", ["Bob lives there.", "x" * 399, "word " * 80, "[...] OMITTED [...]"])
def test_a_short_answer_is_shown_whole_without_a_button(play, answer) -> None:
    assert shown(play(checkpoint(answer))[-1]) == (answer, [], [])


def test_the_card_stays_open_when_it_is_drawn_again(play) -> None:
    pages = play(
        checkpoint(ANSWER), {"click": FULL},
        {"type": "stats_update", "request_id": "r1", "stats": {"input_tokens": 5}},
        {"type": "checkpoint_semantic_update", "request_id": "r1", "cp_idx": 0, "verdict": "yes"},
        {"type": "logprobs_setting", "enabled": True},
        {"type": "interaction_complete", "request_id": "r1", "final_content": ANSWER, "stats": {}},
        {"toggleCard": True}, {"toggleCard": True},
    )
    summary = pages.pop(-2)
    assert "cp-hdr" not in summary, "the whole request was folded in between"
    assert all(shown(page) == (ANSWER, [COLLAPSE], []) for page in pages[1:])


def test_a_renamed_checkpoint_shows_the_whole_answer(play) -> None:
    """relabel_last_checkpoint: the card itself only has the last block."""
    block = ANSWER.split("\n\n")[-1]
    checkpoints = [checkpoint(ANSWER[:-len(block)], "checkpoint @ token 40"), checkpoint(block, "checkpoint @ token 80")]
    relabel = {"type": "relabel_last_checkpoint", "request_id": "r1", "label": DONE}
    before, renamed, opened = play(*checkpoints, {**relabel, "full_text": ANSWER}, {"click": FULL})[1:]
    assert shown(before) == (block, [], [])
    text, header, _ = shown(renamed)
    assert ANSWER.startswith(text) and 370 < len(text) <= 400 and header == [FULL]
    assert shown(opened) == (ANSWER, [COLLAPSE], [])
    # An answer in one block is complete on the card, so the server sends no second copy
    assert shown(play(checkpoint(ANSWER, "checkpoint @ token 40"), relabel, {"click": FULL})[-1])[0] == ANSWER


def test_token_colours_never_change_the_text(play) -> None:
    """The server sends token data for the first 1000 characters; the rest stays plain."""
    tokens = [{"t": part, "p": 0.99} for part in re.findall(r"\s*\S+", ANSWER[:1000])]
    on = {"type": "logprobs_setting", "enabled": True}
    collapsed, opened = play(on, checkpoint(ANSWER[:1000], full_text=ANSWER, token_lps=tokens), {"click": FULL})[1:]
    text, _, _ = shown(collapsed)
    assert len(text) <= 400 and ANSWER.startswith(text)
    assert shown(opened)[0] == ANSWER
    assert 0 < collapsed.count('class="lp') < opened.count('class="lp')
    # The data of another block (renamed checkpoint) gives no colour, even if its first word fits
    other = play(on, checkpoint("The end.", full_text=ANSWER, token_lps=[{"t": "The", "p": 0.1}]))[-1]
    assert 'class="lp' not in other and ANSWER.startswith(shown(other)[0])


def test_other_shortened_cards_stay_as_they_were(play) -> None:
    results = "<RESULTS>" + "At 14 Willow Lane. " * 20
    page = play(checkpoint(results, "RAG results", "instantrag_result"),
                checkpoint("I must", "thinking @ CHAR- 40", "thinking", full_text="I must look at the log."))[-1]
    assert shown(page, "instantrag_result") == (results[:250], [], [f"… +{len(results) - 250} chars"])
    assert shown(page, "thinking") == ("I must", [], ["… +17 chars"])
    assert page.count(' expandable" onclick="window.toggleCheckpointText(') == 2, "a click on the card opens them"


def test_the_thalabus_time_pill_stands_before_the_goal_and_only_after_a_query(play) -> None:
    named = {"type": "interaction_start", "interaction": {
        "id": "r1", "number": 1, "model": "m", "status": "in_progress", "checkpoints": [], "stats": {},
        "goal_id": "1.5", "agent_name": "Helper"}}
    took = {"type": "thalabus_time", "request_id": "r1", "ms": 1945.6, "queries": 2}
    done = {"type": "interaction_complete", "request_id": "r1", "final_content": "", "stats": {}}
    _, before, _, after, _, completed = play(named, {"header": True}, took, {"header": True},
                                             done, {"header": True})
    assert "thalabus-time" not in before
    assert 0 < after.find("1.946s") < after.find("goal-id") < after.find("agent-name")
    assert "Total time of 2 thalabus queries" in after
    assert "1.946s" in completed, "the final stats do not remove it"
