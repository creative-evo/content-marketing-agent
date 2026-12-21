"""剪辑出片（/ai/edits）与 URL 来源入库测试。

需要 requirements-api.txt + 本机 ffmpeg / ffprobe（真实渲染，不 mock）；缺任一则跳过。
python -m unittest tests.test_edits -v
"""

from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
try:
    from fastapi.testclient import TestClient

    from brandvault_api.app import create_app
    from brandvault_api.edits import EditService
    from brandvault_api.render import RenderError, find_font
    from brandvault_api.service import Adapters, BrandvaultService, Settings
    from brandvault_api.tasks import InlineExecutor

    HAVE_API = True
except ImportError:  # pragma: no cover
    HAVE_API = False

FIXTURES: dict[str, bytes] = {}


def _fixture(name: str) -> bytes:
    """用 ffmpeg 现场生成测试素材（6 秒带声视频 / 图片 / 3 秒音频），进程内缓存。"""
    if name not in FIXTURES:
        d = tempfile.mkdtemp()
        out = os.path.join(d, name)
        if name == "mute.mp4":
            args = ["-f", "lavfi", "-i", "testsrc=size=320x240:rate=25", "-t", "3", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p"]
        elif name == "v2.mp4":
            args = ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-t", "3", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p"]
        elif name.endswith(".gif"):
            args = ["-f", "lavfi", "-i", "color=c=blue:size=200x200", "-frames:v", "1"]
        elif name.endswith(".mp4"):
            args = ["-f", "lavfi", "-i", "testsrc=size=640x360:rate=25", "-f", "lavfi", "-i",
                    "sine=frequency=440", "-t", "6", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-shortest"]
        elif name.endswith(".png"):
            args = ["-f", "lavfi", "-i", "color=c=orange:size=400x400", "-frames:v", "1"]
        else:
            args = ["-f", "lavfi", "-i", "sine=frequency=660", "-t", "3"]
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *args, out], check=True, timeout=60)
        with open(out, "rb") as fh:
            FIXTURES[name] = fh.read()
        shutil.rmtree(d, ignore_errors=True)
    return FIXTURES[name]


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


LIC = {"license_id": "lic-1", "scope": "commercial"}


class _Never:
    """只接单不执行的执行器：模拟排队中 / 进程在执行前退出。"""

    def __init__(self, _run):
        pass

    def submit(self, _id):
        pass

    def shutdown(self, wait=True):
        pass


def _mean_db(path: str, start: float, end: float) -> float:
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-ss", str(start), "-to", str(end), "-i", path, "-vn",
                           "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True, timeout=60)
    line = [x for x in proc.stderr.splitlines() if "mean_volume" in x][0]
    return float(line.split("mean_volume:")[1].split("dB")[0])


