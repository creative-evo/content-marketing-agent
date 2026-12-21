"""批量变体出片（/ai/edit-batches）测试。真实 ffmpeg 渲染；缺依赖时跳过。

python -m unittest tests.test_batches -v
"""

from __future__ import annotations

import itertools
import unittest
from unittest import mock

from tests.test_edits import HAVE_API, HAVE_FFMPEG, LIC, EditTestBase, _fixture

if HAVE_API:
    from brandvault_api.render import RenderError


def _factor_key(v: dict) -> tuple:
    f = v["factors"]
    return tuple((s["clip_key"], s["caption_index"]) for s in f["slots"]) + (f["audio_option"],)


@unittest.skipUnless(HAVE_API and HAVE_FFMPEG, "需要 requirements-api.txt 与 ffmpeg")
class TestBatches(EditTestBase):
    def setUp(self):
        super().setUp()
        self.v1 = self.ingest("b1/coffee-shop.mp4", _fixture("v.mp4"))
        self.v2 = self.ingest("b1/coffee-bar.mp4", _fixture("v2.mp4"))
        self.img = self.ingest("b1/latte-art.png", _fixture("i.png"))
        self.voice = self.ingest("b1/voice.m4a", _fixture("a.m4a"))

    def batch(self, body: dict):
        return self.client.post("/ai/edit-batches", json={"brand_id": "b1", "resolution": "320x568", "fps": 15,
                                                           **body})

    def test_variants_are_distinct_rendered_and_attributable(self):
        r = self.batch({
            "request_id": "camp-1",
            "variant_count": 6,
            "slots": [
                {"name": "hook", "query": "coffee", "max_candidates": 3, "duration_sec": 1.0,
                 "captions": ["清晨第一杯", "你的咖啡时间到了"]},
                {"name": "product", "duration_sec": 1.0, "captions": ["拉花现做"],
                 "candidates": [{"asset_uid": self.img["asset_uid"]},
                                {"asset_uid": self.v2["asset_uid"], "start_ts": 0.5, "end_ts": 2.0}]},
            ],
            "audio_options": [[], [{"asset_uid": self.voice["asset_uid"], "role": "voiceover"}]],
        })
        self.assertEqual(r.status_code, 202, r.text)
        b = r.json()
        self.assertEqual((b["requested"], b["generated"]), (6, 6))
        self.assertIsNone(b["shortfall_reason"])
        self.assertEqual(b["status_counts"], {"done": 6})
        self.assertEqual(b["pool_sizes"]["hook"], 3)
        vs = b["variants"]
        self.assertEqual(len({_factor_key(v) for v in vs}), 6)  # 因子组合两两不同
        self.assertEqual(len({v["output"]["sha256"] for v in vs}), 6)  # 产物也两两不同
        self.assertGreaterEqual(b["diversity"]["min_pairwise_distance"], 1)
        # 重合度按实际画面算：用各变体真实时间线复算，必须一致
        sets = []
        for v in vs:
            tl = self.client.get(f"/ai/edits/{v['edit_id']}").json()["timeline"]
            sets.append({(t["asset_uid"], t["kind"], t["source_start"] if t["kind"] == "video" else 0,
                          t["source_end"] if t["kind"] == "video" else 0) for t in tl})
        expect = max(len(a & b) / len(a | b) for a, b in itertools.combinations(sets, 2))
        self.assertAlmostEqual(b["diversity"]["max_shot_overlap"], expect, places=3)
        self.assertEqual(vs[0]["request_id"], "camp-1#v000")
        # 第一条是「基准」：每个槽位都用排名第一的候选与第一句文案
        self.assertTrue(all(s["candidate_rank"] == 0 and s["caption_index"] == 0 for s in vs[0]["factors"]["slots"]))
        # 变体就是普通剪辑任务：时间线里的画面与因子一致，凭证照常生成
        e = self.client.get(f"/ai/edits/{vs[1]['edit_id']}").json()
        self.assertEqual(e["timeline"][0]["caption"],
                         ["清晨第一杯", "你的咖啡时间到了"][vs[1]["factors"]["slots"][0]["caption_index"]])
        self.assertIsNotNone(e["manifest"])
        g = self.client.get(f"/ai/edit-batches/{b['batch_id']}").json()
        self.assertEqual(g["status_counts"], {"done": 6})

    def test_no_shot_reused_within_a_variant(self):
        r = self.batch({"variant_count": 10, "slots": [
            {"name": "a", "query": "coffee", "max_candidates": 3, "duration_sec": 0.5},
            {"name": "b", "query": "coffee", "max_candidates": 3, "duration_sec": 0.5}]})
        self.assertEqual(r.status_code, 202, r.text)
        b = r.json()
        for v in b["variants"]:
            keys = [s["clip_key"] for s in v["factors"]["slots"]]
            self.assertEqual(len(keys), len(set(keys)), v)
        # 3 个候选放两个槽位、不重复：最多 3×2 = 6 种
        self.assertEqual(b["generated"], 6)
        self.assertIn("只能组合出 6 条", b["shortfall_reason"])

    def test_shortfall_instead_of_duplicates(self):
        r = self.batch({"variant_count": 5, "slots": [
            {"candidates": [{"asset_uid": self.img["asset_uid"]}], "captions": ["甲", "乙"], "duration_sec": 0.5}]})
        b = r.json()
        self.assertEqual((b["requested"], b["generated"]), (5, 2))
        self.assertTrue(b["shortfall_reason"])

    def test_unusable_candidates_reported_not_used(self):
        bad = self.ingest("b1/nolic.mp4", _fixture("mute.mp4"), license=None)
        r = self.batch({"variant_count": 3, "slots": [{"duration_sec": 0.5, "candidates": [
            {"asset_uid": bad["asset_uid"]}, {"asset_uid": self.img["asset_uid"]}]}]})
        self.assertEqual(r.status_code, 202, r.text)
        b = r.json()
        self.assertEqual(b["generated"], 1)
        self.assertEqual(b["rejected_candidates"][0]["clip_key"], f"{bad['asset_uid']}@-")
        self.assertIn("LICENSE_MISSING", b["rejected_candidates"][0]["reason"])
        r = self.batch({"slots": [{"candidates": [{"asset_uid": bad["asset_uid"]}]}]})
        self.assertEqual((r.status_code, r.json()["error_code"]), (422, "E5010"))
        self.assertIn("LICENSE_MISSING", r.json()["message"])

    def test_banned_words_blocked_in_batch_and_single_edit(self):
        r = self.batch({"slots": [{"candidates": [{"asset_uid": self.img["asset_uid"]}],
                                   "captions": ["好喝", "全城最好喝"]}]})
        self.assertEqual((r.status_code, r.json()["error_code"]), (422, "E5010"))
        self.assertIn("最", r.json()["message"])
        r = self.submit({"clips": [{"asset_uid": self.img["asset_uid"], "caption": "全城最好喝"}]})
        self.assertEqual((r.status_code, r.json()["error_code"]), (422, "E5010"))

    def test_bad_audio_option_rejects_whole_batch(self):
        r = self.batch({"slots": [{"candidates": [{"asset_uid": self.img["asset_uid"]}]}],
                        "audio_options": [[{"source_url": "http://evil.example/a.mp3"}]]})
        self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))
        self.assertIn("音轨方案 1", r.json()["message"])

    def test_idempotent_and_failed_variants_retried(self):
        body = {"request_id": "camp-2", "variant_count": 3, "slots": [
            {"query": "coffee", "max_candidates": 3, "duration_sec": 0.5}]}
        calls = {"n": 0}
        real = self.edits.renderer.render

        def flaky(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RenderError("RenderTimeout", "超时", retryable=True)
            return real(*a, **kw)

        with mock.patch.object(self.edits.renderer, "render", side_effect=flaky):
            first = self.batch(body).json()
            self.assertEqual(first["status_counts"], {"done": 2, "failed": 1})
            again = self.batch(body).json()
        self.assertEqual(again["batch_id"], first["batch_id"])
        self.assertTrue(again["deduplicated"])
        self.assertEqual(again["status_counts"], {"done": 3})
        self.assertEqual(calls["n"], 4)  # 只重跑了失败的那 1 条
        self.assertEqual([_factor_key(v) for v in again["variants"]], [_factor_key(v) for v in first["variants"]])
        body["variant_count"] = 2
        r = self.batch(body)
        self.assertEqual((r.status_code, r.json()["error_code"]), (409, "E5003"))

    def test_same_footage_written_differently_is_one_candidate(self):
        """审查阻断项：判重看实际画面，不看调用方写法。"""
        img, vid = self.img["asset_uid"], self.v1["asset_uid"]
        shot = self.shots(vid)[0]
        r = self.batch({"variant_count": 5, "slots": [{"duration_sec": 1.0, "candidates": [
            {"asset_uid": img}, {"asset_uid": img, "start_ts": 0, "end_ts": 1},          # 图片忽略区间
            {"asset_uid": vid, "start_ts": 0, "end_ts": 2}, {"asset_uid": vid, "start_ts": 0, "end_ts": 3},  # 截短后相同
        ]}]})
        b = r.json()
        self.assertEqual(b["pool_sizes"], {"slot_0": 2})
        self.assertEqual(b["generated"], 2)
        self.assertEqual(len(b["rejected_candidates"]), 2)
        self.assertTrue(all(x["reason"].startswith("与候选") for x in b["rejected_candidates"]))
        # chunk_id 与 asset_uid+区间指向同一段：同一条变体里不能同时出现
        r = self.batch({"variant_count": 5, "slots": [
            {"name": "a", "duration_sec": 1.0, "candidates": [{"chunk_id": shot["chunk_id"]}]},
            {"name": "b", "duration_sec": 1.0, "candidates": [
                {"asset_uid": vid, "start_ts": shot["start_ts"], "end_ts": shot["end_ts"]},
                {"asset_uid": img}]}]})
        b = r.json()
        self.assertEqual(b["generated"], 1)
        self.assertEqual(b["variants"][0]["factors"]["slots"][1]["clip_key"], f"{img}@-")

    def test_audio_option_limits_and_duplicates(self):
        uid, voice = self.img["asset_uid"], {"asset_uid": self.voice["asset_uid"]}
        r = self.batch({"slots": [{"candidates": [{"asset_uid": uid}]}], "audio_options": [[voice] * 4]})
        self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))  # 之前是 500
        r = self.batch({"slots": [{"candidates": [{"asset_uid": uid}]}], "audio_options": [[voice], [voice]]})
        self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))

    def test_total_duration_checked_at_batch_level(self):
        uid = self.img["asset_uid"]
        slots = [{"name": f"s{i}", "duration_sec": 60, "candidates": [{"asset_uid": uid}]} for i in range(4)]
        r = self.batch({"slots": slots})
        self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))
        self.assertIn("超过成片上限", r.json()["message"])

    def test_candidate_rank_is_original_position(self):
        bad = self.ingest("b1/nolic.mp4", _fixture("mute.mp4"), license=None)
        r = self.batch({"variant_count": 1, "slots": [{"duration_sec": 0.5, "candidates": [
            {"asset_uid": bad["asset_uid"]}, {"asset_uid": self.img["asset_uid"]}]}]})
        self.assertEqual(r.json()["variants"][0]["factors"]["slots"][0]["candidate_rank"], 1)

    def test_partial_submit_crash_reports_truthfully_and_resumes(self):
        body = {"request_id": "camp-3", "variant_count": 3,
                "slots": [{"query": "coffee", "max_candidates": 3, "duration_sec": 0.5}]}
        real = self.edits.submit
        calls = {"n": 0}

        def boom(req):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("db gone")
            return real(req)

        with mock.patch.object(self.edits, "submit", side_effect=boom):
            b = self.batch(body).json()
        self.assertEqual(b["status_counts"], {"done": 2, "failed": 1})
        failed = [v for v in b["variants"] if v["status"] == "failed"][0]
        self.assertEqual(failed["error_code"], "E5007")
        self.assertIn("RuntimeError", failed["error_message"])  # 失败原因不再被吞
        self.assertEqual(self.batch(body).json()["status_counts"], {"done": 3})

    def test_validation(self):
        uid = self.img["asset_uid"]
        for slots in ([{"query": "x", "candidates": [{"asset_uid": uid}]}],
                      [{"candidates": [{"chunk_id": "c", "asset_uid": uid}]}],
                      [{"candidates": [{"asset_uid": uid}], "captions": ["a", "a"]}],
                      [{"name": "s", "candidates": [{"asset_uid": uid}]}, {"name": "s", "query": "x"}],
                      []):
            r = self.batch({"slots": slots})
            self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"), slots)
        r = self.batch({"slots": [{"candidates": [{"asset_uid": uid}]}], "variant_count": 101})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.client.get("/ai/edit-batches/bat_nope").status_code, 404)


