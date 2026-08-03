# Voice Flow Adapter 中文上手指南

本文档说明本次新增内容解决了什么问题、内部如何工作，以及如何从零完成编译、配置、启动、验证和故障排查。

所有命令默认在项目根目录执行：

```text
/home/linux/emb/Project/LLM-Voice-Flow
```

## 1. 最终达成的效果

改造前，ASR、云端 LLM 和 TTS 是三个互不相连的独立程序。改造后，一次完整交互为：

1. 用户对麦克风说话。
2. ASR 实时显示中间识别结果，只在检测到一句话结束时提交最终文本。
3. `asr_adapter` 将最终文本写入本机 Redis Stream。
4. `llm_adapter` 异步读取文本，通过 HTTP/SSE 调用云端 `llama-server`。
5. LLM 每生成一个完整句子，`llm_adapter` 就立即把这句话写入 TTS Stream，不必等待整篇回答结束。
6. `tts_adapter` 按顺序把句子交给常驻 TTS engine。
7. TTS 模型只在启动时加载一次，随后连续合成和播放多个句子。
8. 最后一段播放结束后，系统恢复麦克风监听，进入下一轮。

当前版本提供以下能力：

- 异步、非阻塞的 ASR -> LLM -> TTS 流程。
- ASR、LLM、TTS 之间通过版本化 JSON 协议解耦。
- Redis Consumer Group、显式 ACK、pending 消息接管和死信队列。
- 中文/英文流式断句，过滤 `reasoning_content` 和 `<think>...</think>`。
- 最近 6 轮对话记忆，并按 llama-server Token 接口裁剪上下文。
- ASR/LLM/TTS Adapter 独立重启和子进程自动拉起。
- TTS 播放期间以及 LLM 思考期间暂停识别，避免扬声器回声形成新请求。
- UUIDv7、`turn_id`、`trace_id` 和结构化日志，便于定位一整轮调用。

当前首版是单设备、单会话、半双工设计，不支持用户在播报途中语音打断。

## 2. 架构怎么理解

```mermaid
flowchart LR
    ASR["sherpa-onnx-microphone"]
    AA["asr_adapter"]
    R1["Redis: vf:asr:final"]
    LA["llm_adapter"]
    LLM["云端 llama-server"]
    R2["Redis: vf:tts:speak"]
    TA["tts_adapter"]
    TE["常驻 voice-flow-tts-engine"]
    SPK["扬声器"]

    ASR -- "final NDJSON" --> AA
    AA --> R1
    R1 --> LA
    LA -- "HTTPS/SSE" --> LLM
    LLM -- "增量回答" --> LA
    LA -- "完整句" --> R2
    R2 --> TA
    TA -- "NDJSON stdin" --> TE
    TE --> SPK
```

可以把 Adapter 理解为三种“协议翻译器”：

- `asr_adapter`：把 ASR 子进程协议翻译成 Redis 消息。
- `llm_adapter`：把 Redis 消息翻译成 llama-server HTTP/SSE 请求，再把 SSE 回答翻译成 TTS 消息。
- `tts_adapter`：把 Redis 消息翻译成常驻 TTS engine 命令。

ASR 和 TTS engine 不知道 Redis 的存在；llama-server 也不知道 ASR/TTS 的存在。以后替换任何一个模块，只需继续遵守对应边界协议。

## 3. 新增和修改了哪些内容

```text
Adapter/
├── asr_adapter/            # ASR 子进程管理和结果发布
├── llm_adapter/            # llama-server SSE 调用、历史、断句
├── tts_adapter/            # TTS Stream 消费和播放管理
│   └── native/
│       └── tts_engine.cc   # 常驻 C++ TTS engine
├── common/                 # 协议、Redis、ID、状态机、文本处理
├── config/                 # Redis、ACL、环境变量模板
├── systemd/                # 生产环境服务示例
└── tests/                  # 单元和子进程协议测试
```

另外修改了两个 sherpa-onnx 示例层文件：

- `sherpa-onnx-microphone.cc`：增加机器模式、final NDJSON 和 pause/resume 控制。
- `sherpa-onnx/csrc/CMakeLists.txt`：在 TTS + PortAudio 开启时编译 `voice-flow-tts-engine`。

没有修改 sherpa-onnx 的识别、合成模型核心实现，也没有修改 llama.cpp。

## 4. 一轮请求内部发生了什么

### 4.1 会话状态机

