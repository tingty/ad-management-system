# -*- coding: utf-8 -*-
"""V4.138 / P4 · 广告主数据：渠道协议适配层（验证"加模板+加映射不改代码"）。

设计目标：
  把各联盟 API 的差异全部下沉到「模板 protocol 配置」，业务代码只认协议能力，
  不再写死某一家。新增渠道 = 在 advertiser_api.PRESET_TEMPLATES 加一条 protocol
  + 在 migrations 加一份字段映射 seed，请求 / 拉取 / 落库 / 报表链路零改动。

协议能力（protocol 字段，全部可选；缺省 = CJ 行为，保证 V4.124–V4.137 完全兼容）：
  style            graphql | rest                默认 graphql
  http_method      POST / GET                    默认按 style（graphql→POST, rest→GET）
  auth             bearer | query_param         默认 bearer
  token_param      query_param 时的参数名        默认 accessToken
  cid_in           body | path | query | none    默认 body；none = 模板无 CID 概念（PartnerStack 按文档只填 API Key）
  path_template    rest 的 URL 路径模板          默认 ""
  records_path     明细数组在响应中的点分路径    默认 data.<query_name>.records
  count_path       总数路径                      默认 data.<query_name>.count
  cursor_path      游标路径                      默认 data.<query_name>.maxCommissionId
  complete_path    结束标志路径                  默认 data.<query_name>.payloadComplete
  external_id_path 幂等键在明细中的路径          默认 commissionId
  date_params      rest 日期参数名映射           默认 {"since":"startDate","before":"endDate"}
  date_value_format epoch_ms：日期字符串转毫秒时间戳（PartnerStack）
  endpoint_path    rest 固定路径后缀（PartnerStack v2/rewards）
  extra_params     rest 固定 query 参数（limit / order_by 等）
  cursor_from_last 游标不在响应元数据中，取最后一条记录的 external_id_path（PartnerStack）
  complete_invert  complete_path 为 has_more，结束标志需反转（PartnerStack）

不在本层处理：Token 加解密（advertiser_api）、字段映射与目标列（advertiser_ingest）、
调度与限流（advertiser_scheduler）、报表查询（advertiser_reports）。
"""
from __future__ import annotations

import base64
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import advertiser_api


def _dig(obj: Any, path: str) -> Any:
    """按点分路径取值；空路径返回 None。仅支持 dict 逐层，数组路径交给调用方。"""
    if not path or not isinstance(obj, dict):
        return None
    cur: Any = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _date_value(text: str, value_format: str, exclusive: bool = False) -> Any:
    """按协议把系统统一的 UTC 窗口字符串转成上游要求的日期值。

    V4.190 / Impact：date_only 按北京日历日取 YYYY-MM-DD。系统 before 是
    exclusive 边界（北京次日零点 UTC），对 inclusive 的 END_DATE 需减一天；
    since 直接取北京当日日期。
    """
    value = str(text or "").strip()
    if not value:
        return value
    if value_format == "date_only":
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            # 系统窗口按北京整天边界生成，先转北京日历日。
            beijing = moment.astimezone(timezone(timedelta(hours=8)))
            if exclusive:
                beijing = beijing - timedelta(days=1)
            return beijing.strftime("%Y-%m-%d")
        except ValueError:
            return value[:10]
    if value_format == "rakuten_datetime":
        # Events API 官方文档示例：YYYY-MM-DD HH:mm:ss（UTC）。
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return moment.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return value
    if value_format != "epoch_ms":
        return value
    try:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            moment = datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return int(moment.timestamp() * 1000)
    except (ValueError, TypeError, OverflowError):
        # 已经是毫秒时间戳时原样透传；非法值由上游返回参数错误，便于排查。
        return value


def protocol_of(template_code: str) -> dict:
    """取模板协议配置；未知模板返回 CJ 缺省协议（向后兼容）。"""
    tpl = advertiser_api.template_by_code(template_code or "") or {}
    proto = dict(tpl.get("protocol") or {})
    proto.setdefault("style", "graphql")
    proto.setdefault("auth", "bearer")
    proto.setdefault("cid_in", "body")
    proto.setdefault("external_id_path", "commissionId")
    return proto


