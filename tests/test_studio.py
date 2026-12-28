"""brandvault_studio + 火山方舟适配器 + 渲染器响度 / 避让。

方舟用本地假服务（真实 HTTP，走 urllib），不替换调用函数——I2 的教训：注入假函数会绕过 HTTP 层漏掉缺陷。
需要 ffmpeg、Pillow、numpy；缺任何一个整组跳过。
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import numpy  # noqa: F401
    from PIL import Image, ImageDraw
    HAVE_DEPS = shutil.which("ffmpeg") is not None
except ImportError:  # pragma: no cover
    HAVE_DEPS = False

if HAVE_DEPS:
    from brandvault_adapters.ark import ArkClient, ArkError, parse_json_reply
    from brandvault_api.render import AudioTrack, Renderer, Segment, find_font
    from brandvault_studio import compose, pipeline, qa
    from brandvault_studio.ledger import Ledger, job_key
    from brandvault_studio.producer import Producer
    from brandvault_studio.spec import ProductFacts, Script, validate_script
    from brandvault_studio import planner

    HAVE_DEPS = find_font() is not None


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _ff(*a):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *a], check=True, timeout=120)


FACTS = {"product_name": "低脂咖喱酱", "brand": "怪兽出动", "allowed_claims": ["50g 独立包装", "每包约 32 千卡", "0防腐剂"],
         "forbidden_terms": ["低钠", "减脂"], "facts": ["每包50克"], "audiences": ["上班族"], "cta": "搜索「怪兽出动」",
         "disclaimer": "32千卡为每包酱料能量"}
SUFFIX = "，画面中不要出现任何文字、logo和品牌标识"


def good_script(with_real: bool = True) -> dict:
    shots = [
        {"id": "s01", "type": "ai", "duration": 4, "voiceover": "", "keyframe_prompt": "溏心蛋咖喱饭特写" + SUFFIX,
         "motion_prompt": "切开溏心蛋"},
        {"id": "s02", "type": "ai", "duration": 6, "voiceover": "晚上九点半，终于下班了。", "use_character": True,
         "keyframe_prompt": "雨夜街道背影" + SUFFIX, "motion_prompt": "走远"},
        {"id": "s03", "type": "packshot", "duration": 4.5, "claims": ["50g 独立包装", "每包约 32 千卡"],
         "voiceover": "好在，还有它。"},
    ]
    if with_real:
        shots.append({"id": "s04", "type": "real", "source": "ref1", "start": 1.0, "end": 3.5, "voiceover": "", "duration": 2.5})
    shots += [
        {"id": "s05", "type": "ai", "duration": 6, "ref_shot": "s01", "voiceover": "小火慢煮十几分钟。",
         "keyframe_prompt": "同一口锅咖喱炖煮" + SUFFIX, "motion_prompt": "冒泡"},
        {"id": "s06", "type": "ai", "duration": 6, "voiceover": "这一天，值了。",
         "keyframe_prompt": "木勺舀起咖喱饭" + SUFFIX, "motion_prompt": "舀起"},
        {"id": "s07", "type": "endcard", "duration": 5, "headline": "下班再晚也好好吃饭", "voiceover": "怪兽出动低脂咖喱酱。"},
    ]
    return {"title": "九点半的咖喱", "subtitle": "副标题", "logline": "x", "character": "短发女生，白色针织衫",
            "voice_prompt": "温柔女声", "bgm_prompt": "温暖钢琴", "shots": shots}


class FakeArk:
    """最小可用的方舟假服务：记录请求，按路径与内容返回固定结果。"""

    def __init__(self, tmp: str) -> None:
        self.tmp, self.requests = tmp, []
        self.script_replies: list[dict] = []
        self.reject_face_once: set[str] = set()   # motion_prompt 含这些词的首次提交返回人脸拒绝
        self.fail_tasks_5xx = 0
        self.tasks: dict[str, dict] = {}
        self.transcript = ""
        self.review_issues: list[dict] = []
        self.keyframe_review_ok = True
        self.confirm = True             # 高清帧复核是否确认问题
        self.align_frame = -1           # 实拍对齐：模型指出的帧序号
        self.pending_polls = 0          # GET 任务时先返回几次 running
        self.created: dict[str, float] = {}
        img = Image.new("RGB", (144, 256), (200, 150, 60))
        ImageDraw.Draw(img).ellipse((30, 60, 110, 200), fill=(240, 220, 160))
        img.save(os.path.join(tmp, "img.jpg"))
        _ff("-f", "lavfi", "-i", "testsrc2=s=144x256:r=24:d=8", "-f", "lavfi", "-i", "sine=frequency=300:d=8",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", os.path.join(tmp, "clip.mp4"))
        _ff("-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-f", "lavfi", "-i", "sine=frequency=500:d=1.2",
            "-filter_complex", "[0:a]atrim=0:0.6[s];[s][1:a][0:a]concat=n=3:v=0:a=1,atrim=0:2.4[a]", "-map", "[a]",
            os.path.join(tmp, "vo.wav"))
        _ff("-f", "lavfi", "-i", "sine=frequency=220:d=40", os.path.join(tmp, "bgm.wav"))
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401
                pass

            def _send(self, code: int, obj) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                if self.path.startswith("/files/"):
                    with open(os.path.join(fake.tmp, self.path.split("/")[-1]), "rb") as fh:
                        raw = fh.read()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                fake.requests.append(("GET", self.path, None))
                if self.path.startswith("/api/v3/contents/generations/tasks?"):
                    return self._send(200, {"items": [{"id": k, "created_at": v, "status": "running"}
                                                      for k, v in fake.created.items()]})
                m = re.match(r"/api/v3/contents/generations/tasks/(.+)", self.path)
                if m and fake.pending_polls > 0:
                    fake.pending_polls -= 1
                    return self._send(200, {"id": m.group(1), "status": "running"})
                if m:
                    self._send(200, {"id": m.group(1), "status": "succeeded",
                                     "content": {"video_url": fake.url + "/files/clip.mp4"},
                                     "usage": {"completion_tokens": 1000}})
                    return
                self._send(404, {"error": {"code": "NotFound", "message": self.path}})

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                fake.requests.append(("POST", self.path, body))
                model = body.get("model", "")
                if "not-open" in model:
                    return self._send(404, {"error": {"code": "ModelNotOpen", "message": "not activated"}})
                p = self.path
                if p.endswith("/chat/completions"):
                    if not body.get("messages"):
                        return self._send(400, {"error": {"code": "InvalidParameter", "message": "messages"}})
                    return self._send(200, {"choices": [{"message": {"content": fake.chat_reply(body)}}]})
                if p.endswith("/images/generations"):
                    if not body.get("prompt"):
                        return self._send(400, {"error": {"code": "MissingParameter", "message": "prompt"}})
                    return self._send(200, {"data": [{"url": fake.url + "/files/img.jpg"}], "usage": {"generated_images": 1}})
                if p.endswith("/contents/generations/tasks"):
                    if not body.get("content"):
                        return self._send(400, {"error": {"code": "InvalidParameter", "message": "content"}})
                    if fake.fail_tasks_5xx:
                        fake.fail_tasks_5xx -= 1
                        return self._send(500, {"error": {"code": "InternalError", "message": "boom"}})
                    if "ratio" in body and any(c.get("role") == "first_frame" for c in body["content"]):
                        return self._send(400, {"error": {"code": "InvalidParameter.TaskTypeConstraint", "message": "ratio"}})
                    text = body["content"][0]["text"]
                    for w in list(fake.reject_face_once):
                        if w in text:
                            fake.reject_face_once.discard(w)
                            return self._send(400, {"error": {"code": "InputImageSensitiveContentDetected.PrivacyInformation",
                                                              "message": "may contain real person"}})
                    tid = f"cgt-{len(fake.tasks) + 1}"
                    fake.tasks[tid] = body
                    fake.created[tid] = __import__("time").time()
                    return self._send(200, {"id": tid})
                if p.endswith("/contents/generations"):
                    if not body.get("content"):
                        return self._send(400, {"error": {"code": "InvalidParameter", "message": "content is required"}})
                    name = "bgm.wav" if "配乐" in body["content"][0]["text"] else "vo.wav"
                    return self._send(200, {"content": {"audios": [{"url": fake.url + "/files/" + name}]},
                                            "usage": {"duration_ms": 2400}})
                self._send(404, {"error": {"code": "NotFound", "message": p}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def chat_reply(self, body: dict) -> str:
        msgs = body["messages"]
        sys_ = next((m["content"] for m in msgs if m["role"] == "system"), "")
        user = msgs[-1]["content"]
        parts = user if isinstance(user, list) else [{"type": "text", "text": user}]
        kinds = {p["type"] for p in parts}
        text = "".join(p.get("text", "") for p in parts)
        if "合规专员" in sys_:
            return json.dumps(FACTS, ensure_ascii=False)
        if "剪辑师" in sys_:
            return json.dumps({"summary": "达人做咖喱", "hook": "成品特写", "watermark": False, "burned_subtitles": True,
                               "subtitle_texts": ["低钠配方"], "segments": [
                                   {"start": 1.0, "end": 3.5, "desc": "撕包挤酱", "shows_package": True, "has_face": False,
                                    "subtitle": "一包一顿"},
                                   {"start": 4.0, "end": 6.0, "desc": "字幕违规", "has_face": False, "subtitle": "低钠配方"}]},
                              ensure_ascii=False)
        if "导演" in sys_:
            return "```json\n" + json.dumps(self.script_replies.pop(0), ensure_ascii=False) + "\n```"
        if "image_url" in kinds and "要找的画面" in text:
            return json.dumps({"frame": self.align_frame})
        if "image_url" in kinds and "核实" in text:
            return json.dumps({"confirmed": self.confirm, "evidence": "x"}, ensure_ascii=False)
        if "image_url" in kinds:
            return json.dumps({"ok": self.keyframe_review_ok, "issues": [] if self.keyframe_review_ok else ["酱汁太稀"]},
                              ensure_ascii=False)
        if "video_url" in kinds:
            return json.dumps({"score": 8, "issues": self.review_issues}, ensure_ascii=False)
        if "input_audio" in kinds:
            return self.transcript
        return "{}"

    def count(self, suffix: str, method: str = "POST") -> int:
        return sum(1 for m, p, _ in self.requests if m == method and p.endswith(suffix))

    def close(self) -> None:
        self.server.shutdown()


@unittest.skipUnless(HAVE_DEPS, "需要 ffmpeg、Pillow、numpy 与中文字体")
class StudioTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="studio-")
        self.fake = FakeArk(self.tmp)
        self.client = ArkClient(api_key="k", base_url=self.fake.url + "/api/v3", sleep=lambda s: None)
        self._wh = (compose.W, compose.H)
        compose.W, compose.H = 216, 384   # 小分辨率：真 ffmpeg 渲染但几秒跑完

    def tearDown(self):
        compose.W, compose.H = self._wh
        self.fake.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ 适配器
    def test_probe_is_free_and_classifies(self):
        c = ArkClient(api_key="k", base_url=self.fake.url + "/api/v3",
                      models={"image": "seedream-not-open"}, sleep=lambda s: None)
        res = c.probe()
        self.assertEqual(res["seedream-not-open"], "not_open")
        self.assertEqual(res[c.models["video"]], "open")
        self.assertEqual(len(self.fake.tasks), 0)  # 探测没有建出任何生成任务

    def test_first_frame_omits_ratio_and_local_validation(self):
        img = os.path.join(self.tmp, "img.jpg")
        tid = self.client.submit_video("p", first_frame=img, duration=6)
        self.assertNotIn("ratio", self.fake.tasks[tid])
        tid2 = self.client.submit_video("p", duration=6, ratio="9:16")
        self.assertEqual(self.fake.tasks[tid2]["ratio"], "9:16")
        for kw in ({"duration": 3}, {"duration": 21}, {"resolution": "480p"}):
            with self.assertRaises(ArkError):
                self.client.submit_video("p", **kw)
        self.assertEqual(len(self.fake.tasks), 2)  # 非法参数在本地拦下，没有发出去

    def test_paid_submit_not_auto_retried(self):
        """付费非幂等：5xx 后不自动重提（服务端可能已建任务），只发一次。"""
        self.fake.fail_tasks_5xx = 5
        with self.assertRaises(ArkError) as cm:
            self.client.submit_video("p", duration=5)
        self.assertTrue(cm.exception.retryable)
        self.assertEqual(self.fake.count("/contents/generations/tasks"), 1)

    def test_face_rejection_is_classified(self):
        self.fake.reject_face_once.add("FACE")
        with self.assertRaises(ArkError) as cm:
            self.client.submit_video("FACE", first_frame=os.path.join(self.tmp, "img.jpg"), duration=5)
        self.assertEqual(cm.exception.code, "FaceRejected")
        self.assertIn("背影", cm.exception.hint)

    def test_parse_json_reply(self):
        self.assertEqual(parse_json_reply('好的：\n```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(parse_json_reply('结果 {"a": [1,2]} 完'), {"a": [1, 2]})
        with self.assertRaises(ValueError):
            parse_json_reply("没有 json")

    # ------------------------------------------------------------------ 脚本校验
    def test_validator_catches_each_rule(self):
        facts = ProductFacts.from_dict(FACTS)
        refs = {"ref1": {"usable_segments": [{"start": 1.0, "end": 3.5}]},
                "ref2": {"usable_segments": [{"start": 0.0, "end": 2.0}]}}
        self.assertEqual(validate_script(Script.from_dict(good_script()), facts, refs), [])
        cases = {
            "禁用词": lambda d: d["shots"][1].update(voiceover="低钠又好吃"),
            "allowed_claims": lambda d: d["shots"][2].update(claims=["全网最低卡"]),
            "最多": lambda d: d["shots"][1].update(voiceover="这是一句非常非常长的旁白，长到六秒钟根本念不完的程度，真的念不完啊"),
            "不能画包装": lambda d: d["shots"][4].update(keyframe_prompt="手拿包装袋倒酱" + SUFFIX),
            "钩子": lambda d: d["shots"].insert(0, d["shots"].pop(2)),
            "endcard": lambda d: d["shots"].pop(),
            "已审核可用片段": lambda d: d["shots"][3].update(start=5.0, end=8.0),
            "4–10": lambda d: d["shots"][0].update(duration=3),
            "不要出现任何文字": lambda d: d["shots"][0].update(keyframe_prompt="溏心蛋"),
            "ref_shot": lambda d: d["shots"][0].update(ref_shot="s05"),
            "卖点的镜头有": lambda d: [x.update(voiceover="每包约 32 千卡") for x in d["shots"][1:6] if x["type"] != "real"],
            "只放结尾卡": lambda d: d["shots"][-1].update(voiceover="32千卡为每包酱料能量"),
            "只能来自同一个参考视频": lambda d: d["shots"].insert(4, {"id": "s04b", "type": "real", "source": "ref2",
                                                                "start": 0.0, "end": 2.0, "duration": 2.0, "voiceover": ""}),
        }
        for needle, mutate in cases.items():
            d = good_script()
            mutate(d)
            errs = validate_script(Script.from_dict(d), facts, refs)
            self.assertTrue(any(needle in e for e in errs), (needle, errs))

    def test_write_script_feeds_errors_back(self):
        bad = good_script()
        bad["shots"][1]["voiceover"] = "减脂必备"
        self.fake.script_replies = [bad, good_script()]
        facts = ProductFacts.from_dict(FACTS)
        refs = {"ref1": {"usable_segments": [{"start": 1.0, "end": 3.5, "desc": "撕包"}]}}
        rounds: list = []
        script, residual = planner.write_script(self.client, "主题", facts, refs, log=rounds)
        self.assertEqual(residual, [])
        self.assertEqual(len(rounds), 2)
        second = [b for m, p, b in self.fake.requests if p.endswith("/chat/completions")][-1]
        self.assertIn("减脂", second["messages"][-1]["content"][0]["text"])  # 错误原样回喂

    def test_reference_analysis_drops_violating_segments(self):
        ref = os.path.join(self.tmp, "clip.mp4")
        r = planner.analyze_reference(self.client, ref, ProductFacts.from_dict(FACTS), self.tmp)
        self.assertEqual([s["start"] for s in r["usable_segments"]], [1.0])  # 字幕含「低钠」的片段被剔除
        self.assertEqual(r["compliance_risks"], ["低钠"])

    def test_read_docx(self):
        p = os.path.join(self.tmp, "a.docx")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("word/document.xml", "<w:document><w:body><w:p><w:r><w:t>净含量 50克</w:t></w:r></w:p>"
                                            "<w:p><w:r><w:t>0防腐剂 &amp; 0香精</w:t></w:r></w:p></w:body></w:document>")
        self.assertEqual(planner.read_document(p), "净含量 50克\n0防腐剂 & 0香精")

    # ------------------------------------------------------------------ 台账与兜底
    def _prod(self, review: bool = False) -> "Producer":
        work = os.path.join(self.tmp, "w")
        return Producer(self.client, Ledger(os.path.join(work, "l.db")), work, review_keyframes=review)

    def _video_key(self, prod, shot, kf, tag="a"):
        from brandvault_studio.producer import VIDEO_SUFFIX
        return job_key("video", model=self.client.models["video"], prompt=shot.motion_prompt + VIDEO_SUFFIX,
                       first_frame_file=kf, duration=int(shot.duration), resolution="1080p", tag=tag)

    def test_ledger_resume_does_not_resubmit(self):
        prod = self._prod()
        shot = Script.from_dict(good_script()).shots[0]
        kf = os.path.join(self.tmp, "img.jpg")
        # 模拟「提交后进程被杀」：台账里只有 submitted + remote_id
        tid = self.client.submit_video("x", first_frame=kf, duration=4)
        prod.ledger.put(self._video_key(prod, shot, kf), kind="video", label="v", status="submitted", remote_id=tid)
        before = self.fake.count("/contents/generations/tasks")
        self.assertTrue(os.path.exists(prod._video(shot, kf)))
        self.assertEqual(self.fake.count("/contents/generations/tasks"), before)  # 只轮询，没重提
        prod._video(shot, kf)
        self.assertEqual(self.fake.count("/contents/generations/tasks"), before)
        self.assertEqual(prod.ledger.usage_summary()["video_tokens"], 1000)

    def test_wait_timeout_keeps_task_and_rerun_only_polls(self):
        """审查阻断 2：等待超时不能记 failed，否则重跑会重复付费。"""
        prod = self._prod()
        shot = Script.from_dict(good_script()).shots[0]
        kf = os.path.join(self.tmp, "img.jpg")
        self.fake.pending_polls = 3
        orig = self.client.wait_video
        self.client.wait_video = lambda tid, out: orig(tid, out, poll_sec=1, timeout_sec=1)
        with self.assertRaises(ArkError) as cm:
            prod._video(shot, kf)
        self.assertEqual(cm.exception.code, "Timeout")
        j = prod.ledger.get(self._video_key(prod, shot, kf))
        self.assertEqual((j["status"], j["remote_id"]), ("submitted", "cgt-1"))
        self.client.wait_video = orig
        self.fake.pending_polls = 0
        prod._video(shot, kf)
        self.assertEqual(self.fake.count("/contents/generations/tasks"), 1)  # 全程只提交过一次

    def test_submitting_crash_claims_orphan_task(self):
        """应修 4：提交请求超时 / 进程被杀在拿到 id 之前 → 从平台任务列表认领，不重提。"""
        prod = self._prod()
        shot = Script.from_dict(good_script()).shots[0]
        kf = os.path.join(self.tmp, "img.jpg")
        import time as _t
        now = _t.time()
        tid = self.client.submit_video("x", first_frame=kf, duration=4)  # 平台上已有任务，本地没记下 id
        prod.ledger.put(self._video_key(prod, shot, kf), kind="video", label="v", status="submitting",
                        inputs={"submitted_at": now})
        prod._video(shot, kf)
        self.assertEqual(self.fake.count("/contents/generations/tasks"), 1)
        self.assertEqual(prod.events[-1], {"shot": "s01", "action": "orphan_task_claimed", "task": tid})

    def test_face_rejected_regenerates_faceless_keyframe(self):
        work = os.path.join(self.tmp, "w")
        prod = Producer(self.client, Ledger(os.path.join(work, "l.db")), work, review_keyframes=False)
        script = Script.from_dict(good_script())
        kfs = prod.keyframes(script)
        self.fake.reject_face_once.add("走远")
        clips = prod.videos(script, kfs, only={"s02"})
        self.assertTrue(os.path.exists(clips["s02"]))
        self.assertEqual(prod.events[0]["action"], "face_rejected_regenerated")
        last_img = [b for m, p, b in self.fake.requests if p.endswith("/images/generations")][-1]
        self.assertIn("不出现人脸", last_img["prompt"])

    def test_bad_keyframe_regenerated_once_with_issues(self):
        prod = self._prod(review=True)
        self.fake.keyframe_review_ok = False
        s = Script.from_dict(good_script()).shots[0]
        first = prod.keyframe(s, None, {})
        prompts = [b["prompt"] for m, p, b in self.fake.requests if p.endswith("/images/generations")]
        self.assertEqual(len(prompts), 2)  # 只重出一次，不会无限循环
        self.assertIn("酱汁太稀", prompts[1])
        # 审查阻断 3：重跑时评审结论来自台账，不重新评审；评审模型「改主意」也不会换掉已确认的关键帧
        self.fake.keyframe_review_ok = True
        reviews = sum(1 for m, p, b in self.fake.requests if p.endswith("/chat/completions"))
        self.assertEqual(prod.keyframe(s, None, {}), first)
        self.assertEqual(sum(1 for m, p, b in self.fake.requests if p.endswith("/chat/completions")), reviews)
        self.assertEqual(len([1 for m, p, b in self.fake.requests if p.endswith("/images/generations")]), 2)

    def test_keyframe_override_and_shot_id_whitelist(self):
        prod = self._prod(review=True)
        s = Script.from_dict(good_script()).shots[0]
        ov = os.path.join(self.tmp, "w", "keyframes", "s01.override.jpg")
        shutil.copyfile(os.path.join(self.tmp, "img.jpg"), ov)
        self.assertEqual(prod.keyframe(s, None, {}), ov)
        self.assertEqual(self.fake.count("/images/generations"), 0)
        d = good_script()
        d["shots"][0]["id"] = "../../tmp/pwn"
        errs = validate_script(Script.from_dict(d), ProductFacts.from_dict(FACTS), {})
        self.assertTrue(errs and "只能用字母数字" in errs[0])

    def test_single_char_forbidden_term_spares_common_words(self):
        from brandvault_studio.spec import hits_forbidden
        self.assertFalse(hits_forbidden("最后加一点水", "最"))
        self.assertTrue(hits_forbidden("全网最香的咖喱", "最"))
        self.assertTrue(hits_forbidden("最后，最香", "最"))

    def test_facts_coerce_string_lists(self):
        f = ProductFacts.from_dict({"product_name": "x", "forbidden_terms": "低钠、减脂", "allowed_claims": None})
        self.assertEqual((f.forbidden_terms, f.allowed_claims), (["低钠", "减脂"], []))

    # ------------------------------------------------------------------ 渲染器：响度与避让
    def test_renderer_loudness_target_and_ducking(self):
        v = os.path.join(self.tmp, "v.mp4")
        _ff("-f", "lavfi", "-i", "color=c=gray:s=160x284:r=24:d=6", "-f", "lavfi", "-i", "anoisesrc=a=0.02:d=6",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", v)
        bgm = os.path.join(self.tmp, "b.wav")
        _ff("-f", "lavfi", "-i", "sine=frequency=200:d=6", "-af", "volume=0.5", bgm)
        vo = os.path.join(self.tmp, "vo2.wav")
        _ff("-f", "lavfi", "-i", "sine=frequency=900:d=2", "-af", "volume=0.6", vo)

        def render(duck: bool, name: str) -> str:
            tracks = [AudioTrack(bgm, 1.0, 0.0, "bgm"), AudioTrack(vo, 1.0, 2.0, "voiceover")]
            r = Renderer().render([Segment(v, "video", 0, 6.0)], os.path.join(self.tmp, name), width=160, height=284,
                                  fps=24, audio=tracks, label_text=None, burn_captions=False,
                                  loudness_lufs=-14.0, duck_under_voiceover=duck)
            return r.video_path

        plain, ducked = render(False, "p"), render(True, "d")
        # 审查阻断 1：侧链在最后一句旁白后结束会把整条音轨截断
        a_dur = float(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                                      "stream=duration", "-of", "csv=p=0", ducked], capture_output=True, text=True).stdout)
        self.assertAlmostEqual(a_dur, 6.0, delta=0.2)
        self.assertAlmostEqual(qa.loudness(plain)["integrated_lufs"], -14.0, delta=1.5)

        def band_db(path: str, freq: int, a: float, b: float) -> float:  # 只看 BGM 那个频率的能量
            out = subprocess.run(["ffmpeg", "-nostdin", "-v", "info", "-ss", str(a), "-t", str(b - a), "-i", path,
                                  "-af", f"bandpass=f={freq}:width_type=h:w=40,volumedetect", "-f", "null", "-"],
                                 capture_output=True, text=True).stderr
            return float(re.search(r"mean_volume: (-?[\d.]+) dB", out).group(1))

        # 听感取决于人声期间 BGM 比人声低多少：避让后这个差距至少再拉开 6 dB（实测约 10 dB）
        gap_plain = band_db(plain, 200, 2.3, 3.7) - band_db(plain, 900, 2.3, 3.7)
        gap_ducked = band_db(ducked, 200, 2.3, 3.7) - band_db(ducked, 900, 2.3, 3.7)
        self.assertGreater(gap_plain - gap_ducked, 6.0, (gap_plain, gap_ducked))
        # 人声之前不受影响
        self.assertAlmostEqual(band_db(plain, 200, 0.3, 1.7), band_db(ducked, 200, 0.3, 1.7), delta=1.5)

    def test_renderer_default_behaviour_unchanged(self):
        """/ai/edits 不传新参数：音频照旧直接拷贝，不做响度处理。"""
        args = Renderer()._final_args("j.mp4", "o.mp4", 3.0, 1920, [], None, None, None, {}, self.tmp)
        self.assertIn("copy", args[args.index("-c:a") + 1])
        self.assertFalse(any("loudnorm" in a for a in args))

    # ------------------------------------------------------------------ 质检
    def test_qa_flags_loudness_and_subtitle_overlap(self):
        v = os.path.join(self.tmp, "loud.mp4")
        _ff("-f", "lavfi", "-i", "color=c=red:s=160x284:r=24:d=5", "-f", "lavfi", "-i", "sine=frequency=440:d=5",
            "-af", "volume=0.9", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", v)
        srt = os.path.join(self.tmp, "a.srt")
        with open(srt, "w", encoding="utf-8") as fh:
            fh.write("1\n00:00:00,000 --> 00:00:02,500\n一\n\n2\n00:00:02,000 --> 00:00:04,000\n二\n")
        script = Script(title="t", logline="", shots=[Script.from_dict(good_script()).shots[0]])
        script.shots[0].duration = 5
        checks = {c["name"]: c["status"] for c in qa.deterministic(v, script, srt)}
        self.assertEqual((checks["loudness"], checks["subtitle_overlap"], checks["duration"]), ("fail", "fail", "pass"))
        v2 = qa.verdict([], {"video": {"issues": [{"severity": "high", "shot": "s03"}, {"severity": "low", "shot": "s01"}]},
                             "voiceover": {"similarity": 0.5}})
        self.assertEqual((v2["passed"], v2["redo_shots"]), (False, ["s03"]))
        self.assertIn("voiceover_similarity<0.85", v2["failed_checks"])

    def test_cutout_packshot_fills_holes(self):
        src = os.path.join(self.tmp, "pack.jpg")
        im = Image.new("RGB", (300, 400), (245, 245, 245))
        d = ImageDraw.Draw(im)
        d.rectangle((60, 60, 240, 340), fill=(240, 190, 30))
        d.rectangle((120, 150, 180, 200), fill=(250, 250, 250))  # 包装上的白色文字块 = 前景里的「洞」
        im.save(src)
        out = compose.cutout_packshot(src, os.path.join(self.tmp, "p.png"))
        cut = Image.open(out)
        self.assertLess(abs(cut.width - 180), 12)
        self.assertEqual(cut.getpixel((cut.width // 2, cut.height // 2 - 50))[3], 255)  # 洞被补成不透明

    # ------------------------------------------------------------------ 端到端
    def test_pipeline_end_to_end_and_resume(self):
        doc = os.path.join(self.tmp, "doc.md")
        with open(doc, "w", encoding="utf-8") as fh:
            fh.write("低脂咖喱酱，每包50克，约32千卡")
        pack = os.path.join(self.tmp, "pack.jpg")
        im = Image.new("RGB", (300, 400), (245, 245, 245))
        ImageDraw.Draw(im).rectangle((60, 60, 240, 340), fill=(240, 190, 30))
        im.save(pack)
        ref = os.path.join(self.tmp, "clip.mp4")
        self.fake.script_replies = [good_script()]
        self.fake.transcript = "晚上九点半终于下班了好在还有它小火慢煮十几分钟这一天值了怪兽出动低脂咖喱酱"
        out = os.path.join(self.tmp, "run")
        kw = dict(topic="加班夜的咖喱", product_doc=doc, packshot=pack, refs=[ref], out_dir=out, max_workers=4)

        res = pipeline.run(self.client, stop_after="keyframes", **kw)  # 人工门禁：停在关键帧
        self.assertEqual(res["stage"], "keyframes")
        self.assertTrue(os.path.exists(res["keyframes_sheet"]))
        self.assertEqual(len(self.fake.tasks), 0)  # 还没花视频的钱

        res = pipeline.run(self.client, **kw)
        self.assertEqual(res["stage"], "done", res)
        self.assertTrue(res["qa"]["passed"], _load(os.path.join(out, "qa.json"))[-1])
        m = _load(os.path.join(out, "manifest.json"))
        self.assertEqual([x["source"]["kind"] for x in m["timeline"]],
                         ["ai", "ai", "real_packshot_composite", "real", "ai", "ai", "real_packshot_endcard"])
        self.assertEqual(m["ai_label"]["explicit"], "AI生成")
        self.assertEqual(m["usage"]["video_tokens"], 4000)
        self.assertEqual(m["inputs"]["refs"]["ref1"]["compliance_risks"], ["低钠"])
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                    res["final"]], capture_output=True, text=True).stdout)
        self.assertAlmostEqual(dur, Script.from_dict(good_script()).duration, delta=0.5)

        paid = (self.fake.count("/contents/generations/tasks"), self.fake.count("/images/generations"),
                self.fake.count("/contents/generations"))
        res = pipeline.run(self.client, **kw)  # 原样重跑：全部命中缓存 / 台账，不产生新的付费调用
        self.assertEqual(res["stage"], "done")
        self.assertNotIn("needs_human", res)
        self.assertEqual(paid, (self.fake.count("/contents/generations/tasks"), self.fake.count("/images/generations"),
                                self.fake.count("/contents/generations")))

    def test_pipeline_redoes_shot_flagged_by_review(self):
        doc = os.path.join(self.tmp, "doc.md")
        with open(doc, "w", encoding="utf-8") as fh:
            fh.write("x")
        pack = os.path.join(self.tmp, "pack.jpg")
        im = Image.new("RGB", (300, 400), (245, 245, 245))
        ImageDraw.Draw(im).rectangle((60, 60, 240, 340), fill=(240, 190, 30))
        im.save(pack)
        self.fake.script_replies = [good_script(with_real=False)]
        self.fake.transcript = "晚上九点半终于下班了好在还有它小火慢煮十几分钟这一天值了怪兽出动低脂咖喱酱"
        s = Script.from_dict(good_script(with_real=False))
        t05 = sum(x.duration for x in s.shots[:s.shots.index(next(x for x in s.shots if x.id == "s05"))])
        self.fake.review_issues = [{"start": t05 + 1, "end": t05 + 2, "severity": "high", "problem": "手指畸形"}]
        out = os.path.join(self.tmp, "run2")
        res = pipeline.run(self.client, topic="t", product_doc=doc, packshot=pack, refs=[], out_dir=out, max_workers=4)
        rounds = _load(os.path.join(out, "qa.json"))
        self.assertEqual(len(rounds), 2)
        self.assertEqual(rounds[0]["verdict"]["redo_shots"], ["s05"])
        self.assertEqual(len(self.fake.tasks), 5)  # 4 个 ai 镜头 + 只重做 s05 一次（新标签，必是新任务）
        self.assertTrue(rounds[0]["confirm"]["s05"]["confirmed"])
        # 二审阻断 1：原样重跑，已花钱重做的镜头必须保留在成片里，不能退回被点名的原镜头
        res2 = pipeline.run(self.client, topic="t", product_doc=doc, packshot=pack, refs=[], out_dir=out, max_workers=4)
        m = _load(os.path.join(out, "manifest.json"))
        s05 = next(x for x in m["timeline"] if x["shot"] == "s05")
        self.assertIn(".r.", os.path.basename(s05["source"]["clip"]))
        self.assertEqual(len(self.fake.tasks), 5)
        self.assertEqual(res2["stage"], "done")
        self.assertEqual(res["stage"], "done")
        self.assertIn("needs_human", res)  # 重做后假评审仍报 high：不能悄悄当成通过

    def test_changed_doc_invalidates_facts(self):
        """应修 7：换了产品文档，facts 必须重算（不能因为文件存在就复用）。"""
        doc = os.path.join(self.tmp, "doc.md")
        out = os.path.join(self.tmp, "run3")
        for text in ("版本一", "版本二"):
            with open(doc, "w", encoding="utf-8") as fh:
                fh.write(text)
            pipeline.run(self.client, topic="t", product_doc=doc, packshot=doc, refs=[], out_dir=out, stop_after="facts")
        facts_calls = [b for m, p, b in self.fake.requests if p.endswith("/chat/completions")]
        self.assertEqual(len(facts_calls), 2)
        pipeline.run(self.client, topic="t", product_doc=doc, packshot=doc, refs=[], out_dir=out, stop_after="facts")
        self.assertEqual(len([1 for m, p, b in self.fake.requests if p.endswith("/chat/completions")]), 2)


    def test_still_shot_and_budget_gate(self):
        """降本：still 镜头只花一张图；预算闸门在生成视频前停下，不花钱。"""
        doc = os.path.join(self.tmp, "doc.md")
        with open(doc, "w", encoding="utf-8") as fh:
            fh.write("x")
        pack = os.path.join(self.tmp, "pack.jpg")
        im = Image.new("RGB", (300, 400), (245, 245, 245))
        ImageDraw.Draw(im).rectangle((60, 60, 240, 340), fill=(240, 190, 30))
        im.save(pack)
        d = good_script(with_real=False)
        d["shots"][1].update(type="still", duration=5)
        d["shots"][1].pop("motion_prompt")
        self.fake.script_replies = [d]
        self.fake.transcript = "晚上九点半终于下班了好在还有它小火慢煮十几分钟这一天值了怪兽出动低脂咖喱酱"
        out = os.path.join(self.tmp, "run4")
        kw = dict(topic="t", product_doc=doc, packshot=pack, refs=[], out_dir=out, max_workers=4)
        self.fake.script_replies = [d] * 4
        res = pipeline.run(self.client, max_video_tokens=100_000, **kw)  # 预算只够 4 秒：脚本阶段就拦下
        self.assertTrue(any("超出本片预算" in e for e in res["script_problems"]), res)
        self.assertEqual(len(self.fake.tasks), 0)
        self.fake.script_replies = [d]
        res = pipeline.run(self.client, resolution="720p", **kw)
        self.assertEqual(res["stage"], "done", res)
        self.assertEqual(len(self.fake.tasks), 3)  # s02 是 still：不生成视频
        self.assertEqual({t["resolution"] for t in self.fake.tasks.values()}, {"720p"})
        m = _load(os.path.join(out, "manifest.json"))
        self.assertEqual(m["timeline"][1]["source"]["kind"], "ai_still")


    def test_unconfirmed_issue_is_not_redone(self):
        """2026-12-21 holdout：评审小样把几乎所有带手镜头报成畸形；高清帧复核不成立就不花钱重做。"""
        doc = os.path.join(self.tmp, "doc.md")
        with open(doc, "w", encoding="utf-8") as fh:
            fh.write("x")
        pack = os.path.join(self.tmp, "pack.jpg")
        im = Image.new("RGB", (300, 400), (245, 245, 245))
        ImageDraw.Draw(im).rectangle((60, 60, 240, 340), fill=(240, 190, 30))
        im.save(pack)
        self.fake.script_replies = [good_script(with_real=False)]
        self.fake.transcript = "晚上九点半终于下班了好在还有它小火慢煮十几分钟这一天值了怪兽出动低脂咖喱酱"
        self.fake.confirm = False
        self.fake.review_issues = [{"start": 0.5, "end": 1.5, "severity": "high", "problem": "手指畸形"},
                                   {"start": 11.0, "end": 12.0, "severity": "high", "problem": "包装文字乱码"}]
        out = os.path.join(self.tmp, "run5")
        res = pipeline.run(self.client, topic="t", product_doc=doc, packshot=pack, refs=[], out_dir=out, max_workers=4)
        self.assertEqual(len(self.fake.tasks), 4)  # 没有重做
        self.assertTrue(res["qa"]["passed"], res)
        r = _load(os.path.join(out, "qa.json"))[0]
        self.assertIn("不是生成画面", r["confirm"]["s03"]["evidence"])  # 包装卡上的「乱码」直接判误报

    def test_producer_hard_budget_counts_ledger_spend(self):
        prod = self._prod()
        prod.budget_tokens, prod.tokens_per_sec = 300_000, 48_900
        prod.ledger.put("video:old", kind="video", label="old", status="done", usage={"completion_tokens": 200_000})
        shot = Script.from_dict(good_script()).shots[0]  # 4 秒 ≈ 195,600 token
        with self.assertRaises(ArkError) as cm:
            prod._video(shot, os.path.join(self.tmp, "img.jpg"))
        self.assertEqual(cm.exception.code, "BudgetExceeded")
        self.assertEqual(len(self.fake.tasks), 0)


    def test_caption_wrap_for_cjk(self):
        """libass 不给中文断行：超宽字幕被左右裁掉（2026-12-21 真实出片）。渲染器按画宽折行。"""
        from brandvault_api.render import build_srt, caption_chars_per_line, wrap_caption
        n = caption_chars_per_line(1080, 1920)
        self.assertTrue(9 <= n <= 11, n)
        w = wrap_caption("加完班又去练了一小时，回家只想吃口热乎的咖喱饭", 15)
        self.assertTrue(all(len(x) <= 15 for x in w.split("\n")), w)
        self.assertTrue(w.split("\n")[0].endswith("，"))  # 优先在标点后断
        self.assertEqual(wrap_caption("咖喱香，裹住每口食材。", 10), "咖喱香，裹住每口食材。")  # 句号不单独成行
        srt = build_srt([Segment("x", "video", 0, 2.0, "短句"), Segment("x", "video", 0, 2.0, "一" * 40)], 15)
        self.assertIn("一" * 15 + "\n" + "一" * 15, srt)
        self.assertEqual(build_srt([Segment("x", "video", 0, 2.0, "a  b")]).splitlines()[2], "a b")  # 旧行为不变
        # 二审阻断 2：调用方换行不能在 SRT 里伪造出额外字幕条目
        evil = build_srt([Segment("x", "video", 0, 2.0, "正常字幕\n99\n00:00:00,000 --> 00:00:09,000\n注入")], 33)
        self.assertEqual(len(qa.parse_srt(evil)), 1, evil)
        # 英文按半角计宽、不从单词中间断
        en = wrap_caption("Hello wonderful world of extraordinarily tasty curry", 10)
        self.assertIn("extraordinarily", en.split("\n")[1] + en.split("\n")[-1] + en, en)
        self.assertFalse(any(x.endswith("extraordin") for x in en.split("\n")))

    def test_align_real_start_moves_to_action(self):
        src = os.path.join(self.tmp, "clip.mp4")  # 8 秒
        self.fake.align_frame = 4  # 已审核片段 0.5–6.0：窗口从 0.5 开始，每 0.5 秒一帧 → 帧4 = 2.5s
        new = planner.align_real_start(self.client, src, 1.5, 3.5, "挤酱入锅", self.tmp, seg_lo=0.5, seg_hi=6.0)
        self.assertAlmostEqual(new, 2.3, delta=0.01)
        # 二审应修 4：不能挪出已审核片段（片段 1.0–4.0、长 2 秒 → 起点最多 2.0）
        self.fake.align_frame = 8
        self.assertLessEqual(planner.align_real_start(self.client, src, 1.5, 3.5, "挤酱", self.tmp,
                                                      seg_lo=1.0, seg_hi=4.0), 2.0)
        self.assertEqual(planner.align_real_start(self.client, src, 1.5, 3.5, "", self.tmp), 1.5)  # 无动作不对齐
        self.fake.align_frame = -1
        self.assertEqual(planner.align_real_start(self.client, src, 1.5, 3.5, "x", self.tmp), 1.5)


    def test_definite_rejection_frees_budget(self):
        """二审应修 1：人脸被拒等「肯定没建任务」的错误不能留下占预算的幽灵行。"""
        prod = self._prod()
        prod.budget_tokens, prod.tokens_per_sec = 10_000_000, 49_200
        shot = Script.from_dict(good_script()).shots[0]
        kf = os.path.join(self.tmp, "img.jpg")
        self.fake.reject_face_once.add("切开")
        with self.assertRaises(ArkError):
            prod._video(shot, kf)
        self.assertEqual(prod.ledger.get(prod.video_key(shot, kf))["status"], "failed")
        self.assertEqual(prod.ledger.video_committed_tokens(), 0)

    def test_plan_cost_counts_only_new_spend(self):
        """二审应修 2：整批核算——已在台账的不重复计，新镜头按估算计。"""
        prod = self._prod()
        prod.tokens_per_sec = 1000
        script = Script.from_dict(good_script())
        kfs = {s.id: os.path.join(self.tmp, "img.jpg") for s in script.shots if s.type == "ai"}
        s01 = script.shots[0]
        prod.ledger.put(prod.video_key(s01, kfs["s01"]), kind="video", label="x", status="done",
                        usage={"completion_tokens": 3900})
        committed, need = prod.plan_cost(script, kfs)
        self.assertEqual((committed, need), (3900, (6 + 6 + 6) * 1000))

    def test_example_script_obeys_its_own_rules(self):
        """二审应修 5：给模型的范例本身不能违反字数上限（否则在教它写超）。"""
        from brandvault_studio.spec import vo_char_budget, vo_chars
        for sh in planner.EXAMPLE["shots"]:
            if sh.get("voiceover") and sh["type"] != "real":
                self.assertLessEqual(vo_chars(sh["voiceover"]), vo_char_budget(sh["duration"]), sh["id"])


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAVE_DEPS, "需要 ffmpeg、Pillow、numpy 与 CJK 字体")
class DurationProfileTest(unittest.TestCase):
    """15s / 30s / 1 分钟三个档位（2026-12-28）：总时长、镜头数、AI 个数与秒数一起收紧。"""

    def short_script(self) -> dict:
        d = good_script(with_real=False)
        d["shots"] = [
            {"id": "s01", "type": "ai", "duration": 4, "voiceover": "", "keyframe_prompt": "溏心蛋咖喱饭特写" + SUFFIX,
             "motion_prompt": "切开溏心蛋"},
            {"id": "s02", "type": "still", "duration": 3, "voiceover": "宿舍十点。", "keyframe_prompt": "宿舍书桌" + SUFFIX},
            {"id": "s03", "type": "packshot", "duration": 4, "claims": ["50g 独立包装"], "voiceover": "还好有它。"},
            {"id": "s04", "type": "endcard", "duration": 3.5, "headline": "一个人也好好吃饭", "voiceover": "怪兽出动。"},
        ]
        return d

    def test_profiles_tighten_validation(self):
        from brandvault_studio.spec import DURATION_PROFILES
        facts = ProductFacts.from_dict(FACTS)
        self.assertEqual(validate_script(Script.from_dict(self.short_script()), facts, {}, profile=DURATION_PROFILES[15]), [])
        # 34 秒、4 个 ai 镜头共 22 秒的脚本：无档位时合法，30 秒档要报 ai 个数与秒数，15 秒档还要报总时长与镜头数
        long = Script.from_dict(good_script(with_real=False))
        self.assertEqual(validate_script(long, facts, {}), [])
        e30 = validate_script(Script.from_dict(good_script(with_real=False)), facts, {}, profile=DURATION_PROFILES[30])
        self.assertTrue(any("ai 镜头最多 3 个" in e for e in e30), e30)
        self.assertTrue(any("超出本片预算允许的 15 秒" in e for e in e30), e30)
        e15 = validate_script(Script.from_dict(good_script(with_real=False)), facts, {}, profile=DURATION_PROFILES[15])
        self.assertTrue(any("不在 13–18s 内" in e for e in e15), e15)
        self.assertTrue(any("要 3–5 个镜头" in e for e in e15), e15)
        # 预算更紧时取较小值
        e = validate_script(Script.from_dict(self.short_script()), facts, {}, max_ai_sec=3, profile=DURATION_PROFILES[15])
        self.assertTrue(any("允许的 3 秒" in x for x in e), e)

    def test_prompt_rules_follow_profile(self):
        from brandvault_studio.spec import DURATION_PROFILES, duration_profile
        self.assertEqual(planner.script_system(None), planner.SCRIPT_SYSTEM)
        s15 = planner.script_system(DURATION_PROFILES[15])
        self.assertIn("总时长 13–18 秒", s15)
        self.assertIn("ai 镜头数不超过 2 个", s15)
        self.assertNotIn("45–65", s15)
        self.assertIn("15 秒短版", s15)
        self.assertNotIn("短版", planner.script_system(DURATION_PROFILES[60]))
        with self.assertRaises(ValueError):
            duration_profile(20)

    def test_bokeh_wording_is_not_a_transition(self):
        from brandvault_studio.spec import DURATION_PROFILES
        facts = ProductFacts.from_dict(FACTS)
        p15 = DURATION_PROFILES[15]
        d = self.short_script()
        d["shots"][0]["keyframe_prompt"] = "咖喱饭特写，背景虚化成暖色光斑" + SUFFIX
        self.assertEqual(validate_script(Script.from_dict(d), facts, {}, profile=p15), [])
        d["shots"][0]["keyframe_prompt"] = "蒸汽化成小怪兽" + SUFFIX
        self.assertTrue(any("化成" in e for e in validate_script(Script.from_dict(d), facts, {}, profile=p15)))
