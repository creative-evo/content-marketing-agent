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

## 下一步（阶段 2 未完部分）

- `POST /ai/briefs/plan`：genes + rubric + 多 persona 调研 → 大纲 → 3–5 条候选脚本（LLM 走适配器，测试用假方舟）
- **脚本审批卡**：用 rubric + 命中镜头（带授权状态）+ 合规结果拼卡；审批修改 diff 结构化落库（阶段 4 的训练数据）
- VLM 打标回填 genes 的 narrative_units / shotcard 的 made~
