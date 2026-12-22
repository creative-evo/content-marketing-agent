"""火山方舟（Volcengine Ark）适配器：文本 / 看图看视频听音频、生图、生视频、生音频。只用标准库。

2026-12-21 用真实账号逐项实测过的平台行为（证据见 docs/studio.md §5），都编码在这里，调用方不用再踩：

| 现象 | 处理 |
|---|---|
| 模型没在控制台开通 → ``ModelNotOpen``（HTTP 404），刚开通的几分钟内时有时无 | ``ArkError.code="ModelNotOpen"`` + 处理提示；``probe()`` 免费探测 |
| 带首帧（图生视频）时传 ``ratio`` → InvalidParameter | 有首帧就不传 ratio，比例跟随首帧 |
| 首帧里有清晰的写实人脸 → ``InputImageSensitiveContentDetected.PrivacyInformation`` | 归为 ``FaceRejected``，调用方改用手部 / 背影构图重出首帧 |
| Seedance 2.6 文生视频不支持 480p；时长 4–20 秒 | 提交前本地校验，不浪费一次往返 |
| 文本模型默认开思考，max_tokens 小时只有推理没有正文 | 默认 ``thinking: disabled`` |
| 音频模型走同步 ``/contents/generations``，不是视频的异步 tasks 接口 | ``generate_audio()`` |

免费探测：对目标接口发一个**必然被参数校验拒绝**的请求（空 content / 空 prompt）。报 ModelNotOpen = 没开通；
报参数错误 = 已开通。不会生成内容，不计费。
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import time
import urllib.request
from typing import Any, Callable

from ._http import RemoteError, request_json

BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"

# 默认模型路由（2026-12-21 账号内已开通的最新版本）；可用环境变量覆盖
DEFAULT_MODELS = {
    "text": "doubao-seed-2-2-turbo-261215",    # 中文写作 + 看图 / 看视频 / 听音频（评审员）
    "image": "doubao-seedream-5-5-261028",     # 关键帧
    "video": "doubao-seedance-2-6-261215",     # 图生视频
    "audio": "doubao-seed-audio-1-5-261128",   # 旁白 / 配乐
}
VIDEO_DURATIONS = range(4, 21)
VIDEO_RESOLUTIONS = ("720p", "1080p")
VIDEO_RATIOS = ("9:16", "16:9", "1:1", "3:4", "4:3", "21:9")


class ArkError(RuntimeError):
    """code 取值：ModelNotOpen / FaceRejected / InvalidParameter / Unauthorized / TaskFailed / Timeout / 平台原始码。"""

    def __init__(self, code: str, message: str, retryable: bool = False, hint: str = "") -> None:
        super().__init__(f"{code}: {message}" + (f"（{hint}）" if hint else ""))
        self.code, self.message, self.retryable, self.hint = code, message, retryable, hint


def _classify(exc: RemoteError, model: str = "") -> ArkError:
    code = exc.code or ""
    if code == "ModelNotOpen":
        return ArkError("ModelNotOpen", exc.message, False, f"在方舟控制台「开通管理」开通 {model}；刚开通可等 1–2 分钟再试")
    if "PrivacyInformation" in code:
        return ArkError("FaceRejected", exc.message, False, "首帧含写实人脸被拒；改用手部 / 背影 / 侧后方构图重出首帧")
    if code.startswith("InvalidParameter") or code == "MissingParameter":
        return ArkError("InvalidParameter", exc.message, False)
    if code.startswith("SetLimitExceeded") or "Quota" in code:  # 账户消费上限：硬停，不能当限流重试
        return ArkError("SpendLimit", exc.message, False, "方舟账户触达消费上限，需在控制台调整")
    if "LimitExceeded" in code or "RateLimit" in code or exc.status == 429:
        # 被限流的请求没有建任务、不计费：可以安全重试（与超时不同）
        return ArkError("RateLimited", exc.message, True, "账号并发 / 频率超限，退避后重试")
    if exc.status == 401:
        return ArkError("Unauthorized", exc.message, False, "检查 ARK_API_KEY")
    return ArkError(code or f"HTTP{exc.status}", exc.message, exc.retryable)


def data_uri(path: str) -> str:
    mt = mimetypes.guess_type(path)[0] or "application/octet-stream"
    with open(path, "rb") as fh:
        return f"data:{mt};base64," + base64.b64encode(fh.read()).decode()


def load_api_key(env: dict[str, str] | None = None) -> str:
    env = dict(os.environ if env is None else env)
    key = env.get("ARK_API_KEY", "").strip()
    if not key and env.get("ARK_API_KEY_FILE"):
        with open(env["ARK_API_KEY_FILE"], encoding="utf-8") as fh:
            key = "".join(fh.read().split())
    if not key:
        raise ArkError("Unauthorized", "未配置 ARK_API_KEY / ARK_API_KEY_FILE")
    return key


def parse_json_reply(text: str) -> Any:
    """模型回复里取 JSON：容忍 ```json 围栏和前后说明文字。"""
    t = text.strip()
    if "```" in t:
        parts = t.split("```")
        for p in parts[1::2]:
            p = p[4:] if p.lower().startswith("json") else p
            try:
                return json.loads(p)
            except ValueError:
                continue
    for open_c, close_c in (("{", "}"), ("[", "]")):
        a, b = t.find(open_c), t.rfind(close_c)
        if a != -1 and b > a:
            try:
                return json.loads(t[a:b + 1])
            except ValueError:
                pass
    raise ValueError("回复里没有可解析的 JSON：" + t[:200])


