# sparkrise 对接接口说明（AI 侧 brandvault 服务）

> 2026-12-21 · 给 sparkrise 后端（陈彬）。SparkRise 侧要做的事与验收标准见 [`sparkrise-requirements.md`](./sparkrise-requirements.md)。字段以 `docs/openapi.json` 为准，本文讲「怎么接」。
> ASR / 向量的 OpenAI 兼容接口（对应 sparkrise 的 `asset.transcribe` / `asset.embed`）另行提供，不在本文。

## 0. 一句话

sparkrise 现在缺的几块由本服务提供：**镜头级入库**（切镜头 + 转写 + 多模态向量）、**检索**（`AS-15` 目前 503）、**剪辑出片**（实拍混剪；`production.render` 现在只能把图片拼成幻灯片）、**批量变体出片**（一份需求出 N 条可做 A/B 的版本，§4.5）。视频剪辑是我们自己做的（ffmpeg 渲染），**不调外部剪辑接口**；需要 AI 生成画面的镜头以后再接万相 / Seedance。

## 1. 通用约定

| 项 | 约定 |
|---|---|
| 鉴权 | `Authorization: Bearer <BRANDVAULT_API_TOKEN>`，错了返回 401 `E5008` |
| 错误体 | `{"error_code": "E50xx", "message": "...", "retryable": bool}`；`retryable=true` 才值得自动重试 |
| 时间 | 一律**秒（浮点）**，入点 / 出点 / 时长都是 |
| 异步 | 慢操作返回 202 + id，轮询查状态；建议 1–2 秒一次 |
| 部署 | 单进程（`--workers 1`），容器内网访问，例如 `http://brandvault:8080` |

## 2. 流程一：素材入库（对应 sparkrise `AS-16` / `asset.parse`）

sparkrise 的素材在 MinIO。用 `common/storage` 的 `presign_get` 签一个 GET URL 给我们，我们下载、校验 sha256、存进自己的对象存储，再切镜头 / 转写 / 向量化。

```http
POST /ai/brands                       # 先建品牌（同 brand_id 幂等更新），brand_id 用 sparkrise 的品牌节点 ID
{"brand_id": "nod_xxx", "name": "拾光咖啡", "banned_words": ["最", "第一"]}

POST /ai/assets/ingest                # 202
{
  "brand_id": "nod_xxx",
  "object_key": "sr/<tenant>/<asset_id>/<version_id>.mp4",   // 在我们这边存放的位置，自己定、保持唯一
  "sha256": "<文件 sha256，小写 hex>",
  "source_url": "https://<minio 对外地址>/sparkrise-assets/...?X-Amz-Signature=...",
  "license": {"license_id": "lic_1", "scope": "commercial", "channels": [], "valid_until": "2027-12-31"},
  "tags_manual": ["门店", "拉花"]
}
→ {"task_id": "tsk_...", "asset_uid": "ast_...", "deduplicated": false, "status": "queued"}

GET /ai/tasks/{task_id}               # 轮询到 done / failed
```

- **存下返回的 `asset_uid`**，后面检索、剪辑都用它。同一文件重复提交返回同一个任务（`deduplicated=true`）。
- `license` 不给 = 没有授权记录：素材能入库，但**检索和剪辑都会把它挡掉**（硬规则：无授权素材 0 条进成片）。
- URL 来源的失败码：主机不在白名单 → 400 `E5001`（同步）；URL 过期 / 403 / 404、内容和 sha256 对不上 → 任务 `failed` + `E5004`（不可重试，换 URL 或改 sha256 后重提）；网络 / 5xx → `E5006`（可重试）。
- `object_key` 下已有**不同内容**的文件 → 任务 `failed` + `E5003`（绝不覆盖）；`object_key` 不能以 `renders/` 开头（成片专用）。建议用 `sr/<tenant>/<asset_id>/<version_id>.<ext>` 保证唯一。
- 我们这边要配 `BRANDVAULT_URL_SOURCE_HOSTS`（逗号分隔的 `host[:port]` 白名单，例如 `minio:9000,47.117.60.42`），不配就不接受 URL。**不跟随重定向**。

## 3. 流程二：检索（对应 sparkrise `AS-15`，目前返回 503）