def default_paths(query_name: str) -> dict:
    """GraphQL 缺省响应路径（V4.129 CJ 契约），供协议未声明时回退。"""
    base = f"data.{query_name}"
    return {
        "records_path": f"{base}.records",
        "count_path": f"{base}.count",
        "cursor_path": f"{base}.maxCommissionId",
        "complete_path": f"{base}.payloadComplete",
    }


def build_request(*, template_code: str, endpoint: str, token: str, cid: str,
                  since_event_date: str, before_event_date: str,
                  since_commission_id: str = "") -> dict:
    """按模板协议构造一次请求，返回 method / url / headers / json_body / params。

    业务代码（test_connection / fetch_window）只消费这个契约，不关心是 GraphQL
    还是 REST，也不关心 Token 放在 Header 还是 Query。
    """
    tpl = advertiser_api.template_by_code(template_code or "") or {}
    proto = protocol_of(template_code)
    style = proto.get("style", "graphql")
    method = str(proto.get("http_method") or ("POST" if style == "graphql" else "GET")).upper()
    url = (endpoint or "").strip() or (tpl.get("default_endpoint") or "")
    suffix = str(proto.get("endpoint_path") or "").strip("/")
    if suffix and not url.rstrip("/").endswith(suffix):
        url = url.rstrip("/") + "/" + suffix

    headers: dict = {"Content-Type": "application/json"}
    json_body: Optional[dict] = None
    params: dict = dict(proto.get("extra_params") or {})

    # 认证方式下沉到协议：bearer 走 Header，query_param 走 URL 参数，
    # V4.190 / basic 走 HTTP Basic（Account SID 作用户名、Auth Token 作密码）。
    auth_mode = str(proto.get("auth", "bearer"))
    basic_sid = ""
    if auth_mode == "query_param":
        params[str(proto.get("token_param") or "accessToken")] = token
    elif auth_mode == "basic":
        raw = (token or "").strip()
        if raw.startswith("basic:"):
            pieces = raw[len("basic:"):].split("|", 1)
            if len(pieces) == 2:
                basic_sid, basic_secret = pieces[0].strip(), pieces[1].strip()
                credential = f"{basic_sid}:{basic_secret}".encode("utf-8")
                headers["Authorization"] = "Basic " + base64.b64encode(credential).decode("ascii")
            else:
                headers["Authorization"] = f"Bearer {token}"
        else:
            # 兼容老数据：组合凭据未带前缀时，按「用户名:密码」直接编码。
            headers["Authorization"] = "Basic " + base64.b64encode(
                token.encode("utf-8")).decode("ascii")
    else:
        headers["Authorization"] = f"Bearer {token}"

    # path 型参数：把占位符替换进 URL 路径。
    # V4.190 / Impact：{sid} 取 HTTP Basic 用户名，{report_id} 等取 path_values 固定声明；
    # 既有 Awin 仍只用 {cid}，行为零变化。
    if proto.get("path_template"):
        suffix = str(proto["path_template"])
        suffix = suffix.replace("{cid}", str(cid))
        suffix = suffix.replace("{sid}", basic_sid)
        for key, value in dict(proto.get("path_values") or {}).items():
            suffix = suffix.replace("{" + key + "}", str(value))
        url = url.rstrip("/") + "/" + suffix.lstrip("/")

    if style == "graphql":
        json_body = advertiser_api.build_detail_payload(
            cid, since_event_date, before_event_date, since_commission_id)
    else:
        names = dict(proto.get("date_params") or {"since": "startDate", "before": "endDate"})
        value_format = str(proto.get("date_value_format") or "")
        if names.get("since"):
            params[str(names["since"])] = _date_value(
                since_event_date, value_format, exclusive=False)
        if names.get("before"):
            # date_only 的上游 END_DATE 是包含当日的自然日，而系统 before 是
            # exclusive 边界（北京次日零点），需减一天避免多拉一天。
            params[str(names["before"])] = _date_value(
                before_event_date, value_format, exclusive=(value_format == "date_only"))
        # V4.144：cid_in=none 表示模板按文档无 CID 概念，即使历史连接残留 cid
        # 也绝不注入任何发布者 ID 参数；path 型已在上方单独处理。
        if cid and proto.get("cid_in") in ("query", "body"):
            cid_param = str(proto.get("cid_param") or "publisherId")
            if cid_param:
                params[cid_param] = cid
        if since_commission_id and proto.get("cursor_param"):
            params[str(proto["cursor_param"])] = since_commission_id
        # V4.150：页码型分页（Rakuten Events 等）复用同一个 cursor 入参；
        # 调度层看到的仍是统一的 cursor 字符串，业务代码无需知道是页码还是游标。
        if since_commission_id and proto.get("page_param"):
            try:
                params[str(proto["page_param"])] = int(since_commission_id)
            except (TypeError, ValueError):
                params[str(proto["page_param"])] = since_commission_id

    return {"method": method, "url": url, "headers": headers,
            "json_body": json_body, "params": params}


