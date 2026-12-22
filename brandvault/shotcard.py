"""镜头卡 shotcard：把素材的 shot 检索单元渲染成 token 预算化的卡片（阶段 1）。

借鉴 rea-video 的 VIDEO.md 四层结构（card → timeline → 专题 → 逐镜），本地化到 brandvault：

- **测量到的不加标记**（时间坐标、ASR 文本、关键帧路径）；**推断的加 `~`**（标签、制作方式）
- 每份文件头写 `~tokens`，下游 Agent 先看地图再决定要不要打开正文
- `readers` 记录谁下的结论（tools / vlm / agent / human）；`confidence` 缺省为 None = 未定
- 纯函数、零第三方依赖，输入是 Store 里已有的 Asset + Chunk，不引入新模型调用

用法：
    from brandvault.shotcard import build_deck, render_deck

    deck = build_deck(asset, chunks)          # 结构化卡片
    files = render_deck(asset, deck)          # {"SHOTS.md": ..., "timeline.md": ..., "shots/000.md": ...}
"""

from __future__ import annotations

import json
import math
import os
from typing import Any

from .models import Asset, Chunk

# timeline 一行里固定 key 顺序（与 rea-video 的约定一致：带 ~ 的是推断）
TIMELINE_KEYS = (
    "seen",
    "tags~",
    "act",
    "layer",
    "camera",
    "transition",
    "overlay",
    "made~",
    "material~",
    "remake",
    "flag",
)

UNDECIDED = "未定"


def estimate_tokens(text: str) -> int:
    """粗估 token 数：CJK 字符按 1 个/token，其余按 4 字符/token。只用于预算提示，不做计费。"""
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        o = ord(ch)
        if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or 0x3000 <= o <= 0x303F or 0xFF00 <= o <= 0xFFEF:
            cjk += 1
        else:
            other += 1
    return cjk + math.ceil(other / 4)


def _fmt_ts(ts: float | None) -> str:
    if ts is None:
        return "-"
    return f"{ts:.1f}"


def build_deck(asset: Asset, chunks: list[Chunk]) -> list[dict[str, Any]]:
    """把一条素材的 shot（视频）或 audio/image/text 单元转成镜头卡列表，按时间排序。

    每张卡：
      index, chunk_id, start_ts, end_ts, duration
      seen   实测文本（ASR / 图片描述），无则空串
      tags   推断标签（来自 chunk.tags）
      keyframe 关键帧路径（有则有）
      made   制作方式推断：当前无 VLM/测量信号时固定 None（渲染为「未定~」）
      material 可复用性推断：None
      flag   "ok" 或 "待确认"（无文本、无标签时）
    """
    cards: list[dict[str, Any]] = []
    timed = [c for c in chunks if c.kind in ("shot", "audio")]
    rest = [c for c in chunks if c.kind not in ("shot", "audio")]
    timed.sort(key=lambda c: (c.start_ts if c.start_ts is not None else 0.0))
    ordered = timed + rest
    for i, c in enumerate(ordered):
        start = c.start_ts
        end = c.end_ts
        dur = (end - start) if (start is not None and end is not None) else None
        seen = (c.text or "").strip()
        tags = list(c.tags or [])
        flag = "ok" if (seen or tags) else "待确认"
        cards.append(
            {
                "index": i,
                "chunk_id": c.chunk_id,
                "kind": c.kind,
                "start_ts": start,
                "end_ts": end,
                "duration": dur,
                "seen": seen,
                "tags": tags,
                "keyframe": c.keyframe_path,
                "act": "",
                "layer": "",
                "camera": "",
                "transition": "",
                "overlay": "",
                "made": None,
                "material": None,
                "remake": "",
                "flag": flag,
            }
        )
    return cards


def _card_line(card: dict[str, Any]) -> str:
    """timeline 的一行。固定 key 顺序，`~` 标推断。"""
    i = card["index"]
    t0, t1 = _fmt_ts(card["start_ts"]), _fmt_ts(card["end_ts"])
    seen = card["seen"].replace("\n", " ").replace("|", "／")
    if len(seen) > 60:
        seen = seen[:60] + "…"
    tags = ",".join(card["tags"])
    made = UNDECIDED if card["made"] is None else str(card["made"])
    material = UNDECIDED if card["material"] is None else str(card["material"])
    values = {
        "seen": f'"{seen}"' if seen else "",
        "tags~": tags,
        "act": card["act"],
        "layer": card["layer"],
        "camera": card["camera"],
        "transition": card["transition"],
        "overlay": card["overlay"],
        "made~": made,
        "material~": material,
        "remake": card["remake"],
        "flag": card["flag"],
    }
    body = " | ".join(f"{k}: {values[k]}" for k in TIMELINE_KEYS)
    return f"#{i:02d} {t0}–{t1}s | {body}"


