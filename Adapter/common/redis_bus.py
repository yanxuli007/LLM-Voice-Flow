from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from .constants import (
    DLQ_STREAM,
    EVENT_STREAM,
    MAX_STREAM_LENGTH,
    dedupe_key,
    session_history_key,
    session_state_key,
    turn_progress_key,
)
from .protocol import Envelope


ACCEPT_ASR_SCRIPT = """
local mode = redis.call('HGET', KEYS[1], 'mode')
if mode ~= 'LISTENING' then
  return 0
end
redis.call('HSET', KEYS[1],
  'mode', 'THINKING',
  'active_turn_id', ARGV[1],
  'trace_id', ARGV[2],
  'updated_at_ms', ARGV[3])
redis.call('XADD', KEYS[2], 'MAXLEN', '~', ARGV[4], '*', 'data', ARGV[5])
return 1
"""


class RedisBus:
    def __init__(self, client: Any) -> None:
        self.client = client

    @classmethod
    def from_url(cls, url: str) -> "RedisBus":
        try:
            import redis.asyncio as redis
        except ImportError as exc:
            raise RuntimeError(
                "redis package is required; install Adapter with `pip install -e Adapter`"
            ) from exc
        return cls(
            redis.Redis.from_url(
                url,
                decode_responses=True,
                health_check_interval=30,
                socket_connect_timeout=3,
                retry_on_timeout=True,
            )
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def wait_until_ready(self) -> None:
        delay = 1.0
        while True:
            try:
                await self.client.ping()
                return
            except Exception:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def ensure_group(self, stream: str, group: str) -> None:
        try:
            await self.client.xgroup_create(stream, group, id="0-0", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def initialize_session(self, session_id: str, mode: str = "BOOTING") -> None:
        key = session_state_key(session_id)
        await self.client.hsetnx(key, "mode", mode)
        await self.client.hsetnx(key, "updated_at_ms", str(int(time.time() * 1000)))

    async def get_mode(self, session_id: str) -> str:
        return (await self.client.hget(session_state_key(session_id), "mode")) or "BOOTING"

    async def set_mode(
        self,
        session_id: str,
        mode: str,
        *,
        turn_id: str | None = None,
        trace_id: str | None = None,
        clear_turn: bool = False,
    ) -> None:
        key = session_state_key(session_id)
        values: dict[str, str] = {
            "mode": mode,
            "updated_at_ms": str(int(time.time() * 1000)),
        }
        if turn_id is not None:
            values["active_turn_id"] = turn_id
        if trace_id is not None:
            values["trace_id"] = trace_id
        async with self.client.pipeline(transaction=True) as pipe:
            pipe.hset(key, mapping=values)
            if clear_turn:
                pipe.hdel(key, "active_turn_id", "trace_id")
            await pipe.execute()

    async def accept_asr(self, stream: str, message: Envelope) -> bool:
        result = await self.client.eval(
            ACCEPT_ASR_SCRIPT,
            2,
            session_state_key(message.session_id),
            stream,
            message.turn_id,
            message.trace_id,
            str(int(time.time() * 1000)),
            str(MAX_STREAM_LENGTH),
            message.to_json(),
        )
        return bool(result)

    async def publish(self, stream: str, message: Envelope) -> str:
        return await self.client.xadd(
            stream,
            {"data": message.to_json()},
            maxlen=MAX_STREAM_LENGTH,
            approximate=True,
        )

    async def publish_tts_with_progress(
        self, stream: str, message: Envelope, chunk_index: int
    ) -> str:
        async with self.client.pipeline(transaction=True) as pipe:
            pipe.xadd(
                stream,
                {"data": message.to_json()},
                maxlen=MAX_STREAM_LENGTH,
                approximate=True,
            )
            pipe.hset(
                turn_progress_key(message.turn_id),
                mapping={
                    "reply_id": message.payload["reply_id"],
                    "last_published_chunk": str(chunk_index),
                    "partial_published": "1",
                },
            )
            pipe.expire(turn_progress_key(message.turn_id), 86_400)
            values = await pipe.execute()
        return values[0]

    async def mark_generation_done(self, turn_id: str) -> None:
        key = turn_progress_key(turn_id)
        await self.client.hset(key, "generation_done", "1")
        await self.client.expire(key, 86_400)

    async def publish_turn_end(self, stream: str, message: Envelope) -> str:
        key = turn_progress_key(message.turn_id)
        async with self.client.pipeline(transaction=True) as pipe:
            pipe.xadd(
                stream,
                {"data": message.to_json()},
                maxlen=MAX_STREAM_LENGTH,
                approximate=True,
            )
            pipe.hset(key, "generation_done", "1")
            pipe.expire(key, 86_400)
            values = await pipe.execute()
        return values[0]

    async def turn_progress(self, turn_id: str) -> dict[str, str]:
        return await self.client.hgetall(turn_progress_key(turn_id))

    async def read_group(
        self,
        *,
        stream: str,
        group: str,
        consumer: str,
        block_ms: int = 2_000,
    ) -> list[tuple[str, dict[str, str]]]:
        response = await self.client.xreadgroup(
            group,
            consumer,
            {stream: ">"},
            count=1,
            block=block_ms,
        )
        if not response:
            return []
        return response[0][1]

    async def claim_stale(
        self,
        *,
        stream: str,
        group: str,
        consumer: str,
        min_idle_ms: int,
    ) -> list[tuple[str, dict[str, str]]]:
        response = await self.client.xautoclaim(
            stream,
            group,
            consumer,
            min_idle_ms,
            "0-0",
            count=1,
        )
        if not response or len(response) < 2:
            return []
        return response[1]

    async def ack(self, stream: str, group: str, entry_id: str) -> None:
        await self.client.xack(stream, group, entry_id)

    async def is_processed(self, message_id: str) -> bool:
        return bool(await self.client.exists(dedupe_key(message_id)))

    async def mark_processed(self, message_id: str, ttl_seconds: int) -> None:
        await self.client.set(dedupe_key(message_id), "1", ex=ttl_seconds)

    async def emit_event(self, event_type: str, **fields: Any) -> None:
        payload = {
            "event_type": event_type,
            "created_at_ms": str(int(time.time() * 1000)),
            **{key: str(value) for key, value in fields.items() if value is not None},
        }
        await self.client.xadd(
            EVENT_STREAM, payload, maxlen=MAX_STREAM_LENGTH, approximate=True
        )

    async def move_to_dlq(
        self,
        *,
        source_stream: str,
        entry_id: str,
        raw_data: str,
        reason: str,
    ) -> None:
        await self.client.xadd(
            DLQ_STREAM,
            {
                "source_stream": source_stream,
                "source_entry_id": entry_id,
                "reason": reason[:1_000],
                "data": raw_data,
                "failed_at_ms": str(int(time.time() * 1000)),
            },
            maxlen=MAX_STREAM_LENGTH,
            approximate=True,
        )

    async def load_history(self, session_id: str) -> list[dict[str, str]]:
        values = await self.client.lrange(session_history_key(session_id), 0, -1)
        result: list[dict[str, str]] = []
        for value in values:
            try:
                item = json.loads(value)
            except json.JSONDecodeError:
                continue
            if item.get("role") in {"user", "assistant"} and isinstance(
                item.get("content"), str
            ):
                result.append(item)
        return result

    async def append_history(
        self, session_id: str, user_text: str, assistant_text: str
    ) -> None:
        key = session_history_key(session_id)
        entries = (
            json.dumps({"role": "user", "content": user_text}, ensure_ascii=False),
            json.dumps(
                {"role": "assistant", "content": assistant_text}, ensure_ascii=False
            ),
        )
        async with self.client.pipeline(transaction=True) as pipe:
            pipe.rpush(key, *entries)
            pipe.ltrim(key, -12, -1)
            await pipe.execute()
