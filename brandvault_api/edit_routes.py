"""剪辑出片路由（契约 §10）。单独成文件，app.py 只调用 register()。"""

from __future__ import annotations

from typing import Callable

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse

from . import batch_schemas as bs
from . import edit_schemas as es
from . import schemas
from .batches import batch_service
from .edits import edit_service

_ERR = {
    400: {"model": schemas.ErrorBody, "description": "E5001 请求体校验失败 / 总时长超限 / URL 不在白名单"},
    401: {"model": schemas.ErrorBody, "description": "E5008 令牌缺失或错误"},
    404: {"model": schemas.ErrorBody, "description": "E5002 品牌 / 素材 / 镜头 / 剪辑任务不存在"},
    500: {"model": schemas.ErrorBody, "description": "E5007 内部错误（可重试）"},
}


def register(app: FastAPI, svc: Callable, deps: list) -> None:
    @app.post(
        "/ai/edits", status_code=202, response_model=es.EditAccepted, dependencies=deps,
        responses={**_ERR,
                   409: {"model": schemas.ErrorBody, "description": "E5003 request_id 已用于另一份不同的请求"},
                   422: {"model": schemas.ErrorBody,
                         "description": "E5010 素材不能用于出片（无授权 / 渠道或日期不符 / 未解析完成 / 检索不到）；"
                                        "E5004 音轨对象不存在"},
                   503: {"model": schemas.ErrorBody, "description": "E5006 执行队列不可用（可重试）"}},
        summary="提交剪辑出片任务（时间线同步解析，渲染异步）",
    )
    def submit_edit(body: es.EditRequest) -> es.EditAccepted:
        return edit_service(svc()).submit(body)

    @app.post(
        "/ai/edit-batches", status_code=202, response_model=bs.BatchOut, dependencies=deps,
        responses={**_ERR,
                   409: {"model": schemas.ErrorBody, "description": "E5003 request_id 已用于另一份不同的批量请求"},
                   422: {"model": schemas.ErrorBody,
                         "description": "E5010 某槽位没有可用候选 / 文案命中禁用词 / 音轨方案不可用"}},
        summary="批量变体出片：一份需求出 N 条差异最大的剪辑，每条带 A/B 因子标签",
    )
    def submit_batch(body: bs.BatchRequest) -> bs.BatchOut:
        return batch_service(svc()).submit(body)

    @app.get("/ai/edit-batches/{batch_id}", response_model=bs.BatchOut, dependencies=deps, responses=_ERR,
             summary="查询批次：每条变体的状态、产物与因子")
    def get_batch(batch_id: str) -> bs.BatchOut:
        return batch_service(svc()).get(batch_id)

    @app.get("/ai/edits/{edit_id}", response_model=es.EditOut, dependencies=deps, responses=_ERR,
             summary="查询剪辑任务：进度、时间线、产物、出片凭证")
    def get_edit(edit_id: str) -> es.EditOut:
        return edit_service(svc()).get(edit_id)

    def _download(edit_id: str, which: str, media_type: str, filename: str):
        s = svc()
        key = edit_service(s).output_object(edit_id, which)
        url_for = getattr(s.fetcher, "url_for", None)
        if url_for:  # OSS：307 到短时效签名 URL，大文件不经过本服务
            return RedirectResponse(url_for(key), status_code=307)
        return FileResponse(s.fetcher.fetch(key), media_type=media_type, filename=filename)

    @app.get("/ai/edits/{edit_id}/video", dependencies=deps,
             responses={**_ERR, 200: {"content": {"video/mp4": {}}, "description": "成片（本地存储直接返回文件）"},
                        307: {"description": "OSS 存储：重定向到短时效签名 URL"},
                        409: {"model": schemas.ErrorBody, "description": "E5003 任务未完成"}},
             summary="下载成片 mp4")
    def download_video(edit_id: str):
        return _download(edit_id, "video", "video/mp4", f"{edit_id}.mp4")

    @app.get("/ai/edits/{edit_id}/subtitles", dependencies=deps,
             responses={**_ERR, 200: {"content": {"application/x-subrip": {}}, "description": "SRT 字幕"},
                        307: {"description": "OSS 存储：重定向到短时效签名 URL"},
                        409: {"model": schemas.ErrorBody, "description": "E5003 任务未完成"}},
             summary="下载字幕 srt")
    def download_subtitles(edit_id: str):
        return _download(edit_id, "subtitles", "application/x-subrip", f"{edit_id}.srt")
