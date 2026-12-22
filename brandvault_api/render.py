"""剪辑渲染器：已解析的时间线 → 成片 mp4 + 字幕 srt（只依赖 ffmpeg / ffprobe 命令行）。

不碰数据库、不碰对象存储、不依赖 FastAPI，可以单独测试。调用方（edits.py）负责：
把素材拉到本地路径、校验授权、上传产物。

渲染分三步，每步一个 ffmpeg 子进程（argv 数组，不经 shell）：

1. 每个片段单独转码成统一规格（分辨率、帧率、像素格式、48k 立体声），图片按时长定格；
   源素材没有音轨或不保留原声时补静音，保证第 2 步可以无损拼接。
2. concat demuxer 无损拼接。
3. 合成：烧录字幕、显式 AI 标识（角标）、混入配音 / BGM，写隐式标识元数据。

《人工智能生成合成内容标识办法》（2025-09-01 施行）要求显式 + 隐式标识。显式标识需要中文字体，
找不到字体时 **报错而不是静默不加**（见 find_font）。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import re
import subprocess
import unicodedata
from typing import Callable

FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "C:/Windows/Fonts/msyh.ttc",
)


class RenderError(RuntimeError):
    """渲染失败。code 写进任务表；retryable=False 表示换参数/素材之前重试无意义。"""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable


@dataclasses.dataclass
class Segment:
    path: str
    kind: str  # video | image
    start: float  # 源素材入点（秒）；图片为 0
    duration: float  # 片段时长（秒）
    caption: str = ""


@dataclasses.dataclass
class AudioTrack:
    path: str
    volume: float = 1.0
    offset: float = 0.0  # 在成片时间线上的起点（秒）
    role: str = ""  # voiceover / bgm；只在 duck_under_voiceover=True 时起作用


@dataclasses.dataclass
class RenderResult:
    video_path: str
    srt_path: str | None
    duration_sec: float
    width: int
    height: int
    size_bytes: int
    sha256: str
    ffmpeg_version: str


def ffmpeg_bin() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RenderError("RenderToolMissing", "渲染需要 ffmpeg", retryable=False)
    return exe


def ffprobe_bin() -> str:
    exe = shutil.which("ffprobe")
    if not exe:
        raise RenderError("RenderToolMissing", "渲染需要 ffprobe", retryable=False)
    return exe


def find_font(explicit: str | None = None) -> str | None:
    """中文字体路径：BRANDVAULT_FONT_FILE 优先，否则查常见位置。找不到返回 None。"""
    for p in (explicit, os.environ.get("BRANDVAULT_FONT_FILE"), *FONT_CANDIDATES):
        if p and os.path.isfile(p):
            return p
    return None


def has_audio(path: str) -> bool:
    proc = subprocess.run(
        [ffprobe_bin(), "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
         "-of", "csv=p=0", path],
        capture_output=True, timeout=60, check=False,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def probe_output(path: str) -> tuple[float, int, int]:
    proc = subprocess.run(
        [ffprobe_bin(), "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height:format=duration", "-of", "json", path],
        capture_output=True, timeout=60, check=False,
    )
    if proc.returncode != 0:
        raise RenderError("RenderProbeFailed", "成片探测失败")
    d = json.loads(proc.stdout or b"{}")
    st = (d.get("streams") or [{}])[0]
    return float((d.get("format") or {}).get("duration") or 0.0), int(st.get("width") or 0), int(st.get("height") or 0)


def srt_time(t: float) -> str:
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _cell(ch: str) -> float:
    return 1.0 if unicodedata.east_asian_width(ch) in ("W", "F") else 0.5


def wrap_caption(text: str, max_chars: int) -> str:
    """libass 不会给没有空格的中文断行，超宽就左右裁掉（2026-12-21 真实出片发现）。按显示宽度折行：
    全角字算 1、半角算 0.5；优先在标点后断；英文单词不从中间断。

    调用方的换行一律先合并成空格（旧行为），否则字幕里夹带「数字行 + -->」会在 SRT 里伪造出额外的字幕条目。"""
    text = " ".join(text.split())
    tokens = re.findall(r"[A-Za-z0-9'’\-]+|\s|.", text)
    lines, cur, width = [], "", 0.0
    for tok in tokens:
        w = sum(_cell(c) for c in tok)
        # 行首禁则：标点不单独起一行，允许挤进上一行行尾（超出一个标点宽度）
        if cur and width + w > max_chars and not (tok in "，。、！？；：,.!?;:）」』”" and width + w <= max_chars + 1):
            cut = max(cur.rfind(p) for p in "，。、！？；：")  # 回退到本行最后一个中文标点之后再断
            if cut >= len(cur) // 2 and cut < len(cur) - 1:
                lines.append(cur[:cut + 1])
                cur = cur[cut + 1:]
                width = sum(_cell(c) for c in cur)
            else:
                lines.append(cur.rstrip())
                cur, width = "", 0.0
            if tok.isspace():
                continue
        cur += tok
        width += w
    if cur.strip():
        lines.append(cur.strip())
    return "\n".join(lines)


def caption_chars_per_line(width: int, height: int) -> int:
    # 2026-12-21 实测：_final_args 的字号在 1080x1920 下每个汉字约 90px 宽（含描边），不是注释里估的 64px；
    # 按 64px 折行仍会裁掉首尾各半个字
    px = 92 * height / 1920
    return max(6, int(width * 0.9 / px))


def build_srt(segments: list[Segment], max_chars: int | None = None) -> str:
    """字幕按片段切：每个有 caption 的片段一条，时间是成片时间线上的位置。给了 max_chars 就自动折行。"""
    lines, t, n = [], 0.0, 0
    for seg in segments:
        # libass 会把 {...} 当样式覆盖标签执行（改字号、位置），换成全角括号原样显示
        raw = seg.caption.replace("{", "｛").replace("}", "｝")
        text = wrap_caption(raw, max_chars) if max_chars else " ".join(raw.split())
        text = text.replace("-->", "→")  # 防御：字幕正文里不能出现 SRT 时间分隔符
        if text:
            n += 1
            lines += [str(n), f"{srt_time(t)} --> {srt_time(t + seg.duration)}", text, ""]
        t += seg.duration
    return "\n".join(lines)


def _filter_path(p: str) -> str:
    """滤镜参数里的路径转义（: \\ ' 在 ffmpeg 滤镜语法里有特殊含义）。"""
    return p.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


