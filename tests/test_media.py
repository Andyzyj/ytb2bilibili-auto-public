"""Offline integration tests. All media is synthesized in temporary directories."""
import json
import math
import os
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from modules.media import MediaError, probe_duration, render


class MediaTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="private-local '[],: ")
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.source = self.work / "input.mp4"
        self.captions = self.work / "captions.srt"
        self.captions.write_text(
            "1\n00:00:00,250 --> 00:00:00,750\n本地字幕\nLocal captions\n", encoding="utf-8"
        )

    def ffmpeg(self, *args):
        return subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", *args], cwd=self.work
        )

    def video(self, *, audio=False, options=()):
        inputs = ["-f", "lavfi", "-i", "color=black:s=320x180:r=20:d=1"]
        if audio:
            inputs += ["-f", "lavfi", "-i", "sine=frequency=400:duration=1", "-c:a", "aac"]
        self.ffmpeg(*inputs, *options, "-c:v", "libx264", "input.mp4")

    def info(self, name="video.mp4"):
        return json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-of", "json", "-show_streams",
            "-show_format", "-show_chapters", name,
        ], cwd=self.work))

    def music(self):
        self.ffmpeg("-f", "lavfi", "-i", "sine=frequency=1200:duration=0.2",
                    "-c:a", "libmp3lame", "music.mp3")

    def test_none_strips_source_metadata_and_chapters_and_keeps_midpoint(self):
        self.captions.write_text("malformed", encoding="utf-8")
        (self.work / "chapters.txt").write_text(
            ";FFMETADATA1\ntitle=private-title\nlocation=+34.5000+032.2000/\n"
            "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=950\ntitle=private-chapter\n",
            encoding="utf-8",
        )
        self.video(options=(
            "-i", "chapters.txt", "-map_metadata", "1", "-map_chapters", "1",
            "-metadata:s:v", "handler_name=private-handler",
            "-vf", "drawbox=color=white:t=fill:enable='eq(n,10)'",
        ))
        before = self.info("input.mp4")
        self.assertIn("location", before["format"]["tags"])
        self.assertTrue(before["chapters"])
        self.assertEqual(probe_duration(self.source), 1.0)
        self.assertEqual(render(self.work, mode="none"), {"duration": 1, "width": 320, "height": 180})
        after = self.info()
        self.assertEqual([s["codec_name"] for s in after["streams"]], ["h264"])
        self.assertEqual(after["chapters"], [])
        self.assertNotIn("private-", json.dumps(after))
        self.assertNotIn("location", after["format"]["tags"])
        cover = self.ffmpeg("-i", "cover.jpg", "-pix_fmt", "gray", "-f", "rawvideo", "-")
        self.assertEqual(len(cover), 320 * 180)
        self.assertGreater(min(cover), 235)
        self.assertEqual(before, self.info("input.mp4"))

    def test_single_frame_video_gets_a_cover(self):
        self.video(options=("-frames:v", "1"))
        render(self.work, mode="none")
        self.assertEqual(self.info("cover.jpg")["streams"][0]["codec_name"], "mjpeg")

    def test_soft_subtitles_and_looped_music_mix_both_tones(self):
        self.video(audio=True)
        self.music()
        render(self.work, mode="soft", gain=0.5)
        info = self.info()
        self.assertEqual([s["codec_name"] for s in info["streams"]], ["h264", "aac", "mov_text"])
        subtitles = self.ffmpeg("-i", "video.mp4", "-map", "0:s:0", "-f", "srt", "-")
        self.assertIn("本地字幕\nLocal captions", subtitles.decode().replace("\r", ""))
        # Both tones must still be audible after the first 0.2 s music loop.
        pcm = self.ffmpeg("-ss", "0.5", "-i", "video.mp4", "-t", "0.1",
                          "-ar", "8000", "-ac", "1", "-f", "s16le", "-")
        samples = struct.unpack("<800h", pcm)
        for frequency in (400, 1200):
            angle = math.tau * frequency / 8000
            sine = sum(v * math.sin(angle * i) for i, v in enumerate(samples))
            cosine = sum(v * math.cos(angle * i) for i, v in enumerate(samples))
            self.assertGreater(math.hypot(sine, cosine) / len(samples), 100)

    def test_music_without_original_audio(self):
        self.video()
        self.music()
        render(self.work, mode="none")
        audio = self.info()["streams"][1]
        self.assertEqual(audio["codec_name"], "aac")
        self.assertAlmostEqual(float(audio["duration"]), 1.0, delta=0.05)

    def test_audio_without_music(self):
        self.video(audio=True)
        render(self.work, mode="soft")
        self.assertEqual([s["codec_name"] for s in self.info()["streams"]],
                         ["h264", "aac", "mov_text"])

    def test_burn_changes_pixels_only_during_cue(self):
        self.video()
        if b" subtitles " not in self.ffmpeg("-filters"):
            with self.assertRaisesRegex(MediaError, "libass"):
                render(self.work, mode="burn")
            self.assertFalse((self.work / "cover.jpg").exists())
            self.skipTest("FFmpeg lacks subtitles/libass. Verified explicit failure.")
        render(self.work, mode="burn")
        self.assertEqual([s["codec_type"] for s in self.info()["streams"]], ["video"])
        for position, visible in (("0.1", False), ("0.5", True), ("0.9", False)):
            frame = self.ffmpeg("-ss", position, "-i", "video.mp4", "-frames:v", "1",
                                "-pix_fmt", "gray", "-f", "rawvideo", "-")
            self.assertEqual(max(frame) > 100, visible)

    def test_refuse_existing_outputs(self):
        self.video()
        for name in ("cover.jpg", "video.mp4"):
            path = self.work / name
            path.write_bytes(b"original")
            with self.assertRaises(MediaError):
                render(self.work, mode="none")
            self.assertEqual(path.read_bytes(), b"original")
            path.unlink()

    def test_reject_wrong_inputs_without_exposing_paths_or_content(self):
        self.source.write_bytes(b"#EXTM3U\nprivate-file\n")
        with self.assertRaises(MediaError) as caught:
            probe_duration(self.source)
        self.assertNotIn("private", str(caught.exception))
        self.source.unlink()
        self.video()
        with patch.dict(os.environ, {"PATH": ""}):
            with self.assertRaisesRegex(MediaError, "ffprobe") as caught:
                probe_duration(self.source)
        self.assertNotIn("private", str(caught.exception))
        for value in (float("nan"), 1.1, -1):
            with self.assertRaises(MediaError):
                render(self.work, mode="none", gain=value)
        with self.assertRaises(MediaError):
            render(self.work, mode="other")
        self.captions.write_text("#EXTM3U\nprivate-file\n", encoding="utf-8")
        for mode in ("burn", "soft"):
            with self.assertRaises(MediaError):
                render(self.work, mode=mode)
        (self.work / "music.mp3").write_bytes(b"private-corrupt-audio")
        with self.assertRaises(MediaError) as caught:
            render(self.work, mode="none")
        self.assertNotIn("private", str(caught.exception))

    def test_reject_audio_only_and_tagged_hdr(self):
        self.ffmpeg("-f", "lavfi", "-i", "sine=duration=0.5", "-c:a", "aac", "input.mp4")
        with self.assertRaises(MediaError):
            probe_duration(self.source)
        self.source.unlink()
        self.video(options=("-x264-params", "transfer=smpte2084"))
        with self.assertRaisesRegex(MediaError, "HDR"):
            probe_duration(self.source)
