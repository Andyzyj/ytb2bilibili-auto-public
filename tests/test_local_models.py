# SPDX-License-Identifier: GPL-3.0-only
# 2026-12-20: Added loopback model client tests with synthetic data.

import io
import json
import shutil
import subprocess
import tempfile
import unittest
import wave
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from modules.local_models import ModelError, draft_metadata, transcribe, translate


@contextmanager
def model_service(reply):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, self.headers, body))
            status, headers, payload = reply(body)
            self.send_response(status)
            for name, value in {"Content-Length": str(len(payload)), **headers}.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield server.server_port, requests
        finally:
            server.shutdown()
            thread.join()


def chat_body(result):
    return 200, {}, json.dumps({
        "choices": [{"message": {"content": json.dumps(result, ensure_ascii=False)}}],
    }, ensure_ascii=False).encode()


class LocalChatTests(unittest.TestCase):
    def test_translate_batches_and_restores_input_order(self):
        def reply(body):
            chat = json.loads(body)
            cues = json.loads(chat["messages"][1]["content"])["cues"]
            return chat_body({"cues": [
                {"id": cue["id"], "text": f"字幕 {cue['id']}"} for cue in reversed(cues)
            ]})

        inputs = ["A synthetic cue."] * 33
        inputs[0] = "A" * 1_999
        with model_service(reply) as (port, requests):
            with patch.dict("os.environ", {"HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""}):
                translated = translate(inputs, port=port, model="test-chat")
        self.assertEqual(translated, [f"字幕 {index}" for index in range(1, 34)])
        self.assertEqual(len(requests), 3)
        for route, headers, body in requests:
            self.assertEqual(route, "/v1/chat/completions")
            self.assertNotIn("Authorization", headers)
            self.assertEqual(json.loads(body)["model"], "test-chat")

    def test_rejects_incomplete_duplicate_and_unknown_cue_ids(self):
        for ids in ([1], [1, 1], [1, 3], [True, 2]):
            with self.subTest(ids=ids), model_service(lambda _: chat_body({
                "cues": [{"id": index, "text": "模型返回的文本"} for index in ids],
            })) as (port, _):
                with self.assertRaisesRegex(ModelError, "^本地模型返回的内容格式不正确。$"):
                    translate(["First", "Second"], port=port, model="test-chat")

    def test_redirect_is_rejected_without_disclosing_the_response(self):
        with model_service(lambda _: (302, {"Location": "/other"}, b"private response")) as (port, requests):
            with self.assertRaisesRegex(ModelError, "^本地模型服务拒绝了请求。$"):
                translate(["A cue"], port=port, model="test-chat")
        self.assertEqual([route for route, _, _ in requests], ["/v1/chat/completions"])

    def test_model_response_is_bounded(self):
        with model_service(lambda _: (200, {}, b"x" * (2 * 1024 * 1024 + 1))) as (port, _):
            with self.assertRaisesRegex(ModelError, "^本地模型响应超过大小限制。$"):
                translate(["A cue"], port=port, model="test-chat")

    def test_transport_rejects_truncated_response_even_with_valid_json(self):
        status, _, payload = chat_body({"cues": [{"id": 1, "text": "翻译"}]})
        headers = {"Content-Length": str(len(payload) + 1)}
        with model_service(lambda _: (status, headers, payload)) as (port, _):
            with self.assertRaisesRegex(ModelError, "^本地模型响应不完整。$"):
                translate(["A cue"], port=port, model="test-chat")

    def test_draft_metadata_only_sends_source_title_and_description(self):
        draft = {"title": "示例标题", "description": "示例简介", "tags": ["示例"], "category": "知识"}
        with model_service(lambda _: chat_body(draft)) as (port, requests):
            result = draft_metadata("A title", "A description", port=port, model="test-chat")
        self.assertEqual(result, draft)
        self.assertEqual(len(requests), 1)
        user = json.loads(requests[0][2])["messages"][1]
        self.assertEqual(json.loads(user["content"]), {"title": "A title", "description": "A description"})

    def test_metadata_rejects_each_output_limit_and_extra_fields(self):
        draft = {"title": "示例标题", "description": "示例简介", "tags": ["示例"], "category": "知识"}
        for field, value in (
            ("title", "题" * 81), ("description", "文" * 2_001), ("tags", ["样例"] * 13),
            ("tags", ["签" * 21]), ("category", "类" * 31), ("extra", "意外字段"),
        ):
            with self.subTest(field=field), model_service(lambda _: chat_body({**draft, field: value})) as (port, _):
                with self.assertRaises(ModelError):
                    draft_metadata("A title", "", port=port, model="test-chat")

    def test_invalid_ports_and_empty_cues_do_not_connect(self):
        with patch("http.client.HTTPConnection") as connect:
            for port in (False, "1234", 0, 65536):
                with self.subTest(port=port), self.assertRaises(ModelError):
                    translate(["A cue"], port=port, model="test-chat")
            self.assertEqual(translate([], port=8080, model="test-chat"), [])
        connect.assert_not_called()


@unittest.skipUnless(shutil.which("ffmpeg"), "local FFmpeg required")
class LocalTranscriptionTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.video = Path(directory) / "synthetic file ; [sample].mp4"
        self.dest = Path(directory) / "transcript.srt"
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
             "-ac", "2", "-c:a", "aac", "-f", "mp4", str(self.video)],
            check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )

    def test_extracts_and_uploads_only_wav_to_loopback(self):
        content = "1\r\n00:00:00,000 --> 00:00:01,000\r\n测试字幕\r\n"
        with model_service(lambda _: (200, {}, content.encode("utf-8-sig"))) as (port, requests):
            transcribe(self.video, self.dest, port=port)
        self.assertEqual(self.dest.read_bytes(), content.replace("\r\n", "\n").encode("utf-8"))
        route, headers, body = requests[0]
        self.assertEqual(route, "/v1/audio/transcriptions")
        self.assertNotIn("Authorization", headers)
        self.assertNotIn(self.video.name.encode(), body)
        multipart = BytesParser(policy=policy.default).parsebytes(
            f'Content-Type: {headers["Content-Type"]}\r\n\r\n'.encode() + body,
        )
        parts = {part.get_param("name", header="Content-Disposition"): part for part in multipart.iter_parts()}
        self.assertEqual(parts["model"].get_payload(decode=True), b"large-v3-turbo")
        self.assertEqual(parts["response_format"].get_payload(decode=True), b"srt")
        self.assertEqual(parts["file"].get_filename(), "audio.wav")
        with wave.open(io.BytesIO(parts["file"].get_payload(decode=True)), "rb") as audio:
            self.assertEqual((audio.getframerate(), audio.getnchannels(), audio.getsampwidth()), (16000, 1, 2))
            self.assertGreater(audio.getnframes(), 16_000)

    def test_rejects_over_limit_before_connecting(self):
        with patch("modules.local_models._MAX_AUDIO_SECONDS", 1), patch("http.client.HTTPConnection") as connect:
            with self.assertRaisesRegex(ModelError, "^待转写音频超过 1 秒。$"):
                transcribe(self.video, self.dest, port=8080)
        connect.assert_not_called()
        self.assertFalse(self.dest.exists())

    def test_rejects_malformed_srt_without_writing(self):
        with model_service(lambda _: (200, {}, b'{"private":"service output"}')) as (port, _):
            with self.assertRaisesRegex(ModelError, "^本地转写服务返回的字幕格式不正确。$"):
                transcribe(self.video, self.dest, port=port)
        self.assertFalse(self.dest.exists())

    def test_rejects_renamed_non_mp4_input_before_connecting(self):
        with wave.open(str(self.video), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\0" * 3200)
        with patch("http.client.HTTPConnection") as connect:
            with self.assertRaisesRegex(ModelError, "^无法从本地 MP4 提取音频。$"):
                transcribe(self.video, self.dest, port=8080)
        connect.assert_not_called()
        self.assertFalse(self.dest.exists())

    def test_existing_destination_is_preserved(self):
        self.dest.write_bytes(b"existing file")
        with patch("http.client.HTTPConnection") as connect:
            with self.assertRaisesRegex(ModelError, "^字幕目标文件已存在。$"):
                transcribe(self.video, self.dest, port=8080)
        connect.assert_not_called()
        self.assertEqual(self.dest.read_bytes(), b"existing file")


if __name__ == "__main__":
    unittest.main()
