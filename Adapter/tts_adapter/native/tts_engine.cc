#include <signal.h>

#include <atomic>
#include <chrono>
#include <cstdio>
#include <iostream>
#include <string>

#include "nlohmann/json.hpp"
#include "portaudio.h"  // NOLINT
#include "sherpa-onnx/csrc/macros.h"
#include "sherpa-onnx/csrc/microphone.h"
#include "sherpa-onnx/csrc/offline-tts.h"
#include "sherpa-onnx/csrc/parse-options.h"
#include "sherpa-onnx/csrc/wave-writer.h"

using json = nlohmann::json;

static std::atomic_bool g_stop{false};

static void Handler(int32_t /*signal*/) { g_stop = true; }

static void Emit(const json &value) {
  std::cout << value.dump() << std::endl;
}

static bool OpenOutputStream(int32_t sample_rate, PaStream **stream) {
  PaDeviceIndex device = Pa_GetDefaultOutputDevice();
  if (device == paNoDevice) {
    fprintf(stderr, "No default output device found\n");
    return false;
  }

  const PaDeviceInfo *info = Pa_GetDeviceInfo(device);
  if (!info) {
    fprintf(stderr, "No output device information found\n");
    return false;
  }

  PaStreamParameters output;
  output.device = device;
  output.channelCount = 1;
  output.sampleFormat = paFloat32;
  output.suggestedLatency = info->defaultLowOutputLatency;
  output.hostApiSpecificStreamInfo = nullptr;

  PaError error = Pa_OpenStream(stream, nullptr, &output, sample_rate, 0,
                                paClipOff, nullptr, nullptr);
  if (error != paNoError) {
    fprintf(stderr, "Pa_OpenStream failed: %s\n", Pa_GetErrorText(error));
    return false;
  }
  return true;
}

int main(int32_t argc, char *argv[]) {
  signal(SIGINT, Handler);
  signal(SIGTERM, Handler);

  const char *usage = R"usage(
Persistent voice-flow TTS engine. It loads a sherpa-onnx model once, accepts
NDJSON commands on stdin, emits NDJSON events on stdout, and writes logs to
stderr.
)usage";

  sherpa_onnx::ParseOptions options(usage);
  sherpa_onnx::OfflineTtsConfig config;
  config.Register(&options);

  int32_t default_sid = 0;
  float default_speed = 0.95;
  std::string output_dir;
  options.Register("sid", &default_sid, "Default speaker ID");
  options.Register("speed", &default_speed, "Default speech speed");
  options.Register("output-dir", &output_dir,
                   "Optional directory for diagnostic wave files");
  options.Read(argc, argv);

  if (options.NumArgs() != 0) {
    options.PrintUsage();
    return 1;
  }
  if (!config.Validate()) {
    fprintf(stderr, "Invalid TTS configuration\n");
    return 1;
  }
  config.max_num_sentences = 1;

  fprintf(stderr, "Loading TTS model\n");
  sherpa_onnx::OfflineTts tts(config);
  sherpa_onnx::Microphone portaudio_lifetime;
  PaStream *stream = nullptr;
  if (!OpenOutputStream(tts.SampleRate(), &stream)) {
    return 1;
  }

  Emit({{"event", "ready"},
        {"schema_version", "1.0"},
        {"sample_rate", tts.SampleRate()}});

  std::string line;
  while (!g_stop.load() && std::getline(std::cin, line)) {
    json command = json::parse(line, nullptr, false);
    if (command.is_discarded() || !command.is_object()) {
      Emit({{"event", "error"}, {"message", "invalid JSON command"}});
      continue;
    }

    const std::string name = command.value("cmd", "");
    if (name == "shutdown") {
      break;
    }
    if (name == "stop") {
      g_stop = true;
      break;
    }
    if (name != "speak") {
      Emit({{"event", "error"}, {"message", "unsupported command"}});
      continue;
    }

    const std::string message_id = command.value("message_id", "");
    const std::string text = command.value("text", "");
    if (message_id.empty() || text.empty()) {
      Emit({{"event", "error"},
            {"message_id", message_id},
            {"message", "message_id and text are required"}});
      continue;
    }

    sherpa_onnx::GenerationConfig generation;
    generation.sid = default_sid;
    generation.speed = default_speed;
    if (command.contains("voice") && command["voice"].is_object()) {
      const json &voice = command["voice"];
      generation.sid = voice.value("sid", default_sid);
      generation.speed = voice.value("speed", default_speed);
      generation.silence_scale =
          voice.value("silence_scale", config.silence_scale);
    }

    PaError error = Pa_StartStream(stream);
    if (error != paNoError && error != paStreamIsNotStopped) {
      Emit({{"event", "error"},
            {"message_id", message_id},
            {"message", Pa_GetErrorText(error)}});
      continue;
    }

    Emit({{"event", "playback_started"}, {"message_id", message_id}});
    const auto begin = std::chrono::steady_clock::now();
    bool playback_ok = true;
    auto callback = [&](const float *samples, int32_t count,
                        float /*progress*/) -> int32_t {
      if (g_stop.load()) {
        return 0;
      }
      if (count > 0) {
        PaError write_error = Pa_WriteStream(stream, samples, count);
        if (write_error != paNoError && write_error != paOutputUnderflowed) {
          fprintf(stderr, "Pa_WriteStream failed: %s\n",
                  Pa_GetErrorText(write_error));
          playback_ok = false;
          return 0;
        }
      }
      return 1;
    };

    sherpa_onnx::GeneratedAudio audio =
        tts.Generate(text, generation, callback);
    Pa_StopStream(stream);

    if (audio.samples.empty() || !playback_ok) {
      Emit({{"event", "error"},
            {"message_id", message_id},
            {"message", "audio generation or playback failed"}});
      continue;
    }

    if (!output_dir.empty()) {
      std::string filename = output_dir + "/" + message_id + ".wav";
      if (!sherpa_onnx::WriteWave(filename, audio.sample_rate,
                                  audio.samples.data(), audio.samples.size())) {
        fprintf(stderr, "Failed to write diagnostic wave: %s\n",
                filename.c_str());
      }
    }

    const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
                             std::chrono::steady_clock::now() - begin)
                             .count();
    Emit({{"event", "playback_finished"},
          {"message_id", message_id},
          {"duration_ms", elapsed},
          {"audio_duration_ms",
           audio.samples.size() * 1000 / audio.sample_rate}});
  }

  if (stream) {
    if (Pa_IsStreamActive(stream) == 1) {
      Pa_StopStream(stream);
    }
    Pa_CloseStream(stream);
  }
  return 0;
}

