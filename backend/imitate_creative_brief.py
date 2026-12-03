# -*- coding: utf-8 -*-
"""V4.167 · 模仿创作视频：产品简报 / 模仿等级规则 / 创意迁移计划。

三件事都是纯函数，不碰数据库、不调用模型、不提交付费任务：

- E01：把「目标产品简报」与「用户创作要求」归一化并判缺；原片分析只提供创作机制，
  产品事实必须来自简报或既有产品分析，未核实承诺不得从原片迁移。
- E02：把 high/medium/low 从提示词标签变成可验证的保留 / 改变 / 验证规则，
  不满足档位时由确认闸门退回脚本，不只是改 fidelity 字段。
- E03：在 C2 既有结构内写入迁移计划（保留什么、改变什么、如何证明价值、期待什么行动），
  与 A10 的创意假设一一对应，不新增页面与脚本段落。
"""
from __future__ import annotations

import copy
import math
import re
from typing import Optional

FRAMEWORK_VERSION = "imitate-brief/1.1"
LEVELS = ("high", "medium", "low")

# E01：产品身份 + 至少一个主推卖点是「事实充分」的最低门槛。
# 目标人群 / 转化目标缺失记为提醒，不阻断建单；绝不从原片品牌促销反推补齐。
REQUIRED_HINTS = {
    "identity": "请填写产品链接或已有产品分析",
    "selling_points": "请填写至少一个主推卖点",
}


class BriefIncomplete(ValueError):
    """产品简报事实不足：带 blocked 标记供路由返回可解释的 422。"""

    blocked = "brief_incomplete"


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _text_list(value, limit: int = 8) -> list[str]:
    if isinstance(value, str):
        parts = re.split(r"[\n；;]+", value)
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        parts = []
    out: list[str] = []
    for p in parts:
        s = _text(p)
        if s and s not in out:
            out.append(s[:300])
        if len(out) >= limit:
            break
    return out


def _safe_path(value) -> str:
    """产品实物图只保留本地 /files 相对路径或 http(s) 链接，不接受任意本地绝对路径。"""
    s = _text(value)
    if s.startswith("/files/") and ".." not in s:
        return s[:1024]
    if re.match(r"^https?://", s, re.I):
        return s[:1024]
    return ""


def normalize_product_brief(value) -> dict:
    """把前端简报归一化为固定结构；不编造产品事实，只搬运用户已给内容。"""
    src = value if isinstance(value, dict) else {}
    images = [_safe_path(x) for x in (src.get("images") or [])]
    brief = {
        "product_url": _text(src.get("product_url"))[:1024],
        "product_analysis": _text(src.get("product_analysis"))[:6000],
        "selling_points": _text_list(src.get("selling_points")),
        "audience": _text(src.get("audience"))[:300],
        "conversion_goal": _text(src.get("conversion_goal"))[:300],
        "images": [x for x in images if x][:6],
        "analysis_source": _text(src.get("analysis_source"))[:64],
        "version": FRAMEWORK_VERSION,
    }
    brief["missing"] = brief_missing(brief)
    brief["warnings"] = brief_warnings(brief)
    brief["status"] = "ready" if not brief["missing"] else "needs_input"
    return brief


def brief_missing(brief: dict) -> list[str]:
    if not isinstance(brief, dict):
        return list(REQUIRED_HINTS.values())
    missing: list[str] = []
    if not (_text(brief.get("product_url")) or _text(brief.get("product_analysis"))):
        missing.append(REQUIRED_HINTS["identity"])
    if not _text_list(brief.get("selling_points")):
        missing.append(REQUIRED_HINTS["selling_points"])
    return missing


def brief_warnings(brief: dict) -> list[str]:
    out: list[str] = []
    if not _text(brief.get("audience")):
        out.append("未指定目标人群，创作时按规格默认受众处理，不臆测具体画像")
    if not _text(brief.get("conversion_goal")):
        out.append("未指定转化目标，收尾只保留通用行动意图")
    return out


