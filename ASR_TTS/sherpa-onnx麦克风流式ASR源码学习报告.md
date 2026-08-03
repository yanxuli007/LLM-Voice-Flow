# sherpa-onnx 麦克风流式 ASR 源码学习报告

> 学习入口：`sherpa-onnx/sherpa-onnx/csrc/sherpa-onnx-microphone.cc`  
> 当前模型：`models/sherpa-onnx-streaming-zipformer-small-bilingual-zh-en-2023-02-16/`  
> 学习方法：沿一条真实调用链“从点到面”，不通读整个仓库。

---

## 0. 先给结论

`sherpa-onnx-microphone.cc` 不是语音识别算法本身，而是一个**应用层装配 Demo**。它负责：

1. 解析模型和运行参数；
2. 创建 `OnlineRecognizer` 与一条有状态的 `OnlineStream`；
3. 用 PortAudio 打开麦克风，把浮点 PCM 送入 stream；
4. 主线程不断判断特征是否够一个 chunk，执行解码、显示部分结果，并在一句话结束时 `Reset()`。

整个系统的分工是：

- Demo：生命周期和调度；
- `OnlineStream`：一路语音的特征、进度、模型 cache 和 token 历史；
- `OnlineRecognizer`：模型、词表、解码策略和 endpoint 规则；
- ONNX Runtime：真正执行 encoder、decoder、joiner 神经网络；
- PortAudio/ALSA：采集 PCM，不理解语音内容。

---

# 第一阶段：建立整体认知

## 1. Demo 在整体架构中的位置

| 层次 | 职责 | 源码 | 边界 |
|---|---|---|---|
| 应用 Demo | 参数、麦克风、循环、显示 | `sherpa-onnx-microphone.cc` | 示例程序 |
| 音频适配 | 初始化和打开设备、注册回调 | `microphone.{h,cc}` | sherpa-onnx 薄封装 |
| 在线 API | 创建 stream、ready、decode、result、reset | `online-recognizer.*`、`online-stream.*` | sherpa-onnx 核心 |
| 特征和编排 | Fbank、chunk、状态、解码搜索 | `features.cc`、`online-recognizer-transducer-impl.h` | sherpa-onnx 核心 |
| ONNX 适配 | Session、Tensor、三个模型调用 | `online-zipformer-transducer-model.*`、`session.cc` | sherpa-onnx 核心 |
| 第三方 | 音频、Fbank、推理 | PortAudio/ALSA、kaldi-native-fbank、ONNX Runtime | 第三方依赖 |

最小阅读顺序：

```text
sherpa-onnx-microphone.cc
  → microphone.{h,cc}
  → online-recognizer.{h,cc}
  → online-recognizer-impl.cc
  → online-recognizer-transducer-impl.h
  → online-stream.{h,cc}
  → features.{h,cc}
  → online-transducer-model.{h,cc}
  → online-zipformer-transducer-model.{h,cc}
  → online-transducer-greedy-search-decoder.cc
  → endpoint.{h,cc}
```

## 2. 完整调用链

```mermaid
flowchart TD
  A["麦克风声波"] --> B["声卡 / Linux 音频系统"]
  B --> C["PortAudio（Linux 上通常使用 ALSA host API）"]
  C --> D["RecordCallback：float32 单声道 PCM"]
  D --> E["OnlineStream::AcceptWaveform"]
  E --> F["FeatureExtractor"]
  F --> G["必要时重采样"]
  G --> H["OnlineFbank：25 ms 窗、10 ms 帧移、默认 80 维"]
  H --> I["OnlineRecognizer::IsReady"]
  I -->|"够一个模型 chunk"| J["DecodeStream / DecodeStreams"]
  J --> K["Zipformer Encoder + 上一 chunk 的 states"]
  K --> L["声学表示 + next states"]
  L --> M["Transducer Decoder：历史 token 上下文"]
  L --> N["Joiner"]
  M --> N
  N --> O["vocab logits"]
  O --> P["greedy_search / beam search"]
  P -->|"blank"| Q["累计 trailing blanks"]
  P -->|"非 blank"| R["追加 token，重跑 Decoder"]
  R --> N
  Q --> S["tokens.txt：id 转文字"]
  R --> S
  S --> T["OnlineRecognizerResult.text"]
  T --> U["显示部分结果"]
  Q --> V["Endpoint 判断"]
  V -->|"一句结束"| W["Reset，进入下一 segment"]
```

