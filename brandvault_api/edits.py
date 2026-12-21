"""剪辑出片：时间线解析（同步）+ 渲染任务（异步）。

为什么时间线在提交时同步解析：镜头查找只是本地检索和查表（毫秒级），同步做完能让调用方
在 202 响应里直接看到「用了哪些镜头」，素材不可用（无授权、未解析完、检索不到）也能立刻 422，
而不是排队几分钟后才失败。真正慢的 ffmpeg 渲染放进执行器。

硬规则（策略文档 §1.1「无授权素材 0 条进入成片」「成片 100% 带标识」）：
- 时间线里每个素材都要过 check_license（按 day / channel），blocker 和 major 一律拒绝；
- 渲染前按 sha256 复核素材内容，出片凭证里记录的哈希就是实际用到的字节；
- 隐式标识（元数据）始终写入；显式角标默认开，缺字体时渲染失败而不是静默不加。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
from contextlib import closing
from typing import Any, Callable

from brandvault import check_banned_words, check_license, sha256_file

from . import __version__, errors, schemas, sources
from . import edit_schemas as es
from .render import AudioTrack, Renderer, RenderError, Segment, has_audio
from .tasks import Executor, ThreadPoolTaskExecutor, connect, now_iso

log = logging.getLogger("brandvault_api.edits")

TERMINAL = {"done", "failed"}
DEFAULT_IMAGE_SEC = 3.0
DEFAULT_VOLUME = {"voiceover": 1.0, "bgm": 0.25}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS edits (
    edit_id       TEXT PRIMARY KEY,
    brand_id      TEXT NOT NULL,
    request_id    TEXT,
    request_hash  TEXT NOT NULL,
    status        TEXT NOT NULL,
    progress      INTEGER NOT NULL DEFAULT 0,
    request       TEXT NOT NULL,
    timeline      TEXT NOT NULL,
    audio         TEXT NOT NULL,
    duration_sec  REAL NOT NULL,
    output        TEXT,
    manifest      TEXT,
    error_code    TEXT,
    error_message TEXT,
    retryable     INTEGER,
    attempts      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (brand_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_edits_status ON edits(status);
"""

_JSON_COLS = ("request", "timeline", "audio", "output", "manifest")


class EditStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        with closing(connect(db_path)) as c:
            c.executescript(_SCHEMA)
            c.commit()

    def _row(self, r: sqlite3.Row | None) -> dict[str, Any] | None:
        if r is None:
            return None
        d = dict(r)
        for k in _JSON_COLS:
            d[k] = json.loads(d[k]) if d[k] else None
        d["retryable"] = None if d["retryable"] is None else bool(d["retryable"])
        return d

    def create(self, *, brand_id: str, request_id: str | None, request_hash: str, request: dict,
               timeline: list[dict], audio: list[dict], duration_sec: float) -> dict[str, Any]:
        edit_id = "edt_" + uuid.uuid4().hex
        ts = now_iso()
        with closing(connect(self.db_path)) as c:
            c.execute(
                "INSERT INTO edits(edit_id,brand_id,request_id,request_hash,status,progress,request,timeline,audio,"
                "duration_sec,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (edit_id, brand_id, request_id, request_hash, "queued", 0, json.dumps(request, ensure_ascii=False),
                 json.dumps(timeline, ensure_ascii=False), json.dumps(audio, ensure_ascii=False), duration_sec,
                 ts, ts),
            )
            c.commit()
        return self.get(edit_id)  # type: ignore[return-value]

    def get(self, edit_id: str) -> dict[str, Any] | None:
        with closing(connect(self.db_path)) as c:
            return self._row(c.execute("SELECT * FROM edits WHERE edit_id=?", (edit_id,)).fetchone())

    def find(self, brand_id: str, request_id: str) -> dict[str, Any] | None:
        with closing(connect(self.db_path)) as c:
            return self._row(c.execute("SELECT * FROM edits WHERE brand_id=? AND request_id=?",
                                       (brand_id, request_id)).fetchone())

    def unfinished(self) -> list[str]:
        with closing(connect(self.db_path)) as c:
            rows = c.execute("SELECT edit_id FROM edits WHERE status NOT IN ('done','failed') "
                             "ORDER BY created_at").fetchall()
        return [r["edit_id"] for r in rows]

    def update(self, edit_id: str, **fields: Any) -> None:
        for k in _JSON_COLS:
            if k in fields and fields[k] is not None:
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        if "retryable" in fields and fields["retryable"] is not None:
            fields["retryable"] = int(bool(fields["retryable"]))
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        with closing(connect(self.db_path)) as c:
            c.execute(f"UPDATE edits SET {cols} WHERE edit_id=?", (*fields.values(), edit_id))
            c.commit()

    def requeue(self, edit_id: str, from_statuses: tuple[str, ...]) -> bool:
        marks = ",".join("?" for _ in from_statuses)
        with closing(connect(self.db_path)) as c:
            cur = c.execute(
                f"UPDATE edits SET status='queued', progress=0, error_code=NULL, error_message=NULL, "
                f"retryable=NULL, updated_at=? WHERE edit_id=? AND status IN ({marks})",
                (now_iso(), edit_id, *from_statuses),
            )
            c.commit()
            return cur.rowcount == 1


