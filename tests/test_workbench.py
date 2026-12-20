"""Exercise the loopback workbench using only generated local fixtures."""

import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile

from modules.queue_store import Queue
from modules.workbench import Workbench


CAPTIONS = "1\n00:00:00,250 --> 00:00:00,750\n合成字幕\n".encode()


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "jobs"
        self.root.mkdir()
        self.addCleanup(self.stop_workbench)
        self.server = None
        self.start_workbench()

    def start_workbench(self):
        self.jobs = Queue(os.path.relpath(self.root))
        self.server = Workbench(0, self.jobs)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def stop_workbench(self):
        if self.server is not None:
            self.server.shutdown()
            self.thread.join()
            self.server.server_close()
            self.jobs.close()
            self.server = None

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def request(self, method, path, expected, *, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            data = response.read()
            self.assertEqual(response.status, expected, data[:200])
            return response.headers, data
        finally:
            connection.close()

    def api(self, path, data=None, *, expected=200):
        headers = {"X-Y2A": "1"}
        if data is None:
            method, body = "GET", None
        else:
            method = "POST"
            binary = isinstance(data, bytes)
            body = data if binary else json.dumps(data).encode()
            headers["Origin"] = self.origin
            headers["Content-Type"] = "application/octet-stream" if binary else "application/json"
        _, payload = self.request(method, self.server.prefix + "api/" + path,
                                  expected, body=body, headers=headers)
        result = json.loads(payload)
        if expected >= 400:
            self.assertTrue(result["error"])
        return result

    def job(self, key):
        return next(job for job in self.api("state")["jobs"] if job["id"] == key)

    def wait_for_job(self, key, status):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            job = self.job(key)
            if job["status"] in {"ready", "failed"}:
                self.assertEqual(job["status"], status, job["error"])
                return job
            time.sleep(0.02)
        self.fail(f"Job did not reach {status}")

    def make_video(self):
        output = self.root.parent / "generated.mp4"
        env = os.environ.copy()
        env.pop("FFREPORT", None)
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
            "color=blue:s=160x90:r=12:d=1", "-c:v", "libx264", output.name,
        ], cwd=output.parent, env=env, check=True, timeout=15)
        return output.read_bytes()

    def test_http_rejects_requests_outside_local_workbench(self):
        prefix = self.server.prefix
        api = {"X-Y2A": "1"}
        form = {**api, "Content-Type": "application/json"}
        cases = (
            ("unqualified address", "GET", "/api/state", api),
            ("wrong capability", "GET", "/invalid/api/state", api),
            ("missing API header", "GET", prefix + "api/state", {}),
            ("wrong host", "GET", prefix + "api/state", {**api, "Host": "localhost"}),
            ("wrong origin", "POST", prefix + "api/jobs", {**form, "Origin": "null"}),
            ("missing origin", "POST", prefix + "api/jobs", form),
            ("cross-site fetch", "GET", prefix, {"Sec-Fetch-Site": "cross-site"}),
            ("transfer encoding", "GET", prefix + "api/state", {**api, "Transfer-Encoding": "chunked"}),
        )
        for label, method, path, headers in cases:
            with self.subTest(label=label):
                body = b'{"title":"Synthetic"}' if method == "POST" else None
                self.request(method, path, 403, body=body, headers=headers)
        self.assertEqual(self.api("state")["jobs"], [])

        headers, _ = self.request("GET", prefix, 200)
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.request("GET", prefix + "static/workbench.js", 200)
        self.request("GET", prefix + "static/workbench.css", 200)

    def test_http_rejects_unlisted_asset_and_traversal_routes(self):
        key = self.api("jobs", {"title": "合成数据"}, expected=201)["id"]
        for path in (
            "static/../index.html",
            "static/%2e%2e/index.html",
            f"files/{key}/../video.mp4",
            f"files/{key}/job.json",
            f"files/{key}/input.mp4",
        ):
            with self.subTest(route=path):
                self.request("GET", self.server.prefix + path, 404)

    def test_http_rejects_invalid_metadata_and_forms(self):
        cases = (
            ("missing title", {}),
            ("control character", {"title": "Test\x00Title"}),
            ("invalid Unicode", {"title": "Test\ud800Title"}),
            ("title limit", {"title": "A" * 81}),
            ("description limit", {"title": "Test", "description": "A" * 2001}),
            ("tag count", {"title": "Test", "tags": ["test"] * 13}),
            ("tag length", {"title": "Test", "tags": ["A" * 21]}),
            ("tag item type", {"title": "Test", "tags": [1]}),
            ("category limit", {"title": "Test", "category": "A" * 31}),
            ("unknown field", {"title": "Test", "unexpected": True}),
            ("flag type", {"title": "Test", "metadata_ai": 1}),
            ("unknown mode", {"title": "Test", "mode": "unknown"}),
        )
        for label, data in cases:
            with self.subTest(case=label):
                self.api("jobs", data, expected=400)

        path = self.server.prefix + "api/jobs"
        headers = {"X-Y2A": "1", "Origin": self.origin, "Content-Type": "application/json"}
        for body in (b"{", b"[]", b" " * 32769):
            with self.subTest(body_length=len(body)):
                self.request("POST", path, 400, body=body, headers=headers)
        self.api("jobs", b'{"title": "Test"}', expected=400)
        self.assertEqual(self.api("state")["jobs"], [])

    def test_http_processes_edits_previews_and_exports_across_restart(self):
        key = self.api("jobs", {"title": "合成草稿", "mode": "soft"}, expected=201)["id"]
        actions = f"jobs/{key}/"
        assets = f"files/{key}/"
        self.assertEqual(self.job(key)["status"], "draft")
        self.api(actions + "start", {}, expected=400)
        self.api(actions + "input.mp4", self.make_video())
        self.api(actions + "input.mp4", b"replacement", expected=400)
        self.api(actions + "start", {}, expected=400)
        self.api(actions + "input.srt", CAPTIONS)
        self.api(actions + "input.vtt", b"WEBVTT\n\n", expected=400)
        self.api(actions + "start", {})
        job = self.wait_for_job(key, "ready")
        self.assertEqual((job["width"], job["height"], job["duration"]), (160, 90, 1.0))

        self.api(actions + "edit", {"title": "bad", "mode": "none"}, expected=400)
        self.assertEqual(self.job(key)["title"], "合成草稿")
        edited = {"title": "合成成片", "description": "样片一\n用于测试",
                  "tags": ["Synthetic", "synthetic", " 测试 "], "category": "示例"}
        saved = self.api(actions + "edit", edited)
        edited["tags"] = ["Synthetic", "测试"]
        self.assertEqual(saved, {"ok": True, "metadata": edited})
        self.assertEqual(self.job(key)["title"], edited["title"])

        video_path = self.server.prefix + assets + "video.mp4"
        headers, video = self.request("GET", video_path, 200)
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(video[4:8], b"ftyp")
        headers, empty = self.request("HEAD", video_path, 200)
        self.assertEqual((int(headers["Content-Length"]), empty), (len(video), b""))
        for value, start, end in (("bytes=4-15", 4, 15), ("bytes=16-", 16, len(video) - 1)):
            headers, fragment = self.request("GET", video_path, 206, headers={"Range": value})
            self.assertEqual(headers["Content-Range"], f"bytes {start}-{end}/{len(video)}")
            self.assertEqual(fragment, video[start:end + 1])
        headers, _ = self.request("GET", video_path, 416, headers={"Range": f"bytes={len(video)}-"})
        self.assertEqual(headers["Content-Range"], f"bytes */{len(video)}")

        prefix = self.server.prefix
        _, cover = self.request("GET", prefix + assets + "cover.jpg", 200)
        self.assertTrue(cover.startswith(b"\xff\xd8"))
        _, captions = self.request("GET", prefix + assets + "captions.srt", 200)
        self.assertIn("合成字幕".encode(), captions)
        headers, data = self.request("GET", prefix + assets + "submission.zip", 200)
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="submission.zip"')
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            self.assertCountEqual(bundle.namelist(), ["video.mp4", "cover.jpg", "captions.srt", "metadata.json"])
            self.assertEqual(bundle.read("video.mp4"), video)
            self.assertEqual(bundle.read("cover.jpg"), cover)
            self.assertEqual(bundle.read("captions.srt"), captions)
            self.assertEqual(json.loads(bundle.read("metadata.json")), edited)

        self.stop_workbench()
        self.start_workbench()
        self.request("GET", video_path, 403)
        self.assertEqual(self.job(key)["status"], "ready")
        _, reopened = self.request("GET", self.server.prefix + assets + "submission.zip", 200)
        self.assertEqual(reopened, data)

    def test_restart_marks_interrupted_jobs_failed_and_allows_local_retry(self):
        interrupted = {}
        marker = b"synthetic-invalid-video"
        for status in ("queued", "running"):
            key = self.api("jobs", {"title": "合成任务"}, expected=201)["id"]
            self.api(f"jobs/{key}/input.mp4", marker)
            interrupted[status] = key
        self.stop_workbench()

        # Seed persisted snapshots of an exit before either worker finished.
        for status, key in interrupted.items():
            record = self.root / key / "job.json"
            job = json.loads(record.read_text(encoding="utf-8"))
            job["status"] = status
            record.write_text(json.dumps(job), encoding="utf-8")

        self.start_workbench()
        for status, key in interrupted.items():
            with self.subTest(status_before_restart=status):
                job = self.job(key)
                self.assertEqual(job["status"], "failed")
                self.assertTrue(job["error"])
                self.api(f"jobs/{key}/start", {})
                failed = self.wait_for_job(key, "failed")
                self.assertNotEqual(failed["error"], job["error"])
                self.assertNotIn(marker.decode(), failed["error"])
                self.assertNotIn(str(self.root), failed["error"])
                self.request("GET", self.server.prefix + f"files/{key}/submission.zip", 400)
