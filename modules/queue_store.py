"""Y2A-Auto, 2026-12-20. Local queue, checkpoints and export only. GPL-3.0."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from . import captions, local_models, media
from .tag_presets import merge_tags
from .upload_title import format_upload_title

MIB = 1024 * 1024
SIZES = {'input.mp4': 2048*MIB, 'input.srt': 2*MIB, 'input.vtt': 2*MIB, 'music.mp3': 128*MIB}
META = ('title', 'description', 'tags', 'category')
FLAGS = ('transcribe', 'translate', 'metadata_ai')
DELIVERY = ('video.mp4', 'cover.jpg', 'captions.srt')


class JobError(ValueError):
    """Only safe messages for the local UI."""


@dataclass(frozen=True)
class Models:
    port: int | None = None
    model: str = ''
    speech_port: int | None = None

    def check(self, job):
        if (job['metadata_ai'] or job['translate']) and not (self.port and self.model):
            raise JobError('请先在启动时指定本机翻译模型和端口。')
        if job['transcribe'] and not self.speech_port:
            raise JobError('请先在启动时指定本机语音服务端口。')


def has_burn_filter():
    try:
        info = subprocess.run(['ffmpeg', '-hide_banner', '-filters'], capture_output=True,
                              timeout=10, check=True, text=True,
                              env={k: v for k, v in os.environ.items() if k != 'FFREPORT'})
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return False
    return bool(re.search(r'\bsubtitles\s+V->V', info.stdout))


def _text(value, limit, multiline=False):
    if not isinstance(value, str) or len(value) > limit:
        raise JobError(f'文本格式错误或超过 {limit} 字。')
    value = value.replace('\r\n', '\n').strip()
    for ch in value:
        if (ord(ch) < 32 and not (multiline and ch == '\n')) or 0xd800 <= ord(ch) <= 0xdfff:
            raise JobError('请移除控制字符或无效字符。')
    return value


def normalize_metadata(data):
    if not isinstance(data, dict) or set(data) - set(META):
        raise JobError('稿件字段无效。')
    title = _text(data.get('title'), 80)
    if not title:
        raise JobError('请填写视频标题。')
    tags = data.get('tags', [])
    if not isinstance(tags, list) or len(tags) > 12:
        raise JobError('最多填写 12 个标签。')
    return dict(title=format_upload_title(title, '', 80),
                description=_text(data.get('description', ''), 2000, True),
                category=_text(data.get('category', ''), 30),
                tags=merge_tags([], [_text(v, 20) for v in tags], limit=12))


def options(data):
    if not isinstance(data, dict) or set(data) - set((*META, *FLAGS, 'mode')):
        raise JobError('任务选项无效。')
    fields = normalize_metadata({k: data[k] for k in META if k in data})
    mode = data.get('mode', 'none')
    if mode not in ('none', 'burn', 'soft'):
        raise JobError('字幕模式无效。')
    fields['mode'] = mode
    for key in FLAGS:
        v = data.get(key, False)
        if type(v) is not bool:
            raise JobError('任务开关无效。')
        fields[key] = v
    if mode == 'none' and (fields['translate'] or fields['transcribe']):
        raise JobError('请先选择字幕模式。')
    return fields


def copy_stream(stream, output, size):
    if size <= 0:
        raise JobError('文件不能为空。')
    while size:
        chunk = stream.read(min(size, MIB))
        if not chunk:
            raise JobError('文件传输中断，请重新导入。')
        output.write(chunk)
        size -= len(chunk)


def _write_record(folder, job):
    with tempfile.NamedTemporaryFile(dir=folder, mode='w', encoding='utf-8', delete=False) as f:
        json.dump(job, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, folder / 'job.json')


def _regular(path):
    return path.is_file() and not path.is_symlink()


def _manifest(job):
    return {key: job[key] for key in META}


def write_zip(folder, job, output):
    with zipfile.ZipFile(output, mode='w', allowZip64=True) as bundle:
        for name in DELIVERY:
            if name == 'captions.srt' and job['mode'] == 'none':
                continue
            source = folder / name
            if not _regular(source):
                raise JobError('成片文件缺失。')
            # Fixed names and timestamps keep personal filesystem metadata out of the package.
            with source.open('rb') as inp, bundle.open(zipfile.ZipInfo(name), 'w', force_zip64=True) as dest:
                shutil.copyfileobj(inp, dest, MIB)
        payload = json.dumps(_manifest(job), ensure_ascii=False, indent=2) + '\n'
        bundle.writestr(zipfile.ZipInfo('metadata.json'), payload.encode('utf-8'))


def process(work, job, models, progress):
    models.check(job)
    progress('检查视频')
    duration = media.probe_duration(work / 'input.mp4')
    updated = _manifest(job)
    if job['metadata_ai']:
        progress('整理标题与简介')
        result = local_models.draft_metadata(job['title'], job['description'],
                                             port=models.port, model=models.model)
        updated = normalize_metadata(result)
        updated['tags'] = merge_tags(job['tags'], updated['tags'], limit=12)
        if job['category']:
            updated['category'] = job['category']
    if job['mode'] != 'none':
        source = work / 'input.srt'
        if job['transcribe']:
            progress('本机语音识别')
            local_models.transcribe(work / 'input.mp4', source, port=models.speech_port)
        elif not source.exists():
            source = work / 'input.vtt'
        translator = None
        if job['translate']:
            translator = partial(local_models.translate, port=models.port, model=models.model)
        progress('翻译与检查字幕' if translator else '校验并排版字幕')
        captions.prepare(source, work / 'captions.srt', duration=duration, translate=translator)
    progress('生成成片与封面')
    info = media.render(work, mode=job['mode'])
    return {**updated, **{k: info[k] for k in ('duration', 'width', 'height')}}


class Queue:
    """A single worker owns processing. Browser requests only mutate drafts and metadata."""

    def __init__(self, root, models=Models()):
        self.root = Path(root).resolve(strict=True)
        self.models = models
        self.can_burn = has_burn_filter()
        self.lock = threading.RLock()
        self.busy = set()
        self.jobs = {}
        self.executor = ThreadPoolExecutor(max_workers=1)
        for folder in self.root.iterdir():
            if folder.is_symlink() or not re.fullmatch(r'[0-9a-f]{32}', folder.name):
                continue
            record = folder / 'job.json'
            if not _regular(record):
                continue
            job = json.loads(record.read_text(encoding='utf-8'))
            if job['id'] != folder.name:
                raise JobError('本机任务记录与目录不匹配。')
            self.jobs[folder.name] = job
            if job['status'] in ('running', 'queued'):
                self._change(folder.name, status='failed', error='处理因退出中断，请重试。', stage='已中断')

    def _change(self, key, **patch):
        with self.lock:
            new = {**self.get(key), **patch}
            _write_record(self.root / key, new)
            self.jobs[key] = new
            return new

    def get(self, key):
        with self.lock:
            if key not in self.jobs:
                raise JobError('找不到任务。')
            return self.jobs[key].copy()

    def state(self):
        with self.lock:
            jobs = [{k: v for k, v in job.items() if k != 'result'} for job in self.jobs.values()]
            return dict(jobs=sorted(jobs, key=lambda j: j['created'], reverse=True),
                        can_burn=self.can_burn,
                        can_translate=bool(self.models.port and self.models.model),
                        can_transcribe=bool(self.models.speech_port))

    def create(self, data):
        fields = options(data)
        self.models.check(fields)
        if fields['mode'] == 'burn' and not self.can_burn:
            raise JobError('当前 FFmpeg 缺少字幕滤镜，请使用软字幕。')
        key = uuid.uuid4().hex
        job = dict(**fields, id=key, status='draft', stage='正在导入', error='',
                   created=datetime.now(timezone.utc).isoformat(), duration=0, width=0, height=0)
        folder = self.root / key
        folder.mkdir(mode=0o700)
        _write_record(folder, job)
        with self.lock:
            self.jobs[key] = job
        return key

    def attach(self, key, name, stream, size):
        if name not in SIZES or not 0 < size <= SIZES[name]:
            raise JobError('文件类型或大小无效。')
        folder = self.root / key
        with self.lock:
            job = self.get(key)
            if job['status'] != 'draft' or key in self.busy or (folder / name).exists():
                raise JobError('文件已存在或任务已锁定。')
            if name in ('input.srt', 'input.vtt'):
                if job['transcribe'] or job['mode'] == 'none' or any((folder / n).exists() for n in ('input.srt', 'input.vtt')):
                    raise JobError('字幕来源冲突。')
            self.busy.add(key)
        try:
            with tempfile.NamedTemporaryFile(dir=folder) as tmp:
                copy_stream(stream, tmp, size)
                tmp.flush()
                os.link(tmp.name, folder / name)
        finally:
            with self.lock:
                self.busy.discard(key)

    def start(self, key):
        with self.lock:
            job = self.get(key)
            self.models.check(job)
            if key in self.busy or job['status'] not in ('draft', 'failed'):
                raise JobError('这个任务当前不能开始。')
            folder = self.root / key
            if not _regular(folder / 'input.mp4'):
                raise JobError('请导入本地 MP4。')
            if job['mode'] != 'none' and not job['transcribe']:
                if not any(_regular(folder / n) for n in ('input.srt', 'input.vtt')):
                    raise JobError('请导入字幕或选择语音识别。')
            self._change(key, status='queued', error='', stage='等待处理')
            return self.executor.submit(self._run, key)

    def _run(self, key):
        folder = self.root / key
        try:
            job = self._change(key, status='running', stage='准备素材')
            with tempfile.TemporaryDirectory(dir=folder, prefix='work-') as temp:
                work = Path(temp)
                for name in SIZES:
                    src = folder / name
                    if _regular(src):
                        os.link(src, work / name)
                info = process(work, job, self.models, lambda text: self._change(key, stage=text))
                # A unique directory per attempt allows restart after interruption without overwriting.
                result = folder / ('result-' + uuid.uuid4().hex)
                result.mkdir(mode=0o700)
                for name in DELIVERY:
                    if _regular(work / name):
                        os.rename(work / name, result / name)
                self._change(key, **info, result=result.name, status='ready', stage='待复核')
            return True
        except (JobError, media.MediaError, captions.CaptionError, local_models.ModelError) as exc:
            message = str(exc)
        except Exception:
            message = '处理失败，请检查本地工具、文件格式与磁盘空间。'
        self._change(key, status='failed', stage='处理失败', error=message)
        return False

    def edit(self, key, data):
        with self.lock:
            if self.get(key)['status'] != 'ready':
                raise JobError('请等成片生成后再修改。')
            return _manifest(self._change(key, **normalize_metadata(data)))

    def result(self, key):
        job = self.get(key)
        if job['status'] != 'ready' or not re.fullmatch('result-[0-9a-f]{32}', job.get('result', '')):
            raise JobError('成片尚未就绪。')
        folder = self.root / key / job['result']
        if folder.is_symlink() or not folder.is_dir() or folder.resolve().parent != self.root / key:
            raise JobError('成片目录无效。')
        return folder, job

    def close(self):
        self.executor.shutdown(wait=True)
