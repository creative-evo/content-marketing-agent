"""阶段 2b 写前层：brief→调研提纲→大纲→多候选→审批卡 测试（假 client，零依赖）。"""

from __future__ import annotations

import json
import unittest

from brandvault import Asset, AssetType, BrandProfile, Chunk
from brandvault.plan import (
    approval_card,
    build_outline,
    plan_brief,
    render_prompt,
    research_angles,
    write_candidates,
)
from brandvault.rubric import build_rubric


def _brand() -> BrandProfile:
    return BrandProfile(brand_id="b1", name="拾光咖啡", tone_tags=["温暖"], audience="通勤白领",
                        banned_words=["最", "第一"])


def _assets():
    return [Asset(asset_uid="ast_1", brand_id="b1", path="/v.mp4", asset_type=AssetType.VIDEO, sha256="1" * 64, duration_sec=10.0)]


def _chunks():
    return [Chunk(chunk_id="c1", asset_uid="ast_1", brand_id="b1", kind="shot", start_ts=0.0, end_ts=10.0, text="冷萃倒入杯中", tags=["咖啡", "通勤"])]


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    def chat(self, prompt, system="", max_tokens=4000, temperature=0.7):
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else "{}"


def _cands(*texts, title="冷萃上新"):
    return json.dumps({"candidates": [
        {"id": f"c{i+1}", "title": title, "text": t, "shots": [], "angle": "场景冲突"} for i, t in enumerate(texts)
    ]}, ensure_ascii=False)


class TestAnglesAndOutline(unittest.TestCase):
    def test_angles(self):
        from brandvault.genes import build_genes
        g = build_genes(_brand(), _assets(), _chunks())
        a = research_angles("给通勤白领推冷萃咖啡", g)
        self.assertEqual([x["persona"] for x in a], ["目标用户", "平台算法", "竞品"])
        self.assertTrue(all(len(x["questions"]) == 3 for x in a))
        self.assertIn("咖啡", a[0]["evidence_hints"]["top_tags"])

    def test_outline_and_prompt(self):
        from brandvault.genes import build_genes
        g = build_genes(_brand(), _assets(), _chunks())
        angles = research_angles("推冷萃咖啡", g)
        ol = build_outline("推冷萃咖啡", g, angles)
        self.assertEqual([o["unit"] for o in ol], ["hook", "pain", "proof", "cta"])
        r = build_rubric("推冷萃咖啡", _brand())
        p = render_prompt("推冷萃咖啡", g, ol, r, n=3, platform="xiaohongshu", duration_sec=15)
        self.assertIn("创意基因", p)
        self.assertIn("candidates", p)
        self.assertIn("禁用词", p)


class TestWriteCandidates(unittest.TestCase):
    def test_success(self):
        r = build_rubric("推冷萃咖啡", _brand())
        client = FakeClient([_cands("早上九点地铁上，一杯冷萃救了我。拾光咖啡新品，评论区领取试饮券",
                                    "打工人下午三点必犯困，冷萃咖啡了解一下，点击链接下单")])
        out = write_candidates(client, "推冷萃咖啡", {"brand": {"name": "拾光咖啡"}}, r, brand=_brand())
        self.assertEqual(len(out["candidates"]), 2)
        self.assertTrue(all(c["rubric"]["verdict"] == "pass" for c in out["candidates"]))
        self.assertEqual(out["remaining_issues"], [])
        self.assertEqual(len(client.prompts), 1)
        card = approval_card("推冷萃咖啡", {"brand": {"name": "拾光咖啡"}, "inventory": {}, "guardrails": {}}, r, out)
        self.assertEqual(card["recommended"], "c1")

    def test_repair_round(self):
        r = build_rubric("推冷萃咖啡", _brand())
        bad = _cands("这是最好的冷萃咖啡")  # 命中禁用词「最」+ 无 CTA
        good = _cands("早上九点地铁上，一杯冷萃救了我。拾光咖啡新品，点击链接领取试饮券")
        client = FakeClient([bad, good])
        out = write_candidates(client, "推冷萃咖啡", {"brand": {"name": "拾光咖啡"}}, r, brand=_brand())
        self.assertEqual(len(out["rounds"]), 2)
        self.assertEqual(out["rounds"][0]["failed"], 1)
        self.assertEqual(out["candidates"][0]["rubric"]["verdict"], "pass")
        self.assertEqual(out["remaining_issues"], [])
        self.assertIn("没通过硬规则", client.prompts[1])

    def test_bad_json_then_ok(self):
        r = build_rubric("推冷萃咖啡", _brand())
        client = FakeClient(["抱歉我不能", "```json\n" + _cands("拾光咖啡冷萃，评论区领取") + "\n```"])
        out = write_candidates(client, "推冷萃咖啡", {"brand": {"name": "拾光咖啡"}}, r, brand=_brand())
        self.assertEqual(len(out["candidates"]), 1)
        self.assertIn("JSON 无法解析", out["rounds"][0]["error"])

    def test_plan_brief_end_to_end(self):
        client = FakeClient([_cands("早上九点地铁上，一杯冷萃救了我。拾光咖啡，评论区领取试饮券", title="冷萃咖啡")])
        out = plan_brief(client, "推冷萃咖啡", _brand(), _assets(), _chunks(), n=1, platform="xiaohongshu", duration_sec=15)
        self.assertIn("inventory", out["genes"])
        ids = [r["id"] for r in out["rubric"]]
        self.assertIn("R-ban", ids)
        self.assertEqual(len(out["candidates"]), 1)
        card = out["card"]
        self.assertEqual(card["brand"], "拾光咖啡")
        self.assertEqual(card["recommended"], "c1")
        self.assertEqual(card["candidates"][0]["verdict"], "pass")
        self.assertTrue(card["rubric"])


if __name__ == "__main__":
    unittest.main()
