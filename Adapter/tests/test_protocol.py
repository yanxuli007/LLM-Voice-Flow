import json
import unittest
import uuid

from common.ids import chunk_message_id, uuid7
from common.protocol import ProtocolError, new_envelope, parse_envelope


class ProtocolTests(unittest.TestCase):
    def test_uuid7_has_expected_version_and_variant(self):
        value = uuid.UUID(uuid7())
        self.assertEqual(value.version, 7)
        self.assertEqual(value.variant, uuid.RFC_4122)

    def test_asr_round_trip(self):
        message = new_envelope(
            event_type="asr.final",
            session_id="local-default",
            turn_id=uuid7(),
            trace_id=uuid7(),
            producer="test",
            ttl_seconds=30,
            payload={"text": "你好", "segment_index": 1},
        )
        parsed = parse_envelope(message.to_json())
        self.assertEqual(parsed.payload["text"], "你好")
        self.assertFalse(parsed.expired)

    def test_empty_speech_is_rejected(self):
        message = new_envelope(
            event_type="tts.speak",
            session_id="local-default",
            turn_id=uuid7(),
            trace_id=uuid7(),
            producer="test",
            ttl_seconds=60,
            payload={"text": "", "chunk_index": 0},
        )
        with self.assertRaises(ProtocolError):
            parse_envelope(message.to_json())

    def test_chunk_id_is_deterministic(self):
        reply_id = uuid7()
        self.assertEqual(chunk_message_id(reply_id, 3), chunk_message_id(reply_id, 3))
        self.assertNotEqual(chunk_message_id(reply_id, 3), chunk_message_id(reply_id, 4))


if __name__ == "__main__":
    unittest.main()