class TestChooseCombos(unittest.TestCase):
    def test_greedy_spreads_and_respects_constraints(self):  # noqa: C901
        if not HAVE_API:
            self.skipTest("需要 requirements-api.txt")
        from brandvault_api.batches import choose_combos, distance

        pools = [["a", "b", "c"], ["d", "e"], ["f", "g", "h", "i"]]
        combos = choose_combos(pools, [2, 1, 3], 2, 10, seed=1)
        self.assertEqual(len(set(combos)), 10)
        self.assertEqual(combos[0], (0,) * 7)
        self.assertGreaterEqual(min(distance(a, b, 3) for a, b in itertools.combinations(combos, 2)), 4)
        self.assertEqual(combos, choose_combos(pools, [2, 1, 3], 2, 10, seed=1))  # 可复现
        # 大空间走采样分支，同样不重复、可复现
        big = [[f"s{i}_{j}" for j in range(8)] for i in range(6)]
        c1 = choose_combos(big, [3] * 6, 3, 40, seed=7)
        self.assertEqual(len(set(c1)), 40)
        self.assertEqual(c1, choose_combos(big, [3] * 6, 3, 40, seed=7))
        for c in c1:
            keys = [big[i][c[i]] for i in range(6)]
            self.assertEqual(len(keys), len(set(keys)))
        # 审查应修项：多个槽位共用同一批画面时，大空间分支以前出 0 条
        shared = [[f"k{j}" for j in range(8)] for _ in range(8)]
        c2 = choose_combos(shared, [1] * 8, 0, 20, seed=3)
        self.assertEqual(len(set(c2)), 20)
        for c in c2:
            self.assertEqual(len(set(c[:8])), 8)
        # 时长上限：只保留总时长不超限的组合
        c3 = choose_combos([["a", "b"], ["c", "d"]], [1, 1], 0, 10, seed=1,
                           durations=[[100, 10], [100, 10]], max_total=180)
        self.assertEqual(sorted(c[:2] for c in c3), [(0, 1), (1, 0), (1, 1)])

    def test_large_request_is_fast_enough(self):
        if not HAVE_API:
            self.skipTest("需要 requirements-api.txt")
        import time

        from brandvault_api.batches import choose_combos

        pools = [[f"s{i}_{j}" for j in range(20)] for i in range(20)]
        t = time.monotonic()
        c = choose_combos(pools, [10] * 20, 10, 100, seed=1)
        self.assertEqual(len(set(c)), 100)
        self.assertLess(time.monotonic() - t, 3.0)  # 审查实测旧实现 8s，现约 1s


if __name__ == "__main__":
    unittest.main()
