from __future__ import annotations

import re


class ReasoningFilter:
    """Remove streamed <think> blocks, including tags split across chunks."""

    def __init__(self) -> None:
        self._buffer = ""
        self._thinking = False

    def feed(self, text: str, *, final: bool = False) -> str:
        self._buffer += text
        output: list[str] = []
        while self._buffer:
            tag = "</think>" if self._thinking else "<think>"
            index = self._buffer.find(tag)
            if index >= 0:
                if not self._thinking:
                    output.append(self._buffer[:index])
                self._buffer = self._buffer[index + len(tag) :]
                self._thinking = not self._thinking
                continue
            if final:
                if not self._thinking:
                    output.append(self._buffer)
                self._buffer = ""
                break
            keep = 0
            max_prefix = min(len(tag) - 1, len(self._buffer))
            for prefix_length in range(max_prefix, 0, -1):
                if self._buffer.endswith(tag[:prefix_length]):
                    keep = prefix_length
                    break
            emit_length = len(self._buffer) - keep
            if emit_length > 0:
                if not self._thinking:
                    output.append(self._buffer[:emit_length])
                self._buffer = self._buffer[emit_length:]
            break
        return "".join(output)


class SentenceSplitter:
    TERMINATORS = set("。！？!?；;.\n")
    SOFT_BREAKS = set("，,、：:")

    def __init__(self, minimum: int = 8, maximum: int = 80) -> None:
        self.minimum = minimum
        self.maximum = maximum
        self.buffer = ""

    def feed(self, text: str, *, final: bool = False) -> list[str]:
        self.buffer += text
        sentences: list[str] = []
        while True:
            boundary = self._find_boundary()
            if boundary is None:
                break
            sentence = self.buffer[:boundary].strip()
            self.buffer = self.buffer[boundary:]
            if sentence:
                sentences.append(sentence)
        if final:
            remainder = self.buffer.strip()
            self.buffer = ""
            if remainder:
                sentences.append(remainder)
        return sentences

    def _find_boundary(self) -> int | None:
        for index, char in enumerate(self.buffer):
            if char in self.TERMINATORS and index + 1 >= self.minimum:
                if char == "." and self._looks_like_decimal(index):
                    continue
                return index + 1
        if len(self.buffer) < self.maximum:
            return None
        for index in range(self.maximum - 1, self.minimum - 1, -1):
            if self.buffer[index] in self.SOFT_BREAKS:
                return index + 1
        return self.maximum

    def _looks_like_decimal(self, index: int) -> bool:
        return (
            index > 0
            and index + 1 < len(self.buffer)
            and self.buffer[index - 1].isdigit()
            and self.buffer[index + 1].isdigit()
        )


def normalize_speech_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()