```http
POST /ai/search
{"query": "清晨门店 拉花特写", "brand_id": "nod_xxx", "top_k": 10, "channel": "douyin"}
→ {"hits": [{"chunk_id": "chk_...", "asset_uid": "ast_...", "kind": "shot",
             "start_ts": 12.4, "end_ts": 15.9, "score": 0.031, "text": "...", "tags": [...]}]}
```

向量 + BM25 两路召回再做 RRF 融合；**授权在排序前过滤**（无授权、过期、渠道不符的镜头不会出现）。`chunk_id` 可以原样填进剪辑请求。

## 4. 流程三：剪辑出片（对应 sparkrise `production.render`）

### 4.1 提交

```http
POST /ai/edits                         # 202；时间线在这一步同步解析，渲染异步
{
  "brand_id": "nod_xxx",
  "request_id": "<sparkrise 生产任务 task_id>",   // 幂等键：同键重提返回同一个剪辑；失败后同键重提 = 重试
  "clips": [
    {"chunk_id": "chk_...", "duration_sec": 2.5, "caption": "清晨的第一杯"},        // 用检索结果
    {"asset_uid": "ast_...", "start_ts": 4.0, "end_ts": 6.0, "caption": "拉花"},     // 指定素材区间
    {"asset_uid": "ast_<图片>", "duration_sec": 2},                                  // 图片定格
    {"query": "门店外景", "duration_sec": 3}                                          // 让我们检索挑镜头
  ],
  "audio": [
    {"source_url": "https://<minio>/...voice.mp3?...", "role": "voiceover"},          // TTS 配音
    {"asset_uid": "ast_<bgm>", "role": "bgm", "volume": 0.25}
  ],
  "keep_original_audio": false,
  "resolution": "1080x1920", "fps": 30,
  "burn_captions": true,
  "ai_label": {"text": "AI生成"},                  // 只能改文字；显式角标 + 隐式元数据始终加，不能关
  "channel": "douyin"                              // 素材授权限定了渠道时必填
}
→ 202 {"edit_id": "edt_...", "status": "queued", "deduplicated": false, "duration_sec": 9.5,
       "timeline": [{"index": 0, "asset_uid": "...", "chunk_id": "...", "kind": "video",
                     "source_start": 12.4, "source_end": 14.9, "out_start": 0.0, "out_end": 2.5,
                     "caption": "...", "matched_by": "chunk", "license_id": "lic_1"}, ...]}
```

`clips` 每项**恰好选一种**：`chunk_id` / `asset_uid`（+ 可选 `start_ts`、`end_ts`）/ `query`。规则：

- 视频片段 `duration_sec` 只截短不拉长：源区间 3 秒、要 5 秒，按 3 秒出；图片默认 3 秒。
- `query` 自动挑镜头时，同一时间线**不重复用**同一镜头；挑不到返回 422 `E5010`，不会静默少一段。
- 每个画面和音轨素材都按**服务端今天** + `channel` 校验授权：缺授权 / 过期 / 渠道不符 / 非商用 → 422 `E5010`，`message` 里写明是第几段、哪个素材、什么原因。授权日期不能由调用方指定。
- 素材授权限定了渠道（`channels` 非空）而请求没给 `channel` → 422（`LICENSE_CHANNEL_REQUIRED`），不会当成「哪都能投」。
- **渲染开始时再校验一次授权**：排队、失败重试、重启恢复期间授权过期或被改，任务落 `failed` + `E5010`，不出片。
- 上限：60 段、总长 180 秒、3 条音轨；分辨率是 240–3840 之间的偶数。
- 音轨两种来源：`asset_uid`（已入库的音频或带音轨的视频，校验品牌与授权；没有音频流 → 任务 `failed` + `E5010`）/ `source_url`（sparkrise 自己生成的 TTS 配音等，白名单 URL，渲染时才下载，签名有效期请给 ≥30 分钟；**不做授权校验**，内容由 sparkrise 负责——第三方版权音乐请先入库再用 `asset_uid`）。
- 多条音轨按各自音量直接叠加（不做自动归一化），配音 + BGM 时 BGM 建议 0.2–0.3。

### 4.2 查询与下载