def require_brief(value) -> dict:
    brief = normalize_product_brief(value)
    if brief["missing"]:
        raise BriefIncomplete("目标产品简报信息不足：" + "；".join(brief["missing"]))
    return brief


# ---------------------------------------------------------------------------
# E02：模仿等级 = 可验证的结构约束，不是一句提示词
# ---------------------------------------------------------------------------
_RULES: dict[str, dict] = {
    "high": {
        "keep": "保留原片逐镜功能、顺序与节奏；替换产品、场景与表达，不机械逐帧复制",
        "change": "产品身份、场景、人物与画面表达全部换成目标产品证据",
        "verify": "镜头数与逐镜时间轴必须与脚本一致；不得删镜后仍标高档位",
        "shot_policy": "all_shots", "allow_reorder": False, "shot_count_min": 2,
        "structure_role": "逐镜保留",
    },
    "medium": {
        "keep": "保留开场机制、主要证明顺序与收尾意图；允许重排镜头",
        "change": "证明素材、场景与表达换成目标产品证据，可合并或拆分中间镜头",
        "verify": "至少保留开场与收尾两个功能位，证明顺序可解释",
        "shot_policy": "hook_proof_cta", "allow_reorder": True, "shot_count_min": 2,
        "structure_role": "保留钩子/CTA",
    },
    "low": {
        "keep": "仅保留创意机制或叙事骨架",
        "change": "角色、场景、视觉表达与证据链全部重新设计",
        "verify": "必须有独立的新机制说明，不得逐镜复刻原片",
        "shot_policy": "mechanism_only", "allow_reorder": True, "shot_count_min": 2,
        "structure_role": "叙事骨架",
    },
}


def fidelity_rules(level: str) -> dict:
    key = str(level or "").strip().lower()
    if key not in LEVELS:
        key = "medium"
    return copy.deepcopy(_RULES[key])


# V4.184：五段推广叙事角色。与 fidelity.structure_role 完全解耦，
# 不参与档位闸门，只用于脚本可读性与出片提示词的叙事完整性。
NARRATIVE_ROLES = ("hook", "scene", "proof", "lifestyle", "cta")
NARRATIVE_ROLE_LABELS = {
    "hook": "钩子", "scene": "场景建立", "proof": "卖点证明",
    "lifestyle": "生活方式", "cta": "行动号召",
}


def narrative_role_for(index: int, total: int) -> str:
    """按镜头序位给出五段角色；镜头数不足时优先保留钩子/证明/CTA。"""
    i, n = int(index or 1), max(1, int(total or 1))
    if n <= 1:
        return "proof"
    if i <= 1:
        return "hook"
    if i >= n:
        return "cta"
    mid = n - 2
    if mid <= 1:
        return "proof"
    pos = i - 2
    if pos == 0:
        return "scene"
    if pos == mid - 1:
        return "lifestyle"
    return "proof"


def narrative_coverage(script: Optional[dict]) -> set[str]:
    shots = [s for s in (((script or {}).get("C3") or {}).get("shots") or [])
             if isinstance(s, dict) and s.get("keep") is not False]
    return {str(s.get("narrative_role") or "") for s in shots} & set(NARRATIVE_ROLES)


def shot_structure_role(level: str, *, index: int, total: int) -> str:
    rules = fidelity_rules(level)
    if rules["shot_policy"] == "all_shots":
        return rules["structure_role"]
    if rules["shot_policy"] == "hook_proof_cta" and index in (1, max(1, total)):
        return rules["structure_role"]
    return rules["structure_role"]


