from __future__ import annotations

from uuid import uuid4

from app.services.streaming.events import StreamEvent, ToolPayload


class SpoonBotAdapter:
    def __init__(self) -> None:
        self._tool_id_queues: dict[str, list[str]] = {}

    def reset(self) -> None:
        self._tool_id_queues.clear()

    def translate(self, event: dict[str, object]) -> StreamEvent | None:
        event_type = event.get("event", "")
        data: dict[str, object] = event.get("data", {})  # type: ignore[assignment]

        match event_type:
            case "agent.streaming":
                delta = data.get("delta", "")
                return {"type": "assistant_text", "text": str(delta)}

            case "agent.thinking":
                return {"type": "assistant_thinking", "thinking": "Processing..."}

            case "agent.tool_call":
                tool_name = str(data.get("tool", ""))
                tool_id = str(uuid4())
                self._tool_id_queues.setdefault(tool_name, []).append(tool_id)
                tool: ToolPayload = {
                    "id": tool_id,
                    "name": tool_name,
                    "title": tool_name,
                    "status": "started",
                    "input": data.get("arguments"),  # type: ignore[typeddict-item]
                }
                return {"type": "tool_started", "tool": tool}

            case "agent.tool_result":
                tool_name = str(data.get("tool", ""))
                queue = self._tool_id_queues.get(tool_name, [])
                tool_id = queue.pop(0) if queue else str(uuid4())
                success = data.get("success", True)
                status: str = "completed" if success else "failed"
                tool_result: ToolPayload = {
                    "id": tool_id,
                    "name": tool_name,
                    "title": tool_name,
                    "status": status,  # type: ignore[typeddict-item]
                    "result": data.get("result"),  # type: ignore[typeddict-item]
                }
                if not success:
                    tool_result["error"] = str(data.get("error", ""))
                return {"type": f"tool_{status}", "tool": tool_result}  # type: ignore[typeddict-item]

            case "confirm.request":
                return {
                    "type": "permission_request",
                    "request_id": str(data.get("request_id", "")),
                    "tool_name": str(data.get("tool_name", "")),
                    "tool_input": data.get("description", {}),  # type: ignore[typeddict-item]
                }

            case "agent.error" | "agent.complete" | "agent.cancelled":
                return None

            case _:
                return None
