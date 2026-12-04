"""V4.81 / P2：持久化创意任务（创作批次 + 视频子任务）与后台 worker。

V4.79 之前视频任务只活在 `routers._CW_VIDEO_JOBS` 这个进程内字典里：刷新页面靠前端
sessionStorage 续命，服务重启就全丢，多进程部署还会「查到另一个进程 404」。本模块把任务
搬进数据库，并用租约 + `next_poll_at` 驱动一个后台 worker：

- 提交只做「落库 + 立即返回 job_id」，HTTP 请求不再等出片（A09 同账号可继续下一份创作）；
- 供应商任务号在拿到的那一刻就落库，重启后按号继续查询，**不重复提交收费任务**（A08/A05）；
- 阶段如实细分 submitting / provider_pending / downloading / validating，不换算成假百分比；
- 成功条件与 P0 一致：必须落盘并通过 `save_video_media` 校验、资产行已持久化；
- 请求结果不明（超时、连续查询失败）进 `needs_attention` 待核实，保留供应商任务号可续查；
  只有「提交后未及回写就崩溃」这种真不明的情况才要求人工核实，绝不自动重提。

事实边界（不夸大）：worker 是**单进程协程**，不是分布式队列；租约用于避免多 worker /
多进程重复消费，图片仍走 `job_service` 的老链路，本次只把视频纳入持久队列。
"""
from __future__ import annotations

import asyncio
import os
import uuid
from typing import Optional
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from database import SessionLocal
from models import GenerationJob, CreativeBatch, CreativeAsset, utcnow
from job_service import IdempotencyConflict, payload_hash_of
from providers import (
    VideoPipelineError, save_video_media, video_provider_of_config, _active_config,
)
# V4.94 阶段三：成片抽帧 + 真实视觉复核门（无结果 / 不可用时明确标记，不冒充已复核）
from video_vision_audit import audit_video_vision
# V4.84：交付时用生成前冻结的 spec_ref 复核平台规格（与即时出片链路共用同一份标准库）
from media_spec_library import validate_video_delivery as spec_validate_delivery

# ---------------- 常量 ----------------
ACTIVE = ("queued", "running")
TERMINAL = ("succeeded", "failed", "canceled", "needs_attention")
# V4.145：worker 接管的视频类任务 kind。imitate_video（模仿创作视频）与 video 共用
# 同一租约 worker / 状态机 / 续查逻辑，仅在业务语义上区分，不新增进程内任务字典。
VIDEO_KINDS = ("video", "imitate_video")
LEASE_SECONDS = 300          # 单次领取的租约：足够覆盖一次下载 + 校验
WORKER_TICK = 1.5            # worker 轮询间隔（秒）
VIDEO_CONCURRENCY = 2        # 同一供应商配置下并发出片上限（超出的排队，不无限 create_task）
MAX_CLAIM_PER_TICK = 4
DEFAULT_POLL_INTERVAL = 3.0
MAX_POLL_INTERVAL = 15.0
# 结果不明但**可续查**的错误码：保持任务在待核实，可「继续查询」取回原成片
NEEDS_ATTENTION_CODES = {"POLL_TIMEOUT", "POLL_UNREACHABLE", "DOWNLOAD_FAILED",
                         "RATE_LIMITED", "PROVIDER_ERROR", "STORAGE_FAILED", "SUBMIT_UNKNOWN"}

STAGE_LABEL = {
    # V4.148 · 模仿创作视频：创作脚本与确认闸门（均未进入付费提交）
    "creation_pending": "创作脚本生成中",
    "creation_unavailable": "创作脚本不可用",
    "creation_confirmed": "已确认待生成",
    "submitting": "提交中",
    "provider_pending": "模型生成中",
    "downloading": "下载校验中",
    "validating": "下载校验中",
    "completed": "已完成",
}
# V4.83 / C05：交付时长容差（工程验收策略，不是任何媒体平台的官方容差）。
# 实测时长与用户所选目标差在容差内才算合格成片；超出时保留原片但判 needs_attention /
# DURATION_MISMATCH，绝不让 5s 原片以 15s 的名义标成 succeeded。可用环境变量覆盖。
try:
    DURATION_TOLERANCE_SEC = max(0.0, float(os.getenv("CW_VIDEO_DURATION_TOLERANCE", "0.5") or 0.5))
except (TypeError, ValueError):
    DURATION_TOLERANCE_SEC = 0.5

_RUNNING: set[str] = set()      # 本进程正在驱动的 job_id，避免同一 tick 内被重复领取
_WORKER: asyncio.Task | None = None


def _now():
    """当前 UTC 时间（**naive**）。

    SQLite 的 DATETIME 不保存时区，写进去再读出来是无时区值；如果一边用 aware 一边用
    naive 比较，会直接抛 "can't compare offset-naive and offset-aware datetimes"。
    本模块统一用 naive UTC，读出来的库值也按同一形态参与比较。
    """
    return utcnow().replace(tzinfo=None)


def _n(dt):
    """把库里的时间规整成 naive（用于与 `_now()` 比较）。"""
    if dt is None:
        return None
    return dt.replace(tzinfo=None) if getattr(dt, "tzinfo", None) else dt


