"""/ai/studio 与 /ai/briefs/plan 接口测试（2026-12-28）。

方舟用 tests/test_studio.py 的 FakeArk（真实 HTTP 假服务），ArkClient 走真实 urllib——不注入假函数，
I2 的教训：注入假函数会绕过 HTTP 层漏掉缺陷。渲染是真 ffmpeg（小分辨率）。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest

try:
    from fastapi.testclient import TestClient

    from brandvault_api.app import create_app
    from brandvault_api.service import BrandvaultService, Settings
    from brandvault_api.studio import PlanService, StudioService
    from brandvault_api.tasks import InlineExecutor, ThreadPoolTaskExecutor
    HAVE_API = True
except ImportError:  # pragma: no cover
    HAVE_API = False

try:
    from tests.test_studio import HAVE_DEPS, FakeArk, good_script
except ImportError:  # discover -s tests 时 tests 目录本身在 sys.path 上
    from test_studio import HAVE_DEPS, FakeArk, good_script  # type: ignore

if HAVE_DEPS:
    from PIL import Image, ImageDraw
    from brandvault_studio import compose

V26, V26F = "doubao-seedance-2-6-261215", "doubao-seedance-2-6-flash-261215"


def script30() -> dict:
    """30 秒档合法脚本：2 个 ai 镜头共 10 秒，6 个镜头，总 31.5 秒。"""
    d = good_script(with_real=False)
    for s in d["shots"]:
        if s["id"] in ("s05", "s06"):
            s["type"] = "still"
            s.pop("motion_prompt", None)
    return d


if HAVE_DEPS:
    class PlanFakeArk(FakeArk):
        """在 FakeArk 上加脚本策划回复（plan.py 的 system 提示含「脚本策划」）。"""

        def chat_reply(self, body: dict) -> str:
            sys_ = next((m["content"] for m in body["messages"] if m["role"] == "system"), "")
            if "脚本策划" in sys_:
                return json.dumps({"candidates": [
                    {"id": "c1", "title": "冷萃咖啡", "text": "早上九点地铁上，一杯冷萃救了我。拾光咖啡，评论区领取试饮券",
                     "shots": [], "angle": "场景冲突"}]}, ensure_ascii=False)
            return super().chat_reply(body)


@unittest.skipUnless(HAVE_API and HAVE_DEPS, "需要 requirements-api.txt、ffmpeg、Pillow、numpy 与中文字体")
class StudioApiTest(unittest.TestCase):
    token = "t0k"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="studio-api-")
        self.fake = PlanFakeArk(self.tmp)
        self.objects = os.path.join(self.tmp, "objects")
        os.makedirs(self.objects)
        self.settings = Settings(db_path=os.path.join(self.tmp, "bv.db"), object_root=self.objects,
                                 api_token=self.token)
        self.svc = BrandvaultService(self.settings, executor_factory=InlineExecutor)
        self.env = {"ARK_API_KEY": "k", "ARK_BASE_URL": self.fake.url + "/api/v3",
                    "BRANDVAULT_STUDIO_ROOT": os.path.join(self.tmp, "studio")}
        self.attach(self.env)
        self.client = TestClient(create_app(self.svc))
        self.h = {"Authorization": f"Bearer {self.token}"}
        self._wh = (compose.W, compose.H)
        compose.W, compose.H = 216, 384   # 小分辨率：真 ffmpeg 但几秒跑完
        r = self.client.post("/ai/brands", json={"brand_id": "b1", "name": "怪兽出动"}, headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        pack = os.path.join(self.objects, "uploads", "pack.jpg")
        os.makedirs(os.path.dirname(pack))
        im = Image.new("RGB", (300, 400), (245, 245, 245))
        ImageDraw.Draw(im).rectangle((60, 60, 240, 340), fill=(240, 190, 30))
        im.save(pack)
        self.fake.transcript = "晚上九点半终于下班了好在还有它小火慢煮十几分钟这一天值了怪兽出动低脂咖喱酱"

    def attach(self, env: dict) -> None:
        for name in ("_studio", "_plans"):
            old = getattr(self.svc, name, None)
            if old is not None:
                old.shutdown()
        self.svc._studio = StudioService(self.svc, env=env, executor_factory=lambda r: ThreadPoolTaskExecutor(r, 1))
        self.svc._plans = PlanService(self.svc, env=env, executor_factory=lambda r: ThreadPoolTaskExecutor(r, 1))

    def tearDown(self):
        compose.W, compose.H = self._wh
        self.svc.shutdown()
        self.fake.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def body(self, **kw) -> dict:
        b = {"brand_id": "b1", "topic": "加班夜的咖喱", "product_doc_text": "低脂咖喱酱，每包50克，约32千卡",
             "packshot_object_key": "uploads/pack.jpg", "duration_sec": 30, "max_video_tokens": 300_000}
        b.update(kw)
        return b

    def wait(self, path: str, timeout: float = 240) -> dict:
        end = time.time() + timeout
        while time.time() < end:
            r = self.client.get(path, headers=self.h)
            self.assertEqual(r.status_code, 200, r.text)
            d = r.json()
            if d["status"] in ("done", "failed", "needs_human"):
                return d
            time.sleep(0.3)
        self.fail(f"{path} 未在 {timeout}s 内结束")

    def video_models(self) -> list[str]:
        return [b["model"] for m, p, b in self.fake.requests if m == "POST" and p.endswith("/contents/generations/tasks")]

    def test_packshot_url_whitelist_and_download(self):
        """2026-12-28：SparkRise 不能往本服务对象存储传文件，包装图走预签名 URL（白名单、提交时校验）。"""
        import http.server, threading, functools
        srv_dir = os.path.join(self.objects, "uploads")
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=srv_dir)
        handler.log_message = lambda *a, **k: None
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        host = f"127.0.0.1:{httpd.server_address[1]}"
        url = f"http://{host}/pack.jpg?X-Amz-Signature=x"
        # 两个都给 / 都不给 → 400；未开白名单 → 400（提交时就拒，不排队）
        r = self.client.post("/ai/studio", json=self.body(packshot_url=url), headers=self.h)
        self.assertEqual(r.status_code, 400, r.text)
        r = self.client.post("/ai/studio", json=self.body(packshot_object_key=None), headers=self.h)
        self.assertEqual(r.status_code, 400, r.text)
        r = self.client.post("/ai/studio", json=self.body(packshot_object_key=None, packshot_url=url), headers=self.h)
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("BRANDVAULT_URL_SOURCE_HOSTS", r.json()["message"])
        self.attach({**self.env, "BRANDVAULT_URL_SOURCE_HOSTS": host})
        self.fake.script_replies = [script30()]
        r = self.client.post("/ai/studio", json=self.body(packshot_object_key=None, packshot_url=url,
                                                          stop_after="keyframes"), headers=self.h)
        self.assertEqual(r.status_code, 202, r.text)
        d = self.wait(f"/ai/studio/{r.json()['job_id']}")
        self.assertEqual((d["status"], d["stage"]), ("needs_human", "keyframes"), d)
        pulled = os.path.join(self.env["BRANDVAULT_STUDIO_ROOT"], d["job_id"], "inputs", "packshot.jpg")
        self.assertTrue(os.path.exists(pulled), os.listdir(os.path.dirname(pulled)))

    # ------------------------------------------------------------------ studio
    def test_submit_poll_done_and_download(self):
        self.fake.script_replies = [script30()]
        r = self.client.post("/ai/studio", json=self.body(request_id="r1"), headers=self.h)
        self.assertEqual(r.status_code, 202, r.text)
        self.assertIn(r.json()["status"], ("queued", "running"))
        d = self.wait(f"/ai/studio/{r.json()['job_id']}")
        self.assertEqual(d["status"], "done", d)
        self.assertEqual((d["progress"], d["stage"], d["duration_sec"]), (100, "done", 30))
        self.assertEqual((d["video_model"], d["video_model_id"]), ("seedance-2.6", V26))
        self.assertEqual(set(self.video_models()), {V26})
        self.assertGreater(d["spent_video_tokens"], 0)
        self.assertIsNotNone(d["qa"])
        out = d["output"]
        for k in ("video_object_key", "subtitles_object_key", "manifest_object_key", "keyframes_object_key"):
            self.assertTrue(os.path.exists(os.path.join(self.objects, out[k])), k)
        self.assertNotIn(self.tmp, json.dumps(d["manifest"], ensure_ascii=False))  # 凭证不泄露服务端本地路径
        self.assertEqual(d["manifest"]["output"]["video"], out["video_object_key"])
        v = self.client.get(f"/ai/studio/{d['job_id']}/video", headers=self.h)
        self.assertEqual(v.status_code, 200)
        self.assertEqual(v.content[4:8], b"ftyp")
        self.assertEqual(self.client.get(f"/ai/studio/{d['job_id']}/video").status_code, 401)  # 鉴权

    def test_dedupe_conflict_and_validation(self):
        self.fake.script_replies = [script30()]
        b = self.body(request_id="same", stop_after="script")
        r1 = self.client.post("/ai/studio", json=b, headers=self.h)
        self.assertEqual(r1.status_code, 202, r1.text)
        d = self.wait(f"/ai/studio/{r1.json()['job_id']}")
        self.assertEqual((d["status"], d["stage"]), ("needs_human", "script"), d)
        self.assertIn("resume", d["needs_human"])
        r2 = self.client.post("/ai/studio", json=b, headers=self.h)
        self.assertEqual((r2.status_code, r2.json()["job_id"]), (202, r1.json()["job_id"]))
        r3 = self.client.post("/ai/studio", json={**b, "topic": "别的选题"}, headers=self.h)
        self.assertEqual((r3.status_code, r3.json()["error_code"]), (409, "E5003"))
        # 校验失败走全局约定：400 E5001（与 /ai/edits 一致）
        for bad in ({"duration_sec": 20}, {"video_model": "seedance-9"}, {"max_video_tokens": 2_000_001},
                    {"ref_object_keys": ["a", "b", "c", "d"]}):
            r = self.client.post("/ai/studio", json=self.body(**bad), headers=self.h)
            self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"), bad)
        r = self.client.post("/ai/studio", json=self.body(packshot_object_key="uploads/missing.jpg"), headers=self.h)
        self.assertEqual((r.status_code, r.json()["error_code"]), (422, "E5004"))
        r = self.client.post("/ai/studio", json=self.body(brand_id="nope"), headers=self.h)
        self.assertEqual((r.status_code, r.json()["error_code"]), (404, "E5002"))
        self.assertEqual(self.video_models(), [])  # 全程没花视频的钱

    def test_no_ark_key_is_503_at_submit(self):
        self.attach({"BRANDVAULT_STUDIO_ROOT": os.path.join(self.tmp, "studio")})
        r = self.client.post("/ai/studio", json=self.body(), headers=self.h)
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual((r.json()["error_code"], r.json()["retryable"]), ("E5006", False))
        r = self.client.post("/ai/briefs/plan", json={"brand_id": "b1", "brief": "推冷萃"}, headers=self.h)
        self.assertEqual((r.status_code, r.json()["error_code"], r.json()["retryable"]), (503, "E5006", False))

    def test_resume_with_higher_budget_keeps_script_and_gate(self):
        """审查 B1 回归：停在关键帧后调高预算继续，不得重写脚本 / 重出关键帧。"""
        self.fake.script_replies = [script30()]
        r = self.client.post("/ai/studio", json=self.body(stop_after="keyframes", max_video_tokens=250_000), headers=self.h)
        jid = r.json()["job_id"]
        self.assertEqual(self.wait(f"/ai/studio/{jid}")["stage"], "keyframes")
        chats = len([1 for m, p, b in self.fake.requests if p.endswith("/chat/completions")])
        images = len([1 for m, p, b in self.fake.requests if p.endswith("/images/generations")])
        r = self.client.post(f"/ai/studio/{jid}/resume", json={"stop_after": "keyframes", "max_video_tokens": 600_000},
                             headers=self.h)
        self.assertEqual(r.status_code, 202, r.text)
        d = self.wait(f"/ai/studio/{jid}")
        self.assertEqual((d["status"], d["stage"]), ("needs_human", "keyframes"), d)
        work = os.path.join(self.env["BRANDVAULT_STUDIO_ROOT"], jid)
        self.assertEqual([f for f in os.listdir(work) if f.startswith("script.json.") and f.endswith(".bak")], [])
        self.assertEqual(len([1 for m, p, b in self.fake.requests if p.endswith("/images/generations")]), images)
        self.assertEqual(self.video_models(), [])
        # 文本调用只允许是评审类（不重写脚本）：脚本请求带 SCRIPT 系统提示
        from brandvault_studio.planner import SCRIPT_SYSTEM
        script_calls = [b for m, p, b in self.fake.requests if p.endswith("/chat/completions")
                        and SCRIPT_SYSTEM[:20] in json.dumps(b, ensure_ascii=False)]
        self.assertEqual(len(script_calls), 1, chats)

    def test_global_daily_budget_and_queue_cap(self):
        """审查 B2：日预算按申报累计，超出 429 E5011（不可重试）；排队上限 429 E5012。"""
        self.svc._studio.daily_video_tokens = 500_000
        self.fake.script_replies = [script30()] * 3
        r = self.client.post("/ai/studio", json=self.body(request_id="q1", stop_after="facts", max_video_tokens=300_000),
                             headers=self.h)
        self.assertEqual(r.status_code, 202, r.text)
        self.wait(f"/ai/studio/{r.json()['job_id']}")
        r = self.client.post("/ai/studio", json=self.body(request_id="q2", max_video_tokens=300_000), headers=self.h)
        self.assertEqual((r.status_code, r.json()["error_code"], r.json()["retryable"]), (429, "E5011", False))
        # 同 request_id 重提不占新额度
        r = self.client.post("/ai/studio", json=self.body(request_id="q1", stop_after="facts", max_video_tokens=300_000),
                             headers=self.h)
        self.assertEqual(r.status_code, 202, r.text)
        # resume 调高预算也受日上限约束
        r = self.client.post(f"/ai/studio/{r.json()['job_id']}/resume", json={"max_video_tokens": 600_000}, headers=self.h)
        self.assertEqual((r.status_code, r.json()["error_code"]), (429, "E5011"))
        self.svc._studio.daily_video_tokens = 10_000_000
        self.svc._studio.max_active = 0
        r = self.client.post("/ai/studio", json=self.body(request_id="q3", max_video_tokens=100_000), headers=self.h)
        self.assertEqual((r.status_code, r.json()["error_code"], r.json()["retryable"]), (429, "E5012", True))
        self.assertEqual(self.video_models(), [])

    def test_keyframe_gate_resume_with_flash(self):
        """门禁停在关键帧（不花视频钱）→ 人工确认后 resume → 出片；flash 别名映射到 flash 模型 ID。"""
        self.fake.script_replies = [script30()]
        r = self.client.post("/ai/studio", json=self.body(video_model="seedance-2.6-flash", stop_after="keyframes"),
                             headers=self.h)
        self.assertEqual(r.status_code, 202, r.text)
        jid = r.json()["job_id"]
        d = self.wait(f"/ai/studio/{jid}")
        self.assertEqual((d["status"], d["stage"], d["progress"]), ("needs_human", "keyframes", 50), d)
        self.assertGreater(d["estimated_video_tokens"], 0)
        self.assertEqual(self.video_models(), [])
        k = self.client.get(f"/ai/studio/{jid}/keyframes", headers=self.h)
        self.assertEqual((k.status_code, k.content[:2]), (200, b"\xff\xd8"))
        self.assertEqual(self.client.get(f"/ai/studio/{jid}/video", headers=self.h).status_code, 409)
        images_before = sum(1 for m, p, _ in self.fake.requests if p.endswith("/images/generations"))
        r = self.client.post(f"/ai/studio/{jid}/resume", json={}, headers=self.h)
        self.assertEqual(r.status_code, 202, r.text)
        d = self.wait(f"/ai/studio/{jid}")
        self.assertEqual(d["status"], "done", d)
        self.assertEqual(d["video_model_id"], V26F)
        self.assertEqual(set(self.video_models()), {V26F})
        # 关键帧不重复花钱（台账命中）
        self.assertEqual(images_before, sum(1 for m, p, _ in self.fake.requests if p.endswith("/images/generations")))
        r = self.client.post(f"/ai/studio/{jid}/resume", json={}, headers=self.h)  # done 不能再 resume
        self.assertEqual((r.status_code, r.json()["error_code"]), (409, "E5003"))

    def test_budget_too_small_needs_human_without_spending(self):
        self.fake.script_replies = [script30()] * 4
        r = self.client.post("/ai/studio", json=self.body(max_video_tokens=50_000), headers=self.h)
        d = self.wait(f"/ai/studio/{r.json()['job_id']}")
        self.assertEqual(d["status"], "needs_human", d)
        self.assertEqual(self.video_models(), [])

    # ------------------------------------------------------------------ plan
    def test_plan_submit_poll_done(self):
        body = {"brand_id": "b1", "brief": "推冷萃咖啡", "n": 1, "platform": "xiaohongshu", "duration_sec": 15,
                "request_id": "p1"}
        r = self.client.post("/ai/briefs/plan", json=body, headers=self.h)
        self.assertEqual(r.status_code, 202, r.text)
        d = self.wait(f"/ai/briefs/plan/{r.json()['plan_id']}")
        self.assertEqual(d["status"], "done", d)
        self.assertEqual(d["card"]["recommended"], "c1")
        self.assertEqual(d["card"]["brand"], "怪兽出动")
        self.assertEqual(d["candidates"][0]["verdict"], "pass")
        self.assertIn("冷萃", d["candidates"][0]["text"])
        self.assertTrue(any(p.endswith("/chat/completions") for _, p, _ in self.fake.requests))  # 走了真实 HTTP
        r2 = self.client.post("/ai/briefs/plan", json=body, headers=self.h)
        self.assertEqual(r2.json()["plan_id"], d["plan_id"])
        r3 = self.client.post("/ai/briefs/plan", json={"brand_id": "b1", "brief": "x", "asset_uids": ["ast_nope"]},
                              headers=self.h)
        self.assertEqual((r3.status_code, r3.json()["error_code"]), (404, "E5002"))
        r4 = self.client.post("/ai/briefs/plan", json={"brand_id": "b1", "brief": "x", "n": 9}, headers=self.h)
        self.assertEqual(r4.status_code, 400)


if __name__ == "__main__":
    unittest.main()