def _request_hash(req: es.EditRequest) -> str:
    raw = json.dumps(req.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _safe_segment(s: str) -> str:
    """对象 key 里的品牌目录名：只留安全字符，其余换成哈希，避免路径注入。"""
    if re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", s):
        return s
    return "b_" + hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def _license_problem(asset, day: str, channel: str | None) -> str | None:
    bad = [v.code for v in check_license(asset.license, day, channel) if v.severity in ("blocker", "major")]
    if channel is None and asset.license is not None and asset.license.channels:
        # License.is_valid_on 不传渠道时不比渠道；出片场景下「没说投哪」不能当成「哪都能投」
        bad.append("LICENSE_CHANNEL_REQUIRED")
    return ",".join(bad) if bad else None


def _today() -> str:
    return datetime.date.today().isoformat()


class EditService:
    def __init__(self, svc, renderer: Renderer | None = None,
                 executor_factory: Callable[[Callable[[str], None]], Executor] | None = None,
                 env: dict[str, str] | None = None, recover: bool = True) -> None:
        env = dict(os.environ if env is None else env)
        self.svc = svc
        self.store = EditStore(svc.settings.db_path)
        self.renderer = renderer or Renderer(timeout_sec=float(env.get("BRANDVAULT_RENDER_TIMEOUT") or 900))
        self.url_hosts = sources.allowed_hosts(env)
        self.url_max_bytes = sources.max_bytes(env)
        self.font_file = env.get("BRANDVAULT_FONT_FILE") or None
        workers = int(env.get("BRANDVAULT_RENDER_WORKERS") or 1)  # ffmpeg 吃满 CPU，默认串行
        factory = executor_factory or (lambda run: ThreadPoolTaskExecutor(run, workers))
        self.executor = factory(self.run_edit)
        if recover:
            self.recover_unfinished()

    # ------------------------------------------------------------ 生命周期
    def recover_unfinished(self) -> list[str]:
        ids = self.store.unfinished()
        for eid in ids:
            self.store.requeue(eid, from_statuses=("queued", "rendering", "uploading"))
            self._dispatch(eid)
        return ids

    def shutdown(self) -> None:
        self.executor.shutdown(wait=True)

    def _dispatch(self, edit_id: str) -> None:
        try:
            self.executor.submit(edit_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("dispatch edit %s failed", edit_id)
            self.store.update(edit_id, status="failed", error_code="E5006", error_message="执行队列不可用",
                              retryable=True)
            raise errors.unavailable("执行队列不可用，请稍后重试") from exc

    # ------------------------------------------------------------ 提交
    def submit(self, req: es.EditRequest) -> es.EditAccepted:
        h = _request_hash(req)
        if req.request_id:
            prev = self.store.find(req.brand_id, req.request_id)
            if prev is not None:
                return self._dedupe(prev, h)
        timeline, audio, total = self._resolve(req)
        try:
            e = self.store.create(brand_id=req.brand_id, request_id=req.request_id, request_hash=h,
                                  request=req.model_dump(mode="json"), timeline=timeline, audio=audio,
                                  duration_sec=total)
        except sqlite3.IntegrityError:  # 并发同键提交：交给先到的那个
            return self._dedupe(self.store.find(req.brand_id, req.request_id or ""), h)  # type: ignore[arg-type]
        self._dispatch(e["edit_id"])
        e = self.store.get(e["edit_id"])
        return es.EditAccepted(edit_id=e["edit_id"], status=e["status"], deduplicated=False,
                               duration_sec=e["duration_sec"], timeline=e["timeline"])

    def _dedupe(self, prev: dict, h: str) -> es.EditAccepted:
        if prev["request_hash"] != h:
            raise errors.conflict(f"request_id {prev['request_id']} 已用于另一份不同的剪辑请求")
        if prev["status"] == "failed" and self.store.requeue(prev["edit_id"], from_statuses=("failed",)):
            self._dispatch(prev["edit_id"])  # 同键重提 = 重试失败的渲染
        elif prev["status"] not in TERMINAL:
            self._dispatch(prev["edit_id"])  # 幂等：保证非终态任务一定在执行器里
        prev = self.store.get(prev["edit_id"])
        return es.EditAccepted(edit_id=prev["edit_id"], status=prev["status"], deduplicated=True,
                               duration_sec=prev["duration_sec"], timeline=prev["timeline"])

    def _resolve(self, req: es.EditRequest) -> tuple[list[dict], list[dict], float]:
        day = _today()  # 授权按出片当天判定，调用方不能指定
        timeline: list[dict] = []
        used: set[str] = set()
        t = 0.0
        with self.svc._store() as s:  # noqa: SLF001
            brand = s.get_brand(req.brand_id)
            if brand is None:
                raise errors.not_found(f"品牌不存在：{req.brand_id}")
            for i, c in enumerate(req.clips):
                n = i + 1
                hits = check_banned_words(c.caption, brand)  # 字幕会烧进画面，禁用词必须在出片前拦住
                if hits:
                    words = "、".join(sorted({v.detail["word"] for v in hits}))
                    raise errors.not_usable(f"片段 {n}：字幕命中品牌禁用词（{words}）")
                chunk_id, score = c.chunk_id, None
                if c.query:
                    hit = self._pick_by_query(req, c.query, day, used)
                    if hit is None:
                        raise errors.not_usable(f"片段 {n}：检索「{c.query}」没有可用镜头（需已授权、未被本时间线使用）")
                    chunk_id, score = hit.chunk_id, hit.score
                if chunk_id:
                    ch = s.get_chunk(chunk_id)
                    if ch is None or ch.brand_id != req.brand_id:
                        raise errors.not_found(f"片段 {n}：镜头不存在：{chunk_id}")
                    asset = s.get_asset(ch.asset_uid)
                    if ch.kind == "shot" and ch.start_ts is not None and ch.end_ts is not None:
                        kind, src_start, src_end = "video", float(ch.start_ts), float(ch.end_ts)
                    elif ch.kind == "image":
                        kind, src_start, src_end = "image", 0.0, 0.0
                    else:
                        raise errors.not_usable(f"片段 {n}：{chunk_id} 是 {ch.kind} 单元，不是画面镜头")
                else:
                    asset = s.get_asset(c.asset_uid or "")
                    if asset is None or asset.brand_id != req.brand_id:
                        raise errors.not_found(f"片段 {n}：素材不存在：{c.asset_uid}")
                    atype = asset.asset_type.value
                    if atype == "video":
                        kind = "video"
                        src_start = c.start_ts or 0.0
                        src_end = c.end_ts if c.end_ts is not None else asset.duration_sec
                        if src_end is None:
                            raise errors.not_usable(f"片段 {n}：素材时长未知，请给出 end_ts")
                        if asset.duration_sec is not None and src_end > asset.duration_sec + 0.05:
                            raise errors.not_usable(f"片段 {n}：end_ts 超出素材时长 {asset.duration_sec:.2f}s")
                    elif atype in ("image", "logo"):
                        kind, src_start, src_end = "image", 0.0, 0.0
                    else:
                        raise errors.not_usable(f"片段 {n}：素材类型 {atype} 不能作为画面")
                if asset is None or asset.status != "ready":
                    raise errors.not_usable(f"片段 {n}：素材尚未解析完成")
                problem = _license_problem(asset, day, req.channel)
                if problem:
                    raise errors.not_usable(f"片段 {n}：素材 {asset.asset_uid} 授权不可用于出片（{problem}）")

                if kind == "video":
                    span = src_end - src_start
                    d = min(c.duration_sec, span) if c.duration_sec else span
                    src_end = src_start + d
                else:
                    d = c.duration_sec or DEFAULT_IMAGE_SEC
                    src_end = d
                if d < es.MIN_CLIP_SEC:
                    raise errors.not_usable(f"片段 {n}：时长 {d:.2f}s 太短（至少 {es.MIN_CLIP_SEC}s）")
                if chunk_id:
                    used.add(chunk_id)
                timeline.append({
                    "index": i, "asset_uid": asset.asset_uid, "chunk_id": chunk_id, "kind": kind,
                    "source_start": round(src_start, 3), "source_end": round(src_end, 3),
                    "out_start": round(t, 3), "out_end": round(t + d, 3), "caption": c.caption,
                    "matched_by": "query" if c.query else ("chunk" if c.chunk_id else "asset"),
                    "query": c.query, "score": score,
                    "license_id": asset.license.license_id if asset.license else None,
                })
                t += d
            if t > es.MAX_TOTAL_SEC:
                raise errors.bad_request(f"成片总时长 {t:.1f}s 超过上限 {es.MAX_TOTAL_SEC:.0f}s")

            audio: list[dict] = []
            for k, a in enumerate(req.audio):
                item: dict[str, Any] = {"role": a.role, "volume": a.volume if a.volume is not None
                                        else DEFAULT_VOLUME[a.role], "offset_sec": a.offset_sec}
                if a.asset_uid:
                    asset = s.get_asset(a.asset_uid)
                    if asset is None or asset.brand_id != req.brand_id:
                        raise errors.not_found(f"音轨 {k + 1}：素材不存在：{a.asset_uid}")
                    if asset.asset_type.value not in ("audio", "video") or asset.status != "ready":
                        raise errors.not_usable(f"音轨 {k + 1}：素材不是已解析完成的音频 / 视频")
                    problem = _license_problem(asset, day, req.channel)
                    if problem:
                        raise errors.not_usable(f"音轨 {k + 1}：素材 {a.asset_uid} 授权不可用于出片（{problem}）")
                    item["asset_uid"] = a.asset_uid
                    item["license_id"] = asset.license.license_id if asset.license else None
                else:
                    item["source_url_host"] = sources.check_url(a.source_url or "", self.url_hosts)
                audio.append(item)
        return timeline, audio, round(t, 3)

    def _pick_by_query(self, req: es.EditRequest, query: str, day: str, used: set[str]):
        res = self.svc.search(schemas.SearchRequest(
            query=query, top_k=30, brand_id=req.brand_id, channel=req.channel, day=day, require_commercial=True))
        for h in res.hits:
            if h.chunk_id in used:
                continue
            if h.kind == "shot" and h.start_ts is not None and h.end_ts is not None:
                return h
            if h.kind == "image":
                return h
        return None

    # ------------------------------------------------------------ 查询 / 下载
    def get(self, edit_id: str) -> es.EditOut:
        e = self.store.get(edit_id)
        if e is None:
            raise errors.not_found(f"剪辑任务不存在：{edit_id}")
        return es.EditOut(
            edit_id=e["edit_id"], brand_id=e["brand_id"], request_id=e["request_id"], status=e["status"],
            progress=e["progress"], duration_sec=e["duration_sec"], timeline=e["timeline"],
            audio=[{k: v for k, v in a.items() if k != "license_id"} for a in e["audio"]],
            output=e["output"], manifest=e["manifest"], error_code=e["error_code"],
            error_message=e["error_message"], retryable=e["retryable"],
            created_at=e["created_at"], updated_at=e["updated_at"],
        )

    def output_object(self, edit_id: str, which: str) -> str:
        e = self.store.get(edit_id)
        if e is None:
            raise errors.not_found(f"剪辑任务不存在：{edit_id}")
        if e["status"] != "done" or not e["output"]:
            raise errors.ApiError(409, "E5003", f"剪辑任务尚未完成（status={e['status']}）", False)
        key = e["output"]["video_object_key"] if which == "video" else e["output"].get("subtitles_object_key")
        if not key:
            raise errors.not_found("该成片没有字幕（时间线里没有 caption）")
        return key

    # ------------------------------------------------------------ 执行
    def run_edit(self, edit_id: str) -> None:
        e = self.store.get(edit_id)
        if e is None or e["status"] in TERMINAL:
            return
        req = e["request"]
        fetched: list[str] = []
        downloads: list[str] = []
        workdir = tempfile.mkdtemp(prefix="edit-")
        fetcher = self.svc.fetcher
        day = _today()
        try:
            # 放在 try 里：库忙抛错也会落成 failed，而不是停在 queued 没人管
            self.store.update(edit_id, status="rendering", progress=0, attempts=int(e["attempts"] or 0) + 1)
            sources_meta: list[dict] = []
            assets_cache: dict[str, Any] = {}

            def asset_path(uid: str) -> str:
                if uid not in assets_cache:
                    with self.svc._store() as s:  # noqa: SLF001
                        a = s.get_asset(uid)
                    if a is None or not a.meta.get("object_key"):
                        raise errors.object_unavailable(f"素材 {uid} 没有对象存储位置")
                    # 渲染时重新校验授权：失败重试、重启恢复、排队期间授权可能已过期或被改
                    problem = _license_problem(a, day, req.get("channel"))
                    if problem:
                        raise errors.not_usable(f"素材 {uid} 授权已不可用于出片（{problem}）")
                    path = fetcher.fetch(a.meta["object_key"])
                    fetched.append(path)
                    if sha256_file(path) != a.sha256:  # 凭证里的哈希必须是实际用到的字节
                        raise errors.ApiError(422, errors.TASK_OBJECT_MISMATCH,
                                              f"素材 {uid} 的存储内容与入库哈希不一致", False)
                    assets_cache[uid] = (a, path)
                return assets_cache[uid][1]

            segments = []
            for item in e["timeline"]:
                p = asset_path(item["asset_uid"])
                a = assets_cache[item["asset_uid"]][0]
                segments.append(Segment(path=p, kind=item["kind"], start=item["source_start"],
                                        duration=round(item["out_end"] - item["out_start"], 3),
                                        caption=item["caption"]))
                sources_meta.append({
                    "index": item["index"], "asset_uid": a.asset_uid, "sha256": a.sha256,
                    "chunk_id": item["chunk_id"], "source_start": item["source_start"],
                    "source_end": item["source_end"], "license": a.license.to_dict() if a.license else None,
                })

            tracks, audio_meta = [], []
            for k, a in enumerate(req.get("audio") or []):
                saved = e["audio"][k]
                if a.get("asset_uid"):
                    path = asset_path(a["asset_uid"])
                    asset = assets_cache[a["asset_uid"]][0]
                    if not has_audio(path):
                        raise errors.not_usable(f"音轨素材 {asset.asset_uid} 没有音频流")
                    audio_meta.append({"role": saved["role"], "asset_uid": asset.asset_uid, "sha256": asset.sha256,
                                       "license": asset.license.to_dict() if asset.license else None})
                else:
                    suffix = os.path.splitext(a["source_url"].split("?")[0])[1]
                    path = sources.download(a["source_url"], self.url_hosts, self.url_max_bytes, suffix=suffix)
                    downloads.append(path)
                    audio_meta.append({"role": saved["role"], "source_url_host": saved.get("source_url_host"),
                                       "sha256": sha256_file(path)})
                tracks.append(AudioTrack(path=path, volume=float(saved["volume"]), offset=float(saved["offset_sec"])))

            w, h = (int(x) for x in req["resolution"].split("x"))
            label = req.get("ai_label") or {}
            implicit = {"AIGC": {"Label": "1", "ContentProducer": f"brandvault/{__version__}",
                                 "ProduceID": edit_id, "ReservedCode1": "", "ContentPropagator": "",
                                 "PropagateID": "", "ReservedCode2": ""}}
            metadata = {"comment": json.dumps(implicit, ensure_ascii=False, separators=(",", ":")),
                        "AIGC": json.dumps(implicit["AIGC"], ensure_ascii=False, separators=(",", ":"))}

            def progress(p: int) -> None:
                self.store.update(edit_id, progress=max(0, min(99, int(p))))

            res = self.renderer.render(
                segments, workdir, width=w, height=h, fps=int(req["fps"]),
                keep_original_audio=bool(req.get("keep_original_audio", True)), audio=tracks,
                burn_captions=bool(req.get("burn_captions", True)),
                label_text=label.get("text") or "AI生成",
                metadata=metadata, font_file=self.font_file, on_progress=progress,
            )

            self.store.update(edit_id, status="uploading", progress=97)
            base = f"renders/{_safe_segment(e['brand_id'])}/{edit_id}"
            fetcher.put(res.video_path, base + ".mp4")
            srt_key = None
            if res.srt_path:
                srt_key = base + ".srt"
                fetcher.put(res.srt_path, srt_key)
            output = {"video_object_key": base + ".mp4", "subtitles_object_key": srt_key, "sha256": res.sha256,
                      "size_bytes": res.size_bytes, "duration_sec": res.duration_sec, "width": res.width,
                      "height": res.height}
            manifest = {
                "manifest_version": 1, "edit_id": edit_id, "brand_id": e["brand_id"],
                "request_id": e["request_id"], "created_at": now_iso(),
                "license_check": {"day": day, "channel": req.get("channel")},
                "sources": sources_meta, "audio": audio_meta,
                "ai_label": {"explicit": True, "text": label.get("text") or "AI生成",
                             "implicit": implicit},
                "renderer": {"name": "brandvault-ffmpeg", "service_version": __version__,
                             "ffmpeg": res.ffmpeg_version},
                "output": output,
            }
            self.store.update(edit_id, status="done", progress=100, output=output, manifest=manifest)
        except RenderError as exc:
            log.warning("edit %s render failed: %s", edit_id, exc.message)
            self.store.update(edit_id, status="failed", error_code=errors.TASK_RENDER_FAILED,
                              error_message=f"{exc.code}: {exc.message}"[:500], retryable=exc.retryable)
        except errors.ApiError as exc:
            self.store.update(edit_id, status="failed", error_code=exc.error_code, error_message=exc.message[:500],
                              retryable=exc.retryable)
        except Exception as exc:  # noqa: BLE001
            log.exception("edit %s failed", edit_id)
            self.store.update(edit_id, status="failed", error_code=errors.TASK_RENDER_FAILED,
                              error_message=f"内部错误（{type(exc).__name__}）", retryable=True)
        finally:
            release = getattr(fetcher, "release", None)
            if release:
                for p in fetched:
                    release(p)
            for p in downloads:
                try:
                    os.unlink(p)
                except OSError:
                    pass
            shutil.rmtree(workdir, ignore_errors=True)


_ATTACH_LOCK = threading.Lock()


def edit_service(svc) -> EditService:
    """每个 BrandvaultService 挂一个 EditService（同库、同对象存储、同 embedder）。"""
    es_ = getattr(svc, "_edits", None)
    if es_ is None:
        with _ATTACH_LOCK:  # 路由在线程池里跑，首个并发请求不能各建一个执行器
            es_ = getattr(svc, "_edits", None)
            if es_ is None:
                es_ = EditService(svc)
                svc._edits = es_  # noqa: SLF001
    return es_