```text
BOOTING -> LISTENING -> THINKING -> SPEAKING -> COOLDOWN -> LISTENING
```

| 状态 | 含义 | ASR 行为 |
|---|---|---|
| `BOOTING` | Redis/TTS 尚未准备完成 | 暂停提交识别结果 |
| `LISTENING` | 等待用户说话 | 正常识别并允许提交一条 final |
| `THINKING` | 已向 LLM 提交当前轮次 | pause，丢弃新音频帧并重置流 |
| `SPEAKING` | TTS 正在播报 | 继续 pause |
| `COOLDOWN` | 播放结束后的 300 ms 防回声期 | 继续 pause |
| `ERROR` | 子进程或基础服务严重异常 | 不接受新轮次 |

状态保存在：

```text
vf:session:local-default:state
```

`asr_adapter` 只有在状态为 `LISTENING` 时，才能通过 Redis Lua 事务同时完成：

1. 状态切换为 `THINKING`。
2. 写入 `vf:asr:final`。

因此不会出现同一个单会话并行发出多轮请求的情况。

### 4.2 为什么新增 `tts.turn_end`

SSE 流式生成时，看到一句完整的话，并不知道它是不是最后一句。如果等待下一句才能确认，第一句播报会被无谓延迟。

实现中采用：

- `tts.speak`：只代表一个可以立即播放的完整句子。
- `tts.turn_end`：代表本轮不会再有后续句子。

因此可以立即播放第一句，又能准确知道什么时候从 `SPEAKING` 回到 `LISTENING`。

### 4.3 消息可靠性

Redis Streams 提供至少一次投递：

- LLM Adapter 处理成功后才 `XACK vf:asr:final`。
- TTS Adapter 收到 `playback_finished` 后才 `XACK vf:tts:speak`。
- LLM pending 超过 150 秒可被 `XAUTOCLAIM` 接管。
- TTS pending 超过 90 秒可被接管。
- 完成消息使用 `vf:dedupe:{message_id}` 防止再次处理。
- 无效消息和永久失败消息进入 `vf:dlq`。

如果进程恰好在扬声器已经播放、但 `playback_finished` 尚未记录时崩溃，恢复后可能重复播放该句的一部分。这是物理音频输出无法严格 exactly-once 的边界。

## 5. 环境要求

### 5.1 必需组件

- Linux 或 WSL2。
- Python 3.10 或更高版本。
- CMake、C/C++ 编译器。
- Redis Server 6.2 或更高版本，建议 Redis 7。
- 可以访问云端 llama-server 的网络。
- 可用的麦克风和音频输出设备。

Redis 6.2 是最低版本，因为恢复 pending 消息使用 `XAUTOCLAIM`。Ubuntu 22.04 默认仓库可能提供 Redis 6.0，使用前务必执行：

```bash
redis-server --version
```

### 5.2 安装 Python 基础环境

Ubuntu/WSL 缺少 venv 或 pip 时：

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip
```

创建项目独立虚拟环境：

```bash
python3 -m venv Adapter/.venv
Adapter/.venv/bin/pip install --upgrade pip
Adapter/.venv/bin/pip install -e './Adapter[test]'
```

验证：

```bash
Adapter/.venv/bin/python -c "import redis, httpx; print('Python dependencies OK')"
```

## 6. 编译 ASR 和常驻 TTS engine

### 6.1 编译 ASR 机器模式

已有 `build-mic-shared` 时直接执行：

```bash
cmake --build ASR_TTS/sherpa-onnx/build-mic-shared \
  --target sherpa-onnx-microphone \
  --parallel "$(nproc)"
```

验证新增参数：

```bash
ASR_TTS/sherpa-onnx/build-mic-shared/bin/sherpa-onnx-microphone \
  --help 2>&1 | grep -E 'machine-mode|result-language'
```

应看到：

```text
--machine-mode
--result-language
```

Adapter 会自动补充 `--machine-mode=true`，环境配置中无需重复填写。

### 6.2 编译常驻 TTS engine

TTS 构建必须同时打开 TTS、Binary 和 PortAudio：

```bash
cmake -S ASR_TTS/sherpa-onnx \
  -B ASR_TTS/sherpa-onnx/build-tts-native \
  -DCMAKE_BUILD_TYPE=Release \
  -DSHERPA_ONNX_ENABLE_TTS=ON \
  -DSHERPA_ONNX_ENABLE_BINARY=ON \
  -DSHERPA_ONNX_ENABLE_PORTAUDIO=ON \
  -DCMAKE_EXPORT_COMPILE_COMMANDS=ON

