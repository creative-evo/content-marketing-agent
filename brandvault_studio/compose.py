"""合成：各镜头 → 统一规格片段 → 交给 brandvault_api.render.Renderer 出成片（显式 / 隐式 AI 标识、字幕、混音）。

- 包装只用**实拍图**：抠图后合成到「前一个 AI 镜头首帧的虚化版」上（场景连贯、零额外生成费用），卖点逐条浮现；
- 结尾卡：成品画面虚化 + 实拍包装 + 品牌 / 口号 / 引导语 / 免责小字；
- real 镜头：从参考视频截取；有烧录字幕的裁掉画面下部（字幕里可能有违规说法），原声静音（达人口播与本片旁白冲突）；
- ai 镜头：环境音保留但压低；
- 依赖 Pillow + numpy（requirements-studio.txt）。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from brandvault_api.render import AudioTrack, Renderer, Segment, find_font

from .spec import VO_LEAD_SEC, ProductFacts, Script

W, H, FPS = 1080, 1920, 24
SERIF_CANDIDATES = ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc", "C:/Windows/Fonts/simhei.ttf")
AMBIENT_GAIN = 0.45
CACHE_VERSION = 2   # 片段渲染逻辑变了就 +1，旧缓存自动失效


def _font_path() -> str:
    for p in SERIF_CANDIDATES:
        if os.path.isfile(p):
            return p
    f = find_font()
    if not f:
        raise RuntimeError("找不到中文字体：安装 fonts-noto-cjk 或设置 BRANDVAULT_FONT_FILE")
    return f


def _ff(*args: str, timeout: int = 900) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, timeout=timeout)


# --------------------------------------------------------------------------- 包装抠图


def cutout_packshot(src: str, out_png: str, rotate: int = 0) -> str:
    """浅色 / 白底实拍包装 → 透明底 PNG。前景 = 饱和度高或偏暗的像素；闭运算去噪，背景从边缘泛洪，洞补成前景。"""
    im = Image.open(src).convert("RGB")
    if rotate:
        im = im.rotate(rotate, expand=True)
    a = np.asarray(im).astype(np.int16)
    fg = ((a.max(-1) - a.min(-1)) > 40) | (a.mean(-1) < 120)
    m = Image.fromarray((fg * 255).astype("uint8")).filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.MinFilter(9))
    # 背景泛洪：从四角把与边缘相连的背景标成 128，剩下的 0 是被前景包住的洞
    canvas = Image.new("L", (m.width + 2, m.height + 2), 0)
    canvas.paste(m, (1, 1))
    ImageDraw.floodfill(canvas, (0, 0), 128)
    arr = np.asarray(canvas)[1:-1, 1:-1]
    alpha = Image.fromarray(np.where(arr == 128, 0, 255).astype("uint8"))
    alpha = alpha.filter(ImageFilter.MinFilter(5)).filter(ImageFilter.GaussianBlur(1.5))
    bbox = alpha.getbbox()
    if not bbox:
        raise ValueError("包装图里没找到前景，换一张白底或浅色背景的实拍图")
    rgba = im.copy()
    rgba.putalpha(alpha)
    rgba.crop(bbox).save(out_png)
    return out_png


# --------------------------------------------------------------------------- 动画卡片

ease = lambda x: 1 - (1 - min(max(x, 0.0), 1.0)) ** 3  # noqa: E731


def _cover(img: Image.Image, zoom: float = 1.0) -> Image.Image:
    s = max(W / img.width, H / img.height) * zoom
    r = img.resize((int(img.width * s) + 1, int(img.height * s) + 1))
    x, y = (r.width - W) // 2, (r.height - H) // 2
    return r.crop((x, y, x + W, y + H)).convert("RGB")


def _shadowed(canvas: Image.Image, pk: Image.Image, xy: tuple[int, int], strength: float = 0.45) -> None:
    sh = Image.new("RGBA", pk.size, (0, 0, 0, 0))
    sh.putalpha(pk.split()[3].point(lambda v: int(v * strength)))
    canvas.alpha_composite(sh.filter(ImageFilter.GaussianBlur(25)), (xy[0] + 16, xy[1] + 28))
    canvas.alpha_composite(pk, xy)


def _ctext(d: ImageDraw.ImageDraw, font: str, txt: str, y: int, size: int, color, alpha: float, box=None) -> None:
    if alpha <= 0 or not txt:
        return
    f = ImageFont.truetype(font, size)
    if not box and d.textlength(txt, font=f) > W * 0.9:  # 长文本（如免责说明）按宽度折行，不出画
        line, rows = "", []
        for ch in txt:
            if d.textlength(line + ch, font=f) > W * 0.9:
                rows.append(line)
                line = ""
            line += ch
        rows.append(line)
        for k, r in enumerate(rows):
            _ctext(d, font, r, y + k * int(size * 1.35), size, color, alpha)
        return
    l, t, r, b = d.textbbox((0, 0), txt, font=f)
    x = (W - (r - l)) // 2 - l
    if box:
        pad = int(size * 0.45)
        d.rounded_rectangle((x + l - pad, y - pad // 2, x + r + pad, y + (b - t) + pad), radius=pad,
                            fill=box + (int(190 * alpha),))
        d.text((x, y - t + pad // 4), txt, font=f, fill=color + (int(255 * alpha),))
    else:
        d.text((x, y - t), txt, font=f, fill=color + (int(255 * alpha),), stroke_width=3,
               stroke_fill=(0, 0, 0, int(160 * alpha)))


def _frames_to_mp4(draw, dur: float, out: str, workdir: str) -> str:
    fdir = out + "_frames"
    os.makedirs(fdir, exist_ok=True)
    for i in range(int(round(dur * FPS))):
        draw(i / FPS).save(os.path.join(fdir, f"{i:04d}.jpg"), quality=92)
    _ff("-framerate", str(FPS), "-i", os.path.join(fdir, "%04d.jpg"), "-f", "lavfi", "-t", f"{dur:.3f}",
        "-i", "anullsrc=r=48000:cl=stereo", "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", out)
    shutil.rmtree(fdir, ignore_errors=True)
    return out


def packshot_card(pack_png: str, bg: str, claims: list[str], dur: float, out: str, workdir: str) -> str:
    font = _font_path()
    base = Image.open(bg).filter(ImageFilter.GaussianBlur(8))
    pack = Image.open(pack_png)

    def draw(t: float) -> Image.Image:
        im = Image.blend(_cover(base, 1.0 + 0.04 * t / dur), Image.new("RGB", (W, H), (30, 18, 6)), 0.25).convert("RGBA")
        p = ease(t / 0.8)
        pw = int(W * 0.574 * (0.85 + 0.15 * p))
        pk = pack.resize((pw, int(pack.height * pw / pack.width)))
        pk = pk.rotate(-4 * (1 - p), expand=True, resample=Image.BICUBIC)
        _shadowed(im, pk, ((W - pk.width) // 2, int(H * (0.156 + (1 - p) * 0.47))))
        ov = Image.new("RGBA", im.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        for k, c in enumerate(claims[:3]):
            a = ease((t - 1.0 - 0.6 * k) / 0.4)
            _ctext(d, font, c, int(H * 0.625) + k * int(H * 0.048) + int((1 - a) * 30), max(12, W * 46 // 1080), (255, 255, 255), a, box=(60, 35, 10))
        im.alpha_composite(ov)
        return im.convert("RGB")

    return _frames_to_mp4(draw, dur, out, workdir)


def end_card(pack_png: str, bg: str, facts: ProductFacts, headline: str, dur: float, out: str, workdir: str) -> str:
    font = _font_path()
    base = Image.open(bg)
    pack = Image.open(pack_png)

    def draw(t: float) -> Image.Image:
        b = _cover(base, 1.06 + 0.03 * t / dur).filter(ImageFilter.GaussianBlur(6))
        im = Image.blend(b, Image.new("RGB", (W, H), (25, 15, 5)), 0.45).convert("RGBA")
        p = ease(t / 0.7)
        pw = W * 560 // 1080
        pk = pack.resize((pw, int(pack.height * pw / pack.width)))
        pk.putalpha(pk.split()[3].point(lambda v: int(v * p)))
        _shadowed(im, pk, ((W - pw) // 2, int(H * 0.27 + (1 - p) * 60)), 0.5 * p)
        ov = Image.new("RGBA", im.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        _ctext(d, font, facts.brand, int(H * 0.104), W * 96 // 1080, (255, 214, 64), ease((t - 0.2) / 0.5))
        name = facts.product_name[len(facts.brand):] if facts.brand and facts.product_name.startswith(facts.brand) else facts.product_name
        _ctext(d, font, name, int(H * 0.172), W * 52 // 1080, (255, 255, 255), ease((t - 0.4) / 0.5))
        if headline.strip() != facts.cta.strip():
            _ctext(d, font, headline, int(H * 0.708), W * 62 // 1080, (255, 255, 255), ease((t - 1.2) / 0.5))
        _ctext(d, font, facts.cta, int(H * 0.771), W * 46 // 1080, (255, 214, 64), ease((t - 1.8) / 0.5))
        _ctext(d, font, facts.disclaimer, int(H * 0.91), max(10, W * 26 // 1080), (220, 220, 220), ease((t - 1.8) / 0.5))
        im.alpha_composite(ov)
        return im.convert("RGB")

    return _frames_to_mp4(draw, dur, out, workdir)


# --------------------------------------------------------------------------- 片段规格化

def _norm(src: str | None = None) -> str:  # 函数而非常量：测试可以把 W / H 改小
    """lanczos 缩放；源比成片小（720p 生成放大到 1080p 以省钱）时加轻度锐化，弥补放大发虚。"""
    sharpen = ""
    if src:
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height",
                            "-of", "csv=p=0", src], capture_output=True, text=True, timeout=60)
        try:
            if int(p.stdout.strip().split(",")[0]) < H * 0.9:
                sharpen = "unsharp=5:5:0.6:5:5:0.0,"
        except ValueError:
            pass
    return (f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H},{sharpen}"
            f"fps={FPS},format=yuv420p")


def norm_ai(src: str, dur: float, out: str) -> str:
    _ff("-i", src, "-t", f"{dur:.3f}", "-vf", _norm(src), "-af",
        f"aresample=48000,aformat=channel_layouts=stereo,volume={AMBIENT_GAIN}",
        "-c:v", "libx264", "-crf", "18", "-preset", "fast", "-c:a", "aac", out)
    return out


def still_motion(image: str, dur: float, out: str) -> str:
    """still 镜头：关键帧缓推（1.00→1.08），先放大到 2 倍再 zoompan，避免低分辨率抖动。"""
    n = int(round(dur * FPS))
    vf = (f"scale={W * 2}:{H * 2}:force_original_aspect_ratio=increase,crop={W * 2}:{H * 2},"
          f"zoompan=z='1+0.08*on/{max(n - 1, 1)}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={n}:s={W}x{H}:fps={FPS},"
          "format=yuv420p")
    _ff("-loop", "1", "-i", image, "-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo",
        "-filter_complex", f"[0:v]{vf}[v]", "-map", "[v]", "-map", "1:a", "-frames:v", str(n),
        "-c:v", "libx264", "-crf", "18", "-preset", "fast", "-c:a", "aac", "-t", f"{dur:.3f}", out)
    return out


def norm_real(src: str, start: float, dur: float, out: str, subtitle_position: str | None) -> str:
    """烧录字幕在底部 → 保留上 74%；在顶部 → 保留下 74%（字幕里可能有违规说法，也会和本片字幕打架）。"""
    crop = {"bottom": "crop=iw/1.35:ih/1.35:(iw-iw/1.35)/2:0,",
            "top": "crop=iw/1.35:ih/1.35:(iw-iw/1.35)/2:ih-ih/1.35,"}.get(subtitle_position or "", "")
    _ff("-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", src, "-f", "lavfi", "-t", f"{dur:.3f}",
        "-i", "anullsrc=r=48000:cl=stereo", "-map", "0:v", "-map", "1:a", "-vf", crop + _norm(),
        "-c:v", "libx264", "-crf", "18", "-preset", "fast", "-c:a", "aac", "-shortest", out)
    return out


# --------------------------------------------------------------------------- 总装


def _file_sig(spec: dict) -> list:
    """缓存指纹里带上文件大小与修改时间：同名文件被换了内容也会重渲染。"""
    out = []
    for v in spec.values():
        if isinstance(v, str) and os.path.isfile(v):
            st = os.stat(v)
            out.append([v, st.st_size, int(st.st_mtime)])
    return out


def assemble(script: Script, facts: ProductFacts, refs: dict[str, dict], keyframes: dict[str, str],
             clips: dict[str, str], vo: dict[str, dict], bgm: str | None, pack_png: str, workdir: str,
             out_path: str, run_id: str = "", label_text: str = "AI生成", loudness: float = -14.0) -> dict[str, Any]:
    seg_dir = os.path.join(workdir, "segments")
    os.makedirs(seg_dir, exist_ok=True)
    segments: list[Segment] = []
    tracks: list[AudioTrack] = []
    timeline: list[dict] = []
    # 旁白顺排预演：最后一句如果超出片尾，就把结尾卡加长（最多 3 秒）装下它，而不是被 -t 截掉品牌口播
    durs = [float(s.duration) for s in script.shots]
    pt, pend = 0.0, 0.0
    for s, d in zip(script.shots, durs):
        if s.id in vo:
            st = max(pt + VO_LEAD_SEC, pend + 0.15)
            pend = st + float(vo[s.id]["duration"])
        pt += d
    overflow = pend + 0.3 - pt
    if overflow > 0 and script.shots[-1].type == "endcard":
        durs[-1] = round(durs[-1] + min(overflow, 3.0), 3)
    t = 0.0
    vo_end = 0.0
    last_ai_kf = next(iter(keyframes.values()), None)
    hook_kf = keyframes.get(script.shots[0].id) or last_ai_kf
    for i, s in enumerate(script.shots):
        dur = durs[i]
        # 片段按输入指纹缓存：重跑 / 质检重做一个镜头时，其余片段不再重渲染（单次合成从约 10 分钟降到约 1 分钟）
        if s.type == "ai":
            spec = {"clip": clips[s.id]}
        elif s.type == "still":
            spec = {"kf": keyframes[s.id]}
        elif s.type == "real":
            r = refs[s.source or ""]
            pos = r.get("subtitle_position") or ("bottom" if r.get("burned_subtitles") else None)
            spec = {"src": r["path"], "start": s.start, "pos": pos}
        elif s.type == "packshot":
            spec = {"bg": last_ai_kf or hook_kf, "claims": s.claims, "pack": pack_png}
        else:
            spec = {"bg": hook_kf or last_ai_kf, "pack": pack_png, "headline": s.headline,
                    "facts": [facts.brand, facts.product_name, facts.cta, facts.disclaimer]}
        sig = hashlib.sha256(json.dumps([CACHE_VERSION, s.type, dur, W, H, FPS, AMBIENT_GAIN, spec, _file_sig(spec)],
                                        ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]
        out = os.path.join(seg_dir, f"{i:02d}_{s.id}.{sig}.mp4")
        fresh = not os.path.exists(out)
        if s.type == "ai":
            if fresh:
                norm_ai(clips[s.id], dur, out + ".tmp.mp4")
                os.replace(out + ".tmp.mp4", out)  # 原子落盘：中途被杀不会留下被缓存误用的半截文件
            last_ai_kf = keyframes[s.id]
            source = {"kind": "ai", "keyframe": keyframes[s.id], "clip": clips[s.id]}
        elif s.type == "still":
            if fresh:
                still_motion(keyframes[s.id], dur, out + ".tmp.mp4")
                os.replace(out + ".tmp.mp4", out)
            last_ai_kf = keyframes[s.id]
            source = {"kind": "ai_still", "keyframe": keyframes[s.id]}
        elif s.type == "real":
            if fresh:
                norm_real(spec["src"], float(s.start or 0), dur, out + ".tmp.mp4", spec["pos"])
                os.replace(out + ".tmp.mp4", out)
            source = {"kind": "real", "ref": s.source, "path": spec["src"], "start": s.start, "end": s.end}
        elif s.type == "packshot":
            if fresh:
                packshot_card(pack_png, spec["bg"], s.claims, dur, out + ".tmp.mp4", workdir)
                os.replace(out + ".tmp.mp4", out)
            source = {"kind": "real_packshot_composite", "claims": s.claims}
        else:
            if fresh:
                end_card(pack_png, spec["bg"], facts, s.headline, dur, out + ".tmp.mp4", workdir)
                os.replace(out + ".tmp.mp4", out)
            source = {"kind": "real_packshot_endcard"}
        caption = s.text if s.type != "endcard" else ""
        if i == 0 and not caption:
            caption = script.title
        segments.append(Segment(path=out, kind="video", start=0.0, duration=dur, caption=caption))
        if s.id in vo:
            # 旁白顺排不重叠：上一句没念完就等它念完（实测逐句配音语速有快有慢，硬对齐镜头起点会两句叠在一起）
            start = max(t + VO_LEAD_SEC, vo_end + 0.15)
            tracks.append(AudioTrack(path=vo[s.id]["path"], volume=1.0, offset=start, role="voiceover"))
            vo_end = start + float(vo[s.id]["duration"])
        timeline.append({"shot": s.id, "type": s.type, "out_start": round(t, 3),
                         "out_end": round(t + dur, 3), "caption": caption, "voiceover": s.voiceover,
                         "source": source})
        t += dur
    if bgm:
        tracks.append(AudioTrack(path=bgm, volume=0.30, offset=0.0, role="bgm"))
    implicit = {"Label": "1", "ContentProducer": "brandvault-studio", "ProduceID": run_id, "ReservedCode1": "",
                "ContentPropagator": "", "PropagateID": "", "ReservedCode2": ""}
    meta = {"comment": json.dumps({"AIGC": implicit}, ensure_ascii=False, separators=(",", ":")),
            "AIGC": json.dumps(implicit, ensure_ascii=False, separators=(",", ":"))}
    res = Renderer(crf=18, preset="medium").render(
        segments, os.path.join(workdir, "render"), width=W, height=H, fps=FPS, keep_original_audio=True,
        audio=tracks, burn_captions=True, label_text=label_text, metadata=meta,
        loudness_lufs=loudness, duck_under_voiceover=True)
    shutil.copyfile(res.video_path, out_path)
    srt = None
    if res.srt_path:
        srt = os.path.splitext(out_path)[0] + ".srt"
        shutil.copyfile(res.srt_path, srt)
    return {"video": out_path, "srt": srt, "duration_sec": res.duration_sec, "sha256": res.sha256, "vo_end": round(vo_end, 3),
            "timeline": timeline, "ai_label": {"explicit": label_text, "implicit": implicit}}
