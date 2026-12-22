"""生成任务台账（SQLite，标准库）：中断后续跑，不重复花钱。

2026-12-21 的教训：七段视频提交后用户中断了会话，任务 ID 只在内存里；靠「拉平台任务列表 + 首帧相似度」
才把 5 段找回来。台账把这一步变成确定性的：

- 每个生成动作有一个 ``key`` = 输入的哈希（模型、提示词、参考图字节、参数、重试序号）。
  输入不变 → 同一个 key → 直接复用结果；输入变了 → 新 key，旧结果不会被误用。
- 异步任务（视频）**提交成功后立即写 remote_id**，再去等待。重跑时看到 remote_id 就只轮询、不重提。
- 记录 usage（token / 时长），出片凭证和成本核算都从这里取。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  key        TEXT PRIMARY KEY,
  kind       TEXT NOT NULL,
  label      TEXT NOT NULL,
  status     TEXT NOT NULL,      -- submitted / done / failed
  remote_id  TEXT,
  output     TEXT,
  usage      TEXT,
  error      TEXT,
  inputs     TEXT,
  updated_at REAL NOT NULL
);
"""


def file_digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def job_key(kind: str, **inputs: Any) -> str:
    """inputs 里以 ``_file`` 结尾的字段按文件内容哈希（参考图换了内容，key 就变）。"""
    norm = {}
    for k, v in sorted(inputs.items()):
        if k.endswith("_file") and v:
            norm[k] = file_digest(v)
        elif k.endswith("_files") and v:
            norm[k] = [file_digest(p) for p in v]
        else:
            norm[k] = v
    raw = json.dumps({"kind": kind, **norm}, ensure_ascii=False, sort_keys=True)
    return kind + ":" + hashlib.sha256(raw.encode()).hexdigest()[:24]


class Ledger:
    def __init__(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)

    def get(self, key: str) -> dict | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
        if r is None:
            return None
        d = dict(r)
        for c in ("output", "usage", "inputs"):
            d[c] = json.loads(d[c]) if d[c] else None
        return d

    def put(self, key: str, *, kind: str, label: str, status: str, remote_id: str | None = None,
            output: Any = None, usage: Any = None, error: str | None = None, inputs: Any = None) -> None:
        prev = self.get(key)
        row = {"kind": kind, "label": label, "status": status,
               "remote_id": remote_id if remote_id is not None else (prev or {}).get("remote_id"),
               "output": json.dumps(output, ensure_ascii=False) if output is not None else None,
               "usage": json.dumps(usage, ensure_ascii=False) if usage is not None else None,
               "error": error,
               "inputs": json.dumps(inputs, ensure_ascii=False) if inputs is not None else
               (json.dumps(prev["inputs"], ensure_ascii=False) if prev and prev["inputs"] else None)}
        with self._lock:
            self._db.execute(
                "INSERT INTO jobs(key,kind,label,status,remote_id,output,usage,error,inputs,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, label=excluded.label,"
                " status=excluded.status, remote_id=excluded.remote_id, output=excluded.output, usage=excluded.usage,"
                " error=excluded.error, inputs=excluded.inputs, updated_at=excluded.updated_at",
                (key, row["kind"], row["label"], row["status"], row["remote_id"], row["output"], row["usage"],
                 row["error"], row["inputs"], time.time()))

    def all(self) -> list[dict]:
        with self._lock:
            keys = [r[0] for r in self._db.execute("SELECT key FROM jobs ORDER BY updated_at")]
        return [self.get(k) for k in keys]  # type: ignore[misc]

    def video_committed_tokens(self, exclude: str | None = None) -> int:
        """已完成的按账单 usage 计（缺 usage 时按估算）；在途（submitting / submitted）按估算计；failed 不计。
        exclude：正在核算的这一行自己（同 key 重提时不重复计）。"""
        total = 0
        for j in self.all():
            if j["kind"] != "video" or j["key"] == exclude:
                continue
            est = int((j["inputs"] or {}).get("est_tokens") or 0)
            if j["status"] == "done":
                total += int((j["usage"] or {}).get("completion_tokens") or 0) or est
            elif j["status"] in ("submitting", "submitted"):
                total += est
        return total

    def usage_summary(self) -> dict:
        out: dict[str, Any] = {"jobs": 0, "video_tokens": 0, "images": 0, "audio_ms": 0, "failed": 0}
        for j in self.all():
            out["jobs"] += 1
            if j["status"] == "failed":
                out["failed"] += 1
            u = j["usage"] or {}
            if j["kind"] == "video" and j["status"] == "done":
                out["video_tokens"] += int((u.get("completion_tokens") or 0))
            elif j["kind"] in ("image", "keyframe") and j["status"] == "done":
                out["images"] += 1
            elif j["kind"] == "audio" and j["status"] == "done":
                out["audio_ms"] += int(u.get("duration_ms") or 0)
        return out
