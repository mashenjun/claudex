from __future__ import annotations

import json
from collections import deque
from uuid import uuid4

from app.services.streaming.events import StreamEvent, ToolPayload


class SpoonBotAdapter:
    """Translate spoon-bot Gateway events into Claudex StreamEvent payloads."""

    def __init__(self) -> None:
        self._tool_id_queues: dict[str, deque[str]] = {}

    def reset(self) -> None:
        self._tool_id_queues.clear()

    def translate(self, event: dict[str, object]) -> StreamEvent | None:
        event_type = str(event.get("event") or "")
        raw_data = event.get("data")
        data = raw_data if isinstance(raw_data, dict) else {}

        if event_type == "agent.streaming":
            delta = data.get("delta")
            if isinstance(delta, str) and delta:
                return {"type": "assistant_text", "text": delta}
            return None

        if event_type == "agent.thinking":
            status = data.get("status")
            thinking = status if isinstance(status, str) and status else "Processing..."
            return {"type": "assistant_thinking", "thinking": thinking}

        if event_type == "agent.tool_call":
            tool_name = str(data.get("tool") or "")
            if not tool_name:
                return None

            tool_id = str(uuid4())
            self._tool_id_queues.setdefault(tool_name, deque()).append(tool_id)
            payload: ToolPayload = {
                "id": tool_id,
                "name": tool_name,
                "title": tool_name,
                "status": "started",
                "parent_id": None,
                "input": self._normalize_tool_input(data.get("arguments")),
            }
            return {"type": "tool_started", "tool": payload}

        if event_type == "agent.tool_result":
            tool_name = str(data.get("tool") or "")
            if not tool_name:
                return None

            queue = self._tool_id_queues.get(tool_name)
            tool_id = queue.popleft() if queue else str(uuid4())
            success = bool(data.get("success", True))

            payload: ToolPayload = {
                "id": tool_id,
                "name": tool_name,
                "title": tool_name,
                "status": "completed" if success else "failed",
                "parent_id": None,
            }

            if success:
                payload["result"] = self._normalize_result(data.get("result"))
                return {"type": "tool_completed", "tool": payload}

            payload["error"] = self._stringify_error(data)
            return {"type": "tool_failed", "tool": payload}

        return None

    def _normalize_tool_input(self, value: object) -> dict[str, object] | None:
        if value is None:
            return None
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
            return {"raw": text}
        return {"raw": value}

    def _normalize_result(self, value: object) -> object:
        if not isinstance(value, str):
            return value
        text = value.strip()
        if not text:
            return ""
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return value

    def _stringify_error(self, data: dict[str, object]) -> str:
        error = data.get("error")
        if isinstance(error, str) and error.strip():
            return error

        result = data.get("result")
        if isinstance(result, str):
            return result
        if result is None:
            return "Tool execution failed"
        try:
            return json.dumps(result, ensure_ascii=False)
        except TypeError:
            return str(result)
