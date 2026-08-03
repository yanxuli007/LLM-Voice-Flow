from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from .constants import SCHEMA_VERSION
from .ids import uuid7


class ProtocolError(ValueError):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def parse_time(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ProtocolError("invalid timestamp") from exc


@dataclass(frozen=True)
class Envelope:
    schema_version: str
    message_id: str
    event_type: str
    session_id: str
    turn_id: str
    trace_id: str
    producer: str
    created_at: str
    expires_at: str
    payload: dict[str, Any]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"))

    @property
    def expired(self) -> bool:
        return parse_time(self.expires_at) <= utc_now()


def new_envelope(
    *,
    event_type: str,
    session_id: str,
    turn_id: str,
    trace_id: str,
    producer: str,
    payload: dict[str, Any],
    ttl_seconds: int,
    message_id: str | None = None,
) -> Envelope:
    now = utc_now()
    return Envelope(
        schema_version=SCHEMA_VERSION,
        message_id=message_id or uuid7(),
        event_type=event_type,
        session_id=session_id,
        turn_id=turn_id,
        trace_id=trace_id,
        producer=producer,
        created_at=format_time(now),
        expires_at=format_time(now + timedelta(seconds=ttl_seconds)),
        payload=payload,
    )


def parse_envelope(raw: str | bytes | Mapping[str, Any]) -> Envelope:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ProtocolError("message is not valid JSON") from exc
    else:
        value = dict(raw)

    required = {
        "schema_version",
        "message_id",
        "event_type",
        "session_id",
        "turn_id",
        "trace_id",
        "producer",
        "created_at",
        "expires_at",
        "payload",
    }
    missing = required.difference(value)
    if missing:
        raise ProtocolError(f"missing fields: {', '.join(sorted(missing))}")
    if str(value["schema_version"]).split(".", 1)[0] != "1":
        raise ProtocolError("unsupported schema major version")
    if not isinstance(value["payload"], dict):
        raise ProtocolError("payload must be an object")
    parse_time(value["created_at"])
    parse_time(value["expires_at"])
    envelope = Envelope(**{name: value[name] for name in required})
    _validate_event(envelope)
    return envelope


def _validate_event(message: Envelope) -> None:
    payload = message.payload
    if message.event_type == "asr.final":
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ProtocolError("asr.final payload.text must be non-empty")
        if len(text) > 4_000:
            raise ProtocolError("asr.final payload.text is too long")
    elif message.event_type == "tts.speak":
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ProtocolError("tts.speak payload.text must be non-empty")
        if not isinstance(payload.get("chunk_index"), int):
            raise ProtocolError("tts.speak payload.chunk_index must be an integer")
        if len(text) > 1_000:
            raise ProtocolError("tts.speak payload.text is too long")
    elif message.event_type == "tts.turn_end":
        if not isinstance(payload.get("final_chunk_index"), int):
            raise ProtocolError("tts.turn_end final_chunk_index must be an integer")
    else:
        raise ProtocolError(f"unsupported event_type: {message.event_type}")

