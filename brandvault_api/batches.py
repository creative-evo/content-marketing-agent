"""批量变体出片：一份需求 → N 条差异最大的剪辑任务，每条带可归因的因子标签。

和「排列组合混剪」的区别：
1. **候选先过合规**：每个候选画面都按 /ai/edits 的同一套规则（品牌、授权、渠道、解析状态）预检，
   不合格的列进 rejected_candidates 告诉调用方缺什么，而不是渲染时才失败；
2. **按实际画面判重**：候选先解析成「素材 + 实际区间」，同一画面不同写法（图片带不带区间、截短后相同的区间、
   chunk_id 与 asset_uid+区间指向同一段）算同一个；同一条变体里同一素材的视频区间不能重叠；
3. **差异最大化**：贪心选组合，每次挑与已选变体「最小差异」最大的那个（换画面 2 分，换文案 / 音轨各 1 分），
   平手取候选排名之和最小者；
4. **可归因**：每条变体记录每个槽位用了哪个候选（原始排名 + clip_key）、第几句文案、第几套音轨；
5. **不凑数**：可行组合不够 N 个就少出，并在 shortfall_reason 里写明，不出重复变体。

幂等：批次先落库（含每条变体的完整 EditRequest），再逐条提交；每条变体在 /ai/edits 有自己的幂等键
``<批次键>#vNNN``，查询时按这个键找剪辑任务（不依赖计划里回写的 edit_id，提交到一半崩溃也查得准）。
同键重提 = 按落库的计划逐条重提（已完成的不重跑，失败的重试）。
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import random
import sqlite3
import threading
import uuid
from contextlib import closing
from typing import Any, Callable

from brandvault import check_banned_words

from . import batch_schemas as bs
from . import edit_schemas as es
from . import errors, schemas
from .edits import EditService, edit_service
from .tasks import connect, now_iso

log = logging.getLogger("brandvault_api.batches")

SHOT_WEIGHT = 2
EXHAUSTIVE_LIMIT = 5_000
SAMPLES_PER_PICK = 200
SAMPLE_ATTEMPTS = 20

_SCHEMA = """
CREATE TABLE IF NOT EXISTS edit_batches (
    batch_id     TEXT PRIMARY KEY,
    brand_id     TEXT NOT NULL,
    request_id   TEXT,
    request_hash TEXT NOT NULL,
    plan         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE (brand_id, request_id)
);
"""


class BatchStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        with closing(connect(db_path)) as c:
            c.executescript(_SCHEMA)
            c.commit()

    def _row(self, r) -> dict[str, Any] | None:
        if r is None:
            return None
        d = dict(r)
        d["plan"] = json.loads(d["plan"])
        return d

    def create(self, batch_id: str, brand_id: str, request_id: str | None, request_hash: str, plan: dict) -> None:
        ts = now_iso()
        with closing(connect(self.db_path)) as c:
            c.execute("INSERT INTO edit_batches(batch_id,brand_id,request_id,request_hash,plan,created_at,updated_at)"
                      " VALUES(?,?,?,?,?,?,?)",
                      (batch_id, brand_id, request_id, request_hash, json.dumps(plan, ensure_ascii=False), ts, ts))
            c.commit()

    def get(self, batch_id: str) -> dict[str, Any] | None:
        with closing(connect(self.db_path)) as c:
            return self._row(c.execute("SELECT * FROM edit_batches WHERE batch_id=?", (batch_id,)).fetchone())

    def find(self, brand_id: str, request_id: str) -> dict[str, Any] | None:
        with closing(connect(self.db_path)) as c:
            return self._row(c.execute("SELECT * FROM edit_batches WHERE brand_id=? AND request_id=?",
                                       (brand_id, request_id)).fetchone())

    def save_plan(self, batch_id: str, plan: dict) -> None:
        with closing(connect(self.db_path)) as c:
            c.execute("UPDATE edit_batches SET plan=?, updated_at=? WHERE batch_id=?",
                      (json.dumps(plan, ensure_ascii=False), now_iso(), batch_id))
            c.commit()


def _hash(req: bs.BatchRequest) -> str:
    raw = json.dumps(req.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _clip_key(clip: dict) -> str:
    if clip.get("chunk_id"):
        return clip["chunk_id"]
    s, e = clip.get("start_ts"), clip.get("end_ts")
    return f"{clip['asset_uid']}@{'' if s is None else s}-{'' if e is None else e}"


def _media(item: dict) -> dict:
    """解析后的实际画面：判重与冲突都看它，而不是调用方的写法。"""
    m = {"asset_uid": item["asset_uid"], "kind": item["kind"],
         "start": item["source_start"], "end": item["source_end"],
         "duration": round(item["out_end"] - item["out_start"], 3)}
    m["key"] = (f"{m['asset_uid']}:img" if m["kind"] == "image"
                else f"{m['asset_uid']}:v:{m['start']:.3f}-{m['end']:.3f}")
    return m


def media_conflict(a: dict, b: dict) -> bool:
    """同一条变体里不能同时出现：同一张图片，或同一视频的重叠区间。"""
    if a["asset_uid"] != b["asset_uid"]:
        return False
    if a["kind"] == "image" or b["kind"] == "image":
        return True
    return a["start"] < b["end"] and b["start"] < a["end"]


def distance(a: tuple, b: tuple, n_slots: int) -> int:
    """组合 = (画面候选序号 × n_slots, 文案序号 × n_slots, 音轨序号)。"""
    d = 0
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            d += SHOT_WEIGHT if i < n_slots else 1
    return d


def choose_combos(pools: list[list[Any]], caption_counts: list[int], audio_count: int, n: int, seed: int,
                  conflict: Callable[[Any, Any], bool] | None = None,
                  durations: list[list[float]] | None = None, max_total: float | None = None) -> list[tuple]:
    """贪心挑 n 个组合：最大化与已选组合的最小距离，平手取各候选序号之和最小者（序号即排名）。

    pools[i] 是槽位 i 的候选（按排名）；``conflict(x, y)`` 为真的两个候选不能出现在同一组合
    （默认：相等即冲突）；给了 durations / max_total 时，组合总时长不得超过上限。
    """
    conflict = conflict or (lambda x, y: x == y)
    n_slots = len(pools)
    sizes = [len(p) for p in pools] + list(caption_counts) + [max(1, audio_count)]
    # 预计算候选两两冲突（跨槽位）
    clash: dict[tuple[int, int], set[tuple[int, int]]] = {}
    for si, sj in itertools.combinations(range(n_slots), 2):
        for ci, x in enumerate(pools[si]):
            for cj, y in enumerate(pools[sj]):
                if conflict(x, y):
                    clash.setdefault((si, ci), set()).add((sj, cj))
                    clash.setdefault((sj, cj), set()).add((si, ci))

    def fits(shots: tuple) -> bool:
        for si in range(n_slots):
            bad = clash.get((si, shots[si]))
            if bad and any((sj, shots[sj]) in bad for sj in range(si + 1, n_slots)):
                return False
        if durations is not None and max_total is not None:
            return sum(durations[si][shots[si]] for si in range(n_slots)) <= max_total + 1e-6
        return True

    total = 1
    for s in sizes:
        total *= s
        if total > EXHAUSTIVE_LIMIT:
            break

    chosen: list[tuple] = []
    if total <= EXHAUSTIVE_LIMIT:
        # 小空间：穷举，维护每个组合到已选集合的最小距离（每选一个只增量更新一次）
        space = [c for c in itertools.product(*[range(s) for s in sizes]) if fits(c[:n_slots])]
        mind = [1 << 30] * len(space)
        alive = list(range(len(space)))
        for _ in range(n):
            if not alive:
                break
            k = max(alive, key=lambda i: (mind[i], -sum(space[i]), -i))
            pick = space[k]
            chosen.append(pick)
            alive = [i for i in alive if i != k]
            for i in alive:
                d = distance(space[i], pick, n_slots)
                if d < mind[i]:
                    mind[i] = d
        return chosen

    # 大空间：逐槽位只从「与已定槽位不冲突」的候选里抽，保证抽到的基本都合法
    rng = random.Random(seed)

    def draw(greedy: bool) -> tuple | None:
        shots: list[int] = []
        banned: set[tuple[int, int]] = set()  # 已定槽位的冲突邻居
        for si in range(n_slots):
            ok = [ci for ci in range(sizes[si]) if (si, ci) not in banned] if banned else range(sizes[si])
            if not ok:
                return None
            ci = ok[0] if greedy else rng.choice(ok)
            shots.append(ci)
            banned |= clash.get((si, ci), set())
        rest = [0] * (len(sizes) - n_slots) if greedy else [rng.randrange(s) for s in sizes[n_slots:]]
        c = tuple(shots + rest)
        return c if fits(c[:n_slots]) else None

    taken: set[tuple] = set()
    base = draw(greedy=True)
    for _ in range(n):
        cands: list[tuple] = []
        if base is not None and base not in taken:
            cands.append(base)
        attempts = 0
        while len(cands) < SAMPLES_PER_PICK and attempts < SAMPLES_PER_PICK * SAMPLE_ATTEMPTS:
            attempts += 1
            c = draw(greedy=False)
            if c is not None and c not in taken:
                cands.append(c)
        if not cands:
            break
        best, best_key = None, None
        for c in cands:
            m = 1 << 30
            for x in chosen:
                d = distance(c, x, n_slots)
                if d < m:
                    m = d
                    if best_key is not None and m < best_key[0]:
                        break  # 已经比当前最优差，不必再算
            key = (m, -sum(c))
            if best_key is None or key > best_key:
                best, best_key = c, key
        chosen.append(best)  # type: ignore[arg-type]
        taken.add(best)  # type: ignore[arg-type]
    return chosen


class BatchService:
    def __init__(self, edits: EditService) -> None:
        self.edits = edits
        self.svc = edits.svc
        self.store = BatchStore(self.svc.settings.db_path)

    # ------------------------------------------------------------ 提交
    def submit(self, req: bs.BatchRequest) -> bs.BatchOut:
        h = _hash(req)
        if req.request_id:
            prev = self.store.find(req.brand_id, req.request_id)
            if prev is not None:
                return self._resume(prev, h)

        with self.svc._store() as s:  # noqa: SLF001
            brand = s.get_brand(req.brand_id)
        if brand is None:
            raise errors.not_found(f"品牌不存在：{req.brand_id}")
        names = [slot.name or f"slot_{i}" for i, slot in enumerate(req.slots)]
        if len(set(names)) != len(names):
            raise errors.bad_request("槽位名不能重复")
        # 便宜的检查先做：文案禁用词、重复音轨方案
        for si, slot in enumerate(req.slots):
            for ci, cap in enumerate(slot.captions):
                hits = check_banned_words(cap, brand)
                if hits:
                    words = "、".join(sorted({v.detail["word"] for v in hits}))
                    raise errors.not_usable(f"槽位 {names[si]} 第 {ci + 1} 句文案命中品牌禁用词（{words}）")
        canon = [json.dumps([t.model_dump(mode="json") for t in o], sort_keys=True) for o in req.audio_options]
        if len(set(canon)) != len(canon):
            raise errors.bad_request("audio_options 里有重复的音轨方案（会产出只有序号不同的假变体）")

        pools, rejected = self._pools(req, names)
        min_total = sum(min(c["media"]["duration"] for c in p) for p in pools)
        if min_total > es.MAX_TOTAL_SEC:
            raise errors.bad_request(f"各槽位最短候选时长合计 {min_total:.1f}s，超过成片上限 {es.MAX_TOTAL_SEC:.0f}s")
        seed = req.seed if req.seed is not None else int(h[:12], 16)
        audio_count = len(req.audio_options)
        combos = choose_combos(
            [[c["media"] for c in p] for p in pools], [len(s.captions) for s in req.slots], audio_count,
            req.variant_count, seed, conflict=media_conflict,
            durations=[[c["media"]["duration"] for c in p] for p in pools], max_total=es.MAX_TOTAL_SEC)

        batch_id = "bat_" + uuid.uuid4().hex
        prefix = req.request_id or batch_id
        n_slots = len(req.slots)
        variants = []
        for vi, combo in enumerate(combos):
            clips, choices = [], []
            for si, slot in enumerate(req.slots):
                cand = pools[si][combo[si]]
                cap_i = combo[n_slots + si]
                clip = dict(cand["clip"])
                if slot.duration_sec:
                    clip["duration_sec"] = slot.duration_sec
                clip["caption"] = slot.captions[cap_i]
                clips.append(clip)
                choices.append({"slot": names[si], "candidate_rank": cand["rank"], "clip_key": cand["key"],
                                "caption_index": cap_i})
            a_i = combo[-1] if audio_count else None
            edit_req = {
                "brand_id": req.brand_id, "request_id": f"{prefix}#v{vi:03d}", "clips": clips,
                "audio": [t.model_dump(mode="json", exclude_none=True) for t in req.audio_options[a_i]]
                if a_i is not None else [],
                "keep_original_audio": req.keep_original_audio, "resolution": req.resolution, "fps": req.fps,
                "burn_captions": req.burn_captions, "ai_label": req.ai_label.model_dump(mode="json"),
                "channel": req.channel,
            }
            variants.append({"index": vi, "request": edit_req,
                             "factors": {"slots": choices, "audio_option": a_i}, "submit_error": None})

        shortfall = None
        if len(variants) < req.variant_count:
            shortfall = (f"只能组合出 {len(variants)} 条互不相同的变体（各槽位可用候选数 "
                         f"{[len(p) for p in pools]}、文案数 {[len(s.captions) for s in req.slots]}、"
                         f"音轨方案 {max(1, audio_count)}；同一条变体内不能重复用同一画面，"
                         f"总时长不超过 {es.MAX_TOTAL_SEC:.0f}s）。补候选画面或文案可以出更多")
        plan = {"requested": req.variant_count, "shortfall_reason": shortfall,
                "pool_sizes": {names[i]: len(p) for i, p in enumerate(pools)},
                "rejected_candidates": rejected, "diversity": _diversity(combos, pools, n_slots),
                "variants": variants}
        try:
            self.store.create(batch_id, req.brand_id, req.request_id, h, plan)
        except sqlite3.IntegrityError:  # 并发同键：按先到的那份计划提交（剪辑任务本身幂等，重复提交无害）
            prev = self.store.find(req.brand_id, req.request_id or "")
            if prev is None:
                raise
            return self._resume(prev, h)
        self._submit_variants(batch_id, plan)
        return self.get(batch_id)

    def _resume(self, prev: dict, h: str) -> bs.BatchOut:
        if prev["request_hash"] != h:
            raise errors.conflict(f"request_id {prev['request_id']} 已用于另一份不同的批量请求")
        self._submit_variants(prev["batch_id"], prev["plan"])
        return self.get(prev["batch_id"], deduplicated=True)

    def _submit_variants(self, batch_id: str, plan: dict) -> None:
        try:
            for v in plan["variants"]:
                try:
                    self.edits.submit(es.EditRequest.model_validate(v["request"]))
                    v["submit_error"] = None
                except errors.ApiError as exc:
                    # 单条失败不拖垮整批（例如候选预检后授权恰好到期）；同键重提会再试
                    v["submit_error"] = {"error_code": exc.error_code, "error_message": exc.message}
                except Exception as exc:  # noqa: BLE001
                    log.exception("batch %s variant %s submit failed", batch_id, v["index"])
                    v["submit_error"] = {"error_code": errors.TASK_PIPELINE_FAILED,
                                         "error_message": f"提交失败（{type(exc).__name__}），同 request_id 重提可重试"}
        finally:
            self.store.save_plan(batch_id, plan)

    def _pools(self, req: bs.BatchRequest, names: list[str]) -> tuple[list[list[dict]], list[dict]]:
        pools: list[list[dict]] = []
        rejected: list[dict] = []
        for si, slot in enumerate(req.slots):
            raw: list[dict] = []
            if slot.query:
                res = self.svc.search(schemas.SearchRequest(
                    query=slot.query, top_k=min(100, slot.max_candidates * 4), brand_id=req.brand_id,
                    channel=req.channel, require_commercial=True))
                for hit in res.hits:
                    if hit.kind == "image" or (hit.kind == "shot" and hit.start_ts is not None
                                               and hit.end_ts is not None):
                        raw.append({"chunk_id": hit.chunk_id})
            else:
                raw = [c.model_dump(exclude_none=True) for c in slot.candidates or []]
            pool: list[dict] = []
            by_media: dict[str, str] = {}
            for rank, clip in enumerate(raw):
                key = _clip_key(clip)
                problem, item = self._precheck(req, clip, slot)
                if problem:
                    rejected.append({"slot": names[si], "clip_key": key, "reason": problem})
                    continue
                media = _media(item)
                if media["key"] in by_media:
                    rejected.append({"slot": names[si], "clip_key": key,
                                     "reason": f"与候选 {by_media[media['key']]} 实际画面相同"})
                    continue
                by_media[media["key"]] = key
                pool.append({"key": key, "clip": clip, "rank": rank, "media": media})
                if slot.query and len(pool) >= slot.max_candidates:
                    break
            if not pool:
                why = "；".join(r["reason"] for r in rejected if r["slot"] == names[si])[:300]
                raise errors.not_usable(f"槽位 {names[si]}：没有可用的候选画面" + (f"（{why}）" if why else ""))
            pools.append(pool)
        # 音轨方案：用第一个可用画面试解析一次，来源不合法（白名单 / 授权 / 品牌）整批拒绝，而不是每条变体各失败一次
        for ai, option in enumerate(req.audio_options):
            one = es.EditRequest(brand_id=req.brand_id, clips=[pools[0][0]["clip"]], audio=option,
                                 channel=req.channel)
            try:
                self.edits._resolve(one)  # noqa: SLF001
            except errors.ApiError as exc:
                raise errors.ApiError(exc.http_status, exc.error_code,
                                      f"音轨方案 {ai + 1}：{exc.message}", exc.retryable) from None
        return pools, rejected

    def _precheck(self, req: bs.BatchRequest, clip: dict, slot: bs.SlotIn) -> tuple[str | None, dict | None]:
        """用 /ai/edits 的同一套解析规则检查单个候选；返回 (不合格原因, 解析后的时间线条目)。"""
        one = es.EditRequest(brand_id=req.brand_id, clips=[{**clip, "duration_sec": slot.duration_sec}],
                             channel=req.channel)
        try:
            timeline, _audio, _total = self.edits._resolve(one)  # noqa: SLF001
        except errors.ApiError as exc:
            return exc.message.removeprefix("片段 1："), None
        return None, timeline[0]

    # ------------------------------------------------------------ 查询
    def get(self, batch_id: str, deduplicated: bool = False) -> bs.BatchOut:
        b = self.store.get(batch_id)
        if b is None:
            raise errors.not_found(f"批次不存在：{batch_id}")
        plan = b["plan"]
        out_variants, counts = [], {}
        for v in plan["variants"]:
            rid = v["request"]["request_id"]
            item: dict[str, Any] = {"index": v["index"], "edit_id": None, "request_id": rid,
                                    "factors": v["factors"]}
            e = self.edits.store.find(b["brand_id"], rid)  # 按幂等键找，不依赖计划回写
            if e is not None:
                item.update(edit_id=e["edit_id"], status=e["status"], progress=e["progress"], output=e["output"],
                            error_code=e["error_code"], error_message=e["error_message"])
            elif v.get("submit_error"):
                item.update(status="failed", **v["submit_error"])
            st = item.get("status") or "unsubmitted"
            counts[st] = counts.get(st, 0) + 1
            out_variants.append(item)
        return bs.BatchOut(
            batch_id=b["batch_id"], brand_id=b["brand_id"], request_id=b["request_id"], deduplicated=deduplicated,
            requested=plan["requested"], generated=len(plan["variants"]), shortfall_reason=plan["shortfall_reason"],
            pool_sizes=plan["pool_sizes"], rejected_candidates=plan["rejected_candidates"],
            diversity=plan["diversity"], status_counts=counts, variants=out_variants, created_at=b["created_at"],
        )


def _diversity(combos: list[tuple], pools: list[list[dict]], n_slots: int) -> dict:
    if len(combos) < 2:
        return {"min_pairwise_distance": None, "max_shot_overlap": None}
    shot_sets = [{pools[i][c[i]]["media"]["key"] for i in range(n_slots)} for c in combos]
    dmin, omax = 1 << 30, 0.0
    for (i, a), (j, b) in itertools.combinations(enumerate(combos), 2):
        dmin = min(dmin, distance(a, b, n_slots))
        inter = len(shot_sets[i] & shot_sets[j])
        union = len(shot_sets[i] | shot_sets[j]) or 1
        omax = max(omax, inter / union)
    return {"min_pairwise_distance": dmin, "max_shot_overlap": round(omax, 3)}


_ATTACH_LOCK = threading.Lock()


def batch_service(svc) -> BatchService:
    bsvc = getattr(svc, "_batches", None)
    if bsvc is None:
        with _ATTACH_LOCK:
            bsvc = getattr(svc, "_batches", None)
            if bsvc is None:
                bsvc = BatchService(edit_service(svc))
                svc._batches = bsvc  # noqa: SLF001
    return bsvc
