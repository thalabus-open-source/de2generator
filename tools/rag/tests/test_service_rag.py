"""POST /rag über den Tool-Dienst mit eingehängter Mini-RAG (Lifespan wie beim echten Start)."""

import pytest
from fastapi.testclient import TestClient

from tools import service
from tools.rag import handle_request
from tools.rag.build_index import build_index
from tools.rag.tests.test_rag import TEST_QUESTIONS


@pytest.fixture(scope="module")
def client():
    build_index()
    with TestClient(service.app) as c:  # "with" startet den Lifespan und hängt die RAG ein
        yield c
    service.set_rag_handler(None)


@pytest.mark.parametrize("question,expected,fact", TEST_QUESTIONS, ids=[q for q, _, _ in TEST_QUESTIONS])
def test_post_rag_test_questions(client, question, expected, fact):
    response = client.post("/rag", json={"domain": "fiction", "query": question})
    assert response.status_code == 200
    sections = response.json()["sections"]
    assert expected in [s["source"] for s in sections]
    assert any(s["source"] == expected and fact in s["text"] for s in sections)


def test_post_rag_with_filter(client):
    body = {
        "domain": "fiction",
        "book_series_id": "S-bob_the_cat",
        "book_id": "B-2",
        "query": "where are the hazelnuts",
    }
    sections = client.post("/rag", json=body).json()["sections"]
    assert {s["source"] for s in sections} == {"fiction/S-bob_the_cat/B-2"}


def test_post_rag_protocol_error(client):
    body = {"domain": "fiction", "book_id": "B-2", "query": "hazelnuts"}
    assert client.post("/rag", json=body).json()["error"] == "invalid_arguments"


@pytest.mark.parametrize(
    "payload,message",
    [
        ({"domain": "fiction", "query": "q", "id": "rag-1"}, "unexpected argument id"),
        ({"domain": "fiction"}, "missing argument query"),
        ({"query": "q"}, "missing argument domain"),
        ({"domain": "fiction", "query": 5}, "query must be a string"),
    ],
)
def test_handle_request_argument_errors(payload, message):
    assert handle_request(payload) == {"error": "invalid_arguments", "message": message}