class Renderer:
    def __init__(self, timeout_sec: float = 900.0, crf: int = 20, preset: str = "veryfast",
                 run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> None:
        self.timeout_sec, self.crf, self.preset = timeout_sec, crf, preset
        self._run = run

    # ---------------------------------------------------------------- 子进程
    def _ffmpeg(self, args: list[str], step: str) -> None:
        cmd = [ffmpeg_bin(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args]
        try:
            proc = self._run(cmd, capture_output=True, timeout=self.timeout_sec, check=False)
        except subprocess.TimeoutExpired:
            raise RenderError("RenderTimeout", f"{step} 超过 {self.timeout_sec:.0f}s", retryable=True) from None
        if proc.returncode != 0:
            tail = proc.stderr.decode("utf-8", errors="replace")[-300:] if proc.stderr else ""
            raise RenderError("RenderFailed", f"{step} 失败：{tail}")

    def ffmpeg_version(self) -> str:
        proc = subprocess.run([ffmpeg_bin(), "-version"], capture_output=True, timeout=30, check=False)
        first = (proc.stdout or b"").decode("utf-8", errors="replace").splitlines()[:1]
        return first[0][:120] if first else "ffmpeg"

    # ---------------------------------------------------------------- 主流程
    def render(
        self,
        segments: list[Segment],
        workdir: str,
        *,
        width: int,
        height: int,
        fps: int,
        keep_original_audio: bool = True,
        audio: list[AudioTrack] | None = None,
        burn_captions: bool = True,
        label_text: str | None = "AI生成",
        metadata: dict[str, str] | None = None,
        font_file: str | None = None,
        on_progress: Callable[[int], None] | None = None,
        loudness_lufs: float | None = None,
        duck_under_voiceover: bool = False,
    ) -> RenderResult:
        """loudness_lufs：成片整体响度目标（如短视频平台常用 -14），None = 不处理（/ai/edits 现行行为）。
        duck_under_voiceover：有口播时把原声与 BGM 压低让出人声（侧链压缩），需要 AudioTrack.role。"""
        if not segments:
            raise RenderError("RenderEmptyTimeline", "时间线为空")
        audio = audio or []
        progress = on_progress or (lambda _p: None)
        os.makedirs(workdir, exist_ok=True)
        srt_text = build_srt(segments, caption_chars_per_line(width, height))
        need_font = bool(label_text) or (burn_captions and srt_text)
        font = find_font(font_file) if need_font else None
        if need_font and not font:
            # 显式标识是硬门槛：宁可失败，也不出一条没有标识的成片
            raise RenderError("RenderFontMissing",
                              "找不到中文字体，无法加显式 AI 标识 / 烧录字幕；请安装 fonts-noto-cjk 或设置 BRANDVAULT_FONT_FILE")

        # 1) 逐段转码
        parts: list[str] = []
        n = len(segments)
        for i, seg in enumerate(segments):
            out = os.path.join(workdir, f"seg_{i:03d}.mp4")
            self._ffmpeg(self._segment_args(seg, out, width, height, fps, keep_original_audio), f"片段 {i + 1}/{n}")
            parts.append(out)
            progress(int(5 + 70 * (i + 1) / n))

        # 2) 无损拼接
        list_file = os.path.join(workdir, "concat.txt")
        with open(list_file, "w", encoding="utf-8") as fh:
            for p in parts:
                fh.write("file '" + p.replace("'", "'\\''") + "'\n")
        joined = os.path.join(workdir, "joined.mp4")
        self._ffmpeg(["-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy", joined], "拼接")
        progress(80)

        # 3) 合成
        srt_path = None
        if srt_text:
            srt_path = os.path.join(workdir, "captions.srt")
            with open(srt_path, "w", encoding="utf-8") as fh:
                fh.write(srt_text)
        total = sum(s.duration for s in segments)
        final = os.path.join(workdir, "final.mp4")
        self._ffmpeg(
            self._final_args(joined, final, total, height, audio, srt_path if burn_captions else None,
                             label_text, font, metadata or {}, workdir, loudness_lufs, duck_under_voiceover),
            "合成",
        )
        progress(95)

        duration, w, h = probe_output(final)
        return RenderResult(
            video_path=final, srt_path=srt_path, duration_sec=round(duration, 3), width=w, height=h,
            size_bytes=os.path.getsize(final), sha256=_sha256(final), ffmpeg_version=self.ffmpeg_version(),
        )

    def _segment_args(self, seg: Segment, out: str, width: int, height: int, fps: int,
                      keep_audio: bool) -> list[str]:
        dur = f"{seg.duration:.3f}"
        if seg.kind == "image" and seg.path.lower().endswith(".gif"):
            # gif 解复用器没有 -loop；-f 显式指定，文件名里的 % 不会被当成序列模式
            args = ["-f", "gif", "-stream_loop", "-1", "-t", dur, "-i", seg.path]
            src_audio = False
        elif seg.kind == "image":
            # -pattern_type none：文件名含 %03d 时不按图片序列打开（否则可能静默读到另一张图）
            args = ["-f", "image2", "-pattern_type", "none", "-loop", "1", "-framerate", str(fps),
                    "-t", dur, "-i", seg.path]
            src_audio = False
        else:
            args = ["-ss", f"{max(0.0, seg.start):.3f}", "-t", dur, "-i", seg.path]
            src_audio = keep_audio and has_audio(seg.path)
        args += ["-f", "lavfi", "-t", dur, "-i", "anullsrc=r=48000:cl=stereo"]
        vf = (f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
              f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={fps},format=yuv420p[v]")
        af = ("[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,apad[a]" if src_audio
              else "[1:a]anull[a]")
        return args + [
            "-filter_complex", f"{vf};{af}", "-map", "[v]", "-map", "[a]", "-t", dur,
            "-c:v", "libx264", "-preset", self.preset, "-crf", str(self.crf), "-r", str(fps),
            "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2", out,
        ]

    def _final_args(self, joined: str, out: str, total: float, height: int, audio: list[AudioTrack],
                    srt_path: str | None, label_text: str | None, font: str | None,
                    metadata: dict[str, str], workdir: str, loudness_lufs: float | None = None,
                    duck: bool = False) -> list[str]:
        args = ["-i", joined]
        for tr in audio:
            args += ["-i", tr.path]

        vchain: list[str] = []
        if srt_path:
            fontsdir = os.path.dirname(font) if font else ""
            size = max(14, int(height / 1920 * 64 / 3))  # libass 以 288 行高为基准缩放；实测 1080x1920 下每字约 90px 宽
            vchain.append(
                f"subtitles=filename='{_filter_path(srt_path)}':charenc=UTF-8"
                + (f":fontsdir='{_filter_path(fontsdir)}'" if fontsdir else "")
                + f":force_style='FontName=Noto Sans CJK SC,FontSize={size},Outline=2,Shadow=0,MarginV=40'"
            )
        if label_text:
            label_file = os.path.join(workdir, "label.txt")
            with open(label_file, "w", encoding="utf-8") as fh:
                fh.write(label_text)  # textfile 避免文本转义问题
            fs = max(16, height // 40)
            vchain.append(
                f"drawtext=fontfile='{_filter_path(font or '')}':textfile='{_filter_path(label_file)}'"
                f":expansion=none:fontsize={fs}:fontcolor=white@0.9:box=1:boxcolor=black@0.4:boxborderw={fs // 3}"
                f":x=w-tw-{fs}:y={fs}"
            )

        filters: list[str] = []
        if vchain:
            filters.append("[0:v]" + ",".join(vchain) + "[v]")
        fmt = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
        audio_out = bool(audio) or loudness_lufs is not None
        if audio:
            labels: list[tuple[str, str]] = []
            for k, tr in enumerate(audio, start=1):
                delay = int(round(max(0.0, tr.offset) * 1000))
                filters.append(f"[{k}:a]{fmt},volume={tr.volume:.3f},adelay={delay}|{delay}[t{k}]")
                labels.append((tr.role, f"[t{k}]"))
            vo = [lb for role, lb in labels if role == "voiceover"]
            if duck and vo:
                # 底床 = 原声 + 非口播音轨；用口播做侧链把底床压低，口播本身不受影响
                bed = ["[0:a]"] + [lb for role, lb in labels if role != "voiceover"]
                filters.append(f"{''.join(bed)}amix=inputs={len(bed)}:duration=first:dropout_transition=0:"
                               f"normalize=0[bed]")
                filters.append(f"{''.join(vo)}amix=inputs={len(vo)}:duration=longest:dropout_transition=0:"
                               f"normalize=0,apad,asplit=2[vo][vosc]")  # apad：侧链在最后一句旁白后就结束，不补齐会把整条音轨截断
                filters.append("[bed][vosc]sidechaincompress=threshold=0.02:ratio=10:attack=10:release=400[bedd]")
                filters.append("[bedd][vo]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[mix]")
            else:
                ins = ["[0:a]"] + [lb for _, lb in labels]
                # normalize=0：不按「当前还在响的路数」动态缩放，短音轨结束后其余音轨不会突然变响
                filters.append(f"{''.join(ins)}amix=inputs={len(ins)}:duration=first:dropout_transition=0:"
                               f"normalize=0[mix]")
            src = "[mix]"
        else:
            src = "[0:a]"
        if audio_out:
            tail = "anull" if loudness_lufs is None else (
                f"alimiter=limit=0.95,loudnorm=I={loudness_lufs:.1f}:TP=-1.5:LRA=11,{fmt}")
            filters.append(f"{src}{tail}[a]")
        if filters:
            args += ["-filter_complex", ";".join(filters)]
        args += ["-map", "[v]" if vchain else "0:v", "-map", "[a]" if audio_out else "0:a"]
        args += (["-c:v", "libx264", "-preset", self.preset, "-crf", str(self.crf), "-pix_fmt", "yuv420p"]
                 if vchain else ["-c:v", "copy"])
        args += ["-c:a", "aac", "-b:a", "160k"] if audio_out else ["-c:a", "copy"]
        for k, v in metadata.items():
            args += ["-metadata", f"{k}={v}"]
        args += ["-t", f"{total:.3f}", "-movflags", "+faststart+use_metadata_tags", out]
        return args