cmake --build ASR_TTS/sherpa-onnx/build-tts-native \
  --target voice-flow-tts-engine \
  --parallel "$(nproc)"
```

验证：

```bash
test -x ASR_TTS/sherpa-onnx/build-tts-native/bin/voice-flow-tts-engine
ASR_TTS/sherpa-onnx/build-tts-native/bin/voice-flow-tts-engine \
  --help 2>&1 | grep -E 'vits-model|output-dir|speed'
```

## 7. 启动 Redis

下面两种方式任选其一。

### 7.1 使用已有 Redis 6.2+

项目提供了仅监听本机、开启 AOF 的开发配置：

```bash
mkdir -p Adapter/.data/redis
redis-server Adapter/config/redis.conf
```

另开终端验证：

```bash
redis-cli PING
```

应返回：

```text
PONG
```

### 7.2 使用 Redis 7 Docker 容器

如果本机 Redis 版本过旧，可以使用：

```bash
mkdir -p Adapter/.data/redis

docker run -d \
  --name voice-flow-redis \
  --restart unless-stopped \
  -p 127.0.0.1:6379:6379 \
  -v "$PWD/Adapter/.data/redis:/data" \
  redis:7-alpine \
  redis-server --appendonly yes --appendfsync everysec
```

验证：

```bash
docker exec voice-flow-redis redis-cli PING
```

## 8. 配置 Adapter

复制模板。目标文件已经加入 `.gitignore`，不会被 Git 自动纳入：

```bash
cp Adapter/config/voice-flow.env.example Adapter/config/voice-flow.env
chmod 600 Adapter/config/voice-flow.env
```

编辑：

```bash
nano Adapter/config/voice-flow.env
```

### 8.1 Redis 配置

无密码、本机开发：

```bash
VF_REDIS_URL=redis://127.0.0.1:6379/0
```

启用 ACL 后：

```bash
VF_REDIS_URL=redis://voiceflow:你的密码@127.0.0.1:6379/0
```

生产环境可参考 `Adapter/config/users.acl.example`。复制后必须替换 `CHANGE_ME`，并在 `redis.conf` 中启用 `aclfile`。

### 8.2 ASR 命令

`VF_ASR_COMMAND` 是完整命令行字符串，但不要在里面写 `PULSE_SERVER=...` 这样的 shell 前缀，因为 Adapter 使用 `exec()` 直接启动程序，不经过 shell。

模板已经指向当前项目模型：

```text
ASR_TTS/models/sherpa-onnx-streaming-zipformer-small-bilingual-zh-en-2023-02-16
```

需要确认以下文件存在：

```bash
test -f ASR_TTS/models/sherpa-onnx-streaming-zipformer-small-bilingual-zh-en-2023-02-16/tokens.txt
test -f ASR_TTS/models/sherpa-onnx-streaming-zipformer-small-bilingual-zh-en-2023-02-16/encoder-epoch-99-avg-1.int8.onnx
test -f ASR_TTS/models/sherpa-onnx-streaming-zipformer-small-bilingual-zh-en-2023-02-16/decoder-epoch-99-avg-1.onnx
test -f ASR_TTS/models/sherpa-onnx-streaming-zipformer-small-bilingual-zh-en-2023-02-16/joiner-epoch-99-avg-1.int8.onnx
```

### 8.3 TTS engine 命令

模板使用当前中文 VITS 模型：

```text
ASR_TTS/models/vits-piper-zh_CN-chaowen-medium
```

关键参数：

- `--num-threads=1`：推理线程数。
- `--tts-silence-scale=0.8`：停顿缩放。
- 每条消息里的 `voice.speed` 默认是 `0.95`。
- 如需保存每句 WAV 排查问题，可在命令末尾增加 `--output-dir=某个已存在目录`。

### 8.4 云端 llama-server

推荐配置：

```bash
VF_LLM_BASE_URL=https://你的域名或服务器地址
VF_LLM_API_KEY=你的API密钥
VF_LLM_MODEL=服务端模型名称
VF_LLM_CONTEXT_SIZE=2048
VF_LLM_MAX_TOKENS=512
VF_LLM_TEMPERATURE=0.7
```

`VF_LLM_BASE_URL` 推荐填写服务根地址，不必附加 `/v1`。

如果 llama-server 没有启用 API Key：

```bash
VF_LLM_API_KEY=""
```

查询健康状态：

```bash
set -a
source Adapter/config/voice-flow.env
set +a

