"""生产：主角设定图 → 关键帧（模型自审，不过关重出一次）→ 图生视频（并行 + 台账）→ 逐句旁白 + 配乐。

人工出片时靠人眼做的三个判断，这里换成机制：
- 关键帧质量（2026-12-21 人工挑出「酱汁太稀」重出）→ 评审模型按清单审，不过关带着问题重出一次；
  评审结论按**图片字节哈希**记入台账，重跑不再重审（否则结论可能变，人工已确认的关键帧会被悄悄换掉）；
- 写实人脸被平台拒（同日 2 段被拒）→ 捕获 FaceRejected，自动改成「只露手部 / 背影」重出首帧再提交一次；
- 中断后找回任务 → 台账（ledger.py），见 ``_video`` 的状态机。

人工覆盖：把 ``keyframes/<镜头id>.override.jpg`` 放进工作目录，该镜头就用这张图（跳过生成与评审）。
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from brandvault_adapters.ark import ArkError

from .ledger import Ledger, file_digest, job_key
from .spec import Script, Shot

log = logging.getLogger("brandvault.studio")

FACELESS = "。人物只出现手部、背影或侧后方，画面中不出现人脸"
VIDEO_SUFFIX = ("。电影级画面，画面稳定流畅，主体外观前后一致。音频只保留真实环境音，"
                "不要人声说话，不要背景音乐，画面中不要出现任何文字")
KEYFRAME_RUBRIC = (
    "你是广告片美术指导，审核这张短视频首帧。逐项检查：1) 是否符合画面描述；2) 画面里有没有任何文字、字母、logo、"
    "包装袋或品牌标识（有就不合格）；3) 有没有清晰正脸（有就不合格）；4) 食物是否诱人、质感真实，有没有畸形的手、"
    "多余肢体、物理不合理；5) 构图是否适合 9:16 竖屏。只输出 JSON："
    '{"ok": true/false, "issues": ["不合格的具体问题，没有就空"]}。画面描述：'
)
SUBMIT_CLAIM_WINDOW = (-15.0, 180.0)  # 「提交中」崩溃后认领平台任务的时间窗（秒，相对最后一次提交尝试）
# 平台明确拒绝、肯定没建任务的错误：行记 failed，不占预算、不进孤儿认领
DEFINITE_REJECTIONS = {"FaceRejected", "InvalidParameter", "Unauthorized", "ModelNotOpen", "RateLimited", "SpendLimit"}
AUDIO_CONCURRENCY = 2      # seed-audio 账号级并发上限很低（2026-12-21 实测 10 路并发被拒）
RATE_LIMIT_RETRIES = 6


def with_rate_limit_retry(fn, sleep=time.sleep):
    """只对 RateLimited 重试：被限流的请求没有建任务、不计费，重试不会重复扣费。"""
    for i in range(RATE_LIMIT_RETRIES):
        try:
            return fn()
        except ArkError as exc:
            if exc.code != "RateLimited" or i == RATE_LIMIT_RETRIES - 1:
                raise
            sleep(min(30.0, 2.0 * (2 ** i)))


def _h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def media_duration(path: str) -> float:
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, timeout=60, check=True)
    try:
        return float(p.stdout.strip())
    except ValueError:
        raise ValueError(f"无法读取时长（可能是空音频）：{path}") from None


def trim_silence(src: str, out: str) -> float:
    """去掉首尾静音（seed-audio 整段旁白实测开头有约 1.7 秒静音），返回时长。"""
    trim = "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-af",
                    f"{trim},areverse,{trim},areverse", "-ar", "48000", "-ac", "2", out],
                   check=True, timeout=120)
    d = media_duration(out)
    if d < 0.2:
        raise ValueError(f"旁白去静音后几乎为空（{d:.2f}s）：{src}")
    return d


class Producer:
    def __init__(self, client, ledger: Ledger, workdir: str, max_workers: int = 8,
                 review_keyframes: bool = True, resolution: str = "1080p", budget_tokens: int | None = None,
                 tokens_per_sec: float = 48_900) -> None:
        """budget_tokens：本项目视频总预算（整个输出目录、跨多次续跑累计）。每次提交前按台账核算，超了就不提交。"""
        self.budget_tokens, self.tokens_per_sec = budget_tokens, tokens_per_sec
        self._budget_lock = threading.Lock()
        self._audio_sem = threading.Semaphore(AUDIO_CONCURRENCY)  # 旁白与配乐共用：账号级并发上限
        self.c, self.ledger, self.dir = client, ledger, workdir
        self.workers, self.review_keyframes, self.resolution = max_workers, review_keyframes, resolution
        for sub in ("keyframes", "clips", "audio"):
            os.makedirs(os.path.join(workdir, sub), exist_ok=True)
        self.events: list[dict] = []   # 自动兜底动作与评审异常的记录，进出片凭证
        self._sleep = getattr(client, "_sleep", time.sleep)

    # ------------------------------------------------------------------ 图
    def _image(self, label: str, prompt: str, refs: list[str], tag: str) -> str:
        """文件名带提示词哈希：提示词不同绝不互相覆盖；台账命中且文件在就复用。"""
        out = os.path.join(self.dir, "keyframes", f"{label}.{tag}.{_h(prompt + '|'.join(refs))}.jpg")
        key = job_key("keyframe", model=self.c.models["image"], prompt=prompt, refs_files=refs or None, tag=tag)
        j = self.ledger.get(key)
        if j and j["status"] == "done" and os.path.exists(out):
            return out
        res = with_rate_limit_retry(lambda: self.c.generate_image(prompt, out, refs=refs or None), self._sleep)
        self.ledger.put(key, kind="keyframe", label=label, status="done", output={"path": out},
                        usage=res.get("usage"), inputs={"prompt": prompt, "refs": refs, "tag": tag})
        return out

    def review_image(self, path: str, description: str) -> dict:
        """评审结论按图片字节缓存：同一张图永远同一个结论。评审失败记为 error（不当作通过）。"""
        key = job_key("review", model=self.c.models["text"], image_file=path, description=description)
        j = self.ledger.get(key)
        if j and j["status"] == "done":
            return j["output"]
        try:
            d = self.c.chat_json([self.c.image_part(path), {"type": "text", "text": KEYFRAME_RUBRIC + description}],
                                 max_tokens=600, temperature=0.1)
            issues = d.get("issues") if isinstance(d, dict) else None
            rv = {"ok": bool(d.get("ok")) if isinstance(d, dict) else False,
                  "issues": [str(x) for x in issues] if isinstance(issues, list) else []}
        except Exception as exc:  # noqa: BLE001
            rv = {"ok": None, "issues": [], "error": f"评审未完成：{exc}"[:300]}
            self.events.append({"action": "keyframe_review_error", "image": os.path.basename(path), "error": rv["error"]})
            return rv  # 不入台账：下次还会再试
        self.ledger.put(key, kind="review", label=os.path.basename(path), status="done", output=rv)
        return rv

    def character_sheet(self, script: Script) -> str | None:
        if not any(s.use_character for s in script.shots):
            return None
        prompt = (f"角色设定照：{script.character}。半身背影与侧后方，站在简洁浅灰色背景前，柔光，"
                  "真实摄影，不出现正脸，画面中不要出现任何文字、logo和品牌标识")
        return self._image("character", prompt, [], "c")

    def keyframe(self, shot: Shot, char: str | None, done: dict[str, str], extra: str = "", tag: str = "a") -> str:
        override = os.path.join(self.dir, "keyframes", f"{shot.id}.override.jpg")
        if os.path.exists(override):
            return override
        refs = ([char] if shot.use_character and char else []) + ([done[shot.ref_shot]] if shot.ref_shot else [])
        prompt = shot.keyframe_prompt + (FACELESS if shot.use_character else "") + extra
        out = self._image(shot.id, prompt, refs, tag)
        if self.review_keyframes and tag == "a":
            rv = self.review_image(out, shot.keyframe_prompt)
            if rv.get("ok") is False:
                self.events.append({"shot": shot.id, "action": "keyframe_regenerated", "issues": rv["issues"]})
                fix = "。务必避免：" + "；".join(rv["issues"])[:300]
                return self.keyframe(shot, char, done, extra=extra + fix, tag="b")  # 只重出一次，不再审
        return out

    def keyframes(self, script: Script) -> dict[str, str]:
        char = self.character_sheet(script)
        ai = [s for s in script.shots if s.type in ("ai", "still")]
        done: dict[str, str] = {}
        pending = list(ai)
        while pending:  # 按 ref_shot 依赖分层并行
            ready = [s for s in pending if not s.ref_shot or s.ref_shot in done]
            if not ready:
                raise ValueError("ref_shot 存在循环或引用了非 ai 镜头")
            with ThreadPoolExecutor(min(self.workers, len(ready))) as ex:
                for s, path in zip(ready, ex.map(lambda s: self.keyframe(s, char, done), ready)):
                    done[s.id] = path
            pending = [s for s in pending if s.id not in done]
        return done

    # ------------------------------------------------------------------ 视频
    def _claim_orphan(self, submitted_at: float) -> str | None:
        """「提交中」时崩溃 / 超时：在平台任务列表里找本地提交时刻附近、台账里没人认领的任务。唯一才认领。"""
        known = {j["remote_id"] for j in self.ledger.all() if j.get("remote_id")}
        lo, hi = submitted_at + SUBMIT_CLAIM_WINDOW[0], submitted_at + SUBMIT_CLAIM_WINDOW[1]
        cands = [t for t in self.c.list_video_tasks(100)
                 if t.get("id") not in known and lo <= float(t.get("created_at") or 0) <= hi
                 and (not t.get("model") or str(t.get("model")).startswith(self.c.models["video"].rsplit("-", 1)[0]))]
        if len(cands) > 1:
            raise ArkError("AmbiguousOrphan", f"提交中断后平台上有 {len(cands)} 个候选任务，无法确定归属，需人工核对",
                           hint="在方舟控制台查看任务，必要时手工写入台账")
        return cands[0]["id"] if cands else None

    def _video(self, shot: Shot, first_frame: str, tag: str = "a") -> str:
        """台账状态机：submitting →（拿到 id）submitted →（平台终态）done / failed。

        - 只有平台明确返回 failed / cancelled / expired 才记 failed；超时、网络错误保持 submitted，重跑时继续轮询；
        - submitting 无 id（提交请求本身超时或进程被杀）：先去平台认领，认领不到再重提。
        """
        prompt = shot.motion_prompt + VIDEO_SUFFIX
        key = self.video_key(shot, first_frame, tag)
        out = os.path.join(self.dir, "clips", f"{shot.id}.{tag}.{key[-8:]}.mp4")
        label = f"video:{shot.id}:{tag}"
        j = self.ledger.get(key)
        if j and j["status"] == "done" and os.path.exists(out):
            return out
        task_id = j["remote_id"] if j and j["status"] in ("submitted", "done") and j["remote_id"] else None
        if not task_id and j and j["status"] == "submitting":
            task_id = self._claim_orphan(float((j["inputs"] or {}).get("submitted_at") or 0))
            if task_id:
                self.events.append({"shot": shot.id, "action": "orphan_task_claimed", "task": task_id})
        if not task_id:
            est = int(shot.duration * self.tokens_per_sec)
            inputs = {"prompt": prompt, "first_frame": first_frame, "tag": tag, "submitted_at": time.time(),
                      "est_tokens": est}
            with self._budget_lock:  # 核算与登记原子化：并发提交不会一起越过预算
                if self.budget_tokens is not None:
                    committed = self.ledger.video_committed_tokens(exclude=key)
                    if committed + est > self.budget_tokens:
                        raise ArkError("BudgetExceeded", f"{shot.id} 预计 {est:,} token，已用 / 在途 {committed:,}，"
                                       f"预算 {self.budget_tokens:,}", False, "缩短 ai 镜头或调高预算")
                self.ledger.put(key, kind="video", label=label, status="submitting", inputs=inputs)

            def attempt() -> str:
                inputs["submitted_at"] = time.time()  # 每次尝试刷新，孤儿认领的时间窗跟着走
                self.ledger.put(key, kind="video", label=label, status="submitting", inputs=inputs)
                return self.c.submit_video(prompt, first_frame=first_frame, duration=int(shot.duration),
                                           resolution=self.resolution)
            try:
                task_id = with_rate_limit_retry(attempt, self._sleep)
            except ArkError as exc:
                if exc.code in DEFINITE_REJECTIONS:  # 肯定没建任务：不留「提交中」幽灵行
                    self.ledger.put(key, kind="video", label=label, status="failed", error=str(exc))
                raise
        self.ledger.put(key, kind="video", label=label, status="submitted", remote_id=task_id)
        try:
            d = self.c.wait_video(task_id, out)
        except ArkError as exc:
            if exc.code == "TaskFailed":
                self.ledger.put(key, kind="video", label=label, status="failed", error=str(exc))
            raise  # 其他错误（超时 / 网络）保持 submitted：重跑只轮询，不重复付费
        self.ledger.put(key, kind="video", label=label, status="done", output={"path": out}, usage=d.get("usage"))
        return out

    def video(self, shot: Shot, keyframes: dict[str, str], char: str | None, tag: str = "a") -> str:
        try:
            return self._video(shot, keyframes[shot.id], tag)
        except ArkError as exc:
            if exc.code != "FaceRejected":
                raise
            # 平台拒绝写实人脸首帧：改成不露脸构图重出首帧，再提交一次（标签与质检重做区分开）
            self.events.append({"shot": shot.id, "action": "face_rejected_regenerated"})
            kf = self.keyframe(shot, char, keyframes, extra=FACELESS + "，只拍手部特写或背影", tag=f"{tag}f")
            keyframes[shot.id] = kf
            return self._video(shot, kf, f"{tag}f")

    def video_key(self, shot: Shot, first_frame: str, tag: str = "a") -> str:
        return job_key("video", model=self.c.models["video"], prompt=shot.motion_prompt + VIDEO_SUFFIX,
                       first_frame_file=first_frame, duration=int(shot.duration), resolution=self.resolution, tag=tag)

    def plan_cost(self, script: Script, keyframes: dict[str, str], only: set[str] | None = None,
                  tag: str = "a") -> tuple[int, int]:
        """（已用 + 在途, 本次还要新花的估算）。生成前整批核算：够就全做，不够一段都不提交，避免花一半出不了片。"""
        need = 0
        for s in script.shots:
            if s.type != "ai" or (only is not None and s.id not in only):
                continue
            j = self.ledger.get(self.video_key(s, keyframes[s.id], tag))
            if not (j and j["status"] in ("done", "submitted", "submitting")):
                need += int(s.duration * self.tokens_per_sec)
        return self.ledger.video_committed_tokens(), need

    def videos(self, script: Script, keyframes: dict[str, str], only: set[str] | None = None,
               tag: str = "a") -> dict[str, str]:
        char = self.character_sheet(script)
        ai = [s for s in script.shots if s.type == "ai" and (only is None or s.id in only)]
        out: dict[str, str] = {}
        errors: dict[str, str] = {}
        budget_hit = False
        with ThreadPoolExecutor(max(1, min(self.workers, len(ai)))) as ex:
            futs = {s.id: ex.submit(self.video, s, keyframes, char, tag) for s in ai}
            for sid, f in futs.items():
                try:
                    out[sid] = f.result()
                except Exception as exc:  # noqa: BLE001
                    errors[sid] = str(exc)
                    budget_hit |= isinstance(exc, ArkError) and exc.code == "BudgetExceeded"
        if errors:
            raise ArkError("BudgetExceeded" if budget_hit else "TaskFailed", "；".join(f"{k}: {v}" for k, v in errors.items())[:800], retryable=True,
                           hint="已完成的镜头已记入台账，原样重跑只补失败 / 未完成的镜头")
        return out

    # ------------------------------------------------------------------ 声音
    def _audio(self, label: str, instruction: str) -> str:
        key = job_key("audio", model=self.c.models["audio"], instruction=instruction)
        out = os.path.join(self.dir, "audio", f"{label}.{key[-8:]}.wav")
        j = self.ledger.get(key)
        if j and j["status"] == "done" and os.path.exists(out):
            return out
        with self._audio_sem:
            res = with_rate_limit_retry(lambda: self.c.generate_audio(instruction, out), self._sleep)
        self.ledger.put(key, kind="audio", label=label, status="done", output={"path": out},
                        usage=res.get("usage"), inputs={"instruction": instruction[:500]})
        return out

    def voiceovers(self, script: Script) -> dict[str, dict[str, Any]]:
        """逐句生成：每句的时长确定，直接对到镜头上，不用再从整段旁白里切静音找边界。"""
        shots = [s for s in script.shots if s.voiceover.strip()]
        voice = script.voice_prompt or "温柔自然的年轻女声，语速舒缓"

        def one(s: Shot) -> dict[str, Any]:
            ins = f"请用{voice}朗读下面这句旁白，只朗读文字本身，不要加背景音乐和音效，不要加任何开场白：\n{s.voiceover}"
            raw = self._audio(f"vo_{s.id}", ins)
            out = os.path.join(self.dir, "audio", f"vo_{s.id}.{file_digest(raw)[:8]}.trim.wav")
            dur = media_duration(out) if os.path.exists(out) else trim_silence(raw, out)
            return {"path": out, "duration": dur, "text": s.voiceover}

        with ThreadPoolExecutor(max(1, min(AUDIO_CONCURRENCY, len(shots)))) as ex:
            return dict(zip([s.id for s in shots], ex.map(one, shots)))

    def bgm(self, script: Script) -> str:
        sec = int(round(script.duration))
        ins = (f"生成一段约{min(sec, 60)}秒的纯音乐背景配乐，不要人声：{script.bgm_prompt or '温暖治愈的生活感配乐'}"
               "，适合美食短片，结尾自然收束")
        return self._audio("bgm", ins)
