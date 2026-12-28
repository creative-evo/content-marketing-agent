# 怎么调用 brandvault AI 服务（给 SparkRise / 联调方）

> 2026-12-28 · 服务地址 **https://47.103.201.248** · Docker 部署（nginx + brandvault 两个容器）
> 字段的权威定义在 `docs/openapi.json`；本文只写「怎么调通」。SparkRise 侧现成的客户端是 `sparkrise/common/providers/brandvault.py`（B00–B12 已联调通过）。

## 1. 接入三件事

| 项 | 值 |
|---|---|
| Base URL | `https://47.103.201.248`（SparkRise 配 `SPARKRISE_BRANDVAULT_BASE_URL`） |
| 鉴权 | 每个 `/ai/*` 请求带 `Authorization: Bearer <令牌>`。令牌只在服务器 `/etc/brandvault/secrets/brandvault_api_token` 里，**线下单独给，不发群** |
| 证书 | 目前是自签证书（CN/IP = 47.103.201.248）。httpx 默认会校验证书，二选一：① 把 `server.crt` **追加**到系统 CA 包后再用（`cat $(python -c "import certifi;print(certifi.where())") server.crt > ca-bundle.pem`，`SSL_CERT_FILE=ca-bundle.pem`）；**不要让 `SSL_CERT_FILE` 只指向 server.crt**——那会替换掉全部系统 CA，成片 307 跳到 OSS 时证书校验失败（表现为「成片下载失败（ConnectError）」）；② 换域名 + 正式证书（推荐上线前做） |

公网只开放 `/ai/*` 和 `/healthz`，`/docs`、`/openapi.json` 不对外。

```bash
TOKEN=...   # 线下拿到的令牌
curl --cacert server.crt https://47.103.201.248/healthz
curl --cacert server.crt -H "Authorization: Bearer $TOKEN" https://47.103.201.248/ai/tasks/xxx   # 404 = 鉴权通过
```

## 2. 统一约定

- **请求 / 响应都是 JSON**，素材文件不走请求体：要么给 `source_url`（预签名 GET），要么已经在本服务对象存储里。
- **错误体**：`{"error_code": "E50xx", "message": "中文，可直接给用户看", "retryable": true|false}`

| HTTP | error_code | 含义 | 调用方怎么做 |
|---|---|---|---|
| 400 | E5001 | 参数不合法（字段校验、URL 不在白名单） | 改请求，不要重试 |
| 401 | E5008 | 令牌错 | 修配置 |
| 404 | E5002 | 资源不存在（品牌 / 任务 / 素材） | 不重试 |
| 409 | E5003 | 同 `request_id` 但请求内容不同 / 状态不允许 | 换 request_id 或先查状态 |
| 422 | E5004 / E5010 | 源文件或对象取不到（预签名过期、对象不存在）；素材不能用于出片（无授权、渠道不符、禁用词） | 不重试，把 message 给用户 |
| 429 | E5011 | AI 短片今日视频预算已用完（按 UTC 自然日，默认 300 万 token） | 不重试，次日或联系管理员调额 |
| 429 | E5012 | AI 短片排队已满（默认同时 6 个） | 稍后重试 |
| 503 | E5006 | 依赖暂时不可用（`retryable` 为 true 时可退避重试；未配方舟 Key 时为 false） | 看 `retryable` |

- **异步任务**：提交返回 202 + ID，之后 GET 轮询（建议 2 秒一次）。终态：入库 / 剪辑是 `done`、`failed`；AI 短片多一个 `needs_human`（门禁或预算停下，等人确认）。
- **幂等**：出片类接口都支持 `request_id`。同一 `brand_id + request_id` 重复提交返回同一个任务；内容不同返回 409。SparkRise 用 `sr-render-<task_id>` 这类可重放的 ID。
- **成片下载**：`GET .../video` 返回 **307**，重定向到 OSS 公网短时效签名 URL（`https://sparkrise-assets.oss-cn-shanghai.aliyuncs.com/brandvault/...`）。跟随重定向时**不要带我们的令牌**。SparkRise 客户端已处理，但必须配好下载前缀（见 §5）。

## 3. 接口一览

