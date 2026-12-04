# -*- coding: utf-8 -*-
"""V4.157 · 模仿创作视频：把已确认的 C1–C8 脚本桥接成视频出片快照。

职责边界：
- 只读「已确认」的创作脚本（meta.status=confirmed）+ 分析脚本 A1–A10，
  生成与「创意工作台 /cw-video/generate-jobs」同构的 ``prompt + meta``，
  写入 ``GenerationJob.request_json`` 并把任务推进到 ``submitting``，
  之后完全复用 creative_tasks 的成熟出片链路（提交 → 轮询 → 下载 → 复核 → 归档）。
- 防线复用（不另起炉灶）：品牌黄金词典、视频文字预检、证据契约、规格冻结、
  提示词契约、播放层叠加，全部调用既有纯函数，与手动出片口径一致。
- 费用红线：本模块**只在 render 端点内、用户完成确认闸门后**被调用；
  confirm 端点本身不调用、不设置任何 provider 字段。未确认脚本一律拒绝桥接。
"""
from __future__ import annotations

import copy
from typing import Optional

from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from models import GenerationJob

# 防线纯函数（与 routers._cw_video_request_build 同源，避免出片口径漂移）
from brand_lexicon import build_lexicon, render_lexicon_block, build_text_overlay
from video_text_guard import repair_video_text, render_video_text_guard_block
from video_claims import video_evidence_context, audit_video_plan
from prompt_contract import build_prompt_contract, render_video_contract_block
# V4.188：视觉安全契约（人物结构 / 重复人物 / 现实合理性）
from visual_contract import compile_visual_contract, render_visual_contract_block
from media_spec_library import video_target as spec_video_target

import imitate_creation_script as ics
from imitate_creative_brief import (
    validate_migration, normalize_timeline_to_target, narrative_role_for,
    NARRATIVE_ROLE_LABELS,
)

# 桥接前的合规闸门：创作脚本 C7 的 blocking_issues 必须为空（确认时已校验，这里二次确认）
BRIDGE_VERSION = "imitate-render/1.2"


def claim_render_submission(db: Session, job, *, idem_key: str, request_json: dict,
                            result_json: dict, provider_config_id: int,
                            provider_model: str, now) -> bool:
    """V4.175/R18：把 creation_confirmed 原子推进到 submitting，只允许成功一次。

    单纯「先查再写」在并发请求下会重复提交供应商。这里用条件 UPDATE 做 claim：
    同一任务、同一确认阶段、幂等键为空或等于本次键时才落库；多连接并发只有一条命中。
    """
    values = {
        "idempotency_key": idem_key,
        "request_json": request_json,
        "result_json": result_json,
        "provider_config_id": provider_config_id,
        "provider_model": provider_model,
        "stage": "submitting",
        "status": "queued",
        "next_poll_at": now,
        "error_code": None,
        "error_stage": None,
        "error_message": None,
        "error_action": None,
        "updated_at": now,
    }
    stmt = (update(GenerationJob)
            .where(GenerationJob.job_id == getattr(job, "job_id", ""))
            .where(GenerationJob.stage == "creation_confirmed")
            .where(or_(GenerationJob.idempotency_key.is_(None),
                       GenerationJob.idempotency_key == idem_key))
            .values(**values))
    result = db.execute(stmt)
    db.commit()
    return int(result.rowcount or 0) == 1


