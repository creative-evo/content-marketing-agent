"""策划：产品文档 → 产品事实与合规边界；参考视频 → 可用片段与风险；主题 → 分镜脚本（校验不过就回喂修改）。

模型只负责「写」，判断交给 spec.validate_script 这类确定性门禁；门禁报的错原样回喂给模型改，最多 N 轮。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import zipfile
from typing import Any

from .spec import DurationProfile, ProductFacts, Script, hits_forbidden, script_schema_hint, validate_script

# --------------------------------------------------------------------------- 读文档


def read_document(path: str) -> str:
    """md / txt 原样读；docx 用标准库解压取正文（表格单元格按行拼接）。"""
    if path.lower().endswith(".docx"):
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", errors="replace")
        xml = re.sub(r"</w:p>", "\n", xml)
        xml = re.sub(r"</w:tc>", " | ", xml)
        text = re.sub(r"<[^>]+>", "", xml)
        for a, b in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'")):
            text = text.replace(a, b)
        return re.sub(r"\n{3,}", "\n\n", text).strip()
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


FACTS_SYSTEM = """你是食品 / 消费品营销合规专员。只依据用户给的产品资料，抽取可用于短视频的事实与合规边界，输出 JSON。
规则：
- allowed_claims：资料明确允许、可以直接上屏的卖点短句（每条 ≤14 字，逐项写，如「0防腐剂」「每包约32千卡」），不要自己编；
- forbidden_terms：资料里禁止或需要谨慎的说法、功效暗示、绝对化用语（如「低钠」「减脂」「0添加」「正宗」「最」），
  也包括资料没授权但电商标题里常见的夸大说法；
