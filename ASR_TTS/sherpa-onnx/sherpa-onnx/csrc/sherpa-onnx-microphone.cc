// sherpa-onnx/csrc/sherpa-onnx-microphone.cc
//
// Copyright (c)  2022-2023  Xiaomi Corporation

#include <signal.h>
#include <stdio.h>
#include <stdlib.h>

#include <algorithm>
#include <atomic>
#include <clocale>
#include <cwctype>
#include <iostream>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#include "portaudio.h"  // NOLINT
#include "sherpa-onnx/csrc/display.h"
#include "sherpa-onnx/csrc/macros.h"
#include "sherpa-onnx/csrc/microphone.h"
#include "sherpa-onnx/csrc/online-recognizer.h"

std::atomic_bool stop{false};
float mic_sample_rate = 16000;

struct RuntimeState {
  sherpa_onnx::OnlineStream *stream = nullptr;
  std::atomic_bool paused{false};
  std::atomic_bool reset_requested{false};
  std::atomic_bool resume_requested{false};
};

static int32_t RecordCallback(const void *input_buffer,
                              void * /*output_buffer*/,
                              unsigned long frames_per_buffer,  // NOLINT
                              const PaStreamCallbackTimeInfo * /*time_info*/,
                              PaStreamCallbackFlags /*status_flags*/,
                              void *user_data) {
  auto state = reinterpret_cast<RuntimeState *>(user_data);

  if (!state->paused.load()) {
    state->stream->AcceptWaveform(mic_sample_rate,
                                  reinterpret_cast<const float *>(input_buffer),
                                  frames_per_buffer);
  }

  return stop.load() ? paComplete : paContinue;
}

static void Handler(int32_t /*sig*/) {
  stop = true;
  fprintf(stderr, "\nCaught Ctrl + C. Exiting...\n");
}

static std::string JsonEscape(const std::string &input) {
  std::ostringstream output;
  for (unsigned char c : input) {
    switch (c) {
      case '"':
        output << "\\\"";
        break;
      case '\\':
        output << "\\\\";
        break;
      case '\b':
        output << "\\b";
        break;
      case '\f':
        output << "\\f";
        break;
      case '\n':
        output << "\\n";
        break;
      case '\r':
        output << "\\r";
        break;
      case '\t':
        output << "\\t";
        break;
      default:
        if (c < 0x20) {
          char buffer[7];
          snprintf(buffer, sizeof(buffer), "\\u%04x", c);
          output << buffer;
        } else {
          output << c;
        }
    }
  }
  return output.str();
}

static void ReadControl(RuntimeState *state) {
  std::string command;
  while (!stop.load() && std::getline(std::cin, command)) {
    if (command == "pause") {
      state->paused = true;
      state->reset_requested = true;
    } else if (command == "resume") {
      state->paused = true;
      state->resume_requested = true;
    } else if (command == "shutdown") {
      stop = true;
      break;
    }
  }
}

static std::string tolowerUnicode(const std::string &input_str) {
  // Use system locale
  std::setlocale(LC_ALL, "");

  // From char string to wchar string
  std::wstring input_wstr(input_str.size() + 1, '\0');
  size_t input_size =
      std::mbstowcs(&input_wstr[0], input_str.c_str(), input_str.size());
  if (input_size == static_cast<size_t>(-1)) {
    return input_str;
  }
  input_wstr.resize(input_size);
  std::wstring lowercase_wstr;

  for (wchar_t wc : input_wstr) {
    if (std::iswupper(wc)) {
      lowercase_wstr += std::towlower(wc);
    } else {
      lowercase_wstr += wc;
    }
  }

  // Back to char string
  std::string lowercase_str(input_str.size() * 4 + 1, '\0');
  size_t output_size = std::wcstombs(&lowercase_str[0], lowercase_wstr.c_str(),
                                     lowercase_str.size() - 1);
  if (output_size == static_cast<size_t>(-1)) {
    return input_str;
  }
  lowercase_str.resize(output_size);

  return lowercase_str;
}