def _uid(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex[:20]


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else (None if v is None else str(v))


# ============================ 创建 ============================
def create_batch(db: Session, user, payload: dict) -> dict:
    """先建批次头（图片与视频都要排队时用）：返回 batch_id 供各子任务挂载。"""
    batch = CreativeBatch(
        batch_id=_uid("cb_"), owner_id=getattr(user, "id", None),
        owner_name=(getattr(user, "display_name", None) or getattr(user, "username", "") or ""),
        draft_id=str(payload.get("draft_id") or "")[:40],
        product_name=str(payload.get("product_name") or "")[:200],
        source_url=str(payload.get("source_url") or "")[:1000],
        material_types=[str(x) for x in (payload.get("material_types") or [])][:4],
        platforms=[str(x) for x in (payload.get("platforms") or [])][:8],
        status="queued", created_at=_now(), updated_at=_now(),
    )
    db.add(batch)
    db.commit()
    db.refresh(batch)
    return batch_to_dict(batch, [])


def _attach_batch(db: Session, user, batch_id: str, material: str,
                  platforms: list) -> Optional[CreativeBatch]:
    """把子任务挂到已存在的批次上（只允许挂自己的批次）。"""
    batch = (db.query(CreativeBatch)
             .filter_by(batch_id=batch_id, owner_id=getattr(user, "id", None)).first())
    if not batch:
        return None
    types = list(batch.material_types or [])
    if material and material not in types:
        types.append(material)
    batch.material_types = types
    plats = list(batch.platforms or [])
    for p in platforms or []:
        if p and p not in plats:
            plats.append(p)
    batch.platforms = plats[:8]
    batch.updated_at = _now()
    return batch


def create_video_batch(db: Session, user, payload: dict, *, idempotency_key: str = "",
                       draft_id: str = "", batch_id: str = "") -> tuple[CreativeBatch, GenerationJob, bool]:
    """创建视频子任务（可挂到已有批次）。同幂等键 + 同内容 → 返回原任务（不重复收费）。"""
    owner = getattr(user, "id", None)
    raw = (idempotency_key or "").strip()[:180]
    key = f"u{int(owner or 0)}:v:{raw}" if raw else _uid("idem_")
    snapshot = {
        "product": str(payload.get("product") or ""),
        "platform": str(payload.get("platform") or ""),
        "prompt": str(payload.get("prompt") or ""),
        "meta": payload.get("meta") or {},
        "plan": payload.get("plan") or {},
        "analysis": payload.get("analysis") or {},
        "options": payload.get("options") or {},
        "source_url": str(payload.get("source_url") or ""),
        "aspect": str(payload.get("aspect") or ""),
        "duration": int(payload.get("duration") or 15),
        "reference_image": str(payload.get("reference_image") or ""),
    }
    digest = payload_hash_of(snapshot)

    if raw:
        old = db.query(GenerationJob).filter_by(idempotency_key=key).first()
        if old:
            if old.payload_hash and old.payload_hash != digest:
                raise IdempotencyConflict(old.job_id, old.payload_hash, digest)
            batch = db.query(CreativeBatch).filter_by(batch_id=old.batch_id).first()
            return batch, old, False

    filename = f"cw_video_{int(owner or 0)}_{int(_now().timestamp())}_{uuid.uuid4().hex[:8]}.mp4"
    batch = _attach_batch(db, user, batch_id, "video",
                          [snapshot["platform"]] if snapshot["platform"] else []) if batch_id else None
    if batch is None:
        batch = CreativeBatch(
            batch_id=_uid("cb_"), owner_id=owner,
            owner_name=(getattr(user, "display_name", None) or getattr(user, "username", "") or ""),
            draft_id=draft_id or "", product_name=snapshot["product"][:200],
            source_url=snapshot["source_url"][:1000],
            material_types=["video"],
            platforms=[snapshot["platform"]] if snapshot["platform"] else [],
            status="queued", created_at=_now(), updated_at=_now(),
        )
        db.add(batch)
        db.flush()

    cfg = _video_config(db)
    job = GenerationJob(
        job_id=_uid("job_"), idempotency_key=key, payload_hash=digest,
        kind="video", batch_id=batch.batch_id, status="queued", stage="submitting",
        owner_id=owner,
        owner_name=batch.owner_name,
        provider_config_id=getattr(cfg, "id", None),
        provider_model=getattr(cfg, "model", None),
        request_json={**snapshot, "filename": filename},
        next_poll_at=_now(), attempts=0, progress=0,
        created_at=_now(), updated_at=_now(),
    )
    db.add(job)
    db.flush()
    _recount(db, batch)
    db.commit()
    db.refresh(batch)
    db.refresh(job)
    return batch, job, True


def _video_config(db: Session):
    """取当前生效的视频模型配置（与 providers.get_video 同一判定，但这里要拿 id 落库）。"""
    try:
        from providers import _active_config
        cfg = _active_config(db, "video")
        if cfg and cfg.api_key and cfg.base_url and cfg.model:
            return cfg
    except Exception:
        pass
    return None


# ============================ 查询视图 ============================
IMG_STAGE_LABEL = {"queued": "排队中", "running": "生成中", "succeeded": "已完成",
                  "partial_success": "部分完成", "failed": "失败", "canceled": "已停止"}


def job_to_task(job: GenerationJob) -> dict:
    """子任务视图：图片与视频共用一套字段，前端只按 kind 区分展示。"""
    meta = job.request_json or {}
    result = job.result_json or {}
    is_video = (job.kind or "") in VIDEO_KINDS
    assets = [a for a in (result.get("assets") or []) if isinstance(a, dict)]
    if not is_video and not assets:
        # 图片任务的结果是 images 数组；统一映射成 assets，前端不必写两套渲染
        assets = [{"asset_id": a.get("asset_id") or a.get("file") or "",
                   "url": a.get("url") or f"/files/{a.get('file')}",
                   "caption": a.get("placement") or "", "kind": "image",
                   "size": a.get("size") or ""}
                  for a in (result.get("images") or []) if isinstance(a, dict)]
    # V4.107 / 方案F（B04 部分成功口径）：逐尺寸任务结果是服务端唯一事实，
    # 请求多少 / 合格多少 / 待处理多少按它统计；前端不再用「有没有图」猜成功与否。
    tally: dict = {}
    _tr = [x for x in (result.get("task_results") or []) if isinstance(x, dict)]
    if not is_video and _tr:
        _ok = ("ok", "succeeded")
        _bad = ("failed", "needs_attention", "needs_revision")
        tally = {
            "requested": len(_tr),
            "ok": sum(1 for x in _tr if str(x.get("status") or "") in _ok),
            "failed": sum(1 for x in _tr if str(x.get("status") or "") in _bad),
            "pending": sum(1 for x in _tr if str(x.get("status") or "")
                           in ("queued", "running", "submitted", "processing")),
            "issues": [{"size": x.get("size") or "", "status": str(x.get("status") or ""),
                        "reason": x.get("error") or ""}
                       for x in _tr if str(x.get("status") or "") not in _ok][:12],
        }
    # V4.83 / C04：终态以 status 为准，杜绝「succeeded 却显示下载校验中」。
    # stage 仍是执行轨迹（供排查），但面向用户的标签在终态一律取终态语义。
    task_status = job.status or ""
    if task_status in TERMINAL:
        stage_label = ("时长未达标" if job.error_code == "DURATION_MISMATCH"
                       else "规格未达标" if job.error_code == "SPEC_MISMATCH"
                       else "画面文字未通过" if job.error_code == "TEXT_VISION_MISMATCH"
                       # V4.115：手动停止单列标记，方便在「需处理」里查询
                       else "手动停止" if job.error_code == "MANUAL_STOP"
                       else {"succeeded": "已完成", "needs_attention": "待核实",
                             "failed": "失败", "canceled": "已停止"}.get(task_status, task_status))
    elif is_video:
        stage_label = STAGE_LABEL.get(job.stage or "") or (job.stage or "")
    else:
        stage_label = IMG_STAGE_LABEL.get(task_status, task_status)
    return {
        "job_id": job.job_id,
        "batch_id": job.batch_id or "",
        "kind": job.kind or "",
        "status": job.status or "",
        "stage": job.stage or "",
        "stage_label": stage_label,
        "success_count": len(assets),
        "provider_model": job.provider_model or "",
        "provider_task_id": job.provider_task_id or "",
        "provider_request_id": job.provider_request_id or "",
        "last_provider_status": job.last_provider_status or "",
        "error_code": job.error_code or "",
        "error_stage": job.error_stage or "",
        "error_message": job.error_message or "",
        "error_action": job.error_action or "",
        # 时长未达标靠「重新生成」换一次新出片，重复续查同一厂商任务不会改变成片时长。
        "can_repoll": (bool(job.provider_task_id) and task_status in ("needs_attention", "failed")
                       and job.error_code != "DURATION_MISMATCH"),
        "can_redownload": bool((result.get("media") or {}).get("url")
                               or (result.get("media") or {}).get("b64")),
        "assets": assets,
        "tally": tally,
        "duration_sec": result.get("duration_sec") or 0,
        "duration_source": result.get("duration_source") or "",
        "requested_duration": result.get("requested_duration") or 0,
        "measured_duration": result.get("measured_duration") or result.get("duration_sec") or 0,
        "delivery_status": result.get("delivery_status") or ("compliant" if task_status == "succeeded" else ""),
        # V4.175/R19：文件生成成功 ≠ 广告可投放，统一交付等级随任务事实下发。
        "deliverable_grade": result.get("deliverable_grade") or (
            "ok" if task_status == "succeeded" else ""),
        "evidence_gate": result.get("evidence_gate") or "",
        # V4.175/R17：渲染等待起点与总耗时分开，不用创建时间冒充供应商受理时间。
        "provider_submitted_at": (job.provider_submitted_at.isoformat()
                                  if getattr(job, "provider_submitted_at", None) else ""),
        "duration_tolerance_sec": result.get("duration_tolerance_sec") or 0,
        "spec_check": result.get("spec_check") or {},
        "spec_ref": result.get("spec_ref") or {},
        # V4.94 阶段二：播放器据此处逐字叠加品牌名 / CTA，不改动原片。
        "text_overlay": result.get("text_overlay") or {},
        # V4.94 阶段三：成片画面文字复核结论（ok / violation / unavailable / skipped）
        "vision_audit": result.get("vision_audit") or {},
        "note": result.get("note") or "",
        "attempts": int(job.attempts or 0),
        "retry_of": job.retry_of or "",
        "created_at": _iso(job.created_at),
        "updated_at": _iso(job.updated_at),
        "finished_at": _iso(job.finished_at),
    }


def batch_to_dict(batch: CreativeBatch, jobs: list[GenerationJob]) -> dict:
    subs = [job_to_task(j) for j in jobs]
    ok = sum(1 for s in subs if s["status"] in ("succeeded", "partial_success"))
    active = [s for s in subs if s["status"] in ACTIVE]
    head = next((s for s in active), None) or (subs[0] if subs else None)
    return {
        "batch_id": batch.batch_id,
        "product_name": batch.product_name or "",
        "source_url": batch.source_url or "",
        "material_types": batch.material_types or [],
        "platforms": batch.platforms or [],
        "status": batch.status or "",
        "draft_id": batch.draft_id or "",
        "created_at": _iso(batch.created_at),
        "updated_at": _iso(batch.updated_at),
        "finished_at": _iso(batch.finished_at),
        "success_count": ok,
        "total_count": len(subs),
        "active_stage": (head or {}).get("stage", ""),
        "active_stage_label": (head or {}).get("stage_label", ""),
        "error_code": next((s["error_code"] for s in subs if s["error_code"]), ""),
        "error_action": next((s["error_action"] for s in subs if s["error_action"]), ""),
        "subtasks": subs,
    }


def list_batches(db: Session, user, *, status: str = "", cursor: str = "",
                 limit: int = 20) -> dict:
    """本人创作批次列表；status = active / done / needs（进行中 / 已完成 / 需处理）。"""
    limit = max(1, min(int(limit or 20), 50))
    q = db.query(CreativeBatch).filter(CreativeBatch.owner_id == getattr(user, "id", None))
    groups = {
        "active": ("queued", "running"),
        "done": ("done", "partial"),
        "needs": ("needs_attention", "failed", "canceled"),
    }
    if status in groups:
        q = q.filter(CreativeBatch.status.in_(groups[status]))
    if cursor:
        try:
            q = q.filter(CreativeBatch.id < int(cursor))
        except (TypeError, ValueError):
            pass
    rows = q.order_by(CreativeBatch.id.desc()).limit(limit + 1).all()
    more = len(rows) > limit
    rows = rows[:limit]
    jobs = _jobs_of(db, [b.batch_id for b in rows])
    items = [batch_to_dict(b, jobs.get(b.batch_id, [])) for b in rows]
    active_count = (db.query(CreativeBatch)
                    .filter(CreativeBatch.owner_id == getattr(user, "id", None),
                            CreativeBatch.status.in_(groups["active"]))
                    .count())
    return {"items": items, "next_cursor": (str(rows[-1].id) if more and rows else ""),
            "active_count": active_count}


def recount_all_batches(db: Session) -> int:
    """V4.102 / B01：可重复执行的批次状态重算迁移。

    历史图片批次在子任务成功后未触发 _recount，status 滞留 queued。本函数对所有批次
    按当前子任务状态重算（幂等），供启动时调用修复历史数据；不影响正在执行的任务——
    有 ACTIVE 子任务时 _recount 仍判 running/queued。返回重算了几个批次。
    """
    batches = db.query(CreativeBatch).all()
    changed = 0
    for batch in batches:
        before = batch.status
        _recount(db, batch, commit=False)
        if batch.status != before:
            changed += 1
    if changed:
        db.commit()
    return changed


def _jobs_of(db: Session, batch_ids: list[str]) -> dict[str, list[GenerationJob]]:
    if not batch_ids:
        return {}
    out: dict[str, list[GenerationJob]] = {}
    for j in (db.query(GenerationJob)
              .filter(GenerationJob.batch_id.in_(batch_ids))
              .order_by(GenerationJob.id.asc()).all()):
        out.setdefault(j.batch_id, []).append(j)
    return out


def get_batch(db: Session, user, batch_id: str) -> dict:
    batch = (db.query(CreativeBatch)
             .filter_by(batch_id=batch_id, owner_id=getattr(user, "id", None)).first())
    if not batch:
        raise LookupError("batch_not_found")
    return batch_to_dict(batch, _jobs_of(db, [batch.batch_id]).get(batch.batch_id, []))


def active_count(db: Session, user) -> int:
    return (db.query(CreativeBatch)
            .filter(CreativeBatch.owner_id == getattr(user, "id", None),
                    CreativeBatch.status.in_(ACTIVE)).count())


# ============================ 重试 ============================
def retry(db: Session, user, batch_id: str, job_id: str, action: str) -> dict:
    """分项重试：repoll（继续查询原任务）/ redownload（只重下）/ regenerate（重新生成）。"""
    batch = (db.query(CreativeBatch)
             .filter_by(batch_id=batch_id, owner_id=getattr(user, "id", None)).first())
    if not batch:
        raise LookupError("batch_not_found")
    job = (db.query(GenerationJob)
           .filter_by(job_id=job_id, batch_id=batch_id,
                      owner_id=getattr(user, "id", None)).first())
    if not job:
        raise LookupError("job_not_found")
    if job.status in ACTIVE:
        raise ValueError("任务仍在执行中，无需重试")

    if action == "repoll":
        if not job.provider_task_id:
            raise ValueError("该任务没有供应商任务号，无法续查；请重新生成")
        job.status, job.stage = "queued", "provider_pending"
        job.next_poll_at, job.lease_until = _now(), None
        # 记录重查起点：_drive 的业务期限（waited > deadline）从 repoll 时刻重新起算，
        # 否则历史遗留任务会因 created_at 太老而在真正查询前就被误判 POLL_TIMEOUT。
        job.request_json = dict(job.request_json or {})
        job.request_json["repoll_at"] = _iso(_now())
        _clear_error(job)
    elif action == "redownload":
        media = (job.result_json or {}).get("media") or {}
        if not (media.get("url") or media.get("b64")):
            raise ValueError("该任务没有保留成片地址，无法只重下；请继续查询或重新生成")
        job.status, job.stage = "queued", "downloading"
        job.next_poll_at, job.lease_until = _now(), None
        _clear_error(job)
    elif action == "regenerate":
        # 重新生成 = 新的执行 ID + 新的供应商任务（会产生新费用），与上面两种严格区分
        snap = dict(job.request_json or {})
        snap["filename"] = (f"cw_video_{int(job.owner_id or 0)}_"
                            f"{int(_now().timestamp())}_{uuid.uuid4().hex[:8]}.mp4")
        new = GenerationJob(
            job_id=_uid("job_"), idempotency_key=_uid("idem_"),
            payload_hash=job.payload_hash, kind="video", batch_id=batch.batch_id,
            status="queued", stage="submitting", owner_id=job.owner_id,
            owner_name=job.owner_name, provider_config_id=job.provider_config_id,
            provider_model=job.provider_model, request_json=snap, retry_of=job.job_id,
            next_poll_at=_now(), attempts=0, progress=0,
            created_at=_now(), updated_at=_now(),
        )
        db.add(new)
        _recount(db, batch)
        db.commit()
        db.refresh(new)
        return job_to_task(new)
    else:
        raise ValueError("未知的重试动作：" + str(action))

    job.updated_at = _now()
    _recount(db, batch)
    db.commit()
    db.refresh(job)
    return job_to_task(job)


def cancel(db: Session, user, batch_id: str, job_id: str = "", reason: str = "user") -> dict:
    """停止后续步骤（不做供应商取消：厂商无取消接口时，在途任务仍可能完成并计费）。

    V4.115：reason="user" 表示用户在任务栏手动停止，落 `error_code=MANUAL_STOP` 作为
    可查询标记（区分系统自动取消 CANCELED）；status 仍为 canceled，保持 TERMINAL /
    worker 既有语义不变。理由只做标记，不影响状态机。
    """
    batch = (db.query(CreativeBatch)
             .filter_by(batch_id=batch_id, owner_id=getattr(user, "id", None)).first())
    if not batch:
        raise LookupError("batch_not_found")
    manual = str(reason or "user").strip().lower() == "user"
    code = "MANUAL_STOP" if manual else "CANCELED"
    stage = "manual_stopped" if manual else "canceled"
    message = ("已手动停止（用户操作）；若供应商已在渲染，该任务仍可能完成并计费"
               if manual else "已停止后续步骤；若供应商已在渲染，该任务仍可能完成并计费")
    q = db.query(GenerationJob).filter_by(batch_id=batch_id,
                                          owner_id=getattr(user, "id", None))
    if job_id:
        q = q.filter_by(job_id=job_id)
    rows = q.all()
    for j in rows:
        if j.status in ACTIVE:
            j.cancel_requested = True
            j.status = "canceled"
            j.stage = stage
            j.finished_at = _now()
            j.error_code, j.error_stage = code, stage
            j.error_message = message
            j.error_action = ""
            j.updated_at = _now()
    _recount(db, batch)
    db.commit()
    return get_batch(db, user, batch_id)


def _clear_error(job: GenerationJob):
    job.error_code = job.error_stage = job.error_message = job.error_action = ""
    job.finished_at = None


# ============================ 批次聚合 ============================
def _recount(db: Session, batch: CreativeBatch, commit: bool = False):
    jobs = _jobs_of(db, [batch.batch_id]).get(batch.batch_id, [])
    states = [j.status or "" for j in jobs]
    if not jobs:
        batch.status = "queued"
    elif any(s in ACTIVE for s in states):
        batch.status = "running" if any(s == "running" for s in states) else "queued"
    elif any(s == "needs_attention" for s in states):
        batch.status = "needs_attention"
    elif all(s == "succeeded" for s in states):
        batch.status = "done"
    elif any(s in ("succeeded", "partial_success") for s in states):
        batch.status = "partial"
    elif all(s == "canceled" for s in states):
        batch.status = "canceled"
    else:
        batch.status = "failed"
    if batch.status in ("done", "partial", "failed", "canceled") and not batch.finished_at:
        batch.finished_at = _now()
    batch.updated_at = _now()
    if commit:
        db.commit()


# ============================ 执行 ============================
def _claim(batch_ids_limit: int = MAX_CLAIM_PER_TICK) -> list[str]:
    """领取到期任务：租约原子的 UPDATE，再按供应商配置限制并发。"""
    db = SessionLocal()
    claimed: list[str] = []
    try:
        now = _now()
        # 已在跑（本进程）或他进程租约未到期的任务不领
        busy = {}
        for j in (db.query(GenerationJob)
                  .filter(GenerationJob.kind.in_(VIDEO_KINDS),
                          GenerationJob.status == "running").all()):
            if _n(j.lease_until) and _n(j.lease_until) > now:
                busy[j.provider_config_id] = busy.get(j.provider_config_id, 0) + 1
        rows = (db.query(GenerationJob)
                .filter(GenerationJob.kind.in_(VIDEO_KINDS),
                        GenerationJob.status.in_(ACTIVE),
                        GenerationJob.next_poll_at.isnot(None),
                        GenerationJob.next_poll_at <= now)
                .order_by(GenerationJob.next_poll_at.asc())
                .limit(batch_ids_limit * 6).all())
        for j in rows:
            if len(claimed) >= batch_ids_limit:
                break
            if j.job_id in _RUNNING:
                continue
            if busy.get(j.provider_config_id, 0) >= VIDEO_CONCURRENCY:
                continue
            upd = (db.query(GenerationJob)
                   .filter(GenerationJob.job_id == j.job_id,
                           GenerationJob.status.in_(ACTIVE))
                   .filter((GenerationJob.lease_until.is_(None))
                           | (GenerationJob.lease_until < now))
                   .update({"lease_until": now + timedelta(seconds=LEASE_SECONDS),
                            "heartbeat_at": now,
                            "next_poll_at": now + timedelta(seconds=WORKER_TICK),
                            "status": "running",
                            "attempts": (j.attempts or 0) + 1,
                            "updated_at": now}, synchronize_session=False))
            db.commit()
            if upd:
                claimed.append(j.job_id)
                busy[j.provider_config_id] = busy.get(j.provider_config_id, 0) + 1
    finally:
        db.close()
    return claimed


async def run_one(job_id: str) -> None:
    if job_id in _RUNNING:
        return
    _RUNNING.add(job_id)
    db = SessionLocal()
    try:
        job = db.query(GenerationJob).filter_by(job_id=job_id).first()
        if not job or job.status not in ACTIVE:
            return
        await _drive(db, job)
    except Exception as e:                     # 兜底：任何未分类异常都要落到任务上，不能静默
        try:
            db.rollback()
            job = db.query(GenerationJob).filter_by(job_id=job_id).first()
            if job:
                _fail(db, job, VideoPipelineError(
                    "PROVIDER_ERROR", f"后台执行异常：{type(e).__name__}: {e}", stage=job.stage or ""))
        except Exception:
            pass
    finally:
        # 释放租约：本次领取的这一步已经做完，下一次由 next_poll_at 决定何时再领。
        # 不释放的话，同一个任务会被自己的 300s 租约挡在门外，直到租约过期才能续查。
        try:
            db.query(GenerationJob).filter_by(job_id=job_id).update(
                {"lease_until": None}, synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
        db.close()
        _RUNNING.discard(job_id)


async def _drive(db: Session, job: GenerationJob) -> None:
    if job.cancel_requested:
        job.status, job.stage, job.finished_at = "canceled", "canceled", _now()
        _recount(db, _batch_of(db, job), commit=True)
        return

    snap = job.request_json or {}
    evidence = dict(job.evidence_json or {})
    evidence.setdefault("polls", [])
    stage = job.stage or "submitting"

    # V4.147 · 模仿创作视频：分析脚本阶段（真实视觉模型，绝不进视频提交分支）。
    # analysis_pending 由端点在 422 硬门后置位；分析完成停在 analysis_ready 交 V4.148。
    if (job.kind or "") == "imitate_video" and stage in ("analysis_pending",):
        try:
            from imitate_analysis_script import analyze_and_store
            result = await analyze_and_store(db, job)
        except Exception as e:
            _fail(db, job, VideoPipelineError(
                "ANALYSIS_ERROR", "分析阶段异常：" + type(e).__name__ + ": " + str(e)[:120],
                stage="analysis"))
            return
        if result.get("status") == "ok":
            job.stage, job.status = "analysis_ready", "queued"
            job.progress = 30
            job.result_json = {**(job.result_json or {}),
                               "analysis_script_id": result.get("script_id"),
                               "analysis_cached": bool(result.get("cached"))}
            job.error_code = job.error_message = None
        else:
            job.stage, job.status = "analysis_unavailable", "needs_attention"
            job.error_code, job.error_stage = "ANALYSIS_UNAVAILABLE", "analysis"
            job.error_message = str(result.get("reason") or "分析不可用")[:500]
            job.error_action = "请先在「系统设置 → 大模型配置」完成 analysis 用途测试并通过后重试"

        # V4.165/F05：缓存命中与非缓存两路共用同一推进函数，避免缓存命中后断流。
        # 该函数只校验创作前置并置 creation_pending，绝不进入视频提交 / 付费分支。
        if (result.get("status") == "ok" and (job.request_json or {}).get("auto_pipeline")):
            import imitate_creation_script as ics
            ics.advance_after_analysis(db, job)
        else:
            job.next_poll_at = None   # 非自动任务停在本阶段，禁止空转轮询
        job.updated_at = _now()
        db.commit()
        return

    # V4.148 · 模仿创作视频：创作脚本 C1–C8（统一文本模型，拒绝 Mock/Fallback）。
    # 完成后停在 awaiting_confirm 等用户闸门；确认后也只到 creation_confirmed，
    # 绝不在此进入 _provider / submit_job（V4.149 才接逐镜生成）。
    if (job.kind or "") == "imitate_video" and stage in ("creation_pending",):
        try:
            from imitate_creation_script import generate_and_store
            result = await generate_and_store(db, job)
        except Exception as e:
            _fail(db, job, VideoPipelineError(
                "CREATION_ERROR", "创作脚本阶段异常：" + type(e).__name__ + ": " + str(e)[:120],
                stage="creation"))
            return
        if result.get("status") == "ok":
            job.stage, job.status = "awaiting_confirm", "queued"
            job.progress = 60
            job.result_json = {**(job.result_json or {}),
                               "creation_script_id": result.get("script_id"),
                               "creation_status": "ready",
                               "creation_cached": bool(result.get("cached"))}
            job.error_code = job.error_message = None
        else:
            job.stage, job.status = "creation_unavailable", "needs_attention"
            job.error_code, job.error_stage = "CREATION_UNAVAILABLE", "creation"
            reason = str(result.get("reason") or "创作脚本不可用")[:500]
            job.error_message = reason
            # V4.168/P0-B：按真实原因给出唯一动作，避免把所有失败都误指为模型未配置。
            try:
                from imitate_creation_script import creation_error_action
                job.error_action = creation_error_action(reason)
            except Exception:
                job.error_action = "请点「重试生成脚本」；若反复失败请检查任务配置"
            # V4.168/P1：保留原始返回片段供取证（脱敏），不臆造脚本。
            excerpt = str(result.get("raw_excerpt") or "")[:600]
            if excerpt:
                job.result_json = {**(job.result_json or {}), "creation_raw_excerpt": excerpt}
        job.next_poll_at = None   # 本版没有后续自动阶段，禁止空转
        job.updated_at = _now()
        db.commit()
        return

    if stage in ("submitting", ""):
        prov = _provider(db, job)
        if prov is None:
            _fail(db, job, VideoPipelineError(
                "CONFIG_MISSING", "视频模型配置已失效（被删除或不再启用）", stage="config"))
            return
        try:
            sub = await prov.submit_job(snap.get("prompt") or "", snap.get("meta") or {}, evidence)
        except VideoPipelineError as e:
            _fail(db, job, e)
            return
        job.evidence_json = sub.get("evidence") or evidence
        job.provider_request_id = (sub.get("request_id") or "")[:200]
        job.attempts = int(job.attempts or 0)
        # V4.175/R17：供应商已受理的第一时刻立即落库；渲染等待只从这里起算。
        # repoll_at 只是「继续查询」的独立窗口，不覆盖首次受理时刻。
        _submitted_at = _now()
        job.provider_submitted_at = _submitted_at
        _req_snap = dict(job.request_json or {})
        _req_snap["repoll_at"] = _submitted_at.isoformat()
        job.request_json = _req_snap
        if sub["mode"] == "sync":
            # V4.165/F07：合并写，保留分析/创作脚本 ID 与确认幂等键的溯源。
            job.result_json = {**(job.result_json or {}), "media": sub.get("media") or {}}
            job.stage, job.status = "downloading", "running"
        else:
            # 供应商任务号在第一时间落库：重启后据此续查，绝不重新提交
            job.provider_task_id = (sub.get("task_id") or "")[:200]
            job.stage, job.status = "provider_pending", "running"
            job.last_provider_status = "PENDING"
        job.next_poll_at = _now()
        job.updated_at = _now()
        db.commit()
        return

    if stage == "provider_pending":
        task_id = job.provider_task_id or ""
        prov = _provider(db, job)
        if prov is None:
            _fail(db, job, VideoPipelineError(
                "CONFIG_MISSING", "视频模型配置已失效（被删除或不再启用）", stage="config"))
            return
        if not task_id:
            # 有任务号才有资格查询；没号说明上次提交结果不明，交给人工核实，禁止自动重提
            _fail(db, job, VideoPipelineError(
                "SUBMIT_UNKNOWN", "上次提交未记录供应商任务号（可能在回写前中断）",
                stage="submit"))
            return
        request = prov.plan_request(snap.get("prompt") or "", snap.get("meta") or {})
        # 业务期限：超过后转「待核实」而不是判失败 —— 供应商可能仍在渲染，保留任务号可续查
        deadline_sec = float((getattr(prov, "params", {}) or {}).get("job_deadline_sec")
                             or max(request["poll_timeout"] * 2, 300))
        _repoll_t0 = None
        try:
            _rp = (job.request_json or {}).get("repoll_at")
            _repoll_t0 = datetime.fromisoformat(_rp) if _rp else None
        except Exception:
            _repoll_t0 = None
        # V4.175/R17：优先「供应商受理时刻」；旧任务无可信时刻时用本次观察起点，
        # 绝不把任务创建时间（包含分析/脚本编辑/用户停留）当渲染等待时间。
        _wait_t0 = (_n(job.provider_submitted_at) if hasattr(job, "provider_submitted_at") else None) \
            or _n(_repoll_t0) or _now()
        waited = (_now() - _wait_t0).total_seconds()
        if waited > deadline_sec:
            _fail(db, job, VideoPipelineError(
                "POLL_TIMEOUT",
                f"已等待 {int(waited)} 秒仍未出片（task_id={task_id}），厂商侧可能仍在渲染",
                stage="provider_pending", task_id=task_id, evidence=job.evidence_json or {}))
            return
        try:
            r = await prov.poll_job(task_id, request, evidence)
        except VideoPipelineError as e:
            _fail(db, job, e)
            return
        job.evidence_json = r.get("evidence") or evidence
        job.last_provider_status = (r.get("status") or "")[:40] or job.last_provider_status
        if r["state"] == "succeeded":
            # V4.165/F07：合并写，避免归档后丢失脚本关联与确认记录。
            job.result_json = {**(job.result_json or {}), "media": r.get("media") or {}}
            job.stage, job.status = "downloading", "running"
            job.next_poll_at = _now()
        elif r["state"] == "failed":
            _fail(db, job, VideoPipelineError(
                "PROVIDER_REJECTED",
                f"厂商回报任务失败（{r.get('status')}）：{r.get('message') or ''}",
                stage="provider_pending", task_id=task_id, evidence=job.evidence_json))
            return
        else:
            interval = min(request["poll_interval"] * max(1, int(job.attempts or 1)) ** 0.35,
                           MAX_POLL_INTERVAL)
            job.next_poll_at = _now() + timedelta(seconds=interval)
            if r["state"] == "unreachable":
                job.last_provider_status = ("查询失败：" + (r.get("reason") or ""))[:40]
        job.updated_at = _now()
        db.commit()
        return

    if stage in ("downloading", "validating"):
        media = ((job.result_json or {}).get("media") or {})
        filename = snap.get("filename") or f"cw_video_{uuid.uuid4().hex[:8]}.mp4"
        job.stage = "downloading"
        db.commit()
        try:
            saved = await save_video_media(media.get("url") or "", media.get("b64") or "",
                                           filename, evidence)
        except VideoPipelineError as e:
            _fail(db, job, e)
            return
        except Exception as e:
            _fail(db, job, VideoPipelineError(
                "STORAGE_FAILED", f"成片落盘异常：{type(e).__name__}: {e}", stage="downloading"))
            return
        job.stage = "validating"
        verdict = _duration_verdict(snap, saved)
        # V4.84：用生成前冻结的 spec_ref（在 meta 里）复核平台规格，与即时出片链路共用标准库。
        # 只有官方已核验（A 级）规则越界才构成硬失败；B/C 级只作为提示，不冒充官方硬规则。
        spec_ref = (snap.get("meta") or {}).get("spec_ref") or {}
        spec_check = spec_validate_delivery(spec_ref, saved.get("duration_sec") or 0,
                                            saved.get("output_aspect") or "") if spec_ref else {}
        spec_hard_fail = verdict["ok"] and spec_check.get("status") == "hard_fail"
        # V4.94 阶段三：成片抽帧视觉复核。只有真实识别出画面文字才判违规；
        # 视觉工具不可用只标 unavailable，不冒充"已复核通过"，也不误伤成片。
        vision = await _vision_audit_of(db, snap, saved)
        vision_fail = vision.get("status") == "violation"
        # V4.184：成片四维质量报告（只报告，不自动重渲染、不二次扣费）。
        quality = await _quality_report_of(db, snap, saved)
        # V4.175/R19：证据不足/复核不可用不再被当成「已检查通过」。
        # 技术生成成功可以保留成片，但交付等级降为 draft，不计入可投放成品。
        _snap_meta = snap.get("meta") or {}
        evidence_status = (str(_snap_meta.get("evidence_gate") or "")
                           if str(job.kind or "") == "imitate_video" else "")
        grade = deliverable_grade(verdict, spec_check, vision,
                                  evidence_status=evidence_status,
                                  quality_status=str(quality.get("status") or ""))
        archive_verdict = {**verdict, "vision_fail": vision_fail, "spec_check": spec_check,
                           "vision": vision, "quality_report": quality,
                           "evidence_status": evidence_status,
                           "deliverable_grade": grade}
        asset = _archive(db, job, saved, snap, archive_verdict)
        job.asset_ids = [asset.asset_id]
        # V4.83 / C04+C05：终态与资产、校验结论在同一事务里写入。
        # 时长合格 → succeeded + completed；不合格 → needs_attention + DURATION_MISMATCH，
        # 原片与下载入口保留（不篡改媒体、不慢放冒充），但绝不标成功、不计入合格成功数。
        job.stage = "completed"
        job.finished_at = _now()
        job.status = ("succeeded" if grade in ("ok", "draft") else "needs_attention")
        if job.status == "succeeded":
            job.error_code = job.error_stage = job.error_message = job.error_action = ""
        elif vision_fail:
            bad = "；".join(
                f"{v.get('text')}:{v.get('type')}" for v in (vision.get("violations") or [])[:3])
            job.error_code = "TEXT_VISION_MISMATCH"
            job.error_stage = "validating"
            job.error_message = (vision.get("note") or "成片画面文字复核未通过") + "（" + bad + "）"
            job.error_action = ("原片已保留可预览下载；请检查品牌名 / 英文单词拼写后点「重新生成」"
                                "（会产生新费用）。品牌字样建议由播放层叠加，不要写进画面。")
        elif not verdict["ok"]:
            job.error_code = "DURATION_MISMATCH"
            job.error_stage = "validating"
            job.error_message = verdict["note"]
            job.error_action = ("原片已保留可预览下载；如需达标成片，点「重新生成」（会产生新费用）——"
                                "或在「大模型配置」确认视频模型支持所选时长后重试。")
        else:
            # 时长达标，但不符合该平台官方规格（如低于 Moloco 6s 下限）
            job.error_code = "SPEC_MISMATCH"
            job.error_stage = "validating"
            job.error_message = spec_check.get("note") or "成片不符合平台官方规格"
            job.error_action = ("原片已保留可预览下载；请按平台规格调整时长/比例后"
                                "点「重新生成」（会产生新费用）。")
        # V4.165/F07：保留脚本关联 / 确认幂等键，并把渲染终态写回 result_json。
        job.result_json = {
            **(job.result_json or {}),
            "render_status": ("done" if job.status == "succeeded" else "needs_attention"),
            "deliverable_grade": grade,
            "evidence_gate": evidence_status,
            "provider_submitted_at": (job.provider_submitted_at.isoformat()
                                      if getattr(job, "provider_submitted_at", None) else ""),
            "media": media,
            "assets": [{"asset_id": asset.asset_id, "url": f"/files/{asset.file}",
                        "caption": snap.get("product") or "", "kind": "video",
                        "duration_sec": saved.get("duration_sec") or 0,
                        "duration_source": saved.get("duration_source") or ""}],
            "duration_sec": saved.get("duration_sec") or 0,
            "duration_source": saved.get("duration_source") or "",
            "requested_duration": verdict["requested"],
            "measured_duration": verdict["actual"],
            "delivery_status": verdict["delivery_status"],
            "duration_tolerance_sec": DURATION_TOLERANCE_SEC,
            "spec_check": spec_check,
            "spec_ref": spec_ref,
            # V4.94 阶段二：播放层叠加配置随成片交付；原片保持零文字。
            "text_overlay": (snap.get("meta") or {}).get("text_overlay") or {},
            # V4.94 阶段三：视觉复核结论随成片落库；unavailable 如实标注未复核。
            "vision_audit": vision,
            # V4.184：四维质量报告随成片归档，只报告不自动重渲染。
            "quality_report": quality,
            "note": (verdict["note"] + (" " + spec_check["note"] if spec_check.get("note") else "")
                     + (" " + (vision.get("note") or "") if vision.get("note") else "")
                     + (" " + (quality.get("note") or "") if quality.get("note") else "")).strip(),
        }
        job.evidence_json = saved.get("evidence") or evidence
        job.updated_at = _now()
        _recount(db, _batch_of(db, job), commit=True)
        return


async def _quality_report_of(db: Session, snap: dict, saved: dict) -> dict:
    """V4.184：成片质量报告；只读抽帧质检，失败/不可用如实返回，不抛异常阻断交付。"""
    try:
        import video_quality_report as vqr
        return await vqr.quality_report(
            str(saved.get("file_path") or ""),
            float(saved.get("duration_sec") or 0),
            _vision_model_cfg(db),
            count=3,
            visual_contract=(snap.get("meta") or {}).get("visual_contract") or {},
        )
    except Exception as e:
        return {"status": "unavailable", "version": "video-quality-report/1.1",
                "reason": f"质量报告异常：{type(e).__name__}", "checks": {},
                "visual_safety": {"status": "not_applicable", "expectations": [],
                                  "needs_review": False},
                "needs_review": False}


def _vision_model_cfg(db: Session) -> Optional[dict]:
    """取真实视觉模型配置：绝不传 Mock / Fallback 的结果进审查门。"""
    cfg = _active_config(db, "analysis")
    if not cfg:
        return None
    return {
        "provider": getattr(cfg, "provider", "") or "",
        "api_key": getattr(cfg, "api_key", "") or "",
        "base_url": getattr(cfg, "base_url", "") or "",
        "model": getattr(cfg, "model", "") or "",
    }


async def _vision_audit_of(db: Session, snap: dict, saved: dict) -> dict:
    """按任务冻结的配置做成片视觉复核；工具不可用只标 unavailable，不误判成片。"""
    meta = snap.get("meta") or {}
    cfg = meta.get("vision_audit") or {}
    if not isinstance(cfg, dict) or cfg.get("enabled", True) is False:
        return {"status": "skipped", "reason": "任务配置已关闭视觉复核",
                "texts": [], "violations": [], "frames_checked": 0}
    try:
        return await audit_video_vision(
            str(saved.get("file_path") or ""),
            meta.get("brand_lexicon") or {},
            str(meta.get("text_policy") or "none"),
            _vision_model_cfg(db),
            saved.get("duration_sec") or 0,
            int(cfg.get("frames") or 3),
        )
    except Exception as e:
        return {"status": "unavailable", "reason": f"视觉复核异常：{type(e).__name__}: {str(e)[:120]}",
                "texts": [], "violations": [], "frames_checked": 0}


def _duration_verdict(snap: dict, saved: dict) -> dict:
    """时长交付门：实测值来自媒体探测，目标值来自冻结的任务快照。

    V4.83 / C05：`note` 只提示不再改变结论；这里把偏差升级为交付判定。
    - 目标缺失（旧任务）→ 不判不合格，按原片交付（note 说明未做时长约定）；
    - 探测拿不到时长 → 不冒充合格，标 unverified / needs_attention；
    - 偏差在工程容差内 → compliant / succeeded；
    - 偏差超容差 → noncompliant / needs_attention + DURATION_MISMATCH。
    """
    requested = int(snap.get("duration") or 0)
    actual = float(saved.get("duration_sec") or 0)
    source = str(saved.get("duration_source") or "")
    base = {"requested": requested, "actual": actual, "source": source,
            "tolerance": DURATION_TOLERANCE_SEC}
    if not requested:
        return {**base, "ok": True, "delivery_status": "compliant",
                "note": "本次任务未约定目标时长，按厂商原片交付（未做时长一致性校验）。"}
    if not actual or source not in ("ffprobe", "mvhd"):
        return {**base, "ok": False, "delivery_status": "unverified",
                "note": f"成片已落盘但无法实测时长（探测来源：{source or '无'}），"
                        f"不能确认满足所选 {requested}s 要求。"}
    diff = abs(actual - requested)
    if diff <= DURATION_TOLERANCE_SEC:
        return {**base, "ok": True, "delivery_status": "compliant",
                "note": f"实测 {actual:.1f}s，符合所选 {requested}s（容差 ±{DURATION_TOLERANCE_SEC:g}s）。"}
    return {**base, "ok": False, "delivery_status": "noncompliant",
            "note": f"⚠️ 实测成片时长 {actual:.1f}s，未满足所选 {requested}s 要求"
                    f"（容差 ±{DURATION_TOLERANCE_SEC:g}s）。原片保留可下载，但不计入合格成片。"}


def deliverable_grade(verdict: Optional[dict], spec_check: Optional[dict] = None,
                      vision: Optional[dict] = None, *, evidence_status: str = "",
                      quality_status: str = "") -> str:
    """V4.175/R19：把时长、媒体规则、内容复核与证据状态汇总成单一交付等级。

    - ok            ：硬规则与复核均通过，可作为可投放成品；
    - draft         ：成片已生成，但复核不可用 / 产品证据不足，只作草稿核对，不能冒充合格；
    - noncompliant  ：时长、官方规格或画面文字硬失败，保留原片供核对，不计入合格成功。
    """
    v = verdict or {}
    sc = spec_check or {}
    vi = vision or {}
    if (not v.get("ok", True) or sc.get("status") == "hard_fail"
            or vi.get("status") == "violation"):
        return "noncompliant"
    # V4.184：质量报告 fail/unverified/unavailable 只降 draft，绝不判 noncompliant
    # 或自动重渲染（避免二次扣费）；原片保留供人工核对。
    if str(quality_status or "") in ("fail", "unverified", "unavailable"):
        return "draft"
    if vi.get("status") == "unavailable" or str(evidence_status or "") in (
            "needs_input", "unavailable", "unverified", "needs_review"):
        return "draft"
    return "ok"


def _archive(db: Session, job: GenerationJob, saved: dict, snap: dict,
             verdict: Optional[dict] = None) -> CreativeAsset:
    file = os.path.basename(saved.get("file_path") or "")
    v = verdict or {}
    # V4.83：不合格原片仍归档（可预览下载、可追溯），但状态明确标 noncompliant，
    # 交付包与合格计数据此区分，不静默混入可投放成品。
    # V4.94：画面文字复核违规的片子同样不冒充合格成品（原片仍可下载核对）。
    asset_status = v.get("deliverable_grade") or deliverable_grade(
        v, v.get("spec_check"), v.get("vision"))
    # V4.165/F07：成片资产同样保留任务 → 脚本 → 确认 → 渲染的溯源链。
    res = job.result_json or {}
    asset = CreativeAsset(
        asset_id=_uid("asset_"), job_id=job.job_id, history_id=None,
        owner_id=job.owner_id, file=file, size="video",
        placement=str(snap.get("aspect") or ""), concept_id=job.batch_id or "",
        spec_version="video/v1", status=asset_status,
        meta_json={"kind": "video", "bytes": saved.get("file_bytes"),
                   "duration_sec": saved.get("duration_sec"),
                   "duration_source": saved.get("duration_source"),
                   "requested_duration": v.get("requested") or 0,
                   "delivery_status": v.get("delivery_status") or "compliant",
                   "analysis_script_id": res.get("analysis_script_id") or "",
                   "creation_script_id": res.get("creation_script_id") or "",
                   "idempotency_key": res.get("idempotency_key") or "",
                   "creation_idempotency_key": res.get("creation_idempotency_key") or "",
                   "render_status": res.get("render_status") or "",
                   "deliverable_grade": asset_status,
                   "evidence_gate": str(v.get("evidence_status") or "")},
        created_at=_now(),
    )
    db.add(asset)
    db.flush()
    return asset


def _provider(db: Session, job: GenerationJob):
    from models import ModelConfig
    cfg = None
    if job.provider_config_id:
        cfg = db.query(ModelConfig).filter_by(id=job.provider_config_id).first()
    if cfg is None:
        cfg = _video_config(db)
    return video_provider_of_config(cfg)


def _batch_of(db: Session, job: GenerationJob) -> CreativeBatch:
    batch = db.query(CreativeBatch).filter_by(batch_id=job.batch_id).first()
    if batch is None:
        batch = CreativeBatch(batch_id=job.batch_id or _uid("cb_"), owner_id=job.owner_id,
                              status="queued", created_at=_now(), updated_at=_now())
        db.add(batch)
        db.flush()
    return batch


def _fail(db: Session, job: GenerationJob, err: VideoPipelineError) -> None:
    """失败落库：区分「可续查的待核实」与「真失败」，两者都能给出唯一动作。"""
    job.error_code = err.error_code
    job.error_stage = err.stage or job.stage or ""
    job.error_message = (err.message or "")[:2000]
    job.error_action = err.action or ""
    if err.task_id:
        job.provider_task_id = err.task_id[:200]
    job.evidence_json = err.evidence or job.evidence_json
    code = err.error_code or ""
    if code in NEEDS_ATTENTION_CODES:
        job.status = "needs_attention"
    else:
        job.status = "failed"
    job.stage = job.error_stage or job.stage
    job.next_poll_at = None
    job.finished_at = _now()
    job.updated_at = _now()
    _recount(db, _batch_of(db, job), commit=True)


# ============================ worker ============================
async def tick() -> int:
    ids = _claim()
    if not ids:
        return 0
    await asyncio.gather(*[run_one(j) for j in ids], return_exceptions=True)
    return len(ids)


async def _loop() -> None:
    while True:
        try:
            await tick()
        except Exception as e:
            print(f"[creative-tasks] worker tick 异常：{type(e).__name__}: {e}")
        await asyncio.sleep(WORKER_TICK)


def recover() -> int:
    """启动恢复：租约过期的 running 任务重新排队；有任务号的续查，没有的进待核实。"""
    db = SessionLocal()
    n = 0
    try:
        now = _now()
        for job in (db.query(GenerationJob)
                    .filter(GenerationJob.kind.in_(VIDEO_KINDS),
                            GenerationJob.status == "running",
                            GenerationJob.lease_until.isnot(None),
                            GenerationJob.lease_until < now).all()):
            if job.stage == "submitting" and not job.provider_task_id:
                _fail(db, job, VideoPipelineError(
                    "SUBMIT_UNKNOWN",
                    "服务在提交回写前中断，无法确认供应商是否已受理（避免重复收费已停止自动重试）",
                    stage="submit"))
            else:
                job.status = "queued"
                job.lease_until = None
                job.next_poll_at = now
                job.updated_at = now
            n += 1
        db.commit()
    finally:
        db.close()
    return n


def start_worker() -> None:
    global _WORKER
    if _WORKER and not _WORKER.done():
        return
    n = recover()
    if n:
        print(f"[creative-tasks] 恢复 {n} 个中断的视频任务（有任务号的续查，结果不明的待核实）")
    _WORKER = asyncio.create_task(_loop())
    print(f"[creative-tasks] worker 已启动（并发上限 {VIDEO_CONCURRENCY}/配置，tick {WORKER_TICK}s）")


def stop_worker() -> None:
    global _WORKER
    if _WORKER and not _WORKER.done():
        _WORKER.cancel()
    _WORKER = None