class ArkClient:
    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 models: dict[str, str] | None = None, http: Callable[..., dict] = request_json,
                 download: Callable[[str, str], None] | None = None, sleep: Callable[[float], None] = time.sleep,
                 env: dict[str, str] | None = None) -> None:
        env = dict(os.environ if env is None else env)
        self.api_key = api_key or load_api_key(env)
        self.base_url = (base_url or env.get("ARK_BASE_URL") or BASE_URL).rstrip("/")
        self.models = {**DEFAULT_MODELS,
                       **{k: env[f"ARK_MODEL_{k.upper()}"] for k in DEFAULT_MODELS if env.get(f"ARK_MODEL_{k.upper()}")},
                       **(models or {})}
        self._http, self._sleep = http, sleep
        self._download = download or (lambda url, out: urllib.request.urlretrieve(url, out))  # noqa: S310

    # ------------------------------------------------------------------ 底层
    def _call(self, method: str, path: str, body: dict | None = None, model: str = "", timeout: float = 120.0,
              max_attempts: int = 3) -> dict:
        try:
            return self._http(method, self.base_url + path, body, {"Authorization": f"Bearer {self.api_key}"},
                              timeout=timeout, max_attempts=max_attempts)
        except RemoteError as exc:
            raise _classify(exc, model) from None

    # ------------------------------------------------------------------ 探测
    def probe(self, kinds: tuple[str, ...] = ("text", "image", "video", "audio")) -> dict[str, str]:
        """免费检查各模型是否已开通：open / not_open / unauthorized / unknown:<code>。"""
        bad = {"text": ("/chat/completions", {"messages": []}), "image": ("/images/generations", {"prompt": ""}),
               "video": ("/contents/generations/tasks", {"content": []}),
               "audio": ("/contents/generations", {"content": []})}
        out = {}
        for k in kinds:
            path, body = bad[k]
            model = self.models[k]
            try:
                self._call("POST", path, {"model": model, **body}, model, timeout=30, max_attempts=1)
                out[model] = "open"
            except ArkError as e:
                out[model] = {"ModelNotOpen": "not_open", "Unauthorized": "unauthorized",
                              "InvalidParameter": "open"}.get(e.code, f"unknown:{e.code}")
        return out

    # ------------------------------------------------------------------ 文本 / 多模态理解
    def chat(self, parts: list[dict] | str, system: str = "", max_tokens: int = 4000, temperature: float = 0.7,
             json_mode: bool = False) -> str:
        content = [{"type": "text", "text": parts}] if isinstance(parts, str) else parts
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": content}]
        body = {"model": self.models["text"], "messages": msgs, "max_tokens": max_tokens,
                "temperature": temperature, "thinking": {"type": "disabled"}}
        d = self._call("POST", "/chat/completions", body, self.models["text"], timeout=300)
        try:
            return d["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise ArkError("BadResponse", json.dumps(d, ensure_ascii=False)[:300]) from None

    def chat_json(self, parts: list[dict] | str, system: str = "", max_tokens: int = 4000,
                  temperature: float = 0.4) -> Any:
        return parse_json_reply(self.chat(parts, system, max_tokens, temperature))

    @staticmethod
    def image_part(path: str) -> dict:
        return {"type": "image_url", "image_url": {"url": data_uri(path)}}

    @staticmethod
    def video_part(path: str) -> dict:
        return {"type": "video_url", "video_url": {"url": data_uri(path)}}

    @staticmethod
    def audio_part(path: str) -> dict:
        fmt = os.path.splitext(path)[1].lstrip(".").lower() or "mp3"
        with open(path, "rb") as fh:
            return {"type": "input_audio", "input_audio": {"data": base64.b64encode(fh.read()).decode(), "format": fmt}}

    # ------------------------------------------------------------------ 生图
    def generate_image(self, prompt: str, out_path: str, refs: list[str] | None = None,
                       size: str = "1440x2560") -> dict:
        body: dict[str, Any] = {"model": self.models["image"], "prompt": prompt, "size": size,
                                "response_format": "url", "watermark": False}
        if refs:
            uris = [data_uri(p) for p in refs]
            body["image"] = uris[0] if len(uris) == 1 else uris
        d = self._call("POST", "/images/generations", body, self.models["image"], timeout=300, max_attempts=1)
        try:
            url = d["data"][0]["url"]
        except (KeyError, IndexError, TypeError):
            raise ArkError("BadResponse", json.dumps(d, ensure_ascii=False)[:300]) from None
        self._download(url, out_path)
        return {"model": self.models["image"], "usage": d.get("usage")}

    # ------------------------------------------------------------------ 生视频（异步任务）
    def submit_video(self, prompt: str, first_frame: str | None = None, duration: int = 5,
                     resolution: str = "1080p", ratio: str = "9:16", last_frame: str | None = None) -> str:
        if int(duration) not in VIDEO_DURATIONS:
            raise ArkError("InvalidParameter", f"duration 须为 4–20 秒整数，收到 {duration}")
        if resolution not in VIDEO_RESOLUTIONS:
            raise ArkError("InvalidParameter", f"resolution 须为 {VIDEO_RESOLUTIONS}，收到 {resolution}")
        content: list[dict] = [{"type": "text", "text": prompt}]
        if first_frame:
            content.append({"type": "image_url", "image_url": {"url": data_uri(first_frame)}, "role": "first_frame"})
        if last_frame:
            content.append({"type": "image_url", "image_url": {"url": data_uri(last_frame)}, "role": "last_frame"})
        body: dict[str, Any] = {"model": self.models["video"], "content": content, "duration": int(duration),
                                "resolution": resolution, "watermark": False}
        if not first_frame:  # 有首帧时比例跟随首帧，传了反而报错
            if ratio not in VIDEO_RATIOS:
                raise ArkError("InvalidParameter", f"ratio 不支持：{ratio}")
            body["ratio"] = ratio
        # 付费且非幂等：超时后服务端可能已建任务，自动重试会重复扣费。只发一次，重试由台账层决定
        d = self._call("POST", "/contents/generations/tasks", body, self.models["video"], timeout=120, max_attempts=1)
        if not d.get("id"):
            raise ArkError("BadResponse", json.dumps(d, ensure_ascii=False)[:300])
        return d["id"]

    def get_video_task(self, task_id: str) -> dict:
        return self._call("GET", f"/contents/generations/tasks/{task_id}", None, self.models["video"], timeout=60)

    def list_video_tasks(self, page_size: int = 50) -> list[dict]:
        d = self._call("GET", f"/contents/generations/tasks?page_size={int(page_size)}", None, timeout=60)
        return list(d.get("items") or [])

    def wait_video(self, task_id: str, out_path: str, poll_sec: float = 10.0, timeout_sec: float = 900.0) -> dict:
        waited = 0.0
        while waited <= timeout_sec:
            d = self.get_video_task(task_id)
            st = d.get("status")
            if st == "succeeded":
                self._download(d["content"]["video_url"], out_path)
                return d
            if st in ("failed", "cancelled", "expired"):
                err = d.get("error") or {}
                raise ArkError("TaskFailed", f"{task_id} {st}: {err.get('code', '')} {err.get('message', '')}"[:300],
                               retryable=st != "cancelled")
            self._sleep(poll_sec)
            waited += poll_sec
        raise ArkError("Timeout", f"{task_id} 超过 {timeout_sec:.0f}s 未完成", retryable=True)

    # ------------------------------------------------------------------ 生音频（同步）
    def generate_audio(self, instruction: str, out_path: str) -> dict:
        body = {"model": self.models["audio"], "content": [{"type": "text", "text": instruction}]}
        d = self._call("POST", "/contents/generations", body, self.models["audio"], timeout=300, max_attempts=1)
        try:
            url = d["content"]["audios"][0]["url"]
        except (KeyError, IndexError, TypeError):
            raise ArkError("BadResponse", json.dumps(d, ensure_ascii=False)[:300]) from None
        self._download(url, out_path)
        return {"model": self.models["audio"], "usage": d.get("usage")}