def validate_migration(script: dict, level: str) -> list[str]:
    """档位结构校验：只对 V4.167 新脚本（带 fidelity_rules）生效，老脚本保持兼容。

    返回空列表表示满足档位；非空时由 confirm / render 退回脚本，不允许只改标签放行。
    """
    if not isinstance(script, dict):
        return ["FIDELITY_SCRIPT_NOT_OBJECT"]
    c2 = script.get("C2") or {}
    rules = c2.get("fidelity_rules")
    if not isinstance(rules, dict):
        return []  # V4.166 及更早脚本没有规则字段，沿用原确认契约
    expected = fidelity_rules(level)
    issues: list[str] = []
    if str(rules.get("shot_policy") or "") != expected["shot_policy"]:
        issues.append("FIDELITY_LEVEL_MISMATCH")
    plan = c2.get("migration_plan") or {}
    if not isinstance(plan, dict):
        issues.append("MIGRATION_PLAN_MISSING")
    else:
        for key in ("keep", "change", "prove", "action"):
            if not _text(plan.get(key)):
                issues.append("MIGRATION_PLAN_INCOMPLETE:" + key)
    shots = [s for s in ((script.get("C3") or {}).get("shots") or [])
             if isinstance(s, dict) and s.get("keep") is not False]
    if len(shots) < int(expected["shot_count_min"]):
        issues.append("FIDELITY_TOO_FEW_SHOTS")
    roles = [str(s.get("structure_role") or "") for s in shots]
    if expected["shot_policy"] == "all_shots" and any(r != expected["structure_role"] for r in roles):
        issues.append("FIDELITY_HIGH_SHOTS_CHANGED")
    if expected["shot_policy"] == "hook_proof_cta" and (
            not roles or expected["structure_role"] not in (roles[0], roles[-1])):
        issues.append("FIDELITY_HOOK_OR_CTA_MISSING")
    if expected["shot_policy"] == "mechanism_only" and any(
            r == _RULES["high"]["structure_role"] for r in roles):
        issues.append("FIDELITY_LOW_STILL_COPYING_SHOTS")
    return issues


# ---------------------------------------------------------------------------
# E03：迁移计划（写在既有 C2 内）与产品事实边界
# ---------------------------------------------------------------------------
def migration_plan(level: str, brief: Optional[dict], analysis: Optional[dict] = None) -> dict:
    rules = fidelity_rules(level)
    b = brief if isinstance(brief, dict) else {}
    ready = str(b.get("status") or "") == "ready"
    product = (
        _text(b.get("product_analysis"))[:160]
        or "、".join(_text_list(b.get("selling_points"), 3))
        or _text(b.get("product_url"))
    )
    audience = _text(b.get("audience")) or "未指定目标人群（不臆测）"
    goal = _text(b.get("conversion_goal")) or "未指定转化目标（只保留通用行动意图）"
    a10 = (analysis or {}).get("A10") or {}
    hypotheses = [h for h in (a10.get("hypotheses") or []) if isinstance(h, dict)]
    mechanism = "；".join(_text(h.get("claim")) for h in hypotheses[:2] if _text(h.get("claim")))
    return {
        "status": "ready" if ready else "needs_input",
        "level": level,
        "keep": rules["keep"] + (f"；原片创意机制：{mechanism}" if mechanism else ""),
        "change": rules["change"],
        "prove": (("用目标产品证据展示：" + product) if product
                  else "未提供产品事实：按纯结构模仿展示原片的价值论证方式，不指向具体新产品收益承诺"),
        "action": ("面向" + audience + "收口：" + goal),
        "verify": rules["verify"],
        "source_boundary": "产品功能、外观、价格与承诺只取自目标产品简报；原片商业信息不得迁移",
        "hypothesis_notice": "原片「为什么有效」为创意假设，不是转化效果结论",
    }


def product_claim_issues(script: dict, brief: Optional[dict], analysis: Optional[dict] = None) -> list[str]:
    """把原片商业信息原样搬进新片时阻断确认与出片（品牌三防线，与简报是否填写无关）。

    V4.169：产品简报完全可选，简报未填/未填全不再阻断（删除 PRODUCT_BRIEF_INCOMPLETE）。
    但「不复制原片商业信息」是独立红线：即使纯结构模仿，C5 保留项也不得原样搬运。
    """
    b = brief if isinstance(brief, dict) else {}
    out: list[str] = []
    evidence = "\n".join([
        _text(b.get("product_analysis")),
        " ".join(_text_list(b.get("selling_points"))),
        _text(b.get("audience")), _text(b.get("conversion_goal")),
    ])
    for item in ((script.get("C5") or {}).get("items") or []):
        if not isinstance(item, dict) or not item.get("retain"):
            continue
        original = _text(item.get("original"))
        rewritten = _text(item.get("rewritten"))
        # 只拦截「原片商业信息原样搬进新片」；已改写且带新证据的表达不阻断。
        if len(original) >= 4 and original in rewritten and original not in evidence:
            out.append("PRODUCT_CLAIM_UNVERIFIED")
            break
    return out


