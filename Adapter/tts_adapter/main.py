from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket

from common.config import BaseConfig, env_command
from common.constants import (
    DEDUPE_TTL_SECONDS,
    TTS_GROUP,
    TTS_STREAM,
)
from common.logging import configure_logging
from common.protocol import ProtocolError, parse_envelope
from common.redis_bus import RedisBus

from .engine import TtsEngine

LOGGER = logging.getLogger("tts_adapter")


class TtsAdapter:
    def __init__(self, config: BaseConfig, bus: RedisBus, engine: TtsEngine) -> None:
        self.config = config
        self.bus = bus
        self.engine = engine
        self.consumer = f"{socket.gethostname()}-{os.getpid()}"
        self.stopping = asyncio.Event()

    async def run(self) -> None:
        await self.bus.wait_until_ready()
        await self.bus.initialize_session(self.config.session_id)
        await self.bus.ensure_group(TTS_STREAM, TTS_GROUP)
        await self.engine.start()
        mode = await self.bus.get_mode(self.config.session_id)
        if mode in {"BOOTING", "ERROR"}:
            await self.bus.set_mode(self.config.session_id, "LISTENING", clear_turn=True)

        while not self.stopping.is_set():
            try:
                entries = await self.bus.claim_stale(
                    stream=TTS_STREAM,
                    group=TTS_GROUP,
                    consumer=self.consumer,
                    min_idle_ms=90_000,
                )
                if not entries:
                    entries = await self.bus.read_group(
                        stream=TTS_STREAM,
                        group=TTS_GROUP,
                        consumer=self.consumer,
                    )
                for entry_id, fields in entries:
                    await self._process(entry_id, fields.get("data", ""))
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("TTS consumer loop failed")
                await asyncio.sleep(1)

    async def close(self) -> None:
        self.stopping.set()
        await self.engine.stop()

    async def _process(self, entry_id: str, raw_data: str) -> None:
        try:
            message = parse_envelope(raw_data)
            if message.event_type not in {"tts.speak", "tts.turn_end"}:
                raise ProtocolError("TTS adapter received an unsupported event")
        except ProtocolError as exc:
            await self.bus.move_to_dlq(
                source_stream=TTS_STREAM,
                entry_id=entry_id,
                raw_data=raw_data,
                reason=str(exc),
            )
            await self.bus.ack(TTS_STREAM, TTS_GROUP, entry_id)
            return

        if await self.bus.is_processed(message.message_id):
            await self.bus.ack(TTS_STREAM, TTS_GROUP, entry_id)
            return

        failed_key = f"vf:turn:{message.turn_id}:tts_failed"
        if message.event_type == "tts.turn_end":
            await self._complete_turn(entry_id, message)
            return
        if message.expired or await self.bus.client.exists(failed_key):
            await self._finish_entry(entry_id, message.message_id)
            return

        await self.bus.set_mode(
            message.session_id,
            "SPEAKING",
            turn_id=message.turn_id,
            trace_id=message.trace_id,
        )
        error: Exception | None = None
        for attempt in range(3):
            try:
                result = await self.engine.speak(
                    message.message_id,
                    message.payload["text"],
                    message.payload.get("voice", {}),
                )
                await self.bus.emit_event(
                    "tts.playback_finished",
                    turn_id=message.turn_id,
                    trace_id=message.trace_id,
                    message_id=message.message_id,
                    duration_ms=result.get("duration_ms"),
                )
                error = None
                break
            except Exception as exc:
                error = exc
                LOGGER.exception(
                    "TTS playback attempt %d failed",
                    attempt + 1,
                    extra={"turn_id": message.turn_id, "trace_id": message.trace_id},
                )
                await self.engine.stop()
                if attempt < 2:
                    await asyncio.sleep(2**attempt)

        if error is not None:
            await self.bus.move_to_dlq(
                source_stream=TTS_STREAM,
                entry_id=entry_id,
                raw_data=raw_data,
                reason=f"TTS failed after 3 attempts: {error}",
            )
            await self.bus.client.set(failed_key, "1", ex=3_600)
        await self._finish_entry(entry_id, message.message_id)

    async def _complete_turn(self, entry_id: str, message) -> None:
        await self.bus.set_mode(
            message.session_id,
            "COOLDOWN",
            turn_id=message.turn_id,
            trace_id=message.trace_id,
        )
        await asyncio.sleep(0.3)
        await self.bus.set_mode(message.session_id, "LISTENING", clear_turn=True)
        await self._finish_entry(entry_id, message.message_id)
        await self.bus.emit_event(
            "turn.completed", turn_id=message.turn_id, trace_id=message.trace_id
        )

    async def _finish_entry(self, entry_id: str, message_id: str) -> None:
        await self.bus.mark_processed(message_id, DEDUPE_TTL_SECONDS)
        await self.bus.ack(TTS_STREAM, TTS_GROUP, entry_id)


async def async_main() -> None:
    configure_logging()
    config = BaseConfig.from_env()
    bus = RedisBus.from_url(config.redis_url)
    engine = TtsEngine(env_command("VF_TTS_ENGINE_COMMAND"))
    adapter = TtsAdapter(config, bus, engine)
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
