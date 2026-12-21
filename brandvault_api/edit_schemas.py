"""剪辑出片接口的请求 / 响应模型 = 契约（docs/api-contract.md §10，对接说明 docs/sparkrise-integration.md）。

时间一律为秒（浮点），与检索接口的 start_ts / end_ts 同一单位，检索结果可以原样喂进来。
"""

from __future__ import annotations

import enum
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_CLIPS = 60
MAX_TOTAL_SEC = 180.0
MIN_CLIP_SEC = 0.3


def check_resolution(v: str) -> str:
    m = re.fullmatch(r"(\d{3,4})x(\d{3,4})", v)
    if not m:
        raise ValueError("resolution 形如 1080x1920")
    w, h = int(m.group(1)), int(m.group(2))
    if not (240 <= w <= 3840 and 240 <= h <= 3840) or w % 2 or h % 2:
        raise ValueError("resolution 宽高须为 240–3840 之间的偶数")
    return v


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EditStatus(str, enum.Enum):
    queued = "queued"
    rendering = "rendering"
    uploading = "uploading"
    done = "done"
    failed = "failed"


class EditClipIn(_Strict):
    """时间线上的一个片段。三种指定方式**恰好选一种**：

    - ``chunk_id``：直接用检索结果里的镜头（最常用：先 /ai/search，再把命中的 chunk_id 填进来）；
    - ``asset_uid`` + 可选 ``start_ts`` / ``end_ts``：指定素材和区间（图片素材忽略区间）；
    - ``query``：让服务端检索，自动挑一个本时间线里还没用过的、授权可用的镜头。
    """

    chunk_id: Optional[str] = None
    asset_uid: Optional[str] = None
    start_ts: Optional[float] = Field(None, ge=0, description="秒；仅配合 asset_uid")
    end_ts: Optional[float] = Field(None, gt=0, description="秒；仅配合 asset_uid")
    query: Optional[str] = Field(None, min_length=1, max_length=200)
    duration_sec: Optional[float] = Field(
        None, gt=0, le=60,
        description="希望的片段时长。视频片段只会截短、不会拉长（源区间不够长时用源区间长度）；图片默认 3 秒",
    )
    caption: str = Field("", max_length=200, description="本段字幕（口播文案），为空则本段无字幕")

    @model_validator(mode="after")
    def _one_source(self) -> "EditClipIn":
        given = [k for k in ("chunk_id", "asset_uid", "query") if getattr(self, k)]
        if len(given) != 1:
            raise ValueError("chunk_id / asset_uid / query 必须恰好给一个")
        if (self.start_ts is not None or self.end_ts is not None) and not self.asset_uid:
            raise ValueError("start_ts / end_ts 只能配合 asset_uid 使用")
        if self.start_ts is not None and self.end_ts is not None and self.end_ts <= self.start_ts:
            raise ValueError("end_ts 必须大于 start_ts")
        return self


class AudioTrackIn(_Strict):
    """叠加音轨（配音 / BGM）。来源二选一：

    - ``asset_uid``：已入库、本品牌、授权可用的音频（或带音轨的视频）素材，如版权 BGM；
    - ``source_url``：调用方自己生成的音频（如 TTS 口播），预签名 GET URL，主机须在白名单内。
      **不做授权校验**——内容由调用方生成并负责；第三方版权音乐请先入库再用 asset_uid。

    不接受本服务的 object_key：那会绕过品牌隔离与授权校验（可读到其他品牌的对象）。
    """

    asset_uid: Optional[str] = None
    source_url: Optional[str] = Field(None, description="预签名 GET URL，主机须在 BRANDVAULT_URL_SOURCE_HOSTS 内")
    role: Literal["voiceover", "bgm"] = "voiceover"
    volume: Optional[float] = Field(None, ge=0, le=2, description="默认 voiceover=1.0、bgm=0.25")
    offset_sec: float = Field(0.0, ge=0, le=MAX_TOTAL_SEC, description="在成片时间线上的起点")

    @model_validator(mode="after")
    def _one_source(self) -> "AudioTrackIn":
        given = [k for k in ("asset_uid", "source_url") if getattr(self, k)]
        if len(given) != 1:
            raise ValueError("asset_uid / source_url 必须恰好给一个")
        return self


class AiLabelIn(_Strict):
    """显式标识（画面角标）与隐式标识（元数据）都**始终加**，不可关闭；只能改角标文字。"""

    text: str = Field("AI生成", min_length=1, max_length=20)


class EditRequest(_Strict):
    brand_id: str = Field(min_length=1)
    request_id: Optional[str] = Field(
        None, min_length=1, max_length=128,
        description="幂等键（建议填调用方的生产任务 ID）。同品牌同键重复提交返回同一个剪辑任务；键相同但内容不同 → 409",
    )
    clips: list[EditClipIn] = Field(min_length=1, max_length=MAX_CLIPS)
    audio: list[AudioTrackIn] = Field(default_factory=list, max_length=3)
    keep_original_audio: bool = Field(True, description="保留镜头原声；false 则原声静音，只留 audio 里的音轨")
    resolution: str = Field("1080x1920", description="宽x高，偶数，240–3840")
    fps: int = Field(30, ge=15, le=60)
    burn_captions: bool = Field(True, description="把 caption 烧进画面；无论是否烧录都会另出一份 srt")
    ai_label: AiLabelIn = Field(default_factory=AiLabelIn)
    channel: Optional[str] = Field(
        None, description="投放渠道（如 douyin），用于授权渠道校验。素材授权限定了渠道时必须给，否则 422。"
                          "授权日期一律按服务端「今天」判定，调用方不能指定（出片发生在今天）",
    )

    @field_validator("resolution")
    @classmethod
    def _check_resolution(cls, v: str) -> str:
        return check_resolution(v)


class TimelineItem(BaseModel):
    index: int
    asset_uid: str
    chunk_id: Optional[str]
    kind: Literal["video", "image"]
    source_start: float = Field(description="源素材入点（秒）；图片为 0")
    source_end: float = Field(description="源素材出点（秒）；图片为时长")
    out_start: float = Field(description="在成片里的起点（秒）")
    out_end: float
    caption: str
    matched_by: Literal["chunk", "asset", "query"]
    query: Optional[str] = None
    score: Optional[float] = Field(None, description="query 方式的检索分数")
    license_id: Optional[str] = None


class AudioItem(BaseModel):
    role: str
    asset_uid: Optional[str] = None
    source_url_host: Optional[str] = None
    volume: float
    offset_sec: float


class EditOutput(BaseModel):
    video_object_key: str
    subtitles_object_key: Optional[str]
    sha256: str
    size_bytes: int
    duration_sec: float
    width: int
    height: int


class EditAccepted(BaseModel):
    edit_id: str
    status: EditStatus
    deduplicated: bool
    duration_sec: float = Field(description="时间线总时长（秒）")
    timeline: list[TimelineItem]


class EditOut(BaseModel):
    edit_id: str
    brand_id: str
    request_id: Optional[str]
    status: EditStatus
    progress: int = Field(ge=0, le=100, description="真实进度：转码片段 5–75、拼接 80、合成 95、上传完成 100")
    duration_sec: float
    timeline: list[TimelineItem]
    audio: list[AudioItem]
    output: Optional[EditOutput] = None
    manifest: Optional[dict[str, Any]] = Field(None, description="出片凭证：输入素材哈希与授权、标识、渲染器版本、产物哈希")
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    retryable: Optional[bool] = None
    created_at: str
    updated_at: str
