"""YT2Bili · 本机投稿工作台。改编自 Y2A-Auto，2026-12-20，GPL-3.0-only。"""
import argparse
import fcntl
import json
import os
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from modules.queue_store import JobError, Models, Queue, normalize_metadata, write_zip
from modules.workbench import Workbench

SOURCE = Path(__file__).resolve().parent
DATA = Path.home() / '.local' / 'share' / 'ytb2bilibili-auto-public'


def private_folder(path):
    if path.is_symlink() or path.resolve().is_relative_to(SOURCE):
        raise JobError('请在源码目录外指定独立的数据或输出目录，不能使用符号链接。')
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = path.resolve(strict=True)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise JobError('请指定一个新目录，或使用仅自己可以访问的目录。')
    return path


@contextmanager
def workspace(path):
    root = private_folder(path)
    marker = root / '.yt2bili-v1'
    if not marker.exists() and any(root.iterdir()):
        raise JobError('数据目录不为空，请使用新的目录。')
    with os.fdopen(os.open(marker, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT | os.O_NONBLOCK, 0o600), 'r+b') as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise JobError('工作台锁无效。')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise JobError('这个数据目录已有工作台在运行。') from None
        yield root


def serve(args, models):
    with workspace(args.data) as root:
        queue = Queue(root, models)
        try:
            with Workbench(args.port, queue) as server:
                print('仅在本机浏览器打开以下临时地址，请勿分享。按 Ctrl+C 停止。')
                print(server.url, flush=True)
                server.serve_forever()
        finally:
            queue.close()


@contextmanager
def source_file(path):
    if path.is_symlink() or not path.is_file():
        raise JobError('请提供普通本地文件，不支持符号链接。')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise JobError('素材类型无效。')
        yield stream, info.st_size


def read_metadata(path):
    try:
        with source_file(path) as (stream, size):
            if size > 32768:
                raise JobError('稿件信息文件过大。')
            raw = stream.read(32769)
            if len(raw) != size:
                raise JobError('稿件信息文件发生变化。')
            data = json.loads(raw.decode('utf-8-sig'))
    except JobError:
        raise
    except (RecursionError, ValueError):
        raise JobError('同名 JSON 必须是小于等于 32 KiB 的 UTF-8 稿件信息文件。') from None
    return normalize_metadata(data)


def make_package(video, output, args, models):
    if os.path.lexists(output):
        raise JobError('同名投稿包已存在，请指定新的输出目录。')
    meta = video.with_suffix('.json')
    data = read_metadata(meta) if os.path.lexists(meta) else {'title': '待复核视频'}
    attachments = {'input.mp4': video}
    music = video.with_suffix('.mp3')
    if os.path.lexists(music):
        attachments['music.mp3'] = music
    subs = [p for p in (video.with_suffix('.srt'), video.with_suffix('.vtt')) if os.path.lexists(p)]
    if args.mode != 'none':
        if len(subs) > 1 or (subs and args.transcribe):
            raise JobError('请选择唯一的字幕来源。')
        if subs:
            attachments['input' + subs[0].suffix] = subs[0]
    mode = args.mode
    if mode == 'auto':
        mode = 'soft' if subs or args.transcribe else 'none'
    data.update(mode=mode, translate=args.translate, transcribe=args.transcribe,
                metadata_ai=args.metadata_ai)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        queue = Queue(Path(tmp), models)
        try:
            key = queue.create(data)
            for name, path in attachments.items():
                with source_file(path) as (stream, size):
                    queue.attach(key, name, stream, size)
            if not queue.start(key).result():
                raise JobError(queue.get(key)['error'])
            with tempfile.NamedTemporaryFile(dir=output.parent) as target:
                write_zip(*queue.result(key), target)
                target.flush()
                os.fsync(target.fileno())
                os.link(target.name, output)
        finally:
            queue.close()


def batch(args, models):
    source = args.input
    if source.is_symlink():
        raise JobError('输入不能是符号链接。')
    if source.is_dir():
        videos = sorted(p for p in source.iterdir() if p.suffix.lower() == '.mp4' and not p.name.startswith('.'))
    elif source.is_file() and source.suffix.lower() == '.mp4':
        videos = [source]
    else:
        videos = []
    if not videos:
        raise JobError('请指定本地 MP4 或包含 MP4 的目录。')
    out = private_folder(args.out)
    failed = 0
    for i, video in enumerate(videos, 1):
        try:
            make_package(video, out / video.with_suffix('.zip').name, args, models)
            print(f'{i}/{len(videos)}  已生成，待人工复核。')
        except (JobError, OSError) as exc:
            failed += 1
            info = str(exc) if isinstance(exc, JobError) else '读写失败，请检查权限与剩余空间。'
            print(f'{i}/{len(videos)}  {info}', file=sys.stderr)
    return int(failed > 0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     epilog='© Y2A-Auto 与 YT2Bili 贡献者。可按随附 LICENSE 再分发，不提供担保。')
    commands = parser.add_subparsers(dest='action', required=True)
    web = commands.add_parser('serve', help='启动本机工作台', allow_abbrev=False)
    web.add_argument('--port', type=int, default=0, help='默认使用随机空闲端口')
    web.add_argument('--data', type=Path, default=DATA, help='本机工作目录')
    cli = commands.add_parser('batch', help='按同名素材批量制作 ZIP', allow_abbrev=False)
    cli.add_argument('input', type=Path, help='本地 MP4 或文件夹')
    cli.add_argument('--out', type=Path, required=True, help='本地输出目录')
    cli.add_argument('--mode', choices=['auto', 'soft', 'burn', 'none'], default='auto')
    cli.add_argument('--transcribe', action='store_true', help='通过本机语音服务转写')
    cli.add_argument('--translate', action='store_true', help='用本机模型将英文字幕翻译成中文')
    cli.add_argument('--metadata-ai', action='store_true', help='用本机模型改写稿件信息')
    for command in (web, cli):
        command.add_argument('--model-port', type=int, help='本机聊天服务端口')
        command.add_argument('--model', default='', help='已在本机提供的聊天模型名')
        command.add_argument('--speech-port', type=int, help='本机 Whisper 服务端口')
    args = parser.parse_args(argv)
    ports = [p for p in (args.model_port, args.speech_port) if p is not None]
    port = getattr(args, 'port', 0)
    if not 0 <= port <= 65535 or any(not 1 <= p <= 65535 or p == port for p in ports):
        parser.error('端口无效或与工作台冲突。')
    if bool(args.model_port) != bool(args.model.strip()) or len(args.model) > 200 or not args.model.isprintable():
        parser.error('请一同指定本机模型名和模型端口。')
    models = Models(args.model_port, args.model, args.speech_port)
    try:
        if args.action == 'batch':
            return batch(args, models)
        serve(args, models)
    except KeyboardInterrupt:
        return 130
    except JobError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        print('请检查工作目录、任务记录、端口和读写权限。', file=sys.stderr)
        return 1


if __name__ == '__main__':
    os.umask(0o077)
    sys.exit(main())
