from __future__ import annotations

import os
import shlex
from dataclasses import dataclass

from .constants import SESSION_ID


def env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def env_float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def env_command(name: str) -> list[str]:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} must contain a command line")
    return shlex.split(value)


@dataclass(frozen=True)
class BaseConfig:
    redis_url: str
    session_id: str

    @classmethod
    def from_env(cls) -> "BaseConfig":
        return cls(
            redis_url=os.getenv("VF_REDIS_URL", "redis://127.0.0.1:6379/0"),
            session_id=os.getenv("VF_SESSION_ID", SESSION_ID),
        )


@dataclass(frozen=True)
class LlmConfig(BaseConfig):
    base_url: str
    api_key: str
    model: str
    system_prompt: str
    max_tokens: int
    context_size: int
    temperature: float

    @classmethod
    def from_env(cls) -> "LlmConfig":
        base = BaseConfig.from_env()
        return cls(
            **base.__dict__,
            base_url=os.getenv("VF_LLM_BASE_URL", "http://127.0.0.1:8080").rstrip("/"),
            api_key=os.getenv("VF_LLM_API_KEY", ""),
            model=os.getenv("VF_LLM_MODEL", "local-model"),
            system_prompt=os.getenv(
                "VF_SYSTEM_PROMPT",
                "You are a concise, helpful voice assistant. Reply in the user's language.",
            ),
            max_tokens=env_int("VF_LLM_MAX_TOKENS", 512),
            context_size=env_int("VF_LLM_CONTEXT_SIZE", 2048),
            temperature=env_float("VF_LLM_TEMPERATURE", 0.7),
        )
