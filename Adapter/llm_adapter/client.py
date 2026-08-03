from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator

from common.config import LlmConfig
from common.text import ReasoningFilter


class LlamaServerClient:
    def __init__(self, config: LlmConfig) -> None:
        try:
            import httpx
        except ImportError as exc:
            raise RuntimeError(
                "httpx is required; install Adapter with `pip install -e Adapter`"
            ) from exc
        headers = {"Content-Type": "application/json"}
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"
        self.config = config
        self._httpx = httpx
        self.client = httpx.AsyncClient(
            base_url=config.base_url,
            headers=headers,
            timeout=httpx.Timeout(connect=3, read=30, write=10, pool=3),
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def healthy(self) -> bool:
        try:
            response = await self.client.get("/health")
            return response.status_code == 200
        except self._httpx.HTTPError:
            return False

    async def fit_messages(
        self, messages: list[dict[str, str]]
    ) -> list[dict[str, str]]:
        fitted = list(messages)
        budget = max(256, self.config.context_size - self.config.max_tokens - 128)
        while len(fitted) > 2:
            try:
                response = await self.client.post(
                    "/v1/chat/completions/input_tokens",
                    json={"model": self.config.model, "messages": fitted},
                )
                response.raise_for_status()
                if int(response.json()["input_tokens"]) <= budget:
                    return fitted
                del fitted[1:3]
            except Exception:
                return self._fit_by_characters(fitted)
        return fitted

    @staticmethod
    def _fit_by_characters(messages: list[dict[str, str]]) -> list[dict[str, str]]:
        fitted = list(messages[-13:])
        if (
            messages
            and messages[0].get("role") == "system"
            and (not fitted or fitted[0].get("role") != "system")
        ):
            fitted = [messages[0], *fitted]
        while len(fitted) > 2 and sum(len(item["content"]) for item in fitted) > 3000:
            del fitted[1:3]
        return fitted

    async def stream_text(
        self, messages: list[dict[str, str]]
    ) -> AsyncIterator[str]:
        payload = {
            "model": self.config.model,
            "messages": messages,
            "stream": True,
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
        }
        deadline = time.monotonic() + 120
        reasoning_filter = ReasoningFilter()
        async with self.client.stream(
            "POST", "/v1/chat/completions", json=payload
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if time.monotonic() > deadline:
                    raise TimeoutError("LLM request exceeded 120 seconds")
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    event = json.loads(data)
                    delta = event["choices"][0].get("delta", {})
                    content = delta.get("content") or ""
                except (KeyError, IndexError, TypeError, json.JSONDecodeError):
                    continue
                cleaned = reasoning_filter.feed(content)
                if cleaned:
                    yield cleaned
        tail = reasoning_filter.feed("", final=True)
        if tail:
            yield tail