```http
GET /ai/edits/{edit_id}
→ {"status": "queued|rendering|uploading|done|failed", "progress": 0-100,
   "timeline": [...], "audio": [...],
   "output": {"video_object_key": "renders/nod_xxx/edt_....mp4", "subtitles_object_key": "....srt",
              "sha256": "...", "size_bytes": 1234567, "duration_sec": 9.5, "width": 1080, "height": 1920},
   "manifest": {...出片凭证...}, "error_code": null, "error_message": null, "retryable": null}

GET /ai/edits/{edit_id}/video       # 成片 mp4（本地存储直接返回文件；OSS 存储 307 到签名 URL）
GET /ai/edits/{edit_id}/subtitles   # srt；时间线里没有 caption 时 404
```

- `progress` 是真实进度：逐段转码 5–75，拼接 80，合成 95，上传 97，完成 100。
- 未完成时下载返回 409 `E5003`。
- 失败码：`E5009` 渲染失败（`retryable` 看原因：超时可重试，坏素材 / 缺字体不可重试）；`E5010` 渲染时授权已失效或音轨无音频；`E5004` 素材存储内容与入库哈希不一致；`E5006` 源 URL 下载失败（可重试）。

### 4.3 标识与出片凭证（合规）

- **显式标识**：画面右上角角标，默认文字「AI生成」。镜像里装了 `fonts-noto-cjk`；找不到中文字体时**渲染直接失败**，不会出没有标识的成片。
- **隐式标识**：mp4 元数据 `AIGC` / `comment` 写入 `{"Label":"1","ContentProducer":"brandvault/<版本>","ProduceID":"<edit_id>",...}`，字段按 GB 45438-2025 的元数据项。不可关闭。
- **出片凭证** `manifest`：每个输入素材的 `asset_uid`、`sha256`（渲染前重新核对过的实际字节）、授权快照、源区间；音轨来源与哈希；标识内容；渲染器与 ffmpeg 版本；产物 sha256。建议 sparkrise 原样存进生产任务记录，客户或平台质询时可以直接出示。

### 4.4 接到 sparkrise 的 `production.render` 端口（参考实现）

sparkrise 的端口签名是 `port(task_id, tenant_id, stage, source_snapshot, payload) -> {"progress", "settle", "shots"}`，而 `production_generate_task` 只有 `settle` 才会变成 `ready`。参考写法：提交后在 worker 里轮询到终态，一次调用就走完。

```python
async def render_via_brandvault(*, task_id, tenant_id, stage, source_snapshot, payload):
    snap = source_snapshot or {}
    body = {"brand_id": snap["brand_id"], "request_id": task_id, "clips": snap["clips"],
            "audio": snap.get("audio", []), "resolution": snap.get("resolution", "1080x1920"),
            "channel": snap.get("channel")}
    acc = (await client.post("/ai/edits", json=body)).json()       # 4xx 直接抛，任务记 FAILED 并退点
    while True:
        e = (await client.get(f"/ai/edits/{acc['edit_id']}")).json()
        if e["status"] == "done":
            break
        if e["status"] == "failed":
            raise RuntimeError(f"{e['error_code']}: {e['error_message']}")   # retryable 见 e["retryable"]
        await asyncio.sleep(2)
    # 成片转存到 sparkrise 自己的 MinIO：GET /ai/edits/{id}/video 流式下载再 put_object
    # 成片转存到 sparkrise 自己的 MinIO 后得到 output_key
    return {"progress": 100,
            "settle": {"actual_points": task_cost_points,           # 计价由 sparkrise 定，我们不算点数
                       "billing_command_id": f"render:{task_id}",   # 必填且稳定：SettleInfo 要求，保证结算幂等
                       "output_key": output_key, "cover_key": None,
                       "ai_label": True},                            # 我们强制加了显式 + 隐式标识
            "shots": [{"index": t["index"], "asset_uid": t["asset_uid"], "start": t["source_start"],
                       "end": t["source_end"], "caption": t["caption"]} for t in e["timeline"]]}
```

`request_id` 用 sparkrise 的 `task_id`：worker 重试、进程重启后重新调用，拿到的都是同一个剪辑任务，不会重复渲染。

## 4.5 批量变体出片 `POST /ai/edit-batches`（12/21 新增）

一份需求出 N 条**彼此差异最大**的成片，每条带因子标签，投放后按因子做 A/B（哪个开头、哪句文案、哪套配乐跑赢）。适合「一个选题铺多条」「同一产品多版本投流」。