curl -fsS "$VF_LLM_BASE_URL/health"
```

正常返回：

```json
{"status":"ok"}
```

如果服务需要认证，可检查模型列表：

```bash
curl -fsS "$VF_LLM_BASE_URL/v1/models" \
  -H "Authorization: Bearer $VF_LLM_API_KEY"
```

### 8.5 WSL2 音频变量

模板默认：

```bash
PULSE_SERVER=unix:/mnt/wslg/PulseServer
PULSE_SOURCE=RDPSource
SHERPA_ONNX_MIC_DEVICE=0
```

先确认 WSLg Pulse socket 存在：

```bash
ls -l /mnt/wslg/PulseServer
```

如果麦克风编号不是 0，可先单独启动 ASR，观察 stderr 中打印的设备列表，再调整 `SHERPA_ONNX_MIC_DEVICE`。

## 9. 推荐启动顺序

至少准备四个终端，并且每个终端都从项目根目录启动。

### 终端 1：Redis

如果未使用 Docker/systemd：

```bash
mkdir -p Adapter/.data/redis
redis-server Adapter/config/redis.conf
```

### 终端 2：TTS Adapter

```bash
set -a
source Adapter/config/voice-flow.env
set +a
Adapter/.venv/bin/python -m tts_adapter
```

它会：

1. 连接 Redis。
2. 创建 `tts-adapter` Consumer Group。
3. 启动 `voice-flow-tts-engine`。
4. 加载中文 VITS 模型。
5. engine 返回 `ready` 后将会话从 `BOOTING` 切换到 `LISTENING`。

必须等 TTS 模型准备完成后再进行语音测试。

### 终端 3：LLM Adapter

```bash
set -a
source Adapter/config/voice-flow.env
set +a
Adapter/.venv/bin/python -m llm_adapter
```

它会创建 `llm-adapter` Consumer Group 并等待 ASR 消息。每次收到消息时先请求 `/health`；服务不可用时最多尝试两次，随后发送本地固定提示：

```text
网络或模型服务暂时不可用，请稍后再试。
```

### 终端 4：ASR Adapter

```bash
set -a
source Adapter/config/voice-flow.env
set +a
Adapter/.venv/bin/python -m asr_adapter
```

它会启动麦克风子进程。ASR 的中间结果仍在 stderr 日志中显示，只有 endpoint final 会以 NDJSON 进入 Adapter 和 Redis。

现在对麦克风说一句完整的话，停顿后应依次看到：

```text
asr.accepted
llm.completed
tts.playback_finished
turn.completed
```

日志是单行 JSON，使用同一个 `trace_id` 可以关联整轮处理。

## 10. 如何确认链路正在工作

### 10.1 查看当前会话状态

```bash
redis-cli HGETALL vf:session:local-default:state
```

空闲时应包含：

```text
mode
LISTENING
```

### 10.2 查看 Stream 长度和 Consumer Group

```bash
redis-cli XLEN vf:asr:final
redis-cli XLEN vf:tts:speak
redis-cli XINFO GROUPS vf:asr:final
redis-cli XINFO GROUPS vf:tts:speak
```

正常处理完成后，group 的 `pending` 应回到 0。

### 10.3 查看 pending

```bash
redis-cli XPENDING vf:asr:final llm-adapter
redis-cli XPENDING vf:tts:speak tts-adapter
```

短暂出现 pending 是正常的；如果长期不消失，查看对应 Adapter 日志。超时消息会自动由存活消费者接管。

### 10.4 查看事件和死信

```bash
redis-cli XREVRANGE vf:events + - COUNT 20
redis-cli XREVRANGE vf:dlq + - COUNT 20
```

`vf:dlq` 正常情况下应为空。

### 10.5 查看最近对话历史

```bash
redis-cli LRANGE vf:session:local-default:history 0 -1
```

最多保留 12 条消息，即 6 轮 user/assistant。

## 11. 配置项速查

| 环境变量 | 必需 | 默认值/说明 |
|---|---:|---|
| `VF_REDIS_URL` | 是 | `redis://127.0.0.1:6379/0` |
| `VF_SESSION_ID` | 否 | `local-default` |
| `VF_ASR_COMMAND` | 是 | ASR 完整启动命令 |
| `VF_TTS_ENGINE_COMMAND` | 是 | 常驻 TTS engine 完整命令 |
| `VF_LLM_BASE_URL` | 是 | llama-server 服务根地址 |
| `VF_LLM_API_KEY` | 否 | 无认证时设置为空字符串 |
| `VF_LLM_MODEL` | 是 | 请求体中的模型名称 |
| `VF_LLM_CONTEXT_SIZE` | 否 | 默认 `2048` |
| `VF_LLM_MAX_TOKENS` | 否 | 默认 `512` |
| `VF_LLM_TEMPERATURE` | 否 | 默认 `0.7` |
| `VF_SYSTEM_PROMPT` | 否 | 默认要求简洁、使用用户语言回答 |
| `PULSE_SERVER` | WSL 推荐 | WSLg Pulse socket |
| `PULSE_SOURCE` | WSL 推荐 | 麦克风 Pulse source |
| `SHERPA_ONNX_MIC_DEVICE` | 否 | 默认由 PortAudio 选择，模板为 0 |

