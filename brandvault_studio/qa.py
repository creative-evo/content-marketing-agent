"""成片质检：确定性检查（ffmpeg）+ 独立模型评审（看画面、听声音）。

为什么要两层（2026-12-21 复盘）：
- Claude / 编排模型**听不到声音、只能看抽帧**，自己生成自己评也容易放过问题；
- 当天人工抽帧发现了字幕压卖点、响度 -10.4 LUFS；复盘时 seed-2-2-turbo 看整段视频指出了人工没看出的
  「蒸汽小怪兽合成感」，听音轨逐句转写确认旁白无错字。
所以：机器能量化的（响度、黑帧、静帧、字幕时序）用 ffmpeg 定量判；感知类（崩坏、违和、读错字）交给独立模型，
且评审模型**只拿成片和脚本，不拿生成过程的结论**。
"""

from __future__ import annotations

import difflib
import os
import re
import subprocess
from typing import Any

from .spec import Script


def _ffmpeg_filter_log(path: str, af: str | None = None, vf: str | None = None, timeout: int = 600) -> str:
    args = ["ffmpeg", "-nostdin", "-hide_banner", "-i", path]
    args += ["-vf", vf, "-an"] if vf else (["-vn", "-af", af] if af else ["-an"])
    args += ["-f", "null", "-"]
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False).stderr


def loudness(path: str) -> dict[str, float]:
    log = _ffmpeg_filter_log(path, af="ebur128=peak=true")
    summary = log[log.rfind("Summary:"):] if "Summary:" in log else log
    i = re.search(r"I:\s*(-?[\d.]+) LUFS", summary)
    tp = re.search(r"Peak:\s*(-?[\d.]+) dBFS", summary)
    return {"integrated_lufs": float(i.group(1)) if i else float("nan"),
            "true_peak_dbfs": float(tp.group(1)) if tp else float("nan")}


def intervals(log: str, start_key: str, end_key: str) -> list[tuple[float, float]]:
    starts = [float(x) for x in re.findall(start_key + r":\s*(-?[\d.]+)", log)]
    ends = [float(x) for x in re.findall(end_key + r":\s*(-?[\d.]+)", log)]
    return list(zip(starts, ends + [float("inf")] * (len(starts) - len(ends))))


def parse_srt(text: str) -> list[tuple[float, float, str]]:
    def ts(s: str) -> float:
        h, m, rest = s.split(":")
        sec, ms = rest.split(",")
        return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms) / 1000
    out = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.strip().splitlines()
        if len(lines) >= 3 and "-->" in lines[1]:
            a, b = (x.strip() for x in lines[1].split("-->"))
            out.append((ts(a), ts(b), " ".join(lines[2:])))
    return out


def _check(name: str, ok: bool, detail: str, severity: str = "fail") -> dict:
    return {"name": name, "status": "pass" if ok else severity, "detail": detail}


def deterministic(video: str, script: Script, srt_path: str | None, loudness_target: float = -14.0,
                  expected_duration: float | None = None) -> list[dict]:
    """expected_duration：合成后的时间线总长（结尾卡可能为装下最后一句旁白而加长），默认取脚本时长。"""
    checks: list[dict] = []
    expect = expected_duration if expected_duration is not None else script.duration
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", video],
                               capture_output=True, text=True, timeout=60).stdout.strip() or 0)
    checks.append(_check("duration", abs(dur - expect) <= 0.5, f"成片 {dur:.2f}s，应为 {expect:.2f}s"))
    ld = loudness(video)
    checks.append(_check("loudness", abs(ld["integrated_lufs"] - loudness_target) <= 1.5,
                         f"整体响度 {ld['integrated_lufs']} LUFS（目标 {loudness_target}±1.5）"))
    checks.append(_check("true_peak", ld["true_peak_dbfs"] <= -0.5, f"真峰值 {ld['true_peak_dbfs']} dBFS（≤ -0.5）"))
    blk = intervals(_ffmpeg_filter_log(video, vf="blackdetect=d=0.5:pix_th=0.10"), "black_start", "black_end")
    checks.append(_check("black_frames", not blk, f"黑场 {[(round(a, 1), round(b, 1)) for a, b in blk]}"))
    frz = intervals(_ffmpeg_filter_log(video, vf="freezedetect=n=-60dB:d=2.5"), "freeze_start", "freeze_end")
    checks.append(_check("frozen_frames", not frz, f"静帧 ≥2.5s：{[(round(a, 1), round(b, 1)) for a, b in frz]}",
                         severity="warn"))
    if srt_path and os.path.exists(srt_path):
        with open(srt_path, encoding="utf-8") as fh:
            subs = parse_srt(fh.read())
        overlaps = [(round(a[1], 2), round(b[0], 2)) for a, b in zip(subs, subs[1:]) if b[0] < a[1] - 0.01]
        checks.append(_check("subtitle_overlap", not overlaps, f"字幕重叠 {overlaps}"))
        long_lines = [line for _, _, t in subs for line in t.split("\n") if len(line) > 18]
        checks.append(_check("subtitle_length", not long_lines, f"超过 18 字的字幕可能溢出画面：{long_lines}", "warn"))
    return checks


def _plain(s: str) -> str:
    return re.sub(r"[\s，。、！？…,.!?：:；;“”\"'（）()「」]", "", s)


VIDEO_RUBRIC = (
    "你是短视频成片质检。完整看这条视频（已缩小分辨率），对照脚本找问题。只报真实存在的问题，按严重度分级：\n"
    "high = 必须重做（画面崩坏、肢体畸形、物体穿模、出现乱码文字或错误品牌、人脸畸形、与脚本完全不符）；\n"
    "medium = 建议修（明显 AI 合成感、跳切突兀、字幕遮挡主体）；low = 可接受的小瑕疵。\n"
    '只输出 JSON：{"score": 1-10, "issues": [{"start": 秒, "end": 秒, "severity": "high|medium|low", "problem": "…"}]}\n脚本：\n'
)


