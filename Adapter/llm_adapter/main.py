from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket

from common.config import LlmConfig
from common.constants import (
    ASR_STREAM,
    DEDUPE_TTL_SECONDS,
    LLM_GROUP,
    TTS_STREAM,
    TTS_TTL_SECONDS,
)
from common.ids import chunk_message_id, turn_end_message_id, uuid7
from common.logging import configure_logging
from common.protocol import Envelope, ProtocolError, new_envelope, parse_envelope
from common.redis_bus import RedisBus
from common.text import SentenceSplitter, normalize_speech_text

from .client import LlamaServerClient

LOGGER = logging.getLogger("llm_adapter")
FAILURE_TEXT = "网络或模型服务暂时不可用，请稍后再试。"


class LlmAdapter:
    def __init__(self, config: LlmConfig, bus: RedisBus) -> None:
        self.config = config
        self.bus = bus
        self.client = LlamaServerClient(config)
        self.consumer = f"{socket.gethostname()}-{os.getpid()}"
        self.stopping = asyncio.Event()

    async def run(self) -> None:
        await self.bus.wait_until_ready()
        await self.bus.ensure_group(ASR_STREAM, LLM_GROUP)
        while not self.stopping.is_set():
            try:
                entries = await self.bus.claim_stale(
                    stream=ASR_STREAM,
                    group=LLM_GROUP,
                    consumer=self.consumer,
                    min_idle_ms=150_000,
                )
                if not entries:
                    entries = await self.bus.read_group(
                        stream=ASR_STREAM,
                        group=LLM_GROUP,
                        consumer=self.consumer,
                    )
                for entry_id, fields in entries:
                    await self._process(entry_id, fields.get("data", ""))
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("LLM consumer loop failed")
                await asyncio.sleep(1)

    async def close(self) -> None:
        self.stopping.set()
        await self.client.close()

    async def _process(self, entry_id: str, raw_data: str) -> None:
        try:
            message = parse_envelope(raw_data)
            if message.event_type != "asr.final":
                raise ProtocolError("LLM adapter only accepts asr.final")
        except ProtocolError as exc:
            await self.bus.move_to_dlq(
                source_stream=ASR_STREAM,
                entry_id=entry_id,
                raw_data=raw_data,
                reason=str(exc),
            )
            await self.bus.ack(ASR_STREAM, LLM_GROUP, entry_id)
            return

        if message.expired:
            await self.bus.set_mode(message.session_id, "LISTENING", clear_turn=True)
            await self.bus.ack(ASR_STREAM, LLM_GROUP, entry_id)
            return
        if await self.bus.is_processed(message.message_id):
            await self.bus.ack(ASR_STREAM, LLM_GROUP, entry_id)
            return

        progress = await self.bus.turn_progress(message.turn_id)
        if progress.get("generation_done") == "1":
            await self._finish_message(entry_id, message)
            return
        if progress.get("partial_published") == "1" and progress.get(
            "generation_done"
        ) != "1":
            reply_id = progress.get("reply_id") or uuid7()
            next_index = int(progress.get("last_published_chunk", "-1")) + 1
            await self._publish_chunk(message, reply_id, next_index, FAILURE_TEXT)
            await self._publish_turn_end(message, reply_id, next_index)
            await self._finish_message(entry_id, message)
            return

        reply_id = progress.get("reply_id") or uuid7()
        published = 0
        full_answer: list[str] = []
        user_text = normalize_speech_text(message.payload["text"])
        history = await self.bus.load_history(message.session_id)
        messages = [
            {"role": "system", "content": self.config.system_prompt},
            *history,
            {"role": "user", "content": user_text},
        ]
        messages = await self.client.fit_messages(messages)

        last_error: Exception | None = None
        for attempt in range(2):
            splitter = SentenceSplitter()
            try:
                if not await self.client.healthy():
                    raise ConnectionError("llama-server health check failed")
                async for text_delta in self.client.stream_text(messages):
                    full_answer.append(text_delta)
                    for sentence in splitter.feed(text_delta):
                        await self._publish_chunk(
                            message, reply_id, published, sentence
                        )
                        published += 1
                for sentence in splitter.feed("", final=True):
                    await self._publish_chunk(message, reply_id, published, sentence)
                    published += 1
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                LOGGER.exception(
                    "LLM generation failed",
                    extra={"turn_id": message.turn_id, "trace_id": message.trace_id},
                )
                if published:
                    break
                full_answer.clear()
                if attempt == 0:
                    await asyncio.sleep(1)

        if last_error is not None or published == 0:
            await self._publish_chunk(message, reply_id, published, FAILURE_TEXT)
            published += 1
        elif full_answer:
            await self.bus.append_history(
                message.session_id,
                user_text,
                normalize_speech_text("".join(full_answer)),
            )

        await self._publish_turn_end(message, reply_id, published - 1)
        await self._finish_message(entry_id, message)

    async def _publish_chunk(
        self,
        source: Envelope,
        reply_id: str,
        chunk_index: int,
        text: str,
    ) -> None:
        message = new_envelope(
            event_type="tts.speak",
            session_id=source.session_id,
            turn_id=source.turn_id,
            trace_id=source.trace_id,
            producer="llm_adapter",
            ttl_seconds=TTS_TTL_SECONDS,
            message_id=chunk_message_id(reply_id, chunk_index),
            payload={
                "reply_id": reply_id,
                "chunk_index": chunk_index,
                "text": normalize_speech_text(text),
                "is_final": False,
                "voice": {"sid": 0, "speed": 0.95, "silence_scale": 0.8},
            },
        )
        await self.bus.publish_tts_with_progress(TTS_STREAM, message, chunk_index)

    async def _publish_turn_end(
        self, source: Envelope, reply_id: str, final_chunk_index: int
    ) -> None:
        message = new_envelope(
            event_type="tts.turn_end",
            session_id=source.session_id,
            turn_id=source.turn_id,
            trace_id=source.trace_id,
            producer="llm_adapter",
            ttl_seconds=TTS_TTL_SECONDS,
            message_id=turn_end_message_id(reply_id),
            payload={
                "reply_id": reply_id,
                "final_chunk_index": final_chunk_index,
            },
        )
        await self.bus.publish_turn_end(TTS_STREAM, message)

    async def _finish_message(self, entry_id: str, message: Envelope) -> None:
        await self.bus.mark_processed(message.message_id, DEDUPE_TTL_SECONDS)
        await self.bus.ack(ASR_STREAM, LLM_GROUP, entry_id)
        await self.bus.emit_event(
            "llm.completed", turn_id=message.turn_id, trace_id=message.trace_id
        )


async def async_main() -> None:
    configure_logging()
    config = LlmConfig.from_env()
    bus = RedisBus.from_url(config.redis_url)
    adapter = LlmAdapter(config, bus)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, adapter.stopping.set)
    try:
        await adapter.run()
    finally:
        await adapter.close()
        await bus.close()


def main() -> None:
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
