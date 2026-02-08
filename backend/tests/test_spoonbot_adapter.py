from app.services.streaming.spoonbot_adapter import SpoonBotAdapter


class TestSpoonBotAdapter:
    def test_streaming_event_maps_to_assistant_text(self) -> None:
        adapter = SpoonBotAdapter()

        event = {
            "event": "agent.streaming",
            "data": {"delta": "Hello"},
        }

        mapped = adapter.translate(event)
        assert mapped == {"type": "assistant_text", "text": "Hello"}

    def test_tool_events_keep_fifo_order_per_tool_name(self) -> None:
        adapter = SpoonBotAdapter()

        start_a = adapter.translate(
            {"event": "agent.tool_call", "data": {"tool": "shell", "arguments": {}}}
        )
        start_b = adapter.translate(
            {"event": "agent.tool_call", "data": {"tool": "shell", "arguments": {}}}
        )
        done_a = adapter.translate(
            {"event": "agent.tool_result", "data": {"tool": "shell", "success": True}}
        )
        done_b = adapter.translate(
            {"event": "agent.tool_result", "data": {"tool": "shell", "success": True}}
        )

        assert start_a is not None
        assert start_b is not None
        assert done_a is not None
        assert done_b is not None

        assert start_a["tool"]["id"] != start_b["tool"]["id"]
        assert done_a["tool"]["id"] == start_a["tool"]["id"]
        assert done_b["tool"]["id"] == start_b["tool"]["id"]

    def test_tool_failure_maps_to_tool_failed(self) -> None:
        adapter = SpoonBotAdapter()

        adapter.translate(
            {"event": "agent.tool_call", "data": {"tool": "web_search", "arguments": {}}}
        )
        failed = adapter.translate(
            {
                "event": "agent.tool_result",
                "data": {
                    "tool": "web_search",
                    "success": False,
                    "error": "permission denied",
                },
            }
        )

        assert failed is not None
        assert failed["type"] == "tool_failed"
        assert failed["tool"]["status"] == "failed"
        assert failed["tool"]["error"] == "permission denied"
