"""阶段 2b 写前层：brief → 多视角调研提纲 → 大纲 → 多候选脚本 → rubric 初评 → 审批卡。

- 调研视角参考 STORM（arXiv 2402.14207）：先造多个 persona 视角，再收资料、再写；
- 多候选参考 Creative-MAD（arXiv 2609.00683）：同 brief 出多个候选、按不同认知镜头防趋同；
- 评分与拦截用 rubric.py（WritingBench 路线）；LLM 通过注入的 client.chat(...) 调用，
  零依赖、不直接依赖网络/方舟，测试用假 client。

client 协议：client.chat(prompt: str, system: str = "", max_tokens: int = 4000, temperature: float = 0.7) -> str
"""

from __future__ import annotations

import json
import re
from typing import Any

from .genes import build_genes
from .models import BrandProfile
from .rubric import build_rubric, evaluate

DEFAULT_PERSONAS = ("目标用户", "平台算法", "竞品")

_PERSONA_QUESTIONS: dict[str, tuple[str, ...]] = {
    "目标用户": (
        "他此刻在什么场景下刷到这条内容？",
        "他最抗拒、最想划走的是什么？",
        "什么具体细节能让他相信、让他行动？",
    ),
    "平台算法": (
        "前 3 秒什么信号能留住人（完播/停留）？",
        "标题与首句含什么关键词容易被检索到？",
        "什么形式更容易被收藏或转发？",
    ),
    "竞品": (
        "同类内容都在说哪些卖点（同质化）？",
        "我们能说、而竞品不能说的差异点是什么？",
        "哪个卖点已经被说烂了、要换一种说法？",
    ),
}

_SCRIPT_SYSTEM = (
    "你是营销短视频脚本策划。只输出 JSON，不要解释。"
    "严格用品牌创意基因里的 guardrails（禁用词、色板、调性）与给定的大纲；"
    "禁止编造素材库里没有的事实或数据（卖点必须能指向给定素材/标签/original brief）。"
)

_OUTPUT_SHAPE = (
    '{"candidates": [{"id": "c1", "title": "标题（按平台字数）", "text": "口播/正文全文", '
    '"shots": [{"ref": "素材或镜头标识（可空）", "note": "这个镜头讲什么"}], "angle": "本条用到的认知镜头/视角"}]}'
)


def _keywords(brief: str, limit: int = 5) -> list[str]:
    from .rubric import _brief_keywords

    return _brief_keywords(brief, limit=limit)


def research_angles(brief: str, genes: dict[str, Any], personas: tuple[str, ...] | list[str] = DEFAULT_PERSONAS) -> list[dict[str, Any]]:
    """多视角调研提纲（不联网，纯结构）：每个 persona 3 个问题 + 可从库存取的证据提示。"""
    top_tags = list((genes.get("inventory") or {}).get("top_tags") or [])
    kws = _keywords(brief)
    out: list[dict[str, Any]] = []
    for p in personas:
        qs = list(_PERSONA_QUESTIONS.get(p, ("这条内容要解决的问题是什么？",)))
        out.append({
            "persona": p,
            "questions": qs,
            "evidence_hints": {
                "top_tags": top_tags[:5],
                "brief_keywords": kws,
                "has_vo": (genes.get("inventory") or {}).get("vo_coverage", 0) > 0,
            },
        })
    return out


