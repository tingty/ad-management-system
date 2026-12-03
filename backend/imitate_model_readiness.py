"""V4.176 模仿创作视频：模型就绪预检（只读，不调用模型、不产生费用）。

背景
----
用户反馈「输入产品链接后提示：未解析成功（模型调用未成功）」，排查发现两类问题：
1. 归因层：真实模型返回内容不可解析时 error_type 漏标，前端只看到兜底文案
   （已在 providers.finalize_invocation / services.landing_failure 修复）。
2. 配置层：analysis / copy 两条配置均为失效 Key（401），原片分析 / 创作脚本 /
   出片三条必选链路都会在各入口被 422 硬门拦截。用户需要一眼看清
   「这次新任务到底会调用哪条模型、哪条没通过测试、去哪修」。

本模块只做第 2 点的**预检展示**：把模仿视频链路涉及的四类用途
（text 产品链接文本分析 / vision 原片视觉分析 / copy 创作脚本 / video 出片）
的当前生效配置与未就绪原因，用与工作坊一致的口径返回给前端。

设计红线
--------
* 只读：不 chat、不出片、不写库；`ready` 只反映配置与连通测试事实。
* 如实：`vision` 与 `text` 目前共用 analysis 配置，必须标注同一 config_id，
  不得伪装成独立视觉模型；video 必须过 is_video_capable 模态校验。
* 不阻断：预检结果仅用于提示。产品链接解析是可选增强，失败仍可用原片产品继续；
  原片分析 / 创作脚本 / 出片的硬门留在各自入口，不在预检层重复拦截。
"""
from __future__ import annotations

from typing import Any, Dict, List


