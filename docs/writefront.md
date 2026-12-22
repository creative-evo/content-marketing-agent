# 写前层：创意基因 genes + 动态 rubric（阶段 2 第一块）

> 2026-12-22 · 对应第二轮调研 `creative-agent-deep-dive-v2-2026-12.md` 阶段 2
> 代码：`brandvault/genes.py`、`brandvault/rubric.py`（均零依赖、不调用 LLM）· 测试：`tests/test_genes_rubric.py`（6 项）

## 创意基因 genes.py

来源：CutAgent（arXiv 2611.22418）的 GeneAgent——先把品牌/商品/可用素材翻译成可复用的创意基因，再写脚本。

`build_genes(brand, assets, chunks)` 输出：

- `brand`：品牌识别与调性（name / slogan / tone_tags / audience）
- `guardrails`：合规禁区（banned_words）+ 视觉约束（palette_hex / fonts）
- `inventory`：库存事实——素材数、类型分布、总时长、镜头数、口播覆盖率、高频标签
- `narrative_units`：四类叙事单元骨架 `hook / pain / proof / cta`（候选由生成步骤填充）
- `open_questions`：库存缺口（素材库为空 / 镜头没有口播 / 没有视频镜头）

## 动态 rubric rubric.py

来源：WritingBench（arXiv 2503.05244）按 brief 现场生成评分标准；2612.00597 固定词表不自造术语。

- `build_rubric(brief, brand, platform=, duration_sec=)` → 评分项列表 `{id, question, weight, kind, check}`
  - `hard`（确定性可判、违反即拦）：禁用词、CTA、brief 关键词覆盖、前 3 秒 hook、平台标题/正文字数（小红书 20/1000、抖音 55、视频号 16/1000、公众号 64、B 站 80）
  - `soft`（留 LLM judge / 人工）：卖点是否有素材证据、语气是否符合调性
- `evaluate(text, rubric, brand, title=)` → `{verdict: pass|fail, score, items:[{id,result,detail}]}`
  - 任一 hard 项 fail → verdict=fail；score = 已判定项按 weight 的通过率；soft 项为 unknown 不计分

## 用法

```python
from brandvault.genes import build_genes
from brandvault.rubric import build_rubric, evaluate

genes = build_genes(brand, assets, chunks)
rubric = build_rubric("给通勤白领推冷萃咖啡，突出低因", brand, platform="xiaohongshu", duration_sec=15)
out = evaluate(draft_text, rubric, brand, title=title)
```

## 阶段 2b：plan.py（brief → 调研提纲 → 大纲 → 多候选 → 审批卡）

`brandvault/plan.py`（零依赖，LLM 通过注入的 `client.chat(prompt, system=, max_tokens=, temperature=)` 调用；真实环境用 `brandvault_adapters.ark.ArkClient`，测试用假 client）：

- `research_angles(brief, genes)` → 3 个 persona（目标用户 / 平台算法 / 竞品）× 3 个问题 + 证据提示（STORM 写前调研的本地化）
- `build_outline(brief, genes, angles)` → hook / pain / proof / cta 四段大纲（每段给 hint + avoid，不是文案）
- `write_candidates(client, brief, genes, rubric, brand=, n=3, platform=, duration_sec=)` → 调 LLM 出 n 条**角度不同**的候选（Creative-MAD 防趋同），逐条跑 rubric 初评；硬项 fail 的回喂修改（最多 max_rounds 轮）
- `approval_card(...)` → 脚本审批卡：brief / 品牌与 guardrails / 库存摘要 / rubric 清单 / 候选 verdict+score+失败项 / recommended / shots（授权状态由调用方传入）
- `plan_brief(client, brief, brand, assets, chunks, ...)` → 端到端入口；CLI：`python -m brandvault.cli plan --db vault.db --brand-id b1 --brief "…" --n 3 --platform xiaohongshu --duration 15`（需 ARK_API_KEY）

测试：`tests/test_plan.py` 6 项（假 client：成功 / 修复轮 / 坏 JSON 重试 / 端到端）。

## 下一步（阶段 2 未完部分）

- `POST /ai/briefs/plan` API 端点（等依赖环境可跑测试时补，pydantic 包装 + AsyncExecutor 后台任务）
- **审批 diff 落库**：审批卡的接受/拒绝/修改（before/after/reason/actor）存结构化表 → 阶段 4 的 DPO/playbook 训练数据
- ~~真实方舟 key 跑一次 cli plan 联调~~ —— 2026-12-22 已跑通，证据 `docs/evidence/plan-live-2026-12-22.json`（2 候选中 2 pass，recommended=c1；豆包 seed-2-2-turbo）
- VLM 打标回填 genes 的 narrative_units / shotcard 的 made~

## 已知限制
- `_brief_keywords` 用 2-gram 滑窗抽词，中文长词会带少量噪声（如「勤白」「领推」）；影响的是 rubric 问题文案的展示，不影响拦截逻辑。后续可换轻量分词或词典白名单。