def parse_response(*, template_code: str, body: dict) -> dict:
    """按模板协议从上游响应中提取 records / count / cursor / complete。

    返回统一契约：records(list[dict]) / count(int) / cursor(str) / complete(bool)。
    """
    tpl = advertiser_api.template_by_code(template_code or "") or {}
    proto = protocol_of(template_code)
    style = proto.get("style", "graphql")
    paths = default_paths(str(tpl.get("query_name") or ""))
    for key in ("records_path", "count_path", "cursor_path", "complete_path"):
        if key in proto:
            paths[key] = proto[key]

    records_raw = _dig(body, paths.get("records_path") or "")
    if records_raw is None and style == "rest" and isinstance(body, list):
        records_raw = body  # 顶层数组型响应（如 Awin transactions）
    # V4.150：包装键由模板声明，支持 {transactions:[...]} / {data:[...]} 等形态。
    if records_raw is None and isinstance(body, dict):
        for key in proto.get("record_wrappers") or []:
            candidate = body.get(str(key))
            if isinstance(candidate, list):
                records_raw = candidate
                break
    # V4.150：官方 OpenAPI 把单笔 transaction 声明为 object；若响应体本身含幂等键，
    # 就把它当作单条记录，避免把「有数据」误判成空窗口。
    if (records_raw is None and proto.get("single_record") and isinstance(body, dict)
            and body.get(str(proto.get("external_id_path") or "")) is not None):
        records_raw = [body]
    raw_records = [r for r in (records_raw or []) if isinstance(r, dict)]
    records = list(raw_records)
    # V4.150：通用记录过滤器。Rakuten 同一交易会回 is_event=N/Y 两条同额记录，
    # 只保留交易视角 N，避免报表重复计佣；分页完成判断仍用原始条数。
    filter_cfg = proto.get("record_filter") or {}
    if filter_cfg and filter_cfg.get("field"):
        expected = str(filter_cfg.get("equals") or "").upper()
        field = str(filter_cfg["field"])
        records = [r for r in records
                   if str(_dig(r, field) if "." in field else r.get(field) or "").upper() == expected]
    count_raw = _dig(body, paths.get("count_path") or "")
    if count_raw is None:
        count_raw = len(records)
    cursor = _dig(body, paths.get("cursor_path") or "")
    raw_complete = _dig(body, paths.get("complete_path") or "")
    if raw_complete is None:
        complete = True
    else:
        complete = bool(raw_complete)
        if proto.get("complete_invert"):
            complete = not complete
    # PartnerStack 型游标：响应只给 has_more，游标取本页最后一条记录的 key。
    if not cursor and proto.get("cursor_from_last") and records:
        cursor = records[-1].get(str(proto.get("external_id_path") or "key")) or ""
    # V4.150：页码型协议用「本页不满」判定结束，并把下一页页码作为统一 cursor。
    if proto.get("page_param"):
        page_size = int(proto.get("page_size") or 0)
        if proto.get("complete_when_short") and page_size > 0:
            complete = len(raw_records) < page_size
        else:
            complete = not raw_records
        if not complete:
            try:
                current = int(cursor or (proto.get("extra_params") or {}).get("page", 1))
            except (TypeError, ValueError):
                current = 1
            cursor = str(current + 1)
        else:
            cursor = ""
    # rest 无游标协议：单窗口即完成（数据窗口由调度层分片保证）
    elif style == "rest" and not paths.get("cursor_path") and not proto.get("cursor_from_last"):
        complete = True
        cursor = ""
    return {
        "records": records,
        "count": int(count_raw or 0),
        "cursor": str(cursor or ""),
        "complete": bool(complete) if complete is not None else True,
    }


