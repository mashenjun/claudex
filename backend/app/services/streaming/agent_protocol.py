from __future__ import annotations

from typing import Any, AsyncIterator, Protocol

from app.models.db_models import Chat, User, UserSettings
from app.services.streaming.events import StreamEvent


class AgentServiceProtocol(Protocol):
    async def get_ai_stream(
        self,
        prompt: str,
        system_prompt: str,
        custom_instructions: str | None,
        user: User,
        chat: Chat,
        model_id: str,
        permission_mode: str = "auto",
        session_id: str | None = None,
        session_callback: Any = None,
        thinking_mode: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        is_custom_prompt: bool = False,
    ) -> AsyncIterator[StreamEvent]: ...

    def get_total_cost_usd(self) -> float: ...

    def get_active_transport(self) -> Any | None: ...

    async def cancel_active_stream(self) -> None: ...

    async def get_context_token_usage(
        self,
        session_id: str,
        sandbox_id: str,
        model_id: str,
        user_settings: UserSettings,
    ) -> int | None: ...

    def supports_context_usage(self) -> bool: ...