注意两个“decoder”概念：

- `decoder.onnx` 是 Transducer 的 prediction network，输入最近 token；
- `greedy_search`/`modified_beam_search` 是从 logits 选择 token 的搜索算法。

Encoder 每个音频 chunk 运行一次；Decoder 输出可缓存；Joiner 对 Encoder 的每个输出帧执行，只有发射新 token 后才需用新 token 上下文重跑 Decoder。

## 3. 每步对应源码

| 步骤 | 关键 API | 声明 | 实现 |
|---|---|---|---|
| 麦克风 | `Pa_GetDefaultInputDevice` | PortAudio | 第三方库 |
| 采集 | `Microphone::OpenDevice`、`RecordCallback` | `microphone.h:12-28`、Demo `:24-37` | `microphone.cc:13-102` |
| PCM 入流 | `OnlineStream::AcceptWaveform` | `online-stream.h:31-40` | `online-stream.cc:18-27,223-226` |
| 特征 | `FeatureExtractor::AcceptWaveform` | `features.h:93-139` | `features.cc:59-131,287-306` |
| 在线调度 | `IsReady`、`DecodeStream` | `online-recognizer.h:163-223` | `online-recognizer.cc:221-264` |
| Encoder | `RunEncoder` | `online-transducer-model.h:68-81` | `online-zipformer-transducer-model.cc:480-505` |
| Decoder | `RunDecoder` | `online-transducer-model.h:83-93` | 同上 `:507-513` |
| Joiner | `RunJoiner` | `online-transducer-model.h:95-106` | 同上 `:515-525` |
| 搜索 | `GreedySearchDecoder::Decode` | 对应 `.h` | `online-transducer-greedy-search-decoder.cc:74-172` |
| 文本 | `GetResult`、`Convert` | `online-recognizer.h:214` | `online-recognizer-transducer-impl.h:35-87,360-371` |

## 4. PortAudio、ALSA 与麦克风

```text
物理麦克风 → 声卡驱动 → ALSA → PortAudio → Microphone → RecordCallback
```

ALSA 是 Linux 原生音频 API；PortAudio 是跨平台封装，在 Linux 上可使用 ALSA 作为 host API。本仓库也有 `sherpa-onnx-alsa.cc`，它绕过 PortAudio，直接阻塞读取约 100 ms PCM。两种前端最终都调用同一个 `OnlineStream::AcceptWaveform()`：

- `sherpa-onnx-microphone`：跨平台、回调式；
- `sherpa-onnx-alsa`：Linux 专用、按 ALSA 设备名读取。

---

# 第二阶段：从 `main()` 开始

## 5. `main()` 的七个职责块

### 5.1 退出信号

Demo `:69-70` 安装 `SIGINT` handler。按 `Ctrl+C` 后全局 `stop=true`，主循环退出，PortAudio 回调也会返回 `paComplete`。生产工程宜使用可靠的原子/线程同步和确定析构顺序。

### 5.2 参数解析

Demo `:72-105`：

```cpp
ParseOptions po(kUsageMessage);
OnlineRecognizerConfig config;
config.Register(&po);
po.Read(argc, argv);
config.Validate();
```

注册树为：

```text
OnlineRecognizerConfig::Register
  ├─ FeatureExtractorConfig       → --sample-rate、--feat-dim...
  ├─ OnlineModelConfig
  │   ├─ OnlineTransducerModelConfig → --encoder、--decoder、--joiner
  │   ├─ ProviderConfig              → --provider、--device
  │   └─ 自身                         → --tokens、--num-threads
  ├─ EndpointConfig              → 三组 endpoint rule
  └─ 自身                         → --decoding-method 等
```

`ParseOptions::Register(name,&member,doc)` 将参数名与配置成员地址登记到类型映射；`Read()` 将 `--key=value` 写入该成员。例如 `--encoder=...` 最终进入 `config.model_config.transducer.encoder`。`Validate()` 还检查线程数、provider、tokens 与模型文件。

### 5.3 创建 `OnlineRecognizer`

Demo `:107`：

