# SparkRise 对接 AI 服务（brandvault）需求说明

> v1 · 2026-12-21 · 提出：月光（AI 侧）· 承接：陈彬（SparkRise 全栈）
> 接口字段以 AI 仓库 `docs/openapi.json` 为准，调用细节见同目录 [`sparkrise-integration.md`](./sparkrise-integration.md)。
> 本文只写「SparkRise 侧要做什么、做到什么算完」。

## 进度（2026-12-21 晚更新）

**R2 / R3 / R4 的后端代码和部署配置已由 AI 侧写完，并合入 sparkrise main `032912e`**（分支 `claude/brandvault-integration`）。说明见 sparkrise 仓库 `deploy/README.md` §12，提交信息里列了改动、验证和已知缺口。未配置 brandvault 时，SparkRise 的行为与之前完全一致。

| 需求 | 状态 | 陈彬还要做的 |
|---|---|---|
| R1 部署 | 配置已写：`deploy/compose.brandvault.yml`、`production.env.example`、README §12 | 构建镜像、准备令牌文件、发布 D1 凭据 `brandvault_api_token`、填 `SPARKRISE_BRANDVAULT_BASE_URL`，重启 web 与 worker-media |
| R2 素材同步 | ✅ `asset.parse` 开头自动同步（失败只记日志）；品牌、许可都从你们表里取 | 审一下许可来源（见下方 §8 第 1 项，已有新问题） |
| R3 检索 AS-15 | ✅ 转调 brandvault；返回镜头时间段（`chunk_id/kind/start_ts/end_ts/text`），可传项目节点 | 前端接入（R5） |
| R4 出片 | ✅ `production.render` 走 brandvault。品牌、素材、点数全部由服务端按租户解析，结算前复核许可 | 前端提交 PR-01 时，把已确认脚本的分镜放进 `script_snapshot.storyboard`（每项带画面描述、口播、时长）；不放就按所选素材平均分段 |
| R5 前端 | 未做 | 见 §6 |
| R6 批量 | 未做（MVP 后） | — |

新增的待确认问题（写在提交信息里）：

1. **许可状态有三套枚举**：数据字典是 `pending/valid/revoked/expired`，`RightsStatus` 是 `unknown/cleared/restricted/expired`，`LICENSE_STATUS` 是 `active/expired/revoked`。而且 `AssetLicenseRepository` 目前没有调用方，许可表实际是空的。代码暂时这样处理：许可行 `valid/active` 算可用；没有许可行时，看素材主档 `rights_status` 是否为 `cleared/valid`。**请定一套标准值**，并确认上传流程会写许可或 `rights_status`，否则所有素材都检索不到、进不了成片。
2. 服务端写对象 `put_object` 已改为按内网端点签名（原来绕公网端点）。请在现网 MinIO 实测一次。
3. deliverables/07/08/22/47 不在仓库里，这次没有登记变更记录，请 admin-unblock 补登。

## 0. 结论

AI 侧已经提供三块 SparkRise 现在缺的能力：**镜头级素材解析**、**素材检索**、**实拍混剪出片**（含批量变体）。SparkRise 侧需要做 6 件事，按优先级：

| 编号 | 需求 | 优先级 | 估计 |
|---|---|---|---|
| R1 | 部署 brandvault 容器，内网互通 | P0 | 0.5 天 |
| R2 | 品牌档案、素材入库同步到 AI 服务 | P0 | 1.5 天 |
| R3 | `AS-15` 检索改为调 AI 服务（解掉现在的 503） | P0 | 1 天 |
| R4 | `production.render` 端口接 AI 服务出片（实拍混剪） | P0 | 2 天 |
| R5 | 前端展示：镜头级检索结果、出片进度、出片凭证、错误提示 | P1 | 1.5 天 |
| R6 | 批量变体出片入口（一次出 N 条） | P2（MVP 后） | 1.5 天 |

建议排期（以 2027-01-02 上线倒推）：12/22–23 做 R1+R2，12/24–25 做 R3，12/26–28 做 R4，12/29–30 做 R5 并联调验收。§8 的待确认项请 12/22 前回复，其中第 1、2 项会影响 R2。

---

## 1. 分工边界

