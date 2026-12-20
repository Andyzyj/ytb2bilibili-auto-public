# SPDX-License-Identifier: GPL-3.0-only
# Local HTTP workbench added 2026-12-20.
"""Loopback UI for one local user. No platform authentication or upload endpoints."""
import hmac
import json
import re
import secrets
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .queue_store import JobError, Queue, SIZES, copy_stream, write_zip

STATIC = Path(__file__).resolve().parent.parent / 'static'
PAGES = {'': ('index.html', 'text/html; charset=utf-8'),
         'static/workbench.css': ('workbench.css', 'text/css; charset=utf-8'),
         'static/workbench.js': ('workbench.js', 'text/javascript; charset=utf-8')}
TYPES = {'video.mp4': 'video/mp4', 'cover.jpg': 'image/jpeg',
         'captions.srt': 'application/x-subrip', 'submission.zip': 'application/zip'}


class Workbench(ThreadingHTTPServer):
    def __init__(self, port, jobs: Queue):
        self.jobs = jobs
        self.prefix = '/' + secrets.token_urlsafe(32) + '/'
        super().__init__(('127.0.0.1', port), Handler)
        self.host = '127.0.0.1:' + str(self.server_port)
        self.url = 'http://' + self.host + self.prefix

    def handle_error(self, request, client_address):
        # In particular, don't log paths from a disconnected media player.
        pass


class Handler(BaseHTTPRequestHandler):
    timeout = 45
    server_version = 'Y2A'
    sys_version = ''

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.close_connection = True
        self._json({'error': '请求无效。'}, code)

    def end_headers(self):
        self.send_header('Cache-Control', 'private, no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy',
                         "default-src 'self'; object-src 'none'; base-uri 'none'; "
                         "frame-ancestors 'none'; form-action 'none'")
        super().end_headers()

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _guard(self):
        host = self.server.host
        prefix = self.server.prefix
        if (self.headers.get_all('Host') != [host] or not self.path.isascii()
                or not hmac.compare_digest(self.path[:len(prefix)], prefix)
                or self.headers.get('Sec-Fetch-Site', 'none') not in ('none', 'same-origin')
                or 'Transfer-Encoding' in self.headers):
            return None
        path = self.path[len(prefix):]
        if path.startswith('api/') and self.headers.get('X-Y2A') != '1':
            return None
        origins = self.headers.get_all('Origin')
        if origins is not None or self.command == 'POST':
            if origins != ['http://' + host]:
                return None
        return path

    def _data(self, size):
        if size > 32768 or self.headers.get_content_type() != 'application/json':
            raise JobError('需要 JSON 表单。')
        try:
            val = json.loads(self.rfile.read(size).decode('utf-8'))
        except (UnicodeError, ValueError, RecursionError):
            raise JobError('表单解析失败。') from None
        if not isinstance(val, dict):
            raise JobError('表单格式错误。')
        return val

    def _post(self, path):
        jobs = self.server.jobs
        length = self.headers.get_all('Content-Length', [])
        if len(length) != 1 or not re.fullmatch('[0-9]{1,10}', length[0]):
            raise JobError('请求长度无效。')
        size = int(length[0])
        if path == 'api/jobs':
            return self._json({'id': jobs.create(self._data(size))}, 201)
        match = re.fullmatch(r'api/jobs/([a-f0-9]{32})/([a-z0-9.]+)', path)
        if not match:
            return self._json({'error': '地址无效。'}, 404)
        key, action = match.groups()
        if action in SIZES:
            jobs.attach(key, action, self.rfile, size)
        elif action == 'edit':
            return self._json({'ok': True, 'metadata': jobs.edit(key, self._data(size))})
        elif action == 'start' and not self._data(size):
            jobs.start(key)
        else:
            raise JobError('操作无效。')
        self._json({'ok': True})

    def _file(self, handle, mime, name=None):
        length = handle.seek(0, 2)
        start, end, partial = 0, length - 1, False
        if name == 'video.mp4' and 'Range' in self.headers:
            match = re.fullmatch(r'bytes=([0-9]{1,16})-([0-9]{0,16})', self.headers['Range'])
            if match:
                start = int(match[1])
                if match[2]:
                    end = min(end, int(match[2]))
            if not match or start > end:
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{length}')
                self.end_headers()
                return
            partial = True
        self.send_response(206 if partial else 200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(end - start + 1))
        if name == 'video.mp4':
            self.send_header('Accept-Ranges', 'bytes')
        if partial:
            self.send_header('Content-Range', f'bytes {start}-{end}/{length}')
        if name in ('submission.zip', 'captions.srt'):
            self.send_header('Content-Disposition', f'attachment; filename="{name}"')
        self.end_headers()
        if self.command != 'HEAD':
            handle.seek(start)
            copy_stream(handle, self.wfile, end-start+1)

    def _get(self, path):
        if path == 'LICENSE':
            with (STATIC.parent / 'LICENSE').open('rb') as stream:
                return self._file(stream, 'text/plain; charset=utf-8')
        if path in PAGES:
            file, mime = PAGES[path]
            with (STATIC / file).open('rb') as stream:
                return self._file(stream, mime)
        if path == 'api/state':
            return self._json(self.server.jobs.state())
        match = re.fullmatch(r'files/([a-f0-9]{32})/([a-z0-9.]+)', path)
        if not match or match[2] not in TYPES:
            return self._json({'error': '文件不存在。'}, 404)
        key, name = match.groups()
        folder, job = self.server.jobs.result(key)
        if name == 'submission.zip':
            with tempfile.TemporaryFile(dir=folder) as f:
                write_zip(folder, job, f)
                return self._file(f, TYPES[name], name)
        asset = folder / name
        if asset.is_symlink() or not asset.is_file():
            return self._json({'error': '文件不存在。'}, 404)
        with asset.open('rb') as stream:
            self._file(stream, TYPES[name], name)

    def _dispatch(self):
        path = self._guard()
        if path is None:
            return self._json({'error': '请使用当前工作台的本机地址。'}, 403)
        try:
            if self.command == 'POST':
                return self._post(path)
            self._get(path)
        except JobError as exc:
            self._json({'error': str(exc)}, 400)
        except (TimeoutError, ConnectionError):
            return
        except OSError:
            self._json({'error': '无法读写本地文件。'}, 500)

    do_HEAD = do_GET = do_POST = _dispatch