@unittest.skipUnless(HAVE_API and HAVE_FFMPEG, "需要 requirements-api.txt 与 ffmpeg")
class EditTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.objects = os.path.join(self.tmp, "objects")
        os.makedirs(self.objects)
        self.settings = Settings(db_path=os.path.join(self.tmp, "bv.db"), object_root=self.objects,
                                 auth_disabled=True)
        self.svc = BrandvaultService(self.settings, adapters=Adapters(), executor_factory=InlineExecutor)
        self.edits = self.attach_edits()
        self.client = TestClient(create_app(self.svc))
        self.make_brand()

    def attach_edits(self, **kw) -> "EditService":
        kw.setdefault("executor_factory", InlineExecutor)
        kw.setdefault("env", {})
        self.svc._edits = EditService(self.svc, **kw)
        return self.svc._edits

    def tearDown(self):
        self.svc.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_brand(self, brand_id="b1"):
        r = self.client.post("/ai/brands", json={"brand_id": brand_id, "name": "拾光咖啡", "banned_words": ["最"]})
        self.assertEqual(r.status_code, 200, r.text)

    def put(self, key: str, body: bytes) -> str:
        p = os.path.join(self.objects, key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(body)
        return sha(body)

    def ingest(self, key: str, body: bytes, brand_id="b1", license=LIC) -> dict:
        payload = {"brand_id": brand_id, "object_key": key, "sha256": self.put(key, body)}
        if license:
            payload["license"] = license
        r = self.client.post("/ai/assets/ingest", json=payload)
        self.assertEqual(r.status_code, 202, r.text)
        t = self.client.get(f"/ai/tasks/{r.json()['task_id']}").json()
        self.assertEqual(t["status"], "done", t)
        return r.json()

    def shots(self, uid: str) -> list[dict]:
        a = self.client.get(f"/ai/assets/{uid}").json()
        return [c for c in a["chunks"] if c["kind"] == "shot"]

    def submit(self, body: dict):
        return self.client.post("/ai/edits", json={"brand_id": "b1", **body})


class TestEditEndToEnd(EditTestBase):
    def test_render_mixed_timeline_with_manifest_and_labels(self):
        video = self.ingest("b1/coffee-shop.mp4", _fixture("v.mp4"))
        image = self.ingest("b1/latte-art.png", _fixture("i.png"))
        voice = self.ingest("b1/voice.m4a", _fixture("a.m4a"))
        shot = self.shots(video["asset_uid"])[0]
        r = self.submit({
            "request_id": "prod-task-1",
            "clips": [
                {"chunk_id": shot["chunk_id"], "duration_sec": 1.5, "caption": "清晨的门店"},
                {"asset_uid": image["asset_uid"], "duration_sec": 1.0},
                {"asset_uid": video["asset_uid"], "start_ts": 4.0, "end_ts": 5.5, "caption": "拉花：冒号也能显示"},
            ],
            "audio": [{"asset_uid": voice["asset_uid"], "role": "voiceover", "offset_sec": 0.5}],
            "resolution": "540x960", "fps": 25, "channel": "douyin",
        })
        self.assertEqual(r.status_code, 202, r.text)
        acc = r.json()
        self.assertEqual(acc["duration_sec"], 4.0)
        tl = acc["timeline"]
        self.assertEqual([x["matched_by"] for x in tl], ["chunk", "asset", "asset"])
        self.assertEqual([(x["out_start"], x["out_end"]) for x in tl], [(0.0, 1.5), (1.5, 2.5), (2.5, 4.0)])
        self.assertEqual(tl[0]["source_end"] - tl[0]["source_start"], 1.5)  # 只截短，不拉长
        self.assertEqual(tl[1]["kind"], "image")

        e = self.client.get(f"/ai/edits/{acc['edit_id']}").json()
        self.assertEqual(e["status"], "done", e)
        self.assertEqual(e["progress"], 100)
        out = e["output"]
        self.assertEqual((out["width"], out["height"]), (540, 960))
        self.assertAlmostEqual(out["duration_sec"], 4.0, delta=0.15)
        self.assertTrue(out["video_object_key"].startswith("renders/b1/"))

        # 出片凭证：每个输入素材的哈希与授权都在；隐式标识写进了文件元数据
        m = e["manifest"]
        self.assertEqual({s["asset_uid"] for s in m["sources"]}, {video["asset_uid"], image["asset_uid"]})
        self.assertTrue(all(s["license"]["license_id"] == "lic-1" for s in m["sources"]))
        self.assertEqual(m["audio"][0]["asset_uid"], voice["asset_uid"])
        self.assertEqual(m["output"]["sha256"], out["sha256"])
        path = os.path.join(self.objects, out["video_object_key"])
        tags = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", path],
            capture_output=True, check=True).stdout)["format"]["tags"]
        self.assertEqual(json.loads(tags["AIGC"])["ProduceID"], acc["edit_id"])

        dl = self.client.get(f"/ai/edits/{acc['edit_id']}/video")
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(sha(dl.content), out["sha256"])
        srt = self.client.get(f"/ai/edits/{acc['edit_id']}/subtitles")
        self.assertEqual(srt.status_code, 200)
        self.assertIn("00:00:02,500 --> 00:00:04,000", srt.text)
        self.assertIn("拉花：冒号也能显示", srt.text)

    def test_query_clips_pick_distinct_licensed_shots(self):
        video = self.ingest("b1/coffee-shop.mp4", _fixture("v.mp4"))
        n = len(self.shots(video["asset_uid"]))
        self.assertGreaterEqual(n, 2)
        r = self.submit({"clips": [{"query": "coffee shop", "duration_sec": 1.0},
                                   {"query": "coffee shop", "duration_sec": 1.0}], "burn_captions": False})
        self.assertEqual(r.status_code, 202, r.text)
        tl = r.json()["timeline"]
        self.assertEqual([x["matched_by"] for x in tl], ["query", "query"])
        self.assertNotEqual(tl[0]["chunk_id"], tl[1]["chunk_id"])  # 同一时间线不重复用同一镜头
        self.assertEqual(self.client.get(f"/ai/edits/{r.json()['edit_id']}").json()["status"], "done")

        # 镜头用光了 → 422，而不是重复用或静默少一段
        too_many = [{"query": "coffee shop", "duration_sec": 0.5}] * (n + 1)
        r = self.submit({"clips": too_many})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error_code"], "E5010")

    def test_download_before_done_is_409(self):
        self.attach_edits(executor_factory=_Never)
        video = self.ingest("b1/coffee-shop.mp4", _fixture("v.mp4"))
        r = self.submit({"clips": [{"asset_uid": video["asset_uid"], "end_ts": 1.0}]})
        eid = r.json()["edit_id"]
        self.assertEqual(r.json()["status"], "queued")
        d = self.client.get(f"/ai/edits/{eid}/video")
        self.assertEqual(d.status_code, 409)
        self.assertEqual(d.json()["error_code"], "E5003")
        # 进程重启：新 EditService 恢复 queued 任务并跑完
        self.attach_edits()
        self.assertEqual(self.client.get(f"/ai/edits/{eid}").json()["status"], "done")


