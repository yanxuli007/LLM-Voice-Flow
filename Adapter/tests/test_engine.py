import pathlib
import sys
import unittest

from tts_adapter.engine import TtsEngine


class EngineProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_persistent_engine_round_trip(self):
        child = pathlib.Path(__file__).with_name("fake_tts_engine.py")
        engine = TtsEngine([sys.executable, str(child)])
        try:
            await engine.start()
            result = await engine.speak(
                "message-1", "测试文本", {"sid": 0, "speed": 0.95}
            )
            self.assertEqual(result["message_id"], "message-1")
            self.assertEqual(result["duration_ms"], 12)
        finally:
            await engine.stop()


if __name__ == "__main__":
    unittest.main()