| 编号 | 方法 + 路径 | 用途 | 同步/异步 |
|---|---|---|---|
| B00 | `GET /healthz` | 健康检查（不需令牌） | 同步 |
| B01 | `POST /ai/brands` | 新建 / 更新品牌档案（禁用词、色板、语气） | 同步 |
| B02 | `POST /ai/assets/ingest` | 素材入库（镜头切分、ASR、向量） | 202 → B03 |
| B03 | `GET /ai/tasks/{task_id}` | 入库进度 | — |
| B04 | `GET /ai/assets/{asset_uid}` | 素材详情（镜头、授权、合规） | 同步 |
| — | `GET /ai/assets/{asset_uid}/shotcards` | 镜头卡（给脚本生成用的镜头描述） | 同步 |
| B05 | `POST /ai/search` | 镜头级混合检索，返回时间坐标 | 同步 |
| B06 | `POST /ai/compliance/check` | 文案 / 颜色 / logo 规则检查 | 同步 |
| B07 | `POST /ai/edits` | 实拍混剪出片 | 202 → B08 |
| B08 | `GET /ai/edits/{edit_id}` | 出片进度、时间线、出片凭证 | — |
| B09/B10 | `GET /ai/edits/{edit_id}/video`、`/subtitles` | 下载 mp4 / srt | — |
| B11/B12 | `POST /ai/edit-batches`、`GET /ai/edit-batches/{id}` | 批量变体（一次 N 条） | 202 |
| **新** | `POST /ai/studio`、`GET /ai/studio/{job_id}` | **AI 故事短片**（15/30/60 秒，Seedance 2.6 / 2.6 flash） | 202 |
| **新** | `POST /ai/studio/{job_id}/resume` | 门禁确认后继续 / 调高预算继续 | — |
| **新** | `GET /ai/studio/{job_id}/video`、`/keyframes`、`/subtitles` | 下载成片、关键帧拼图、字幕 | — |
| **新** | `POST /ai/briefs/plan`、`GET /ai/briefs/plan/{plan_id}` | 一句话需求 → 多候选脚本 + 审批卡 | 202 |

## 4. 典型调用流程

### 4.1 品牌 → 入库 → 检索

```bash
H="Authorization: Bearer $TOKEN"; B=https://47.103.201.248
curl --cacert server.crt -H "$H" -H 'Content-Type: application/json' $B/ai/brands -d '{
  "brand_id":"brand-001","name":"怪兽出动","slogan":"下班也好好吃饭",
  "tone_tags":["温暖"],"audience":"上班族","banned_words":["最便宜","减脂"],"palette_hex":["#ff8800"]}'

curl --cacert server.crt -H "$H" -H 'Content-Type: application/json' $B/ai/assets/ingest -d '{
  "brand_id":"brand-001",
  "object_key":"sr/t1/a1/v1/clip.mp4",
  "sha256":"<文件 sha256 小写十六进制>",
  "source_url":"https://<公网可达的 MinIO/OSS>/clip.mp4?X-Amz-Signature=...",
  "mime":"video/mp4","tags_manual":["咖喱"],
  "license":{"license_id":"lic-1","scope":"commercial","channels":["douyin"],"valid_until":"2027-12-31"}}'
# → 202 {"task_id":"tsk_...","asset_uid":"ast_<sha256前32位>","deduplicated":false,"status":"queued"}
# 轮询 GET /ai/tasks/{task_id} 到 status=done

curl --cacert server.crt -H "$H" -H 'Content-Type: application/json' $B/ai/search -d '{
  "brand_id":"brand-001","query":"咖喱特写","kind":"shot","channel":"douyin","top_k":10}'
# → {"hits":[{"asset_uid","chunk_id","kind","start_ts","end_ts","text","score","dense_rank","bm25_rank"}...]}
```

**注意**：`license` 不传或不可商用的素材，检索和出片都会被挡（「无授权素材 0 条进成片」）。

### 4.2 实拍混剪出片（SparkRise 的 production.render 已接好）

```json
POST /ai/edits
{"brand_id":"brand-001","request_id":"sr-render-123","channel":"douyin",
 "resolution":"1080x1920","keep_original_audio":true,"burn_captions":true,
 "clips":[{"asset_uid":"ast_...","duration_sec":3,"caption":"宿舍十点"},
          {"query":"咖喱特写","duration_sec":3,"caption":""}]}
```
→ 202 `{"edit_id":"edt_..."}`，轮询 `GET /ai/edits/{edit_id}` 到 `done`，再下载 `/video`、`/subtitles`。`manifest` 是出片凭证（每个来源的 sha256、许可、AI 标识）。

### 4.3 AI 故事短片（新）

```json
POST /ai/studio
{"brand_id":"brand-001","request_id":"sr-studio-001",
 "topic":"学生党宿舍的一顿热饭",
 "product_doc_text":"产品资料纯文本：规格、卖点、禁用词、免责说明……",
 "packshot_url":"https://<公网可达>/pack.png?X-Amz-Signature=...",
 "ref_urls":["https://<公网可达>/kol.mp4?X-Amz-Signature=..."],
 "duration_sec":30,
 "resolution":"720p",
 "video_model":"seedance-2.6-flash",
 "max_video_tokens":250000,
 "extra":"目标人群：住校大学生；平台：抖音",
 "stop_after":"keyframes"}
```