## 12. Redis 中的数据怎么理解

### 12.1 ASR 消息

Stream：

```text
vf:asr:final
```

核心 payload：

```json
{
  "text": "今天天气怎么样",
  "segment_index": 12,
  "language": "zh-CN",
  "confidence": null
}
```

ASR 消息默认 30 秒过期。系统恢复后不会回答很久以前积压的语音。

### 12.2 TTS 句子消息

Stream：

```text
vf:tts:speak
```

核心 payload：

```json
{
  "reply_id": "...",
  "chunk_index": 0,
  "text": "今天天气晴朗。",
  "is_final": false,
  "voice": {
    "sid": 0,
    "speed": 0.95,
    "silence_scale": 0.8
  }
}
```

所有句子严格按 `chunk_index` 播放。本轮结束由单独的 `tts.turn_end` 表示，因此流式句子的 `is_final` 当前不作为状态切换依据。

完整语言无关协议在：

```text
Adapter/common/protocol.schema.json
```

## 13. 故障处理行为

### Redis 暂时不可用

- Adapter 不会在内存无限积压消息。
- ASR 无法原子提交时会 pause。
- 各 Adapter 采用退避方式重新连接。

### llama-server 不可用

- 连接超时 3 秒。
- 首 Token 最多等待 30 秒。
- Token 间隔最多 30 秒；业务总期限为 120 秒。
- 尚未输出 TTS 句子时最多执行两次请求尝试。
- 已经输出部分句子后发生断流，不重新生成整篇，避免前后内容冲突。
- 最终追加固定错误提示并结束当前轮。

### TTS engine 失败

- 同一句最多尝试 3 次。
- 每次失败会重启 engine，重新加载模型。
- 最终失败后进入 `vf:dlq`，本轮剩余句子被跳过。
- 收到 `tts.turn_end` 后仍会恢复 `LISTENING`。

### Adapter 被重启

- systemd 示例配置了 `Restart=always`。
- 未 ACK 的消息留在 pending 中。
- 存活消费者通过 `XAUTOCLAIM` 接管。
- 已成功处理的 `message_id` 由 dedupe key 阻止重复业务处理。

## 14. 常见问题排查

### `No module named redis` 或 `No module named httpx`

没有使用项目虚拟环境，或安装未完成：

```bash
Adapter/.venv/bin/pip install -e './Adapter[test]'
Adapter/.venv/bin/python -c "import redis, httpx"
```

### Redis 报 `unknown command XAUTOCLAIM`

Redis Server 低于 6.2。升级到 Redis 7，不是升级 Python `redis` 包。

### TTS 报 `No default output device found`

检查：

```bash
ls -l /mnt/wslg/PulseServer
echo "$PULSE_SERVER"
```

在 WSL 中优先从登录用户的交互式终端启动。系统级 systemd 服务可能拿不到 WSLg 用户音频会话；WSL 场景可使用手动启动或改成 `systemd --user` 服务。

### PulseAudio `Connection refused` 或 ALSA 找不到设备

- 确认 Windows/WSLg 音频工作正常。
- 确认不是在隔离容器或无音频权限的沙箱中运行。
- 确认 `PULSE_SERVER=unix:/mnt/wslg/PulseServer` 已在启动 Adapter 前导出。
- 先用原有 ASR/TTS 示例验证设备，再启动全链路。

### ASR 有中间文字，但 Redis 中没有消息

