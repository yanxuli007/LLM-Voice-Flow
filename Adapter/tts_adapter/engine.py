from __future__ import annotations

import asyncio
import json
import logging
from asyncio.subprocess import Process

LOGGER = logging.getLogger("tts_adapter.engine")


class EngineError(RuntimeError):
    pass


class TtsEngine:
    def __init__(self, command: list[str]) -> None:
        self.command = command
        self.process: Process | None = None
        self.stderr_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await self.stop()
        LOGGER.info("starting persistent TTS engine")
        self.process = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.stderr_task = asyncio.create_task(self._read_stderr())
        event = await self._read_event(timeout=120)
        if event.get("event") != "ready":
            raise EngineError(f"TTS engine did not become ready: {event}")

    async def stop(self) -> None:
        if self.process and self.process.returncode is None:
            try:
                await self._write({"cmd": "shutdown"})
                await asyncio.wait_for(self.process.wait(), timeout=3)
            except Exception:
                self.process.terminate()
                try:
                    await asyncio.wait_for(self.process.wait(), timeout=2)
                except asyncio.TimeoutError:
                    self.process.kill()
                    await self.process.wait()
        if self.stderr_task:
            self.stderr_task.cancel()
            await asyncio.gather(self.stderr_task, return_exceptions=True)
        self.process = None
        self.stderr_task = None

    async def speak(self, message_id: str, text: str, voice: dict) -> dict:
        if not self.process or self.process.returncode is not None:
            await self.start()
        await self._write(
            {"cmd": "speak", "message_id": message_id, "text": text, "voice": voice}
        )
        while True:
            event = await self._read_event(timeout=90)
            if event.get("message_id") != message_id:
                LOGGER.warning("ignoring unrelated engine event: %s", event)
                continue
            if event.get("event") == "playback_finished":
                return event
            if event.get("event") == "error":
                raise EngineError(str(event.get("message", "TTS engine error")))

    async def _write(self, value: dict) -> None:
        if not self.process or not self.process.stdin:
            raise EngineError("TTS engine is not running")
        self.process.stdin.write(
            (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        )
        await self.process.stdin.drain()

    async def _read_event(self, timeout: float) -> dict:
        if not self.process or not self.process.stdout:
            raise EngineError("TTS engine is not running")
        line = await asyncio.wait_for(self.process.stdout.readline(), timeout=timeout)
        if not line:
            status = self.process.returncode
            raise EngineError(f"TTS engine closed stdout (status={status})")
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EngineError("TTS engine emitted invalid JSON") from exc
        if not isinstance(value, dict):
            raise EngineError("TTS engine event must be an object")
        return value

    async def _read_stderr(self) -> None:
        assert self.process and self.process.stderr
        async for line in self.process.stderr:
            LOGGER.info("TTS engine: %s", line.decode(errors="replace").rstrip())