# ---------------------------------------------------------------------------
# V4.172 / N02：统一创作上下文（纯函数，不碰库、不调模型）
# ---------------------------------------------------------------------------
def _brief_fact_list(brief: Optional[dict]) -> list[dict]:
    """把用户可选资料转为带来源的已确认事实;不编造、不补齐。"""
    b = brief if isinstance(brief, dict) else {}
    out: list[dict] = []
    for point in _text_list(b.get("selling_points")):
        out.append({"kind": "selling_point", "value": point[:300],
                    "visibility": "user_provided", "confidence": "high"})
    for key in ("product_analysis", "audience", "conversion_goal"):
        val = _text(b.get(key))
        if val:
            out.append({"kind": key, "value": val[:600],
                        "visibility": "user_provided", "confidence": "high"})
    url = _text(b.get("product_url"))
    if url:
        out.append({"kind": "product_url", "value": url[:1024],
                    "visibility": "user_provided", "confidence": "high"})
    return out


def resolve_creation_context(user_brief: Optional[dict] = None,
                             analysis: Optional[dict] = None) -> dict:
    """把「用户可选资料」和「原片产品观察」合并成唯一创作上下文快照。

    消费方：创作提示词 / 确认闸门 / 出片编译共用同一份结果，避免各读各的。
    - source = reference_video（仅原片）| user_brief（仅用户）| mixed（两者都有）
    - observed_facts：原片 A7.product_observations 的可见事实（visible）
    - claims_needing_review：原片推断项 + 原片商业信息 + 用户自述待核项
    - 产品事实「可选」：无用户资料也返回正常上下文，绝不因缺卖点 / 缺链接阻断。
    """
    a = analysis if isinstance(analysis, dict) else {}
    a7 = a.get("A7") or {}
    observations = a7.get("product_observations") if isinstance(a7, dict) else []
    observed: list[dict] = []
    inferred: list[dict] = []
    for o in observations if isinstance(observations, list) else []:
        if not isinstance(o, dict):
            continue
        item = {
            "kind": "observed_product",
            "value": " ".join(
                _text(o.get(k)) for k in ("category", "appearance", "parts", "action",
                                          "brand_hint", "on_screen_text")
            ).strip(),
            "visibility": str(o.get("visibility") or "visible"),
            "confidence": str(o.get("confidence") or "low"),
            "evidence_tc": _text(o.get("evidence_tc")),
            "frame_index": o.get("frame_index"),
        }
        if not item["value"]:
            continue
        if item["visibility"] == "inferred":
            inferred.append(item)
        else:
            observed.append(item)

    user_facts = _brief_fact_list(user_brief)
    source = ("mixed" if user_facts and observed
              else "user_brief" if user_facts
              else "reference_video")

    claims: list[dict] = list(inferred)
    # 原片 OCR 商业信息属来源观察，不自动成为已核实投放事实。
    for key in ("brand", "sales", "promotion", "copy"):
        val = _text(a7.get(key)) if isinstance(a7, dict) else ""
        if val:
            claims.append({"kind": "reference_commercial", "value": val[:300],
                           "visibility": "reference_observed", "confidence": "low",
                           "note": "原片商业信息，仅作来源观察，不自动成为新片已核实事实"})
    unknowns = (a7.get("product_unknowns") if isinstance(a7, dict) else []) or []

    warnings: list[str] = []
    if not user_facts and not observed:
        warnings.append("无产品事实来源：原片未观察到可见产品，用户也未提供补充，按纯结构模仿并如实标注")
    if user_facts and observed:
        warnings.append("原片观察与用户资料同时存在：产品功能/价格/承诺只取用户资料，原片仅提供创作机制")
    if inferred:
        warnings.append("含基于画面的谨慎推断项，置信度较低，不作为确定卖点")
    if unknowns:
        warnings.append("原片存在未识别产品信息：" + "、".join(str(u)[:60] for u in unknowns[:3]))

    return {
        "framework_version": FRAMEWORK_VERSION,
        "source": source,
        "user_facts": user_facts,
        "observed_facts": observed,
        "claims_needing_review": claims,
        "warnings": warnings,
        "source_refs": {
            "reference": [{"evidence_tc": o.get("evidence_tc"), "frame_index": o.get("frame_index")}
                          for o in observed if o.get("evidence_tc")][:10],
            "user": [{"kind": f["kind"]} for f in user_facts][:10],
        },
    }


