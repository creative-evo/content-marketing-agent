"""分镜规格（Script / Shot）与机器校验。

脚本由文本模型写，**不信任**：每一份都过 ``validate_script``，出错把错误清单回喂给模型改（见 planner）。
校验项都来自 2026-12-21 手工出片时人工把关的点，把「人眼判断」变成「机器门禁」：

- 镜头类型：ai（AI 图生视频，按秒计费）/ still（AI 关键帧 + 缓推运镜，只花一张图的钱）/ real（达人或自有实拍片段）/
  packshot（实拍包装合成卡）/ endcard（结尾卡）。
  **包装只能出现在 packshot / endcard / real 里**——AI 不画品牌文字（产品文档硬规定，模型也画不准）。
- ai 镜头时长 4–20 秒整数（Seedance 限制）；首帧提示词必须声明「不出现文字 / logo」。
- 旁白语速：中文约 4.2 字 / 秒，旁白念不完就会被下一镜截断。
- 包装卡上屏的卖点只能逐字来自 allowed_claims（旁白是自然语言，只查禁用词）；全片文本不能命中 forbidden_terms。
- 开头 3 秒是钩子：第一个镜头必须是 ai 或 real 的画面（三条达人视频的共同规律），不能是包装卡。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from typing import Any

SHOT_TYPES = ("ai", "still", "real", "packshot", "endcard")
VISUAL_GEN = ("ai", "still")   # 需要生成关键帧的镜头；still = 关键帧 + 缓推运镜，不生成视频（省钱）
MAX_AI_SEC = 10
CHARS_PER_SEC = 2.8          # 逐句旁白实测平均 3.0 字/秒（2026-12-21，21 句，1.8–4.1），取保守值
VO_LEAD_SEC = 0.4            # 旁白在镜头开始后多久进
NO_TEXT_MARKERS = ("不要出现任何文字", "不出现文字", "无文字")
SHOT_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")  # 会进文件路径，必须白名单


@dataclasses.dataclass(frozen=True)
class DurationProfile:
    """成片时长档位（2026-12-28 用户要 15s / 30s / 1 分钟三个版本）。

    总时长、镜头数、AI 镜头个数与秒数一起收紧：短片如果照搬 1 分钟的结构，要么塞不下，要么 AI 秒数占比过高、成本不降。
    """
    target: int
    min_total: float
    max_total: float
    min_shots: int
    max_shots: int
    max_ai_shots: int
    max_ai_sec: int

    def prompt_rules(self) -> str:
        return (f"全片 ai 镜头合计不超过 {self.max_ai_sec} 秒，ai 镜头数不超过 {self.max_ai_shots} 个。\n"
                f"11. 总时长 {self.min_total:g}–{self.max_total:g} 秒（目标约 {self.target} 秒）；"
                f"{self.min_shots}–{self.max_shots} 个镜头；最后一个是 endcard。")


DURATION_PROFILES = {
    15: DurationProfile(15, 13.0, 18.0, 3, 5, 2, 10),
    30: DurationProfile(30, 26.0, 35.0, 5, 7, 3, 15),
    60: DurationProfile(60, 45.0, 65.0, 8, 12, 5, 30),
}


def duration_profile(target: int | None) -> DurationProfile | None:
    if target is None:
        return None
    if target not in DURATION_PROFILES:
        raise ValueError(f"时长档位须为 {sorted(DURATION_PROFILES)} 秒之一，现为 {target}")
    return DURATION_PROFILES[target]
MAX_REAL_SEC = 8.0
MAX_CLAIM_VO_SHOTS = 2       # 旁白不是卖点清单：最多 2 句旁白带卖点，其余讲人和感受
MAX_HEADLINE_CHARS = 12      # 结尾卡口号一行放得下，折行会压到引导语
TRANSIENT_WORDS = ("随后", "然后", "短暂", "眨眼", "散开", "聚成", "化成", "渐渐", "慢慢变")  # 时间过程词
MAX_REAL_SHOTS = 2           # 实拍片段来自别人的厨房：多了会和 AI 场景打架（同一故事里出现几间不同的厨房）
# 单字禁用词（如「最」）只拦极限用法；这些常用词组不是宣传用语
BENIGN_COMPOUNDS = ("最后", "最近", "最初", "最终", "最早", "最晚", "最少也")


def hits_forbidden(text: str, term: str) -> bool:
    if not term or term not in (text or ""):
        return False
    if len(term) > 1:
        return True
    cleaned = text
    for b in BENIGN_COMPOUNDS:
        if b.startswith(term):
            cleaned = cleaned.replace(b, "")
    return term in cleaned


def vo_chars(text: str) -> int:
    return len("".join(ch for ch in text if ch.strip() and ch not in "，。、！？…,.!?：:；;“”\"'（）()「」"))


def vo_char_budget(duration: float) -> int:
    return max(0, int((duration - VO_LEAD_SEC - 0.3) * CHARS_PER_SEC))


@dataclasses.dataclass
class ProductFacts:
    product_name: str
    brand: str = ""
    allowed_claims: list[str] = dataclasses.field(default_factory=list)   # 可以上屏 / 口播的卖点原文
    forbidden_terms: list[str] = dataclasses.field(default_factory=list)  # 禁用词（低钠、减脂、0添加……）
    facts: list[str] = dataclasses.field(default_factory=list)            # 其他已确认事实（规格、做法）
    audiences: list[str] = dataclasses.field(default_factory=list)
    cta: str = ""                                                         # 结尾引导语，如「搜索 XX」
    disclaimer: str = ""                                                  # 结尾小字，如「32千卡为每包酱料能量」

    @classmethod
    def from_dict(cls, d: dict) -> "ProductFacts":
        """模型回复不可信：列表字段若给成字符串，按分隔符拆开（否则会把每个字当成一个禁用词）。"""
        out: dict[str, Any] = {}
        for f in dataclasses.fields(cls):
            if f.name not in d:
                continue
            v = d[f.name]
            if f.name in ("allowed_claims", "forbidden_terms", "facts", "audiences"):
                if isinstance(v, str):
                    v = re.split(r"[、,，;；\n]+", v)
                v = [str(x).strip() for x in (v or []) if str(x).strip()]
            else:
                v = "" if v is None else str(v)
            out[f.name] = v
        return cls(**out)


@dataclasses.dataclass
class Shot:
    id: str
    type: str
    duration: float
    voiceover: str = ""
    caption: str | None = None            # 默认 = voiceover
    # ai
    keyframe_prompt: str = ""
    motion_prompt: str = ""
    use_character: bool = False
    ref_shot: str | None = None           # 用另一个镜头的首帧做参考（同一口锅 / 同一张桌）
    # real
    source: str | None = None             # 参考视频 id（refs 里的 key）
    start: float | None = None
    end: float | None = None
    # packshot / endcard
    claims: list[str] = dataclasses.field(default_factory=list)
    headline: str = ""

    @property
    def text(self) -> str:
        return self.caption if self.caption is not None else self.voiceover


@dataclasses.dataclass
class Script:
    title: str
    logline: str
    shots: list[Shot]
    character: str = ""                   # 主角设定（只用于 use_character 的镜头，默认不露正脸）
    voice_prompt: str = ""
    bgm_prompt: str = ""
    subtitle: str = ""                    # 片头副标题

    @property
    def duration(self) -> float:
        return round(sum(s.duration for s in self.shots), 3)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Script":
        shot_names = {f.name for f in dataclasses.fields(Shot)}
        shots = [Shot(**{k: v for k, v in s.items() if k in shot_names}) for s in d.get("shots") or []]
        names = {f.name for f in dataclasses.fields(cls)} - {"shots"}
        return cls(shots=shots, **{k: v for k, v in d.items() if k in names})

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def _all_text(script: Script) -> list[tuple[str, str]]:
    out = [("title", script.title), ("subtitle", script.subtitle)]
    for s in script.shots:
        out += [(f"{s.id}.voiceover", s.voiceover), (f"{s.id}.caption", s.caption or ""),
                (f"{s.id}.headline", s.headline)] + [(f"{s.id}.claim", c) for c in s.claims]
    return out


def validate_script(script: Script, facts: ProductFacts, refs: dict[str, dict] | None = None,
                    min_total: float = 30.0, max_total: float = 90.0, max_ai_sec: int | None = None,
                    profile: DurationProfile | None = None) -> list[str]:
    """返回问题清单（中文、可直接回喂给模型）；空列表 = 通过。

    profile：时长档位；给了就用它的总时长 / 镜头数 / AI 个数与秒数上限（max_ai_sec 取两者较小值）。"""
    refs = refs or {}
    if profile is not None:
        min_total, max_total = profile.min_total, profile.max_total
        max_ai_sec = profile.max_ai_sec if max_ai_sec is None else min(max_ai_sec, profile.max_ai_sec)
    errs: list[str] = []
    if not script.shots:
        return ["shots 为空"]
    ids = [s.id for s in script.shots]
    bad_ids = [i for i in ids if not isinstance(i, str) or not SHOT_ID.match(i)]
    if bad_ids:
        return [f"镜头 id 只能用字母数字下划线短横线（≤32 位）：{bad_ids}"]
    if len(set(ids)) != len(ids):
        errs.append("镜头 id 有重复")
    types = {s.id: s.type for s in script.shots}
    # 先把 real 镜头时长归一成 end-start，再做总时长检查（顺序反了会用模型自报的时长过关）
    for s in script.shots:
        if s.type == "real" and isinstance(s.start, (int, float)) and isinstance(s.end, (int, float)):
            s.duration = round(float(s.end) - float(s.start), 3)
    if not any(s.type in VISUAL_GEN for s in script.shots):
        errs.append("至少要有一个 ai 或 still 镜头（包装卡与结尾卡的背景取自 AI 关键帧）")
    if not (min_total <= script.duration <= max_total):
        errs.append(f"总时长 {script.duration}s 不在 {min_total:.0f}–{max_total:.0f}s 内")
    if script.shots[0].type not in ("ai", "still", "real"):
        errs.append("第一个镜头必须是 ai 或 real 的食欲 / 冲突画面（开头 3 秒钩子），不能是包装卡或结尾卡")
    if not any(s.type == "packshot" for s in script.shots):
        errs.append("至少要有一个 packshot 镜头（实拍包装合成卡），让真实包装清楚出现")
    if script.shots[-1].type != "endcard":
        errs.append("最后一个镜头必须是 endcard（品牌 + 引导语）")
    if any(s.use_character for s in script.shots) and not script.character.strip():
        errs.append("有镜头 use_character=true，但没写 character 主角设定")
    allowed = set(facts.allowed_claims)
    for s in script.shots:
        p = f"镜头 {s.id}"
        if s.type not in SHOT_TYPES:
            errs.append(f"{p}：type 须为 {SHOT_TYPES}")
            continue
        if s.type in VISUAL_GEN:
            if s.type == "ai":
                if float(s.duration) != int(s.duration) or not (4 <= s.duration <= MAX_AI_SEC):
                    errs.append(f"{p}：ai 镜头时长须为 4–{MAX_AI_SEC} 的整数秒（按秒计费；不需要真实运动的画面改用 still），"
                                f"现为 {s.duration}")
                if not s.keyframe_prompt or not s.motion_prompt:
                    errs.append(f"{p}：ai 镜头必须同时有 keyframe_prompt 和 motion_prompt")
            elif not (2.5 <= s.duration <= 8) or not s.keyframe_prompt:
                errs.append(f"{p}：still 镜头要有 keyframe_prompt，时长 2.5–8 秒")
            if not any(m in s.keyframe_prompt for m in NO_TEXT_MARKERS):
                errs.append(f"{p}：keyframe_prompt 必须写明「画面中不要出现任何文字、logo和品牌标识」")
            kf_plain = s.keyframe_prompt.replace("虚化成", "虚化为")  # 「背景虚化成光斑」是摄影用语，不是变化过程（2026-12-28 误报）
            hit_t = [w for w in TRANSIENT_WORDS if w in kf_plain]
            if hit_t:  # 2026-12-21 holdout：蒸汽小怪兽被写进首帧，第一帧就出现，「灵动」时刻没了
                errs.append(f"{p}：keyframe_prompt 只写动作发生前的那一帧静止画面，不要写过程（{'、'.join(hit_t)}）；"
                            "瞬间特效与变化写进 motion_prompt")
            for w in ("包装", "包装袋", "logo", "LOGO", "商标"):
                if w in s.keyframe_prompt.replace("不要出现任何文字、logo和品牌标识", ""):
                    errs.append(f"{p}：AI 镜头不能画包装 / logo（「{w}」），包装只能用 packshot / real 镜头")
                    break
            if s.ref_shot:
                if s.ref_shot not in ids:
                    errs.append(f"{p}：ref_shot {s.ref_shot} 不存在")
                elif types[s.ref_shot] not in VISUAL_GEN:
                    errs.append(f"{p}：ref_shot 只能引用 ai / still 镜头（{s.ref_shot} 是 {types[s.ref_shot]}）")
                elif ids.index(s.ref_shot) >= ids.index(s.id):
                    errs.append(f"{p}：ref_shot 只能引用前面的镜头")
        elif s.type == "real":
            r = refs.get(s.source or "")
            if not r:
                errs.append(f"{p}：real 镜头的 source「{s.source}」不在可用参考视频里")
            elif s.start is None or s.end is None or not (1.0 <= s.end - s.start <= MAX_REAL_SEC):
                errs.append(f"{p}：real 镜头要给 start / end，长度 1–{MAX_REAL_SEC:.0f} 秒")
            else:
                ok = any(seg["start"] - 0.3 <= s.start and s.end <= seg["end"] + 0.3
                         for seg in r.get("usable_segments") or [])
                if not ok:
                    errs.append(f"{p}：{s.source} 的 {s.start}–{s.end}s 不在已审核可用片段内")
        else:
            if not (2.5 <= s.duration <= 8):
                errs.append(f"{p}：{s.type} 时长须在 2.5–8 秒")
            for c in s.claims:
                if c not in allowed:
                    errs.append(f"{p}：卖点「{c}」不在 allowed_claims 里，只能逐字使用允许的卖点")
        if s.voiceover:
            n, budget = vo_chars(s.voiceover), vo_char_budget(s.duration)
            if n > budget:  # 给出确切字数上限，模型才改得准（实测只说「太长」时 3 轮都改不对）
                errs.append(f"{p}：旁白 {n} 字，{s.duration}s 的镜头最多 {budget} 字，改成不超过 {budget} 字（标点不计）")
        if facts.disclaimer and facts.disclaimer[:8] in (s.voiceover or "") + (s.caption or ""):
            errs.append(f"{p}：免责说明只放结尾卡小字，不要写进旁白或字幕")
        if s.caption and vo_chars(s.caption) > 28:
            errs.append(f"{p}：字幕最多 28 字（两行），现 {vo_chars(s.caption)} 字")
        if s.type == "endcard" and vo_chars(s.headline) > MAX_HEADLINE_CHARS:
            errs.append(f"{p}：headline 最多 {MAX_HEADLINE_CHARS} 字（一行），现 {vo_chars(s.headline)} 字")
        if s.type == "endcard" and s.headline and facts.cta and s.headline.strip() == facts.cta.strip():
            errs.append(f"{p}：headline 写品牌口号，不要和引导语 cta 重复（cta 已自动显示）")
    ai_sec = sum(s.duration for s in script.shots if s.type == "ai")
    if profile is not None:
        n_ai = sum(1 for s in script.shots if s.type == "ai")
        if not (profile.min_shots <= len(script.shots) <= profile.max_shots):
            errs.append(f"{profile.target} 秒版要 {profile.min_shots}–{profile.max_shots} 个镜头，现在 {len(script.shots)} 个")
        if n_ai > profile.max_ai_shots:
            errs.append(f"{profile.target} 秒版 ai 镜头最多 {profile.max_ai_shots} 个，现在 {n_ai} 个：其余改成 still")
    if max_ai_sec is not None and ai_sec > max_ai_sec:
        errs.append(f"ai 镜头合计 {ai_sec:g} 秒，超出本片预算允许的 {max_ai_sec} 秒：把不需要真实运动的 ai 镜头改成 still，"
                    "或缩短到 4 秒")
    real = [s for s in script.shots if s.type == "real"]
    if len(real) > MAX_REAL_SHOTS or len({s.source for s in real}) > 1:
        errs.append(f"real 镜头最多 {MAX_REAL_SHOTS} 个且只能来自同一个参考视频（现在 {len(real)} 个，来源 "
                    f"{sorted({str(s.source) for s in real})}）：不同达人的厨房和 AI 场景混在一起会出戏")
    claim_vo = [s.id for s in script.shots
                if s.voiceover and any(c and c.replace(" ", "") in s.voiceover.replace(" ", "") for c in facts.allowed_claims)]
    if len(claim_vo) > MAX_CLAIM_VO_SHOTS:
        errs.append(f"旁白里带卖点的镜头有 {len(claim_vo)} 个（{', '.join(claim_vo)}），最多 {MAX_CLAIM_VO_SHOTS} 个："
                    "其余改成讲人物的处境、动作和感受，卖点交给包装卡上屏")
    for where, text in _all_text(script):
        for w in facts.forbidden_terms:
            if hits_forbidden(text or "", w):
                errs.append(f"{where}：命中禁用词「{w}」")
    return errs


def script_schema_hint() -> str:
    """给模型看的输出格式说明（与 Script.from_dict 对应）。"""
    return json.dumps({
        "title": "片名（≤8字）", "subtitle": "片头副标题（≤16字）", "logline": "一句话故事",
        "character": "主角外形设定（只描述衣着发型身形；画面里只拍手部/背影/侧后方，不拍正脸）",
        "voice_prompt": "旁白音色与情绪描述", "bgm_prompt": "配乐描述（时长约等于全片）",
        "shots": [
            {"id": "s01", "type": "ai", "duration": 4, "voiceover": "", "caption": None,
             "keyframe_prompt": "首帧画面……，画面中不要出现任何文字、logo和品牌标识", "motion_prompt": "镜头运动与动作……",
             "use_character": False, "ref_shot": None},
            {"id": "s02", "type": "still", "duration": 3.5, "voiceover": "",
             "keyframe_prompt": "不需要真实运动的氛围 / 成品画面，……画面中不要出现任何文字、logo和品牌标识"},
            {"id": "s05", "type": "real", "source": "ref1", "start": 13.0, "end": 16.6, "voiceover": "", "duration": 3.6},
            {"id": "s06", "type": "packshot", "duration": 4.5, "claims": ["必须逐字来自 allowed_claims"],
             "voiceover": "好在，还有它。"},
            {"id": "s10", "type": "endcard", "duration": 5.5, "headline": "品牌口号", "voiceover": "品牌名 + 口号"},
        ],
    }, ensure_ascii=False, indent=1)


def load_json(path: str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def dump_json(obj: Any, path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