这是预期行为之一：只有 sherpa endpoint 成立后才输出 `asr.final`。请完整说完一句并停顿。

同时检查当前状态：

```bash
redis-cli HGET vf:session:local-default:state mode
```

只有 `LISTENING` 接受新 final。

### 状态长期卡在 `THINKING` 或 `SPEAKING`

先检查：

```bash
redis-cli XPENDING vf:asr:final llm-adapter
redis-cli XPENDING vf:tts:speak tts-adapter
redis-cli XREVRANGE vf:events + - COUNT 20
redis-cli XREVRANGE vf:dlq + - COUNT 20
```

开发环境确认没有正在生成或播放后，可以手工恢复：

```bash
redis-cli HSET vf:session:local-default:state mode LISTENING
redis-cli HDEL vf:session:local-default:state active_turn_id trace_id
```

不要在 TTS 仍在播放时执行手工恢复，否则会同时开放麦克风。

### LLM 的思考过程被朗读

当前实现会忽略 SSE 中的 `reasoning_content`，并用跨 chunk 状态机移除 `<think>...</think>`。如果服务使用另一种推理字段或标记，需要在 `llm_adapter/client.py` 的 SSE 解析层增加对应规则。

### 回答被切得过短或过长

当前断句规则：

- 遇到 `。！？!?；;` 或换行，并且缓冲区至少 8 个字符时输出。
- 超过 80 个字符时，优先在逗号、顿号或冒号处切分。
- 小数点前后都是数字时不会把小数拆开。

规则位于 `Adapter/common/text.py` 的 `SentenceSplitter`。

## 15. 测试与验证

运行全部不依赖 Redis/音频设备的测试：

```bash
cd Adapter
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
cd ..
```

当前测试覆盖：

- UUIDv7 版本和 variant。
- 消息信封序列化、解析和字段校验。
- 确定性 TTS chunk ID。
- 中文/英文断句、小数和长度上限。
- 跨 SSE chunk 的 `<think>` 过滤。
- TTS engine NDJSON 子进程协议。

重新验证两个原生目标：

```bash
cmake --build ASR_TTS/sherpa-onnx/build-mic-shared \
  --target sherpa-onnx-microphone --parallel 2

cmake --build ASR_TTS/sherpa-onnx/build-tts-native \
  --target voice-flow-tts-engine --parallel 2
```

## 16. systemd 生产部署

示例文件位于：

```text
Adapter/systemd/
```

默认假设：

- 项目路径：`/opt/llm-voice-flow`
- 服务用户：`voiceflow`
- 私密配置：`/etc/voice-flow/voice-flow.env`

部署前必须按实际环境修改这三个值，然后：

```bash
sudo cp Adapter/systemd/voice-flow-*.service /etc/systemd/system/
sudo cp Adapter/systemd/voice-flow.target /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now voice-flow.target
```

查看状态和日志：

```bash
systemctl status voice-flow.target
journalctl -u voice-flow-tts.service -f
journalctl -u voice-flow-llm.service -f
journalctl -u voice-flow-asr.service -f
```

停止：

```bash
sudo systemctl stop voice-flow.target
```

WSL2 音频通常与登录用户会话绑定，不建议直接照搬系统级 service；优先手动运行，或把示例改为用户级 service。

## 17. 安全和运维建议

- Redis 只监听 `127.0.0.1` 或 Unix Socket，不开放到局域网/公网。
- 生产环境启用 Redis ACL，配置文件权限设置为 `600`。
- llama-server 使用 HTTPS、VPN 或可信内网，不直接裸露推理端口。
- API Key 只放在 `Adapter/config/voice-flow.env` 或 systemd credential 中。
- 不要把真实 Key 写进 Redis 消息、命令行参数或 Git。
- 定期检查 `vf:dlq`、Consumer Group pending 数量和 Stream 长度。
- Redis AOF 使用 `appendfsync everysec`，接受故障时最多约 1 秒的数据窗口。

## 18. 当前边界和后续扩展

当前没有实现：

- 用户在 TTS 播报中的语音打断。
- 回声消除和全双工识别。
- 多设备、多租户调度。
- Redis 高可用集群。
- 严格 exactly-once 的物理音频播放。

后续增加语音打断时，可以复用 TTS engine 已预留的 `stop` 命令，并引入新的 turn epoch/cancel 消息；增加多设备时，应把固定的 `local-default` 替换为设备级 `session_id`，再评估迁移到 NATS JetStream 或 Redis 高可用部署。