- disclaimer：如果某个数据容易被误解（如热量只指酱料），写一句结尾小字说明；
- cta：结尾引导语（如「搜索「XX」」），渠道不确定就只写品牌产品名；
- 只输出 JSON，不要解释。"""


def extract_facts(client, doc_text: str, max_chars: int = 18000) -> ProductFacts:
    schema = {"product_name": "", "brand": "", "allowed_claims": [], "forbidden_terms": [], "facts": [],
              "audiences": [], "cta": "", "disclaimer": ""}
    d = client.chat_json(f"产品资料：\n{doc_text[:max_chars]}\n\n按这个 JSON 结构输出：{json.dumps(schema, ensure_ascii=False)}",
                         system=FACTS_SYSTEM, max_tokens=3000, temperature=0.1)
    return ProductFacts.from_dict(d)


# --------------------------------------------------------------------------- 看参考视频

REF_SYSTEM = """你是短视频剪辑师兼合规审核。看这条品牌达人视频，找出可以剪进品牌片的真实镜头，并指出风险。只输出 JSON。"""


def proxy_video(src: str, out: str, width: int = 360, fps: int = 4, max_sec: float = 120.0) -> str:
    """评审 / 分析用的小样：缩小分辨率、降帧率、去音轨，几 MB 就能整段送给多模态模型。"""
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-t", str(max_sec), "-i", src,
                    "-vf", f"scale={width}:-2,fps={fps}", "-an", "-c:v", "libx264", "-crf", "32",
                    "-preset", "veryfast", out], check=True, timeout=600)
    return out


def analyze_reference(client, video_path: str, facts: ProductFacts, workdir: str) -> dict[str, Any]:
    tag = hashlib.sha256(os.path.abspath(video_path).encode()).hexdigest()[:10]  # 不同目录同名文件不互相覆盖
    proxy = proxy_video(video_path, os.path.join(workdir, f"ref_{tag}.proxy.mp4"))
    src_dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                    video_path], capture_output=True, text=True, timeout=60).stdout.strip() or 0)
    ask = (
        "逐段看完这条视频，输出 JSON：\n"
        '{"summary":"一句话","hook":"开头3秒用了什么手法","watermark":是否有平台或博主版权水印(true/false),'
        '"burned_subtitles":是否有烧进画面的字幕(true/false),"subtitle_position":"字幕主要在画面 top/middle/bottom",'
        '"subtitle_texts":["画面里出现过的字幕原文"],'
        '"segments":[{"start":秒,"end":秒,"desc":"画面内容","shows_package":是否清楚出现真实包装,'
        '"has_face":是否出现人脸,"subtitle":"该段字幕原文"}]}\n'
        "segments 只列 2–6 秒、画面干净、最能体现产品真实使用的片段（如撕包、挤酱入锅、举起包装、出锅），最多 6 个，时间尽量精确到 0.5 秒。\n"
        f"以下说法属于违规，出现在字幕里要原文列出：{'、'.join(facts.forbidden_terms) or '无'}"
    )
    d = client.chat_json([client.video_part(proxy), {"type": "text", "text": ask}], system=REF_SYSTEM,
                         max_tokens=3000, temperature=0.1)
    if not isinstance(d, dict):
        raise ValueError("参考视频分析结果不是 JSON 对象")
    pos = str(d.get("subtitle_position") or "bottom").lower()
    pos = pos if pos in ("top", "middle", "bottom") else "bottom"
    segs = []
    for s in d.get("segments") or []:
        if not isinstance(s, dict):
            continue
        try:
            a, b = float(s["start"]), min(float(s["end"]), src_dur - 0.1) if src_dur else float(s["end"])
        except (KeyError, TypeError, ValueError):
            continue
        sub = str(s.get("subtitle") or "")
        bad = [w for w in facts.forbidden_terms if hits_forbidden(sub, w)]
        # 字幕在画面中部裁不掉：带字幕的片段不用
        mid_sub = pos == "middle" and bool(sub.strip())
        if b - a >= 1.0 and not s.get("has_face") and not bad and not mid_sub:
            segs.append({"start": a, "end": b, "desc": s.get("desc", ""), "shows_package": bool(s.get("shows_package"))})
    risks = [w for w in facts.forbidden_terms if any(hits_forbidden(str(t), w) for t in d.get("subtitle_texts") or [])]
    usable = not d.get("watermark")  # 有版权水印的整条不用
    return {"path": video_path, "summary": d.get("summary", ""), "hook": d.get("hook", ""),
            "watermark": bool(d.get("watermark")), "burned_subtitles": bool(d.get("burned_subtitles")),
            "subtitle_position": pos if d.get("burned_subtitles") else None,
            "compliance_risks": risks, "usable": usable, "usable_segments": segs if usable else []}


def align_real_start(client, src: str, start: float, end: float, action: str, workdir: str,
                     step: float = 0.5, max_frames: int = 16, seg_lo: float | None = None,
                     seg_hi: float | None = None) -> float:
    """参考视频分析给的是粗时间（2026-12-21：片段起点早了，先出现倒椰浆、后才挤酱，旁白却说「酱挤进去」）。
    在 [start-1, end+3] 每 0.5 秒取一帧，让模型指出动作清楚出现的第一帧，返回新的起点（不改片段长度）。"""
    dur_src = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src],
                                   capture_output=True, text=True, timeout=60).stdout.strip() or 0)
    length = end - start
    if not action.strip():
        return start  # 没有要找的动作就别让模型随便挑一帧
    # 只在已审核可用片段内移动（seg_lo / seg_hi 由调用方给；默认 ±0.3s），不能挪到没审过合规的画面上
    lo = max(0.0, seg_lo if seg_lo is not None else start - 0.3)
    hi = (seg_hi if seg_hi is not None else end + 0.3) - length
    if dur_src:
        hi = min(hi, dur_src - length - 0.05)
    if hi <= lo:
        return start
    times = [round(lo + k * step, 2) for k in range(max_frames) if lo + k * step <= hi + length]
    if len(times) < 2:
        return start
    parts: list[dict] = []
    for k, t in enumerate(times):
        img = os.path.join(workdir, f"align_{hashlib.sha256(src.encode()).hexdigest()[:8]}_{t:.2f}.jpg")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1",
                        "-vf", "scale=240:-2", img], check=True, timeout=60)
        parts += [{"type": "text", "text": f"帧{k}（{t:.1f}s）"}, client.image_part(img)]
    ask = (f"以上是一段视频按时间顺序的截图。要找的画面：「{action}」。哪一帧开始，这个动作清楚地出现在画面里？"
           '只输出 JSON：{"frame": 帧序号，找不到填 -1}')
    try:
        d = client.chat_json(parts + [{"type": "text", "text": ask}], max_tokens=100, temperature=0.0)
        k = int(d.get("frame", -1)) if isinstance(d, dict) else -1
    except Exception:  # noqa: BLE001 — 对齐失败就用原起点
        return start
    if not (0 <= k < len(times)):
        return start
    return round(min(max(lo, times[k] - 0.2), hi), 2)


# --------------------------------------------------------------------------- 写脚本

SCRIPT_SYSTEM = """你是获奖的短视频导演，擅长有故事、有品质、能带货的 9:16 美食 / 消费品短片。按要求输出分镜 JSON，不要解释。