def model_readiness(db) -> Dict[str, Any]:
    """返回模仿创作视频四类模型用途的就绪快照。

    结构：
        {
          "items": [{usage,label,ready,reason,config_id,provider,model,
                     last_test_ok,required,blocks,note}],
          "ready": bool,           # 四类全就绪
          "missing": [label],      # 未就绪用途中文名
          "required_missing": [label],  # 必选链路中未就绪的（产品链接文本解析除外）
          "hint": str,             # 面向用户的可执行建议
        }
    """
    import workshop as cw_workshop
    from providers import _active_config, _pick_config, is_video_capable, _usages_of
    from models import ModelConfig

    rows = db.query(ModelConfig).all()

    def _view(usage: str, cfg, reason: str, *, required: bool, blocks: str, note: str) -> dict:
        item = cw_workshop._cfg_view(cfg, usage, reason)
        item.update({
            "last_test_ok": (bool(cfg.last_test_ok) if cfg else None),
            # V4.184：真实识图探针结论随预检下发，前端可区分「只测了文本」与「真能读图」。
            "vision_probe_ok": (getattr(cfg, "vision_probe_ok", None) if cfg else None),
            "required": required,
            "blocks": blocks,
            "note": note,
        })
        return item

    # text / vision 共用 analysis 配置：如实标注同源，不伪装成两个不同模型。
    from providers import vision_capability
    analysis_cfg = _active_config(db, "analysis")
    analysis_reason = cw_workshop._reason_of(db, "analysis", analysis_cfg)
    text_item = _view("text", analysis_cfg, analysis_reason,
                      required=False, blocks="产品链接解析（可选，失败回退原片产品）",
                      note="产品链接解析复用 analysis 文本模型；该步骤可选，不阻断建任务")
    # V4.183：vision 不再只看「连通测试通过」——真因是 analysis 复用了纯文本模型
    # （deepseek-flash）读不了抽帧图片。这里把图片输入能力纳入 ready 判定：
    # 纯文本/无法确认视觉能力时 ready=false 并给精确原因，杜绝「预检全绿却真失败」。
    vision_reason = analysis_reason
    vision_note = ("与「文本分析」共用同一条 analysis 配置；原片分析要求该配置已通过连通测试，"
                   "且具备图片输入能力；V4.184 起 analysis 用途的测试会加跑真实识图探针"
                   "（绿色圆形识别），探针未通过不算视觉就绪")
    if not vision_reason and analysis_cfg is not None:
        v_state, v_detail = vision_capability(analysis_cfg)
        if v_state == "no":
            # 明确纯文本：真正确定会读图失败，置 ready=false 给精确动作。
            vision_reason = "analysis 配置是纯文本模型，无法解读原片抽帧；请在「大模型配置」改用视觉模型并勾选 analysis"
            vision_note = v_detail
        elif v_state == "unknown":
            # 名称无法确认：不硬判失败（避免误伤真实可用的多模态模型），
            # 但在 note 醒目提示，若原片分析失败优先怀疑视觉能力。
            vision_note = v_detail + "；若原片分析报「不可解析」，请改用已知视觉模型"
    # 按 usages 自动挑选：若有另一条「视觉能力明确 + 测试通过 + 启用」的配置也勾了 analysis，
    # 在 note 里指出可直接切换，减少用户来回试错（不自动改库，配置改动仍需人工确认）。
    vision_alts = []
    for c in rows:
        if c is analysis_cfg or not c.is_active or not getattr(c, "last_test_ok", False):
            continue
        if "analysis" not in _usages_of(c):
            continue
        if vision_capability(c)[0] == "yes":
            vision_alts.append(f"#{c.id} {c.name or c.model}")
    if vision_alts:
        vision_note += "；已检测到可用视觉配置：" + "、".join(vision_alts[:3])
    vision_item = _view("vision", analysis_cfg, vision_reason,
                        required=True, blocks="原片抽帧 A1–A10 分析、成片视觉复核",
                        note=vision_note)

    copy_cfg = _active_config(db, "copy")
    copy_reason = cw_workshop._reason_of(db, "copy", copy_cfg)
    # 与 creation_model_gate 一致：copy 完全未配置时允许复用已通过的 analysis。
    copy_candidates = [c for c in rows if "copy" in _usages_of(c)]
    if copy_cfg is None and not copy_candidates and not analysis_reason:
        copy_reason = ""
        copy_note = "未单独配置文案模型，将复用已通过测试的分析模型"
        copy_view_cfg = analysis_cfg
    else:
        copy_view_cfg = copy_cfg
        copy_note = "创作脚本 C1–C8 由文案模型生成；未配置且未测试通过时不生成假脚本"
    copy_item = _view("copy", copy_view_cfg, copy_reason,
                      required=True, blocks="创作脚本 C1–C8", note=copy_note)

    # video：_pick_config 已内置 is_video_capable 模态校验，文本配置不会接管出片。
    video_cfg = _pick_config(rows, "video")
    video_reason = ""
    if video_cfg is None:
        serving = [c for c in rows if "video" in _usages_of(c)]
        if not serving:
            video_reason = "未配置视频出片模型"
        elif not any(c.is_active for c in serving):
            video_reason = "已配置视频模型但已停用"
        elif not any(is_video_capable(c) for c in serving if c.is_active):
            video_reason = "已勾选的配置不是视频模型（缺视频能力）"
        else:
            video_reason = "配置不完整（缺少 Key / 地址 / 模型）"
    elif video_cfg.last_test_ok is not True:
        video_reason = ("最近一次连通测试未通过" if video_cfg.last_test_ok is False
                        else "尚未测试通过")
    video_item = _view("video", video_cfg, video_reason,
                       required=True, blocks="整片出片（付费提交）",
                       note="必须是具备视频能力的配置且连通测试通过，否则出片入口会 422 拦截")

    items: List[dict] = [text_item, vision_item, copy_item, video_item]
    missing = [i["label"] for i in items if not i["ready"]]
    required_missing = [i["label"] for i in items if i["required"] and not i["ready"]]
    if not required_missing:
        hint = "模型已就绪，可开始创作；产品链接解析如仍失败，请查看返回的模型归因。"
    else:
        hint = ("以下必选模型未就绪：" + "、".join(required_missing) +
                "。请到「系统设置 → 大模型配置」对对应用途点「测试连接」并通过后重试；"
                "产品链接解析失败不会阻断建任务，仍可用原片产品继续或补充一句说明。")
    return {
        "items": items,
        "ready": not missing,
        "missing": missing,
        "required_missing": required_missing,
        "hint": hint,
    }