```text
OnlineRecognizer::OnlineRecognizer
 → OnlineRecognizerImpl::Create(config)
 → 发现 transducer.encoder 非空
 → 根据 decoder 输出形式选择 Transducer 实现
 → OnlineRecognizerTransducerImpl
 → OnlineTransducerModel::Create
 → 从 encoder ONNX metadata 得知 model_type=zipformer
 → OnlineZipformerTransducerModel
 → 建立 encoder/decoder/joiner 三个 Ort::Session
 → 创建 greedy 或 modified-beam 解码器
 → 加载 tokens.txt
```

位置：`online-recognizer.cc:221-227`、`online-recognizer-impl.cc:62-147`、`online-recognizer-transducer-impl.h:89-144`、`online-transducer-model.cc:145-189`、`online-zipformer-transducer-model.cc:37-54`。

`OnlineRecognizer` 外壳仅持有 `unique_ptr<OnlineRecognizerImpl>`。这是 PImpl + 多态工厂：上层 API 稳定，内部可切换 Transducer、Paraformer、CTC 等实现。

### 5.4 创建 `OnlineStream`

Demo `:108` 调用 `recognizer.CreateStream()`。Transducer 路径会：

1. 构造带独立 `FeatureExtractor` 的 stream；
2. `decoder_->GetEmptyResult()` 建立初始 token 上下文；
3. `model_->GetEncoderInitStates()` 建立全零 encoder cache；
4. 将结果和 cache 存入 stream。

实现：`online-recognizer-transducer-impl.h:201-205,500-513`。Recognizer 可共享模型并服务多条 stream；每条 stream 必须独占会话状态。

### 5.5 打开设备

Demo `:110-139`：

1. `Microphone` 构造执行 `Pa_Initialize()`；
2. 获取默认设备，`SHERPA_ONNX_MIC_DEVICE` 可覆盖索引；
3. 枚举设备；
4. `OpenDevice(index,rate,1,RecordCallback,s.get())` 打开单声道；
5. `Pa_OpenStream` 指定 `paFloat32`，buffer 大小由后端选择；
6. `Pa_StartStream` 启动音频回调线程。

`s.get()` 作为 C API 的 `void *user_data` 传入回调，再还原成 `OnlineStream *`。

### 5.6 PCM 进入 stream

Demo `:24-37`：

```cpp
auto stream = reinterpret_cast<OnlineStream *>(user_data);
stream->AcceptWaveform(mic_sample_rate,
                       reinterpret_cast<const float *>(input_buffer),
                       frames_per_buffer);
```

输入是单声道、通常位于 `[-1,1]` 的 `float32` PCM。回调只投递数据，不做推理；耗时推理放在实时音频回调中会造成丢帧。

### 5.7 解码主循环

Demo `:141-180` 的核心：

```cpp
while (!stop) {
  while (recognizer.IsReady(s.get()))
    recognizer.DecodeStream(s.get());

  auto text = recognizer.GetResult(s.get()).text;
  bool endpoint = recognizer.IsEndpoint(s.get());
  if (endpoint) recognizer.Reset(s.get());
  Pa_Sleep(20);
}
```

内层必须是 `while`：音频线程可能已积累多个 chunk，主线程要一次追上，否则延迟会不断增长。

---

# 第三阶段：关键调用追踪

## 6. `AcceptWaveform()`

- 调用：Demo `:32-34`；
- 声明：`online-stream.h:31-40`；
- 实现：`online-stream.cc:223-226`；
- 下层：`OnlineStream::Impl → FeatureExtractor → OnlineFbank`。

`OnlineStream` 加 mutex，因为音频回调线程写音频，主线程读特征。`features.cc:73-131` 会处理样本幅度，采样率不匹配时用 `LinearResample`，最后送入 `knf::OnlineFbank::AcceptWaveform()`。其语义是“追加”，不是每次传完整句子，也不会每次清空历史。

## 7. PCM → Fbank

默认配置为 16 kHz、25 ms 帧长、10 ms 帧移、80 维 Mel Fbank，初始化见 `features.cc:287-306`，算法来自第三方 `kaldi-native-fbank`：

```text
PCM 窗口 → 去直流/预加重 → 加窗 → FFT → Mel 滤波器组 → 对数 → 80维向量
```

16 kHz 下，25 ms 约 400 个样本；每 10 ms（约 160 点）产生一帧。Fbank 压缩并突出短时频带能量，参数必须与模型训练时一致。

## 8. `IsReady()` 与 chunk

```text
OnlineRecognizer::IsReady
 → OnlineRecognizerTransducerImpl::IsReady
 → processed_frames + model.ChunkSize() < NumFramesReady()
```