必须遵守的手法（来自真实出片复盘与达人爆款规律）：
1. 开头 3–4 秒是钩子：最馋 / 最有冲突的成品特写（如溏心蛋流心、酱汁淋下），配片名，不要先铺垫。
2. 有一个具体的人和处境（如加班到深夜回家），情绪曲线：疲惫/困境 → 发现产品 → 制作过程的治愈感 → 满足 → 品牌收尾。
3. 有一个灵动的记忆点，和品牌名或产品个性呼应（如蒸汽短暂化成一只小怪兽眨眨眼）。只用一次，别喧宾夺主。
   特效要克制：写明「半透明、由蒸汽构成、轮廓若隐若现、只持续约 1 秒」，不要写成实体 / 毛绒 / 卡通形象
   （实测写得不克制时生成出白色毛绒玩偶，评审判为合成感明显）。
4. 人物只拍手部、背影、侧后方，不拍清晰正脸（平台会拒绝写实人脸首帧）。
5. AI 镜头（type=ai）只拍食物、手、环境、氛围；**绝不出现包装、logo、文字**。真实包装只能通过 packshot（实拍包装合成卡，
   claims 逐字取自 allowed_claims，最多 3 条）、endcard、或 real（从参考视频里剪的真实片段）出现。
6. 有可用的参考视频片段时，插 1–2 个 real 镜头（优先撕包挤酱、举起包装这类有真实包装的），且只取自同一个参考视频
   （不同达人的厨房混在一起会出戏）；主场景仍由 ai / still 镜头构建。
7. 旁白像自言自语，短句，口语，讲人物的处境、动作和感受（「终于下班了」「这一天，值了」），**不是卖点清单**：
   全片最多 2 句旁白提到卖点，且只用 allowed_claims 原话；其余卖点交给 packshot 上屏。
   字数上限 = (镜头秒数 - 0.7) × 2.8（实测配音语速），例如 4 秒镜头最多 9 字、5 秒最多 12 字；有的镜头可以没有旁白，留白也是节奏。
   caption 一般留空（自动用旁白）；不要把免责说明写进 caption。endcard 的 headline 写品牌口号，不要写「搜索…」（cta 会自动显示）。
   endcard 旁白只说「品牌名 + 一句口号」，按同一公式算（5.5 秒最多 13 字）；免责说明 disclaimer 只上屏、不口播。
8. keyframe_prompt 写成摄影提示词：主体、构图、光线、质感，结尾固定加「，电影级画面，日系生活电影质感，35mm胶片颗粒，浅景深，竖构图，
   真实摄影，画面中不要出现任何文字、logo和品牌标识」；同一口锅 / 同一张桌的连续镜头用 ref_shot 指向前一个镜头保持一致。
   keyframe_prompt 只写动作开始前的第一帧静止画面；蒸汽变形、酱汁淋下、蛋黄流出这类过程和特效只写在 motion_prompt。
