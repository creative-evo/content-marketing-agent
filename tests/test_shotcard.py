"""镜头卡 shotcard 测试（阶段 1）。零第三方依赖。"""

from __future__ import annotations

import tempfile
import unittest

from brandvault import Asset, AssetType, Chunk, build_deck, estimate_tokens, render_deck, render_timeline, write_deck


def _asset() -> Asset:
    return Asset(
        asset_uid="ast_" + "a" * 32,
        brand_id="b1",
        path="/data/coffee_tour.mp4",
        asset_type=AssetType.VIDEO,
        sha256="a" * 64,
        size_bytes=1024,
        duration_sec=15.0,
        width=1080,
        height=1920,
    )


def _chunks() -> list[Chunk]:
    return [
        Chunk(chunk_id="c1", asset_uid="ast_" + "a" * 32, brand_id="b1", kind="shot", start_ts=5.0, end_ts=10.0, text="第二镜口播"),
        Chunk(chunk_id="c0", asset_uid="ast_" + "a" * 32, brand_id="b1", kind="shot", start_ts=0.0, end_ts=5.0, text="冷萃咖啡入手", tags=["通勤", "咖啡"]),
        Chunk(chunk_id="c2", asset_uid="ast_" + "a" * 32, brand_id="b1", kind="shot", start_ts=10.0, end_ts=15.0),
    ]


class TestEstimateTokens(unittest.TestCase):
    def test_cjk_and_ascii(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("四个汉字"), 4)
        self.assertEqual(estimate_tokens("abcd"), 1)
        self.assertGreater(estimate_tokens("中文 and english"), estimate_tokens("中文"))


class TestBuildDeck(unittest.TestCase):
    def test_sorted_by_time_and_flags(self):
        cards = build_deck(_asset(), _chunks())
        self.assertEqual([c["index"] for c in cards], [0, 1, 2])
        self.assertEqual([c["start_ts"] for c in cards], [0.0, 5.0, 10.0])
        self.assertEqual(cards[0]["flag"], "ok")
        self.assertEqual(cards[2]["flag"], "待确认")  # 无文本无标签
        self.assertIsNone(cards[0]["made"])  # 无 VLM 证据 → 未定

    def test_empty_chunks(self):
        self.assertEqual(build_deck(_asset(), []), [])


class TestRender(unittest.TestCase):
    def test_timeline_fixed_key_order_and_tilde(self):
        cards = build_deck(_asset(), _chunks())
        line0 = next(l for l in render_timeline(_asset(), cards).splitlines() if l.startswith("#00 "))
        self.assertTrue(line0.startswith("#00 0.0–5.0s | "))
        keys = [part.split(":")[0].strip() for part in line0.split("| ")[1:]]
        self.assertEqual(keys, ["seen", "tags~", "act", "layer", "camera", "transition", "overlay", "made~", "material~", "remake", "flag"])
        self.assertIn("made~: 未定", line0)
        self.assertIn("tags~: 通勤,咖啡", line0)

    def test_card_front_matter(self):
        cards = build_deck(_asset(), _chunks())
        files = render_deck(_asset(), cards, readers=["tools", "human"], confidence=0.8)
        card = files["SHOTS.md"]
        self.assertIn("shots: 3", card)
        self.assertIn("readers: [tools, human]", card)
        self.assertIn("confidence: 0.8", card)
        self.assertIn('"sha256": "aaaa', card)
        self.assertIn("timeline.md", card)
        self.assertIn("shots/000.md", card)
        self.assertIn("~tokens", card)
        # 每份文件头都写 token 预算
        for name, content in files.items():
            self.assertTrue(content.startswith("<!-- ~") or content.startswith("---"), name)

    def test_shot_detail_has_text_and_placeholder(self):
        cards = build_deck(_asset(), _chunks())
        files = render_deck(_asset(), cards)
        s0 = files["shots/000.md"]
        self.assertIn("冷萃咖啡入手", s0)
        self.assertIn("time: [0.0, 5.0]", s0)
        s2 = files["shots/002.md"]
        self.assertIn("无文本", s2)
        self.assertIn("flag: 待确认", s2)

    def test_write_deck(self):
        cards = build_deck(_asset(), _chunks())
        files = render_deck(_asset(), cards)
        with tempfile.TemporaryDirectory() as d:
            paths = write_deck(d, files)
            self.assertEqual(len(paths), 5)  # SHOTS + timeline + 3 shots
            with open(paths[0], encoding="utf-8") as f:
                self.assertIn("镜头卡", f.read())


if __name__ == "__main__":
    unittest.main()