# ---------------------------------------------------------------------------
# V4.172 / R06：确认与出片共用的硬门（同一脚本 / 上下文给出一致结论）
# ---------------------------------------------------------------------------
def parse_timecode(value) -> float:
    """V4.177/R01：统一时码解析——数值秒 / MM:SS.mmm / HH:MM:SS.mmm /
    HH:MM:SS:FF（或 HH:MM:SS:CC，末段为百分秒）→ 有限非负秒。

    V4.173 仅支持最多 3 段，但分析脚本 A4 / 创作脚本 C3 由视觉/文案模型稳定输出
    4 段 SMPTE 形态时码（实测 `00:00:02:29`，逐镜 duration 完全吻合「末段=百分秒」），
    导致确认闸门 TIMELINE_UNPARSABLE 全量误拦。本版兼容 4 段：末段按百分秒 /100
    归一（0≤末段<100），保持与上游脚本同一口径；仍拒绝 NaN/Infinity/负数/非法分段。
    """
    if isinstance(value, bool):
        raise ValueError("invalid_timecode_bool")
    if isinstance(value, (int, float)):
        sec = float(value)
        if not math.isfinite(sec) or sec < 0:
            raise ValueError("invalid_timecode_number")
        return sec
    s = str(value or "").strip()
    if not s or re.search(r"nan|inf", s, re.I) or s.startswith("-"):
        raise ValueError("invalid_timecode")
    parts = s.split(":")
    if len(parts) == 1:
        sec = float(parts[0])
    elif len(parts) == 2:
        sec = int(parts[0]) * 60 + float(parts[1])
    elif len(parts) == 3:
        sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    elif len(parts) == 4:
        # 4 段 SMPTE/百分秒：HH:MM:SS:FF(CC)，末段归一为百分秒。
        hundredths = float(parts[3])
        if not math.isfinite(hundredths) or hundredths < 0 or hundredths >= 100:
            raise ValueError("invalid_timecode_fraction")
        sec = (int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
               + hundredths / 100.0)
    else:
        raise ValueError("invalid_timecode_parts")
    if not math.isfinite(sec) or sec < 0:
        raise ValueError("invalid_timecode_range")
    return sec


def format_timecode(seconds: float) -> str:
    """V4.178：非负秒 → HH:MM:SS:CC（末段百分秒），与 parse_timecode 4 段口径互逆。

    用整数百分秒计算，避免浮点累加导致时码漂移；上游脚本本身就是这个形态。
    """
    try:
        total_cs = int(round(float(seconds) * 100))
    except (TypeError, ValueError):
        raise ValueError("invalid_timecode_format")
    if total_cs < 0:
        raise ValueError("invalid_timecode_negative")
    hours, rem = divmod(total_cs, 360000)
    minutes, rem = divmod(rem, 6000)
    secs, hundredths = divmod(rem, 100)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}:{hundredths:02d}"