9. motion_prompt 写镜头运动 + 主体动作 + 环境音（如「镜头缓慢推近……环境音：煎炸滋滋声」），一镜一件事。
10. 成本纪律（视频按秒计费）：只有需要真实运动的画面（倒、切、流心、蒸汽、翻炒、人物动作）才用 type=ai，时长 4–6 秒整数；
    氛围空镜、成品展示、处境交代这类静态画面用 type=still（关键帧 + 缓推运镜，2.5–5 秒，只要 keyframe_prompt）；
    全片 ai 镜头合计不超过 30 秒，ai 镜头数不超过 5 个。
11. 总时长 45–65 秒；8–12 个镜头；最后一个是 endcard。"""
DEFAULT_RULES_TAIL = "全片 ai 镜头合计不超过 30 秒，ai 镜头数不超过 5 个。\n11. 总时长 45–65 秒；8–12 个镜头；最后一个是 endcard。"


def script_system(profile: DurationProfile | None = None) -> str:
    """按时长档位替换第 10 条末尾与第 11 条；短片另加一句结构提示（范例是 1 分钟版，别照搬镜头数）。"""
    if profile is None:
        return SCRIPT_SYSTEM
    out = SCRIPT_SYSTEM.replace(DEFAULT_RULES_TAIL, profile.prompt_rules())
    if profile.target < 45:
        out += (f"\n12. 这是 {profile.target} 秒短版：范例是 1 分钟版，只学手法，不要照搬镜头数。"
                "保留「钩子 → 处境一句话 → 产品出场（packshot）→ 结尾卡」主干；人物处境用 1 个镜头交代，"
                "制作过程挑最馋的 1 个瞬间；每个镜头的旁白更短，可以有镜头不配旁白。")
    return out

EXAMPLE = {
    "title": "九点半的咖喱", "subtitle": "一个人的深夜，也值得好好吃饭",
    "logline": "加班到九点半的女孩，冰箱只剩几样食材，一包咖喱酱十几分钟给自己做了一碗热咖喱饭。",
    "character": "25岁左右的中国女生，齐肩黑色短发，米色风衣内搭白色针织衫",
    "voice_prompt": "二十多岁中国女生温柔、松弛、略带疲惫又治愈的声音，纪录片式旁白，语速舒缓，像在自言自语",
    "bgm_prompt": "温暖治愈的日系生活电影配乐，钢琴加木吉他和轻柔弦乐，前段安静略孤独，中段明亮灵动，结尾温柔收束",
    "shots": [
        {"id": "s01", "type": "ai", "duration": 4, "voiceover": "",
         "keyframe_prompt": "俯拍美食摄影，浅米色陶瓷深盘里热米饭配金黄日式咖喱、焦香鸡腿、南瓜、西兰花、莲藕片，一颗切开的溏心蛋，台灯侧光……画面中不要出现任何文字、logo和品牌标识",
         "motion_prompt": "木勺缓缓切开溏心蛋，橙红蛋黄流出与咖喱交融，热气升起，镜头缓慢下推。环境音：安静室内"},
        {"id": "s02", "type": "still", "duration": 4, "voiceover": "九点半，终于下班了。", "use_character": True,
         "keyframe_prompt": "雨夜城市街道，主角撑透明雨伞走在积水倒映霓虹的人行道上，人物较小、背影……画面中不要出现任何文字、logo和品牌标识"},
        {"id": "s04", "type": "packshot", "duration": 4.5, "claims": ["50g 独立包装", "每包约 32 千卡"],
         "voiceover": "好在，还有它。"},
        {"id": "s05", "type": "real", "source": "ref1", "start": 13.0, "end": 16.6, "duration": 3.6, "voiceover": ""},
        {"id": "s07", "type": "ai", "duration": 6, "ref_shot": "s06",
         "voiceover": "倒进酱，香气一下就醒了。",
         "keyframe_prompt": "同一口黑色铸铁锅特写，浓稠金黄的咖喱酱从上方淋入，落在煎黄的鸡腿和南瓜上……画面中不要出现任何文字、logo和品牌标识",
         "motion_prompt": "酱汁淋入锅中，升起的蒸汽在约 1 秒内聚成一只半透明、由蒸汽构成、轮廓若隐若现的圆滚滚小怪兽，眨一下眼就散回普通热气，镜头缓慢上摇。环境音：咕嘟声"},
        {"id": "s11", "type": "endcard", "duration": 5.5, "headline": "下班再晚也好好吃饭",
         "voiceover": "怪兽出动，下班也好好吃饭。"},
    ],
}


def _brief(topic: str, facts: ProductFacts, refs: dict[str, dict], extra: str, max_ai_sec: int | None = None) -> str:
    ref_lines = []
    for rid, r in refs.items():
        for s in r.get("usable_segments") or []:
            ref_lines.append(f"- {rid} {s['start']}–{s['end']}s：{s['desc']}{'（含真实包装）' if s.get('shows_package') else ''}")
    return (
        f"主题：{topic}\n{extra}\n"
        + (f"\n预算硬约束：全片 type=ai 的镜头合计不超过 {max_ai_sec} 秒（每个 4–5 秒），只留给最需要真实运动的瞬间；"
           "其余画面用 still / real / packshot。\n" if max_ai_sec is not None else "")
        + f"\n产品事实：\n{json.dumps(facts.__dict__, ensure_ascii=False, indent=1)}\n\n"
        f"可用的真实参考片段（real 镜头只能从这里选，start/end 不能超出）：\n" + ("\n".join(ref_lines) or "（无，不要用 real 镜头）")
        + f"\n\n范例（另一主题的成片分镜节选，只学结构与手法，不要照抄内容和台词）：\n{json.dumps(EXAMPLE, ensure_ascii=False)}"
        + f"\n\n输出格式：\n{script_schema_hint()}"
    )


def write_script(client, topic: str, facts: ProductFacts, refs: dict[str, dict], extra: str = "",
                 max_rounds: int = 4, log: list | None = None, max_ai_sec: int | None = None,
                 profile: DurationProfile | None = None) -> tuple[Script, list[str]]:
    """写脚本 → 机器校验 → 把错误回喂修改。返回（脚本, 最后一轮剩余问题）；剩余问题非空时调用方应停下给人看。"""
    log = log if log is not None else []
    if profile is not None:
        max_ai_sec = profile.max_ai_sec if max_ai_sec is None else min(max_ai_sec, profile.max_ai_sec)
    system = script_system(profile)
    prompt = _brief(topic, facts, refs, extra, max_ai_sec)
    reply = client.chat(prompt, system=system, max_tokens=6000, temperature=0.8)
    from brandvault_adapters.ark import parse_json_reply

    errs: list[str] = ["未解析"]
    script: Script | None = None
    for rnd in range(max_rounds):
        try:
            script = Script.from_dict(parse_json_reply(reply))
            errs = validate_script(script, facts, refs, max_ai_sec=max_ai_sec, profile=profile)
        except (ValueError, TypeError) as exc:
            errs = [f"JSON 无法解析或字段类型不对：{exc}"]
        log.append({"round": rnd + 1, "errors": errs})
        if not errs or rnd == max_rounds - 1:  # 最后一轮不再请求修改（改了也没人校验）
            break
        fix = ("上一版分镜没通过校验，问题如下，逐条修正后输出完整 JSON（不要解释）：\n- " + "\n- ".join(errs)
               + "\n\n上一版：\n" + reply[:12000])
        reply = client.chat(prompt + "\n\n" + fix, system=system, max_tokens=6000, temperature=0.4)
    if script is None:
        raise ValueError("脚本生成失败：" + "；".join(errs))
    return script, errs
