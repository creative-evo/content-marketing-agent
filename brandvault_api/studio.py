"""AI 故事短片（/ai/studio）与脚本规划（/ai/briefs/plan）：提交 202，后台执行，轮询查询。

与 /ai/edits 同一套纪律：
- request_id 幂等：同 brand_id + request_id + 同请求 → 返回原任务；请求不同 → 409 E5003；
  原任务 failed 时同键重提 = 重试；
- 任务表在同一个 SQLite（逻辑库只有一个），进程重启时未终结的任务重新入队；
- 方舟 key 未配置时**提交即 503**，不排队后才失败。

studio 为什么能放心重跑：brandvault_studio 的每一步产物落在任务工作目录（BRANDVAULT_STUDIO_ROOT/<job_id>），
付费生成另有台账（ledger.sqlite3）防重复扣费；中断、重启、resume 都是「原样再跑一遍」，已花的钱不会再花。
执行时逐阶段推进（facts → refs → script → keyframes → video → 成片），每一步都命中前一步缓存，以此得到进度。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import uuid
from contextlib import closing
from typing import Any, Callable

from . import errors, sources
from . import studio_schemas as ss
from .tasks import Executor, ThreadPoolTaskExecutor, connect, now_iso

log = logging.getLogger("brandvault_api.studio")

TERMINAL = {"done", "failed", "needs_human"}
STAGE_PROGRESS = {"facts": 10, "refs": 20, "script": 30, "keyframes": 50, "video": 80, "done": 100}

_COMMON_COLS = """
    brand_id      TEXT NOT NULL,
    request_id    TEXT,
    request_hash  TEXT NOT NULL,
    status        TEXT NOT NULL,
    progress      INTEGER NOT NULL DEFAULT 0,
    request       TEXT NOT NULL,
    result        TEXT,
    error_code    TEXT,
    error_message TEXT,
    retryable     INTEGER,
    attempts      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (brand_id, request_id)
