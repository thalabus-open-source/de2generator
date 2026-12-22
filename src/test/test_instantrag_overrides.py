"""Per-request InstantRAG switches (PROTOCOL.md 11.10): a fixed list of keys in the de2generator
block overrides the environment for one request only; everything else is ignored."""

import asyncio
import sys
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import instantrag.instantrag as instantrag  # noqa: E402


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for name in ("INSTANTRAG_RESUME", "INSTANTRAG_CONTENT_CALL", "INSTANTRAG_BLOCK_WINDOW",
                 "INSTANTRAG_PARALLEL", "INSTANTRAG_CUT", "INSTANTRAG_DEP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INSTANTRAG_BLOCK_WINDOW", "200")


def test_allowed_keys_are_normalized():
    accepted, ignored = instantrag.request_overrides(
        {"resume": " Restart ", "content_call": "into_think", "block_window": 0, "parallel": False})
    assert accepted == {"resume": "restart", "content_call": "into_think", "block_window": "0",
                        "parallel": "0"}
    assert ignored == []
    assert instantrag.request_overrides({"block_window": "15", "parallel": "true"})[0] == {
        "block_window": "15", "parallel": "1"}


@pytest.mark.parametrize("block, entry", [
    ({"cut": "replace_call"}, "cut='replace_call'"),               # not on the list
    ({"resume": "sometimes"}, "resume='sometimes'"),
    ({"block_window": -1}, "block_window='-1'"),
    ({"block_window": True}, "block_window='True'"),
    ({"parallel": 2}, "parallel='2'"),
    ({"content_call": None}, "content_call='None'"),
])
def test_anything_else_is_ignored(block, entry):
    assert instantrag.request_overrides(block) == ({}, [entry])


def test_the_dep_switch_defaults_to_v22_and_is_overridable():
    """PROTOCOL.md 12.8 (D11): INSTANTRAG_DEP=v2.2 (default) or v2.1, per request as "dep"."""
    assert instantrag.dep_mode() == "v2.2"
    accepted, ignored = instantrag.request_overrides({"dep": " V2.1 "})
    assert (accepted, ignored) == ({"dep": "v2.1"}, [])
    with instantrag.overrides_applied(accepted):
        assert instantrag.dep_mode() == "v2.1"
        assert instantrag.effective_settings()["dep"] == "v2.1"
    assert instantrag.dep_mode() == "v2.2", "the environment again after the request"
    assert instantrag.request_overrides({"dep": "v3"})[1] == ["dep='v3'"]


def test_no_block_and_a_wrong_type():
    assert instantrag.request_overrides(None) == ({}, [])
    accepted, ignored = instantrag.request_overrides(["resume", "restart"])
    assert accepted == {} and ignored[0].startswith("instantrag=")


def test_overrides_apply_inside_the_block_only():
    assert (instantrag.block_window(), instantrag.resume_mode()) == (200, "continue")
    with instantrag.overrides_applied({"block_window": "0", "resume": "restart"}):
        assert (instantrag.block_window(), instantrag.resume_mode()) == (0, "restart")
        assert instantrag.cut_mode() == "keep_call", "keys off the list keep the environment"
        settings = instantrag.effective_settings()
        assert (settings["block_window"], settings["resume"]) == (0, "restart")
    assert (instantrag.block_window(), instantrag.resume_mode()) == (200, "continue")


def test_concurrent_requests_keep_their_own_values():
    async def request(window: str, seen: list) -> None:
        with instantrag.overrides_applied({"block_window": window}):
            for _ in range(3):
                seen.append(instantrag.block_window())
                await asyncio.sleep(0)

    async def both() -> tuple[list, list]:
        first, second = [], []
        await asyncio.gather(request("0", first), request("50", second))
        return first, second

    first, second = asyncio.run(both())
    assert (first, second) == ([0, 0, 0], [50, 50, 50])