def build_outline(brief: str, genes: dict[str, Any], angles: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """按四类叙事单元搭大纲骨架，每段给出这次 brief 的提示（不是文案）。"""
    kws = _keywords(brief)
    top_tags = list((genes.get("inventory") or {}).get("top_tags") or [])
    tone = (genes.get("brand") or {}).get("tone_tags") or []
    persona_q = "；".join(q for a in (angles or []) for q in a["questions"][:1])[:120]
    return [
        {"unit": "hook", "goal": "前 3 秒抓注意", "hint": f"用 brief 关键词「{kws[0] if kws else '商品'}」+ 一个具体场景/冲突开头", "avoid": "泛泛的品牌自我介绍"},
        {"unit": "pain", "goal": "场景共鸣", "hint": f"围绕「{[q for a in (angles or []) if a['persona']=='目标用户' for q in a['questions']][:1] or ['目标用户场景']}」写一句共鸣" if persona_q else "写一句目标用户的场景共鸣", "avoid": "空泛形容词"},
        {"unit": "proof", "goal": "用素材证明", "hint": f"优先引用库存高频标签：{'、'.join(top_tags[:4]) or '（暂无标签，用 brief 里的产品事实）'}", "avoid": "无来源的数据与宣称"},
        {"unit": "cta", "goal": "行动指令", "hint": f"一句明确下一步；语气对齐调性：{'、'.join(tone) or '未设'}", "avoid": "多个 CTA 并列"},
    ]


def render_prompt(
    brief: str,
    genes: dict[str, Any],
    outline: list[dict[str, Any]],
    rubric: list[dict[str, Any]],
    *,
    n: int = 3,
    platform: str | None = None,
    duration_sec: float | None = None,
) -> str:
    r_items = "\n".join(f"- [{r['kind']}] {r['question']}" for r in rubric)
    ol = "\n".join(f"- {o['unit']}（{o['goal']}）：{o['hint']}；避免：{o['avoid']}" for o in outline)
    return (
        f"brief：{brief}\n"
        + (f"平台：{platform}\n" if platform else "")
        + (f"时长：{duration_sec} 秒（口播字数按 每秒约 4 字）\n" if duration_sec else "")
        + f"\n创意基因（务必遵守 guardrails）：\n{json.dumps(genes, ensure_ascii=False, indent=1)}\n\n"
        + f"大纲：\n{ol}\n\n"
        + f"评分标准（生成后会被逐条检查）：\n{r_items}\n\n"
        + f"请生成 {n} 条**角度不同**的候选（用不同的认知镜头：如数据实证 / 场景冲突 / 反差对比），"
        + f"每条都要过硬规则（不含禁用词、有 CTA、覆盖 brief 关键词）。\n输出 JSON：\n{_OUTPUT_SHAPE}"
    )


def _parse_json(reply: str) -> Any:
    """从模型回复里抠出 JSON（容忍 ```json 围栏与前后废话）。"""
    t = reply.strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", t)
    if m:
        t = m.group(1).strip()
    if not (t.startswith("{") or t.startswith("[")):
        i = min([x for x in (t.find("{"), t.find("[")) if x >= 0] or [0])
        t = t[i:]
    return json.loads(t)


def write_candidates(
    client: Any,
    brief: str,
    genes: dict[str, Any],
    rubric: list[dict[str, Any]],
    *,
    brand: BrandProfile | None = None,
    n: int = 3,
    platform: str | None = None,
    duration_sec: float | None = None,
    max_rounds: int = 2,
) -> dict[str, Any]:
    """生成 n 条候选并按 rubric 做确定性初评；硬项 fail 的候选回喂修改（最多 max_rounds 轮）。

    返回 {"candidates": [...], "rounds": [...], "remaining_issues": [...]}；
    每条候选带 rubric 评估结果与 verdict；不抛异常除非 JSON 完全不可解析。
    """
    angles = research_angles(brief, genes)
    outline = build_outline(brief, genes, angles)
    prompt = render_prompt(brief, genes, outline, rubric, n=n, platform=platform, duration_sec=duration_sec)
    reply = client.chat(prompt, system=_SCRIPT_SYSTEM, max_tokens=6000, temperature=0.8)
    rounds: list[dict[str, Any]] = []
    cands: list[dict[str, Any]] = []
    for rnd in range(max_rounds):
        try:
            data = _parse_json(reply)
            raw = data.get("candidates", data) if isinstance(data, dict) else data
            if not isinstance(raw, list) or not raw:
                raise ValueError("候选为空")
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            rounds.append({"round": rnd + 1, "error": f"JSON 无法解析：{exc}"})
            if rnd == max_rounds - 1:
                return {"candidates": [], "rounds": rounds, "remaining_issues": ["JSON 无法解析"]}
            reply = client.chat(prompt + "\n\n上一版不是合法 JSON，请只输出 JSON。", system=_SCRIPT_SYSTEM, max_tokens=6000, temperature=0.4)
            continue
        cands = []
        bad: list[str] = []
        for i, c in enumerate(raw):
            if not isinstance(c, dict):
                continue
            text = str(c.get("text") or "").strip()
            title = str(c.get("title") or "").strip()
            ev = evaluate(text, rubric, brand, title=title)
            cands.append({
                "id": str(c.get("id") or f"c{i+1}"),
                "title": title,
                "text": text,
                "shots": c.get("shots") or [],
                "angle": str(c.get("angle") or ""),
                "rubric": ev,
            })
            if ev["verdict"] == "fail":
                fails = [x for x in ev["items"] if x["result"] == "fail"]
                bad.append(f"{cand_id(c,i)}: " + "；".join(f"{x['id']}（{x['detail']}）" for x in fails))
        rounds.append({"round": rnd + 1, "candidates": len(cands), "failed": len(bad)})
        if not bad or rnd == max_rounds - 1:
            return {"candidates": cands, "rounds": rounds, "remaining_issues": bad}
        fix = ("以下候选没通过硬规则，逐条修正后**重新输出全部候选**的完整 JSON（不要解释）：\n- " + "\n- ".join(bad)
               + "\n\n上一版：\n" + reply[:8000])
        reply = client.chat(prompt + "\n\n" + fix, system=_SCRIPT_SYSTEM, max_tokens=6000, temperature=0.4)
    return {"candidates": cands, "rounds": rounds, "remaining_issues": []}


def cand_id(c: dict[str, Any], i: int) -> str:
    return str(c.get("id") or f"c{i+1}")


def approval_card(
    brief: str,
    genes: dict[str, Any],
    rubric: list[dict[str, Any]],
    result: dict[str, Any],
    *,
    shots: list[dict[str, Any]] | None = None,
    platform: str | None = None,
    duration_sec: float | None = None,
) -> dict[str, Any]:
    """脚本审批卡：给人和下游 Agent 看的单一事实快照。

    - brief / 平台 / 时长
    - 品牌与 guardrails
    - 库存摘要（素材数 / 镜头数 / 口播覆盖率）
    - rubric 清单（id + question）
    - 候选列表：id / title / verdict / score / 失败项
    - recommended：第一个 verdict=pass 的候选 id，否则最高 score
    - shots：用到的镜头及授权状态（调用方传入；无则空）
    """
    cands = result.get("candidates") or []
    rec = None
    for c in cands:
        if c["rubric"]["verdict"] == "pass":
            rec = c["id"]
            break
    if rec is None and cands:
        rec = max(cands, key=lambda c: c["rubric"]["score"])["id"]
    inv = genes.get("inventory") or {}
    return {
        "brief": brief,
        "platform": platform,
        "duration_sec": duration_sec,
        "brand": (genes.get("brand") or {}).get("name"),
        "guardrails": genes.get("guardrails") or {},
        "inventory_summary": {
            "assets": inv.get("assets", 0), "shots": inv.get("shots", 0),
            "vo_coverage": inv.get("vo_coverage", 0),
        },
        "rubric": [{"id": r["id"], "question": r["question"], "kind": r["kind"]} for r in rubric],
        "candidates": [
            {
                "id": c["id"], "title": c["title"], "verdict": c["rubric"]["verdict"],
                "score": c["rubric"]["score"], "angle": c.get("angle", ""),
                "failed": [x["id"] for x in c["rubric"]["items"] if x["result"] == "fail"],
            }
            for c in cands
        ],
        "recommended": rec,
        "remaining_issues": result.get("remaining_issues") or [],
        "shots": shots or [],
    }


def plan_brief(
    client: Any,
    brief: str,
    brand: BrandProfile,
    assets: list,
    chunks: list,
    *,
    n: int = 3,
    platform: str | None = None,
    duration_sec: float | None = None,
    max_rounds: int = 2,
) -> dict[str, Any]:
    """端到端：genes → rubric → 候选脚本 → 审批卡。返回 {"genes", "rubric", "candidates", "card", "rounds"}。"""
    genes = build_genes(brand, assets, chunks)
    rubric = build_rubric(brief, brand, platform=platform, duration_sec=duration_sec)
    result = write_candidates(client, brief, genes, rubric, brand=brand, n=n, platform=platform,
                              duration_sec=duration_sec, max_rounds=max_rounds)
    card = approval_card(brief, genes, rubric, result, platform=platform, duration_sec=duration_sec)
    return {"genes": genes, "rubric": rubric, "candidates": result["candidates"], "card": card, "rounds": result["rounds"]}
