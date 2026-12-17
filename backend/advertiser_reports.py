# -*- coding: utf-8 -*-
"""V4.135 · P3 广告主报表查询层（纯读，零表结构变更）。

设计红线（对齐《广告主数据模块功能开发文档》5.4 / 第七章保障一）：
- 报表口径默认订单最终口径：所有聚合读 ``v_api_order_final`` 视图（净额、取消单标记），
  KPI 的"订单数"是视图行数（一个订单一行），不是明细条数。
- 表头 / 字段名 / 顺序 / 单位 / 格式 / 枚举翻译全部读 ``api_field_label`` 配置，
  后端只返回 column_key → 原始值的行数据 + 配置，前端不硬编码中文名。
- 明细下钻链路：订单明细（api_unified_fact）→ 商品子表（api_fact_item）/
  扩展层（api_fact_ext）→ 原始 JSON（api_source_record），并标注每个字段来自哪个
  上游字段、经过什么转换（api_field_map）。
- 权限隔离：所有查询按 ApiConnection.owner_id 过滤，只看当前用户自己的连接数据。
- 诚实的口径：CJ 接口不返回花费 / 曝光 / 点击，报表只有佣金收入视角，
  不计算 ROAS / ROI / CTR / CVR（在 payload 里显式声明 unavailable_metrics）。

本模块不写库、不加列、不建表；既有视图 / 种子配置由 migrations.py 负责。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from models import ApiConnection

# 维度排行的合法维度白名单（防止拼接注入；值即 api_unified_fact 的列 / 视图聚合来源）
DIMENSIONS = {
    "advertiser_name": "广告主名称",
    "campaign_name": "品牌名称",
    "event_name": "事件名称",
    "action_status": "订单状态",
}
DEFAULT_DIMENSION = "advertiser_name"

# 报表明确不提供的指标（上游无花费/曝光/点击数据），前端据此标注"不可用"
UNAVAILABLE_METRICS = ["roas", "roi", "ctr", "cvr", "spend", "impression", "click"]


def _num(v: Any) -> float:
    """Decimal / None / str → float，保证 JSON 可序列化且金额不再带 Decimal 类型。"""
    if v is None:
        return 0.0
    try:
        return round(float(v), 6)
    except (TypeError, ValueError):
        return 0.0


def _iso(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return str(v)


def _date_only(value: str) -> bool:
    return len(value) == 10 and value[4] == "-" and value[7] == "-"


def _boundary(value: Any, *, end: bool) -> Optional[str]:
    """把筛选时间归一为 UTC naive 字符串，供与库内 UTC 时间列比较。

    - 纯日期按北京时间整天边界：起始=当天 00:00，结束=当天 23:59:59.999999，
      修复此前 `date_to=YYYY-MM-DD` 只比较到 00:00、把当天明细全部排除的问题；
    - 带时区的 ISO 串按真实时刻换算为 UTC（前端快捷区间走这条路径）；
    - 不带时区的字符串沿用历史语义，视为 UTC，兼容既有调用方。
    """
    text_value = str(value or "").strip()
    if not text_value:
        return None
    if _date_only(text_value):
        dt = datetime.fromisoformat(text_value + "T00:00:00+08:00")
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        if end:
            dt += timedelta(days=1) - timedelta(microseconds=1)
        return dt.isoformat(sep=" ")
    dt = datetime.fromisoformat(text_value.replace(" ", "T").replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat(sep=" ")


def _exclusive_boundary(date_to: Any, date_to_exclusive: Any = None) -> Optional[str]:
    """V4.162：精确时刻渠道的结束排他上界（UTC naive）。

    前端显式传 ``date_to_exclusive``（北京次日 00:00）时直接用，避免 23:59:59
    之后 1 秒内的毫秒/微秒精度漏单；未传时按旧 inclusive ``date_to`` +1 秒兜底，
    兼容老调用方与纯日期入参。
    """
    explicit = _boundary(date_to_exclusive, end=False)
    if explicit:
        return explicit
    raw = str(date_to or "").strip()
    if not raw:
        return None
    if _date_only(raw):
        dt = datetime.fromisoformat(raw + "T00:00:00+08:00") + timedelta(days=1)
    else:
        dt = datetime.fromisoformat(raw.replace(" ", "T").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc) + timedelta(seconds=1)
    return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")


def _beijing_date(value: Any) -> Optional[str]:
    """naive UTC datetime → 北京日期 YYYY-MM-DD；空值返回 None。"""
    if value is None:
        return None
    dt = value if isinstance(value, datetime) else None
    if dt is None:
        try:
            dt = datetime.fromisoformat(str(value).replace("T", " "))
        except (ValueError, TypeError):
            return None
    return (dt + timedelta(hours=8)).date().isoformat()


def _owned_ids(db: Session, owner_id: int) -> list[int]:
    return list(db.execute(
        text("SELECT id FROM api_connection WHERE owner_id=:o"),
        {"o": owner_id},
    ).scalars().all())


def _label_rows(db: Session, scope: str) -> list[dict]:
    rows = db.execute(
        text("""SELECT column_key, label, unit, format, enum_map_json, sort_no, visible
                FROM api_field_label WHERE scope=:s
                ORDER BY sort_no, id"""),
        {"s": scope},
    ).all()
    out = []
    for r in rows:
        out.append({
            "column_key": r[0], "label": r[1], "unit": r[2], "format": r[3],
            "enum_map": r[4] if isinstance(r[4], dict) else ({} if r[4] in (None, "") else _parse_json(r[4])),
            "sort_no": r[5], "visible": bool(r[6]),
        })
    return out


def _parse_json(raw: Any) -> dict:
    import json
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def field_labels(db: Session, scope: str = "fact") -> dict:
    """表头配置：报表 / 明细 / 下钻统一调用，前端不硬编码任何中文字段名。"""
    scope = scope if scope in ("fact", "order_final", "item") else "fact"
    rows = _label_rows(db, scope)
    return {
        "scope": scope,
        "columns": [c for c in rows if c["visible"]],
        "all": rows,
        "unavailable_metrics": list(UNAVAILABLE_METRICS),
    }


# ---------------------------------------------------------------------------
# 筛选条件（KPI / 趋势 / 维度排行共用的订单最终口径）
# ---------------------------------------------------------------------------
def _order_where(ids: list[int], *, connection_id: Optional[int] = None,
                 date_from: Optional[str] = None, date_to: Optional[str] = None,
                 date_to_exclusive: Optional[str] = None,
                 advertiser_name: Optional[str] = None, campaign_name: Optional[str] = None,
                 event_name: Optional[str] = None, action_status: Optional[str] = None,
                 keyword: Optional[str] = None, currency_code: Optional[str] = None,
                 alias: str = "v") -> tuple[str, dict]:
    """基于订单最终视图构造 WHERE；所有筛选按 owner 的 connection_id 收口。

    V4.140：维度与关键词筛选通过 EXISTS 回查事实表，使 KPI / 趋势 / 排行
    与明细共用同一过滤口径；日期按北京时间边界归一为 UTC 字符串后再比较。
    V4.162：有精确业务时刻（PartnerStack created_at 毫秒 epoch）的订单按
    ``first_event_at_utc`` 的北京精确月界过滤；无精确时刻的历史/其他渠道
    继续按 ``first_event_date`` 原口径，避免臆造小时。
    """
    clauses = [f"{alias}.connection_id IN :ids"]
    params: dict[str, Any] = {"ids": ids or [-1]}
    if connection_id:
        clauses.append(f"{alias}.connection_id = :cid")
        params["cid"] = connection_id
    start = _boundary(date_from, end=False)
    finish = _boundary(date_to, end=True)
    exclusive = _exclusive_boundary(date_to, date_to_exclusive)
    if start or finish or exclusive:
        precise = [f"{alias}.first_event_at_utc IS NOT NULL"]
        legacy = [f"{alias}.first_event_at_utc IS NULL"]
        if start:
            precise.append(f"{alias}.first_event_at_utc >= :df")
            legacy.append(f"{alias}.first_event_date >= :df")
            params["df"] = start
        if exclusive:
            precise.append(f"{alias}.first_event_at_utc < :dtx")
            params["dtx"] = exclusive
        if finish:
            legacy.append(f"{alias}.first_event_date <= :dt")
            params["dt"] = finish
        clauses.append("((" + " AND ".join(precise) + ") OR (" + " AND ".join(legacy) + "))")

    # 视图只聚合净额，维度字段从事实表回查；按订单关联，保持订单级口径不变。
    dim_clauses = []
    for column, value in (("advertiser_name", advertiser_name), ("campaign_name", campaign_name),
                          ("event_name", event_name), ("action_status", action_status)):
        if value:
            dim_clauses.append(f"d.{column} = :dim_{column}")
            params[f"dim_{column}"] = value
    if keyword:
        # V4.200：关键词同时匹配广告主ID 与名称。
        dim_clauses.append("(d.order_id LIKE :kw OR d.commission_id LIKE :kw "
                           "OR d.advertiser_name LIKE :kw OR d.advertiser_id LIKE :kw)")
        params["kw"] = f"%{keyword.strip()[:64]}%"
    if dim_clauses:
        clauses.append(
            f"EXISTS (SELECT 1 FROM api_unified_fact d "
            f"WHERE d.template_id={alias}.template_id AND d.connection_id={alias}.connection_id "
            f"AND d.order_id={alias}.order_id AND " + " AND ".join(dim_clauses) + ")")
    if currency_code:
        clauses.append(
            f"EXISTS (SELECT 1 FROM api_unified_fact c "
            f"WHERE c.template_id={alias}.template_id AND c.connection_id={alias}.connection_id "
            f"AND c.order_id={alias}.order_id AND c.currency_code=:currency_code)")
        params["currency_code"] = str(currency_code).strip().upper()
    return " AND ".join(clauses), params


def kpi(db: Session, owner_id: int, *, connection_id: Optional[int] = None,
        date_from: Optional[str] = None, date_to: Optional[str] = None,
        date_to_exclusive: Optional[str] = None,
        advertiser_name: Optional[str] = None, campaign_name: Optional[str] = None,
        event_name: Optional[str] = None, action_status: Optional[str] = None,
        keyword: Optional[str] = None, currency_code: Optional[str] = None) -> dict:
    """概览 KPI：全部读订单最终视图 v_api_order_final（净额 + 取消单标记）。"""
    ids = _owned_ids(db, owner_id)
    where, params = _order_where(
        ids, connection_id=connection_id, date_from=date_from, date_to=date_to,
        date_to_exclusive=date_to_exclusive,
        advertiser_name=advertiser_name, campaign_name=campaign_name,
        event_name=event_name, action_status=action_status, keyword=keyword,
        currency_code=currency_code)
    sql = text(f"""SELECT
            COALESCE(SUM(v.net_sale_usd), 0)       AS net_sale_usd,
            COALESCE(SUM(v.net_commission_usd), 0) AS net_commission_usd,
            COUNT(*)                               AS order_count,
            COALESCE(SUM(v.is_void), 0)            AS void_count,
            COALESCE(SUM(v.detail_count), 0)       AS detail_count
        FROM v_api_order_final v WHERE {where}""").bindparams(
        __import__("sqlalchemy").bindparam("ids", expanding=True))
    row = db.execute(sql, params).mappings().first()
    order_count = int(row["order_count"] or 0)
    void_count = int(row["void_count"] or 0)
    net_sale = _num(row["net_sale_usd"])
    effective = order_count - void_count
    return {
        "net_sale_usd": net_sale,
        "net_commission_usd": _num(row["net_commission_usd"]),
        "order_count": order_count,
        "void_count": void_count,
        "detail_count": int(row["detail_count"] or 0),
        # 平均客单价 = 净销售额 / 有效订单数；无有效订单时为 0，不产生除零
        "avg_order_value_usd": round(net_sale / effective, 2) if effective > 0 else 0.0,
        "source_view": "v_api_order_final",
        "currency_code": str(currency_code or "").strip().upper(),
        "unavailable_metrics": list(UNAVAILABLE_METRICS),
    }


def trend(db: Session, owner_id: int, *, connection_id: Optional[int] = None,
          date_from: Optional[str] = None, date_to: Optional[str] = None,
          date_to_exclusive: Optional[str] = None, currency_code: Optional[str] = None,
          dimension: Optional[str] = None, dimension_value: Optional[str] = None) -> dict:
    """按事件日期的销售 / 佣金趋势（订单最终口径），可叠加维度筛选。

    视图只存净额，维度筛选通过 EXISTS 子查询回查事实表，保持订单级口径不变。
    V4.162：精确时刻渠道按 UTC 时刻 +8h 归到北京日期，其他渠道沿用 first_event_date。
    """
    ids = _owned_ids(db, owner_id)
    where, params = _order_where(
        ids, connection_id=connection_id, date_from=date_from, date_to=date_to,
        date_to_exclusive=date_to_exclusive, currency_code=currency_code)
    extra = ""
    if dimension in DIMENSIONS and dimension_value:
        extra = (f" AND EXISTS (SELECT 1 FROM api_unified_fact d "
                 f"WHERE d.template_id=v.template_id AND d.connection_id=v.connection_id "
                 f"AND d.order_id=v.order_id AND d.{dimension}=:dimval)")
        params["dimval"] = dimension_value
    event_expr = ("CASE WHEN v.first_event_at_utc IS NOT NULL "
                  "THEN date(v.first_event_at_utc, '+8 hours') ELSE v.first_event_date END")
    sql = text(f"""SELECT {event_expr} AS event_date,
            ROUND(SUM(v.net_sale_usd), 6)       AS net_sale_usd,
            ROUND(SUM(v.net_commission_usd), 6) AS net_commission_usd,
            COUNT(*)                            AS order_count
        FROM v_api_order_final v
        WHERE {where} AND ({event_expr}) IS NOT NULL {extra}
        GROUP BY {event_expr}
        ORDER BY {event_expr}""").bindparams(
        __import__("sqlalchemy").bindparam("ids", expanding=True))
    rows = db.execute(sql, params).mappings().all()
    points = [{
        "event_date": _iso(r["event_date"]),
        "net_sale_usd": _num(r["net_sale_usd"]),
        "net_commission_usd": _num(r["net_commission_usd"]),
        "order_count": int(r["order_count"] or 0),
    } for r in rows]
    return {
        "points": points,
        "metric_labels": {
            "net_sale_usd": "净销售金额", "net_commission_usd": "净佣金金额",
        },
        "total": len(points),
    }


def rankings(db: Session, owner_id: int, *, dimension: str = DEFAULT_DIMENSION,
             connection_id: Optional[int] = None, date_from: Optional[str] = None,
             date_to: Optional[str] = None, date_to_exclusive: Optional[str] = None,
             currency_code: Optional[str] = None, limit: int = 20) -> dict:
    """维度排行：广告主 / 品牌 / 事件 / 订单状态的金额与订单数排行。

    维度值在事实表上；为避免重复计算修正单，先按 (模板,连接,订单) 取一条维度代表值
    （MIN），再与订单最终视图按订单 join 聚合净额 —— 口径与 KPI 完全一致。
    """
    if dimension not in DIMENSIONS:
        dimension = DEFAULT_DIMENSION
    ids = _owned_ids(db, owner_id)
    where, params = _order_where(
        ids, connection_id=connection_id, date_from=date_from, date_to=date_to,
        date_to_exclusive=date_to_exclusive, currency_code=currency_code)
    params["lim"] = max(1, min(int(limit or 20), 100))
    # 维度代表值：每个订单取一个，避免原始单+修正单两行导致排行金额翻倍
    sql = text(f"""SELECT d.{dimension} AS name,
            ROUND(SUM(v.net_sale_usd), 6)       AS net_sale_usd,
            ROUND(SUM(v.net_commission_usd), 6) AS net_commission_usd,
            COUNT(*)                            AS order_count
        FROM v_api_order_final v
        JOIN (
            SELECT template_id, connection_id, order_id, MIN({dimension}) AS {dimension}
            FROM api_unified_fact
            WHERE connection_id IN :ids AND {dimension} IS NOT NULL AND {dimension} <> ''
            GROUP BY template_id, connection_id, order_id
        ) d ON d.template_id=v.template_id AND d.connection_id=v.connection_id
            AND d.order_id=v.order_id
        WHERE {where}
        GROUP BY d.{dimension}
        ORDER BY net_commission_usd DESC, order_count DESC
        LIMIT :lim""").bindparams(
        __import__("sqlalchemy").bindparam("ids", expanding=True))
    rows = db.execute(sql, params).mappings().all()
    items = [{
        "name": r["name"] or "—",
        "net_sale_usd": _num(r["net_sale_usd"]),
        "net_commission_usd": _num(r["net_commission_usd"]),
        "order_count": int(r["order_count"] or 0),
    } for r in rows]
    return {
        "dimension": dimension,
        "dimension_label": DIMENSIONS[dimension],
        "items": items,
        "metric_labels": {"net_sale_usd": "净销售金额", "net_commission_usd": "净佣金金额"},
    }


import re as _re

# 明细只额外取这几个技术列（用于下钻 / 链接 / 权限），其余展示列全部从 api_field_label 配置推导，
# 不在代码里硬编码业务列名——既保证表头配置驱动，也让 rename_column 审计不误报业务列。
_DETAIL_TECH_COLUMNS = ["id", "template_id", "connection_id", "original", "event_at_utc"]
_IDENT_RE = _re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _detail_columns(db: Session) -> tuple[list[str], list[dict]]:
    """展示列 = 可见的 api_field_label；查询列 = 展示列 + 技术列。列名经过标识符白名单校验。"""
    visible = [c for c in field_labels(db, "fact")["columns"] if _IDENT_RE.match(c["column_key"])]
    biz = [c["column_key"] for c in visible]
    query_cols = list(dict.fromkeys(_DETAIL_TECH_COLUMNS + biz))
    return query_cols, visible


# V4.193：Impact 双报表商品摘要列（来自 api_fact_ext，非 20 个统一业务字段）。
PRODUCT_SUMMARY_COLUMNS = [
    {"column_key": "product_names", "label": "产品名称", "format": "text", "unit": ""},
    {"column_key": "sku_summary", "label": "SKU", "format": "text", "unit": ""},
    {"column_key": "item_count", "label": "商品数", "format": "int", "unit": ""},
    {"column_key": "item_sale_amount", "label": "商品销售额", "format": "decimal2", "unit": ""},
    {"column_key": "item_commission", "label": "商品佣金", "format": "decimal2", "unit": ""},
    {"column_key": "order_completion_time", "label": "订单完成时间", "format": "text", "unit": ""},
    {"column_key": "promotion_evidence", "label": "推广归因", "format": "text", "unit": ""},
]
PRODUCT_SUMMARY_KEYS = [c["column_key"] for c in PRODUCT_SUMMARY_COLUMNS]


def _product_summaries(db: Session, fact_ids: list[int]) -> dict[int, dict]:
    """按事实行 id 读取商品摘要；没有扩展数据的模板返回空，不影响既有渠道。"""
    if not fact_ids:
        return {}
    rows = db.execute(
        text("SELECT fact_id, data_json FROM api_fact_ext WHERE fact_id IN :ids").bindparams(
            __import__("sqlalchemy").bindparam("ids", expanding=True)),
        {"ids": fact_ids}).mappings().all()
    out: dict[int, dict] = {}
    for row in rows:
        data = _parse_json(row["data_json"])
        if isinstance(data, dict):
            out[row["fact_id"]] = {k: data.get(k) for k in PRODUCT_SUMMARY_KEYS}
    return out


def _display_columns(visible_cols: list[dict]) -> list[dict]:
    """商品摘要列追加到配置列之后；表头仍由配置驱动，不改统一 20 业务字段。"""
    keys = {c["column_key"] for c in visible_cols}
    return visible_cols + [dict(c) for c in PRODUCT_SUMMARY_COLUMNS
                           if c["column_key"] not in keys]


def _detail_where(ids: list[int], *, connection_id: Optional[int] = None,
                  date_from: Optional[str] = None, date_to: Optional[str] = None,
                  date_to_exclusive: Optional[str] = None,
                  advertiser_name: Optional[str] = None, campaign_name: Optional[str] = None,
                  event_name: Optional[str] = None, action_status: Optional[str] = None,
                  keyword: Optional[str] = None, currency_code: Optional[str] = None) -> tuple[str, dict]:
    """明细筛选唯一来源：列表 details 与导出 export_rows 共用，保证口径一致。

    V4.142：抽出后导出与页面筛选完全同源，避免两处各自拼 WHERE 造成"导出结果
    与所见不一致"。维度列来自固定白名单，关键词长度截断，均为参数绑定无拼接注入。
    V4.162：精确时刻行按 event_at_utc 北京精确月界；其余行保留 event_date 原口径。
    """
    clauses = ["f.connection_id IN :ids"]
    params: dict[str, Any] = {"ids": ids or [-1]}
    if connection_id:
        clauses.append("f.connection_id = :cid"); params["cid"] = connection_id
    start = _boundary(date_from, end=False)
    finish = _boundary(date_to, end=True)
    exclusive = _exclusive_boundary(date_to, date_to_exclusive)
    if start or finish or exclusive:
        precise = ["f.event_at_utc IS NOT NULL"]
        legacy = ["f.event_at_utc IS NULL"]
        if start:
            precise.append("f.event_at_utc >= :df")
            legacy.append("f.event_date >= :df")
            params["df"] = start
        if exclusive:
            precise.append("f.event_at_utc < :dtx")
            params["dtx"] = exclusive
        if finish:
            legacy.append("f.event_date <= :dt")
            params["dt"] = finish
        clauses.append("((" + " AND ".join(precise) + ") OR (" + " AND ".join(legacy) + "))")
    for col, val in (("advertiser_name", advertiser_name), ("campaign_name", campaign_name),
                     ("event_name", event_name), ("action_status", action_status)):
        if val:
            clauses.append(f"f.{col} = :{col}"); params[col] = val
    if keyword:
        # V4.200：关键词同时匹配广告主ID 与名称（两列已拆开）。
        clauses.append("(f.order_id LIKE :kw OR f.commission_id LIKE :kw "
                       "OR f.advertiser_name LIKE :kw OR f.advertiser_id LIKE :kw)")
        params["kw"] = f"%{keyword.strip()[:64]}%"
    if currency_code:
        clauses.append("f.currency_code = :currency_code")
        params["currency_code"] = str(currency_code).strip().upper()
    return " AND ".join(clauses), params


def details(db: Session, owner_id: int, *, connection_id: Optional[int] = None,
            date_from: Optional[str] = None, date_to: Optional[str] = None,
            date_to_exclusive: Optional[str] = None,
            advertiser_name: Optional[str] = None, campaign_name: Optional[str] = None,
            event_name: Optional[str] = None, action_status: Optional[str] = None,
            keyword: Optional[str] = None, currency_code: Optional[str] = None,
            page: int = 1, page_size: int = 20) -> dict:
    """佣金明细列表（明细粒度）：行数据 + 动态表头配置 + 分页。"""
    ids = _owned_ids(db, owner_id)
    where, params = _detail_where(
        ids, connection_id=connection_id, date_from=date_from, date_to=date_to,
        date_to_exclusive=date_to_exclusive,
        advertiser_name=advertiser_name, campaign_name=campaign_name,
        event_name=event_name, action_status=action_status, keyword=keyword,
        currency_code=currency_code)

    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 20), 100))
    offset = (page - 1) * page_size
    total = int(db.execute(
        text(f"SELECT COUNT(*) FROM api_unified_fact f WHERE {where}").bindparams(
            __import__("sqlalchemy").bindparam("ids", expanding=True)),
        params,
    ).scalar() or 0)

    query_cols, visible_cols = _detail_columns(db)
    cols = ", ".join(f"f.{c}" for c in query_cols)
    rows = db.execute(
        text(f"SELECT {cols} FROM api_unified_fact f WHERE {where} "
             f"ORDER BY CASE WHEN f.event_at_utc IS NOT NULL "
             f"THEN date(f.event_at_utc, '+8 hours') ELSE f.event_date END DESC, "
             f"f.id DESC LIMIT :lim OFFSET :off").bindparams(
            __import__("sqlalchemy").bindparam("ids", expanding=True)),
        {**params, "lim": page_size, "off": offset},
    ).mappings().all()
    summaries = _product_summaries(db, [int(r["id"]) for r in rows])

    def _row(r):
        out = {}
        for c in query_cols:
            if c == "event_at_utc":
                continue  # 技术列，不进前端行数据
            v = r[c]
            if isinstance(v, Decimal):
                v = _num(v)
            elif isinstance(v, (datetime, date)):
                v = _iso(v)
            out[c] = v
        precise_day = _beijing_date(r["event_at_utc"])
        if precise_day and "event_date" in out:
            out["event_date"] = precise_day
        out.update(summaries.get(int(r["id"]), {}))
        return out

    out_rows = [_row(r) for r in rows]
    # V4.199：本页合计——只对数值字段求和，维度 / 文本列不参与，与当前页展示一致。
    page_totals = {
        "sale_amount_usd": round(sum(float(r.get("sale_amount_usd") or 0) for r in out_rows), 6),
        "commission_amount_usd": round(sum(float(r.get("commission_amount_usd") or 0) for r in out_rows), 6),
    }
    return {
        "rows": out_rows,
        "columns": _display_columns(visible_cols),
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
        "page_totals": page_totals,
        "source_table": "api_unified_fact",
    }


# ---------------------------------------------------------------------------
# V4.199：转化汇总表（纯读，明细事实表同源口径）
# ---------------------------------------------------------------------------
# 汇总 = 对 api_unified_fact 按「时间桶 + 维度组合」GROUP BY 后求和。
# 与「转化日志」明细共用 _detail_where 过滤口径，保证所见即所得；
# 不做订单净额归并（Q1 用户确认：明细事实表同源，冲正/取消按原值入账）。
SUMMARY_DIMENSIONS = {
    "advertiser_name": "广告主名称",
    # V4.200：广告主ID 与名称拆成两个独立维度，可分别多选过滤。
    "advertiser_id": "广告主ID",
    "connection_name": "广告主",
    "template_name": "模板",
    "event_name": "事件名称",
    "campaign_name": "品牌名称",
}
# V4.202：转化汇总表「显示字段可选 + 勾选即聚合」。
# 固定维度：时间桶（grain 三选一）+ 广告主(connection_name) + 模板(template_name)，恒定进 GROUP BY。
SUMMARY_FIXED_DIMENSIONS = ("connection_name", "template_name")
# 可选维度：用户勾选才进 GROUP BY；默认只勾选 advertiser_name。
SUMMARY_OPTIONAL_DIMENSIONS = ("advertiser_name", "advertiser_id", "event_name", "campaign_name")
DEFAULT_GROUP_DIMS = ("advertiser_name",)  # 前端默认勾选；后端不传 group_dims 时仍用全维度兼容旧调用
SUMMARY_TIME_GRAINS = {"day": "天", "month": "月", "year": "年"}
DEFAULT_TIME_GRAIN = "day"

# 下拉多选选项的最大返回数，防止维度值膨胀拖垮响应
SUMMARY_OPTION_LIMIT = 1000


def _event_beijing_date_expr(alias: str = "f") -> str:
    """事件北京日期表达式，与 details() 排序口径一致（精确时刻优先，否则 event_date）。"""
    return (f"(CASE WHEN {alias}.event_at_utc IS NOT NULL "
            f"THEN date({alias}.event_at_utc, '+8 hours') ELSE {alias}.event_date END)")


def _time_bucket_expr(grain: str, alias: str = "f") -> str:
    """把北京日期截成天 / 月 / 年时间桶。grain 已由白名单校验。"""
    base = _event_beijing_date_expr(alias)
    if grain == "month":
        return f"substr({base}, 1, 7)"
    if grain == "year":
        return f"substr({base}, 1, 4)"
    return f"substr({base}, 1, 10)"  # day


def _parse_multi(raw: Any) -> list[str]:
    """多选筛选值：JSON 数组字符串 → 去重后的字符串列表（空值剔除）。"""
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        candidates = list(raw)
    else:
        text_value = str(raw).strip()
        if not text_value:
            return []
        try:
            import json
            parsed = json.loads(text_value)
            candidates = parsed if isinstance(parsed, list) else [text_value]
        except (ValueError, TypeError):
            candidates = [text_value]
    out, seen = [], set()
    for v in candidates:
        s = str(v).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _summary_where(ids: list[int], *, connection_id: Optional[int] = None,
                   date_from: Optional[str] = None, date_to: Optional[str] = None,
                   date_to_exclusive: Optional[str] = None,
                   currency_code: Optional[str] = None, currency_codes: Optional[list[str]] = None,
                   keyword: Optional[str] = None,
                   multi: Optional[dict[str, list[str]]] = None) -> tuple[str, dict, list[str]]:
    """汇总筛选：时间 / 连接 / 币种 / 关键词与明细同源，维度改为多选 IN。

    返回 (where 子句, 参数, 需要 expanding 的绑定参数名列表)。
    """
    clauses = ["f.connection_id IN :ids"]
    params: dict[str, Any] = {"ids": ids or [-1]}
    expanding = ["ids"]
    if connection_id:
        clauses.append("f.connection_id = :cid"); params["cid"] = connection_id
    start = _boundary(date_from, end=False)
    finish = _boundary(date_to, end=True)
    exclusive = _exclusive_boundary(date_to, date_to_exclusive)
    if start or finish or exclusive:
        precise = ["f.event_at_utc IS NOT NULL"]
        legacy = ["f.event_at_utc IS NULL"]
        if start:
            precise.append("f.event_at_utc >= :df")
            legacy.append("f.event_date >= :df")
            params["df"] = start
        if exclusive:
            precise.append("f.event_at_utc < :dtx")
            params["dtx"] = exclusive
        if finish:
            legacy.append("f.event_date <= :dt")
            params["dt"] = finish
        clauses.append("((" + " AND ".join(precise) + ") OR (" + " AND ".join(legacy) + "))")
    if currency_code:
        clauses.append("f.currency_code = :currency_code")
        params["currency_code"] = str(currency_code).strip().upper()
    if currency_codes:
        # V4.202：币种下拉多选（JSON 数组），与单值 currency_code 取交集。
        codes = [str(c).strip().upper() for c in currency_codes if str(c).strip()]
        if codes:
            clauses.append("f.currency_code IN :currency_codes")
            params["currency_codes"] = codes
            expanding.append("currency_codes")
    if keyword:
        # V4.200：关键词同时匹配广告主ID 与名称。
        clauses.append("(f.order_id LIKE :kw OR f.commission_id LIKE :kw "
                       "OR f.advertiser_name LIKE :kw OR f.advertiser_id LIKE :kw)")
        params["kw"] = f"%{keyword.strip()[:64]}%"
    for column in SUMMARY_DIMENSIONS:
        values = (multi or {}).get(column) or []
        if values:
            key = f"multi_{column}"
            clauses.append(f"f.{column} IN :{key}")
            params[key] = values
            expanding.append(key)
    return " AND ".join(clauses), params, expanding


def summary_options(db: Session, owner_id: int) -> dict:
    """各维度下拉多选的可选值（owner 隔离，去重，带上限标记）。"""
    ids = _owned_ids(db, owner_id)
    options: dict[str, list[str]] = {}
    truncated: dict[str, bool] = {}
    for column in SUMMARY_DIMENSIONS:
        rows = db.execute(
            text(f"""SELECT DISTINCT {column} AS v FROM api_unified_fact
                     WHERE connection_id IN :ids AND {column} IS NOT NULL AND {column} <> ''
                     ORDER BY v LIMIT :lim""").bindparams(
                bindparam("ids", expanding=True)),
            {"ids": ids or [-1], "lim": SUMMARY_OPTION_LIMIT + 1},
        ).scalars().all()
        values = [str(v) for v in rows]
        truncated[column] = len(values) > SUMMARY_OPTION_LIMIT
        options[column] = values[:SUMMARY_OPTION_LIMIT]
    # V4.202：币种下拉多选候选（owner 隔离，去重，带上限标记）
    cur_rows = db.execute(
        text("""SELECT DISTINCT currency_code AS v FROM api_unified_fact
                 WHERE connection_id IN :ids AND currency_code IS NOT NULL AND currency_code <> ''
                 ORDER BY v LIMIT :lim""").bindparams(bindparam("ids", expanding=True)),
        {"ids": ids or [-1], "lim": SUMMARY_OPTION_LIMIT + 1},
    ).scalars().all()
    cur_values = [str(v) for v in cur_rows]
    truncated["currency_code"] = len(cur_values) > SUMMARY_OPTION_LIMIT
    options["currency_code"] = cur_values[:SUMMARY_OPTION_LIMIT]
    return {
        "dimensions": [{"key": k, "label": v} for k, v in SUMMARY_DIMENSIONS.items()],
        "fixed_dimensions": list(SUMMARY_FIXED_DIMENSIONS),
        "optional_dimensions": list(SUMMARY_OPTIONAL_DIMENSIONS),
        "default_group_dims": list(DEFAULT_GROUP_DIMS),
        "time_grains": [{"key": k, "label": v} for k, v in SUMMARY_TIME_GRAINS.items()],
        "options": options,
        "truncated": truncated,
        "option_limit": SUMMARY_OPTION_LIMIT,
        "source_table": "api_unified_fact",
    }


def summary(db: Session, owner_id: int, *, connection_id: Optional[int] = None,
            date_from: Optional[str] = None, date_to: Optional[str] = None,
            date_to_exclusive: Optional[str] = None,
            currency_code: Optional[str] = None, currency_codes: Optional[Any] = None,
            keyword: Optional[str] = None,
            grain: str = DEFAULT_TIME_GRAIN,
            group_dims: Optional[Any] = None,
            multi: Optional[dict[str, Any]] = None,
            page: int = 1, page_size: int = 20) -> dict:
    """转化汇总：时间桶 + 维度组合聚合销售 / 佣金金额，明细事实表同源口径。

    - group_dims（V4.202）：用户勾选的「显示字段」。固定维度（时间桶 + 广告主 + 模板）
      恒定分组；可选维度仅勾选者进 GROUP BY。None / 空 → 全部维度（兼容 V4.199 旧调用）。
    - 维度多选（IN）与单选并存：任一维度传多选数组即按 IN 过滤；
    - 金额按 api_unified_fact 原值求和（原币未换算），不归并订单净额；
    - owner 隔离、参数绑定无拼接注入；分页与本页合计由同一批 rows 计算。
    """
    grain = grain if grain in SUMMARY_TIME_GRAINS else DEFAULT_TIME_GRAIN
    ids = _owned_ids(db, owner_id)
    # 分组维度白名单：固定维度恒定 + 勾选的可选维度；未传则用全维度兼容旧调用。
    if group_dims is None:
        group_cols_dims = list(SUMMARY_DIMENSIONS)
    else:
        selected = set(_parse_multi(group_dims))
        chosen_optional = [d for d in SUMMARY_OPTIONAL_DIMENSIONS if d in selected]
        group_cols_dims = list(SUMMARY_FIXED_DIMENSIONS) + chosen_optional
    multi_values = {c: _parse_multi((multi or {}).get(c)) for c in SUMMARY_DIMENSIONS}
    where, params, expanding = _summary_where(
        ids, connection_id=connection_id, date_from=date_from, date_to=date_to,
        date_to_exclusive=date_to_exclusive, currency_code=currency_code,
        currency_codes=_parse_multi(currency_codes), keyword=keyword, multi=multi_values)
    binds = [bindparam(name, expanding=True) for name in expanding]

    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 20), 100))
    offset = (page - 1) * page_size
    bucket_expr = _time_bucket_expr(grain)
    dim_cols = ", ".join(group_cols_dims)
    group_cols = f"{bucket_expr}, {dim_cols}"

    count_sql = text(
        f"SELECT COUNT(*) FROM (SELECT 1 FROM api_unified_fact f WHERE {where} GROUP BY {group_cols})"
    ).bindparams(*binds)
    total = int(db.execute(count_sql, params).scalar() or 0)

    sql = text(f"""SELECT {bucket_expr} AS time_bucket,
            {dim_cols},
            ROUND(SUM(COALESCE(f.sale_amount_usd, 0)), 6)       AS sale_amount_usd,
            ROUND(SUM(COALESCE(f.commission_amount_usd, 0)), 6) AS commission_amount_usd
        FROM api_unified_fact f
        WHERE {where}
        GROUP BY {group_cols}
        ORDER BY time_bucket DESC, commission_amount_usd DESC, sale_amount_usd DESC
        LIMIT :lim OFFSET :off""").bindparams(*binds)
    rows = db.execute(sql, {**params, "lim": page_size, "off": offset}).mappings().all()

    def _out(r):
        item = {"time_bucket": _iso(r["time_bucket"]) or "—"}
        for col in group_cols_dims:
            item[col] = r[col] if r[col] not in (None, "") else "—"
        item["sale_amount_usd"] = _num(r["sale_amount_usd"])
        item["commission_amount_usd"] = _num(r["commission_amount_usd"])
        return item

    out_rows = [_out(r) for r in rows]
    # 本页合计：只汇总当前页数值字段，维度列不参与；口径与当前页展示完全一致。
    page_totals = {
        "sale_amount_usd": round(sum(r["sale_amount_usd"] for r in out_rows), 6),
        "commission_amount_usd": round(sum(r["commission_amount_usd"] for r in out_rows), 6),
    }
    # 列顺序：时间桶 → 固定维度（广告主/模板）→ 勾选的可选维度 → 两个数值列。
    columns = [{"column_key": "time_bucket", "label": SUMMARY_TIME_GRAINS[grain], "format": "text", "unit": ""}]
    columns += [{"column_key": k, "label": SUMMARY_DIMENSIONS[k], "format": "text", "unit": ""}
                for k in group_cols_dims]
    columns += [
        {"column_key": "sale_amount_usd", "label": "销售金额", "format": "decimal2", "unit": ""},
        {"column_key": "commission_amount_usd", "label": "佣金金额", "format": "decimal2", "unit": ""},
    ]
    return {
        "rows": out_rows,
        "columns": columns,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
        "grain": grain,
        "group_dims": list(group_cols_dims),
        "page_totals": page_totals,
        "source_table": "api_unified_fact",
        "note": "原币未换算；明细事实表同源口径，冲正/取消按原值入账",
        "unavailable_metrics": list(UNAVAILABLE_METRICS),
    }


def drilldown(db: Session, owner_id: int, fact_id: int) -> dict:
    """明细行下钻：事实行 → 商品子表 / 扩展层 → 原始 JSON + 字段映射规则。"""
    ids = _owned_ids(db, owner_id)
    fact = db.execute(
        text("""SELECT f.* FROM api_unified_fact f
                WHERE f.id=:fid AND f.connection_id IN :ids""").bindparams(
            __import__("sqlalchemy").bindparam("ids", expanding=True)),
        {"fid": fact_id, "ids": ids or [-1]},
    ).mappings().first()
    if not fact:
        return {"found": False}

    def _serialize(mapping):
        out = {}
        for k, v in dict(mapping).items():
            if isinstance(v, Decimal):
                v = _num(v)
            elif isinstance(v, (datetime, date)):
                v = _iso(v)
            out[k] = v
        return out

    items = db.execute(
        text("SELECT sku, item_name, quantity, unit_price_usd, commission_usd, ext_json "
             "FROM api_fact_item WHERE fact_id=:fid ORDER BY id"), {"fid": fact_id},
    ).mappings().all()
    ext = db.execute(
        text("SELECT data_json FROM api_fact_ext WHERE fact_id=:fid ORDER BY id LIMIT 1"),
        {"fid": fact_id},
    ).scalar()
    src = None
    if fact.get("source_record_id"):
        raw = db.execute(
            text("SELECT id, external_id, payload_json, payload_sha256, first_seen, last_seen "
                 "FROM api_source_record WHERE id=:sid"), {"sid": fact["source_record_id"]},
        ).mappings().first()
        if raw:
            src = _serialize(raw)
    maps = []
    if fact.get("template_id"):
        rows = db.execute(
            text("""SELECT source_path, target_field, transform, note, enabled
                    FROM api_field_map WHERE template_id=:t AND enabled=1
                    ORDER BY id"""), {"t": fact["template_id"]},
        ).all()
        maps = [{"source_path": r[0], "target_field": r[1], "transform": r[2],
                 "note": r[3] or ""} for r in rows]

    return {
        "found": True,
        "fact": _serialize(fact),
        "columns": field_labels(db, "fact")["columns"],
        "items": [_serialize(r) for r in items],
        "ext": ext if isinstance(ext, dict) else (_parse_json(ext) if ext else {}),
        "source": src,
        "field_maps": maps,
        "chain": ["api_unified_fact", "api_fact_item / api_fact_ext", "api_source_record"],
    }


# ---------------------------------------------------------------------------
# V4.142：报表明细导出（CSV，UTF-8 BOM 兼容 Excel 中文）。
# ---------------------------------------------------------------------------
import csv as _csv
import io as _io

EXPORT_MAX_ROWS = 50000  # 单次导出上限，防止超大结果拖垮内存 / 响应


def _beijing_cell(value: Any, fmt: str) -> str:
    """把库内 UTC 时间按东八区格式化，与前端 fmtBeijing 口径一致。"""
    if value is None or value == "":
        return ""
    raw = value.isoformat(sep=" ") if isinstance(value, (datetime, date)) else str(value)
    # 纯日期（event_date）本就是业务日，不套时区；datetime 视为 naive UTC 补 +8h。
    if fmt == "date":
        return raw[:10]
    if fmt == "datetime":
        candidate = raw.replace("T", " ")
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return (dt + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            return raw
    return raw


CURRENCY_SYMBOLS = {
    "USD": "💲", "CNY": "¥", "JPY": "¥", "EUR": "€", "GBP": "£",
    "CAD": "C$", "AUD": "A$", "NZD": "NZ$", "CHF": "CHF", "SEK": "kr",
    "BRL": "R$", "MXN": "MX$", "INR": "₹", "KRW": "₩", "SGD": "S$",
}


def currency_code(code: Any) -> str:
    """币种列显示 ISO 简称，如 USD / EUR；不在这里显示符号。"""
    return str(code or "").strip().upper()


def currency_symbol(code: Any) -> str:
    """金额数字后的真实币种符号；未知币种显示 ISO 代码，绝不臆造符号。"""
    text = currency_code(code)
    return CURRENCY_SYMBOLS.get(text, text)


def _csv_value(value: Any, col: dict, currency: Any = "") -> str:
    """按 api_field_label 的 format / enum_map 格式化。

    V4.197：币种列只显示 ISO 简称；金额数字后追加真实币种符号。
    """
    fmt = col.get("format") or "text"
    enum_map = col.get("enum_map") or {}
    unit = col.get("unit") or ""
    if value is None or value == "":
        return ""
    if fmt in ("enum", "bool"):
        key = "1" if (fmt == "bool" and value in (True, 1, "1", "true")) else (
            "0" if fmt == "bool" else str(value))
        return str(enum_map.get(key, value))
    if fmt == "currency":
        return currency_code(value)
    if fmt == "datetime" or fmt == "date":
        return _beijing_cell(value, fmt)
    if fmt == "decimal2":
        try:
            text = f"{float(value):.2f}"
        except (TypeError, ValueError):
            text = str(value)
        suffix = currency_symbol(currency) if currency else unit
        return text + (" " + suffix if suffix else "")
    if fmt == "int":
        return str(value) + (" " + unit if unit else "")
    return str(value)


def export_rows(db: Session, owner_id: int, *, connection_id: Optional[int] = None,
                date_from: Optional[str] = None, date_to: Optional[str] = None,
                date_to_exclusive: Optional[str] = None,
                advertiser_name: Optional[str] = None, campaign_name: Optional[str] = None,
                event_name: Optional[str] = None, action_status: Optional[str] = None,
                keyword: Optional[str] = None, currency_code: Optional[str] = None) -> dict:
    """导出当前筛选下的全部明细：配置驱动表头 + 格式化值行，owner 隔离。

    - 筛选条件与 details() 共用 _detail_where()，所见即所得；
    - 展示列同样走 _detail_columns()（api_field_label 可见列 + 标识符白名单）；
    - 超过 EXPORT_MAX_ROWS 时截断并在 payload 里标记 truncated（诚实告知，不静默丢数据）。
    """
    ids = _owned_ids(db, owner_id)
    where, params = _detail_where(
        ids, connection_id=connection_id, date_from=date_from, date_to=date_to,
        date_to_exclusive=date_to_exclusive,
        advertiser_name=advertiser_name, campaign_name=campaign_name,
        event_name=event_name, action_status=action_status, keyword=keyword,
        currency_code=currency_code)
    total = int(db.execute(
        text(f"SELECT COUNT(*) FROM api_unified_fact f WHERE {where}").bindparams(
            __import__("sqlalchemy").bindparam("ids", expanding=True)),
        params,
    ).scalar() or 0)

    query_cols, base_visible_cols = _detail_columns(db)
    visible_cols = _display_columns(base_visible_cols)
    cols = ", ".join(f"f.{c}" for c in query_cols)
    limit = min(total, EXPORT_MAX_ROWS)
    rows = db.execute(
        text(f"SELECT {cols} FROM api_unified_fact f WHERE {where} "
             f"ORDER BY CASE WHEN f.event_at_utc IS NOT NULL "
             f"THEN date(f.event_at_utc, '+8 hours') ELSE f.event_date END DESC, "
             f"f.id DESC LIMIT :lim").bindparams(
            __import__("sqlalchemy").bindparam("ids", expanding=True)),
        {**params, "lim": limit},
    ).mappings().all()
    summaries = _product_summaries(db, [int(r["id"]) for r in rows])

    header = [c["label"] for c in visible_cols]
    data = []
    for r in rows:
        precise_day = _beijing_date(r["event_at_utc"])
        cells = []
        for c in visible_cols:
            key = c["column_key"]
            if key in PRODUCT_SUMMARY_KEYS:
                value = summaries.get(int(r["id"]), {}).get(key)
            else:
                value = r[key]
            if key == "event_date" and precise_day:
                value = precise_day
            cells.append(_csv_value(value, c, r["currency_code"]))
        data.append(cells)
    return {
        "header": header,
        "columns": visible_cols,
        "rows": data,
        "total": total,
        "exported": len(data),
        "truncated": total > len(data),
        "max_rows": EXPORT_MAX_ROWS,
        "source_table": "api_unified_fact",
    }


def build_export_csv(payload: dict) -> bytes:
    """把 export_rows 结果编码为带 UTF-8 BOM 的 CSV 字节（Excel 直接双击不乱码）。"""
    buf = _io.StringIO()
    writer = _csv.writer(buf)
    writer.writerow(payload["header"])
    for row in payload["rows"]:
        writer.writerow(["" if v is None else str(v) for v in row])
    # 首行附筛选口径说明，明确"导出的是当前筛选的全部明细"，避免误读为统计值。
    note = payload.get("note")
    if note:
        buf.write("\r\n")
        writer.writerow([note])
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")
