import unittest

from common.text import ReasoningFilter, SentenceSplitter, normalize_speech_text


class TextTests(unittest.TestCase):
    def test_chinese_sentence_streaming(self):
        splitter = SentenceSplitter()
        self.assertEqual(
            splitter.feed("今天天气非常好。我们"), ["今天天气非常好。"]
        )
        self.assertEqual(splitter.feed("出去走走吧！"), ["我们出去走走吧！"])
        self.assertEqual(splitter.feed("", final=True), [])

    def test_decimal_is_not_split(self):
        splitter = SentenceSplitter(minimum=1)
        self.assertEqual(splitter.feed("温度是3.14度。"), ["温度是3.14度。"])

    def test_hard_limit_uses_soft_break(self):
        splitter = SentenceSplitter(minimum=4, maximum=10)
        self.assertEqual(splitter.feed("一二三四，五六七八九十"), ["一二三四，"])

    def test_reasoning_tags_across_chunks(self):
        filter_ = ReasoningFilter()
        output = [
            filter_.feed("开始<th"),
            filter_.feed("ink>秘密</thi"),
            filter_.feed("nk>最终答案。"),
            filter_.feed("", final=True),
        ]
        self.assertEqual("".join(output), "开始最终答案。")

    def test_normalize_whitespace(self):
        self.assertEqual(normalize_speech_text("  hello\n  world  "), "hello world")


if __name__ == "__main__":
    unittest.main()