class TestEditGuards(EditTestBase):
    def test_license_rules_block_timeline(self):
        no_lic = self.ingest("b1/a.mp4", _fixture("v.mp4"), license=None)
        r = self.submit({"clips": [{"asset_uid": no_lic["asset_uid"], "end_ts": 1.0}]})
        self.assertEqual((r.status_code, r.json()["error_code"]), (422, "E5010"))
        self.assertIn("LICENSE_MISSING", r.json()["message"])

    def test_channel_and_expiry_checked(self):
        lic = {"license_id": "lic-x", "scope": "commercial", "channels": ["xhs"]}
        a = self.ingest("b1/a.mp4", _fixture("v.mp4"), license=lic)
        clip = [{"asset_uid": a["asset_uid"], "end_ts": 1.0}]
        self.assertEqual(self.submit({"clips": clip, "channel": "douyin"}).status_code, 422)
        r = self.submit({"clips": clip})  # 授权限定了渠道、请求没说投哪 → 不能当成哪都能投
        self.assertEqual(r.status_code, 422)
        self.assertIn("LICENSE_CHANNEL_REQUIRED", r.json()["message"])
        self.assertEqual(self.submit({"clips": clip, "channel": "xhs"}).status_code, 202)
        old = self.ingest("b1/old.mp4", _fixture("v2.mp4"),
                          license={"license_id": "lic-o", "scope": "commercial", "valid_until": "2025-01-01"})
        self.assertEqual(self.submit({"clips": [{"asset_uid": old["asset_uid"], "end_ts": 1.0}]}).status_code, 422)
        # 调用方不能自己指定授权判定日（审查阻断项：传过去的 day 能让过期授权通过）
        r = self.submit({"clips": [{"asset_uid": old["asset_uid"], "end_ts": 1.0}], "day": "2024-06-01"})
        self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))

    def test_license_rechecked_at_render_time(self):
        a = self.ingest("b1/a.mp4", _fixture("v.mp4"))
        self.attach_edits(executor_factory=_Never)
        eid = self.submit({"clips": [{"asset_uid": a["asset_uid"], "end_ts": 1.0}]}).json()["edit_id"]
        from brandvault import License, Store

        with Store(self.settings.db_path) as s:  # 排队期间授权到期
            asset = s.get_asset(a["asset_uid"])
            asset.license = License(license_id="lic-1", scope="commercial", valid_until="2025-01-01")
            s.upsert_asset(asset)
        self.attach_edits()  # 重启恢复后执行
        e = self.client.get(f"/ai/edits/{eid}").json()
        self.assertEqual((e["status"], e["error_code"]), ("failed", "E5010"))
        self.assertIsNone(e["output"])

    def test_audio_object_key_and_label_switch_removed(self):
        a = self.ingest("b1/a.mp4", _fixture("v.mp4"))
        clip = [{"asset_uid": a["asset_uid"], "end_ts": 1.0}]
        # 审查阻断项：object_key 音轨可读到其他品牌对象、绕过授权
        r = self.submit({"clips": clip, "audio": [{"object_key": "b2/secret.m4a"}]})
        self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))
        r = self.submit({"clips": clip, "ai_label": {"explicit": False}})
        self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))

    def test_video_without_audio_as_track_fails_clearly(self):
        a = self.ingest("b1/a.mp4", _fixture("v.mp4"))
        mute = self.ingest("b1/mute.mp4", _fixture("mute.mp4"))
        r = self.submit({"clips": [{"asset_uid": a["asset_uid"], "end_ts": 1.0}],
                         "audio": [{"asset_uid": mute["asset_uid"]}]})
        e = self.client.get(f"/ai/edits/{r.json()['edit_id']}").json()
        self.assertEqual((e["status"], e["error_code"], e["retryable"]), ("failed", "E5010", False))

    def test_gif_and_percent_filenames_render(self):
        pct = self.ingest("b1/shot_%03d.png", _fixture("i.png"))  # 文件名不能被当成图片序列模式
        r = self.submit({"clips": [{"asset_uid": pct["asset_uid"], "duration_sec": 1, "caption": "{\\fs300}大字"}]})
        e = self.client.get(f"/ai/edits/{r.json()['edit_id']}").json()
        self.assertEqual(e["status"], "done", e)
        srt = self.client.get(f"/ai/edits/{r.json()['edit_id']}/subtitles").text
        self.assertNotIn("{", srt)  # libass 样式覆盖标签被中和
        # gif：渲染器层直接验证（ffprobe 目前把 gif 归为 other，进不了时间线；这里防将来放开后出错）
        from brandvault_api.render import Renderer, Segment

        gif = os.path.join(self.tmp, "a_%d.gif")
        with open(gif, "wb") as fh:
            fh.write(_fixture("g.gif"))
        res = Renderer().render([Segment(gif, "image", 0, 1.0)], os.path.join(self.tmp, "w"),
                                width=320, height=320, fps=25)
        self.assertAlmostEqual(res.duration_sec, 1.0, delta=0.1)

    def test_mixing_level_stable_after_short_track_ends(self):
        """审查应修项：amix 默认在短音轨结束后把其余音轨放大约 6 dB。"""
        a = self.ingest("b1/a.mp4", _fixture("v.mp4"))
        bgm = self.ingest("b1/bgm.m4a", _fixture("a.m4a"))  # 3 秒
        clips = [{"asset_uid": a["asset_uid"], "end_ts": 6.0}]
        paths = []
        for audio in ([{"asset_uid": bgm["asset_uid"], "role": "bgm", "volume": 0.5}], []):
            r = self.submit({"clips": clips, "audio": audio})
            e = self.client.get(f"/ai/edits/{r.json()['edit_id']}").json()
            self.assertEqual(e["status"], "done", e)
            paths.append(os.path.join(self.objects, e["output"]["video_object_key"]))
        # BGM 结束后（4–5.5 秒）的原声电平应与不加 BGM 时一致；旧实现会高出约 6 dB
        self.assertAlmostEqual(_mean_db(paths[0], 4.0, 5.5), _mean_db(paths[1], 4.0, 5.5), delta=1.0)

    def test_cross_brand_asset_is_404(self):
        self.make_brand("b2")
        a = self.ingest("b2/a.mp4", _fixture("v.mp4"), brand_id="b2")
        r = self.submit({"clips": [{"asset_uid": a["asset_uid"], "end_ts": 1.0}]})
        self.assertEqual((r.status_code, r.json()["error_code"]), (404, "E5002"))
        shot = self.shots(a["asset_uid"])[0]
        r = self.submit({"clips": [{"chunk_id": shot["chunk_id"]}]})
        self.assertEqual(r.status_code, 404)

    def test_validation(self):
        a = self.ingest("b1/a.mp4", _fixture("v.mp4"))
        uid = a["asset_uid"]
        bad = [
            {"clips": [{"asset_uid": uid, "query": "x"}]},
            {"clips": [{"query": "x", "start_ts": 1.0}]},
            {"clips": [{"asset_uid": uid, "start_ts": 2.0, "end_ts": 1.0}]},
            {"clips": [{"asset_uid": uid}], "resolution": "1081x1920"},
            {"clips": []},
            {"clips": [{"asset_uid": uid}], "audio": [{"role": "bgm"}]},
            {"clips": [{"asset_uid": uid}], "surprise": 1},
        ]
        for body in bad:
            r = self.submit(body)
            self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"), body)
        r = self.submit({"clips": [{"asset_uid": uid, "start_ts": 1.0, "end_ts": 9.0}]})
        self.assertEqual(r.status_code, 422)  # 超出素材时长
        img = self.ingest("b1/i.png", _fixture("i.png"))
        r = self.submit({"clips": [{"asset_uid": img["asset_uid"], "duration_sec": 60}] * 4})
        self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))  # 总时长 240s > 180s

    def test_idempotency_and_retry_after_failure(self):
        a = self.ingest("b1/a.mp4", _fixture("v.mp4"))
        body = {"request_id": "p-1", "clips": [{"asset_uid": a["asset_uid"], "end_ts": 1.0}]}
        calls = {"n": 0}
        real = self.edits.renderer.render

        def flaky(*args, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RenderError("RenderTimeout", "超时", retryable=True)
            return real(*args, **kw)

        with mock.patch.object(self.edits.renderer, "render", side_effect=flaky):
            first = self.submit(body).json()
            e = self.client.get(f"/ai/edits/{first['edit_id']}").json()
            self.assertEqual((e["status"], e["error_code"], e["retryable"]), ("failed", "E5009", True))
            again = self.submit(body).json()  # 同键重提 = 重试
        self.assertEqual(again["edit_id"], first["edit_id"])
        self.assertTrue(again["deduplicated"])
        self.assertEqual(self.client.get(f"/ai/edits/{first['edit_id']}").json()["status"], "done")
        self.assertEqual(self.submit(body).json()["edit_id"], first["edit_id"])  # 已完成不重跑
        self.assertEqual(calls["n"], 2)
        body["clips"][0]["end_ts"] = 2.0
        r = self.submit(body)
        self.assertEqual((r.status_code, r.json()["error_code"]), (409, "E5003"))

    def test_missing_font_fails_instead_of_unlabelled_output(self):
        a = self.ingest("b1/a.mp4", _fixture("v.mp4"))
        with mock.patch("brandvault_api.render.find_font", return_value=None):
            r = self.submit({"clips": [{"asset_uid": a["asset_uid"], "end_ts": 1.0}]})
        e = self.client.get(f"/ai/edits/{r.json()['edit_id']}").json()
        self.assertEqual((e["status"], e["error_code"], e["retryable"]), ("failed", "E5009", False))
        self.assertIn("RenderFontMissing", e["error_message"])

    def test_openapi_lists_edit_endpoints(self):
        paths = self.client.get("/openapi.json").json()["paths"]
        for p in ("/ai/edits", "/ai/edits/{edit_id}", "/ai/edits/{edit_id}/video", "/ai/edits/{edit_id}/subtitles"):
            self.assertIn(p, paths)


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):  # noqa: ANN002
        pass