实现：`online-recognizer-transducer-impl.h:248-251`。

| “块” | 单位 | 决定者 |
|---|---|---|
| PortAudio callback buffer | PCM 样本 | 音频后端 |
| Fbank frame | 默认每 10 ms 一帧 | 特征配置 |
| 模型 chunk | 多个 Fbank 帧 | ONNX metadata |

Zipformer 的 `ChunkSize()` 取 metadata 中的 `T_`，`ChunkShift()` 取 `decode_chunk_len_`。每次观察 `chunk_size` 帧，却只前进 `chunk_shift`，差值是右上下文。精确值可用 `--debug=true` 查看，不应猜成固定 100 ms。

## 9. `DecodeStream()` → Encoder

`DecodeStream()` 仅把单 stream 包成数组，核心在 `online-recognizer-transducer-impl.h:287-358`：

1. 读取 chunk size/shift 和 feature dim；
2. 从已处理位置取一个 chunk；
3. 进度增加 `chunk_shift`；
4. 多 stream 特征拼成 `(N,T,C)`；
5. 取上一 chunk 的 encoder states；
6. `StackStates()`；
7. `RunEncoder()`；
8. 将 encoder 输出交给搜索解码器；
9. next states 和新结果写回 stream。

当前 Demo 中 `N=1`、`C=80`，`T` 由模型决定。

## 10. Streaming 状态在哪里

`OnlineStream::Impl`（`online-stream.cc:191-214`）保存：

| 成员 | 状态 |
|---|---|
| `feat_extractor_` | 波形/特征管线 |
| `num_processed_frames_` | 当前段处理进度 |
| `start_frame_index_` | 之前段的累计起点 |
| `result_` | token、时间戳、trailing blank、decoder output |
| `states_` | encoder 的 `Ort::Value` cache |
| `segment_` | 分段编号 |

当前 Zipformer v1 的 `GetEncoderInitStates()` 创建 `cached_len`、`cached_avg`、`cached_key`、`cached_val`、`cached_val2`、`cached_conv1`、`cached_conv2` 七组 cache，见 `online-zipformer-transducer-model.cc:387-477`。

它与 LLM KV cache 思想相似：不重算全部历史；但不能直接等同，因为还包含卷积、平均值和长度等 Zipformer 特定状态。

## 11. Encoder、Decoder、Joiner

### Encoder

输入 Fbank chunk 和旧 cache，输出声学表示与 next cache。`RunEncoder()` 最终调用 `encoder_sess_->Run()`；神经网络层在 `encoder.onnx` 里。

### Decoder（prediction network）

输入最近 `context_size` 个 token id，输出语言上下文向量。当前 decoder 被视为 stateless，历史由 token 输入显式给出。

### Joiner

输入一个时刻的 encoder 向量与 decoder 向量，输出 `[N,vocab_size]` logits。

### Greedy search

`online-transducer-greedy-search-decoder.cc:115-171`：

1. `RunJoiner()`；
2. `max_element` 取最大 token；
3. blank id 0：不输出，增加 trailing blanks；
4. 非 blank、非 `<unk>`：追加 token，清零 trailing blanks；
5. token 变更后重跑 Decoder；
6. chunk 完成后缓存 decoder output。

blank 不是空格，而是“此声学帧没有新 token”，负责长声学帧序列与短文本序列的对齐。

## 12. ONNX Runtime、Tensor 与 provider

ONNX 保存计算图和权重；ONNX Runtime 加载/优化图，按 provider 选择 CPU/CUDA 等后端并执行 `Session::Run()`。`session.cc:GetSessionOptionsImpl()` 将 `num_threads` 和 provider 写入 `Ort::SessionOptions`。

Tensor 是带形状和类型的多维数组：

- Fbank：`float32 [N,T,C]`；
- decoder token：`int64 [N,context_size]`；
- logits：`float32 [N,vocab_size]`。

`Ort::Value` 是承载 Tensor 的 C++ RAII 对象，stream 中 encoder cache 也是一组 `Ort::Value`。

## 13. `GetResult()`：token → 文本

```text
OnlineRecognizer::GetResult
 → OnlineRecognizerTransducerImpl::GetResult
 → StripLeadingBlanks
 → Convert + SymbolTable
 → token id 查询 tokens.txt
 → byte-BPE/CJK 空格处理
 → 可选 ITN/同音词替换
 → OnlineRecognizerResult.text
```

