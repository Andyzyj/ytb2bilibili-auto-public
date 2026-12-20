"""将本地 SRT 或 WebVTT 字幕转成供 FFmpeg 烧录的纯文本 SRT。"""

# SPDX-License-Identifier: GPL-3.0-only
# VTT conversion adapted from fqscfqj/Y2A-Auto and YT2Bili modules/task_manager.py.
# Modified 2026-12-20: validate each cue, preserve timing and isolate local translation.

import html
import io
import os
import re
import tempfile
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path

from .srt_transform_engine import SrtTransformConfig, SrtTransformEngine
from .subtitle_pipeline_types import AlignedSubtitleCue


class CaptionError(ValueError):
    """可直接向用户显示的字幕错误。"""


_MAX_BYTES = 4 * 1024 * 1024
_MAX_CUES = 20_000
_MAX_BLOCK = 4096
_MAX_TEXT = 512
_SRT_CLOCK = r"[0-9]{2}:[0-5][0-9]:[0-5][0-9][,.][0-9]{3}"
_VTT_CLOCK = r"(?:[0-9]{2}:)?[0-5][0-9]:[0-5][0-9]\.[0-9]{3}"
_SRT_TIME = re.compile(rf"({_SRT_CLOCK})[ \t]*-->[ \t]*({_SRT_CLOCK})")
_VTT_TIME = re.compile(
    rf"({_VTT_CLOCK})[ \t]*-->[ \t]*({_VTT_CLOCK})"
    r"(?:[ \t]+(?:align|line|position|size|vertical|region):[^\s<>]+)*"
)
_INLINE_TIME = re.compile(rf"<{_VTT_CLOCK}>")
_CJK = re.compile(r"[\u3400-\u9fff]")
_FULLWIDTH = str.maketrans("<>{}\\", "＜＞｛｝＼")


def _milliseconds(clock: str) -> int:
    if clock.count(":") == 1:
        clock = "00:" + clock
    hours, minutes, seconds, millis = map(int, re.split("[:,.]", clock))
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def _blocks(text: str) -> Iterator[list[str]]:
    lines = []
    length = 0
    for line in io.StringIO(text, newline=None):
        if not line.strip():
            if lines:
                yield lines
                lines = []
                length = 0
            continue
        length += len(line)
        if length > _MAX_BLOCK:
            raise CaptionError("单个字幕块过长，请先拆分")
        lines.append(line.strip())
    if lines:
        yield lines


def _plain_text(raw: str) -> str:
    if not isinstance(raw, str) or len(raw) > _MAX_BLOCK or re.search(r"[\ud800-\udfff]", raw):
        raise CaptionError("字幕文字格式或长度无效")
    raw = html.unescape(raw.replace("\r\n", "\n").replace("\r", "\n"))
    if "-->" in raw or re.search(r"\n\s*\n", raw):
        raise CaptionError("字幕正文含有额外的时间轴或分隔行")
    lines = []
    for line in raw.splitlines():
        line = "".join(c for c in line.expandtabs(1) if unicodedata.category(c) not in {"Cc", "Cf"})
        line = _INLINE_TIME.sub("", line)
        line = re.sub(r"</?[a-zA-Z][^<>]*>", "", line)
        line = re.sub(r"\{\\[^{}]*\}", "", line)
        line = re.sub(r"\\[nNhH]", " ", line)
        line = " ".join(line.translate(_FULLWIDTH).split())
        if line:
            lines.append(line)
    text = "\n".join(lines)
    if not text or len(text) > _MAX_TEXT:
        raise CaptionError("字幕内容为空或过长，请检查每一条字幕")
    return text