def external_id_of(record: dict, template_code: str) -> str:
    """按协议取幂等键；缺省 commissionId。第二模板可声明 id / transactionId 等。"""
    proto = protocol_of(template_code)
    value = _dig(record, str(proto.get("external_id_path") or "commissionId"))
    return str(value or "").strip()


_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_ISO_CURRENCIES = {
    "AED", "ARS", "AUD", "BDT", "BGN", "BRL", "CAD", "CHF", "CLP", "CNY", "COP",
    "CZK", "DKK", "EGP", "EUR", "GBP", "HKD", "HUF", "IDR", "ILS", "INR", "JPY",
    "KRW", "MXN", "MYR", "NGN", "NOK", "NZD", "PEN", "PHP", "PKR", "PLN", "RON",
    "RUB", "SAR", "SEK", "SGD", "THB", "TRY", "TWD", "UAH", "USD", "VND", "ZAR",
}


def _currency_code(value: Any, default: str = "USD") -> tuple[str, str]:
    """归一为 ISO 4217 大写代码；缺失/非法按用户确认口径默认 USD。"""
    text = str(value or "").strip().upper()
    if _CURRENCY_RE.match(text) and text in _ISO_CURRENCIES:
        return text, "api"
    default = str(default or "USD").strip().upper()
    return (default if default in _ISO_CURRENCIES else "USD"), "default"


def currency_of(record: dict, template_code: str) -> tuple[str, str, str]:
    """返回 (销售币种, 佣金币种, 来源说明)。

    V4.195：模板 protocol.currency_fields 声明取值路径；同币种时来源只记一次。
    用户确认「上游未提供默认 USD」，因此绝不猜测非标准字符串。
    """
    proto = protocol_of(template_code)
    cfg = dict(proto.get("currency_fields") or {})
    if not cfg:
        return ("USD", "USD", "default:USD")

    def pick(spec: Any, fallback: str = "USD") -> tuple[str, str]:
        if isinstance(spec, str):
            spec = {"path": spec}
        spec = dict(spec or {})
        default = str(spec.get("default") or fallback or "USD")
        if spec.get("const"):
            code, _ = _currency_code(spec["const"], default)
            return code, "const:" + str(spec["const"])
        paths = spec.get("paths") or ([spec["path"]] if spec.get("path") else [])
        for path in paths:
            value = _dig(record, str(path))
            if value is not None and str(value).strip():
                code, _ = _currency_code(value, default)
                return code, f"path:{path}"
        code, _ = _currency_code(None, default)
        return code, "default:" + code

    sale, sale_source = pick(cfg.get("sale"), "USD")
    comm_spec = cfg.get("commission", cfg.get("sale"))
    commission, comm_source = pick(comm_spec, sale)
    source = sale_source if commission == sale and comm_source.startswith("default") else (
        f"sale={sale_source};commission={comm_source}" if sale_source != comm_source else sale_source)
    return sale, commission, source


def request_display(*, method: str, url: str, params: dict) -> str:
    """给「测试」抽屉显示的完整请求 URL（含 query），与真实请求一致。"""
    if not params:
        return url
    from urllib.parse import urlencode
    sep = "&" if "?" in url else "?"
    return url + sep + urlencode(params)