| 能力 | AI 侧（brandvault） | SparkRise 侧 |
|---|---|---|
| 账号、租户、权限、点数计费 | 不涉及 | 全部 |
| 素材上传、MinIO 存储、素材主档 | 不涉及 | 全部（现状不变） |
| 镜头切分、转写、画面+文本向量、授权过滤 | ✅ `/ai/assets/ingest` | 入库后调用一次（R2） |
| 检索（向量 + BM25 + RRF，带时间坐标） | ✅ `/ai/search` | `AS-15` 转调（R3） |
| 实拍混剪渲染、字幕、配音/BGM 混音、AI 标识、出片凭证 | ✅ `/ai/edits`、`/ai/edit-batches` | `production.render` 端口转调，产物回存 MinIO，结算（R4） |
| 脚本、分镜生成（LLM） | 现有 `plan.generate` / `production.generate` 照旧 | 照旧 |
| 纯 AI 生成画面（文生视频 / 图生视频） | 另一条线在做，接口另发 | 暂不动 |
| OpenAI 兼容 ASR / 向量接口（`asset.transcribe` / `asset.embed`） | 另一条线在做，接口另发 | 暂不动 |

原则：AI 服务**不碰计费、不碰账号**；SparkRise 不重复实现镜头切分、检索和渲染。

---

## 2. R1 部署 brandvault

**要做：**

1. 在 `deploy/compose.app.yml` 加一个服务 `brandvault`。镜像用 AI 仓库根目录的 `Dockerfile` 构建，里面已含 ffmpeg 和中文字体，**单副本**、`--workers 1`。
2. 只挂内网，**不经 nginx 暴露到公网**，SparkRise 用 `http://brandvault:8080` 访问。
3. 挂数据卷 `/data`，里面是 SQLite 任务库、对象副本和模型缓存。
4. 环境变量（密钥走你们现有的只读 Secret 挂载，不进 Nacos 明文）：

| 变量 | 值 |
|---|---|
| `BRANDVAULT_API_TOKEN` | 随机 32 字节以上，SparkRise 调用时放 `Authorization: Bearer` |
| `BRANDVAULT_URL_SOURCE_HOSTS` | `minio:9000`（见下面的注意） |
| `BRANDVAULT_RENDER_WORKERS` | 按机器核数，建议 2 |
| `BRANDVAULT_SCENE` / `BRANDVAULT_ASR` / `BRANDVAULT_EMBEDDER` | `pyscenedetect` / `faster-whisper` / `dashscope`。转写用 faster-whisper 需构建时加 `--build-arg WITH_WHISPER=1`（本地推理，不需要外部服务）；百炼 Paraformer 中文更好，但要求 AI 服务的对象存储是阿里云 OSS（`BRANDVAULT_OBJECT_STORE=oss`），MVP 先不用。百炼 Key 由我们提供；Key 到位前可先用 `fixed` / `none` / `hash` 联调，流程能跑通，只是检索质量差 |
| `DASHSCOPE_API_KEY` | 百炼 Key（Secret） |

**注意，这一点最容易踩坑**：你们 12/15 把预签名 URL 改成了浏览器可达的公网端点（nginx `/s3/`）。AI 服务在内网拉文件，请**另签一份内网端点的 URL**，即 `http://minio:9000/<bucket>/...`，不要把给浏览器的那份给 AI 服务，否则会绕到公网再回来，自签证书也会让下载失败。AI 服务不跟随重定向，主机不在白名单内直接 400。

**验收：** `GET http://brandvault:8080/healthz` 返回 `{"ok": true, ...}`；不带令牌调 `/ai/search` 返回 401。

---

## 3. R2 品牌、素材同步到 AI 服务

### 3.1 品牌

品牌节点**新建或修改**时（含禁用词、品牌色变更），调用：

```http
POST /ai/brands
{"brand_id": "<品牌节点 node_id>", "name": "<品牌名>", "banned_words": [...], "palette_hex": ["#RRGGBB"], "tone_tags": [...], "audience": "..."}
```

- 同 `brand_id` 重复调用就是更新，幂等，可以放 outbox 异步重试。
- 禁用词以 SparkRise 品牌档案为准。AI 侧出片时会拦截命中禁用词的字幕（返回 422 `E5010`）。