`tokens.txt` 是 token 字符串与 id 的对照表，不是语言模型。`GetResult()` 给当前累计的部分结果，讲话未结束时会继续变化。

## 14. Endpoint 与 `Reset()`

Endpoint 判断一句话何时结束。当前 Transducer 路径没有额外 VAD 网络，而以 trailing blank 近似尾部静音：

```text
num_trailing_blanks × subsampling factor 4 × 0.01 s
 → trailing_silence
```

默认规则（`endpoint.h:39-58`）：

1. 尚无文字时，约 2.4 秒 blank 结束；
2. 已有非 blank 后，尾部约 1.2 秒 blank 结束；
3. 单段约 20 秒强制结束。

`Reset()` 不销毁模型，只更新 segment、特征起点和解码状态，并按配置保留必要上下文或重置 encoder state。模型 session 应长期复用，不要每句话重建 recognizer。

---

# 第四阶段：基础概念

## 15. Streaming 与 Offline ASR

| 对比 | Streaming/Online | Offline |
|---|---|---|
| 输入 | 音频不断追加 | 先获得完整音频 |
| 输出 | 持续给部分结果 | 完整处理后给结果 |
| 状态 | 保存特征、cache、token 历史 | 可一次性处理 |
| 延迟 | 低、适合交互 | 通常更高 |

Online 指在线处理方式，不代表联网；模型可以完全离线。

## 16. OnlineRecognizer、OnlineStream、Fbank、Transducer、Zipformer

- `OnlineRecognizer`：共享引擎，拥有模型、词表与策略；
- `OnlineStream`：独立会话，拥有自己的输入和状态；
- Fbank：PCM 到声学模型之间的 log-Mel 特征；
- Transducer：Encoder + prediction Decoder + Joiner 的流式识别框架；
- Zipformer：当前 Encoder 结构，输入 chunk、输出声学表示并跨 chunk 维护 cache。

一个 recognizer 可服务多条 stream，但一个 stream 不应混合两个会话。先掌握工程链路，再研究 Zipformer 的多尺度、注意力和卷积公式。

---

# 第五阶段：源码地图

## 17. 分层结构图

```mermaid
flowchart TB
  subgraph Demo["Demo 层"]
    A["sherpa-onnx-microphone.cc"]
    B["microphone.cc / display.cc"]
  end
  subgraph Core["sherpa-onnx 核心"]
    C["online-recognizer.cc"]
    D["online-recognizer-impl.cc"]
    E["online-recognizer-transducer-impl.h"]
    F["online-stream.cc"]
    G["features.cc"]
    H["online-transducer-model.cc"]
    I["online-zipformer-transducer-model.cc"]
    J["online-transducer-greedy-search-decoder.cc"]
    K["endpoint.cc / symbol-table"]
  end
  subgraph Third["第三方和模型资产"]
    L["PortAudio / ALSA"]
    M["kaldi-native-fbank"]
    N["ONNX Runtime"]
    O["encoder / decoder / joiner.onnx"]
    P["tokens.txt"]
  end
  A --> B --> L
  A --> C --> D --> E
  E --> F --> G --> M
  E --> H --> I --> N --> O
  E --> J
  E --> K --> P
```

## 18. 最小阅读集之后如何扩展

- 束搜索：`online-transducer-modified-beam-search-decoder.*`；
- 热词：`context-graph.*`；
- CTC：`online-recognizer-ctc-impl.h`；
- Paraformer：`online-recognizer-paraformer-impl.h`；
- Linux 直接采集：`sherpa-onnx-alsa.cc`、`alsa.{h,cc}`。

---

# 第六阶段：集成到 C++ / Qt / Linux

## 19. 抽象自己的 ASR 类

```text
initialize(config)       // 加载一次模型，创建 stream
feedPcm(samples, rate)   // 多次追加单声道归一化 PCM
decodeAvailable()        // 消费所有 ready chunk
resetOrStop()            // endpoint reset；退出释放
```

音频源可替换为 PortAudio、`QAudioSource`、ALSA、WAV、网络 PCM 或共享内存；识别核心只关心采样率和 float PCM。

## 20. 内部 API 与工程 API

