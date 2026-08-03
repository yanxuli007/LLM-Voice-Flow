SCHEMA_VERSION = "1.0"
SESSION_ID = "local-default"

ASR_STREAM = "vf:asr:final"
TTS_STREAM = "vf:tts:speak"
EVENT_STREAM = "vf:events"
DLQ_STREAM = "vf:dlq"

LLM_GROUP = "llm-adapter"
TTS_GROUP = "tts-adapter"

MAX_STREAM_LENGTH = 10_000
ASR_TTL_SECONDS = 30
TTS_TTL_SECONDS = 60
DEDUPE_TTL_SECONDS = 86_400

VALID_MODES = {
    "BOOTING",
    "LISTENING",
    "THINKING",
    "SPEAKING",
    "COOLDOWN",
    "ERROR",
}


def session_state_key(session_id: str) -> str:
    return f"vf:session:{session_id}:state"


def session_history_key(session_id: str) -> str:
    return f"vf:session:{session_id}:history"


def turn_progress_key(turn_id: str) -> str:
    return f"vf:turn:{turn_id}:progress"


def dedupe_key(message_id: str) -> str:
    return f"vf:dedupe:{message_id}"