### 3.2 素材

素材版本**校验通过**（`AS-09` active）并且你们的 `AS-16` 接单后，**额外**调用一次 AI 服务入库。建议在你们的 `asset.parse` 任务里做，失败可重试：

```http
POST /ai/assets/ingest            → 202
{
  "brand_id": "<该素材所属品牌节点 node_id>",
  "object_key": "sr/<tenant_id>/<asset_id>/<asset_version_id>.<ext>",
  "sha256": "<版本 sha256>",
  "source_url": "http://minio:9000/sparkrise-assets/...?X-Amz-...",
  "license": {"license_id": "...", "scope": "commercial", "channels": [], "valid_until": "2027-12-31"},
  "tags_manual": ["<用户打的标签>"]
}
→ {"task_id": "tsk_...", "asset_uid": "ast_...", "deduplicated": false, "status": "queued"}
```

**要做：**

1. **存映射** `asset_version_id ↔ asset_uid`，检索结果要靠它翻译回你们的素材（R3）。存哪张表、哪个字段由你定，见 §8 第 2 项。
2. 轮询 `GET /ai/tasks/{task_id}` 直到 `done` 或 `failed`，建议 2 秒一次、上限 30 分钟。结果并入你们的解析状态：
   - `done` 时 `warnings` 非空，表示部分阶段（如转写）失败，素材仍可用，状态显示「成功（部分）」；
   - `failed` 时 `retryable=true` 可自动重试，否则在解析失败列表里显示 `error_message`。
3. 预签名 URL 有效期给 **≥30 分钟**（长视频排队需要时间）。`object_key` 必须唯一，按上面的格式拼即可。同一个 key 如果已经存过**不同内容**，会失败 `E5003`，不会覆盖。
4. **授权**：`license` 不传，素材可以入库，但**检索和出片都会把它挡掉**，这是硬规则「无授权素材 0 条进成片」。MVP 的授权从哪里来见 §8 第 1 项。
5. 素材删除或停用时，MVP 先不同步。AI 侧暂无删除接口，检索结果翻译时按你们自己的素材状态过滤。V1 补删除接口。

**验收：** 上传 1 段 30 秒以上的实拍视频，30 秒内（不含排队）在你们的解析任务列表里变成成功；`GET /ai/assets/{asset_uid}` 能看到多个 `shot`，每个都有 `start_ts` / `end_ts`。

---

## 4. R3 检索 `AS-15` 转调 AI 服务

现状：`POST /api/v1/ai/search` 返回 503（`ai_paths.py` 写明缺索引与 RRF）。

**要做：**

1. `AS-15` 收到请求后，用当前品牌节点作 `brand_id`，转调：
   ```http
   POST /ai/search
   {"query": "<query>", "brand_id": "<node_id>", "top_k": <limit>, "channel": "<channel>"}
   → {"hits": [{"chunk_id", "asset_uid", "score", "kind": "shot|image|audio|text",
                "start_ts", "end_ts", "text", "tags", "dense_rank", "bm25_rank"}]}
   ```
2. 用 R2 的映射把 `asset_uid` 翻译回 `asset_id` / `asset_version_id`，并按你们自己的权限和素材状态再过滤一遍，AI 侧不知道你们的租户与删除状态。
3. **`SearchHitView` 需要加字段**：`chunk_id`、`kind`、`start_ts`、`end_ts`、`text`。现在的 `extra="forbid"` 只有 `asset_id/asset_version_id/score/matched_by`，前端拿不到镜头时间段，「检索到第几秒」就没法展示，也没法把命中镜头直接拖进剪辑。这是对 `03` 契约的修改，见 §8 第 3 项。
4. `image_object_key`（以图搜图）：AI 侧检索目前只接受文本 query，以图搜图暂时保持 501，并如实提示。
5. 品牌节点下没有素材时返回空列表，不要报错。

**验收：** 素材页搜「门店」能返回命中镜头，点开定位到对应秒数；授权过期的素材不出现在结果里。

---

## 5. R4 `production.render` 接 AI 服务出片

现状：`FfmpegRenderAdapter` 只能把 `source_snapshot.images` 拼成幻灯片，前端「实拍混剪」实际不可用。

