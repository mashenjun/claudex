from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote
from uuid import uuid4

import aiohttp
import modal

from app.constants import (
    REDIS_KEY_PERMISSION_REQUEST,
    REDIS_KEY_PERMISSION_RESPONSE,
    SPOONBOT_GATEWAY_PORT,
)
from app.core.config import get_settings
from app.db.session import SessionLocal
from app.models.db_models import Chat, User, UserSettings
from app.services.exceptions import ClaudeAgentException
from app.services.sandbox_providers.types import SandboxProviderType
from app.services.spoonbot_gateway import build_spoonbot_gateway_api_key
from app.services.streaming.events import StreamEvent
from app.services.streaming.spoonbot_adapter import SpoonBotAdapter
from app.services.user import UserService
from app.utils.redis import redis_connection, redis_pubsub

settings = get_settings()
logger = logging.getLogger(__name__)


class SpoonBotAgentService:
    def __init__(self, session_factory: Callable[..., Any] | None = None) -> None:
        self.session_factory = session_factory or SessionLocal
        self._total_cost_usd = 0.0
        self._active_session: aiohttp.ClientSession | None = None
        self._active_ws: aiohttp.ClientWebSocketResponse | None = None
        self._cancel_requested = False
        self._adapter = SpoonBotAdapter()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        await self.cancel_active_stream()
        return False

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
        session_callback: Callable[[str], None] | None = None,
        thinking_mode: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        is_custom_prompt: bool = False,
    ) -> AsyncIterator[StreamEvent]:
        del model_id, permission_mode, session_id, session_callback, thinking_mode
        del is_custom_prompt

        self._total_cost_usd = 0.0
        self._cancel_requested = False
        self._adapter.reset()

        sandbox_id = str(chat.sandbox_id) if chat.sandbox_id else None
        if not sandbox_id:
            raise ClaudeAgentException(
                "Chat does not have an associated sandbox environment"
            )

        user_settings = await UserService(
            session_factory=self.session_factory
        ).get_user_settings(user.id)

        if user_settings.sandbox_provider != SandboxProviderType.MODAL.value:
            raise ClaudeAgentException(
                "Spoon-bot backend currently requires Modal sandbox provider"
            )
        if not user_settings.modal_api_key:
            raise ClaudeAgentException("Modal API key is required for spoon-bot backend")

        gateway_api_key = build_spoonbot_gateway_api_key(sandbox_id)
        message = self._build_gateway_message(
            prompt=prompt,
            system_prompt=system_prompt,
            custom_instructions=custom_instructions,
            attachments=attachments,
        )

        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                async for event in self._stream_once(
                    chat_id=str(chat.id),
                    sandbox_id=sandbox_id,
                    modal_api_key=user_settings.modal_api_key,
                    gateway_api_key=gateway_api_key,
                    message=message,
                ):
                    yield event
                return
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError, OSError) as exc:
                if self._cancel_requested:
                    return
                if attempt >= max_attempts:
                    raise ClaudeAgentException(
                        "Spoon-bot agent stopped responding"
                    ) from exc
                yield {
                    "type": "assistant_thinking",
                    "thinking": "Reconnecting to spoon-bot gateway...",
                }
                await asyncio.sleep(2 ** (attempt - 1))
            finally:
                await self._close_connection()

    async def _stream_once(
        self,
        *,
        chat_id: str,
        sandbox_id: str,
        modal_api_key: str,
        gateway_api_key: str,
        message: str,
    ) -> AsyncIterator[StreamEvent]:
        gateway_url = await self._get_modal_tunnel_url(
            sandbox_id=sandbox_id,
            modal_api_key=modal_api_key,
        )
        ws_url = self._build_gateway_ws_url(gateway_url, gateway_api_key)

        timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_connect=15)
        self._active_session = aiohttp.ClientSession(timeout=timeout)

        await self._wait_for_gateway_ready(gateway_url, timeout_seconds=30)
        self._active_ws = await self._active_session.ws_connect(ws_url, heartbeat=30)

        request_payload = {
            "id": f"msg_{uuid4().hex[:12]}",
            "type": "request",
            "method": "chat.send",
            "params": {
                "message": message,
                "session_key": chat_id,
            },
        }
        await self._active_ws.send_json(request_payload)

        complete_text: str | None = None

        async for ws_message in self._active_ws:
            if ws_message.type == aiohttp.WSMsgType.TEXT:
                payload = self._parse_json_object(ws_message.data)
                if not payload:
                    continue

                response_content = self._extract_response_content(payload)
                if response_content:
                    yield {"type": "assistant_text", "text": response_content}
                    return

                event = self._extract_gateway_event(payload)
                if not event:
                    continue

                event_type = event["event"]
                data = event["data"]

                if event_type == "confirm.request":
                    permission_event = await self._store_and_build_permission_event(
                        chat_id, data
                    )
                    if permission_event:
                        yield permission_event
                        request_id = permission_event["request_id"]
                        timeout_seconds = self._extract_timeout_seconds(data)
                        response = await self._wait_for_permission_response(
                            request_id=request_id,
                            timeout_seconds=timeout_seconds,
                        )
                        await self._send_confirmation_response(
                            request_id=request_id,
                            response=response,
                        )
                    continue

                if event_type == "agent.error":
                    error_msg = data.get("message")
                    message_text = (
                        error_msg
                        if isinstance(error_msg, str) and error_msg
                        else "Spoon-bot Gateway returned an error"
                    )
                    raise ClaudeAgentException(message_text)

                if event_type == "agent.complete":
                    complete_text = self._extract_complete_text(data)
                    continue

                if event_type == "agent.cancelled":
                    break

                translated = self._adapter.translate(event)
                if translated:
                    yield translated
                continue

            if ws_message.type in {
                aiohttp.WSMsgType.ERROR,
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
            }:
                raise aiohttp.ClientConnectionError("Gateway websocket disconnected")

        if complete_text:
            yield {"type": "assistant_text", "text": complete_text}

    @staticmethod
    def _build_gateway_message(
        *,
        prompt: str,
        system_prompt: str,
        custom_instructions: str | None,
        attachments: list[dict[str, Any]] | None,
    ) -> str:
        parts: list[str] = []

        if system_prompt.strip():
            parts.append(f"<system_prompt>\n{system_prompt.strip()}\n</system_prompt>")

        if custom_instructions and custom_instructions.strip():
            parts.append(
                "<user_instructions>\n"
                f"{custom_instructions.strip()}\n"
                "</user_instructions>"
            )

        if attachments:
            files_list = "\n".join(
                f"- /home/user/{str(item.get('file_path', '')).split('/')[-1]}"
                for item in attachments
                if item.get("file_path")
            )
            if files_list:
                parts.append(
                    "<user_attachments>\n"
                    "User uploaded the following files\n"
                    f"{files_list}\n"
                    "</user_attachments>"
                )

        parts.append(f"<user_prompt>{prompt}</user_prompt>")
        return "\n\n".join(parts)

    @staticmethod
    def _setup_modal_auth_env(api_key: str) -> None:
        if ":" in api_key:
            token_id, token_secret = api_key.split(":", 1)
            os.environ["MODAL_TOKEN_ID"] = token_id
            os.environ["MODAL_TOKEN_SECRET"] = token_secret
            return
        os.environ["MODAL_TOKEN_ID"] = api_key

    async def _get_modal_tunnel_url(self, sandbox_id: str, modal_api_key: str) -> str:
        self._setup_modal_auth_env(modal_api_key)

        last_error: Exception | None = None
        for _ in range(10):
            try:
                sandbox = await modal.Sandbox.from_id.aio(sandbox_id)
                tunnels = sandbox.tunnels()
                tunnel = tunnels.get(SPOONBOT_GATEWAY_PORT)
                if tunnel and getattr(tunnel, "url", None):
                    return str(tunnel.url).rstrip("/")
            except Exception as exc:
                last_error = exc
            await asyncio.sleep(1)

        raise ClaudeAgentException(
            "Unable to resolve spoon-bot Gateway tunnel for sandbox"
        ) from last_error

    async def _wait_for_gateway_ready(
        self, gateway_url: str, timeout_seconds: int = 30
    ) -> None:
        if not self._active_session:
            raise ClaudeAgentException("Gateway HTTP session not initialized")

        deadline = asyncio.get_running_loop().time() + timeout_seconds
        ready_url = f"{gateway_url}/ready"
        while asyncio.get_running_loop().time() < deadline:
            try:
                async with self._active_session.get(ready_url) as response:
                    if response.status == 200:
                        return
            except Exception:
                pass
            await asyncio.sleep(1)

        raise ClaudeAgentException("Spoon-bot Gateway failed to start")

    @staticmethod
    def _build_gateway_ws_url(gateway_url: str, api_key: str) -> str:
        if gateway_url.startswith("https://"):
            ws_base = gateway_url.replace("https://", "wss://", 1)
        elif gateway_url.startswith("http://"):
            ws_base = gateway_url.replace("http://", "ws://", 1)
        else:
            ws_base = gateway_url
        return f"{ws_base}/v1/ws?api_key={quote(api_key, safe='')}"

    @staticmethod
    def _extract_response_content(payload: dict[str, object]) -> str | None:
        if payload.get("type") != "response":
            return None
        result = payload.get("result")
        if not isinstance(result, dict):
            return None
        content = result.get("content")
        if isinstance(content, str) and content.strip():
            return content
        return None

    @staticmethod
    def _extract_complete_text(data: dict[str, object]) -> str | None:
        response = data.get("response")
        if isinstance(response, str) and response.strip():
            return response
        return None

    @staticmethod
    def _parse_json_object(payload: str) -> dict[str, object] | None:
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _extract_gateway_event(
        payload: dict[str, object],
    ) -> dict[str, dict[str, object] | str] | None:
        event_name = payload.get("event")
        if isinstance(event_name, str):
            raw_data = payload.get("data")
            data = raw_data if isinstance(raw_data, dict) else {}
            return {"event": event_name, "data": data}

        nested = payload.get("event")
        if isinstance(nested, dict):
            nested_name = nested.get("event")
            if isinstance(nested_name, str):
                raw_data = nested.get("data")
                data = raw_data if isinstance(raw_data, dict) else {}
                return {"event": nested_name, "data": data}

        return None

    async def _store_and_build_permission_event(
        self, chat_id: str, data: dict[str, object]
    ) -> StreamEvent | None:
        request_id = data.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            return None

        tool_name_raw = data.get("tool_name")
        tool_name = (
            tool_name_raw
            if isinstance(tool_name_raw, str) and tool_name_raw
            else "unknown_tool"
        )

        tool_input: dict[str, object] = {}
        for key in ("description", "risk_level", "timeout_seconds"):
            value = data.get(key)
            if value is not None:
                tool_input[key] = value
        if not tool_input:
            tool_input = dict(data)

        payload = json.dumps(
            {
                "chat_id": chat_id,
                "tool_name": tool_name,
                "tool_input": tool_input,
                "timestamp": asyncio.get_running_loop().time(),
            }
        )
        async with redis_connection() as redis:
            await redis.setex(
                REDIS_KEY_PERMISSION_REQUEST.format(request_id=request_id),
                settings.PERMISSION_REQUEST_TTL_SECONDS,
                payload,
            )

        return {
            "type": "permission_request",
            "request_id": request_id,
            "tool_name": tool_name,
            "tool_input": tool_input,
        }

    @staticmethod
    def _extract_timeout_seconds(data: dict[str, object]) -> int:
        value = data.get("timeout_seconds")
        if isinstance(value, int) and value > 0:
            return value
        return settings.PERMISSION_REQUEST_TTL_SECONDS

    async def _wait_for_permission_response(
        self, request_id: str, timeout_seconds: int
    ) -> dict[str, object]:
        channel = REDIS_KEY_PERMISSION_RESPONSE.format(request_id=request_id)
        async with redis_connection() as redis:
            async with redis_pubsub(redis, channel) as pubsub:
                try:
                    async with asyncio.timeout(timeout_seconds):
                        async for message in pubsub.listen():
                            if message.get("type") != "message":
                                continue
                            raw_data = message.get("data")
                            if not isinstance(raw_data, str):
                                continue
                            parsed = self._parse_json_object(raw_data)
                            if not parsed:
                                continue
                            approved = bool(parsed.get("approved"))
                            response: dict[str, object] = {"approved": approved}
                            alt = parsed.get("alternative_instruction")
                            answers = parsed.get("user_answers")
                            if isinstance(alt, str) and alt:
                                response["alternative_instruction"] = alt
                            if isinstance(answers, dict):
                                response["user_answers"] = answers
                            return response
                except TimeoutError:
                    return {
                        "approved": False,
                        "alternative_instruction": "Permission request timed out",
                    }

        return {
            "approved": False,
            "alternative_instruction": "Permission request expired",
        }

    async def _send_confirmation_response(
        self, request_id: str, response: dict[str, object]
    ) -> None:
        if not self._active_ws or self._active_ws.closed:
            return

        params: dict[str, object] = {
            "request_id": request_id,
            "approved": bool(response.get("approved")),
        }
        alt = response.get("alternative_instruction")
        if isinstance(alt, str) and alt:
            params["alternative_instruction"] = alt

        user_answers = response.get("user_answers")
        if isinstance(user_answers, dict):
            params["user_answers"] = user_answers

        payload = {
            "id": f"cfm_{uuid4().hex[:12]}",
            "type": "request",
            "method": "confirm.respond",
            "params": params,
        }
        await self._active_ws.send_json(payload)

    def get_total_cost_usd(self) -> float:
        return self._total_cost_usd

    def get_active_transport(self) -> None:
        return None

    async def get_context_token_usage(
        self,
        session_id: str,
        sandbox_id: str,
        model_id: str,
        user_settings: UserSettings,
    ) -> int | None:
        del session_id, sandbox_id, model_id, user_settings
        return None

    def supports_context_usage(self) -> bool:
        return False

    async def cancel_active_stream(self) -> None:
        self._cancel_requested = True

        if self._active_ws and not self._active_ws.closed:
            with suppress(Exception):
                await self._active_ws.send_json(
                    {
                        "id": f"cancel_{uuid4().hex[:12]}",
                        "type": "request",
                        "method": "chat.cancel",
                        "params": {},
                    }
                )

        await self._close_connection()

    async def _close_connection(self) -> None:
        if self._active_ws is not None:
            with suppress(Exception):
                await self._active_ws.close()
            self._active_ws = None

        if self._active_session is not None:
            with suppress(Exception):
                await self._active_session.close()
            self._active_session = None
