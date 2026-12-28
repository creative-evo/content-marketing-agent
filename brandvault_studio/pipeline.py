"""一条龙：素材 + 主题 → 成片 + 出片凭证 + 质检报告。

每一步的产物落在 out_dir，**已存在就复用**：
- 中断后原样重跑即可续上（生成类动作另有 ledger 防重复扣费）；
- ``stop_after="script"`` / ``"keyframes"`` 是人工门禁：停下给人看，人可以直接改 ``script.json``
  或删掉某张不满意的关键帧，再重跑继续（关键帧确认最便宜，视频最贵，门禁放在两者之间）。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from PIL import Image

from . import compose, planner, qa
from .ledger import Ledger, file_digest, job_key
from brandvault_adapters.ark import ArkError

from .producer import Producer, media_duration
from .spec import VO_LEAD_SEC, ProductFacts, Script, dump_json, duration_profile, load_json, validate_script

log = logging.getLogger("brandvault.studio")
STOPS = ("facts", "refs", "script", "keyframes", "video")
# Seedance 2.6 实测（2026-12-21 账单 usage，每秒）：1080p 48,853–49,106；720p 21,780–21,825。取上沿再留余量，
# 预算是硬上限，估低了会让并发提交略微越线
VIDEO_TOKENS_PER_SEC = {"1080p": 49_200, "720p": 21_900}


def estimate_video_tokens(script: Script, resolution: str, only: set[str] | None = None) -> int:
    return int(sum(s.duration for s in script.shots if s.type == "ai" and (only is None or s.id in only))
               * VIDEO_TOKENS_PER_SEC[resolution])


def _cached(path: str, make, deps: Any):
    """产物与它的输入指纹放在一起；输入变了（换了文档 / 参考视频 / 主题）就重算，不复用旧结果。"""
    dep = hashlib.sha256(json.dumps(deps, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    dep_path = path + ".deps"
    if os.path.exists(path) and _deps_of(path) == dep:
        return load_json(path)
    obj = make()
    dump_json(obj, path)
    with open(dep_path, "w", encoding="utf-8") as fh:
        fh.write(dep)
    return obj


def _deps_of(path: str) -> str:
    if not os.path.exists(path + ".deps"):
        return ""
    with open(path + ".deps", encoding="utf-8") as fh:
        return fh.read()


def contact_sheet(paths: dict[str, str], out: str) -> str:
    ims = [(k, Image.open(p).convert("RGB").resize((270, 480))) for k, p in paths.items()]
    sheet = Image.new("RGB", (280 * min(6, len(ims)), 490 * ((len(ims) + 5) // 6)), "white")
    for i, (_, im) in enumerate(ims):
        sheet.paste(im, ((i % 6) * 280, (i // 6) * 490))
    sheet.save(out, quality=85)
    return out


def fit_voiceovers(script: Script, vo: dict[str, dict], workdir: str) -> list[dict]:
    """旁白比镜头长：≤1.2 倍内用 atempo 提速（听感可接受），更长的记警告，交给质检和人。"""
    warnings = []
    for s in script.shots:
        v = vo.get(s.id)
        if not v:
            continue
        room = s.duration - VO_LEAD_SEC - 0.15
        if v["duration"] <= room:
            continue
        ratio = v["duration"] / room
        if ratio <= 1.25:
            out = os.path.join(workdir, "audio", f"vo_{s.id}.fit.wav")
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", v["path"], "-af", f"atempo={ratio:.3f}",
                            out], check=True, timeout=120)
            v.update(path=out, duration=media_duration(out), tempo=round(ratio, 3))
        else:
            warnings.append({"shot": s.id, "problem": f"旁白 {v['duration']:.1f}s 超出镜头可用 {room:.1f}s"})
    return warnings


def run(client, *, topic: str, product_doc: str, packshot: str, refs: list[str], out_dir: str,
        stop_after: str | None = None, packshot_rotate: int = 0, extra: str = "", model_review: bool = True,
        autofix: bool = True, max_workers: int = 8, resolution: str = "1080p",
        max_video_tokens: int | None = None, target_sec: int | None = None) -> dict[str, Any]:
    """max_video_tokens：视频预算闸门。生成视频前按秒数估算，超出就停下交给人（不花钱）。
    target_sec：时长档位 15 / 30 / 60（None = 原 1 分钟规则，兼容旧项目目录）。"""
    profile = duration_profile(target_sec)
    if stop_after and stop_after not in STOPS:
        raise ValueError(f"stop_after 须为 {STOPS}")
    os.makedirs(out_dir, exist_ok=True)
    work = os.path.join(out_dir, "work")
    os.makedirs(work, exist_ok=True)
    ledger = Ledger(os.path.join(out_dir, "ledger.sqlite3"))
    status: dict[str, Any] = {"out_dir": out_dir, "stage": None}

    # 1. 产品事实与合规边界
    facts_path = os.path.join(out_dir, "facts.json")
    facts = ProductFacts.from_dict(_cached(facts_path,
                                           lambda: planner.extract_facts(client, planner.read_document(product_doc)).__dict__,
                                           {"doc": file_digest(product_doc), "model": client.models["text"]}))
    status["stage"] = "facts"
    if stop_after == "facts":
        return status

    # 2. 参考视频：可用片段与风险
    def analyze_all():
        with ThreadPoolExecutor(max(1, min(4, len(refs)))) as ex:
            res = list(ex.map(lambda p: planner.analyze_reference(client, p, facts, work), refs))
        return {f"ref{i + 1}": r for i, r in enumerate(res)}
    refs_path = os.path.join(out_dir, "refs.json")
    ref_info: dict[str, dict] = _cached(refs_path, analyze_all, {"refs": [file_digest(p) for p in refs],
                                                                 "facts": _deps_of(facts_path)}) if refs else {}
    status["stage"] = "refs"
    if stop_after == "refs":
        return status

    # 3. 脚本（机器校验 + 回喂修改）
    script_path = os.path.join(out_dir, "script.json")
    max_ai_sec = int(max_video_tokens // VIDEO_TOKENS_PER_SEC[resolution]) if max_video_tokens else None
    if profile is not None:
        # 有档位时预算只用来收紧 AI 秒数，不进脚本依赖：继续任务时调高 / 调低预算不会丢掉已审过的脚本与关键帧
        # （2026-12-28 审查 B1：原来调预算会重写脚本、重出关键帧，并绕过关键帧门禁直接出片）。
        # 新预算装不下旧脚本时由下面的重新校验报出来，停给人处理，不自动重写。
        if max_ai_sec is not None:
            max_ai_sec = min(max_ai_sec, profile.max_ai_sec)
        sdeps_in = [topic, extra, _deps_of(facts_path), _deps_of(refs_path), "profile", profile.target]
    else:  # 旧项目（无档位）的依赖哈希保持不变
        sdeps_in = [topic, extra, _deps_of(facts_path), _deps_of(refs_path), max_ai_sec]
    sdeps = hashlib.sha256(json.dumps(sdeps_in, ensure_ascii=False).encode()).hexdigest()[:16]
    if os.path.exists(script_path) and _deps_of(script_path) == sdeps:  # 人可能改过：保留并重新校验
        script = Script.from_dict(load_json(script_path))
        residual = validate_script(script, facts, ref_info, max_ai_sec=max_ai_sec, profile=profile)
    else:
        if os.path.exists(script_path):  # 上游输入变了：旧脚本留底再重写
            os.replace(script_path, script_path + f".{int(datetime.datetime.now().timestamp())}.bak")
        plan_log: list = []
        script, residual = planner.write_script(client, topic, facts, ref_info, extra=extra, log=plan_log,
                                                max_ai_sec=max_ai_sec, profile=profile)
        dump_json(script.to_dict(), script_path)
        with open(script_path + ".deps", "w", encoding="utf-8") as fh:
            fh.write(sdeps)
        dump_json(plan_log, os.path.join(out_dir, "script_rounds.json"))
    status.update(stage="script", script_problems=residual, duration=script.duration)
    if residual:
        status["needs_human"] = "脚本仍有校验问题，修改 script.json 后重跑"
        return status
    if stop_after == "script":
        return status
    # 指纹在实拍对齐（会改内存里的 start/end）之前固定，和 script.json 对得上
    run_id = "studio-" + script.fingerprint()
    redo_key = job_key("qa_redo_round", script=script.fingerprint())  # 每个项目最多一轮自动重做，跨续跑持久化

    # 4. 关键帧（人工门禁点）
    prod = Producer(client, ledger, work, max_workers=max_workers, resolution=resolution,
                    budget_tokens=max_video_tokens, tokens_per_sec=VIDEO_TOKENS_PER_SEC[resolution])
    pack_png = os.path.join(work, f"packshot.{file_digest(packshot)[:8]}.r{packshot_rotate}.png")
    if not os.path.exists(pack_png):
        compose.cutout_packshot(packshot, pack_png, rotate=packshot_rotate)
    keyframes = prod.keyframes(script)
    est = estimate_video_tokens(script, resolution)
    # 自动重做最多再花一个最贵镜头的钱，预算里一起算上
    worst = max([s.duration for s in script.shots if s.type == "ai"] or [0]) * VIDEO_TOKENS_PER_SEC[resolution]
    status.update(stage="keyframes", keyframes_sheet=contact_sheet(keyframes, os.path.join(out_dir, "keyframes.jpg")),
                  estimated_video_tokens=est, estimated_with_redo=int(est + (worst if autofix else 0)))
    if stop_after == "keyframes":
        return status
    committed, need = prod.plan_cost(script, keyframes)
    status.update(video_tokens_committed=committed, video_tokens_needed=need)
    if max_video_tokens is not None and committed + need > max_video_tokens:
        # 整批核算：不够就一段都不提交（避免花一半钱出不了片）
        status["needs_human"] = (f"视频预算不足：已用 / 在途 {committed:,} + 还需 {need:,} > 预算 {max_video_tokens:,}；"
                                 "缩短 ai 镜头、改 still 或调高预算后重跑")
        return status  # 自动重做不预留：有余额才做（见下方），预算是硬上限

    # 5. 视频与声音并行
    with ThreadPoolExecutor(3) as ex:
        f_clips = ex.submit(prod.videos, script, keyframes)
        f_vo = ex.submit(prod.voiceovers, script)
        f_bgm = ex.submit(prod.bgm, script)
        try:
            clips, vo, bgm = f_clips.result(), f_vo.result(), f_bgm.result()
        except ArkError as exc:
            if exc.code != "BudgetExceeded":
                raise
            status["needs_human"] = f"视频预算不足，已停止提交：{exc}"
            return status
    # 之前已经花钱做过的质检重做：每次都并回来（命中台账或续等），不能退回被点名的原镜头
    prior_redo = ledger.get(redo_key)
    if prior_redo and prior_redo["status"] == "done" and (prior_redo["output"] or {}).get("shots"):
        try:
            clips.update(prod.videos(script, keyframes, only=set(prior_redo["output"]["shots"]), tag="r"))
        except ArkError as exc:
            if exc.code != "BudgetExceeded":
                raise
            prod.events.append({"action": "qa_redo_unfinished", "reason": str(exc)[:200]})
    vo_warnings = fit_voiceovers(script, vo, work)
    status["stage"] = "video"
    if stop_after == "video":
        return status

    # 5b. 实拍片段对齐到旁白所说的动作（结果入台账，只做一次）
    for s in script.shots:
        if s.type != "real" or s.start is None or s.end is None:
            continue
        r = ref_info[s.source or ""]
        seg = next((x for x in r.get("usable_segments") or [] if x["start"] - 0.3 <= s.start and s.end <= x["end"] + 0.3), {})
        action = "；".join(x for x in (s.voiceover, seg.get("desc", "")) if x)
        akey = job_key("align", model=client.models["text"], src_file=r["path"], start=s.start, end=s.end, action=action)
        a = ledger.get(akey)
        if a and a["status"] == "done":
            new_start = float(a["output"]["start"])
        else:
            new_start = planner.align_real_start(client, r["path"], float(s.start), float(s.end), action, work,
                                                 seg_lo=seg.get("start"), seg_hi=seg.get("end"))
            ledger.put(akey, kind="align", label=f"align:{s.id}", status="done", output={"start": new_start})
        if abs(new_start - s.start) > 0.05:
            prod.events.append({"shot": s.id, "action": "real_clip_aligned", "from": s.start, "to": new_start})
            length = s.end - s.start
            s.start, s.end = new_start, round(new_start + length, 3)

    # 6. 合成 → 7. 质检（→ 自动重做一次）
    final = os.path.join(out_dir, "final.mp4")
    rounds = []
    for attempt in range(2 if autofix else 1):
        built = compose.assemble(script, facts, ref_info, keyframes, clips, vo, bgm, pack_png, work, final, run_id)
        checks = qa.deterministic(final, script, built["srt"], expected_duration=built["timeline"][-1]["out_end"])
        checks.append({"name": "voiceover_fits", "status": "pass" if built["vo_end"] <= built["timeline"][-1]["out_end"] + 0.05
                       else "fail", "detail": f"最后一句旁白结束于 {built['vo_end']:.2f}s，成片 {built['timeline'][-1]['out_end']:.2f}s"})
        review = None
        if model_review:  # 同一条成片（字节哈希）只评审一次：评审结论不确定，重跑再评可能点名别的镜头去花钱重做
            rkey = job_key("final_review", model=client.models["text"], video_file=final)
            cached = ledger.get(rkey)
            if cached and cached["status"] == "done":
                review = cached["output"]
            else:
                review = qa.model_review(client, final, script, built["timeline"], work)
                if not any((review.get(k) or {}).get("error") for k in ("video", "voiceover")):
                    ledger.put(rkey, kind="review", label="final", status="done", output=review)
        # 复核：只有 ai 镜头可能有生成瑕疵（实拍 / 包装卡是真实素材，报了也是误报）；用原片高清帧确认
        types = {s.id: s.type for s in script.shots}
        confirmed: dict[str, bool] = {}
        evidence: dict[str, dict] = {}
        for sid, problems in qa.high_issues_by_shot(review).items():
            if types.get(sid) != "ai" or sid not in clips:
                confirmed[sid] = False
                evidence[sid] = {"confirmed": False, "evidence": f"{types.get(sid)} 镜头不是生成画面，判为误报"}
                continue
            ckey = job_key("confirm", model=client.models["text"], clip_file=clips[sid], problems=problems)
            c = ledger.get(ckey)
            if c and c["status"] == "done":
                evidence[sid] = c["output"]
            else:
                evidence[sid] = qa.confirm_issue(client, clips[sid], problems, work)
                if not evidence[sid].get("error"):
                    ledger.put(ckey, kind="review", label=f"confirm:{sid}", status="done", output=evidence[sid])
            confirmed[sid] = bool(evidence[sid].get("confirmed"))
        v = qa.verdict(checks, review, confirmed=confirmed)
        rounds.append({"attempt": attempt, "checks": checks, "review": review, "confirm": evidence, "verdict": v})
        redo = [sid for sid in v["redo_shots"] if types.get(sid) == "ai"][:1]  # 最多重做 1 个镜头
        if v["passed"] or not redo or attempt == 1:
            break
        done_before = ledger.get(redo_key)
        if done_before and done_before["status"] == "done":
            prod.events.append({"action": "qa_redo_skipped", "reason": "本项目已用过一次自动重做", "shots": redo})
            break
        try:
            ledger.put(redo_key, kind="qa", label="redo", status="done", output={"shots": redo})
            clips.update(prod.videos(script, keyframes, only=set(redo), tag="r"))  # 独立标签：一定是新任务
            prod.events.append({"action": "qa_redo", "shots": redo})
        except ArkError as exc:
            if exc.code != "BudgetExceeded":
                raise
            prod.events.append({"action": "qa_redo_skipped", "reason": "预算不足", "shots": redo})
            break
    dump_json(rounds, os.path.join(out_dir, "qa.json"))

    manifest = {
        "manifest_version": 1, "run_id": run_id, "created_at": datetime.datetime.now().astimezone().isoformat(),
        "topic": topic,
        "inputs": {"product_doc": {"path": product_doc, "sha256": file_digest(product_doc)},
                   "packshot": {"path": packshot, "sha256": file_digest(packshot)},
                   "refs": {k: {"path": r["path"], "sha256": file_digest(r["path"]), "usable": r["usable"],
                                "compliance_risks": r["compliance_risks"]} for k, r in ref_info.items()}},
        "models": dict(client.models), "script_fingerprint": script.fingerprint(),
        "output": {k: built[k] for k in ("video", "srt", "duration_sec", "sha256")},
        "timeline": built["timeline"], "ai_label": built["ai_label"], "usage": ledger.usage_summary(),
        "auto_actions": prod.events, "voiceover_warnings": vo_warnings, "qa": rounds[-1]["verdict"],
    }
    dump_json(manifest, os.path.join(out_dir, "manifest.json"))
    status.update(stage="done", final=final, qa=rounds[-1]["verdict"], usage=manifest["usage"])
    if not rounds[-1]["verdict"]["passed"]:
        status["needs_human"] = "成片质检未通过（见 qa.json），人工确认后再交付"
    return status