### 5.1 端口实现（替换 `CAP_PRODUCTION_RENDER` 的注册）

`port(task_id, tenant_id, stage="render", source_snapshot, payload) -> StepResult`，步骤：

1. **组时间线**。从 `source_snapshot`（含已确认脚本的分镜）生成 `clips`，每个分镜一段：
   - 用户在分镜里**选了素材或镜头**：填 `chunk_id`，或填 `asset_uid` + `start_ts` / `end_ts`；
   - **没选**：填 `query`（用分镜的画面描述），由 AI 侧检索并挑一个未用过的已授权镜头；
   - `caption` 填该分镜的口播文案，`duration_sec` 填该分镜时长。
2. **映射生成参数**：

| PR-01 字段 | `/ai/edits` 字段 |
|---|---|
| `ratio` 9:16 / 3:4 / 16:9 / 1:1 | `resolution` `1080x1920` / `1080x1440` / `1920x1080` / `1080x1080` |
| `voice` = 原声保留 | `keep_original_audio: true`，不加配音 |
| `voice` = 其他音色 | MVP：`keep_original_audio: true`，配音见 §8 第 4 项。TTS 接上后把音频放进 `audio[{source_url, role: "voiceover"}]` |
| `bgm` | `audio[{asset_uid: <BGM 素材>, role: "bgm"}]`。需要先把 BGM 作为**已授权音频素材**入库；「无 BGM」就不传 |
| `target_duration` | 用来分配各分镜的 `duration_sec`，总长上限 180 秒 |
| 投放平台（若有） | `channel`，例如 `douyin`。素材授权限定了渠道时必须传，否则 422 |

3. **提交**：`POST /ai/edits`，`request_id` **填生产任务 `task_id`**。这样 worker 重试、进程重启后重新调用，拿到的仍是同一个剪辑任务，不会重复渲染。
4. **轮询** `GET /ai/edits/{edit_id}`，用其中的 `progress`（0–100，真实进度）推进你们的任务进度，直到 `done` 或 `failed`。
5. **产物回存**：`GET /ai/edits/{edit_id}/video` 流式下载 mp4，`put_object` 到你们 MinIO 的 artifacts 桶，得到 `output_key`。字幕 `.../subtitles` 同理（可选）。
6. **返回 `StepResult`**：
   ```python
   {"progress": 100,
    "settle": {"actual_points": <任务 cost_points（冻结上限）>,
               "billing_command_id": f"render:{task_id}",     # 必须稳定，保证结算幂等
               "output_key": <回存后的 key>, "cover_key": None, "ai_label": True},
    "shots": [{"index", "asset_uid", "source_start", "source_end", "caption"} ...]}   # 取自 edit.timeline
   ```
   计价完全由你们决定，AI 侧不算点数。`ai_label` 固定为 `True`：AI 侧强制加了显式角标和隐式元数据标识。
7. **出片凭证**：把 `GET /ai/edits/{id}` 返回的 `manifest` 原样存档，存为 artifact 或任务扩展字段都可以。客户或平台质询「素材有没有授权」时，直接拿它出示。
8. **失败处理**：

| AI 侧返回 | 含义 | SparkRise 处理 |
|---|---|---|
| 提交时 422 `E5010` | 素材不能用于出片（无授权、渠道不符、字幕命中禁用词、检索不到镜头），`message` 写明第几段 | 任务失败、退点，把 `message` 展示给用户，不重试 |
| 提交时 400 `E5001` | 参数问题（总时长超 180 秒等） | 任务失败、退点，记日志，这是我们两边的 bug |
| 提交时 409 `E5003` | 同一 `request_id` 提交了不同内容 | 不应出现，出现即 bug |
| 提交时 503 `E5006`，或网络错误 | 暂不可用 | 按你们 Celery 的重试策略重试 |
| 轮询 `failed`，`retryable=true` | 渲染超时等 | 用同一 `request_id` 重新提交即重试 |
| 轮询 `failed`，`retryable=false` | 坏素材、授权在渲染前失效等 | 任务失败、退点 |

### 5.2 验收

