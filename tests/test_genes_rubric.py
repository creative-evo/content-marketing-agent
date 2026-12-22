"""阶段 2 写前层：创意基因 + 动态 rubric 测试。零第三方依赖。"""

from __future__ import annotations

import unittest

from brandvault import Asset, AssetType, BrandProfile, Chunk
from brandvault.genes import build_genes
from brandvault.rubric import build_rubric, evaluate


def _brand() -> BrandProfile:
    return BrandProfile(brand_id="b1", name="拾光咖啡", tone_tags=["温暖", "轻快"], audience="通勤白领",
                        banned_words=["最", "第一"], palette_hex=["#6c4cf6"])


def _assets() -> list[Asset]:
    return [
        Asset(asset_uid="ast_1", brand_id="b1", path="/v1.mp4", asset_type=AssetType.VIDEO, sha256="1" * 64, duration_sec=10.0),
        Asset(asset_uid="ast_2", brand_id="b1", path="/p1.png", asset_type=AssetType.IMAGE, sha256="2" * 64),
    ]


def _chunks() -> list[Chunk]:
    return [
        Chunk(chunk_id="c1", asset_uid="ast_1", brand_id="b1", kind="shot", start_ts=0.0, end_ts=5.0, text="冷萃倒入杯中", tags=["咖啡", "通勤"]),
        Chunk(chunk_id="c2", asset_uid="ast_1", brand_id="b1", kind="shot", start_ts=5.0, end_ts=10.0, text="", tags=["咖啡"]),
        Chunk(chunk_id="c3", asset_uid="ast_2", brand_id="b1", kind="image", tags=["产品图"]),
    ]


class TestGenes(unittest.TestCase):
    def test_inventory_and_guardrails(self):
        g = build_genes(_brand(), _assets(), _chunks())
        self.assertEqual(g["brand"]["name"], "拾光咖啡")
        self.assertEqual(g["guardrails"]["banned_words"], ["最", "第一"])
        inv = g["inventory"]
        self.assertEqual(inv["assets"], 2)
        self.assertEqual(inv["by_type"], {"video": 1, "image": 1})
        self.assertEqual(inv["shots"], 2)
        self.assertEqual(inv["shots_with_text"], 1)
        self.assertEqual(inv["vo_coverage"], 0.5)
        self.assertEqual(inv["top_tags"][0], "咖啡")
        self.assertEqual([u["id"] for u in g["narrative_units"]], ["hook", "pain", "proof", "cta"])
        self.assertEqual(g["open_questions"], [])

    def test_empty_library_questions(self):
        g = build_genes(_brand(), [], [])
        self.assertTrue(any("素材库为空" in q for q in g["open_questions"]))
        g2 = build_genes(_brand(), _assets()[:1], _chunks()[:1])
        self.assertEqual(g2["inventory"]["vo_coverage"], 1.0)


class TestRubric(unittest.TestCase):
    def test_build_items(self):
        r = build_rubric("给通勤白领推冷萃咖啡，突出低因", _brand(), platform="xiaohongshu", duration_sec=15)
        ids = [i["id"] for i in r]
        for want in ("R-ban", "R-cta", "R-brief", "R-hook", "R-title", "R-claim", "R-tone"):
            self.assertIn(want, ids)
        self.assertTrue(any("冷萃" in i["question"] or "通勤" in i["question"] for i in r if i["id"] == "R-brief"))

    def test_evaluate_blocks_banned_word(self):
        r = build_rubric("推冷萃咖啡", _brand())
        out = evaluate("这是最好喝的冷萃咖啡，立即下单", r, _brand())
        self.assertEqual(out["verdict"], "fail")
        bad = {x["id"]: x for x in out["items"]}
        self.assertEqual(bad["R-ban"]["result"], "fail")
        self.assertEqual(bad["R-cta"]["result"], "pass")
        self.assertEqual(bad["R-claim"]["result"], "unknown")

    def test_evaluate_pass_and_length(self):
        r = build_rubric("推冷萃咖啡", _brand(), platform="xiaohongshu")
        out = evaluate("拾光咖啡冷萃上线，评论区领取试饮券", r, _brand(), title="夏天就该喝冷萃咖啡呀" * 3)
        items = {x["id"]: x for x in out["items"]}
        self.assertEqual(items["R-title"]["result"], "fail")  # 30 字 > 20
        self.assertEqual(items["R-body"]["result"], "pass")
        self.assertEqual(out["verdict"], "fail")  # 硬项 fail

    def test_hook_item(self):
        r = build_rubric("推冷萃咖啡", _brand(), duration_sec=15)
        out = evaluate("早上九点的地铁上，一杯冷萃救了我。拾光咖啡新品，评论区见", r, _brand())
        items = {x["id"]: x for x in out["items"]}
        self.assertEqual(items["R-hook"]["result"], "pass")


if __name__ == "__main__":
    unittest.main()
