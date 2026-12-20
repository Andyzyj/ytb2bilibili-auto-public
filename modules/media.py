"""Local SDR MP4 rendering with the FFmpeg tools on PATH.

Derived from fqscfqj/Y2A-Auto and YT2Bili's modules/music_revision.py.
Modified 2026-12-20 under GPL-3.0 for offline processing, subtitles,
optional audio, metadata removal and local cover generation.
"""
# SPDX-License-Identifier: GPL-3.0-only
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .subtitle_style import build_force_style
from .video_encoder_params import build_encoder_params, normalize_color_metadata, resolve_color_metadata


class MediaError(ValueError):
    """A user-facing diagnostic without paths, process arguments or source content."""


_ALLOC_LIMIT = ["-max_alloc", str(64 * 1024 * 1024)]
_MP4 = [
    "-protocol_whitelist", "file", "-format_whitelist", "mov", "-f", "mov",
    "-codec_whitelist", "h264,hevc,aac,mp3,mp3float,mov_text",
    "-enable_drefs", "0", "-use_absolute_path", "0", "-ignore_chapters", "1",
]
_MP3 = [
    "-protocol_whitelist", "file", "-format_whitelist", "mp3", "-f", "mp3",
    "-codec_whitelist", "mp3,mp3float",
]
_SRT = [
    "-protocol_whitelist", "file", "-format_whitelist", "srt", "-f", "srt",
    "-codec_whitelist", "srt,subrip",
]
_ENCODE = [
    "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-xerror", "-n",
    "-abort_on", "empty_output+empty_output_stream", *_ALLOC_LIMIT,
]
_STRIP = ["-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1"]