1. 规划页确认一条脚本（3–5 个分镜）后，生产页选「AI + 实拍混剪」，用 9:16 提交，3 分钟内成片可播放。
2. 成片右上角有「AI生成」角标；`ffprobe` 能看到 `AIGC` 元数据。
3. 点数按冻结额结算，失败的任务点数退回。
4. 同一任务 worker 重试两次，AI 侧只渲染一次。
5. 用一条无授权素材出片，任务失败并提示原因，点数退回。

---

## 6. R5 前端

| 页面 | 要做 |
|---|---|
| 素材库 | 解析状态并入 AI 侧状态。素材详情展示镜头列表（时间段、转写文字、标签）。「RAG 已连接 · N 条索引」改用真实数字（可取 `GET /ai/assets/{uid}` 的 chunks 数之和，或你们自己计数） |
| 素材检索 | 命中结果显示「素材名 + 第 x–y 秒 + 命中文字」，点开定位播放；结果可以拖进分镜 |
| 规划 / 分镜 | 每个分镜可选「指定镜头」或「自动匹配」，分别对应 `chunk_id` / `asset_uid` 或 `query` |
| 生产 | 进度条用 AI 侧真实 `progress`；失败时显示 `E5010` 的 `message`（已是中文，可直接展示） |
| 成品 / 分发 | 「出片凭证」按钮：展示 `manifest` 里的素材清单、授权、标识信息，可下载 JSON |
| 全局 | 重新部署后，旧页面加载已删除的旧脚本块会失败，用户只能手动刷新。我们推测这就是「用一会儿要刷新」的原因（**未证实**）。建议在 router 的 `onError` 里捕获 chunk 加载失败，自动 `location.reload()` 一次 |

---

## 7. R6 批量变体出片（MVP 后）

在生产页加「一次出 N 条」：一份脚本，每个分镜给几个候选镜头（或自动检索前几个）、几句候选文案，再给几套 BGM，AI 侧挑 N 条**彼此差异最大**的组合。接口是 `POST /ai/edit-batches`，说明见 `sparkrise-integration.md` §4.5。

关键是**存下每条变体的 `factors`**，即每个分镜用了哪个镜头、哪句文案、哪套 BGM，和这条内容的发布、投放数据关联起来。数据回流后才能回答「哪个开头完播率高」，下一轮规划就有依据。这是我们和 Kuaizi「一次剪 1000 条」拉开差距的地方，所以数据回流表设计时请预留 `variant_factors`（JSON）字段。

---

## 8. 需要你确认 / 拍板的问题

1. **MVP 授权从哪里来？** 建议在上传素材时加一个勾选「我确认拥有该素材的商用授权」（可选填有效期和限定渠道），勾选后传 `license = {license_id: "self-<asset_id>", scope: "commercial", ...}`，不勾选不传。没有授权，素材检索不到、也进不了成片。是否同意？
2. **`asset_version_id ↔ asset_uid` 映射存哪里？** 需不需要改 DDL？若不想改表，可以用 `asset_stage_cache` 之类的扩展位，你定。
3. **`AS-15` 的 `SearchHitView` 加 `chunk_id/kind/start_ts/end_ts/text`**：这是对 `03` 契约的修改，需要你在你们的文档体系里登记。
4. **配音（TTS）用谁？** AI 侧目前不提供 TTS。可以由你们调百炼 CosyVoice，或豆包语音（另一条线已开通火山方舟）生成音频，再以 `source_url` 传给我们。MVP 只做「原声保留 + BGM」行不行？
5. **封面**：AI 侧暂不出封面，`cover_key` 为空。MVP 用成片首帧可以吗？需要的话我们加一个 `cover` 产物。
6. **部署机器**：渲染和转写都吃 CPU（实测参考：6 秒 1080×1920 成片在我们的开发沙箱渲染约 2.5 秒；生产机器请联调时实测）。brandvault 和 web 放同一台机器，还是放到媒体任务机？`24` 要求生产 Web 与重任务分机。

---

## 9. 联系与联调

- 联调环境：R1 部署完成后在群里说一声，我们一起跑 §3、§5 的验收用例。
- 接口问题以 `docs/openapi.json` 为准；文档与代码不一致时以代码为准，同时告诉我们修文档。
- AI 侧变更会同步更新 `sparkrise-integration.md`，并在群里说明变更点。
