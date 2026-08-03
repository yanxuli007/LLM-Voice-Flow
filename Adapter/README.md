# Voice Flow Adapter

[中文上手指南](README.zh-CN.md)

This module connects the microphone ASR process, a remote `llama-server`, and
the persistent sherpa-onnx TTS engine through local Redis Streams.

Redis Server 6.2 or newer is required because pending-message recovery uses
`XAUTOCLAIM`.

## Components

- `asr_adapter`: supervises `sherpa-onnx-microphone`, accepts final NDJSON
  results, publishes `vf:asr:final`, and pauses recognition outside LISTENING.
- `llm_adapter`: consumes ASR turns, streams `/v1/chat/completions`, removes
  reasoning, splits complete sentences, and publishes `vf:tts:speak`.
- `tts_adapter`: consumes speech commands in order and acknowledges each one
  only after the native engine reports `playback_finished`.
- `common`: versioned protocol, Redis state machine, history, dedupe, sentence
  splitting, dead-letter, and structured logging helpers.

The language-neutral envelope contract is available at
`common/protocol.schema.json`.

`tts.turn_end` is an explicit control event on the TTS Stream. It lets the LLM
adapter publish the first complete sentence immediately; without an end marker
the producer would need to delay a sentence until it knew whether another one
was coming.

## Build

The existing ASR target now supports `--machine-mode=true`. Rebuild it with:

```bash
cmake --build ASR_TTS/sherpa-onnx/build-mic-shared \
  --target sherpa-onnx-microphone --parallel "$(nproc)"
```

The persistent engine is compiled as part of sherpa-onnx. PortAudio must be
enabled in the TTS build:

```bash
cmake -S ASR_TTS/sherpa-onnx \
  -B ASR_TTS/sherpa-onnx/build-tts-native \
  -DSHERPA_ONNX_ENABLE_PORTAUDIO=ON \
  -DSHERPA_ONNX_ENABLE_TTS=ON \
  -DSHERPA_ONNX_ENABLE_BINARY=ON

cmake --build ASR_TTS/sherpa-onnx/build-tts-native \
  --target voice-flow-tts-engine --parallel "$(nproc)"
```

Install the Python package in a virtual environment:

```bash
python3 -m venv Adapter/.venv
Adapter/.venv/bin/pip install -e './Adapter[test]'
```

## Configure and run

Copy `config/voice-flow.env.example` to a private file, replace the LLM URL,
API key, model name, and ASR model paths, then export it. Never commit the real
API key.

For local development:

```bash
mkdir -p Adapter/.data/redis
redis-server Adapter/config/redis.conf
```

In three other terminals, from the project root:

```bash
set -a
source Adapter/config/voice-flow.env
set +a
Adapter/.venv/bin/python -m tts_adapter
```

```bash
set -a
source Adapter/config/voice-flow.env
set +a
Adapter/.venv/bin/python -m llm_adapter
```

```bash
set -a
source Adapter/config/voice-flow.env
set +a
Adapter/.venv/bin/python -m asr_adapter
```

Start TTS first so its model is warm before ASR enters LISTENING. Each adapter
reconnects to Redis and restarts its managed child process independently.

Example systemd units are provided in `systemd/`. They assume the project is
installed at `/opt/llm-voice-flow`, runs as user `voiceflow`, and reads secrets
from `/etc/voice-flow/voice-flow.env`; adjust those three deployment values
before copying the units to `/etc/systemd/system`.

For production, bind Redis to loopback or a Unix socket, copy
`users.acl.example` to a private ACL file, replace its password, enable
`aclfile` in `redis.conf`, and put the authenticated URL in the environment.

## Runtime protocol

Redis Stream entries contain one field named `data`; its value is a JSON
envelope with `schema_version=1.0`, UUIDv7 identifiers, timestamps, TTL,
session/turn/trace identifiers, producer, event type, and payload.

The session state is:

```text
BOOTING -> LISTENING -> THINKING -> SPEAKING -> COOLDOWN -> LISTENING
```

Redis delivery is at least once. Application dedupe prevents completed
messages from being replayed. A crash between physical audio output and the
completion marker can still repeat part of a sentence; exact-once speaker
output is not physically enforceable.

## Tests

```bash
cd Adapter
python3 -m unittest discover -s tests -v
```