```http
POST /ai/edit-batches                 # 202；候选预检 + 组合挑选同步完成，各变体异步渲染
{
  "brand_id": "nod_xxx",
  "request_id": "<sparkrise 批次 ID>",             // 幂等：同键重提 = 返回同一批次，失败的变体重试
  "variant_count": 20,                             // ≤100；组合不够就少出，不出重复
  "slots": [
    {"name": "hook", "query": "清晨门店 开门", "max_candidates": 5, "duration_sec": 2,
     "captions": ["早上 8 点的第一杯", "这家店我连喝三年"]},
    {"name": "product", "duration_sec": 3, "captions": ["现磨现做"],
     "candidates": [{"chunk_id": "chk_..."}, {"asset_uid": "ast_...", "start_ts": 3, "end_ts": 6}]},
    {"name": "cta", "query": "门店外景 招牌", "max_candidates": 3, "duration_sec": 2,
     "captions": ["地址在评论区", "今天第二杯半价"]}
  ],
  "audio_options": [[{"asset_uid": "ast_<bgm1>", "role": "bgm"}], [{"asset_uid": "ast_<bgm2>", "role": "bgm"}]],
  "resolution": "1080x1920", "channel": "douyin"
}
→ 202 {
  "batch_id": "bat_...", "requested": 20, "generated": 20, "shortfall_reason": null,
  "pool_sizes": {"hook": 5, "product": 2, "cta": 3},
  "rejected_candidates": [{"slot": "hook", "clip_key": "chk_...", "reason": "素材 ... 授权不可用于出片（LICENSE_MISSING）"}],
  "diversity": {"min_pairwise_distance": 3, "max_shot_overlap": 0.5},
  "status_counts": {"queued": 20},
  "variants": [{"index": 0, "edit_id": "edt_...", "request_id": "<批次ID>#v000",
                "factors": {"slots": [{"slot": "hook", "candidate_rank": 0, "clip_key": "chk_...", "caption_index": 0}, ...],
                            "audio_option": 0},
                "status": "queued"}, ...]
}

GET /ai/edit-batches/{batch_id}       # 每条变体的 status / progress / output，及 status_counts
```

- 每条变体就是一个普通 `/ai/edits` 任务（`edit_id`），查询、下载、出片凭证都照旧。
- **第 0 条是基准**：在「同一条变体内画面不重复、总时长 ≤180 秒」的约束下，排名之和最小的组合（通常就是每个槽位的第一候选 + 第一句文案）。其余变体按「与已选变体差异最大」挑（换画面记 2 分，换文案、换音轨各记 1 分）。同请求结果可复现（`seed` 可指定）。
- **按实际画面判重**：同一画面的不同写法（图片带不带区间、截短后相同的视频区间、`chunk_id` 与 `asset_uid`+区间指向同一段）算同一个候选，后出现的进 `rejected_candidates`（原因「与候选 X 实际画面相同」）；同一条变体里同一素材的视频区间不能重叠。
- `candidate_rank` 是该候选在你给的 `candidates` 列表里的下标，或在检索画面命中里的名次；被排除的候选也占名次。**归因以 `clip_key` 为准**。
- `audio_options` 每套 ≤3 条音轨，方案之间不能重复（否则 400）。
- 变体 `status` 为 null（`status_counts` 里的 `unsubmitted`）表示还没提交成功，同 `request_id` 重提即可；提交失败的原因在 `error_code` / `error_message`。
- 提交是同步挑组合：20 槽位 × 20 候选 × 100 条约 1–2 秒（主要是候选预检和组合挑选），请把调用超时设到 30 秒以上。
- `GET /ai/edit-batches/{id}` 与 `/ai/edits/{id}` 一样只靠服务令牌 + 不可猜的 ID，不再校验品牌；品牌隔离由 sparkrise 侧按自己的记录保证。
- 候选先按 `/ai/edits` 同一套规则预检（品牌、授权、渠道、解析状态），不合格的放进 `rejected_candidates` 并说明原因，便于补素材；某槽位一个可用候选都没有 → 422 `E5010`。
- 文案命中品牌禁用词 → 整批 422 `E5010`（单条 `/ai/edits` 的 `caption` 也一样拦）。音轨方案不合法 → 整批拒绝，`message` 写明第几套。
- 数据回流时把 `factors` 和平台指标一起存，就能回答「哪个开头完播率高」。

## 4.6 AI 故事短片 `/ai/studio` 与脚本规划 `/ai/briefs/plan`（12/28 新增）

