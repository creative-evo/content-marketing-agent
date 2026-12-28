"""AI 故事短片（/ai/studio）与脚本规划（/ai/briefs/plan）路由（契约 §12）。app.py 只调用 register()。"""

from __future__ import annotations

from typing import Callable

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse

from . import schemas
from . import studio_schemas as ss
from .studio import plan_service, studio_service

_ERR = {
    400: {"model": schemas.ErrorBody, "description": "E5001 请求体校验失败（时长档位、模型、预算超限等）"},
    401: {"model": schemas.ErrorBody, "description": "E5008 令牌缺失或错误"},
    404: {"model": schemas.ErrorBody, "description": "E5002 品牌 / 素材 / 任务不存在"},
    500: {"model": schemas.ErrorBody, "description": "E5007 内部错误（可重试）"},
}
_SUBMIT_ERR = {
    **_ERR,
    409: {"model": schemas.ErrorBody, "description": "E5003 request_id 已用于另一份不同的请求"},
    503: {"model": schemas.ErrorBody,
          "description": "E5006：retryable=false 表示服务端未配置方舟密钥（重试无用）；retryable=true 表示执行队列暂不可用"},
}


def register(app: FastAPI, svc: Callable, deps: list) -> None:
    @app.post("/ai/studio", status_code=202, response_model=ss.StudioOut, dependencies=deps,
              responses={**_SUBMIT_ERR, 422: {"model": schemas.ErrorBody,
                                              "description": "E5004 包装图 / 参考视频对象不存在"}},
              summary="提交 AI 故事短片任务（素材 + 选题 → 15/30/60 秒竖屏成片 + 出片凭证 + 质检）")
    def submit_studio(body: ss.StudioRequest) -> ss.StudioOut:
        return studio_service(svc()).submit(body)

    @app.get("/ai/studio/{job_id}", response_model=ss.StudioOut, dependencies=deps, responses=_ERR,
             summary="查询短片任务：阶段、进度、预算、门禁原因、产物与出片凭证")
    def get_studio(job_id: str) -> ss.StudioOut:
        return studio_service(svc()).get(job_id)

    @app.post("/ai/studio/{job_id}/resume", status_code=202, response_model=ss.StudioOut, dependencies=deps,
              responses={**_SUBMIT_ERR, 409: {"model": schemas.ErrorBody,
                                              "description": "E5003 任务不是 needs_human / failed"}},
              summary="人工确认后继续（门禁 / 预算不足 / 失败重试）；已花的钱不会重复花")
    def resume_studio(job_id: str, body: ss.StudioResume) -> ss.StudioOut:
        return studio_service(svc()).resume(job_id, body)

    def _download(job_id: str, which: str, media_type: str, filename: str):
        s = svc()
        key = studio_service(s).output_object(job_id, which)
        url_for = getattr(s.fetcher, "url_for", None)
        if url_for:  # OSS：307 到短时效签名 URL
            return RedirectResponse(url_for(key), status_code=307)
        return FileResponse(s.fetcher.fetch(key), media_type=media_type, filename=filename)

    @app.get("/ai/studio/{job_id}/video", dependencies=deps,
             responses={**_ERR, 200: {"content": {"video/mp4": {}}, "description": "成片（本地存储直接返回文件）"},
                        307: {"description": "OSS 存储：重定向到短时效签名 URL"},
                        409: {"model": schemas.ErrorBody, "description": "E5003 任务未完成"}},
             summary="下载成片 mp4")
    def download_studio_video(job_id: str):
        return _download(job_id, "video", "video/mp4", f"{job_id}.mp4")

    @app.get("/ai/studio/{job_id}/keyframes", dependencies=deps,
             responses={**_ERR, 200: {"content": {"image/jpeg": {}}, "description": "关键帧拼图"},
                        307: {"description": "OSS 存储：重定向到短时效签名 URL"}},
             summary="下载关键帧拼图（keyframes 门禁时给人确认）")
    def download_studio_keyframes(job_id: str):
        return _download(job_id, "keyframes", "image/jpeg", f"{job_id}-keyframes.jpg")

    @app.get("/ai/studio/{job_id}/subtitles", dependencies=deps,
             responses={**_ERR, 200: {"content": {"application/x-subrip": {}}, "description": "SRT 字幕"},
                        307: {"description": "OSS 存储：重定向到短时效签名 URL"}},
             summary="下载字幕 srt")
    def download_studio_subtitles(job_id: str):
        return _download(job_id, "subtitles", "application/x-subrip", f"{job_id}.srt")

    @app.post("/ai/briefs/plan", status_code=202, response_model=ss.PlanOut, dependencies=deps,
              responses=_SUBMIT_ERR,
              summary="提交脚本规划：brief → 多视角调研 → 大纲 → N 条不同角度候选 → rubric 初评 → 审批卡")
    def submit_plan(body: ss.PlanRequest) -> ss.PlanOut:
        return plan_service(svc()).submit(body)

    @app.get("/ai/briefs/plan/{plan_id}", response_model=ss.PlanOut, dependencies=deps, responses=_ERR,
             summary="查询脚本规划：审批卡与候选脚本")
    def get_plan(plan_id: str) -> ss.PlanOut:
        return plan_service(svc()).get(plan_id)