def _run(command: list[str], work: Path, failure: str, timeout: float = 60) -> bytes:
    # An inherited FFREPORT would persist command lines and raw diagnostics.
    env = os.environ.copy()
    env.pop("FFREPORT", None)
    try:
        result = subprocess.run(
            command, cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        raise MediaError("媒体处理超时，请检查输入文件。") from None
    except OSError:
        raise MediaError(f"无法运行 {command[0]}，请检查本机安装和 PATH。") from None
    if result.returncode:
        raise MediaError(failure)
    return result.stdout


@dataclass(frozen=True)
class _Video:
    duration: float
    stream: dict
    audio: str | None
    subtitle: str | None


def _probe(source: Path) -> _Video:
    invalid = "请提供 12 小时以内的 SDR MP4 视频，支持 H.264 或 HEVC，音频支持 AAC 或 MP3。"
    if source.is_symlink() or not source.is_file():
        raise MediaError(invalid)
    data = _run([
        "ffprobe", "-v", "error", *_ALLOC_LIMIT, "-of", "json", "-show_entries",
        "format=duration:stream=codec_type,codec_name,width,height,duration,nb_frames,color_space,"
        "color_primaries,color_transfer,color_range:stream_disposition=attached_pic:"
        "stream_side_data=side_data_type",
        *_MP4, "-i", str(source.absolute()),
    ], source.parent, invalid)
    try:
        info = json.loads(data)
        streams = info["streams"]
        video = next(s for s in streams if s["codec_type"] == "video"
                     and not s["disposition"]["attached_pic"])
        audio = next((s["codec_name"] for s in streams if s["codec_type"] == "audio"), None)
        subtitle = next((s["codec_name"] for s in streams if s["codec_type"] == "subtitle"), None)
        duration = float(video.get("duration") or info["format"]["duration"])
        if (not 0 < duration <= 43200 or min(video["width"], video["height"]) <= 0
                or video["codec_name"] not in ("h264", "hevc")
                or audio not in (None, "aac", "mp3")):
            raise ValueError
    except (KeyError, ValueError, TypeError, StopIteration):
        raise MediaError(invalid) from None
    if video.get("color_transfer") in ("smpte2084", "arib-std-b67") or any(
        s.get("side_data_type", "").startswith(("DOVI", "Mastering display", "Content light"))
        for s in video.get("side_data_list", [])
    ):
        raise MediaError("暂不支持 HDR 视频，请先转换为 SDR。")
    return _Video(duration, video, audio, subtitle)


def probe_duration(source: Path) -> float:
    return _probe(source).duration


_TIME = r"[0-9]{2}:[0-5][0-9]:[0-5][0-9],[0-9]{3}"
_TEXT = r"[^<>\\{}\x00-\x1f]+"
_CUE = re.compile(rf"[0-9]+\n{_TIME} --> {_TIME}\n{_TEXT}(?:\n{_TEXT})?")


def _check_captions(path: Path) -> None:
    # The subtitles filter opens its own input. Accept only the normalized
    # plain-text SRT emitted by the pipeline, never playlists or ASS commands.
    invalid = "需要有效的纯文本 SRT 字幕。"
    if path.is_symlink() or not path.is_file():
        raise MediaError(invalid)
    try:
        if path.stat().st_size > 4 * 1024 * 1024:
            raise MediaError(invalid)
        blocks = path.read_text(encoding="utf-8").rstrip("\n").split("\n\n")
    except (OSError, UnicodeError):
        raise MediaError(invalid) from None
    if not all(_CUE.fullmatch(block) for block in blocks):
        raise MediaError(invalid)


def _mix(duration: float, gain: float, original: bool) -> str:
    fade = min(3.0, duration)
    graph = (
        f"[1:a:0]aresample=48000,asetpts=PTS-STARTPTS,atrim=duration={duration:.6f},"
        f"volume={gain:.6f},afade=t=out:st={duration - fade:.6f}:d={fade:.6f}"
    )
    if original:
        graph += (
            "[music];[0:a:0]aresample=48000:async=1:first_pts=0[original];"
            "[original][music]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0"
        )
    return graph + ",alimiter=limit=0.95:level=false:latency=true[mixed]"


def render(work: Path, *, mode: str, gain: float = 0.12) -> dict:
    """Render in a new private working directory owned by the caller."""
    if mode not in ("none", "soft", "burn"):
        raise MediaError("未知字幕模式。")
    if type(gain) not in (int, float) or not 0 <= gain <= 1:
        raise MediaError("配乐音量应为 0 到 1 之间的数字。")
    if any(os.path.lexists(work / name) for name in ("video.mp4", "cover.jpg")):
        raise MediaError("成片或封面已存在，请使用新的工作目录。")
    source = _probe(work / "input.mp4")
    if mode != "none":
        _check_captions(work / "captions.srt")
    music = work / "music.mp3"
    if music.is_symlink() or (music.exists() and not music.is_file()):
        raise MediaError("请提供有效的 MP3 配乐。")
    use_music = music.is_file()
    inputs = [*_MP4, "-i", "input.mp4"]
    if use_music:
        inputs += ["-stream_loop", "-1", *_MP3, "-i", "music.mp3"]
    if mode == "soft":
        inputs += [*_SRT, "-i", "captions.srt"]

    ctx = {"height": source.stream["height"], "duration_s": source.duration,
           "color_map": normalize_color_metadata("auto", source.stream)}
    filters = "pad=ceil(iw/2)*2:ceil(ih/2)*2"
    if mode == "burn":
        style = build_force_style({"FontSize": 17, "Outline": 1.2, "Shadow": 0, "MarginV": 16})
        filters += ",subtitles=filename=captions.srt:" + style
    options = ["-map", "0:V:0", "-vf", filters, *build_encoder_params("cpu", ctx),
               *resolve_color_metadata("auto", source.stream), "-a53cc", "0"]
    if use_music:
        options += ["-filter_complex", _mix(source.duration, float(gain), bool(source.audio)),
                    "-map", "[mixed]"]
    elif source.audio:
        options += ["-map", "0:a:0"]
    if use_music or source.audio:
        options += ["-c:a", "aac", "-b:a", "192k"]
    if mode == "soft":
        options += ["-map", "2:s:0" if use_music else "1:s:0", "-c:s", "mov_text",
                    "-disposition:s:0", "default"]
    failure = "转码失败，请检查视频、配乐和本机 FFmpeg 的 libx264、AAC 支持。"
    if mode == "burn":
        failure = "字幕烧录失败，请检查素材和本机 FFmpeg 的 subtitles 滤镜及 libass 支持。"
    _run([*_ENCODE, *inputs, *options, *_STRIP, "-t", f"{source.duration:.6f}",
          "-movflags", "+faststart", "video.mp4"], work, failure, max(600, source.duration * 10))

    output = _probe(work / "video.mp4")
    if (output.stream["codec_name"] != "h264"
            or output.audio != ("aac" if source.audio or use_music else None)
            or output.subtitle != ("mov_text" if mode == "soft" else None)
            or abs(output.duration - source.duration) > max(0.5, source.duration * 0.001)):
        raise MediaError("成片的音视频轨道、字幕或时长校验失败。")
    # Seeking past the sole frame in a one-frame clip produces an empty JPEG.
    midpoint = 0 if output.stream.get("nb_frames") == "1" else output.duration / 2
    _run([*_ENCODE, "-ss", f"{midpoint:.6f}", *_MP4, "-i", "video.mp4",
          "-map", "0:V:0", *_STRIP, "-frames:v", "1", "-q:v", "2", "-update", "1",
          "cover.jpg"], work, "生成封面失败。")
    return {"duration": output.duration, "width": output.stream["width"],
            "height": output.stream["height"]}
