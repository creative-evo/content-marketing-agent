"""批量变体出片的请求 / 响应模型 = 契约（docs/api-contract.md §11）。

思路：调用方给「槽位」（开头钩子、产品特写、门店环境……），每个槽位给几个候选镜头和几句候选文案，
外加几套候选音轨；服务端挑出 N 个**彼此差异最大**的组合，每个组合就是一条普通剪辑任务（/ai/edits）。
每条变体都带因子标签（每个槽位用了第几候选、第几句文案、第几套音轨），数据回流后能归因到「哪个因子赢了」。
"""

from __future__ import annotations

from typing import Annotated, Any, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from . import edit_schemas as es

MAX_VARIANTS = 100
MAX_SLOTS = 20
MAX_CANDIDATES = 20


class CandidateClipIn(es._Strict):
    """槽位的一个候选画面：``chunk_id``，或 ``asset_uid`` + 可选区间（与 /ai/edits 的 clip 同义）。"""

    chunk_id: Optional[str] = None
    asset_uid: Optional[str] = None
    start_ts: Optional[float] = Field(None, ge=0)
    end_ts: Optional[float] = Field(None, gt=0)

    @model_validator(mode="after")
    def _one(self) -> "CandidateClipIn":
        if bool(self.chunk_id) == bool(self.asset_uid):
            raise ValueError("chunk_id / asset_uid 必须恰好给一个")
        if (self.start_ts is not None or self.end_ts is not None) and not self.asset_uid:
            raise ValueError("start_ts / end_ts 只能配合 asset_uid 使用")
        if self.start_ts is not None and self.end_ts is not None and self.end_ts <= self.start_ts:
            raise ValueError("end_ts 必须大于 start_ts")
        return self


class SlotIn(es._Strict):
    """时间线上的一个位置。候选画面二选一：``query``（服务端检索前 ``max_candidates`` 个可用镜头）或 ``candidates``。"""

    name: Optional[str] = Field(None, max_length=40, description="槽位名，如 hook / product / store；默认 slot_<序号>")
    query: Optional[str] = Field(None, min_length=1, max_length=200)
    max_candidates: int = Field(5, ge=1, le=MAX_CANDIDATES, description="query 方式最多取几个候选镜头")
    candidates: Optional[list[CandidateClipIn]] = Field(None, min_length=1, max_length=MAX_CANDIDATES)
    captions: list[str] = Field(default_factory=lambda: [""], min_length=1, max_length=10,
                                description="候选字幕（口播文案），每条变体选一句；[\"\"] 表示本槽位无字幕")
    duration_sec: Optional[float] = Field(None, gt=0, le=60)

    @model_validator(mode="after")
    def _one(self) -> "SlotIn":
        if bool(self.query) == bool(self.candidates):
            raise ValueError("query / candidates 必须恰好给一个")
        return self

    @field_validator("captions")
    @classmethod
    def _caption_len(cls, v: list[str]) -> list[str]:
        if any(len(c) > 200 for c in v):
            raise ValueError("单句字幕不超过 200 字")
        if len(set(v)) != len(v):
            raise ValueError("候选字幕不能重复")
        return v


class BatchRequest(es._Strict):
    brand_id: str = Field(min_length=1)
    request_id: Optional[str] = Field(
        None, min_length=1, max_length=100,
        description="幂等键。同品牌同键重复提交返回同一批次（失败的变体会被重试）；同键不同内容 → 409",
    )
    slots: list[SlotIn] = Field(min_length=1, max_length=MAX_SLOTS)
    variant_count: int = Field(10, ge=1, le=MAX_VARIANTS,
                               description="想要几条变体。组合不够时少出并在 shortfall_reason 里说明，不会出重复的")
    audio_options: list[Annotated[list[es.AudioTrackIn], Field(max_length=3)]] = Field(
        default_factory=list, max_length=10,
        description="候选音轨方案（每套 ≤3 条音轨，方案之间不能重复），每条变体选一套；空 = 不叠音轨。"
                    "[[]] 可作为「不叠音轨」这一选项参与组合",
    )
    seed: Optional[int] = Field(None, description="组合挑选的随机种子；默认由请求内容派生，同请求结果可复现")
    keep_original_audio: bool = True
    resolution: str = "1080x1920"
    fps: int = Field(30, ge=15, le=60)
    burn_captions: bool = True
    ai_label: es.AiLabelIn = Field(default_factory=es.AiLabelIn)
    channel: Optional[str] = None

    @field_validator("resolution")
    @classmethod
    def _res(cls, v: str) -> str:
        return es.check_resolution(v)


class SlotChoice(BaseModel):
    slot: str
    candidate_rank: int = Field(
        description="该候选在调用方 candidates 列表里的下标，或在检索结果画面类命中里的名次（0 起）；"
                    "被预检排除的候选也占名次，所以可能不从 0 开始。归因以 clip_key 为准")
    clip_key: str = Field(description="chunk_id，或 asset_uid@起-止")
    caption_index: int


class VariantFactors(BaseModel):
    slots: list[SlotChoice]
    audio_option: Optional[int] = Field(description="用了第几套音轨；没有 audio_options 时为 null")


class VariantOut(BaseModel):
    index: int
    edit_id: Optional[str] = Field(description="对应的 /ai/edits 任务；提交失败时为 null")
    request_id: str = Field(description="该变体在 /ai/edits 的幂等键")
    factors: VariantFactors
    status: Optional[es.EditStatus] = Field(None, description="为 null 表示尚未提交（status_counts 里记为 unsubmitted），同 request_id 重提即可")
    progress: Optional[int] = None
    output: Optional[es.EditOutput] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None


class Diversity(BaseModel):
    min_pairwise_distance: Optional[int] = Field(
        description="任意两条变体之间不同的因子数的最小值（换镜头记 2、换文案 / 音轨各记 1）；只有 1 条时为 null")
    max_shot_overlap: Optional[float] = Field(
        description="任意两条变体所用画面集合的最大 Jaccard 重合度（0–1，越低越不像，平台查重越安全）")


class RejectedCandidate(BaseModel):
    slot: str
    clip_key: str
    reason: str


class BatchOut(BaseModel):
    batch_id: str
    brand_id: str
    request_id: Optional[str]
    deduplicated: bool = False
    requested: int
    generated: int
    shortfall_reason: Optional[str] = None
    pool_sizes: dict[str, int] = Field(description="每个槽位实际可用的候选画面数")
    rejected_candidates: list[RejectedCandidate] = Field(
        default_factory=list, description="被排除的候选（无授权、渠道不符、未解析完成……），便于补素材")
    diversity: Diversity
    status_counts: dict[str, int] = Field(default_factory=dict)
    variants: list[VariantOut]
    created_at: str


def model_to_json(m: BaseModel) -> dict[str, Any]:
    return m.model_dump(mode="json", exclude_none=True)