def normalize_timeline_to_target(script: Optional[dict], target_duration_sec,
                                 *, tolerance: float = 0.5):
    """V4.178：把逐镜时间轴按比例缩放到建单冻结的目标时长。

    背景：视觉/文案模型稳定照抄原片时码（实测 6 镜合计 34.9s，目标 15s），
    而前端没有时码编辑入口，报错文案「请修改脚本」无法执行。这里只重排时间轴，
    不改画面提示词 / 结构角色 / 品牌合规内容，避免改变已确认脚本的创意实质。

    - 只对 keep != False 的镜头生效；按原时长比例缩放，最后一镜吸收舍入误差，
      保证逐镜合计精确等于目标，且连续无重叠/空隙。
    - 同步 C2.shots 的 duration（成本与摘要读它），C1.target_duration_sec 不动。
    - 任一镜头时码不可解析/非正、目标无效时返回 (原脚本, False)，由闸门给出原始原因，
      绝不静默掩盖真正的脚本质量问题。
    """
    if not isinstance(script, dict):
        return script, False
    try:
        target = round(float(target_duration_sec), 2)
    except (TypeError, ValueError):
        return script, False
    if not math.isfinite(target) or target <= 0:
        return script, False
    c3 = script.get("C3") or {}
    shots = [x for x in (c3.get("shots") or [])
             if isinstance(x, dict) and x.get("keep") is not False]
    if not shots:
        return script, False
    durations: list[float] = []
    for sh in shots:
        raw = sh.get("duration")
        try:
            if raw in (None, ""):
                d = parse_timecode(sh.get("tc_end")) - parse_timecode(sh.get("tc_start") or 0)
            else:
                d = parse_timecode(raw)
        except (TypeError, ValueError):
            return script, False
        if not math.isfinite(d) or d <= 0:
            return script, False
        durations.append(d)
    total = round(sum(durations), 3)
    if abs(total - target) <= tolerance:
        return script, False
    factor = target / total
    scaled = [round(d * factor, 2) for d in durations[:-1]]
    scaled.append(round(target - sum(scaled), 2))
    if any(not math.isfinite(d) or d <= 0 for d in scaled):
        return script, False
    out = copy.deepcopy(script)
    out_shots = list((out.get("C3") or {}).get("shots") or [])
    c2_shots = [x for x in ((out.get("C2") or {}).get("shots") or [])
                if isinstance(x, dict)]
    c2_by_index = {x.get("index"): x for x in c2_shots}
    cursor = 0.0
    live = 0
    for sh in out_shots:
        if sh.get("keep") is False:
            continue
        dur = scaled[live]
        sh["tc_start"] = format_timecode(cursor)
        cursor = round(cursor + dur, 2)
        sh["tc_end"] = format_timecode(cursor)
        sh["duration"] = dur
        c2_shot = c2_by_index.get(sh.get("index"))
        if c2_shot is not None:
            c2_shot["duration"] = dur
        live += 1
    return out, True


def validate_timeline(script: Optional[dict], target_duration_sec: int = 0,
                      *, strict_total: bool = True) -> list[str]:
    """V4.173/R05：逐镜时码/工期校验（确认与出片共用同一口径）。

    校验：每镜可解析、时长>0、起点为 0、终点=目标、逐镜合计≈目标、无重叠/空隙。
    返回 issues 列表；空表示通过。时码统一走 parse_timecode。
    """
    s = script if isinstance(script, dict) else {}
    shots = [x for x in ((s.get("C3") or {}).get("shots") or [])
             if isinstance(x, dict) and x.get("keep") is not False]
    if not shots:
        return ["NO_SHOTS"]
    try:
        target = int(target_duration_sec or (s.get("C1") or {}).get("target_duration_sec") or 0)
    except (TypeError, ValueError):
        target = 0
    issues: list[str] = []
    timeline: list[dict] = []
    for i, sh in enumerate(shots, start=1):
        try:
            start = parse_timecode(sh.get("tc_start") if sh.get("tc_start") not in (None, "") else (
                0 if i == 1 else timeline[-1]["end"]))
            end = parse_timecode(sh.get("tc_end")) if sh.get("tc_end") not in (None, "") else (
                start + parse_timecode(sh.get("duration") or 0))
            dur = parse_timecode(sh.get("duration")) if sh.get("duration") not in (None, "") else (end - start)
        except (TypeError, ValueError):
            issues.append(f"TIMELINE_UNPARSABLE:{i}")
            continue
        if dur <= 0 or end <= start:
            issues.append(f"TIMELINE_NONPOSITIVE:{i}")
            continue
        timeline.append({"start": start, "end": end, "duration": dur})
    if len(timeline) < len(shots):
        return issues
    if timeline and abs(timeline[0]["start"] - 0) > 0.01:
        issues.append("TIMELINE_START_NOT_ZERO")
    if target > 0 and strict_total:
        total = round(sum(x["duration"] for x in timeline), 3)
        if abs(total - target) > 0.5:
            issues.append("TIMELINE_TOTAL_MISMATCH")
        if abs(timeline[-1]["end"] - target) > 0.5:
            issues.append("TIMELINE_END_MISMATCH")
    for prev, cur in zip(timeline, timeline[1:]):
        if cur["start"] < prev["end"] - 0.01:
            issues.append("TIMELINE_OVERLAP")
            break
        if cur["start"] > prev["end"] + 0.01:
            issues.append("TIMELINE_GAP")
            break
    return issues


