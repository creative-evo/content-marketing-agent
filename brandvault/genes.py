"""创意基因 genes（阶段 2 写前层，第一块）：把品牌档案 + 素材库库存翻译成结构化「创意基因」。

对应 CutAgent（arXiv 2611.22418）的 GeneAgent 思路：创意不是凭空写，
而是把品牌/商品/可用素材翻译成可复用的叙事单元与约束，再交给脚本 Agent。

本模块**确定性、零依赖、不调用 LLM**：只做事实汇总与结构约定，
文案类候选由后续生成步骤填充。输出是纯 dict，可直接序列化进 brief。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from .models import Asset, BrandProfile, Chunk

# 叙事单元骨架：每段营销短视频/图文都应能落到这四类之一（对应 AIDA / 短视频结构）
NARRATIVE_UNITS: list[dict[str, str]] = [
    {"id": "hook", "purpose": "前 3 秒抓注意：冲突 / 反常识 / 具体场景", "candidates": []},
    {"id": "pain", "purpose": "痛点或场景共鸣：用户此刻在烦恼什么", "candidates": []},
    {"id": "proof", "purpose": "证明：实拍镜头、细节特写、数据或第三方背书", "candidates": []},
    {"id": "cta", "purpose": "行动指令：一句明确的下一步", "candidates": []},
]


def build_genes(
    brand: BrandProfile,
    assets: list[Asset],
    chunks: list[Chunk],
    *,
    top_tags: int = 8,
) -> dict[str, Any]:
    """汇总品牌档案与素材库存，产出创意基因。

    输出：
      brand       品牌识别与调性
      guardrails  合规禁区（禁用词）+ 视觉约束（色板/字体）
      inventory   素材库存事实：数量、类型分布、总时长、镜头数、口播覆盖率、高频标签
      narrative_units  四类叙事单元骨架（候选待生成步骤填充）
      open_questions   库存缺口（如没有口播素材 / 没有可用实拍镜头）
    """
    by_type: Counter[str] = Counter()
    total_dur = 0.0
    for a in assets:
        by_type[a.asset_type.value] += 1
        if a.duration_sec:
            total_dur += float(a.duration_sec)

    shots = [c for c in chunks if c.kind in ("shot", "audio")]
    shots_with_text = [c for c in shots if (c.text or "").strip()]
    vo_cov = round(len(shots_with_text) / len(shots), 2) if shots else 0.0

    tag_counter: Counter[str] = Counter()
    for c in chunks:
        for t in c.tags or []:
            if t:
                tag_counter[t] += 1

    open_q: list[str] = []
    if not assets:
        open_q.append("素材库为空：先上传至少 1 条实拍素材")
    if shots and not shots_with_text:
        open_q.append("镜头没有口播/文本：脚本无法引用现有台词，需生成旁白")
    if not shots:
        open_q.append("没有可复用的视频镜头（仅有图片或没有素材）")

    return {
        "brand": {
            "brand_id": brand.brand_id,
            "name": brand.name,
            "slogan": brand.slogan,
            "tone_tags": list(brand.tone_tags),
            "audience": brand.audience,
        },
        "guardrails": {
            "banned_words": list(brand.banned_words),
            "palette_hex": list(brand.palette_hex),
            "fonts": list(brand.fonts),
        },
        "inventory": {
            "assets": len(assets),
            "by_type": dict(by_type),
            "total_duration_sec": round(total_dur, 1),
            "shots": len(shots),
            "shots_with_text": len(shots_with_text),
            "vo_coverage": vo_cov,
            "top_tags": [t for t, _ in tag_counter.most_common(top_tags)],
        },
        "narrative_units": [dict(u, candidates=list(u["candidates"])) for u in NARRATIVE_UNITS],
        "open_questions": open_q,
    }