def _parse(text: str, vtt: bool, duration: float) -> list[AlignedSubtitleCue]:
    blocks = _blocks(text)
    if vtt:
        header = next(blocks, [])
        if not header or not re.fullmatch(r"WEBVTT(?:[ \t].*)?", header[0]) or "-->" in "\n".join(header):
            raise CaptionError("WebVTT 文件头无效")
    cues = []
    previous_end = 0
    previous_inline = False
    timing = _VTT_TIME if vtt else _SRT_TIME
    for count, lines in enumerate(blocks, 1):
        if count > _MAX_CUES:
            raise CaptionError("字幕块数量超过限制")
        if vtt and re.fullmatch(r"NOTE(?:[ \t].*)?|STYLE|REGION", lines[0]):
            if "-->" in "\n".join(lines):
                raise CaptionError("WebVTT 注释或样式块内含有时间轴")
            continue
        if "-->" not in lines[0] and (vtt or re.fullmatch("[0-9]+", lines[0])):
            lines = lines[1:]
        match = timing.fullmatch(lines[0]) if lines else None
        if not match:
            raise CaptionError(f"第 {count} 个字幕块的时间轴格式无效")
        start, end = map(_milliseconds, match.groups())
        if start < previous_end or end <= start or end / 1000 > duration:
            raise CaptionError(f"第 {count} 个字幕块时间倒序、重叠或超出视频时长")
        payload = "\n".join(lines[1:])
        inline = vtt and bool(_INLINE_TIME.search(payload))
        words = _plain_text(payload)
        # YouTube 逐字字幕后的短暂回显，只有内容完全相同时才可合并。
        if (previous_inline and not inline and start == previous_end
                and end - start <= 120 and words == cues[-1].text):
            cues[-1].end_s = end / 1000
        else:
            cues.append(AlignedSubtitleCue(start / 1000, end / 1000, words))
        previous_end = end
        previous_inline = inline
    if not cues:
        raise CaptionError("字幕文件没有可用的字幕")
    return cues


def _translate(cues: list[AlignedSubtitleCue], translate: Callable[[list[str]], list[str]]) -> None:
    try:
        result = translate([cue.text for cue in cues])
    except Exception:
        raise CaptionError("字幕翻译失败，请检查本地翻译服务") from None
    if not isinstance(result, list) or len(result) != len(cues):
        raise CaptionError("译文条数与原字幕不一致")
    size = 0
    for cue, raw in zip(cues, result):
        text = _plain_text(raw)
        size += len(text.encode("utf-8"))
        if size > _MAX_BYTES:
            raise CaptionError("译文超过字幕大小限制")
        if not _CJK.search(text) and (text != cue.text or re.search("[a-z]", cue.text)):
            raise CaptionError("存在未译为中文的字幕")
        cue.text = text


def _render(cues: list[AlignedSubtitleCue]) -> bytes:
    engine = SrtTransformEngine(SrtTransformConfig(filter_filler_words=False, normalize_punctuation=False))
    for cue in cues:
        width = 22 if _CJK.search(cue.text) else 42
        wrapped = engine.wrap_text(cue.text, max_line_length=width, max_lines=2)
        if "".join(wrapped.split()) != "".join(cue.text.split()):
            raise CaptionError("字幕折行时内容发生变化")
        cue.text = wrapped
    result = engine.render_srt(cues)
    if not result or result.count(" --> ") != len(cues):
        raise CaptionError("输出字幕条数与输入不一致")
    data = result.encode("utf-8")
    if len(data) > _MAX_BYTES:
        raise CaptionError("输出字幕超过大小限制")
    return data


def prepare(source: Path, dest: Path, *, duration: float,
            translate: Callable[[list[str]], list[str]] | None = None) -> int:
    """将字幕写入新文件，返回输出条数。duration 为视频秒数，译文必须与原文逐条对应。"""
    if type(duration) not in (int, float) or not 0 < duration < float("inf"):
        raise CaptionError("视频时长无效")
    suffix = source.suffix.lower()
    if suffix not in {".srt", ".vtt"}:
        raise CaptionError("仅支持 SRT 和 WebVTT 字幕")
    try:
        if dest.exists() or dest.is_symlink():
            raise CaptionError("字幕输出文件已存在")
        if not source.is_file():
            raise CaptionError("找不到字幕文件")
        with source.open("rb") as stream:
            data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise CaptionError("字幕文件超过 4 MiB")
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CaptionError("请使用 UTF-8 编码的字幕文件") from None
    except OSError:
        raise CaptionError("无法读取字幕文件") from None

    cues = _parse(text, suffix == ".vtt", duration)
    if translate is not None:
        _translate(cues, translate)
    output = _render(cues)
    try:
        # 同目录硬链接一次性发布完整文件，避免覆盖并发创建的输出。
        with tempfile.NamedTemporaryFile(dir=dest.parent) as tmp:
            tmp.write(output)
            tmp.flush()
            os.link(tmp.name, dest)
    except OSError:
        raise CaptionError("无法创建字幕输出文件") from None
    return len(cues)
