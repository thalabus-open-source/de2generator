"""Tests of the mini RAG: data, sectioning, search with filters and the 4 test questions.

Call from the repo root:  .venv\\Scripts\\python.exe -m pytest tools/rag/tests
The index is built if needed; on the very first run Chroma downloads the embedding model.
"""

import pytest

from tools.rag import RagError, search
from tools.rag.build_index import build_index
from tools.rag.common import (
    DATA_DIR,
    MAX_SECTION_CHARS,
    build_sections,
    group_paragraphs,
    load_catalog,
    read_story,
    truncate,
)

# Test question, expected source, core fact (verbatim in the book)
TEST_QUESTIONS = [
    (
        "Where did Joy the Squirrel hide her hazelnuts?",
        "fiction/S-bob_the_cat/B-2",
        "Joy hides seven hazelnuts in Jane's red rain boot",
    ),
    (
        "What is the name of Tom's boat?",
        "fiction/S-charly_the_dog/B-1",
        "Tom's boat is called the Marigold",
    ),
    (
        "Who owns the lantern Bob and Joy found?",
        "fiction/S-bob_the_cat/B-3",
        "The lantern belongs to the neighbour Mrs. Okafor",
    ),
    (
        "How many sailors did Charly help rescue?",
        "fiction/S-charly_the_dog/B-2",
        "Three sailors are rescued",
    ),
]

# Further core facts from the catalogue
OTHER_FACTS = {
    "fiction/S-bob_the_cat/B-1": "Bob sleeps under the blue wheelbarrow",
    "fiction/S-bob_the_cat/B-3": "She thanks them with a sardine pie",
    "fiction/S-charly_the_dog/B-3": (
        "Tom's lost medal is found in the flour sack of the village bakery"
    ),
}


@pytest.fixture(scope="session", autouse=True)
def index():
    count, _ = build_index()
    assert count > 0


def _books():
    cat = load_catalog()
    for dom in cat["domains"]:
        for series in dom["book_series"]:
            for book in series["books"]:
                yield dom["domain"], series["book_series_id"], book


def _story_text(source: str) -> str:
    _, series_id, book_id = source.split("/")
    for _, sid, book in _books():
        if sid == series_id and book["book_id"] == book_id:
            return (DATA_DIR / book["file"]).read_text(encoding="utf-8")
    raise KeyError(source)


# --- Daten -----------------------------------------------------------------


def test_catalog_has_two_series_with_three_books():
    cat = load_catalog()
    assert [d["domain"] for d in cat["domains"]] == ["fiction"]
    series = cat["domains"][0]["book_series"]
    assert [s["book_series_id"] for s in series] == ["S-bob_the_cat", "S-charly_the_dog"]
    for s in series:
        assert [b["book_id"] for b in s["books"]] == ["B-1", "B-2", "B-3"]


@pytest.mark.parametrize("book", [b for _, _, b in _books()], ids=lambda b: b["file"])
def test_story_length_and_no_angle_brackets(book):
    raw = (DATA_DIR / book["file"]).read_text(encoding="utf-8")
    title, paragraphs = read_story(DATA_DIR / book["file"])
    assert title == book["title"]
    words = sum(len(p.split()) for p in paragraphs)
    assert 150 <= words <= 250
    assert "<" not in raw and ">" not in raw


def test_key_facts_occur_in_exactly_one_book():
    facts = {src: fact for _, src, fact in TEST_QUESTIONS} | OTHER_FACTS
    sources = [f"{d}/{sid}/{b['book_id']}" for d, sid, b in _books()]
    for src, fact in facts.items():
        hits = [s for s in sources if fact in _story_text(s)]
        assert hits == [src], fact


# --- Abschnitte ------------------------------------------------------------


@pytest.mark.parametrize("n", range(2, 10))
def test_group_paragraphs_uses_groups_of_two_or_three(n):
    paragraphs = [f"p{i}" for i in range(n)]
    groups = group_paragraphs(paragraphs)
    assert [p for g in groups for p in g] == paragraphs
    assert all(len(g) in (2, 3) for g in groups)


def test_group_paragraphs_prefers_groups_within_limit():
    paragraphs = ["a" * 300] * 6
    # 3 × 300 exceeds 800 characters, so three groups of 2 instead of two of 3
    assert [len(g) for g in group_paragraphs(paragraphs)] == [2, 2, 2]


def test_sections_have_metadata_and_fit_the_limit():
    sections = build_sections()
    assert len(sections) >= 12
    for s in sections:
        assert s.domain == "fiction"
        assert s.book_series_id.startswith("S-") and s.book_id.startswith("B-")
        assert s.section >= 1
        assert len(s.text) <= MAX_SECTION_CHARS


def test_truncate_cuts_at_word_end():
    text = "word " * 300
    out = truncate(text, 50)
    assert len(out) <= 50 and out.endswith("…")
    assert out[:-1].split() == ["word"] * len(out[:-1].split())


# --- Suche -----------------------------------------------------------------


@pytest.mark.parametrize("question,expected,fact", TEST_QUESTIONS, ids=[q for q, _, _ in TEST_QUESTIONS])
def test_test_questions_find_expected_source(question, expected, fact):
    hits = search("fiction", question)
    assert 1 <= len(hits) <= 2
    assert expected in [h["source"] for h in hits]
    assert any(h["source"] == expected and fact in h["text"] for h in hits)


@pytest.mark.parametrize("question,expected,fact", TEST_QUESTIONS, ids=[q for q, _, _ in TEST_QUESTIONS])
def test_test_questions_with_book_filter(question, expected, fact):
    _, series_id, book_id = expected.split("/")
    hits = search("fiction", question, book_series_id=series_id, book_id=book_id)
    assert {h["source"] for h in hits} == {expected}
    assert any(fact in h["text"] for h in hits)


def test_series_filter_limits_sources():
    hits = search("fiction", "Who is the master of the pet?", book_series_id="S-charly_the_dog")
    assert hits and all(h["source"].startswith("fiction/S-charly_the_dog/") for h in hits)


def test_result_format():
    hits = search("fiction", "Where does Bob sleep?", k=1)
    assert len(hits) == 1
    assert set(hits[0]) == {"source", "text"}
    assert hits[0]["source"] == "fiction/S-bob_the_cat/B-1"
    assert len(hits[0]["text"]) <= MAX_SECTION_CHARS
    assert "<" not in hits[0]["text"] and ">" not in hits[0]["text"]


def test_empty_ids_count_as_unset():
    hits = search("fiction", "What is the name of Tom's boat?", book_series_id="", book_id="")
    assert hits


@pytest.mark.parametrize(
    "kwargs,code",
    [
        ({"domain": "fiction", "query": "boat", "book_id": "B-1"}, "invalid_arguments"),
        ({"domain": "fiction", "query": ""}, "invalid_arguments"),
        ({"domain": "fiction", "query": "x" * 201}, "invalid_arguments"),
        ({"domain": "fiction", "query": "boat", "k": 3}, "invalid_arguments"),
        ({"domain": "fiction", "query": "boat", "k": 0}, "invalid_arguments"),
        ({"domain": "", "query": "boat"}, "invalid_arguments"),
        ({"domain": "science", "query": "boat"}, "no_results"),
        ({"domain": "fiction", "query": "boat", "book_series_id": "S-unknown"}, "no_results"),
        (
            {"domain": "fiction", "query": "boat", "book_series_id": "S-bob_the_cat", "book_id": "B-9"},
            "no_results",
        ),
    ],
)
def test_errors(kwargs, code):
    with pytest.raises(RagError) as exc:
        search(**kwargs)
    assert exc.value.code == code
    assert exc.value.message