def model_review(client, video: str, script: Script, timeline: list[dict], workdir: str) -> dict[str, Any]:
    from .planner import proxy_video

    proxy = proxy_video(video, os.path.join(workdir, "qa_proxy.mp4"), width=480, fps=4)
    audio = os.path.join(workdir, "qa_audio.mp3")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", video, "-vn", "-ac", "1", "-ar", "16000",
                    "-b:a", "48k", audio], check=True, timeout=300)
    brief = "\n".join(f"{x['out_start']:.1f}-{x['out_end']:.1f}s [{x['shot']}/{x['type']}] {x['voiceover'] or x['caption']}"
                      for x in timeline)
    out: dict[str, Any] = {}
    try:
        v = client.chat_json([client.video_part(proxy), {"type": "text", "text": VIDEO_RUBRIC + brief}],
                             max_tokens=1500, temperature=0.1)
        issues = []
        for it in (v.get("issues") if isinstance(v, dict) else None) or []:
            if not isinstance(it, dict):
                continue
            try:
                mid = (float(it.get("start", 0)) + float(it.get("end", it.get("start", 0)))) / 2
            except (TypeError, ValueError):
                mid = -1
            shot = next((x["shot"] for x in timeline if x["out_start"] <= mid < x["out_end"]), None)
            issues.append({**it, "shot": shot})
        out["video"] = {"score": v.get("score") if isinstance(v, dict) else None, "issues": issues}
    except Exception as exc:  # noqa: BLE001
        out["video"] = {"error": str(exc)}
    try:
        expected = "".join(x["voiceover"] for x in timeline if x["voiceover"])
        heard = client.chat([client.audio_part(audio), {"type": "text", "text":
                             "逐字转写这段音频里的中文旁白（只写旁白原文，不写音乐描述，不加时间戳和解释）。"}],
                            max_tokens=1500, temperature=0.0)
        ratio = difflib.SequenceMatcher(None, _plain(expected), _plain(heard)).ratio() if expected else 1.0
        out["voiceover"] = {"similarity": round(ratio, 3), "heard": heard.strip()[:2000]}
    except Exception as exc:  # noqa: BLE001
        out["voiceover"] = {"error": str(exc)}
    return out


CONFIRM_ASK = (
    "下面是同一个 AI 生成镜头的 3 帧原始分辨率截图。评审员在缩小的预览里指出了这些问题：\n{problems}\n"
    "请只根据截图逐条核实：问题是否真实存在，并且明显到普通观众在手机上会注意到？看不清、不确定的一律算不成立。"
    '只输出 JSON：{{"confirmed": true/false, "evidence": "一句话依据"}}'
)


def confirm_issue(client, clip: str, problems: list[str], workdir: str) -> dict:
    """评审模型看的是 360–480p 小样，2026-12-21 实测把几乎每个带手的镜头都报成「手指畸形」，
    还把真实包装说成乱码；照单重做既花钱又改不好。重做前用原片高清帧单独复核，确认了才算。"""
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", clip],
                               capture_output=True, text=True, timeout=60).stdout.strip() or 0)
    parts = []
    for k, frac in enumerate((0.25, 0.5, 0.8)):
        img = os.path.join(workdir, f"confirm_{os.path.basename(clip)}_{k}.jpg")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{dur * frac:.2f}", "-i", clip,
                        "-frames:v", "1", "-vf", "scale=720:-2", img], check=True, timeout=60)
        parts.append(client.image_part(img))
    try:
        d = client.chat_json(parts + [{"type": "text", "text": CONFIRM_ASK.format(problems="\n".join(problems))}],
                             max_tokens=300, temperature=0.0)
        return {"confirmed": bool(d.get("confirmed")) if isinstance(d, dict) else False,
                "evidence": str(d.get("evidence", ""))[:200] if isinstance(d, dict) else ""}
    except Exception as exc:  # noqa: BLE001
        return {"confirmed": False, "evidence": f"复核失败：{exc}"[:200], "error": True}


def high_issues_by_shot(review: dict | None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for it in ((review or {}).get("video") or {}).get("issues") or []:
        if it.get("severity") == "high" and it.get("shot"):
            out.setdefault(it["shot"], []).append(str(it.get("problem", "")))
    return out


def verdict(checks: list[dict], review: dict | None, min_vo_similarity: float = 0.85,
            confirmed: dict[str, bool] | None = None) -> dict[str, Any]:
    """confirmed：{镜头: 复核是否成立}。给了就只把复核成立的 high 问题算作失败；没复核的照旧算（保守）。"""
    fails = [c["name"] for c in checks if c["status"] == "fail"]
    redo: list[str] = []
    incomplete = [k for k in ("video", "voiceover") if review and (review.get(k) or {}).get("error")]
    if incomplete:  # 评审没做完 ≠ 通过
        fails.append("model_review_incomplete:" + ",".join(incomplete))
    if review:
        for it in (review.get("video") or {}).get("issues") or []:
            if it.get("severity") == "high" and it.get("shot"):
                if confirmed is None or confirmed.get(it["shot"], True):
                    redo.append(it["shot"])
        sim = (review.get("voiceover") or {}).get("similarity")
        if sim is not None and sim < min_vo_similarity:
            fails.append(f"voiceover_similarity<{min_vo_similarity}")
    return {"passed": not fails and not redo, "failed_checks": fails, "redo_shots": list(dict.fromkeys(redo)),
            "reviewed_by_model": bool(review) and not incomplete}