| 字段 | 说明 |
|---|---|
| `packshot_url` / `packshot_object_key` | 真实包装图，二选一。AI 不重绘包装，包装只用这张图合成 |
| `ref_urls` / `ref_object_keys` | 可选，达人 / 自有实拍参考视频，合计 ≤3 |
| `duration_sec` | 15 / 30 / 60 |
| `video_model` | `seedance-2.6`（默认）或 `seedance-2.6-flash` |
| `max_video_tokens` | **视频硬预算**（上限 200 万）。预计超出就在生成视频前停下（`needs_human`），不提交视频任务。脚本、关键帧、配音的费用不在此预算内（单条约几千到几万 token） |
| `stop_after` | 人工门禁，建议 `keyframes`：先看关键帧（只花文本和生图的钱，不花视频钱），满意再 `POST /ai/studio/{job_id}/resume` 继续 |

响应关键字段：`status`（queued / running / needs_human / done / failed）、`stage`、`progress`、`estimated_video_tokens`、`spent_video_tokens`、`needs_human`（原因）、`qa`（质检结论，成片仍需人工终审）、`output.*_object_key`、`manifest`。

```bash
# 看关键帧 → 继续出片。resume 可带 max_video_tokens 调整预算：已审过的脚本和关键帧保留不重做；
# 新预算装不下原脚本时会停在 needs_human，不会自动重写。调高的预算计入今日额度。
curl --cacert server.crt -H "$H" -o kf.jpg $B/ai/studio/$JOB/keyframes
curl --cacert server.crt -H "$H" -H 'Content-Type: application/json' $B/ai/studio/$JOB/resume -d '{"stop_after":null}'
curl --cacert server.crt -H "$H" -o final.mp4 $B/ai/studio/$JOB/video
```

耗时参考（720p）：15 秒版约 3–5 分钟，60 秒版约 8–12 分钟。中断后 `resume` 会续跑，已付费的步骤不重复付费。

几种 `needs_human` 怎么处理：
- 停在门禁（`stage` = 你给的 `stop_after`）→ 人看完后 `resume`。
- 预算不足（`needs_human` 写明还差多少）→ `resume` 带更大的 `max_video_tokens`。
- 脚本多轮修改仍未过校验（`script_problems` 非空）→ 目前接口改不了脚本，换个 `topic`/`extra` 重新提交，或找 AI 侧人工改。
- 成片已出但质检没过（`stage`=`done`、`qa.passed`=false）→ `/video` 可下载，需人工决定是否采用。
- 同一 `request_id` 重提时，预签名 URL 只比较路径（签名参数不算），所以 URL 过期后重新签名、原样重提即可重试失败任务。

### 4.4 脚本规划（新）

```json
POST /ai/briefs/plan
{"brand_id":"brand-001","brief":"住校大学生晚自习后 10 分钟吃上热饭，评论区领券",
 "n":3,"platform":"douyin","duration_sec":30}
```
→ 202 `{"plan_id":...}`，轮询到 `done`，返回 `card`（审批卡：guardrails、素材库存、rubric、推荐候选）和 `candidates[]`（title / text / angle / verdict / score / failed）。

## 5. SparkRise 侧要做的

1. **已有（B00–B12）**：`BrandvaultClient` 与渲染适配器已和本服务联调通过（2026-12-28，16/16，脚本 `scripts/sparkrise_contract_e2e.py`）。只需配 Base URL、令牌、证书信任。
2. **素材链接**：2026-12-28 起双方都用阿里云 OSS（cn-shanghai）。`source_url` 用 `presign_get_internal` 签内网地址即可（本服务在同地域，内网可达）；`sparkrise-assets / sparkrise-artifacts / sparkrise-public` 三个桶的内网、公网主机都已在白名单。签名时就定好最终主机，不要签完再替换（会 `SignatureDoesNotMatch`）。
2a. **成片下载前缀（必配）**：`SPARKRISE_BRANDVAULT_DOWNLOAD_PREFIX=https://sparkrise-assets.oss-cn-shanghai.aliyuncs.com/brandvault/`。不配的话，客户端会把 307 重定向当成「未获准的成片下载地址」拒绝，所有出片都会失败。
3. **新接口 `/ai/studio`、`/ai/briefs/plan`**：`BrandvaultClient` 还没有对应方法，按 §4.3 / §4.4 加 `submit_studio / get_studio / resume_studio / download_studio_video`、`submit_plan / get_plan` 即可，错误分类沿用现有 `_parse`。

## 6. 运维（我们这边）

```bash
ssh root@47.103.201.248
cd /opt/brandvault/deploy/server
docker compose ps                     # 两个容器：brandvault（healthy）+ nginx
docker compose logs -f brandvault     # 日志
docker compose build && docker compose up -d   # 升级（代码用 git archive 打包上传到 /opt/brandvault）
```
数据在 `/srv/brandvault/data`（SQLite、短片工作目录）；素材与成片在 OSS `sparkrise-assets` 桶的 `brandvault/` 前缀下；密钥在 `/etc/brandvault/secrets/`（含 BrandVault 专用的 OSS AccessKey，0400，只读挂进容器），都不在镜像和仓库里。
