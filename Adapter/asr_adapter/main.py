from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import signal
from asyncio.subprocess import Process

from common.config import BaseConfig, env_command
from common.constants import ASR_STREAM, ASR_TTL_SECONDS
from common.ids import uuid7
from common.logging import configure_logging
from common.protocol import new_envelope
from common.redis_bus import RedisBus

LOGGER = logging.getLogger("asr_adapter")


class AsrAdapter:
    def __init__(self, config: BaseConfig, command: list[str], bus: RedisBus) -> None:
        self.config = config
        self.command = command
        self.bus = bus
        self.process: Process | None = None
        self._last_control: str | None = None
        self._stopping = asyncio.Event()

    async def run(self) -> None:
        await self.bus.wait_until_ready()
        await self.bus.initialize_session(self.config.session_id)

        delay = 1.0
        while not self._stopping.is_set():
            try:
                await self._run_child()
                delay = 1.0
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("ASR child supervision failed")
                await self.bus.set_mode(self.config.session_id, "ERROR")
            if self._stopping.is_set():
                break
            sleep_for = min(delay + random.uniform(0, delay * 0.2), 30.0)
            await asyncio.sleep(sleep_for)
            delay = min(delay * 2, 30.0)

    async def stop(self) -> None:
        self._stopping.set()
        if self.process and self.process.returncode is None:
            await self._send_control("shutdown")
            try:
                await asyncio.wait_for(self.process.wait(), timeout=3)
            except asyncio.TimeoutError:
                self.process.terminate()
                try:
                    await asyncio.wait_for(self.process.wait(), timeout=2)
                except asyncio.TimeoutError:
                    self.process.kill()
                    await self.process.wait()

    async def _run_child(self) -> None:
        command = list(self.command)
        if not any(arg.startswith("--machine-mode") for arg in command):
            command.append("--machine-mode=true")
        LOGGER.info("starting ASR child")
        self.process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._last_control = None
        tasks = [
            asyncio.create_task(self._read_stdout()),
            asyncio.create_task(self._read_stderr()),
            asyncio.create_task(self._watch_state()),
        ]
        return_code = await self.process.wait()
        for task in tasks:
            task.cancel()
        # 直接复用并监听”这些已经存在于 tasks 列表中的 Task 对象
        await asyncio.gather(*tasks, return_exceptions=True)
        self.process = None
        if not self._stopping.is_set():
            raise RuntimeError(f"ASR child exited with status {return_code}")

    async def _read_stdout(self) -> None:
        assert self.process and self.process.stdout
        async for raw_line in self.process.stdout:
            try:
                child_event = json.loads(raw_line)
                if (
                    child_event.get("schema_version") != "1.0"
                    or child_event.get("event") != "asr.final"
                ):
                    raise ValueError("unexpected child event")
                text = child_event.get("text", "").strip()
                if not text:
                    continue
                if len(text) > 4_000:
                    raise ValueError("ASR child text is too long")
                turn_id = uuid7()
                trace_id = uuid7()
                message = new_envelope(
                    event_type="asr.final",
                    session_id=self.config.session_id,
                    turn_id=turn_id,
                    trace_id=trace_id,
                    producer="asr_adapter",
                    ttl_seconds=ASR_TTL_SECONDS,
                    payload={
                        "text": text,
                        "segment_index": int(child_event.get("segment_index", -1)),
                        "language": child_event.get("language", "und"),
                        "confidence": child_event.get("confidence"),
                    },
                )
                # 发送包装好的数据给redis bus，等待redis bus返回是否接受
                if await self.bus.accept_asr(ASR_STREAM, message):
                    await self._send_control("pause")
                    await self.bus.emit_event(
                        "asr.accepted", turn_id=turn_id, trace_id=trace_id
                    )
                    LOGGER.info(
                        "accepted final transcript",
                        extra={"turn_id": turn_id, "trace_id": trace_id},
                    )
                else:
                    LOGGER.info("ignored transcript while session is busy")
            except (json.JSONDecodeError, ValueError, TypeError):
                LOGGER.warning("invalid ASR child output", extra={"line": raw_line[:500]})
            except Exception:
                LOGGER.exception("failed to publish ASR result")
                await self._send_control("pause")

    async def _read_stderr(self) -> None:
        assert self.process and self.process.stderr
        async for raw_line in self.process.stderr:
            LOGGER.info("ASR child: %s", raw_line.decode(errors="replace").rstrip())

    async def _watch_state(self) -> None:
        while True:
            try:
                mode = await self.bus.get_mode(self.config.session_id)
                await self._send_control("resume" if mode == "LISTENING" else "pause")
                await asyncio.sleep(0.1)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("state poll failed; pausing recognition")
                await self._send_control("pause")
                await asyncio.sleep(1)

    async def _send_control(self, command: str) -> None:
        if command == self._last_control:
            return
        if not self.process or not self.process.stdin or self.process.returncode is not None:
            return
        self.process.stdin.write((command + "\n").encode())
        await self.process.stdin.drain()
        self._last_control = command


async def async_main() -> None:
    configure_logging()
    config = BaseConfig.from_env()
    bus = RedisBus.from_url(config.redis_url)
    adapter = AsrAdapter(config, env_command("VF_ASR_COMMAND"), bus)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: asyncio.create_task(adapter.stop()))
        # 错误写法：
        # signal.signal(
        #   signal.SIGINT,
        #   adapter.stop
        #   )
    try:
        await adapter.run()
    finally:
        with contextlib.suppress(Exception):
            await adapter.stop()
        await bus.close()


def main() -> None:
    # 跑一个异步的主函数，run函数直接添加了第一个task:async_main
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
