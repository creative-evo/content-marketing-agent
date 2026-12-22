# 镜头卡 shotcard（阶段 1）

> 2026-12-22 · 对应第二轮调研 `creative-agent-deep-dive-v2-2026-12.md` 阶段 1
> 代码：`brandvault/shotcard.py`（零依赖）· 测试：`tests/test_shotcard.py`（7 项）

## 是什么

把一条素材的 shot 检索单元渲染成 **token 预算化的镜头卡**，供下游脚本/混剪 Agent 读取。结构借鉴 rea-video（JuneYaooo/rea-video，20.9k★，Apache-2.0）的 `VIDEO.md` 四层：

| 层 | 文件 | 内容 |
|---|---|---|
| L0 | `SHOTS.md` | front matter（source sha256 / shots 数 / confidence / readers / open_questions / tokens~）+ 文件地图，约 150 token |
| L2 | `timeline.md` | 每镜一行，固定 key 顺序：`seen \| tags~ \| act \| layer \| camera \| transition \| overlay \| made~ \| material~ \| remake \| flag` |
| L3 | `shots/NNN.md` | 单镜详情：看到什么（实测）/ 推断与依据 / 复刻提示 |

## 三条约定（与 rea-video 一致）

1. **带 `~` 的字段是推断，不带的是实测**：时间坐标、ASR 文本是测量值；标签、`made~`（制作方式）、`material~`（可复用性）是推断，当前无 VLM/测量信号时固定「未定」。
2. **每份文件头写 `~tokens`**，Agent 先看 L0 地图再决定要不要打开正文。
3. **`flag: 待确认`**：无文本无标签的镜头要人工或 VLM 复核，不硬拍板；`readers` 记录谁下的结论。

## 用法

```bash
python -m brandvault.cli shotcards --db vault.db --asset ast_xxx --out ./deck
```

或在代码里：

```python
from brandvault import build_deck, render_deck, write_deck
cards = build_deck(asset, store.chunks(asset_uid=asset.asset_uid))
files = render_deck(asset, cards, readers=["tools"], confidence=0.8)
write_deck("./deck", files)
```

## 下一步（阶段 1 未完部分）

- VLM 打标写回 `made~` / `material~`（确定性测量 + VLM 0.7 权重融合、冲突标 `disputed` 靠 `flag`）。
- ~~把 SHOTS.md 接到详情~~（已加 `GET /ai/assets/{asset_uid}/shotcards`，返回 {asset_uid, shots, files}）和脚本生成（阶段 2）的上下文入口。
- 200 条真实素材基线：镜头边界 recall ≥95%、每镜卡片 token 中位数。