def creation_evidence_adapter(context: Optional[dict]) -> dict:
    """V4.173/R12：把统一创作上下文适配为证据契约函数期望的 analysis 结构。

    - 用户资料 / 原片可见观察 → facts（带来源，可作为中性事实用语）；
    - 原片商业信息 / 推断 → needs_evidence / assumptions，绝不进 facts；
    - 不输出固定产品名「模仿创作视频」充当真实产品身份。
    """
    c = context if isinstance(context, dict) else {}
    facts: list[str] = []
    for f in c.get("user_facts") or []:
        if isinstance(f, dict) and f.get("value"):
            facts.append(str(f["value"])[:160])
    for o in c.get("observed_facts") or []:
        if isinstance(o, dict) and o.get("value"):
            facts.append(str(o["value"])[:160])
    needs: list[str] = []
    for cl in c.get("claims_needing_review") or []:
        if isinstance(cl, dict) and cl.get("value"):
            needs.append(str(cl["value"])[:160])
    chain = [{"claim": f, "evidence_ids": ["context"], "kind": "creation_context"}
             for f in facts[:8]]
    return {
        "product": "",  # 不臆造品牌身份；由 brief/词典层处理
        "facts": facts[:10],
        "assumptions": needs[:10],
        "needs_evidence": needs[:10],
        "evidence_chain": chain,
        "evidence_gate": "ok" if facts else "needs_input",
        "source_context": c.get("source") or "reference_video",
        "warnings": list(c.get("warnings") or []),
    }


def validate_ready_to_render(script: Optional[dict], *, confirmed: bool = True,
                             target_duration_sec: int = 0,
                             check_duration: bool = True) -> list[str]:
    """只保留真正阻断项：无镜头 / 无时长 / 结构非法 / 未确认。

    产品简报是否填写、链接是否成功、有无卖点都不再是通用硬门——这些只产生 warning。
    每次返回同一口径，供确认端点与 render 快照共用，避免两闸门不一致。
    """
    s = script if isinstance(script, dict) else {}
    issues: list[str] = []
    if not confirmed:
        issues.append("NOT_CONFIRMED")
    required = ("C1", "C2", "C3", "C5", "C6", "C7", "C8")
    missing = [k for k in required if not isinstance(s.get(k), dict)]
    if missing:
        issues.append("MISSING_SECTIONS:" + ",".join(missing))
    shots = [x for x in ((s.get("C3") or {}).get("shots") or [])
             if isinstance(x, dict) and x.get("keep") is not False]
    if not shots:
        issues.append("NO_SHOTS")
    if check_duration:
        try:
            duration = int(target_duration_sec or 0)
        except (TypeError, ValueError):
            duration = 0
        if duration <= 0:
            issues.append("NO_TARGET_DURATION")
    # 结构非法：合规阻断项与档位规则仍必须拦截（与简报可选无关）。
    for x in ((s.get("C7") or {}).get("blocking_issues") or []):
        issues.append(str(x))
    issues.extend(validate_migration(s, str((s.get("C2") or {}).get("fidelity") or "")))
    return issues
