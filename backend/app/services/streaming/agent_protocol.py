from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any, Protocol, runtime_checkable

from app.services.streaming.events import StreamEvent


@runtime_checkable
class AgentServiceProtocol(Protocol):
    async def get_ai_stream(
        self,
        prompt: str,
        system_prompt: str,
        custom_instructions: str | None,
        user: Any,
        chat: Any,
        model_id: str,
        permission_mode: str = "auto",
        session_id: str | None = None,
        session_callback: Callable[[str], None] | None = None,
        thinking_mode: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        is_custom_prompt: bool = False,
    ) -> AsyncIterator[StreamEvent]: ...

    def get_total_cost_usd(self) -> float: ...

    def get_active_transport(self) -> Any | None: ...

    async def cancel_active_stream(self) -> None: ...
