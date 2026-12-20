"""Regression tests for the local-only 2026-12-20 batch entry point. GPL-3.0-only."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import app
from modules.queue_store import JobError
from test_local_models import chat_body, model_service


class AppTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.out = self.root / 'output'
        self.video = self.root / 'synthetic-source.mp4'
        self.sub = self.video.with_suffix('.srt')
        self.meta = self.video.with_suffix('.json')
        self.archive = self.out / self.video.with_suffix('.zip').name

    def encode(self):
        subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-n', '-f', 'lavfi', '-i',
                        'color=blue:size=320x180:duration=2', '-f', 'lavfi', '-i', 'sine=duration=2',
                        '-metadata', 'title=internal-sentinel', '-c:v', 'libx264', '-c:a', 'aac',
                        str(self.video)], timeout=30, check=True)

    def run_batch(self, *args, status=0):
        output = io.StringIO()
        with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            result = app.main(['batch', str(self.root), '--out', str(self.out), *args])
        self.assertEqual(result, status, output.getvalue())
        self.assertNotIn(self.video.stem, output.getvalue())
        self.assertNotIn(str(self.root), output.getvalue())

    def test_serve_refuses_existing_work_and_prevents_two_writers(self):
        (self.root / 'unrelated').write_bytes(b'unchanged')
        with self.assertRaises(JobError), app.workspace(self.root):
            self.fail()
        with app.workspace(self.out):
            with self.assertRaises(JobError), app.workspace(self.out):
                self.fail()
        with app.workspace(self.out) as root:
            self.assertEqual(root, self.out)
        self.assertEqual((self.root / 'unrelated').read_bytes(), b'unchanged')

    def test_private_output_and_no_overwrite(self):
        self.video.write_bytes(b'invalid')
        app.private_folder(self.out)
        self.assertFalse(self.out.stat().st_mode & 0o077)
        self.archive.write_bytes(b'keep')
        self.run_batch(status=1)
        self.assertEqual(self.archive.read_bytes(), b'keep')
        with self.assertRaises(JobError):
            app.private_folder(app.SOURCE / 'example-output')

    def test_symlinks_and_ambiguous_captions_rejected(self):
        self.video.symlink_to(self.root / 'missing')
        self.run_batch(status=1)
        self.assertFalse(self.archive.exists())
        self.sub.write_bytes(b'synthetic')
        self.video.with_suffix('.vtt').write_bytes(b'synthetic')
        self.run_batch(status=1)
        self.assertFalse(self.archive.exists())
        with self.assertRaises(JobError), app.source_file(self.video):
            self.fail()

    def test_batch_can_continue_after_error_and_no_implicit_title_from_path(self):
        self.encode()
        (self.root / 'broken.mp4').write_bytes(b'not a video')
        (self.root / 'broken.json').write_text('{"other": 1}', encoding='utf-8')
        self.run_batch(status=1)
        self.assertEqual(list(self.out.iterdir()), [self.archive])
        with zipfile.ZipFile(self.archive) as package:
            self.assertEqual(set(package.namelist()), {'video.mp4', 'cover.jpg', 'metadata.json'})
            self.assertEqual(json.loads(package.read('metadata.json'))['title'], '待复核视频')
            self.assertNotIn(b'internal-sentinel', package.read('video.mp4'))
            self.assertNotIn(self.video.stem.encode(), self.archive.read_bytes())

    def test_generated_audio_to_translated_package_uses_only_local_stubs(self):
        self.encode()
        self.meta.write_text(json.dumps({'title': 'Circle', 'tags': ['Shape'], 'category': '动画'}))
        transcript = b'1\n00:00:00,050 --> 00:00:01,850\nCircle\n'
        def reply(body):
            data = json.loads(json.loads(body)['messages'][1]['content'])
            if 'cues' in data:
                return chat_body({'cues': [{'id': 1, 'text': '圆形'}]})
            return chat_body(dict(title='圆形运动', description='合成片段', tags=['shape', '几何'], category='演示'))

        with model_service(reply) as (port, chat), model_service(lambda _: (200, {}, transcript)) as (speech, audio):
            log = self.root / 'unexpected.log'
            with patch.dict(os.environ, {'FFREPORT': f'file={log}'}):
                self.run_batch('--model-port', str(port), '--model', 'test-chat', '--speech-port', str(speech),
                               '--metadata-ai', '--translate', '--transcribe')
        self.assertFalse(log.exists())
        self.assertEqual(len(audio), 1)
        self.assertEqual(len(chat), 2)
        self.assertTrue(all(self.video.stem.encode() not in r[2] for r in audio + chat))
        with zipfile.ZipFile(self.archive) as package:
            self.assertIn('圆形', package.read('captions.srt').decode())
            self.assertEqual(json.loads(package.read('metadata.json')),
                             dict(title='圆形运动', description='合成片段', tags=['Shape', '几何'], category='动画'))

    def test_no_model_or_invalid_json_fails_without_submitting(self):
        self.video.write_bytes(b'not a video')
        with patch('http.client.HTTPConnection') as connection:
            self.run_batch('--mode', 'soft', '--transcribe', status=1)
            self.meta.write_bytes(b'{broken')
            self.run_batch(status=1)
            self.assertFalse(self.archive.exists())
            connection.assert_not_called()