@unittest.skipUnless(HAVE_API and HAVE_FFMPEG, "需要 requirements-api.txt 与 ffmpeg")
class TestUrlSourceIngest(EditTestBase):
    def setUp(self):
        super().setUp()
        self.www = tempfile.mkdtemp()
        handler = functools.partial(_Quiet, directory=self.www)
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.host = f"127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.www, ignore_errors=True)
        super().tearDown()

    def serve(self, name: str, body: bytes) -> str:
        with open(os.path.join(self.www, name), "wb") as fh:
            fh.write(body)
        return f"http://{self.host}/{name}?X-Amz-Signature=abc"

    def post_ingest(self, url: str, digest: str, key="sr/v.mp4"):
        return self.client.post("/ai/assets/ingest", json={
            "brand_id": "b1", "object_key": key, "sha256": digest, "source_url": url, "license": LIC})

    def test_url_source_downloaded_verified_and_stored(self):
        body = _fixture("v.mp4")
        url = self.serve("v.mp4", body)
        with mock.patch.dict(os.environ, {"BRANDVAULT_URL_SOURCE_HOSTS": self.host}):
            r = self.post_ingest(url, sha(body))
        self.assertEqual(r.status_code, 202, r.text)
        t = self.client.get(f"/ai/tasks/{r.json()['task_id']}").json()
        self.assertEqual(t["status"], "done", t)
        with open(os.path.join(self.objects, "sr/v.mp4"), "rb") as fh:
            self.assertEqual(sha(fh.read()), sha(body))  # 落进了本服务对象存储，之后剪辑可用
        e = self.submit({"clips": [{"asset_uid": r.json()["asset_uid"], "end_ts": 1.0}]})
        self.assertEqual(self.client.get(f"/ai/edits/{e.json()['edit_id']}").json()["status"], "done")

    def test_url_source_never_overwrites_existing_object(self):
        """审查应修项：同 key 不同内容会覆盖已入库素材，之后它每次剪辑都 E5004。"""
        first = self.ingest("sr/v.mp4", _fixture("v.mp4"))
        other = _fixture("v2.mp4")
        url = self.serve("v2.mp4", other)
        with mock.patch.dict(os.environ, {"BRANDVAULT_URL_SOURCE_HOSTS": self.host}):
            r = self.post_ingest(url, sha(other), key="sr/v.mp4")
            t = self.client.get(f"/ai/tasks/{r.json()['task_id']}").json()
            self.assertEqual((t["status"], t["error_code"], t["retryable"]), ("failed", "E5003", False))
            r = self.post_ingest(url, sha(other), key="renders/b1/x.mp4")
            self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))
            r = self.post_ingest("http://minio:99999/x.mp4", sha(other), key="sr/p.mp4")
            self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))  # 非法端口不是 500
        e = self.submit({"clips": [{"asset_uid": first["asset_uid"], "end_ts": 1.0}]})
        self.assertEqual(self.client.get(f"/ai/edits/{e.json()['edit_id']}").json()["status"], "done")

    def test_url_source_guards(self):
        body = _fixture("v.mp4")
        url = self.serve("v.mp4", body)
        r = self.post_ingest(url, sha(body))  # 未配置白名单 = 关闭
        self.assertEqual((r.status_code, r.json()["error_code"]), (400, "E5001"))
        with mock.patch.dict(os.environ, {"BRANDVAULT_URL_SOURCE_HOSTS": "minio:9000"}):
            self.assertEqual(self.post_ingest(url, sha(body)).status_code, 400)
        with mock.patch.dict(os.environ, {"BRANDVAULT_URL_SOURCE_HOSTS": self.host}):
            self.assertEqual(self.post_ingest(url, sha(body), key="../escape.mp4").status_code, 422)
            self.assertEqual(self.post_ingest("file:///etc/passwd", sha(body)).status_code, 400)
            # 内容与 sha256 不符：任务失败、不可重试，错的字节不落进对象存储
            r = self.post_ingest(url, sha(b"other"), key="sr/w.mp4")
            t = self.client.get(f"/ai/tasks/{r.json()['task_id']}").json()
            self.assertEqual((t["status"], t["error_code"], t["retryable"]), ("failed", "E5004", False))
            self.assertFalse(os.path.exists(os.path.join(self.objects, "sr/w.mp4")))
            # 预签名过期 / 对象不存在
            r = self.post_ingest(f"http://{self.host}/missing.mp4", sha(b"x" * 10), key="sr/m.mp4")
            t = self.client.get(f"/ai/tasks/{r.json()['task_id']}").json()
            self.assertEqual((t["status"], t["error_code"], t["retryable"]), ("failed", "E5004", False))


if __name__ == "__main__":
    unittest.main()