本 Demo 包含 `sherpa-onnx/csrc/*.h` 并链接内部 `sherpa-onnx-core`，适合源码追踪。业务项目更建议使用当前仓库提供的 RAII C++ 包装：

```cpp
#include "sherpa-onnx/c-api/cxx-api.h"
using namespace sherpa_onnx::cxx;
```

实现位于 `sherpa-onnx/c-api/cxx-api.{h,cc}`，仍提供 Recognizer、Stream、Accept、Ready、Decode、Result、Endpoint 和 Reset，但减少对内部实现变化的耦合。

当前 `build-mic-shared/CMakeCache.txt` 中 `SHERPA_ONNX_ENABLE_C_API=OFF`，使用包装 API 前需重新配置并开启 C API。

## 21. 最小 C++ 骨架

```cpp
#include <functional>
#include <optional>
#include <stdexcept>
#include <string>
#include <utility>

#include "sherpa-onnx/c-api/cxx-api.h"

class StreamingAsr {
 public:
  using Callback = std::function<void(const std::string &, bool is_final)>;

  StreamingAsr(const std::string &dir, Callback cb) : cb_(std::move(cb)) {
    sherpa_onnx::cxx::OnlineRecognizerConfig c;
    c.model_config.transducer.encoder =
        dir + "/encoder-epoch-99-avg-1.int8.onnx";
    c.model_config.transducer.decoder =
        dir + "/decoder-epoch-99-avg-1.onnx";
    c.model_config.transducer.joiner =
        dir + "/joiner-epoch-99-avg-1.int8.onnx";
    c.model_config.tokens = dir + "/tokens.txt";
    c.model_config.provider = "cpu";
    c.model_config.num_threads = 1;
    c.decoding_method = "greedy_search";
    c.enable_endpoint = true;  // 包装 API 默认 false，显式开启

    auto r = sherpa_onnx::cxx::OnlineRecognizer::Create(c);
    if (!r.Get()) throw std::runtime_error("create recognizer failed");
    recognizer_.emplace(std::move(r));
    stream_.emplace(recognizer_->CreateStream());
  }

  void Feed(const float *samples, int32_t n, int32_t sample_rate) {
    stream_->AcceptWaveform(sample_rate, samples, n);
  }

  void DecodeAvailable() {
    while (recognizer_->IsReady(&*stream_))
      recognizer_->Decode(&*stream_);

    auto r = recognizer_->GetResult(&*stream_);
    if (!r.text.empty() && r.text != last_) {
      last_ = r.text;
      cb_(r.text, false);
    }
    if (recognizer_->IsEndpoint(&*stream_)) {
      if (!r.text.empty()) cb_(r.text, true);
      recognizer_->Reset(&*stream_);
      last_.clear();
    }
  }

 private:
  std::optional<sherpa_onnx::cxx::OnlineRecognizer> recognizer_;
  std::optional<sherpa_onnx::cxx::OnlineStream> stream_;
  Callback cb_;
  std::string last_;
};
```

原则：模型只加载一次；采集只投递 PCM；循环消费全部 ready chunk；partial 与 final 分开通知业务层。

## 22. `int16 PCM` 转 float

```cpp
std::vector<float> ToFloat(const int16_t *src, int32_t n) {
  std::vector<float> dst(n);
  for (int32_t i = 0; i != n; ++i)
    dst[i] = static_cast<float>(src[i]) / 32768.0f;
  return dst;
}
```

还要保证单声道、正确端序和 sample format；传真实采样率；多声道先下混；不要把字节数当样本数。

## 23. Qt 线程结构

```mermaid
flowchart LR
  A["QAudioSource / QIODevice"] -->|"短 PCM block"| B["队列或 worker slot"]
  B --> C["ASR Worker Thread"]
  C --> D["AcceptWaveform"]
  C --> E["while IsReady → Decode"]
  E --> F["partialText / finalText signal"]
  F --> G["GUI 主线程"]
```

Recognizer 和 Stream 应归属 ASR worker。音频 `readyRead` 只复制/投递短块，不更新 UI、不做长推理。还需设计：

- 有上限的队列和背压策略；
- 先停音频源，再停 worker，最后析构模型；
- 跨线程仅传文本等值对象；
- 切模型时停止旧流并重建 Recognizer；
- 每个并行会话独立 Stream。

## 24. CMake 方向