"""


class JobStore:
    """一张任务表：主键列名 = id_col，JSON 列 request / result。studio 与 plan 各一张。"""

    def __init__(self, db_path: str, table: str, id_col: str, prefix: str, extra_cols: str = "") -> None:
        self.db_path, self.table, self.id_col, self.prefix = db_path, table, id_col, prefix
        with closing(connect(db_path)) as c:
            c.executescript(f"CREATE TABLE IF NOT EXISTS {table} ({id_col} TEXT PRIMARY KEY, {extra_cols}{_COMMON_COLS});"
                            f"CREATE INDEX IF NOT EXISTS idx_{table}_status ON {table}(status);")
            c.commit()

    def _row(self, r: sqlite3.Row | None) -> dict[str, Any] | None:
        if r is None:
            return None
        d = dict(r)
        for k in ("request", "result"):
            d[k] = json.loads(d[k]) if d[k] else None
        d["retryable"] = None if d["retryable"] is None else bool(d["retryable"])
        d["id"] = d[self.id_col]
        return d

    def create(self, *, brand_id: str, request_id: str | None, request_hash: str, request: dict) -> dict[str, Any]:
        jid = self.prefix + uuid.uuid4().hex
        ts = now_iso()
        with closing(connect(self.db_path)) as c:
            c.execute(f"INSERT INTO {self.table}({self.id_col},brand_id,request_id,request_hash,status,progress,request,"
                      "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      (jid, brand_id, request_id, request_hash, "queued", 0, json.dumps(request, ensure_ascii=False),
                       ts, ts))
            c.commit()
        return self.get(jid)  # type: ignore[return-value]

    def get(self, jid: str) -> dict[str, Any] | None:
        with closing(connect(self.db_path)) as c:
            return self._row(c.execute(f"SELECT * FROM {self.table} WHERE {self.id_col}=?", (jid,)).fetchone())

    def find(self, brand_id: str, request_id: str) -> dict[str, Any] | None:
        with closing(connect(self.db_path)) as c:
            return self._row(c.execute(f"SELECT * FROM {self.table} WHERE brand_id=? AND request_id=?",
                                       (brand_id, request_id)).fetchone())

    def unfinished(self) -> list[str]:
        with closing(connect(self.db_path)) as c:
            rows = c.execute(f"SELECT {self.id_col} FROM {self.table} WHERE status IN ('queued','running') "
                             "ORDER BY created_at").fetchall()
        return [r[0] for r in rows]

    def update(self, jid: str, **fields: Any) -> None:
        for k in ("request", "result"):
            if k in fields and fields[k] is not None:
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        if "retryable" in fields and fields["retryable"] is not None:
            fields["retryable"] = int(bool(fields["retryable"]))
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        with closing(connect(self.db_path)) as c:
            c.execute(f"UPDATE {self.table} SET {cols} WHERE {self.id_col}=?", (*fields.values(), jid))
            c.commit()

    def requeue(self, jid: str, from_statuses: tuple[str, ...], request: dict | None = None) -> bool:
        marks = ",".join("?" for _ in from_statuses)
        extra, args = ("", ()) if request is None else (", request=?", (json.dumps(request, ensure_ascii=False),))
        with closing(connect(self.db_path)) as c:
            cur = c.execute(
                f"UPDATE {self.table} SET status='queued', error_code=NULL, error_message=NULL, retryable=NULL, "
                f"updated_at=?{extra} WHERE {self.id_col}=? AND status IN ({marks})",
                (now_iso(), *args, jid, *from_statuses))
            c.commit()
            return cur.rowcount == 1


def _strip_query(v: Any) -> Any:
    if isinstance(v, str) and v.startswith(("http://", "https://")):
        return v.split("?", 1)[0]
    return v


def _hash(model) -> str:
    """幂等哈希。预签名 URL 只取到路径：同一文件重新签名后重提同一 request_id 不算「不同请求」（审查应修 2）。"""
    d = model.model_dump(mode="json")
    for k in ("packshot_url",):
        if k in d:
            d[k] = _strip_query(d[k])
    if "ref_urls" in d:
        d["ref_urls"] = [_strip_query(u) for u in d["ref_urls"]]
    return hashlib.sha256(json.dumps(d, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def ark_key_problem(env: dict[str, str]) -> str | None:
    """方舟 key 是否可用（不返回 key 本身）。"""
    from brandvault_adapters.ark import ArkError, load_api_key
    try:
        load_api_key(env)
    except ArkError:
        return "AI 生成服务未配置（服务端缺 ARK_API_KEY / ARK_API_KEY_FILE），请联系管理员"
    except OSError:
        return "AI 生成服务的密钥文件不可读（ARK_API_KEY_FILE），请联系管理员"
    return None


def _no_key(msg: str) -> errors.ApiError:
    return errors.ApiError(503, "E5006", msg, False)  # 配置问题：重试没用


_PATH_RE = __import__("re").compile(r"(/[\w.\-]+){2,}")


def _ark_failure(exc) -> tuple[str, str, bool]:
    msg = f"{exc.code}: {exc.message}" + (f"（{exc.hint}）" if getattr(exc, "hint", "") else "")
    return errors.TASK_PIPELINE_FAILED, _PATH_RE.sub("<path>", msg)[:500], bool(exc.retryable)


class _JobService:
    store: JobStore
    noun = "任务"

    def _init_executor(self, run: Callable[[str], None], workers: int,
                       executor_factory: Callable[[Callable[[str], None]], Executor] | None, recover: bool) -> None:
        factory = executor_factory or (lambda r: ThreadPoolTaskExecutor(r, workers))
        self.executor = factory(run)
        if recover:
            self.recover_unfinished()

    def recover_unfinished(self) -> list[str]:
        ids = self.store.unfinished()
        for jid in ids:
            self.store.requeue(jid, from_statuses=("queued", "running"))
            self._dispatch(jid)
        return ids

    def shutdown(self) -> None:
        self.executor.shutdown(wait=True)

    def _dispatch(self, jid: str) -> None:
        try:
            self.executor.submit(jid)
        except Exception as exc:  # noqa: BLE001
            log.exception("dispatch %s failed", jid)
            self.store.update(jid, status="failed", error_code="E5006", error_message="执行队列不可用", retryable=True)
            raise errors.unavailable("执行队列不可用，请稍后重试") from exc

    def _submit(self, req, check: Callable[[], None]) -> dict[str, Any]:
        h = _hash(req)
        if req.request_id:
            prev = self.store.find(req.brand_id, req.request_id)
            if prev is not None:
                return self._dedupe(prev, h)
        check()
        try:
            j = self.store.create(brand_id=req.brand_id, request_id=req.request_id, request_hash=h,
                                  request=req.model_dump(mode="json"))
        except sqlite3.IntegrityError:  # 并发同键：交给先到的
            return self._dedupe(self.store.find(req.brand_id, req.request_id or ""), h)  # type: ignore[arg-type]
        self._dispatch(j["id"])
        return self.store.get(j["id"])  # type: ignore[return-value]

    def _dedupe(self, prev: dict, h: str) -> dict[str, Any]:
        if prev["request_hash"] != h:
            raise errors.conflict(f"request_id {prev['request_id']} 已用于另一份不同的{self.noun}请求")
        if prev["status"] == "failed" and self.store.requeue(prev["id"], from_statuses=("failed",)):
            self._dispatch(prev["id"])  # 同键重提 = 重试失败任务
        elif prev["status"] not in TERMINAL:
            self._dispatch(prev["id"])  # 保证非终态任务一定在执行器里（执行器按 id 去重）
        return self.store.get(prev["id"])  # type: ignore[return-value]

    def _get(self, jid: str) -> dict[str, Any]:
        j = self.store.get(jid)
        if j is None:
            raise errors.not_found(f"{self.noun}不存在：{jid}")
        return j


# =========================================================================== studio
class StudioService(_JobService):
    noun = "短片任务"

    def __init__(self, svc, *, env: dict[str, str] | None = None,
                 client_factory: Callable[[str], Any] | None = None,
                 executor_factory: Callable[[Callable[[str], None]], Executor] | None = None,
                 recover: bool = True) -> None:
        self.svc = svc
        self.env = dict(os.environ if env is None else env)
        self.store = JobStore(svc.settings.db_path, "studio_jobs", "job_id", "stu_")
        root = self.env.get("BRANDVAULT_STUDIO_ROOT") or os.path.join(
            os.path.dirname(os.path.abspath(svc.settings.object_root)), "studio")
        self.root = os.path.abspath(root)
        self.client_factory = client_factory or self._default_client
        self.max_workers = int(self.env.get("BRANDVAULT_STUDIO_PARALLEL") or 4)  # 单任务内并发生成数
        workers = int(self.env.get("BRANDVAULT_STUDIO_WORKERS") or 1)  # 同时跑几条片（付费 + ffmpeg，默认串行）
        # 全局花费闸门（2026-12-28 审查 B2）：按 UTC 自然日累计各任务申报的视频预算 + 排队上限。
        # 单任务硬预算由 pipeline 台账保证；这里防的是「无限提交 / 无限调高预算」。
        self.daily_video_tokens = int(self.env.get("BRANDVAULT_STUDIO_DAILY_VIDEO_TOKENS") or 3_000_000)
        self.max_active = int(self.env.get("BRANDVAULT_STUDIO_MAX_ACTIVE") or 6)
        self._quota_lock = threading.Lock()
        self._init_executor(self.run_job, workers, executor_factory, recover)

    def _check_quota(self, add_tokens: int, exclude_job: str | None = None, count_active: bool = True) -> None:
        """调用方须持有 _quota_lock。今日已申报预算 + 本次 > 日上限 → 429 E5011；排队 / 运行中达上限 → 429 E5012。"""
        day = now_iso()[:10]
        with closing(connect(self.store.db_path)) as c:
            rows = c.execute(f"SELECT job_id, status, request, created_at FROM {self.store.table} "
                             "WHERE created_at >= ? OR status IN ('queued','running')", (day,)).fetchall()
        reserved = active = 0
        for jid, status, request, created in rows:
            if jid == exclude_job:
                continue
            if status in ("queued", "running"):
                active += 1
            if created >= day:
                reserved += int(json.loads(request).get("max_video_tokens") or 0)
        if count_active and active >= self.max_active:
            raise errors.ApiError(429, "E5012", f"短片任务排队已满（{active} 个进行中，上限 {self.max_active}），请稍后再提交", True)
        if reserved + add_tokens > self.daily_video_tokens:
            raise errors.ApiError(429, "E5011", f"今日视频预算不足：已申报 {reserved:,} + 本次 {add_tokens:,} > 日上限 "
                                                f"{self.daily_video_tokens:,} token（UTC 0 点重置；需调高请联系管理员）", False)

    def _default_client(self, video_model_id: str):
        from brandvault_adapters.ark import ArkClient
        return ArkClient(env=self.env, models={"video": video_model_id})

    # ------------------------------------------------------------ 提交 / 继续
    def submit(self, req: ss.StudioRequest) -> ss.StudioOut:
        def check() -> None:
            problem = ark_key_problem(self.env)
            if problem:
                raise _no_key(problem)
            with self.svc._store() as s:  # noqa: SLF001
                if s.get_brand(req.brand_id) is None:
                    raise errors.not_found(f"品牌不存在：{req.brand_id}（先调 POST /ai/brands）")
            for k in [req.packshot_object_key, *req.ref_object_keys]:
                if k and not self.svc.fetcher.exists(k):
                    raise errors.object_unavailable(f"对象不存在或无读取权限：{k}")
            urls = [u for u in [req.packshot_url, *req.ref_urls] if u]
            if urls:  # 白名单在提交时就校验，不排队后才失败
                hosts = sources.allowed_hosts(self.env)
                for u in urls:
                    sources.check_url(u, hosts)
            self._check_quota(req.max_video_tokens)
        with self._quota_lock:  # 额度检查与建任务原子化，并发提交不会一起越过日上限
            return self._out(self._submit(req, check))

    def resume(self, job_id: str, body: ss.StudioResume) -> ss.StudioOut:
        j = self._get(job_id)
        if j["status"] not in ("needs_human", "failed"):
            raise errors.conflict(f"只有 needs_human / failed 的任务能继续（当前 {j['status']}）")
        problem = ark_key_problem(self.env)
        if problem:
            raise _no_key(problem)
        req = dict(j["request"])
        req["stop_after"] = body.stop_after
        with self._quota_lock:
            if body.max_video_tokens is not None and body.max_video_tokens > int(req["max_video_tokens"]):
                # 按新预算整额计入（排除本任务旧申报），保守
                self._check_quota(body.max_video_tokens, exclude_job=job_id)
            elif self.max_active:
                self._check_quota(0, exclude_job=job_id)
            if body.max_video_tokens is not None:
                req["max_video_tokens"] = body.max_video_tokens
            if self.store.requeue(job_id, from_statuses=("needs_human", "failed"), request=req):
                self._dispatch(job_id)
        return self.get(job_id)

    # ------------------------------------------------------------ 查询 / 下载
    def get(self, job_id: str) -> ss.StudioOut:
        return self._out(self._get(job_id))

    def _out(self, j: dict) -> ss.StudioOut:
        req, res = j["request"], j["result"] or {}
        return ss.StudioOut(
            job_id=j["id"], brand_id=j["brand_id"], request_id=j["request_id"], status=j["status"],
            stage=res.get("stage"), progress=j["progress"], duration_sec=req["duration_sec"],
            video_model=req["video_model"], video_model_id=ss.VIDEO_MODELS[req["video_model"]],
            resolution=req["resolution"], max_video_tokens=req["max_video_tokens"],
            estimated_video_tokens=res.get("estimated_video_tokens"),
            spent_video_tokens=res.get("spent_video_tokens"), script_duration_sec=res.get("script_duration_sec"),
            needs_human=res.get("needs_human"), script_problems=res.get("script_problems"), qa=res.get("qa"), output=res.get("output"),
            manifest=res.get("manifest"), error_code=j["error_code"], error_message=j["error_message"],
            retryable=j["retryable"], created_at=j["created_at"], updated_at=j["updated_at"])

    def output_object(self, job_id: str, which: str) -> str:
        j = self._get(job_id)
        out = (j["result"] or {}).get("output") or {}
        key = out.get(f"{which}_object_key")
        if not key:
            if which == "video" and j["status"] != "done":
                raise errors.ApiError(409, "E5003", f"短片尚未完成（status={j['status']}）", False)
            raise errors.not_found(f"该任务还没有 {which} 产物")
        return key

    # ------------------------------------------------------------ 执行
    def _workdir(self, job_id: str) -> str:
        if not job_id.startswith("stu_") or not job_id[4:].isalnum():
            raise errors.bad_request("非法 job_id")
        return os.path.join(self.root, job_id)

    def _materialize(self, req: dict, inputs: str) -> tuple[str, str, list[str]]:
        """把对象拉到任务目录（固定文件名：续跑时路径与内容哈希都不变，台账能命中）。"""
        os.makedirs(inputs, exist_ok=True)
        fetcher = self.svc.fetcher
        release = getattr(fetcher, "release", None)

        def pull(key: str, name: str) -> str:
            ext = os.path.splitext(key)[1].lower()[:8]
            dst = os.path.join(inputs, name + ext)
            if not os.path.exists(dst):
                src = fetcher.fetch(key)
                try:
                    shutil.copyfile(src, dst + ".part")
                    os.replace(dst + ".part", dst)
                finally:
                    if release:
                        release(src)
            return dst

        doc = os.path.join(inputs, "product_doc.txt")
        with open(doc, "w", encoding="utf-8") as fh:
            fh.write(req["product_doc_text"])
        def pull_url(url: str, name: str) -> str:
            from urllib.parse import urlsplit
            ext = os.path.splitext(urlsplit(url).path)[1].lower()[:8]
            dst = os.path.join(inputs, name + ext)
            if not os.path.exists(dst):
                tmp = sources.download(url, sources.allowed_hosts(self.env), sources.max_bytes(self.env), suffix=ext)
                shutil.move(tmp, dst)
            return dst

        pack = (pull(req["packshot_object_key"], "packshot") if req.get("packshot_object_key")
                else pull_url(req["packshot_url"], "packshot"))
        keys = req.get("ref_object_keys") or []
        refs = [pull(k, f"ref{i + 1}") for i, k in enumerate(keys)]
        refs += [pull_url(u, f"ref{len(keys) + i + 1}") for i, u in enumerate(req.get("ref_urls") or [])]
        return doc, pack, refs

    def run_job(self, job_id: str) -> None:
        j = self.store.get(job_id)
        if j is None or j["status"] in TERMINAL:
            return
        req = j["request"]
        from brandvault_adapters.ark import ArkError
        from brandvault_studio import pipeline

        result: dict[str, Any] = dict(j["result"] or {})
        try:
            self.store.update(job_id, status="running", attempts=int(j["attempts"] or 0) + 1)
            out_dir = self._workdir(job_id)
            doc, pack, refs = self._materialize(req, os.path.join(out_dir, "inputs"))
            client = self.client_factory(ss.VIDEO_MODELS[req["video_model"]])
            kw = dict(topic=req["topic"], product_doc=doc, packshot=pack, refs=refs, out_dir=out_dir,
                      packshot_rotate=int(req.get("packshot_rotate") or 0), extra=req.get("extra") or "",
                      resolution=req["resolution"], max_video_tokens=int(req["max_video_tokens"]),
                      target_sec=int(req["duration_sec"]), max_workers=self.max_workers)
            stop = req.get("stop_after")
            steps = list(ss.STUDIO_STOPS[:ss.STUDIO_STOPS.index(stop) + 1]) if stop else [*ss.STUDIO_STOPS, None]
            if not refs and "refs" in steps:
                steps.remove("refs")  # 没有参考视频时这一步是空操作
            status: dict[str, Any] = {}
            for step in steps:
                status = pipeline.run(client, stop_after=step, **kw)
                result.update(self._summarize(job_id, status, out_dir))
                self.store.update(job_id, progress=STAGE_PROGRESS.get(status.get("stage") or "", 0), result=result)
                if status.get("needs_human"):
                    break
            if status.get("stage") == "done" and not status.get("needs_human"):
                self.store.update(job_id, status="done", progress=100, result=result)
            else:
                if not result.get("needs_human"):
                    result["needs_human"] = f"已停在 {status.get('stage')} 门禁，人工确认后调 POST /ai/studio/{job_id}/resume 继续"
                self.store.update(job_id, status="needs_human", result=result)
        except ArkError as exc:
            code, msg, retry = _ark_failure(exc)
            log.warning("studio %s ark error: %s", job_id, msg)
            self.store.update(job_id, status="failed", error_code=code, error_message=msg, retryable=retry, result=result)
        except errors.ApiError as exc:
            self.store.update(job_id, status="failed", error_code=exc.error_code, error_message=exc.message[:500],
                              retryable=exc.retryable, result=result)
        except Exception as exc:  # noqa: BLE001
            log.exception("studio %s failed", job_id)
            self.store.update(job_id, status="failed", error_code=errors.TASK_PIPELINE_FAILED,
                              error_message=f"内部错误（{type(exc).__name__}），详情见服务端日志", retryable=True,
                              result=result)

    def _summarize(self, job_id: str, st: dict, out_dir: str) -> dict[str, Any]:
        """pipeline 状态 → 对外结果；产物上传到对象存储 studio/<job_id>/。"""
        from brandvault_studio.ledger import Ledger

        put = self.svc.fetcher.put
        base = f"studio/{job_id}"
        res: dict[str, Any] = {"stage": st.get("stage"), "needs_human": st.get("needs_human")}
        if st.get("script_problems"):
            res["script_problems"] = st["script_problems"][:20]
        if st.get("duration") is not None:
            res["script_duration_sec"] = st["duration"]
        if st.get("estimated_video_tokens") is not None:
            res["estimated_video_tokens"] = st["estimated_video_tokens"]
        ledger_path = os.path.join(out_dir, "ledger.sqlite3")
        if os.path.exists(ledger_path):
            res["spent_video_tokens"] = Ledger(ledger_path).usage_summary()["video_tokens"]
        output: dict[str, Any] = {}
        for name, local in (("script", os.path.join(out_dir, "script.json")),
                            ("keyframes", st.get("keyframes_sheet") or os.path.join(out_dir, "keyframes.jpg"))):
            if local and os.path.exists(local):
                key = f"{base}/{os.path.basename(local)}"
                put(local, key)
                output[f"{name}_object_key"] = key
        if st.get("stage") == "done":
            manifest_path = os.path.join(out_dir, "manifest.json")
            with open(manifest_path, encoding="utf-8") as fh:
                manifest = json.load(fh)
            put(st["final"], f"{base}/final.mp4")
            output["video_object_key"] = f"{base}/final.mp4"
            srt = (manifest.get("output") or {}).get("srt")
            if srt and os.path.exists(srt):
                put(srt, f"{base}/final.srt")
                output["subtitles_object_key"] = f"{base}/final.srt"
            put(manifest_path, f"{base}/manifest.json")
            output["manifest_object_key"] = f"{base}/manifest.json"
            qa_path = os.path.join(out_dir, "qa.json")
            if os.path.exists(qa_path):
                put(qa_path, f"{base}/qa.json")
                output["qa_object_key"] = f"{base}/qa.json"
            mo = manifest.get("output") or {}
            output.update(sha256=mo.get("sha256"), duration_sec=mo.get("duration_sec"))
            # 凭证里的本地路径对调用方没有意义，还会泄露服务端目录：输出换成对象 key，输入去掉路径（哈希保留），
            # 时间线里的中间产物路径改成相对任务目录
            manifest["output"] = {**mo, "video": output["video_object_key"], "srt": output.get("subtitles_object_key")}
            for v in (manifest.get("inputs") or {}).values():
                if isinstance(v, dict) and "path" in v:
                    v.pop("path", None)
                elif isinstance(v, dict):
                    for r in v.values():
                        if isinstance(r, dict):
                            r.pop("path", None)
            manifest = _strip_paths(manifest, out_dir)
            res.update(manifest=manifest, qa=st.get("qa"))
        res["output"] = output
        return res


def _strip_paths(obj: Any, root: str) -> Any:
    """递归把 root 下的绝对路径改成相对路径（root 外的绝对路径只留文件名）。"""
    if isinstance(obj, dict):
        return {k: _strip_paths(v, root) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip_paths(v, root) for v in obj]
    if isinstance(obj, str) and os.path.isabs(obj) and len(obj) < 4096:
        p = os.path.abspath(obj)
        return os.path.relpath(p, root) if p.startswith(os.path.abspath(root) + os.sep) else os.path.basename(p)
    return obj


# =========================================================================== plan
class PlanService(_JobService):
    noun = "规划任务"

    def __init__(self, svc, *, env: dict[str, str] | None = None, client_factory: Callable[[], Any] | None = None,
                 executor_factory: Callable[[Callable[[str], None]], Executor] | None = None,
                 recover: bool = True) -> None:
        self.svc = svc
        self.env = dict(os.environ if env is None else env)
        self.store = JobStore(svc.settings.db_path, "brief_plans", "plan_id", "pln_")
        self.client_factory = client_factory or self._default_client
        self._init_executor(self.run_plan, int(self.env.get("BRANDVAULT_PLAN_WORKERS") or 2), executor_factory, recover)

    def _default_client(self):
        from brandvault_adapters.ark import ArkClient
        return ArkClient(env=self.env)

    def submit(self, req: ss.PlanRequest) -> ss.PlanOut:
        def check() -> None:
            problem = ark_key_problem(self.env)
            if problem:
                raise _no_key(problem)
            with self.svc._store() as s:  # noqa: SLF001
                if s.get_brand(req.brand_id) is None:
                    raise errors.not_found(f"品牌不存在：{req.brand_id}")
                for uid in req.asset_uids or []:
                    a = s.get_asset(uid)
                    if a is None or a.brand_id != req.brand_id:
                        raise errors.not_found(f"素材不存在或不属于该品牌：{uid}")
        return self._out(self._submit(req, check))

    def get(self, plan_id: str) -> ss.PlanOut:
        return self._out(self._get(plan_id))

    def _out(self, j: dict) -> ss.PlanOut:
        res = j["result"] or {}
        return ss.PlanOut(plan_id=j["id"], brand_id=j["brand_id"], request_id=j["request_id"], status=j["status"],
                          card=res.get("card"), candidates=res.get("candidates"), error_code=j["error_code"],
                          error_message=j["error_message"], retryable=j["retryable"],
                          created_at=j["created_at"], updated_at=j["updated_at"])

    def run_plan(self, plan_id: str) -> None:
        j = self.store.get(plan_id)
        if j is None or j["status"] in TERMINAL:
            return
        req = j["request"]
        from brandvault.plan import plan_brief
        from brandvault_adapters.ark import ArkError
        try:
            self.store.update(plan_id, status="running", attempts=int(j["attempts"] or 0) + 1)
            with self.svc._store() as s:  # noqa: SLF001
                brand = s.get_brand(req["brand_id"])
                if brand is None:
                    raise errors.not_found(f"品牌不存在：{req['brand_id']}")
                assets = s.list_assets(req["brand_id"])
                chunks = s.chunks(brand_id=req["brand_id"])
            if req.get("asset_uids"):
                keep = set(req["asset_uids"])
                assets = [a for a in assets if a.asset_uid in keep]
                chunks = [c for c in chunks if c.asset_uid in keep]
            out = plan_brief(self.client_factory(), req["brief"], brand, assets, chunks, n=int(req.get("n") or 3),
                             platform=req.get("platform"), duration_sec=req.get("duration_sec"))
            failed = {c["id"]: c["failed"] for c in out["card"]["candidates"]}
            cands = [{"id": c["id"], "title": c.get("title", ""), "text": c.get("text", ""),
                      "angle": c.get("angle", ""), "verdict": c["rubric"]["verdict"],
                      "score": c["rubric"]["score"], "failed": failed.get(c["id"], [])} for c in out["candidates"]]
            self.store.update(plan_id, status="done", progress=100, result={"card": out["card"], "candidates": cands})
        except ArkError as exc:
            code, msg, retry = _ark_failure(exc)
            self.store.update(plan_id, status="failed", error_code=code, error_message=msg, retryable=retry)
        except errors.ApiError as exc:
            self.store.update(plan_id, status="failed", error_code=exc.error_code, error_message=exc.message[:500],
                              retryable=exc.retryable)
        except Exception as exc:  # noqa: BLE001
            log.exception("plan %s failed", plan_id)
            self.store.update(plan_id, status="failed", error_code=errors.TASK_PIPELINE_FAILED,
                              error_message=f"内部错误（{type(exc).__name__}）", retryable=True)


_LOCK = threading.Lock()


def studio_service(svc) -> StudioService:
    s = getattr(svc, "_studio", None)
    if s is None:
        with _LOCK:
            s = getattr(svc, "_studio", None)
            if s is None:
                s = StudioService(svc)
                svc._studio = s  # noqa: SLF001
    return s


def plan_service(svc) -> PlanService:
    s = getattr(svc, "_plans", None)
    if s is None:
        with _LOCK:
            s = getattr(svc, "_plans", None)
            if s is None:
                s = PlanService(svc)
                svc._plans = s  # noqa: SLF001
    return s
