"""AI 故事短片（/ai/studio）与脚本规划（/ai/briefs/plan）接口模型 = 契约（docs/api-contract.md §12）。

两组接口都是「提交 202 → 轮询 GET」，风格与 /ai/edits 一致：request_id 幂等、同键不同请求 409 E5003、
错误体 {error_code, message, retryable}。时间单位一律为秒。
"""

from __future__ import annotations

import enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_VIDEO_TOKENS = 2_000_000
STUDIO_STOPS = ("facts", "refs", "script", "keyframes", "video")

# 对外用稳定别名，内部映射到方舟模型 ID（模型升级时只改这里，SparkRise 不用跟着改）
VIDEO_MODELS = {
    "seedance-2.6": "doubao-seedance-2-6-261215",
    "seedance-2.6-flash": "doubao-seedance-2-6-flash-261215",
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class JobStatus(str, enum.Enum):
    queued = "queued"
    running = "running"
    done = "done"
    failed = "failed"
    needs_human = "needs_human"


# --------------------------------------------------------------------------- /ai/studio
class StudioRequest(_Strict):
    brand_id: str = Field(min_length=1, max_length=128)
    request_id: Optional[str] = Field(None, min_length=1, max_length=128,
                                      description="幂等键：同 brand_id + request_id 重复提交返回同一任务")
    topic: str = Field(min_length=1, max_length=200, description="选题，如「学生党宿舍的一顿热饭」")
    product_doc_text: str = Field(min_length=1, max_length=50_000,
                                  description="产品资料纯文本（卖点、禁用词、免责说明都从这里抽取，模型不会编造）")
    packshot_object_key: Optional[str] = Field(None, min_length=1, max_length=1024,
                                               description="本服务对象存储里的真实包装实拍图（jpg/png）。与 packshot_url 二选一。"
                                                           "AI 不重绘包装，包装只用这张图合成")
    packshot_url: Optional[str] = Field(None, max_length=4096,
                                        description="2026-12-28 新增：包装图的预签名 GET URL（如 SparkRise 的 MinIO/OSS）。"
                                                    "与 packshot_object_key 二选一；主机须在 BRANDVAULT_URL_SOURCE_HOSTS 白名单内")
    packshot_rotate: Literal[0, 90, 180, 270] = Field(0, description="逆时针旋转角度，让包装文字正过来")
    ref_object_keys: list[str] = Field(default_factory=list, max_length=3,
                                       description="可选：本服务对象存储里的达人 / 自有实拍参考视频，最多 3 条")
    ref_urls: list[str] = Field(default_factory=list, max_length=3,
                                description="2026-12-28 新增：参考视频的预签名 GET URL，与 ref_object_keys 合计最多 3 条")
    duration_sec: Literal[15, 30, 60] = Field(description="成片时长档位（秒）")
    resolution: Literal["720p", "1080p"] = "720p"
    video_model: Literal["seedance-2.6", "seedance-2.6-flash"] = "seedance-2.6"
    max_video_tokens: int = Field(gt=0, le=MAX_VIDEO_TOKENS,
                                  description="视频生成硬预算（token）。预计超出时在生成视频前停下，状态 needs_human，不花钱")
    extra: str = Field("", max_length=2000, description="额外要求：目标人群、平台、语气")
    stop_after: Optional[Literal["facts", "refs", "script", "keyframes", "video"]] = Field(
        None, description="人工门禁：跑到这一步就停（状态 needs_human），确认后调 /resume 继续。建议 keyframes")

    @field_validator("ref_object_keys")
    @classmethod
    def _refs(cls, v: list[str]) -> list[str]:
        if any(not k or len(k) > 1024 for k in v):
            raise ValueError("ref_object_keys 每项须为 1–1024 字符")
        if len(set(v)) != len(v):
            raise ValueError("ref_object_keys 有重复")
        return v

    @model_validator(mode="after")
    def _sources(self):
        if bool(self.packshot_object_key) == bool(self.packshot_url):
            raise ValueError("packshot_object_key 与 packshot_url 必须且只能给一个")
        if len(self.ref_object_keys) + len(self.ref_urls) > 3:
            raise ValueError("参考视频（ref_object_keys + ref_urls）合计最多 3 条")
        if any(not u or len(u) > 4096 for u in self.ref_urls):
            raise ValueError("ref_urls 每项须为 1–4096 字符")
        return self


class StudioResume(_Strict):
    stop_after: Optional[Literal["facts", "refs", "script", "keyframes", "video"]] = Field(
        None, description="继续跑到哪一步停；不给 = 跑到成片")
    max_video_tokens: Optional[int] = Field(None, gt=0, le=MAX_VIDEO_TOKENS, description="可调高预算后继续")


class StudioOutput(BaseModel):
    video_object_key: Optional[str] = None
    subtitles_object_key: Optional[str] = None
    keyframes_object_key: Optional[str] = Field(None, description="关键帧拼图（停在 keyframes 门禁时给人看）")
    script_object_key: Optional[str] = None
    manifest_object_key: Optional[str] = None
    qa_object_key: Optional[str] = None
    sha256: Optional[str] = None
    duration_sec: Optional[float] = None


class StudioOut(BaseModel):
    job_id: str
    brand_id: str
    request_id: Optional[str]
    status: JobStatus
    stage: Optional[str] = Field(None, description="已完成的最后一步：facts / refs / script / keyframes / video / done")
    progress: int = Field(description="0–100，按阶段估算")
    duration_sec: int = Field(description="请求的时长档位")
    video_model: str
    video_model_id: str = Field(description="实际调用的方舟模型 ID")
    resolution: str
    max_video_tokens: int
    estimated_video_tokens: Optional[int] = Field(None, description="按分镜 AI 秒数估算的视频 token（关键帧阶段后有值）")
    spent_video_tokens: Optional[int] = Field(None, description="台账里已完成的视频任务实际 token")
    script_duration_sec: Optional[float] = None
    needs_human: Optional[str] = Field(None, description="需要人处理的原因（门禁、预算不足、脚本校验未过）")
    script_problems: Optional[list[str]] = Field(None, description="脚本多轮修改后仍未通过的校验项（needs_human 时看这里）")
    qa: Optional[dict[str, Any]] = Field(None, description="质检结论 {passed, ...}；成片仍需人工终审")
    output: Optional[StudioOutput] = None
    manifest: Optional[dict[str, Any]] = Field(None, description="出片凭证：输入哈希、模型、时间线、AI 标识、用量")
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    retryable: Optional[bool] = None
    created_at: str
    updated_at: str


# --------------------------------------------------------------------------- /ai/briefs/plan
class PlanRequest(_Strict):
    brand_id: str = Field(min_length=1, max_length=128)
    request_id: Optional[str] = Field(None, min_length=1, max_length=128)
    brief: str = Field(min_length=1, max_length=4000, description="一句话需求，如「通勤党早上 10 秒冲一杯，评论区领券」")
    n: int = Field(3, ge=1, le=5, description="候选脚本条数（角度互不相同）")
    platform: Optional[str] = Field(None, max_length=32, description="xiaohongshu / douyin / ...")
    duration_sec: Optional[float] = Field(None, gt=0, le=600)
    asset_uids: Optional[list[str]] = Field(None, max_length=500,
                                            description="限定素材范围；不给 = 该品牌全部已入库素材")


class PlanCandidate(BaseModel):
    id: str
    title: str
    text: str
    angle: str = ""
    verdict: str
    score: float
    failed: list[str] = Field(default_factory=list, description="未通过的 rubric 项 id")


class PlanOut(BaseModel):
    plan_id: str
    brand_id: str
    request_id: Optional[str]
    status: JobStatus
    card: Optional[dict[str, Any]] = Field(None, description="脚本审批卡（brief / guardrails / 库存 / rubric / 候选 / recommended）")
    candidates: Optional[list[PlanCandidate]] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    retryable: Optional[bool] = None
    created_at: str
    updated_at: str
