"""Tests for the tool service (tools/service.py). Call in the repo root:

    .venv\\Scripts\\python.exe -m pytest tools/tests
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # Repo-Root

from tools import service  # noqa: E402

client = TestClient(service.app)


@pytest.fixture(autouse=True)
def no_rag_handler():
    service.set_rag_handler(None)
    yield
    service.set_rag_handler(None)


def post(path: str, body) -> dict:
    response = client.post(path, json=body)
    assert response.status_code == 200
    return response.json()


def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize(
    ("x1", "x2", "value"),
    [
        ("3", "4", "12"),
        ("-2", "3", "-6"),
        ("2.5", "4", "10"),
        ("0.1", "0.1", "0.01"),
        ("1.50", "3", "4.5"),
        ("0", "-7", "0"),
        ("123456789012345678901234567890", "10", "1234567890123456789012345678900"),
    ],
)
def test_mul(x1, x2, value):
    assert post("/mul", {"x1": x1, "x2": x2}) == {"value": value}


@pytest.mark.parametrize(
    ("x1", "x2", "value"),
    [
        ("2", "3", "5"),
        ("0.1", "0.2", "0.3"),
        ("-5", "5", "0"),
        ("2.25", "0.75", "3"),
        ("-1.5", "0.25", "-1.25"),
        ("10.000", "0", "10"),
    ],
)
def test_add(x1, x2, value):
    assert post("/add", {"x1": x1, "x2": x2}) == {"value": value}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"x1": "3"}, "missing argument x2"),
        ({"x2": "3"}, "missing argument x1"),
        ({"x1": "3", "x2": "4", "x3": "5"}, "unexpected argument x3"),
        ({"x1": "3", "x2": "4", "id": "mul-1"}, "unexpected argument id"),
        ({"x1": "3", "x2": "abc"}, "x2 is not a number"),
        ({"x1": "<DEP>", "x2": "4"}, "x1 is not a number"),
        ({"x1": "1,5", "x2": "4"}, "x1 is not a number"),
        ({"x1": "1e3", "x2": "4"}, "x1 is not a number"),
        ({"x1": "2+3", "x2": "4"}, "x1 is not a number"),
        ({"x1": ".5", "x2": "4"}, "x1 is not a number"),
        ({"x1": "5.", "x2": "4"}, "x1 is not a number"),
        ({"x1": " 3", "x2": "4"}, "x1 is not a number"),
        ({"x1": 3, "x2": "4"}, "x1 is not a number"),
        ({"x1": "1" * 101, "x2": "4"}, "x1 is not a number"),
        ([1, 2], "body must be a JSON object"),
    ],
)
@pytest.mark.parametrize("path", ["/mul", "/add"])
def test_invalid_arguments(path, body, message):
    assert post(path, body) == {"error": "invalid_arguments", "message": message}


def test_broken_json_is_business_error():
    response = client.post("/add", content=b"{kein json", headers={"Content-Type": "application/json"})
    assert response.status_code == 200
    assert response.json()["error"] == "invalid_arguments"


def test_rag_placeholder():
    body = {"domain": "fiction", "query": "where does Bob sleep"}
    result = post("/rag", body)
    assert result["error"] == "tool_unavailable"
    assert result["message"]


def test_rag_handler_hook():
    seen = []

    def handler(payload):
        seen.append(payload)
        return {"sections": [{"source": "fiction/S-x/B-1", "text": "t"}]}

    service.set_rag_handler(handler)
    body = {"domain": "fiction", "query": "q"}
    assert post("/rag", body) == {"sections": [{"source": "fiction/S-x/B-1", "text": "t"}]}
    assert seen == [body]


def test_rag_handler_exception_is_tool_unavailable():
    def handler(payload):
        raise RuntimeError("kaputt")

    service.set_rag_handler(handler)
    assert post("/rag", {"domain": "fiction", "query": "q"})["error"] == "tool_unavailable"


def test_bound_to_localhost_port():
    assert (service.HOST, service.PORT) == ("127.0.0.1", 8357)


@pytest.mark.parametrize(
    ("value", "text"),
    [("12", "12"), ("2.50", "2.5"), ("-0", "0"), ("0.00", "0"), ("1E+3", "1000"), ("1.0E-7", "0.0000001")],
)
def test_format_number(value, text):
    from decimal import Decimal

    assert service.format_number(Decimal(value)) == text


# --- TOOL_DELAY_MS (Messhilfe, PROTOCOL.md 11.4) ---------------------------------------


@pytest.mark.parametrize("raw, expected", [(None, 0), ("", 0), ("80", 80), ("-5", 0), ("abc", 0)])
def test_tool_delay_ms_wird_gelesen(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("TOOL_DELAY_MS", raising=False)
    else:
        monkeypatch.setenv("TOOL_DELAY_MS", raw)
    assert service.tool_delay_ms() == expected


def test_tool_delay_verzoegert_werkzeuge_aber_nicht_health(monkeypatch):
    import time

    monkeypatch.setenv("TOOL_DELAY_MS", "120")
    started = time.perf_counter()
    response = client.post("/add", json={"x1": "2", "x2": "3"})
    elapsed = time.perf_counter() - started
    assert response.json() == {"value": "5"} and elapsed >= 0.11
    started = time.perf_counter()
    assert client.get("/health").json() == {"status": "ok"}
    assert time.perf_counter() - started < 0.11