```cmake
set(SHERPA_ONNX_ENABLE_C_API ON CACHE BOOL "" FORCE)
set(SHERPA_ONNX_ENABLE_BINARY OFF CACHE BOOL "" FORCE)
set(SHERPA_ONNX_ENABLE_PORTAUDIO OFF CACHE BOOL "" FORCE) # Qt 自己采音

add_subdirectory(third_party/sherpa-onnx)
target_link_libraries(your_app PRIVATE sherpa-onnx-cxx-api)
```

安装版可使用生成的 `sherpa-onnx.pc`/pkg-config。不要只复制几个 `online-*.cc`，因为它们依赖 ONNX Runtime、kaldi-native-fbank、FST 和文本处理等完整构建关系。

---

# 当前源码中的工程注意点

## 25. 采样率变量遮蔽

文件顶部和 `main()` 内都声明了 `mic_sample_rate`。环境变量 `SHERPA_ONNX_MIC_SAMPLE_RATE` 修改的是局部变量，`OpenDevice()` 使用局部变量；`RecordCallback()` 却读取全局变量，可能仍向 `AcceptWaveform()` 报告 16000。

所以设置非 16 kHz 时，设备真实采样率与上报采样率可能不一致。自己的项目应只保留一个采样率来源，或在 callback context 中同时保存 stream 与 sample rate。

## 26. Demo 到生产还需改进

- 可靠的原子/线程停止机制；
- callback context 用结构体，减少全局变量；
- 检查空输入、设备断开和 overflow/underflow；
- 区分 partial 与 final；
- 明确背压、错误传播和模型校验；
- 解耦模型配置、音频配置和 UI。

---

# 运行、验证与渐进实验

## 27. 当前仓库启动方式

在 `Voice/sherpa-onnx` 目录：

```bash
MODEL_DIR=../models/sherpa-onnx-streaming-zipformer-small-bilingual-zh-en-2023-02-16

./build-mic-shared/bin/sherpa-onnx-microphone \
  --tokens=$MODEL_DIR/tokens.txt \
  --encoder=$MODEL_DIR/encoder-epoch-99-avg-1.int8.onnx \
  --decoder=$MODEL_DIR/decoder-epoch-99-avg-1.onnx \
  --joiner=$MODEL_DIR/joiner-epoch-99-avg-1.int8.onnx \
  --provider=cpu \
  --num-threads=1 \
  --decoding-method=greedy_search
```

仓库 `启动脚本` 已包含主要参数。当前二进制的 `--help` 已验证能运行并列出参数；本报告没有主动打开用户麦克风录音。若 PortAudio 找不到默认设备，可参考 `sherpa-onnx-alsa`，用 `arecord -l` 查设备，以 `plughw:card,device` 运行。

## 28. 五个渐进实验

1. **观察应用层**：打印 callback buffer、ready 时刻、结果变化和 endpoint，区分 callback block 与模型 chunk。
2. **WAV 替代麦克风**：固定分块喂入，可重复调试。
3. **观察 stream 状态**：记录 ready frames、processed frames、chunk size/shift、states 数、token 和 trailing blanks。
4. **比较搜索**：对比 greedy 与 modified beam，只深入两个 decoder 文件。
5. **迁移 Qt**：先采音并写 WAV 校验格式，再接 `AcceptWaveform`，最后加入 worker 与 partial/final signal。

## 29. 最终检查表

- [ ] 为什么入口是 Demo 层而不是算法核心？
- [ ] 为什么音频 callback 只调用 `AcceptWaveform()`？
- [ ] PCM sample、Fbank frame、模型 chunk 有何区别？
- [ ] `OnlineRecognizer` 与 `OnlineStream` 为什么分开？
- [ ] Stream 保存了哪几类 streaming 状态？
- [ ] Encoder、prediction Decoder、Joiner 的输入输出是什么？
- [ ] blank 为什么同时影响 Transducer 和 endpoint？
- [ ] 三个 `Ort::Session::Run()` 在哪里调用？
- [ ] `tokens.txt` 如何把数值 id 变成文字？
- [ ] endpoint 后为什么 Reset 而不重建模型？
- [ ] Qt 音频线程、ASR worker、GUI 线程如何分工？
- [ ] 为什么学源码从 `csrc` 进入，而集成优先包装 API？

能脱离报告回答这些问题，就已经从“会运行 Demo”走到了“理解 streaming ASR 主链并能开始集成”。