def build_render_snapshot(db: Session, job) -> dict:
    """从已确认脚本构造出片快照；返回 {status, prompt, meta, plan, ...}。

    失败一律返回 status=blocked/unavailable 且 reason 明确，**绝不**产出可提交快照。
    本函数只计算、不写库、不设置任何 provider 字段（写库由调用端点负责）。
    """
    res = job.result_json or {}
    req = job.request_json or {}
    rid = str(res.get("creation_script_id") or res.get("analysis_script_id") or "")
    if not rid:
        return {"status": "blocked", "reason": "任务未挂载创作脚本，无法出片"}
    # V4.174/R09：按 job_id 取任务专属创作行，杜绝共享分析行被别的任务改写后本任务出片串脚本。
    row, _legacy_shared = ics._resolve_creation_source(db, job, rid)
    if not row or not row.creation_json:
        return {"status": "blocked", "reason": "创作脚本不存在或无权访问"}
    payload = row.creation_json
    if str(payload.get("status") or "") != "confirmed":
        return {"status": "blocked", "reason": "创作脚本尚未通过确认闸门，未授权出片"}
    script = payload.get("script_json") or {}
    meta_json = payload.get("meta_json") or {}
    if str(meta_json.get("status") or "") != "confirmed" or not meta_json.get("idempotency_key"):
        return {"status": "blocked", "reason": "创作脚本缺少确认幂等键，未授权出片"}

    c1 = script.get("C1") or {}
    c2 = script.get("C2") or {}
    c3 = script.get("C3") or {}
    c4 = script.get("C4") or {}   # V4.166/F11：风格方案必须进入提示词
    c5 = script.get("C5") or {}
    c6 = script.get("C6") or {}
    c7 = script.get("C7") or {}

    blocking = list(c7.get("blocking_issues") or [])
    if blocking:
        return {"status": "blocked", "reason": "创作脚本合规闸门未通过：" + "、".join(blocking[:5])}
    # V4.172/R06：产品简报完全可选——链接失败 / 无卖点 / 未填简报都不再拦截出片。
    # 原片可见产品观察由 creation_context 补充（见 meta_json.creation_context），资料不足只作 warning。
    # 出片硬门与确认闸门共用 validate_ready_to_render 口径：无镜头 / 无时长 / 结构非法 / 未确认，
    # 这里由下方的精细化校验逐项给出具体原因（保留既有 reason 文案与单元测试夹具的兼容性）。
    fidelity = str(c2.get("fidelity") or "")
    if (c2.get("fidelity_rules") and
            validate_migration(script, fidelity)):
        return {"status": "blocked", "reason": "创作脚本不满足已选模仿档位的结构规则，请修改脚本后重新确认"}

    # ---- 分析脚本 A1–A10（原片创作机制）----
    aid = str(res.get("analysis_script_id") or "")
    arow = ics._analysis_row(db, job, aid) if aid else None
    analysis = (arow.script_json if arow and arow.script_json else {})
    # V4.173/R12：证据契约不再直接吃 A1–A10 原片解构（A7 含原片商业信息，会被误认作
    # 新片事实）。改由统一创作上下文生成产品证据适配层：用户资料/原片可见观察=事实，
    # 原片商业信息与推断=待核，绝不臆造品牌/价格/效果，也不再用固定名代替真实上下文。
    from imitate_creative_brief import creation_evidence_adapter
    _ctx = meta_json.get("creation_context") if isinstance(meta_json, dict) else None
    _ctx_has_facts = (isinstance(_ctx, dict) and any(
        k in _ctx for k in ("user_facts", "observed_facts", "claims_needing_review")))
    if not _ctx_has_facts:
        # 兼容 V4.172 之前只存了计数摘要的旧脚本：从 req 的 product_brief + 原片 A7 现场重建。
        from imitate_creative_brief import resolve_creation_context
        _ctx = resolve_creation_context(req.get("product_brief"),
                                        analysis if isinstance(analysis, dict) else None)
    evidence_analysis = creation_evidence_adapter(_ctx)

    platform = str(c1.get("platform") or req.get("target_platform") or "")
    aspect = str(c1.get("target_aspect") or req.get("target_aspect_ratio") or "9:16")
    ad_product = str(c1.get("ad_product") or req.get("target_ad_product") or "")
    # V4.166/F11：目标制作时长只认建单冻结的 target_duration_sec；duration_max 是
    # 平台内部建议上限，不能冒充目标，否则 3 秒脚本会被无依据填成 30 秒。
    duration_raw = (req.get("target_duration_sec") or c1.get("target_duration_sec")
                    or req.get("target_duration") or 0)
    try:
        duration = int(duration_raw)
    except (TypeError, ValueError):
        duration = 0
    if duration <= 0:
        return {"status": "blocked", "reason": "脚本未冻结目标制作时长，不能让模型自行填充"}
    # V4.178/R03：存量已确认脚本（部署前生成，逐镜合计=原片时长）在出片前按冻结目标
    # 归一化时间轴。只改时间分配不改画面/文案/结构角色，因此不绕过任何合规闸门；
    # 前端没有时码编辑入口，这是让"确认后继续出片"可执行的唯一安全路径。
    script, _timeline_normalized = normalize_timeline_to_target(script, duration)
    c2 = script.get("C2") or {}
    c3 = script.get("C3") or {}
    shots = list(c3.get("shots") or [])
    # 逐镜时间轴：有明确 tc_start/tc_end 时校验重叠与空隙；无论哪种形态都校验总时长。
    has_explicit_tc = bool(shots) and all(
        s.get("tc_start") not in (None, "") and s.get("tc_end") not in (None, "")
        for s in shots if s.get("keep") is not False)
    from imitate_creative_brief import parse_timecode
    timeline: list[dict] = []
    for i, s in enumerate(shots, start=1):
        if s.get("keep") is False:
            continue
        try:
            # V4.173/R05：共享时码解析，兼容数值秒 / MM:SS.mmm / HH:MM:SS.mmm，拒 NaN/Infinity。
            start = parse_timecode(s.get("tc_start") if s.get("tc_start") not in (None, "") else i - 1)
            if s.get("tc_end") not in (None, ""):
                end = parse_timecode(s.get("tc_end"))
            else:
                end = start + parse_timecode(s.get("duration") or 0)
            dur = parse_timecode(s.get("duration")) if s.get("duration") not in (None, "") else (end - start)
        except (TypeError, ValueError):
            return {"status": "blocked", "reason": f"第 {i} 镜时间轴不可解析（支持秒或 MM:SS），请修改脚本后重新确认"}
        if dur <= 0 or end <= start:
            return {"status": "blocked", "reason": f"第 {i} 镜时长为空或时间轴倒挂，请修改脚本后重新确认"}
        if has_explicit_tc and timeline and start < timeline[-1]["end"]:
            return {"status": "blocked", "reason": f"第 {i} 镜与上一镜时间轴重叠，请修改脚本后重新确认"}
        if has_explicit_tc and timeline and start > timeline[-1]["end"] + 0.01:
            return {"status": "blocked", "reason": f"第 {i} 镜与上一镜之间存在空隙，请修改脚本后重新确认"}
        timeline.append({"index": i, "start": start, "end": end, "duration": dur})
    if timeline:
        total = round(sum(x["duration"] for x in timeline), 3)
        if abs(total - duration) > 0.5:
            return {"status": "blocked",
                    "reason": f"逐镜合计 {total:g}s 与目标 {duration}s 不一致，请修改脚本后重新确认"}

    # ---- 构造 plan（与 VIDEO_JSON v2 同构：t/visual/camera/motion/vo）----
    plan = {
        "platform": platform,
        "aspect": aspect,
        "duration_sec": duration,
        "hook": str(c2.get("hook") or ""),
        "cta": str(c2.get("cta") or ""),
        "framework": str(c2.get("structure_role") or "") or "模仿重构",
        "shots": [],
    }
    for i, s in enumerate(shots, start=1):
        if s.get("keep") is False:
            continue
        plan["shots"].append({
            "t": str(s.get("tc_start") or s.get("index") or i),
            "visual": str(s.get("visual_prompt") or ""),
            "camera": str(s.get("camera") or s.get("movement_path") or ""),
            "motion": str(s.get("transition") or ""),
            # V4.184：五段叙事角色进入出片提示词；旧脚本缺字段时按序位兜底。
            "narrative_role": str(s.get("narrative_role") or
                                  narrative_role_for(i, len(shots) or 1)),
            # V4.88 无字策略：不把字幕/口播送进画面（品牌字由播放层叠加）
            "vo": "",
        })
    if not plan["shots"]:
        return {"status": "blocked", "reason": "创作脚本没有可出片镜头"}

    # ---- 品牌词典 / 文字预检 / 证据契约 / 规格冻结 ----
    lexicon = build_lexicon(evidence_analysis, plan, {})
    plan, text_guard, _repaired = repair_video_text(plan, evidence_analysis, {}, lexicon)
    claim_audit = audit_video_plan(plan, evidence_analysis)
    if claim_audit.get("status") == "needs_revision":
        bad = "；".join(str(v.get("reason") or v.get("field") or "")[:80]
                       for v in (claim_audit.get("violations") or [])[:3])
        return {"status": "blocked", "reason": "出片提示词未通过证据校验：" + bad}
    if text_guard.get("status") == "needs_revision":
        bad = "；".join(str(v.get("reason") or v.get("field") or "")[:80]
                       for v in (text_guard.get("violations") or [])[:3])
        return {"status": "blocked", "reason": "出片文字未通过预检：" + bad}

    spec_ref = spec_video_target(platform, aspect, duration, ad_product=ad_product)
    prompt_contract = build_prompt_contract(
        media_type="video", analysis=evidence_analysis, plan=plan,
        placement={"platform": platform, "ad_product": ad_product,
                   "target_aspect": aspect, "duration": duration,
                   "verification": spec_ref.get("verification")},
        text_policy=str(text_guard.get("text_policy") or "none"),
        approved_texts=list(text_guard.get("approved_texts") or []))

    parts: list[str] = []
    # V4.173/R12：不再用固定名「模仿创作视频」充当产品身份，如实标注来源与证据状态。
    _src = str(_ctx.get("source") or "reference_video")
    _prod_desc = "、".join(str(f.get("value") or "")[:60] for f in (_ctx.get("user_facts") or [])[:2]
                          if isinstance(f, dict) and f.get("value"))
    if _prod_desc:
        parts.append(f"产品事实来源：{_src}；已确认可见/用户事实：{_prod_desc}（原片仅提供创作机制，非复制原片素材）")
    else:
        parts.append(f"产品事实来源：{_src}（无确定产品身份，按纯结构演绎；不臆造品牌、型号或效果承诺）")
    parts.append(f"时长：{duration} 秒；比例：{aspect}")
    if plan.get("hook"):
        parts.append("开场钩子意图（用动作/反差表达，不作为上屏文字）：" + str(plan["hook"]))
    if plan.get("cta"):
        parts.append("收口动作意图（仅作为动作/叠加位，不绘制文字）：" + str(plan["cta"]))
    # V4.166/F11：语言与 C4 风格必须进入真实提示词，不能只存字段。
    language = str(req.get("language") or c1.get("language") or "").strip()
    if language:
        parts.append(f"语言要求：{language}（口播仅作文稿，未接配音不宣称有声成片）")
    # V4.173/R11：C4 字段显式映射——归一化/模型协议用的是 primary/secondary/accent/tone/
    # light_type/brand_color_correction/style_note，旧的 visual_style/color_palette/lighting 等键
    # 在生产结构里不存在，导致风格修复只覆盖了部分字段。逐字段进提示词并做契约测试。
    _C4_LABELS = {
        "primary": "主色", "secondary": "辅色", "accent": "点缀色",
        "tone": "色调", "light_type": "光线类型",
        "brand_color_correction": "品牌色校正", "style_note": "风格说明",
    }
    # 旧脚本兼容：V4.166 之前曾把风格写在 visual_style/lighting 等键上；不能因为字段升级
    # 就丢掉已确认旧脚本的风格约束。规范字段优先，同名字段只出现一次。
    _C4_LEGACY_LABELS = {
        "visual_style": "视觉风格", "style": "风格", "color_palette": "配色",
        "color": "颜色", "lighting": "光线", "mood": "氛围",
    }
    style_bits: list[str] = []
    seen_keys: set[str] = set()
    for key, label in list(_C4_LABELS.items()) + list(_C4_LEGACY_LABELS.items()):
        if key in seen_keys:
            continue
        val = c4.get(key)
        if val not in (None, "", False):
            style_bits.append(f"{label}({key})={val}")
            seen_keys.add(key)
    if style_bits:
        parts.append("风格约束：" + "；".join(style_bits))
    # V4.167/E01–E03：产品事实边界、档位规则与迁移计划都要进入真实提示词。
    boundary = str(c7.get("product_claim_boundary") or "")
    if boundary:
        parts.append("产品事实边界：" + boundary)
    migration = c2.get("migration_plan") or {}
    if isinstance(migration, dict):
        bits = [f"{k}={migration[k]}" for k in ("keep", "change", "prove", "action")
                if str(migration.get(k) or "").strip()]
        if bits:
            parts.append("创意迁移计划：" + "；".join(bits))
    rules = c2.get("fidelity_rules") or {}
    if isinstance(rules, dict) and rules:
        parts.append(f"模仿档位 {fidelity}：保留={rules.get('keep') or ''}；改变={rules.get('change') or ''}")
    direction = str(req.get("creative_direction") or c7.get("creative_direction_note") or "").strip()
    if direction:
        parts.append("用户创作要求：" + direction[:600])
    seg = []
    for s in plan["shots"]:
        role = str(s.get("narrative_role") or "")
        role_label = NARRATIVE_ROLE_LABELS.get(role, "")
        line = "[%s]%s %s" % (
            s.get("t") or "", ("（叙事角色：%s）" % role_label if role_label else ""),
            s.get("visual") or "")
        if s.get("camera"):
            line += "（运镜：%s）" % s["camera"]
        if s.get("motion"):
            line += "（动作/转场：%s）" % s["motion"]
        seg.append(line)
    if seg:
        parts.append("分镜：" + "；".join(seg))
    parts.append(video_evidence_context(evidence_analysis))
    parts.append(render_video_contract_block(prompt_contract))
    # V4.188：视觉安全块按脚本风险编译；构图规避优先，品牌/文字块随后追加。
    visual_contract = compile_visual_contract(
        "video", model_family=str(meta_json.get("model_family") or "auto"),
        source_text="\n".join(str(x) for x in parts))
    parts.append(render_visual_contract_block(visual_contract))
    parts.append(render_lexicon_block(lexicon))
    parts.append(render_video_text_guard_block(text_guard))
    prompt = "\n".join(parts)

    # V4.175/R19：meta 不再用固定名冒充真实产品身份；交付等级读取 evidence_gate。
    _prod_facts = [str(f.get("value") or "")[:60] for f in (_ctx.get("user_facts") or [])
                   if isinstance(f, dict) and f.get("value")]
    _meta_product = _prod_facts[0] if _prod_facts else "结构演绎（无确定产品身份）"
    meta = {
        "product": _meta_product,
        "evidence_gate": str(evidence_analysis.get("evidence_gate") or "needs_input"),
        "creation_context": _ctx,
        "headline": plan.get("hook") or "模仿创作",
        "cta": plan.get("cta") or "立即下载",
        "spec": "1080x1920" if aspect == "9:16" else ("1080x1080" if aspect == "1:1" else "1920x1080"),
        "duration": duration,
        "aspect": aspect,
        "spec_ref": spec_ref,
        "prompt_contract_id": prompt_contract["prompt_id"],
        "prompt_contract": prompt_contract,
        # V4.188：视觉安全契约快照；needs_review 进入质量报告供人工复核。
        "visual_contract": visual_contract,
        "text_guard": text_guard,
        "text_policy": str(text_guard.get("text_policy") or "none"),
        "brand_lexicon": lexicon,
        "text_overlay": build_text_overlay(lexicon, plan, {}),
        "vision_audit": {"enabled": True, "frames": 3},
        # 溯源：脚本 id / 幂等键随出片任务冻结，便于核对本次出片用的是哪版脚本
        "imitate_script_id": rid,
        "imitate_idempotency_key": str(meta_json.get("idempotency_key") or ""),
        "imitate_bridge_version": BRIDGE_VERSION,
        # V4.166/F11/F12：语言、时长、时间轴与风格随出片冻结；能力边界如实标注。
        "language": language,
        "target_duration_sec": duration,
        "shot_timeline": timeline,
        "style_constraints": style_bits,
        # V4.167：迁移计划与产品边界随出片冻结，便于回放这次生成依据。
        "fidelity": fidelity,
        "fidelity_rules": c2.get("fidelity_rules") or {},
        "migration_plan": c2.get("migration_plan") or {},
        "product_brief_status": str(c7.get("product_brief_status") or "needs_input"),
        "product_claim_boundary": boundary,
        "creative_direction": direction,
        "capability_notes": ("整片 prompt 提交；未实现逐镜拼接 / 负向提示 / 首帧图生视频 / 配音，"
                             "不作为已生效能力宣传"),
    }
    return {
        "status": "ok", "prompt": prompt, "meta": meta, "plan": plan,
        "platform": platform, "aspect": aspect, "duration": duration,
        "script_id": rid, "idempotency_key": str(meta_json.get("idempotency_key") or ""),
    }
