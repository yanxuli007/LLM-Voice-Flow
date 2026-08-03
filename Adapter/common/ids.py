import os
import time
import uuid


def uuid7() -> str:
    """Return a UUIDv7-compatible identifier on Python 3.10."""
    timestamp_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    random_bytes = bytearray(os.urandom(10))
    value = timestamp_ms << 80
    value |= 0x7 << 76
    value |= (int.from_bytes(random_bytes, "big") & ((1 << 76) - 1))
    value &= ~(0b11 << 62)
    value |= 0b10 << 62
    return str(uuid.UUID(int=value))


def chunk_message_id(reply_id: str, chunk_index: int) -> str:
    return str(uuid.uuid5(uuid.UUID(reply_id), f"chunk:{chunk_index}"))


def turn_end_message_id(reply_id: str) -> str:
    return str(uuid.uuid5(uuid.UUID(reply_id), "turn-end"))