**这两个接口是新增的，SparkRise 侧 `common/providers/brandvault.py` 的 `BrandvaultClient` 目前还没有对应方法**，联调前需要加（照 `submit_edit` / `get_edit` 的写法，错误分类不用改：503 + `retryable=false` 归 POLICY_MISSING 一类更准确，见下）。字段见 `api-contract.md` §12。

```python
# AI 故事短片：素材（包装图、可选参考视频）先按现有流程放进 brandvault 对象存储 / 或走 ingest 的 object_key
job = (await http.post("/ai/studio", json={
    "brand_id": brand_id, "request_id": f"sr-studio-{task_id}",
    "topic": "学生党宿舍的一顿热饭",
    "product_doc_text": product_doc,                 # 产品资料纯文本
    "packshot_object_key": "uploads/b1/pack.jpg",
    "ref_object_keys": ["uploads/b1/ref1.mp4"],      # 可选
    "duration_sec": 30,                              # 15 / 30 / 60
    "video_model": "seedance-2.6",                   # 或 seedance-2.6-flash
    "max_video_tokens": 300_000,                     # 硬预算
    "stop_after": "keyframes",                       # 建议：先看关键帧
})).json()                                           # 202
while job["status"] in ("queued", "running"):
    await asyncio.sleep(5)
    job = (await http.get(f"/ai/studio/{job['job_id']}")).json()
if job["status"] == "needs_human":
    # 门禁 / 预算不足 / 脚本校验未过：把 /ai/studio/{id}/keyframes 给人看，确认后
    job = (await http.post(f"/ai/studio/{job['job_id']}/resume", json={})).json()
    ...  # 继续轮询到 done
# done：GET /ai/studio/{id}/video（本地回文件；OSS 时 307，跟 B09 一样处理），job["manifest"] 是出片凭证

# 脚本规划
plan = (await http.post("/ai/briefs/plan", json={"brand_id": brand_id, "brief": "通勤党早上十秒冲一杯，评论区领券",
                                                 "n": 3, "platform": "xiaohongshu", "duration_sec": 15})).json()
# 轮询 GET /ai/briefs/plan/{plan_id} 到 done，plan["card"]["recommended"] 是推荐候选
```

注意：
- 一条 30 秒 720p 片的视频成本约 22 万 token（AI 镜头 10 秒），出片耗时 5–15 分钟；轮询间隔建议 5–10 秒，超时建议 ≥30 分钟。
- `503 E5006 retryable=false` 是我们没配方舟密钥，重试没用，应当提示运维；`retryable=true` 才是临时不可用。
- 任务 failed 且 message 以 `ModelNotOpen` 开头：该模型（多半是 flash）没在方舟控制台开通。

## 5. 我们这边的配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `BRANDVAULT_API_TOKEN` | 必填 | sparkrise 调用用的 Bearer 令牌，放 sparkrise 的只读 Secret 挂载 |
| `BRANDVAULT_API_TOKEN_FILE` | 空 | 从只读挂载文件读令牌（与上一项二选一，同时设置会拒绝启动）。SparkRise 的 `compose.brandvault.yml` 用的就是这个 |
| `BRANDVAULT_URL_SOURCE_HOSTS` | 空 = 不接受 URL | MinIO 预签名 URL 的 `host[:port]` 白名单 |
| `BRANDVAULT_URL_SOURCE_MAX_MB` | 1024 | 单个 URL 来源文件上限 |
| `BRANDVAULT_RENDER_WORKERS` | 1 | 并行渲染数（ffmpeg 吃满 CPU，按核数调） |
| `BRANDVAULT_RENDER_TIMEOUT` | 900 | 单步 ffmpeg 超时（秒），超时可重试 |
| `BRANDVAULT_FONT_FILE` | 自动查找 | 中文字体路径（字幕与角标） |

其余（对象存储、镜头切分、ASR、向量模型）见 `brandvault_api/config.py` 与 `docs/deploy-i2.md`。

## 6. 还没有的（别按已有来接）

- 万相 / Seedance 生成补镜头（`production.generate`）：未接，缺镜头时目前只能换 query 或补拍。
- 转场、字幕样式模板、Logo 叠加：未做，当前是硬切 + 统一字幕样式。
- 多进程 / 多实例：任务表是 SQLite，只能单进程；上量前按 ADR-001 换 Celery。
