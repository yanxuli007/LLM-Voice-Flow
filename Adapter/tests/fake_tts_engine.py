import json
import sys


print(json.dumps({"event": "ready", "sample_rate": 22050}), flush=True)
for line in sys.stdin:
    command = json.loads(line)
    if command.get("cmd") == "shutdown":
        break
    if command.get("cmd") == "speak":
        message_id = command["message_id"]
        print(
            json.dumps({"event": "playback_started", "message_id": message_id}),
            flush=True,
        )
        print(
            json.dumps(
                {
                    "event": "playback_finished",
                    "message_id": message_id,
                    "duration_ms": 12,
                }
            ),
            flush=True,
        )