def render_timeline(asset: Asset, cards: list[dict[str, Any]]) -> str:
    head = f"# timeline · {os.path.basename(asset.path)} · {len(cards)} 镜"
    lines = [_card_line(c) for c in cards]
    body = "\n".join(lines)
    est = estimate_tokens(head + body)
    return f"<!-- ~{est} tokens -->\n{head}\n\n{body}\n"


def render_shot(asset: Asset, card: dict[str, Any], total: int) -> str:
    i = card["index"]
    t0, t1 = _fmt_ts(card["start_ts"]), _fmt_ts(card["end_ts"])
    seen = card["seen"] or "（无文本：没有口播/ASR 或未打标）"
    lines = [
        "---",
        f"index: {i}",
        f"time: [{card['start_ts'] if card['start_ts'] is not None else 'null'}, {card['end_ts'] if card['end_ts'] is not None else 'null'}]",
        f"chunk_id: {card['chunk_id']}",
        f"kind: {card['kind']}",
        f"made~: {UNDECIDED if card['made'] is None else card['made']}",
        f"material~: {UNDECIDED if card['material'] is None else card['material']}",
        f"flag: {card['flag']}",
        "---",
        "",
        f"# 镜头 {i:02d} / {total}（{t0}–{t1}s）",
        "",
        "## 看到什么（实测）",
        seen,
        "",
        "## 推断与依据（推断加 ~）",
        f"tags~: {', '.join(card['tags']) if card['tags'] else '（无）'}",
        f"keyframe: {card['keyframe'] or '（无）'}",
        "",
        "## 提示词 / 复刻提示",
        card["remake"] or "（待补）",
        "",
    ]
    body = "\n".join(lines)
    return f"<!-- ~{estimate_tokens(body)} tokens -->\n{body}"


def render_card(
    asset: Asset,
    cards: list[dict[str, Any]],
    *,
    readers: list[str] | None = None,
    confidence: float | None = None,
    open_questions: list[str] | None = None,
) -> str:
    """L0 卡片：front matter + 文件地图。目标 ≤ ~150 tokens 的概览。"""
    readers = readers or ["tools"]
    oq = list(open_questions or [])
    if any(c["made"] is None for c in cards) and not oq:
        oq.append("制作方式未判定（无 VLM/测量证据）")
    source = {
        "file": os.path.basename(asset.path),
        "sha256": asset.sha256,
        "duration": asset.duration_sec,
        "size": asset.size_bytes,
        "wh": [asset.width, asset.height],
    }
    total_est = sum(estimate_tokens(_card_line(c)) for c in cards)
    shot_est = max(1, total_est // max(1, len(cards)))
    fm = [
        "---",
        f"name: {os.path.basename(asset.path)}",
        f"source: {json.dumps(source, ensure_ascii=False)}",
        f"shots: {len(cards)}",
        f"made_mix~: {{}}  # 未判定",
        f"confidence: {confidence if confidence is not None else 'null'}",
        f"readers: [{', '.join(readers)}]",
        f"open_questions: {json.dumps(oq, ensure_ascii=False)}",
        f"tokens~: {total_est}",
        "---",
        "",
        f"# 镜头卡 · {os.path.basename(asset.path)}",
        "",
        "## 文件地图",
        "",
        "| 文件 | ~tokens | 内容 · 何时打开 |",
        "|---|---|---|",
        "| SHOTS.md | {SELF_TOKENS} | 本卡（概览） |",
        f"| timeline.md | ~{total_est} | 每镜一行，先看这个 |",
        f"| shots/000.md … shots/{len(cards) - 1:03d}.md | 各 ~{shot_est} | 单个镜头详情，需要细节再开 |",
        "",
        "约定：带 `~` 的字段是推断，不带的是实测；`flag: 待确认` 的镜头需人工或 VLM 复核。",
        "",
    ]
    text = "\n".join(fm)
    return text.replace("{SELF_TOKENS}", str(estimate_tokens(text)))


def render_deck(
    asset: Asset,
    cards: list[dict[str, Any]],
    *,
    readers: list[str] | None = None,
    confidence: float | None = None,
    open_questions: list[str] | None = None,
) -> dict[str, str]:
    """返回 {相对路径: 内容}：SHOTS.md / timeline.md / shots/NNN.md。"""
    files: dict[str, str] = {
        "SHOTS.md": render_card(asset, cards, readers=readers, confidence=confidence, open_questions=open_questions),
        "timeline.md": render_timeline(asset, cards),
    }
    for c in cards:
        files[f"shots/{c['index']:03d}.md"] = render_shot(asset, c, len(cards))
    return files


def write_deck(dir_path: str, files: dict[str, str]) -> list[str]:
    """把 render_deck 的输出写到目录，返回写出的绝对路径列表。"""
    written: list[str] = []
    for rel, content in files.items():
        p = os.path.join(dir_path, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        written.append(p)
    return written
