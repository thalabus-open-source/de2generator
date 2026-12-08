"""Reassembly of streamed ``delta.tool_calls`` fragments into complete tool calls."""

import json
import uuid


class ToolCallAccumulator:
    """Merges tool-call fragments of one generation attempt.

    A backend streams a call as several fragments sharing an ``index``: the first
    carries ``id`` and ``function.name``, the rest append to
    ``function.arguments``.  Several calls in one response use distinct indices.
    Some gateways omit ``index``; a fragment carrying a new ``id`` then starts a
    new call and an id-less fragment continues the latest one.
    """

    def __init__(self) -> None:
        self._calls: dict[int, dict] = {}
        self._last: int = -1

    def __bool__(self) -> bool:
        return bool(self._calls)

    def add(self, fragments: list) -> None:
        for fragment in fragments:
            self._add_one(fragment)

    def _slot(self, fragment: dict) -> int:
        index = fragment.get("index")
        if isinstance(index, int):
            return index
        call_id = fragment.get("id")
        if call_id and (self._last < 0 or self._calls[self._last]["id"] not in ("", call_id)):
            return self._last + 1
        return max(self._last, 0)

    def _add_one(self, fragment: dict) -> None:
        slot = self._slot(fragment)
        call = self._calls.setdefault(slot, {"id": "", "name": "", "arguments": ""})
        self._last = max(self._last, slot)

        if fragment.get("id") and not call["id"]:
            call["id"] = str(fragment["id"])
        function = fragment.get("function") or {}
        if function.get("name") and not call["name"]:
            call["name"] = str(function["name"])
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            call["arguments"] += arguments
        elif arguments is not None:
            call["arguments"] += json.dumps(arguments)

    def build(self) -> list[dict]:
        """The complete calls in index order, in the non-streaming message format."""
        return [
            {
                "id": call["id"] or f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {"name": call["name"], "arguments": call["arguments"]},
            }
            for _, call in sorted(self._calls.items())
            if call["name"] or call["arguments"]
        ]
