# SPDX-License-Identifier: GPL-3.0-only
# WebVTT regressions adapted from fqscfqj/Y2A-Auto and YT2Bili.
# Modified 2026-12-20 to exercise conversion through the local file interface.

import tempfile
import unittest
from pathlib import Path

from modules.captions import CaptionError, prepare


class CaptionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "input.srt"
        self.dest = Path(tmp.name) / "captions.srt"

    def write(self, text):
        self.source.write_bytes(text.encode("utf-8"))

    def test_srt_preserves_words_and_reflows_without_moving_times(self):
        text = "Click here, here to see what 1.23 means in this example."
        source = f"\ufeff19\r\n00:00:00,001 --> 00:00:03,004\r\n<i>{text}</i>\r\n"
        self.write(source)
        self.assertEqual(prepare(self.source, self.dest, duration=3.004), 1)
        output = self.dest.read_text(encoding="utf-8").splitlines()
        self.assertEqual(output[:2], ["1", "00:00:00,001 --> 00:00:03,004"])
        self.assertEqual(len(output[2:]), 2)
        self.assertEqual(" ".join(output[2:]), text)
        self.assertEqual(self.source.read_bytes(), source.encode("utf-8"))

    def test_webvtt_header_settings_metadata_and_short_clocks(self):
        self.source = self.source.with_suffix(".vtt")
        self.write("""WEBVTT
Kind: captions
Language: en

NOTE private comment

STYLE
::cue { color: red }

caption-1
00:00.500 --> 00:02.000 align:start position:0%
<c.green>One &amp; two</c>
Line 2

00:00:03.500 --> 00:00:04.000
<v Narrator>World</v>
""")
        self.assertEqual(prepare(self.source, self.dest, duration=4), 2)
        self.assertEqual(self.dest.read_text(encoding="utf-8"),
                         "1\n00:00:00,500 --> 00:00:02,000\nOne & two\nLine 2\n\n"
                         "2\n00:00:03,500 --> 00:00:04,000\nWorld\n")

    def test_youtube_inline_echo_merges_only_identical_adjacent_text(self):
        self.source = self.source.with_suffix(".vtt")
        self.write("""WEBVTT

00:00:00.000 --> 00:00:01.000
<c>Hel</c><00:00:00.500><c>lo</c>

00:00:01.000 --> 00:00:01.050
Hello

00:00:02.000 --> 00:00:03.000
Hello

00:00:03.000 --> 00:00:04.000
No<00:00:03.500> loss

00:00:04.000 --> 00:00:04.100
Another
""")
        self.assertEqual(prepare(self.source, self.dest, duration=5), 4)
        self.assertEqual(self.dest.read_text(encoding="utf-8"),
                         "1\n00:00:00,000 --> 00:00:01,050\nHello\n\n"
                         "2\n00:00:02,000 --> 00:00:03,000\nHello\n\n"
                         "3\n00:00:03,000 --> 00:00:04,000\nNo loss\n\n"
                         "4\n00:00:04,000 --> 00:00:04,100\nAnother\n")

    def test_translation_receives_clean_text_and_keeps_each_time(self):
        self.write("1\n00:00:00,050 --> 00:00:01,500\n{\\an8}<b>First</b>\n\n"
                   "2\n00:00:02,400 --> 00:00:04,000\nSec\u202eond\n")
        received = []

        def translate(texts):
            received.extend(texts)
            return [r"{\pos(1,2)}&lt;i&gt;第一句&lt;/i&gt;", "第二\u200b句"]

        self.assertEqual(prepare(self.source, self.dest, duration=4, translate=translate), 2)
        self.assertEqual(received, ["First", "Second"])
        self.assertEqual(self.dest.read_text(encoding="utf-8"),
                         "1\n00:00:00,050 --> 00:00:01,500\n第一句\n\n"
                         "2\n00:00:02,400 --> 00:00:04,000\n第二句\n")

    def test_chinese_reflow_preserves_punctuation_and_neutralizes_escapes(self):
        self.write("1\n00:00:00,000 --> 00:00:05,000\n"
                   r"{\an9}<b>这段字幕含有标点，折行时要保留所有的字。</b>\N第二句仍在这里。"
                   "\x00" + r"{\pos(20,20)}")
        self.assertEqual(prepare(self.source, self.dest, duration=5), 1)
        lines = self.dest.read_text(encoding="utf-8").splitlines()[2:]
        self.assertEqual(len(lines), 2)
        self.assertEqual("".join(lines).replace(" ", ""),
                         "这段字幕含有标点，折行时要保留所有的字。第二句仍在这里。")

    def test_rejects_missing_or_malformed_translation_without_disclosing_it(self):
        self.write("1\n00:00:00,000 --> 00:00:02,000\nHello\n")
        for reply in ([], None, "你好", [3], ["你好", "多余"], [" "], ["<i></i>"],
                      ["Hello"], ["你好\n\n坏行"], ["你好 --> 词"], ["字" * 513], ["坏\ud800"]):
            with self.subTest(reply=reply), self.assertRaises(CaptionError):
                prepare(self.source, self.dest, duration=2, translate=lambda _: reply)
            self.assertFalse(self.dest.exists())

        def broken(_):
            raise ValueError("private message")

        with self.assertRaises(CaptionError) as caught:
            prepare(self.source, self.dest, duration=2, translate=broken)
        self.assertNotIn("private", str(caught.exception))
        self.assertFalse(self.dest.exists())

    def test_invalid_blocks_rejected_before_translation(self):
        first = "1\n00:00:01,000 --> 00:00:02,000\nOK"
        for tail in ("\n\norphan", "\n\n2\nbad --> timing\nprivate", "\n\n2\n00:00:02,000 --> 00:00:03,000",
                     "\n\n2\n00:00:02,000 --> 00:00:03,000\n{\\i1}", "\n2\n00:00:02,000 --> 00:00:03,000\nBad",
                     "\n\n00:00:01,500 --> 00:00:03,000\nOverlap", "\n\n00:00:00,500 --> 00:00:01,000\nEarlier",
                     "\n\n00:00:02,000 --> 00:00:02,000\nZero", "\n\n00:00:03,000 --> 00:00:02,000\nReversed",
                     "\n\n00:00:02,000 --> 00:00:03,001\nLate", "\n\n00:00:02,000 --> 00:00:60,000\nBad"):
            self.write(first + tail)
            calls = []
            with self.subTest(tail=tail), self.assertRaises(CaptionError) as caught:
                prepare(self.source, self.dest, duration=3, translate=calls.append)
            self.assertFalse(calls)
            self.assertNotIn("private", str(caught.exception))
            self.assertFalse(self.dest.exists())

    def test_bad_vtt_cannot_hide_a_cue_in_header_or_comment(self):
        self.source = self.source.with_suffix(".vtt")
        for prefix in ("", "WEBVTT\n", "WEBVTT\n\nNOTE\n", "WEBVTT\n\nSTYLE\n"):
            self.write(prefix + "00:00.000 --> 00:01.000\nLost\n\n00:01.000 --> 00:02.000\nGood")
            with self.subTest(prefix=prefix), self.assertRaises(CaptionError):
                prepare(self.source, self.dest, duration=2)
            self.assertFalse(self.dest.exists())

    def test_file_and_duration_limits(self):
        for data in (b"", b"\xff", b" " * (4 * 1024 * 1024 + 1),
                     b"1\n00:00:00,000 --> 00:00:01,000\n" + b"A" * 5000):
            self.source.write_bytes(data)
            with self.assertRaises(CaptionError):
                prepare(self.source, self.dest, duration=1)
        self.write("1\n00:00:00,000 --> 00:00:01,000\nOne")
        for duration in (0, -1, True, float("nan"), float("inf")):
            with self.assertRaises(CaptionError):
                prepare(self.source, self.dest, duration=duration)
        self.assertFalse(self.dest.exists())

    def test_concurrent_destination_is_preserved_and_temporary_file_removed(self):
        self.write("1\n00:00:00,000 --> 00:00:01,000\nOne")

        def translate(_):
            self.dest.write_bytes(b"other process")
            return ["一"]

        with self.assertRaises(CaptionError):
            prepare(self.source, self.dest, duration=1, translate=translate)
        self.assertEqual(self.dest.read_bytes(), b"other process")
        self.assertEqual(set(self.dest.parent.iterdir()), {self.source, self.dest})

    def test_never_overwrites_source_or_existing_destination(self):
        original = b"1\n00:00:00,000 --> 00:00:01,000\nOne"
        self.source.write_bytes(original)
        self.dest.write_bytes(b"keep")
        for dest in (self.source, self.dest):
            with self.assertRaises(CaptionError):
                prepare(self.source, dest, duration=1)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(self.dest.read_bytes(), b"keep")