int32_t main(int32_t argc, char *argv[]) {
  signal(SIGINT, Handler);

  const char *kUsageMessage = R"usage(
This program uses streaming models with microphone for speech recognition.
Usage:

  ./bin/sherpa-onnx-microphone \
    --tokens=/path/to/tokens.txt \
    --encoder=/path/to/encoder.onnx \
    --decoder=/path/to/decoder.onnx \
    --joiner=/path/to/joiner.onnx \
    --provider=cpu \
    --num-threads=1 \
    --decoding-method=greedy_search

Please refer to
https://k2-fsa.github.io/sherpa/onnx/pretrained_models/index.html
for a list of pre-trained models to download.
)usage";

  sherpa_onnx::ParseOptions po(kUsageMessage);
  sherpa_onnx::OnlineRecognizerConfig config;

  bool machine_mode = false;
  po.Register("machine-mode", &machine_mode,
              "Emit final results as NDJSON on stdout and accept pause, "
              "resume, and shutdown commands on stdin");

  std::string result_language = "und";
  po.Register("result-language", &result_language,
              "Language tag included in machine-mode result events");

  config.Register(&po);
  po.Read(argc, argv);
  if (po.NumArgs() != 0) {
    po.PrintUsage();
    SHERPA_ONNX_EXIT(EXIT_FAILURE);
  }

  fprintf(stderr, "%s\n", config.ToString().c_str());

  if (!config.Validate()) {
    fprintf(stderr, "Errors in config!\n");
    return -1;
  }

  sherpa_onnx::OnlineRecognizer recognizer(config);
  auto s = recognizer.CreateStream();
  RuntimeState runtime;
  runtime.stream = s.get();

  sherpa_onnx::Microphone mic;

  int32_t device_index = Pa_GetDefaultInputDevice();
  if (device_index == paNoDevice) {
    fprintf(stderr, "No default input device found\n");
    fprintf(stderr, "If you are using Linux, please switch to \n");
    fprintf(stderr, " ./bin/sherpa-onnx-alsa \n");
    SHERPA_ONNX_EXIT(EXIT_FAILURE);
  }

  const char *pDeviceIndex = std::getenv("SHERPA_ONNX_MIC_DEVICE");
  if (pDeviceIndex) {
    fprintf(stderr, "Use specified device: %s\n", pDeviceIndex);
    device_index = atoi(pDeviceIndex);
  }

  mic.PrintDevices(device_index);

  const char *pSampleRateStr = std::getenv("SHERPA_ONNX_MIC_SAMPLE_RATE");
  if (pSampleRateStr) {
    mic_sample_rate = atof(pSampleRateStr);
    fprintf(stderr, "Use sample rate %f for mic\n", mic_sample_rate);
  }

  if (!mic.OpenDevice(device_index, mic_sample_rate, 1, RecordCallback,
                      &runtime)) {
    fprintf(stderr, "portaudio error: %d\n", device_index);
    SHERPA_ONNX_EXIT(EXIT_FAILURE);
  }

  if (machine_mode) {
    std::thread(ReadControl, &runtime).detach();
  }

  std::string last_text;
  int32_t segment_index = 0;
  sherpa_onnx::Display display(30);
  while (!stop.load()) {
    if (runtime.reset_requested.exchange(false)) {
      recognizer.Reset(s.get());
      last_text.clear();
    }
    if (runtime.resume_requested.exchange(false)) {
      recognizer.Reset(s.get());
      last_text.clear();
      runtime.paused = false;
    }

    if (runtime.paused.load()) {
      Pa_Sleep(20);
      continue;
    }

    while (recognizer.IsReady(s.get())) {
      recognizer.DecodeStream(s.get());
    }

    auto text = recognizer.GetResult(s.get()).text;
    bool is_endpoint = recognizer.IsEndpoint(s.get());

    if (is_endpoint && !config.model_config.paraformer.encoder.empty()) {
      // For streaming paraformer models, since it has a large right chunk size
      // we need to pad it on endpointing so that the last character
      // can be recognized
      std::vector<float> tail_paddings(static_cast<int>(1.0 * mic_sample_rate));
      s->AcceptWaveform(mic_sample_rate, tail_paddings.data(),
                        tail_paddings.size());
      while (recognizer.IsReady(s.get())) {
        recognizer.DecodeStream(s.get());
      }
      text = recognizer.GetResult(s.get()).text;
    }

    if (!text.empty() && last_text != text) {
      last_text = text;
      display.Print(segment_index, tolowerUnicode(text));
      fflush(stderr);
    }

    if (is_endpoint) {
      if (!text.empty()) {
        if (machine_mode) {
          std::string normalized = tolowerUnicode(text);
          fprintf(stdout,
                  "{\"schema_version\":\"1.0\",\"event\":\"asr.final\","
                  "\"segment_index\":%d,\"text\":\"%s\","
                  "\"language\":\"%s\"}\n",
                  segment_index, JsonEscape(normalized).c_str(),
                  JsonEscape(result_language).c_str());
          fflush(stdout);
        }
        ++segment_index;
      }

      recognizer.Reset(s.get());
    }

    Pa_Sleep(20);  // sleep for 20ms
  }

  return 0;
}
