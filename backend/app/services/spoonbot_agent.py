from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import AsyncIterator, Callable
from types import TracebackType
from typing import Any, Self

import aiohttp

from app.constants import SPOONBOT_GATEWAY_PORT, derive_gateway_api_key
from app.services.streaming.events import StreamEvent
from app.services.streaming.spoonbot_adapter import SpoonBotAdapter
from app.services.user import UserService

logger = logging.getLogger(__name__)

GATEWAY_READY_TIMEOUT = 30
GATEWAY_READY_POLL_INTERVAL = 1.0
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 1


class SpoonBotAgentService:
    def __init__(self, session_factory: Callable[..., Any] | None = None) -> None:
        from app.db.session import SessionLocal

        self.session_factory = session_factory or SessionLocal
        self._total_cost_usd = 0.0
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._http_session: aiohttp.ClientSession | None = None
        self._cancelled = False

    async def __aenter__(self) -> Self:
        self._http_session = aiohttp.ClientSession()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        try:
            await self.cancel_active_stream()
        except Exception as cleanup_error:
            logger.error(
                "Error during SpoonBotAgentService cleanup: %s",
                cleanup_error,
                exc_info=True,
            )
            if exc_type is None:
                raise
        finally:
            if self._http_session:
                await self._http_session.close()
                self._http_session = None
        return False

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
    ) -> AsyncIterator[StreamEvent]:
        chat_id = str(chat.id)
        sandbox_id = str(chat.sandbox_id) if chat.sandbox_id else ""
        if not sandbox_id:
            raise RuntimeError(
                "Chat does not have an associated sandbox environment"
            )

        user_settings = await UserService(
            session_factory=self.session_factory
        ).get_user_settings(user.id)

        gateway_url = await self._get_gateway_url(
            sandbox_id, user_settings.sandbox_provider, user_settings
        )
        gateway_api_key = self._get_gateway_api_key(sandbox_id)

        user_prompt = self._prepare_user_prompt(
            prompt, custom_instructions, attachments
        )

        adapter = SpoonBotAdapter()

        for attempt in range(MAX_RETRIES):
            try:
                async for event in self._stream_from_gateway(
                    gateway_url=gateway_url,
                    gateway_api_key=gateway_api_key,
                    message=user_prompt,
                    session_key=chat_id,
                    adapter=adapter,
                ):
                    yield event
                return
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt < MAX_RETRIES - 1 and not self._cancelled:
                    wait_time = RETRY_BACKOFF_BASE * (2**attempt)
                    logger.warning(
                        "WebSocket connection failed (attempt %d/%d): %s. "
                        "Retrying in %ds...",
                        attempt + 1,
                        MAX_RETRIES,
                        exc,
                        wait_time,
                    )
                    yield {
                        "type": "system",
                        "data": {"status": "Reconnecting..."},
                    }
                    await asyncio.sleep(wait_time)
                    adapter.reset()
                else:
                    raise RuntimeError(
                        "Spoon-bot agent stopped responding after "
                        f"{MAX_RETRIES} retries: {exc}"
                    ) from exc

    async def _stream_from_gateway(
        self,
        gateway_url: str,
        gateway_api_key: str,
        message: str,
        session_key: str,
        adapter: SpoonBotAdapter,
    ) -> AsyncIterator[StreamEvent]:
        if not self._http_session:
            self._http_session = aiohttp.ClientSession()

        ws_url = f"{gateway_url}/v1/ws?api_key={gateway_api_key}"
        ws_url = ws_url.replace("https://", "wss://").replace("http://", "ws://")

        async with self._http_session.ws_connect(
            ws_url, timeout=aiohttp.ClientWSTimeout(ws_close=60.0)
        ) as ws:
            self._ws = ws

            try:
                request_payload = {
                    "id": f"msg_{secrets.token_hex(8)}",
                    "type": "request",
                    "method": "chat.send",
                    "params": {
                        "message": message,
                        "session_key": session_key,
                    },
                }
                await ws.send_json(request_payload)

                async for msg in ws:
                    if self._cancelled:
                        break

                    if msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            event_data = json.loads(msg.data)
                        except json.JSONDecodeError:
                            logger.warning(
                                "Invalid JSON from spoon-bot Gateway"
                            )
                            continue

                        event_type = event_data.get("event", "")

                        if event_type == "agent.error":
                            error_msg = event_data.get("data", {}).get(
                                "message", "Unknown spoon-bot error"
                            )
                            raise RuntimeError(f"Spoon-bot error: {error_msg}")

                        if event_type == "agent.complete":
                            break

                        if event_type == "agent.cancelled":
                            break

                        if event_type == "confirm.request":
                            stream_event = adapter.translate(event_data)
                            if stream_event:
                                yield stream_event
                            request_id = event_data.get("data", {}).get(
                                "request_id", ""
                            )
                            approved = await self._wait_for_permission(
                                str(request_id)
                            )
                            confirm_payload = {
                                "id": f"cfm_{secrets.token_hex(8)}",
                                "type": "request",
                                "method": "confirm.respond",
                                "params": {
                                    "request_id": str(request_id),
                                    "approved": approved,
                                },
                            }
                            await ws.send_json(confirm_payload)
                            continue

                        stream_event = adapter.translate(event_data)
                        if stream_event:
                            yield stream_event

                    elif msg.type in (
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        raise aiohttp.ClientError(
                            f"WebSocket closed unexpectedly: {msg.type}"
                        )
            finally:
                self._ws = None

    def get_total_cost_usd(self) -> float:
        return self._total_cost_usd

    def get_active_transport(self) -> None:
        return None

    async def get_context_token_usage(
        self,
        session_id: str,
        sandbox_id: str,
        model_id: str,
        user_settings: Any,
    ) -> None:
        return None

    async def cancel_active_stream(self) -> None:
        self._cancelled = True
        if self._ws and not self._ws.closed:
            try:
                cancel_payload = {
                    "id": f"cancel_{secrets.token_hex(8)}",
                    "type": "request",
                    "method": "chat.cancel",
                    "params": {},
                }
                await self._ws.send_json(cancel_payload)
                await self._ws.close()
            except Exception as exc:
                logger.error("Error cancelling spoon-bot stream: %s", exc)
            finally:
                self._ws = None

    @staticmethod
    async def _wait_for_permission(
        request_id: str, timeout: float = 300.0
    ) -> bool:
        from redis.asyncio import Redis as AsyncRedis

        from app.constants import REDIS_KEY_PERMISSION_RESPONSE
        from app.core.config import get_settings as _get_settings

        redis_url = _get_settings().REDIS_URL
        channel = REDIS_KEY_PERMISSION_RESPONSE.format(request_id=request_id)
        redis_client: AsyncRedis[str] | None = None

        try:
            redis_client = AsyncRedis.from_url(
                redis_url, decode_responses=True
            )
            pubsub = redis_client.pubsub()
            await pubsub.subscribe(channel)

            deadline = asyncio.get_event_loop().time() + timeout
            while asyncio.get_event_loop().time() < deadline:
                msg = await asyncio.wait_for(
                    pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=1.0
                    ),
                    timeout=5.0,
                )
                if msg and msg.get("type") == "message":
                    data = json.loads(msg["data"])
                    return bool(data.get("approved", False))

            return False
        except Exception as exc:
            logger.error(
                "Error waiting for permission response %s: %s",
                request_id,
                exc,
            )
            return False
        finally:
            if redis_client:
                await redis_client.close()

    async def _get_gateway_url(
        self,
        sandbox_id: str,
        sandbox_provider: str,
        user_settings: Any,
    ) -> str:
        from app.services.sandbox_providers import SandboxProviderType

        if sandbox_provider == SandboxProviderType.MODAL.value:
            from app.services.sandbox_providers.modal_provider import (
                ModalSandboxProvider,
            )

            if not user_settings.modal_api_key:
                raise RuntimeError(
                    "Modal API key is required for spoon-bot Gateway"
                )
            provider = ModalSandboxProvider(api_key=user_settings.modal_api_key)
            sandbox = await provider._get_sandbox(sandbox_id)
            tunnels = sandbox.tunnels()
            if SPOONBOT_GATEWAY_PORT in tunnels:
                return tunnels[SPOONBOT_GATEWAY_PORT].url
            raise RuntimeError(
                f"No tunnel URL for port {SPOONBOT_GATEWAY_PORT}"
            )

        return f"http://localhost:{SPOONBOT_GATEWAY_PORT}"

    @staticmethod
    def _get_gateway_api_key(sandbox_id: str) -> str:
        from app.core.config import get_settings as _get_settings

        return derive_gateway_api_key(
            sandbox_id, _get_settings().SECRET_KEY
        )

    @staticmethod
    def _prepare_user_prompt(
        prompt: str,
        custom_instructions: str | None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> str:
        parts: list[str] = []

        if custom_instructions and custom_instructions.strip():
            parts.append(
                f"<user_instructions>\n{custom_instructions.strip()}"
                f"\n</user_instructions>\n\n"
            )

        if attachments:
            files_list = "\n".join(
                f"- /home/user/{att['file_path'].split('/')[-1]}"
                for att in attachments
            )
            parts.append(
                f"<user_attachments>\nUser uploaded the following files\n"
                f"{files_list}\n</user_attachments>\n\n"
            )

        parts.append(prompt)
        return "".join(parts)
