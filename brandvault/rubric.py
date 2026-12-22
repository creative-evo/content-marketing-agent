"""动态 rubric（阶段 2 写前层，第二块）：按 brief 现场生成评分项，并对草稿做确定性初评。

依据 WritingBench（arXiv 2503.05244）：评分标准应随每条 brief 动态生成，
而不是一张固定 rubric 打所有稿；依据 2612.00597：rubric 措辞要固定词表，不让模型自造术语。

本模块**零依赖、不调用 LLM**：只产出可判定的硬规则 + 需要 LLM/人工打分的软项（标 unknown）。
硬规则先跑，过不了硬规则的稿不进下一关。
"""

from __future__ import annotations

import re
from typing import Any

from .compliance import check_banned_words
from .models import BrandProfile

CTA_WORDS = ("立即", "点击", "下单", "购买", "关注", "评论区", "私信", "链接", "预约", "扫码", "领取", "试试", "囤")

# 各平台文案硬规格（2026-12 核实口径；来源见 outputs/marketing-agent-sources-platforms-experiments-2026-12.md）
PLATFORM_LIMITS: dict[str, dict[str, int]] = {
    "xiaohongshu": {"title_max": 20, "body_max": 1000},
    "douyin": {"title_max": 55},
    "shipinhao": {"title_max": 16, "body_max": 1000},
    "gongzhonghao": {"title_max": 64, "body_max": 20000},
    "bilibili": {"title_max": 80},
}


def _brief_keywords(brief: str, limit: int = 5) -> list[str]:
    """从 brief 抽关键词：中文按 2-gram 切（不依赖分词器），英文/数字保留 ≥3 字符的整词。"""
    stop = {"我们", "这个", "那个", "需要", "希望", "用户", "内容", "一条", "视频", "图文", "脚本", "做一", "怎么做",
            "一个", "一下", "什么", "可以", "要用", "用来", "帮我", "写一", "推一", "给通", "的冷"}
    out: list[str] = []
    for tok in re.findall(r"[A-Za-z0-9]{3,}|[\u4e00-\u9fff]{2,}", brief):
        if re.match(r"[A-Za-z0-9]", tok):
            grams = [tok]
        elif len(tok) <= 4:
            grams = [tok]
        else:
            grams = [tok[i:i + 2] for i in range(len(tok) - 1)]
        for g in grams:
            if g in stop or g in out:
                continue
            out.append(g)
            if len(out) >= limit:
                return out
    return out


def build_rubric(
    brief: str,
    brand: BrandProfile | None = None,
    *,
    platform: str | None = None,
    duration_sec: float | None = None,
) -> list[dict[str, Any]]:
    """生成评分项列表。每项：{id, question, weight, kind(hard|soft), check}。

    hard = 确定性可判（违反即拦截）；soft = 需 LLM/人工打分的项，evaluate 返回 unknown。
    """
    items: list[dict[str, Any]] = []
    if brand is not None and brand.banned_words:
        items.append({
            "id": "R-ban",
            "question": f"是否不含品牌禁用词（{len(brand.banned_words)} 个）",
            "weight": 1.0, "kind": "hard", "check": "banned_words",
        })
    if brand is not None and brand.name:
        items.append({
            "id": "R-brand",
            "question": f"是否出现品牌名「{brand.name}」或明确品牌指代",
            "weight": 0.5, "kind": "soft", "check": "brand_mention",
        })
    items.append({
        "id": "R-cta",
        "question": "是否有一句明确的行动指令（CTA）",
        "weight": 0.5, "kind": "hard", "check": "cta",
    })
    kws = _brief_keywords(brief)
    if kws:
        items.append({
            "id": "R-brief",
            "question": f"是否覆盖 brief 关键词：{'、'.join(kws)}",
            "weight": 1.0, "kind": "hard", "check": "brief_keywords", "keywords": kws,
        })
    if duration_sec and duration_sec > 0:
        items.append({
            "id": "R-hook",
            "question": "前 3 秒是否出现品牌名或 brief 关键词（hook 落在开头）",
            "weight": 0.5, "kind": "hard", "check": "hook_first3s", "keywords": kws,
        })
    if platform and platform in PLATFORM_LIMITS:
        lim = PLATFORM_LIMITS[platform]
        if "title_max" in lim:
            items.append({
                "id": "R-title",
                "question": f"{platform} 标题 ≤ {lim['title_max']} 字",
                "weight": 0.5, "kind": "hard", "check": "title_length", "max": lim["title_max"],
            })
        if "body_max" in lim:
            items.append({
                "id": "R-body",
                "question": f"{platform} 正文 ≤ {lim['body_max']} 字",
                "weight": 0.5, "kind": "hard", "check": "body_length", "max": lim["body_max"],
            })
    items.append({
        "id": "R-claim",
        "question": "每个卖点是否有素材证据或可验证来源（无编造宣称）",
        "weight": 1.0, "kind": "soft", "check": "claim_evidence",
    })
    items.append({
        "id": "R-tone",
        "question": "语气是否符合品牌调性（tone_tags）",
        "weight": 0.5, "kind": "soft", "check": "tone",
    })
    return items


def evaluate(text: str, rubric: list[dict[str, Any]], brand: BrandProfile | None = None,
             *, title: str = "") -> dict[str, Any]:
    """对一份草稿跑确定性检查。返回 {verdict, score, items:[{id,result,detail}]}。

    result: pass / fail / unknown（soft 项留给 LLM judge 或人工）。
    verdict: 任一 hard 项 fail → "fail"；否则 "pass"。score = 已判定项按 weight 的通过率。
    """
    results: list[dict[str, Any]] = []
    for it in rubric:
        check = it["check"]
        r = "unknown"
        detail = ""
        if check == "banned_words":
            v = check_banned_words(text, brand) if brand else []
            if v:
                r = "fail"
                detail = "命中禁用词：" + "、".join(sorted({x.detail.get('word', '') for x in v}))
            else:
                r = "pass"
        elif check == "cta":
            hit = next((w for w in CTA_WORDS if w in text), None)
            r = "pass" if hit else "fail"
            detail = f"命中 {hit}" if hit else "没有 CTA 词"
        elif check == "brief_keywords":
            hit = [k for k in it.get("keywords", []) if k in text]
            r = "pass" if hit else "fail"
            detail = f"命中 {hit}" if hit else "一个关键词都没有"
        elif check == "hook_first3s":
            head = text.strip()[:20]
            names = [brand.name] if (brand and brand.name) else []
            hit = any(n and n in head for n in names) or any(k in head for k in it.get("keywords", []))
            r = "pass" if hit else "fail"
            detail = f"开头 20 字：{head!r}"
        elif check == "title_length":
            r = "pass" if len(title) <= it["max"] else "fail"
            detail = f"{len(title)}/{it['max']}"
        elif check == "body_length":
            r = "pass" if len(text) <= it["max"] else "fail"
            detail = f"{len(text)}/{it['max']}"
        results.append({"id": it["id"], "result": r, "detail": detail})

    hard_fail = any(r["result"] == "fail" and it["kind"] == "hard" for r, it in zip(results, rubric))
    judged = [(r, it) for r, it in zip(results, rubric) if r["result"] != "unknown"]
    wsum = sum(it["weight"] for _, it in judged)
    wpass = sum(it["weight"] for r, it in judged if r["result"] == "pass")
    return {"verdict": "fail" if hard_fail else "pass", "score": round(wpass / wsum, 3) if wsum else 0.0,
            "items": results}
