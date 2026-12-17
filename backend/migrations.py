"""
轻量级 schema 自愈（SQLite / Postgres 通用）。
create_all 只建新表，不会给已存在的表加列；本模块扫描元数据与库内实际列差异，
自动 ALTER TABLE ADD COLUMN，避免「模型改了、演示库还是旧结构」导致的运行时错误。

V4.37：旧「素材管理」业务表（campaigns / materials / frameworks / angles /
platform_specs / jobs / review_records 等）已从模型层移除，历史库中的这些表
保持原样不再迁移（数据保留但不被系统使用）。

V4.127（广告主数据 P1-A）：在此之上叠加「保障三 · 版本化列迁移」——
  - 结构变更写成版本函数，执行记录落 schema_migrations，可重复执行不重复应用；
  - v_api_order_final 视图由本模块统一创建 / 重建；
  - rename_column() 一次同步四处：物理列 → api_field_map.target_field → 视图 → 代码引用审计；
  - api_field_label 种子配置在此落地（保障一：报表展示名不硬编码）。
"""
import json
import os
import re
from pathlib import Path

from sqlalchemy import inspect, text
from database import engine, Base, SessionLocal
import models  # noqa: F401  注册全部表到 Base.metadata，create_all 才能建新表


# ---------------------------------------------------------------------------
# 订单最终视图：按 (模板, 连接, 订单) 聚合净额与取消单。报表默认查此视图。
# 不使用 actionStatus=REVERSED（CJ 官方枚举无此值）；正负相抵净额归零即取消单。
# ---------------------------------------------------------------------------
ORDER_VIEW_NAME = "v_api_order_final"
ORDER_VIEW_SQL = f"""
CREATE VIEW IF NOT EXISTS {ORDER_VIEW_NAME} AS
SELECT
    f.template_id,
    f.connection_id,
    f.order_id,
    ROUND(SUM(COALESCE(f.sale_amount_usd, 0)), 6)       AS net_sale_usd,
    ROUND(SUM(COALESCE(f.commission_amount_usd, 0)), 6) AS net_commission_usd,
    COUNT(*)                                            AS detail_count,
    CASE WHEN ROUND(SUM(COALESCE(f.sale_amount_usd, 0)), 6) = 0
          AND ROUND(SUM(COALESCE(f.commission_amount_usd, 0)), 6) = 0
         THEN 1 ELSE 0 END                              AS is_void,
    MIN(f.event_date)                                   AS first_event_date,
    MAX(f.event_date)                                   AS last_event_date,
    MIN(f.event_at_utc)                                 AS first_event_at_utc,
    MAX(f.updated_at)                                   AS last_updated_at
FROM api_unified_fact f
GROUP BY f.template_id, f.connection_id, f.order_id
"""


# ---------------------------------------------------------------------------
# 保障一：20 个业务字段的展示名配置（唯一权威种子）。
# scope=order_final 的少量行供订单视图报表使用；fact 为明细表默认。
# ---------------------------------------------------------------------------
FIELD_LABEL_SEED = [
    # column_key, label, unit, format, sort_no, visible, enum_map
    ("commission_id",          "ID / 佣金ID",      None,  "text",     1, True,  None),
    # V4.200：广告主ID 与 广告主名称拆成两个独立列；ID 归溯源元数据（不计入 20 业务字段）。
    ("advertiser_id",          "广告主ID",          None,  "text",     2, True,  None),
    ("advertiser_name",        "广告主名称",        None,  "text",     2, True,  None),
    # V4.156：报表溯源列——广告主（连接名）与模板，方便识别数据归属。
    # sort_no 与 advertiser_name 同为 2，ORDER BY sort_no,id 使其紧跟其后，
    # 不重排其他列（seed 对已存在行不更新，重排会造成新旧库顺序不一致）。
    ("connection_name",        "广告主",            None,  "text",     2, True,  None),
    ("template_name",          "模板",              None,  "text",     2, True,  None),
    # V4.195：币种为溯源元数据，不计入 20 业务字段；金额列不再固定 USD。
    # V4.197：佣金币种列已合并到 currency_code，不再单独展示。
    ("currency_code",          "币种",              None,  "currency", 2, True,  None),
    ("order_id",               "订单号",            None,  "text",     3, True,  None),
    ("event_date",             "日期（事件日期）",  None,  "date",     4, True,  None),
    ("campaign_name",          "品牌名称",          None,  "text",     5, True,  None),
    ("action_status",          "订单状态",          None,  "enum",     6, True,
     {"new": "新建", "extended": "延长", "locked": "锁定", "closed": "关闭",
      "hold": "挂起", "pending": "待审核", "approved": "已通过",
      "declined": "已拒绝", "paid": "已支付"}),
    ("event_name",             "事件名称",          None,  "text",     7, True,  None),
    ("sale_amount_usd",        "销售金额",          None,  "decimal2", 8, True,  None),
    ("commission_amount_usd",  "佣金金额",          None,  "decimal2", 9, True,  None),
    ("unit_price_usd",         "单价",              None,  "decimal2", 10, True, None),
    ("validation_status",      "审核状态",          None,  "enum",     11, True,
     {"PENDING": "待审核", "ACCEPTED": "已接受", "DECLINED": "已拒绝", "AUTOMATED": "自动通过"}),
    ("is_void",                "合并后是否为取消单", None, "bool",     12, True,
     {"0": "否", "1": "是"}),
    ("ad_id",                  "广告ID",            None,  "text",     13, True,  None),
    ("click_date",             "点击日期",          None,  "datetime", 14, True,  None),
    ("correction_reason",      "纠正原因",          None,  "enum",     15, True,
     {"INVALID_CREDIT_CARD": "无效信用卡", "RETURNED_MERCHANDISE": "退货",
      "DUPLICATED_ORDER": "重复订单", "CANT_SHIP_OR_SOLD_OUT": "无法发货或售罄",
      "UNQUALIFIED_LEAD": "不合格线索", "QUALIFIED_LEAD": "合格线索",
      "OTHER_REASON": "其他原因"}),
    ("country",                "交易国家",          None,  "text",     16, True,  None),
    ("coupon",                 "优惠码ID",          None,  "text",     17, True,  None),
    ("posting_date",           "推送时间",          None,  "datetime", 18, True,  None),
    ("publisher_id",           "渠道商ID",          None,  "text",     19, True,  None),
    ("publisher_name",         "渠道商名称",        None,  "text",     20, True,  None),
]

ORDER_LABEL_SEED = [
    ("net_sale_usd",        "净销售金额（原币未换算）", None, "decimal2", 1, True, None),
    ("net_commission_usd",  "净佣金金额（原币未换算）", None, "decimal2", 2, True, None),
    ("detail_count",        "佣金明细条数", None,  "int",      3, True, None),
    ("is_void",             "取消单",       None,  "bool",     4, True, {"0": "否", "1": "是"}),
    ("first_event_date",    "首次事件日期", None,  "date",     5, True, None),
    ("last_event_date",     "末次事件日期", None,  "date",     6, True, None),
]


# ---------------------------------------------------------------------------
# V4.130：CJ 模板字段映射种子（api_field_map 的唯一权威配置）。
# source_path 与 GraphQL Object: PublisherCommission 字段一一对应；
# 目标分 fact（统一事实表）/ item（商品子表）/ source_record（原始层幂等键）/
# ext（扩展层 data_json 键）/ __skip__（显式忽略，原始层仍保留）。
# 请求字段必须全部登记，P1-B 落库前按此做「未登记即告警」覆盖检查。
# ---------------------------------------------------------------------------
CJ_TEMPLATE_ID = "cj_publisher_commissions"
CJ_FIELD_MAP_SEED = [
    # ---- 12 个核心确认字段（含同源/派生）----
    ("commissionId",                    "fact.commission_id",                  "direct",      "ID / 幂等键"),
    ("commissionId",                    "source_record.external_id",           "direct",      "原始层幂等键"),
    ("advertiserName",                  "fact.advertiser_name",                "direct",      "广告主名称"),
    ("advertiserName",                  "fact.campaign_name",                  "direct",      "Q3：品牌名称同取顶层 advertiserName"),
    ("orderId",                         "fact.order_id",                       "direct",      "订单号 / 合并键"),
    ("eventDate",                       "fact.event_date",                     "utc_date",    "Q2：事件日期 UTC→业务日期"),
    ("actionStatus",                    "fact.action_status",                  "enum_map",    "订单状态（官方小写枚举）"),
    ("actionTrackerName",               "fact.event_name",                     "direct",      "Q4：事件名称"),
    ("saleAmountUsd",                   "fact.sale_amount_usd",                "decimal",     "销售金额"),
    ("pubCommissionAmountUsd",          "fact.commission_amount_usd",          "decimal",     "发布者佣金金额"),
    ("saleAmountUsd",                   "fact.unit_price_usd",                 "derived",     "主表均价 = sale / qty_internal（中间量，不落列）"),
    ("validationStatus",                "fact.validation_status",              "enum_map",    "审核状态"),
    ("__derived__is_void",              "fact.is_void",                        "derived",     "按订单合并净额归零判定取消单；官方无 REVERSED 枚举"),
    # ---- V4.127 提升可见的 6 个新增业务字段 ----
    ("aid",                             "fact.ad_id",                          "direct",      "广告 ID（可空）"),
    ("clickDate",                       "fact.click_date",                     "utc_datetime", "点击日期（可空）"),
    ("correctionReason",                "fact.correction_reason",              "enum_map",    "纠正原因"),
    ("country",                         "fact.country",                        "direct",      "交易国家"),
    ("coupon",                          "fact.coupon",                         "direct",      "优惠码 ID"),
    ("publisherId",                     "fact.publisher_id",                   "direct",      "渠道商 CID（与连接校验）"),
    ("publisherName",                   "fact.publisher_name",                 "direct",      "渠道商名称"),
    # ---- 合并 / 对账技术列 ----
    ("original",                        "fact.original",                       "bool",        "原始单 true / 修正单 false"),
    ("originalActionId",                "fact.original_action_id",             "direct",      "原始与修正的关联键"),
    ("postingDate",                     "fact.posting_date",                   "utc_datetime", "对账保留；增量水位按 eventDate"),
    # ---- 商品子表 ----
    ("items[].sku",                     "item.sku",                            "direct",      "商品 SKU"),
    ("items[].quantity",                "item.quantity",                       "direct",      "数量（增量可负，不进统一表）"),
    ("items[].perItemSaleAmountUsd",    "item.unit_price_usd",                 "direct",      "子表精确单价（USD），多 SKU 以此为准"),
    ("items[].totalCommissionUsd",      "item.commission_usd",                 "decimal",     "子表佣金（USD）"),
    # ---- 有请求但无统一列：落扩展层，零丢失 ----
    ("actionTrackerId",                 "ext.action_tracker_id",               "direct",      "广告主定义的动作 ID"),
    # V4.200：广告主ID 独立列（与名称拆解）；ext.advertiser_id 保留原始值留痕。
    ("advertiserId",                    "fact.advertiser_id",                  "direct",      "广告主ID（CJ advertiserId）"),
    ("advertiserId",                    "ext.advertiser_id",                   "direct",      "广告主 CID（原始留痕）"),
    ("initiatingBrowser",               "ext.initiating_browser",              "direct",      "发起浏览器"),
    ("initiatingDeviceName",            "ext.initiating_device_name",          "direct",      "发起设备名"),
    ("initiatingDeviceType",            "ext.initiating_device_type",          "direct",      "发起设备类型"),
    ("isCrossDevice",                   "ext.is_cross_device",                 "bool",        "跨设备归因"),
    ("lockingDate",                     "ext.locking_date",                    "utc_datetime", "锁定日期"),
    ("lockingMethod",                   "ext.locking_method",                  "direct",      "锁定方式"),
    ("pubCommissionAmountPubCurrency",  "ext.pub_commission_amount_pub_currency", "decimal",  "发布者币种佣金"),
    ("reviewedStatus",                  "ext.reviewed_status",                 "direct",      "广告主复核状态"),
    ("saleAmountPubCurrency",           "ext.sale_amount_pub_currency",        "decimal",     "发布者币种销售额"),
    ("shopperId",                       "ext.shopper_id",                      "direct",      "购物者 ID（发布者可见）"),
    ("source",                          "ext.source",                          "direct",      "交易来源"),
    ("websiteId",                       "ext.website_id",                      "direct",      "网站 ID"),
    ("websiteName",                     "ext.website_name",                    "direct",      "网站名称"),
    ("verticalAttributes.brand",        "ext.vertical_brand",                  "direct",      "广告主自定义属性 · 品牌"),
    ("verticalAttributes.campaignId",   "ext.vertical_campaign_id",            "direct",      "广告主自定义属性 · 活动 ID"),
    ("verticalAttributes.itemId",       "ext.vertical_item_id",                "direct",      "广告主自定义属性 · 商品 ID"),
    ("verticalAttributes.itemName",     "ext.vertical_item_name",              "direct",      "广告主自定义属性 · 商品名"),
    ("verticalAttributes.custCountry",  "ext.vertical_cust_country",           "direct",      "广告主自定义属性 · 客户国家"),
    ("items[].perItemSaleAmountPubCurrency", "ext.item_per_item_sale_pub_currency", "decimal", "子表发布者币种单价"),
    ("items[].totalCommissionPubCurrency",   "ext.item_total_commission_pub_currency", "decimal", "子表发布者币种佣金"),
    # ---- 显式忽略（原始层仍保留，不参与统一表/扩展层）----
    ("actionType",                      "__skip__",                            "skip",        "本轮口径不使用"),
    ("clickReferringURL",               "__skip__",                            "skip",        "非必需，避免解析开销"),
    ("verticalAttributes.campaignName", "__skip__",                            "skip",        "Q3 后品牌名取顶层 advertiserName，避免同源歧义"),
    ("situations",                      "__skip__",                            "skip",        "解析慢，首版不取"),
    ("situationDetails",                "__skip__",                            "skip",        "解析慢，首版不取"),
]


# ---------------------------------------------------------------------------
# V4.138 / P4：第二渠道模板 Awin 的字段映射 seed。
# 结构来源：Awin Publisher API /publishers/{id}/transactions/ 官方响应字段。
# 目的：验证"加模板 + 加映射不改代码"——映射 target 复用统一 20 列，业务代码零改动。
# ---------------------------------------------------------------------------
AWIN_TEMPLATE_ID = "awin_publisher_transactions"
AWIN_FIELD_MAP_SEED = [
    # ---- 语义源路径（幂等键 / 订单键 / 销售金额），供 ingest 反查 ----
    ("id",                        "source_record.external_id", "direct", "Awin 交易 ID / 幂等键"),
    ("id",                        "fact.commission_id",        "direct", "ID（复用列）"),
    ("orderRef",                  "fact.order_id",             "direct", "订单号 / 合并键"),
    ("saleAmount.amount",         "fact.sale_amount_usd",      "decimal", "销售金额（Awin 返回货币见 ext）"),
    # ---- 统一 20 列映射 ----
    ("campaign",                  "fact.advertiser_name",      "direct", "广告主名称（Awin 活动名）"),
    ("campaign",                  "fact.campaign_name",        "direct", "品牌/活动名同取 campaign"),
    ("transactionDate",           "fact.event_date",           "utc_date", "事件日期"),
    ("commissionStatus",          "fact.action_status",        "enum_map", "订单状态（pending/approved/declined/deleted）"),
    ("commissionAmount.amount",   "fact.commission_amount_usd", "decimal", "发布者佣金金额"),
    ("__derived__is_void",        "fact.is_void",              "derived", "按订单合并净额归零判定取消单"),
    ("clickDate",                 "fact.click_date",           "utc_datetime", "点击日期"),
    ("customerCountry",           "fact.country",              "direct", "交易国家"),
    ("voucherCode",               "fact.coupon",               "direct", "优惠码"),
    ("type",                      "ext.transaction_type",      "direct", "交易类型（Sale/Lead/Bonus 等）"),
    ("advertiserId",              "ext.advertiser_id",         "direct", "广告主 CID"),
    ("publisherId",               "ext.publisher_id",          "direct", "发布者 ID"),
    ("saleAmount.currency",       "ext.sale_currency",         "direct", "销售币种"),
    ("commissionAmount.currency", "ext.commission_currency",   "direct", "佣金币种"),
    ("clickRefs.clickRef",        "ext.click_ref",             "direct", "广告主点击引用"),
    # V4.200：广告主ID 独立列；ext.advertiser_id 保留原始值留痕。
    ("advertiserId",              "fact.advertiser_id",        "direct", "广告主ID（Awin advertiserId）"),
    ("orderRef",                  "ext.order_ref",             "direct", "订单引用"),
    ("amended",                   "ext.amended",               "bool", "是否修正交易"),
    ("declineReason",             "ext.decline_reason",        "direct", "拒绝原因"),
    ("url",                       "__skip__",                  "skip", "点击 URL，本轮不用"),
    ("customParameters",          "__skip__",                  "skip", "自定义参数，落原始层保留"),
    ("transactionParts",          "__skip__",                  "skip", "佣金组拆分，落原始层保留"),
    ("basketProducts",            "__skip__",                  "skip", "商品篮子，落原始层保留"),
]


# ---------------------------------------------------------------------------
# V4.143：PartnerStack Partner API /v2/rewards 字段映射 seed。
# 官方 OpenAPI（docs.partnerstack.com/reference/get_v2-rewards）确认：
#   - amount / transaction.amount / transaction.amount_usd 均为「分」，需 /100；
#   - created_at / updated_at / payment_date 等均为毫秒 epoch；
#   - Reward 没有独立订单号、点击时间、国家、商品数量；source.key 是最近似的
#     源对象键（transaction/lead/deal），作为订单合并键使用并在说明中明示；
#   - company.name 是合作项目/广告主，customer 是下游客户，二者不可互换。
# ---------------------------------------------------------------------------
PARTNERSTACK_TEMPLATE_ID = "partnerstack"
PARTNERSTACK_FIELD_MAP_SEED = [
    # ---- 幂等键与统一报表核心列 ----
    ("key",                       "source_record.external_id", "direct", "Reward key（rwrd_*/rw_*）/ 幂等键"),
    ("key",                       "fact.commission_id",        "direct", "佣金 ID"),
    ("company.name",              "fact.advertiser_name",      "direct", "广告主 / 合作项目名称"),
    ("company.name",              "fact.campaign_name",        "direct", "官方无活动名，同取合作项目名称"),
    ("source.key",                "fact.order_id",             "direct", "源对象键（transaction/lead/deal），作为订单合并键"),
    ("created_at",                "fact.event_date",           "epoch_ms_date", "Reward 创建时间（毫秒 epoch）→ 事件日期"),
    # V4.162：精确业务时刻（技术列），仅供报表按北京精确月界过滤；event_date 保留日期展示口径。
    ("created_at",                "fact.event_at_utc",         "epoch_ms_datetime", "Reward 创建时间（毫秒 epoch）→ UTC 精确时刻"),
    ("reward_status",             "fact.action_status",        "enum_map", "Commission 状态：hold/pending/approved/declined/paid"),
    ("source.type",               "fact.event_name",           "direct", "官方无事件名字段，用来源类型表示事件"),
    ("transaction.amount_usd",    "fact.sale_amount_usd",      "cents_decimal", "交易额（美元分）→ 美元"),
    ("amount",                    "fact.commission_amount_usd", "cents_decimal", "Reward 金额（美元分）→ 美元"),
    ("__derived__is_void",        "fact.is_void",              "derived", "按订单净额归零判定取消单"),
    # V4.200：广告主ID 独立列（PartnerStack 广告主=合作项目，稳定标识取 company.key）。
    ("company.key",               "fact.advertiser_id",        "direct", "广告主ID（PartnerStack company.key）"),
    # ---- 扩展层：报表下钻可查阅，不挤占统一列 ----
    ("company.key",               "ext.company_key",           "direct", "合作项目 key"),
    ("company.id",                "ext.company_id",            "direct", "合作项目数字 ID"),
    ("customer.key",              "ext.customer_key",          "direct", "PartnerStack 客户 key"),
    ("customer.name",             "ext.customer_name",         "direct", "客户名称"),
    ("customer.email",            "ext.customer_email",        "direct", "客户邮箱"),
    ("customer.sub_ids",          "ext.customer_sub_ids",      "direct", "客户 Sub ID 列表（可含点击 ID）"),
    ("customer.shared_id",        "ext.customer_shared_id",    "direct", "客户共享 ID"),
    ("partnership_key",           "ext.partnership_key",       "direct", "合作关系 key"),
    ("currency",                  "ext.reward_currency",       "direct", "Reward 币种"),
    ("description",               "ext.reward_description",    "direct", "Reward 规则描述"),
    ("creation_source",           "ext.creation_source",       "direct", "创建来源：manual/offer_trigger/import/drip/api_key/content_order"),
    ("created_by",                "ext.created_by",            "direct", "创建者 key 或 system"),
    ("created_by_name",           "ext.created_by_name",       "direct", "创建者姓名"),
    ("decline_reason",            "ext.decline_reason",        "direct", "拒绝/挂起原因"),
    ("payment_status",            "ext.payment_status",        "direct", "可提现状态：pending/available/withdrawn/paid_externally"),
    ("payment_date",              "ext.payment_date",          "epoch_ms_datetime", "可提现日期"),
    ("payout_id",                 "ext.payout_id",             "direct", "提现批次 ID"),
    ("withdrawn",                 "ext.withdrawn",             "bool", "是否已提现"),
    ("source.key",                "ext.source_key",            "direct", "源对象 key（与订单合并键同源）"),
    ("transaction.amount",        "ext.transaction_amount_cents", "direct", "交易原币种金额（分）"),
    ("transaction.currency",      "ext.transaction_currency",  "direct", "交易原币种"),
    ("transaction.created_at",    "ext.transaction_created_at", "epoch_ms_datetime", "交易创建时间"),
    ("transaction.category_key",  "ext.transaction_category_key", "direct", "交易分类 key"),
    ("transaction.product_key",   "ext.transaction_product_key", "direct", "交易产品 key"),
    ("transaction.archived",      "ext.transaction_archived",  "bool", "交易是否已归档"),
    ("drip.key",                  "ext.drip_key",              "direct", "Drip 计划 key"),
    ("drip.created_at",           "ext.drip_created_at",       "epoch_ms_datetime", "Drip 计划创建时间"),
    ("updated_at",                "ext.updated_at",            "epoch_ms_datetime", "Reward 最后更新时间"),
    # ---- 对象容器：显式登记，覆盖检查不告警；字段本身已逐项映射 ----
    ("company",                   "__skip__",                  "skip", "对象容器，只取已映射子字段"),
    ("customer",                  "__skip__",                  "skip", "对象容器，只取已映射子字段"),
    ("source",                    "__skip__",                  "skip", "对象容器，只取已映射子字段"),
    ("transaction",               "__skip__",                  "skip", "对象容器，只取已映射子字段"),
    ("drip",                      "__skip__",                  "skip", "对象容器，只取已映射子字段"),
]


# ---------------------------------------------------------------------------
# V4.150：Rakuten Advertising Events API /events/1.0/transactions 字段映射 seed。
# 官方 schema（eventsAPIResponse）是一条逐笔佣金流水：etransaction_id 为唯一键，
# order_id 为广告主订单号，sku_number / product_name 为商品信息，commissions 为佣金。
# 官方无审核状态枚举，transaction_type(batch/realtime) 仅作事件类型/状态展示。
# ---------------------------------------------------------------------------
RAKUTEN_TEMPLATE_ID = "rakuten_advertising"
RAKUTEN_FIELD_MAP_SEED = [
    # ---- 幂等键与统一报表核心列 ----
    ("etransaction_id",           "source_record.external_id", "direct", "Rakuten 交易唯一 ID / 幂等键"),
    ("etransaction_id",           "fact.commission_id",        "direct", "交易 ID 作为佣金流水 ID"),
    # V4.198：广告主名称由补查层写入 advertiser_name（反查不到则回退 MID）；
    # 旧的 advertiser_id → fact.advertiser_name 映射由迁移显式删除，避免顺序覆盖不确定。
    ("advertiser_name",           "fact.advertiser_name",      "direct", "广告主名称（Advertisers v2 补查，失败留空）"),
    # V4.200：广告主ID 独立列（Rakuten MID）；ext.advertiser_id 保留原始值留痕。
    ("advertiser_id",             "fact.advertiser_id",        "direct", "广告主ID（Rakuten MID）"),
    ("advertiser_id",             "ext.advertiser_id",         "direct", "广告主 MID（原始留痕）"),
    ("order_id",                  "fact.order_id",             "direct", "广告主订单号 / 合并键"),
    ("transaction_date",          "fact.event_date",           "rakuten_datetime", "下单时间（UTC）→ 事件日期"),
    ("process_date",              "fact.posting_date",         "rakuten_datetime", "Rakuten 处理时间（UTC）"),
    ("transaction_type",          "fact.action_status",        "direct", "官方无审核状态；展示 batch/realtime"),
    ("transaction_type",          "fact.event_name",           "direct", "事件类型：batch/realtime"),
    ("sale_amount",               "fact.sale_amount_usd",      "decimal", "商品销售金额（币种见 currency）"),
    ("commissions",               "fact.commission_amount_usd", "decimal", "发布者基础佣金"),
    ("sid",                       "fact.publisher_id",         "direct", "Rakuten Publisher SID"),
    ("is_event",                  "ext.is_event",              "yn_bool", "是否为 Event（Y/N）"),
    ("__derived__is_void",        "fact.is_void",              "derived", "按订单净额归零判定取消单"),
    # ---- 商品与扩展层 ----
    # 顶层 item.* 映射是 coverage 登记用的死映射（_item_rows 只认 items[].xxx），
    # V4.198 保留它们以免扁平流水报「未登记字段」；真正落库走下面的 items[] 映射。
    ("sku_number",                "item.sku",                  "direct", "商品 SKU（coverage 登记；实际落库见 items[].sku_number）"),
    ("quantity",                  "item.quantity",             "direct", "商品数量（coverage 登记）"),
    ("sale_amount",               "item.unit_price_usd",       "decimal", "单条流水销售额（coverage 登记）"),
    ("commissions",               "item.commission_usd",       "decimal", "单条流水佣金（coverage 登记）"),
    # V4.198：flat_item 层把扁平流水组装成 items[]，下面 item.* 映射才真正生效。
    ("items[].sku_number",        "item.sku",                  "direct", "商品 SKU（广告主未上报则为空）"),
    ("items[].quantity",          "item.quantity",             "direct", "商品数量"),
    ("items[].sale_amount",       "item.unit_price_usd",       "decimal", "单条流水销售额；多件时需在原始层核对"),
    ("items[].commissions",       "item.commission_usd",       "decimal", "单条流水佣金"),
    ("items[].product_name",      "item.item_name",            "direct", "商品名称（商品子表可见）"),
    # V4.198：报表商品摘要列读 ext.product_names（复数），修正旧 ext.product_name 键名不匹配。
    ("product_name",              "ext.product_names",         "direct", "商品名称（广告主可选上报，报表可见）"),
    ("offer_id",                  "ext.offer_id",              "direct", "产生佣金的 Offer ID"),
    # 实测响应是单数 commission_list_id（OpenAPI 文档示例写复数），以真实返回为准。
    ("commission_list_id",        "ext.commission_list_id",    "direct", "动态佣金规则清单 ID"),
    ("lock_status",               "ext.lock_status",           "direct", "订单锁定状态（实测可为 #N/A）"),
    ("order_auto_lock_date",      "ext.order_auto_lock_date",  "direct", "订单自动锁定日期"),
    ("currency",                  "ext.currency",              "direct", "销售与佣金币种"),
    ("u1",                        "ext.u1",                    "direct", "发布者点击回溯参数"),
]


# ---------------------------------------------------------------------------
# V4.192：impact.com 单一模板 impact_agency 字段映射。
# 列名来自真实账号 GET /Mediapartners/{SID}/Reports/mp_action_listing_fast/MetaData
# 的 Attributes，以及同步报表的真实 Records（小写 action_date / action_id /
# sale_amount / Payout，Subid1..3 等）。V4.190 按文档样例写的 "Action ID" /
# "Advertiser Name" 等列名在真实响应里不存在，会漏掉幂等键，故整份替换。
# ---------------------------------------------------------------------------
IMPACT_TEMPLATE_ID = "impact"          # 历史标识：迁移用，不再作为有效模板
IMPACT_FIELD_MAP_SEED = []             # 旧 seed 停用，避免迁移误重新写入
IMPACT_AGENCY_TEMPLATE_ID = "impact_agency"
IMPACT_AGENCY_FIELD_MAP_SEED = [
    # ---- 幂等键与统一报表核心列 ----
    ("action_id",              "source_record.external_id",   "direct", "Action 唯一 ID / 幂等键（真实列名）"),
    ("action_id",              "fact.commission_id",          "direct", "Action ID 作为佣金流水 ID"),
    ("action_id",              "fact.order_id",               "direct", "Action ID 作为订单合并键"),
    ("Campaign",               "fact.advertiser_name",        "direct", "真实报表以 Campaign 表示广告主/项目名"),
    ("Campaign",               "fact.campaign_name",          "direct", "活动 / 项目名"),
    ("action_date",            "fact.event_date",             "utc_date", "转化日期（北京自然日，报表同口径）"),
    ("Status",                 "fact.action_status",          "direct", "转化状态（Pending/Locked 等）"),
    ("action_tracker",         "fact.event_name",             "direct", "转化追踪器（Online Sale 等）"),
    ("sale_amount",            "fact.sale_amount_usd",        "decimal", "销售金额"),
    ("Payout",                 "fact.commission_amount_usd",  "decimal", "发布者佣金"),
    ("__derived__is_void",     "fact.is_void",                "derived", "按订单净额归零判定取消单"),
    # ---- 扩展层：MetaData 声明的真实列全部登记，避免未登记告警 ----
    ("Tax",                    "ext.tax",                     "decimal", "VAT / GST"),
    ("promo_code",             "ext.promo_code",              "direct", "优惠码"),
    ("Subid1",                 "ext.subid1",                  "direct", "点击回溯参数 1"),
    ("Subid2",                 "ext.subid2",                  "direct", "点击回溯参数 2"),
    ("Subid3",                 "ext.subid3",                  "direct", "点击回溯参数 3"),
    ("Sharedid",               "ext.sharedid",                "direct", "共享 ID"),
    ("action_tracker",         "ext.action_tracker",          "direct", "转化追踪器原文"),
    ("status_detail",          "ext.status_detail",           "direct", "状态明细（MetaData 声明列）"),
]


def _seed_field_map(conn, template_id: str, seed: list) -> int:
    """幂等写入某模板的字段映射 seed（已存在不覆盖）。"""
    added = 0
    for source, target, transform, note in seed:
        exists = conn.execute(
            text("""SELECT 1 FROM api_field_map
                    WHERE template_id=:t AND source_path=:s AND target_field=:g AND version=1"""),
            {"t": template_id, "s": source, "g": target},
        ).first()
        if exists:
            continue
        conn.execute(
            text("""INSERT INTO api_field_map
                    (template_id, source_path, target_field, transform, version, enabled, note)
                    VALUES (:t, :s, :g, :r, 1, 1, :n)"""),
            {"t": template_id, "s": source, "g": target, "r": transform, "n": note},
        )
        added += 1
    return added


def _migrate_v4138_1(conn) -> str:
    """V4.138.1：登记第二渠道 Awin 字段映射（不改任何表结构）。"""
    added = _seed_field_map(conn, AWIN_TEMPLATE_ID, AWIN_FIELD_MAP_SEED)
    return f"Awin 字段映射登记新增 {added} 行（验证加模板+映射不改代码）"


def _migrate_v4143_1(conn) -> str:
    """V4.143.1：登记 PartnerStack Partner API 字段映射，并补充状态展示枚举。"""
    added = _seed_field_map(conn, PARTNERSTACK_TEMPLATE_ID, PARTNERSTACK_FIELD_MAP_SEED)
    row = conn.execute(
        text("""SELECT id, enum_map_json FROM api_field_label
                WHERE scope='fact' AND column_key='action_status'""")
    ).first()
    if row:
        try:
            labels = json.loads(row[1] or "{}") if isinstance(row[1], str) else dict(row[1] or {})
        except (ValueError, TypeError):
            labels = {}
        labels.update({
            "hold": "挂起", "pending": "待审核", "approved": "已通过",
            "declined": "已拒绝", "paid": "已支付",
        })
        conn.execute(
            text("UPDATE api_field_label SET enum_map_json=:m WHERE id=:i"),
            {"m": json.dumps(labels, ensure_ascii=False), "i": row[0]},
        )
    return f"PartnerStack 字段映射登记新增 {added} 行；订单状态枚举已补充合作方状态"


def _migrate_v4144_2(conn) -> str:
    """V4.144.2：把 V4.143 自造的模板标识统一为文档名称 partnerstack。

    V4.143 尚未对外发布，但部分本地库可能已跑过 V4.143.1 并以
    `partnerstack_partner_rewards` 写入字段映射 / 连接记录；本迁移把这些
    历史行平滑改名，保证升级不丢数据、回滚后仍可按旧标识识别。
    """
    old, new = "partnerstack_partner_rewards", PARTNERSTACK_TEMPLATE_ID
    if old == new:
        return "模板标识已统一"
    insp = inspect(conn)
    tables = set(insp.get_table_names())
    column_map = {
        "api_field_map": "template_id",
        "api_connection": "template_code",
        "api_source_record": "template_id",
        "api_unified_fact": "template_id",
        "api_fact_item": "template_id",
        "api_fact_ext": "template_id",
    }
    changed = []
    for table, column in column_map.items():
        if table not in tables:
            continue
        if column not in {c["name"] for c in insp.get_columns(table)}:
            continue
        n = conn.execute(text("SELECT COUNT(*) FROM " + table + " WHERE " + column + "=:o"),
                         {"o": old}).scalar() or 0
        if not n:
            continue
        if table == "api_field_map":
            has_new = conn.execute(
                text("SELECT COUNT(*) FROM api_field_map WHERE template_id=:n"),
                {"n": new}).scalar() or 0
            if has_new:
                # 新旧并存时删除旧行，避免同一映射重复
                conn.execute(text("DELETE FROM api_field_map WHERE template_id=:o"), {"o": old})
            else:
                conn.execute(text("UPDATE api_field_map SET template_id=:n WHERE template_id=:o"),
                             {"n": new, "o": old})
        else:
            conn.execute(text("UPDATE " + table + " SET " + column + "=:n WHERE " + column + "=:o"),
                         {"n": new, "o": old})
        changed.append(f"{table}:{n}")
    return f"模板标识 {old} → {new} 统一（{', '.join(changed) or '无历史数据'}）"


def _migrate_v4145_1(conn) -> str:
    """V4.145.1：模仿创作视频骨架初始化。

    新表 imitate_analysis_script 由 models.py 的 create_all 建立（本迁移不写 CREATE TABLE）；
    这里仅在 system_state 记录模块启用标记与已登记的 VIDEO_KINDS，供版本核验与后续版本读取。
    """
    if "system_state" not in set(inspect(conn).get_table_names()):
        return "system_state 不存在，跳过模仿创作视频标记"
    conn.execute(text("""INSERT OR REPLACE INTO system_state(key, value, updated_at)
                         VALUES(:k, :v, CURRENT_TIMESTAMP)"""),
                 {"k": "imitate_video_enabled", "v": "1"})
    conn.execute(text("""INSERT OR REPLACE INTO system_state(key, value, updated_at)
                         VALUES(:k, :v, CURRENT_TIMESTAMP)"""),
                 {"k": "imitate_video_kinds", "v": "video,imitate_video"})
    return "模仿创作视频骨架标记已就绪：imitate_video_enabled / imitate_video_kinds"


def _migrate_v4148_1(conn) -> str:
    """V4.148.1：创作脚本与确认闸门启用标记（开关关闭即可回滚本版入口）。"""
    if "system_state" not in set(inspect(conn).get_table_names()):
        return "system_state 不存在，跳过创作脚本标记"
    conn.execute(text("""INSERT OR REPLACE INTO system_state(key, value, updated_at)
                         VALUES(:k, :v, CURRENT_TIMESTAMP)"""),
                 {"k": "imitate_creation_enabled", "v": "1"})
    return "模仿创作视频创作脚本标记已就绪：imitate_creation_enabled"


def _migrate_v4150_1(conn) -> str:
    """V4.150.1：登记 Rakuten Advertising Events 逐笔佣金流水字段映射。"""
    added = _seed_field_map(conn, RAKUTEN_TEMPLATE_ID, RAKUTEN_FIELD_MAP_SEED)
    row = conn.execute(
        text("""SELECT id, enum_map_json FROM api_field_label
                WHERE scope='fact' AND column_key='action_status'""")
    ).first()
    if row:
        try:
            labels = json.loads(row[1] or "{}") if isinstance(row[1], str) else dict(row[1] or {})
        except (ValueError, TypeError):
            labels = {}
        labels.update({"batch": "批量", "realtime": "实时"})
        conn.execute(
            text("UPDATE api_field_label SET enum_map_json=:m WHERE id=:i"),
            {"m": json.dumps(labels, ensure_ascii=False), "i": row[0]},
        )
    return f"Rakuten Advertising 字段映射登记新增 {added} 行；交易类型枚举已补充"


def _migrate_v4190_1(conn) -> str:
    """V4.190：impact.com 模板字段映射登记（历史版本，V4.192 已整份替换）。"""
    added = _seed_field_map(conn, IMPACT_TEMPLATE_ID, IMPACT_FIELD_MAP_SEED)
    return f"impact.com 旧字段映射登记 {added} 行（V4.192 已移除）"


def _migrate_v4192_1(conn) -> str:
    """V4.192：替换 Impact(Partner) 为唯一 impact_agency 模板。

    1) 删除 V4.190 按文档样例建的错误映射（真实列名不同，会漏幂等键）；
    2) 把历史连接 / 事实 / 原始层的 template_id=impact 改为 impact_agency，
       不让运营已建的连接在模板替换后失联；
    3) 按真实 MetaData + Records 登记新字段映射。
    """
    old, new = IMPACT_TEMPLATE_ID, IMPACT_AGENCY_TEMPLATE_ID
    insp = inspect(conn)
    tables = set(insp.get_table_names())
    if "api_field_map" in tables:
        conn.execute(text("DELETE FROM api_field_map WHERE template_id=:o"), {"o": old})
    changed = []
    column_map = {
        "api_connection": "template_code",
        "api_source_record": "template_id",
        "api_unified_fact": "template_id",
        "api_fact_item": "template_id",
        "api_fact_ext": "template_id",
    }
    for table, column in column_map.items():
        if table not in tables:
            continue
        if column not in {c["name"] for c in insp.get_columns(table)}:
            continue
        n = conn.execute(
            text(f"UPDATE {table} SET {column}=:n WHERE {column}=:o"),
            {"n": new, "o": old}).rowcount or 0
        if n:
            changed.append(f"{table}:{n}")
    added = _seed_field_map(conn, new, IMPACT_AGENCY_FIELD_MAP_SEED)
    return (f"Impact 模板 {old} → {new}（{', '.join(changed) or '无历史数据'}）；"
            f"新字段映射登记 {added} 行")


def _migrate_v4192_2(conn) -> str:
    """V4.192.2：按真实 MetaData 修正 Campaign 列名大小写（历史 seed 误写小写）。"""
    conn.execute(text("""DELETE FROM api_field_map
                         WHERE template_id=:t AND source_path='campaign'"""),
                 {"t": IMPACT_AGENCY_TEMPLATE_ID})
    added = _seed_field_map(conn, IMPACT_AGENCY_TEMPLATE_ID, IMPACT_AGENCY_FIELD_MAP_SEED)
    return f"Impact Campaign 列名修正完成，补登 {added} 行"


# ---------------------------------------------------------------------------
# V4.193：Impact 双报表（Advanced Action Listing + Action SKU Listing）
# 订单级归因字段 + 商品级产品名称/SKU/数量/金额/佣金，均来自真实 MetaData 列名。
# ---------------------------------------------------------------------------
IMPACT_DUAL_REPORT_FIELD_MAP_SEED = [
    # 订单级：幂等键 / 订单号 / 金额 / 状态 / 精确时间 / 归因证据
    ("action_id",          "source_record.external_id",    "direct",       "Action 唯一 ID / 幂等键"),
    ("action_id",          "fact.commission_id",           "direct",       "Action ID 作为佣金流水 ID"),
    ("OID",                "fact.order_id",                "direct",       "品牌订单号；为空时由引擎回退为 ActionId"),
    ("raw_oid",            "ext.raw_oid",                  "direct",       "上游 OID 原文（空值如实保留）"),
    ("Campaign",           "fact.advertiser_name",         "direct",       "广告主 / 项目名"),
    ("Campaign",           "fact.campaign_name",           "direct",       "活动 / 项目名"),
    ("action_date",        "fact.event_date",              "utc_date",     "转化完成日期（北京自然日）"),
    ("event_at_utc",       "fact.event_at_utc",            "utc_datetime", "转化完成精确时刻（naive UTC）"),
    ("Status",             "fact.action_status",           "direct",       "转化状态（Pending / New / Locked）"),
    ("action_tracker",     "fact.event_name",              "direct",       "事件类型（Online Sale 等）"),
    ("sale_amount",        "fact.sale_amount_usd",         "decimal",      "订单销售金额"),
    ("Payout",             "fact.commission_amount_usd",   "decimal",      "订单佣金金额"),
    ("__derived__is_void", "fact.is_void",                 "derived",      "按订单净额归零判定取消单"),
    ("Tax",                "ext.tax",                      "decimal",      "VAT / GST"),
    ("promo_code",         "ext.promo_code",               "direct",       "优惠码"),
    ("Subid1",             "ext.subid1",                   "direct",       "归因参数 1"),
    ("Subid2",             "ext.subid2",                   "direct",       "归因参数 2"),
    ("Subid3",             "ext.subid3",                   "direct",       "归因参数 3"),
    ("Sharedid",           "ext.sharedid",                 "direct",       "Shared ID 归因证据"),
    ("status_detail",      "ext.status_detail",            "direct",       "状态明细原文"),
    ("Referral_Date",      "ext.referral_date",            "direct",       "点击 / 归因日期"),
    ("Locking_Date",       "ext.locking_date",             "direct",       "佣金锁定日期"),
    ("original_currency",  "ext.original_currency",        "direct",       "订单级报表原币（缺失默认 USD）"),
    ("original_currency_sale_amount", "ext.original_currency_sale_amount", "decimal", "原币销售额"),
    # 商品级：产品子表（一条商品一行）
    ("items[].Sku",        "item.sku",                     "direct",       "商品 SKU"),
    ("items[].ItemName",   "item.item_name",               "direct",       "订单产品名称"),
    ("items[].Quantity",   "item.quantity",                "direct",       "购买数量"),
    ("items[].SaleAmount", "item.unit_price_usd",          "decimal",      "商品销售额"),
    ("items[].Earnings",   "item.commission_usd",          "decimal",      "商品佣金"),
    # 商品级扩展：报表明细摘要列与导出列
    ("items[].ActionId",         "ext.item_action_ids",    "direct",       "商品所属 ActionId"),
    ("items[].Category",         "ext.item_categories",    "direct",       "商品类目"),
    ("items[].OriginalSaleAmount", "ext.item_original_amounts", "decimal", "商品原始销售额"),
    ("items[].PayableStatus",    "ext.item_payable_status", "direct",      "商品付款状态"),
    ("items[].PromoCode",        "ext.item_promo_codes",   "direct",       "商品级优惠码"),
    ("product_names",      "ext.product_names",            "direct",       "产品名称摘要（明细/导出列）"),
    ("sku_summary",        "ext.sku_summary",              "direct",       "SKU 摘要（明细/导出列）"),
    ("item_count",         "ext.item_count",               "direct",       "商品行数"),
    ("item_sale_amount",   "ext.item_sale_amount",         "decimal",      "商品销售额合计"),
    ("item_commission",    "ext.item_commission",          "decimal",      "商品佣金合计"),
    ("order_completion_time", "ext.order_completion_time", "direct",       "订单完成时间原文"),
    ("promotion_evidence", "ext.promotion_evidence",       "direct",       "推广归因证据（广告主+SubId+SharedId）"),
]


def _migrate_v4193_1(conn) -> str:
    """V4.193.1：登记 Impact 双报表字段映射；不覆盖 V4.192 既有映射。"""
    added = _seed_field_map(conn, IMPACT_AGENCY_TEMPLATE_ID,
                            IMPACT_DUAL_REPORT_FIELD_MAP_SEED)
    return f"Impact 双报表字段映射登记新增 {added} 行（产品名称/SKU/归因证据）"


def _migrate_v4156_1(conn) -> str:
    """V4.156.1：报表新增「广告主（连接名）」「模板」两列。

    物理列由 ensure_schema 的 create_all + ALTER 自动补齐；本迁移负责：
      1) 幂等补两行展示名配置（老库已有 seed 不含新列，靠 _seed_field_labels 补）；
      2) 回填历史事实行的溯源元数据，避免老数据两列为空显示「—」。
    模板中文名用代码内 PRESET_TEMPLATES 的名称，不写死在 SQL 里。
    """
    labels_added = _seed_field_labels(conn)
    have = {c["name"] for c in inspect(conn).get_columns("api_unified_fact")}
    backfilled = 0
    if "connection_name" in have and "template_name" in have:
        # 连接名：按 connection_id 关联 api_connection.name
        conn.execute(text("""UPDATE api_unified_fact
            SET connection_name = (SELECT c.name FROM api_connection c
                                   WHERE c.id = api_unified_fact.connection_id)
            WHERE (connection_name IS NULL OR connection_name = '')
              AND connection_id IS NOT NULL"""))
        backfilled = conn.execute(text("SELECT changes()")).scalar() or 0
        # 模板名：按 template_id 映射模板中文名（从代码常量读，避免硬编码渠道名）
        try:
            import advertiser_api
            for tpl in advertiser_api.PRESET_TEMPLATES:
                conn.execute(text("""UPDATE api_unified_fact SET template_name = :n
                    WHERE template_id = :t AND (template_name IS NULL OR template_name = '')"""),
                    {"n": str(tpl.get("name") or tpl.get("code") or ""), "t": str(tpl.get("code") or "")})
        except Exception:
            pass
    return f"报表溯源列展示名新增 {labels_added} 行；历史事实行回填连接名 {backfilled} 行"


def _migrate_v4162_1(conn) -> str:
    """V4.162.1：精确业务时刻 event_at_utc（技术列）+ 订单视图 first_event_at_utc。

    1) 物理列由 ensure_schema 的 create_all + ALTER 补齐；本迁移幂等补 PartnerStack
       的 created_at → fact.event_at_utc 映射（其他渠道仍用 event_date 原口径）；
    2) 更新持久化视图定义为带 first_event_at_utc 的新 SQL，并重建视图；
    3) 从原始层 payload 回填历史事实行的 event_at_utc（按 source_record_id 关联），
       毫秒 epoch 用 epoch_ms_datetime 同一口径；原始层缺失的行留 NULL，由完整补拉恢复。
    """
    added = 0
    ps_code = "partnerstack"
    try:
        import advertiser_api
        ps_code = next((t.get("code") for t in advertiser_api.PRESET_TEMPLATES
                        if t.get("code") == "partnerstack"), ps_code)
        exists = conn.execute(text("""SELECT 1 FROM api_field_map
            WHERE template_id=:t AND source_path=:s AND target_field=:g AND version=1"""),
            {"t": ps_code, "s": "created_at", "g": "fact.event_at_utc"}).first()
        if not exists:
            conn.execute(text("""INSERT INTO api_field_map
                (template_id, source_path, target_field, transform, version, enabled, note)
                VALUES (:t, :s, :g, :x, 1, 1, :n)"""),
                {"t": ps_code, "s": "created_at", "g": "fact.event_at_utc",
                 "x": "epoch_ms_datetime",
                 "n": "Reward 创建时间（毫秒 epoch）→ UTC 精确时刻（报表月界过滤用）"})
            added += 1
    except Exception:
        pass
    conn.execute(text("""INSERT OR REPLACE INTO schema_view_def(name, sql, updated_at)
        VALUES (:n, :s, CURRENT_TIMESTAMP)"""),
        {"n": ORDER_VIEW_NAME, "s": ORDER_VIEW_SQL})
    _sync_order_view(conn)
    backfilled = 0
    try:
        rows = conn.execute(text("""SELECT f.id, s.payload_json
            FROM api_unified_fact f JOIN api_source_record s ON s.id = f.source_record_id
            WHERE f.event_at_utc IS NULL AND f.template_id = :t AND s.payload_json IS NOT NULL"""),
            {"t": ps_code}).all()
        import json as _json
        import advertiser_ingest
        for fid, payload in rows:
            try:
                data = _json.loads(payload) if isinstance(payload, str) else payload
                ms = data.get("created_at") if isinstance(data, dict) else None
                if ms is None:
                    continue
                dt = advertiser_ingest._convert(ms, "epoch_ms_datetime")
                if dt is not None:
                    conn.execute(text("UPDATE api_unified_fact SET event_at_utc=:d WHERE id=:i"),
                                 {"d": dt, "i": fid})
                    backfilled += 1
            except (ValueError, TypeError, OverflowError):
                continue
    except Exception:
        pass
    return f"event_at_utc 映射新增 {added} 行；订单视图已重建；历史事实行回填 {backfilled} 行"


def _current_order_view_sql(conn) -> str:
    """优先用库中持久化的视图定义（改名后已同步），否则用代码内默认定义。"""
    row = conn.execute(
        text("SELECT sql FROM schema_view_def WHERE name=:n"), {"n": ORDER_VIEW_NAME}
    ).first()
    return row[0] if row else ORDER_VIEW_SQL


def _sync_order_view(conn) -> None:
    """重建订单视图：列改名或口径调整后调用，保证视图与事实表列一致。"""
    conn.execute(text(f"DROP VIEW IF EXISTS {ORDER_VIEW_NAME}"))
    conn.execute(text(_current_order_view_sql(conn)))


def _seed_field_labels(conn) -> int:
    """幂等写入展示名配置。已存在的行不改（用户可在管理端覆盖），只补缺失行。"""
    added = 0
    for scope, rows in (("fact", FIELD_LABEL_SEED), ("order_final", ORDER_LABEL_SEED)):
        for column_key, label, unit, fmt, sort_no, visible, enum_map in rows:
            exists = conn.execute(
                text("SELECT 1 FROM api_field_label WHERE scope=:s AND column_key=:k"),
                {"s": scope, "k": column_key},
            ).first()
            if exists:
                continue
            conn.execute(
                text("""INSERT INTO api_field_label
                        (scope, column_key, label, unit, format, enum_map_json, sort_no, visible)
                        VALUES (:s, :k, :l, :u, :f, :e, :n, :v)"""),
                {"s": scope, "k": column_key, "l": label, "u": unit, "f": fmt,
                 "e": json.dumps(enum_map, ensure_ascii=False) if enum_map else None,
                 "n": sort_no, "v": 1 if visible else 0},
            )
            added += 1
    return added


# ---------------------------------------------------------------------------
# 保障三：版本化迁移。每个版本函数只做一次，执行记录落 schema_migrations。
# ---------------------------------------------------------------------------
def _migrate_v4127_1(conn) -> str:
    """V4.127.1：统一数据存储骨架（表由 create_all 建；这里建视图 + 种子配置）。"""
    conn.execute(
        text("INSERT OR IGNORE INTO schema_view_def(name, sql, updated_at) VALUES (:n, :s, CURRENT_TIMESTAMP)"),
        {"n": ORDER_VIEW_NAME, "s": ORDER_VIEW_SQL},
    )
    _sync_order_view(conn)
    labels = _seed_field_labels(conn)
    return f"订单视图 {ORDER_VIEW_NAME} 已就绪；展示名配置新增 {labels} 行"


def _migrate_v4128_1(conn) -> str:
    """V4.128.1：核对轻量 ADD COLUMN 已补齐测试详情字段，并留下版本记录。"""
    have = {c["name"] for c in inspect(conn).get_columns("api_connection")}
    need = {"last_test_url", "last_test_request_body", "last_test_response_text"}
    missing = need - have
    if missing:
        raise RuntimeError("api_connection 缺少测试详情字段：" + ", ".join(sorted(missing)))
    return "api_connection 测试详情字段（请求链接 / 请求体 / 响应原文）已就绪"


def _migrate_v4130_1(conn) -> str:
    """V4.130.1：把 CJ 请求字段 ↔ 统一字段映射登记落库，作为 P1-B 覆盖检查的配置源。"""
    added = 0
    for source, target, transform, note in CJ_FIELD_MAP_SEED:
        exists = conn.execute(
            text("""SELECT 1 FROM api_field_map
                    WHERE template_id=:t AND source_path=:s AND target_field=:g AND version=1"""),
            {"t": CJ_TEMPLATE_ID, "s": source, "g": target},
        ).first()
        if exists:
            continue
        conn.execute(
            text("""INSERT INTO api_field_map
                    (template_id, source_path, target_field, transform, version, enabled, note)
                    VALUES (:t, :s, :g, :r, 1, 1, :n)"""),
            {"t": CJ_TEMPLATE_ID, "s": source, "g": target, "r": transform, "n": note},
        )
        added += 1
    return f"CJ 字段映射登记新增 {added} 行（含 fact / item / ext / __skip__）"


def _migrate_v4133_1(conn) -> str:
    """V4.133.1：新增列表时间列 config_updated_at / last_sync_at 并回填历史值。

    列由 ensure_schema 的 ADD COLUMN 补齐；这里核对存在性并为历史连接回填：
    配置更新时间取 updated_at（旧库里它随配置变更刷新，且未被本版回写前是唯一可用值），
    API 同步时间取 last_test_at（旧库只有测试才算请求，拉取是 V4.132 才新增的）。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("api_connection")}
    need = {"config_updated_at", "last_sync_at"}
    missing = need - cols
    if missing:
        raise RuntimeError("api_connection 缺少列表时间列：" + ", ".join(sorted(missing)))
    conn.execute(text("""UPDATE api_connection
                         SET config_updated_at = COALESCE(updated_at, created_at)
                         WHERE config_updated_at IS NULL"""))
    conn.execute(text("""UPDATE api_connection
                         SET last_sync_at = last_test_at
                         WHERE last_sync_at IS NULL AND last_test_at IS NOT NULL"""))
    return "列表时间列已就绪：config_updated_at / last_sync_at（历史值已回填）"


def _migrate_v4134_1(conn) -> str:
    """V4.134.1：api_fetch_run 增加 run_mode（运行来源），历史记录一律视为手动。"""
    cols = {c["name"] for c in inspect(conn).get_columns("api_fetch_run")}
    if "run_mode" not in cols:
        raise RuntimeError("api_fetch_run 缺少 run_mode 列")
    conn.execute(text("""UPDATE api_fetch_run SET run_mode='manual'
                         WHERE run_mode IS NULL OR run_mode=''"""))
    return "运行记录来源标记已就绪：run_mode（历史记录回填为 manual）"


def _migrate_v4175_1(conn) -> str:
    """V4.175.1：generation_jobs.provider_submitted_at（供应商受理时刻）。

    V4.175/R17：旧任务没有可信的受理时间戳，绝不用 created_at 冒充渲染起点；
    保留 NULL，界面如实显示「历史任务无受理时刻」，只有新任务在提交受理时落库。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("generation_jobs")}
    if "provider_submitted_at" not in cols:
        raise RuntimeError("generation_jobs 缺少 provider_submitted_at 列")
    return "渲染等待起点列已就绪：provider_submitted_at（旧任务不回填创建时间）"


def _migrate_v4195_1(conn) -> str:
    """V4.195.1：币种元数据字段、展示标签与历史数据回填。

    用户确认「上游未提供币种默认 USD」，因此历史行也按同一口径补齐。
    V4.197 起佣金列已合并，本迁移对无 commission_currency_code 的新库保持幂等。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("api_unified_fact")}
    required = {"currency_code", "currency_source"}
    if not required.issubset(cols):
        raise RuntimeError("api_unified_fact 缺少 V4.195 币种字段，ensure_schema 未生效")
    has_commission_col = "commission_currency_code" in cols
    added = _seed_field_labels(conn)
    # 老库 seed 里的「USD」单位不能继续展示：金额真实币种按行读取。
    for scope, keys in (
        ("fact", ("sale_amount_usd", "commission_amount_usd", "unit_price_usd")),
        ("order_final", ("net_sale_usd", "net_commission_usd")),
    ):
        for key in keys:
            conn.execute(text("""UPDATE api_field_label SET unit=NULL, updated_at=CURRENT_TIMESTAMP
                                 WHERE scope=:s AND column_key=:k"""),
                         {"s": scope, "k": key})

    def _code(value) -> str:
        import advertiser_protocol
        code, _ = advertiser_protocol._currency_code(value, "USD")
        return code

    def _pick(data: dict, *keys: str) -> str:
        for key in keys:
            if data.get(key) not in (None, ""):
                return _code(data[key])
        return "USD"

    rows = conn.execute(text("""SELECT f.id, f.template_id, x.data_json
                                FROM api_unified_fact f
                                LEFT JOIN api_fact_ext x ON x.fact_id=f.id""")).all()
    filled = 0
    for row in rows:
        try:
            data = json.loads(row[2] or "{}") if isinstance(row[2], str) else (row[2] or {})
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        template = str(row[1] or "")
        if template == "awin_publisher_transactions":
            sale = _pick(data, "sale_currency")
            comm = _pick(data, "commission_currency")
        elif template == "partnerstack":
            sale = "USD"
            comm = _pick(data, "reward_currency", "transaction_currency")
        elif template == "rakuten_advertising":
            sale = comm = _pick(data, "currency")
        elif template == "impact_agency":
            sale = comm = _pick(data, "original_currency")
        else:
            sale = comm = "USD"
        source = "migration:ext" if sale != "USD" or comm != "USD" else "migration:default:USD"
        if has_commission_col:
            conn.execute(text("""UPDATE api_unified_fact
                                 SET currency_code=:s, commission_currency_code=:c,
                                     currency_source=:src, updated_at=CURRENT_TIMESTAMP
                                 WHERE id=:id"""),
                         {"s": sale, "c": comm, "src": source, "id": row[0]})
        else:
            conn.execute(text("""UPDATE api_unified_fact
                                 SET currency_code=:s, currency_source=:src,
                                     updated_at=CURRENT_TIMESTAMP
                                 WHERE id=:id"""),
                         {"s": sale, "src": source, "id": row[0]})
        filled += 1
    conn.execute(text("""UPDATE api_fact_item
                         SET currency_code=(SELECT f.currency_code FROM api_unified_fact f
                                            WHERE f.id=api_fact_item.fact_id)
                         WHERE currency_code IS NULL OR currency_code=''"""))
    return f"币种字段就绪；新增标签 {added} 行；回填事实 {filled} 行（缺失默认 USD）"


def _migrate_v4197_1(conn) -> str:
    """V4.197.1：合并币种字段，物理移除 commission_currency_code。

    用户确认同一事实行销售/佣金基本同币种，报表只保留单一「币种」列（ISO 简称）。
    极少数历史行若两者不同，先把原佣金币种写入 api_fact_ext.data_json 再删列，不丢审计信息。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("api_unified_fact")}
    if "currency_code" not in cols or "currency_source" not in cols:
        raise RuntimeError("api_unified_fact 缺少 V4.197 合并所需币种字段")

    import advertiser_protocol

    def _code(value) -> str:
        code, _ = advertiser_protocol._currency_code(value, "USD")
        return code

    archived = 0
    if "commission_currency_code" in cols:
        rows = conn.execute(text("""SELECT f.id, f.template_id, f.currency_code,
                                           f.commission_currency_code, x.data_json
                                    FROM api_unified_fact f
                                    LEFT JOIN api_fact_ext x ON x.fact_id=f.id""")).all()
        for row in rows:
            sale = _code(row[2]) if row[2] not in (None, "") else _code(row[3])
            comm = _code(row[3]) if row[3] not in (None, "") else sale
            if comm != sale:
                try:
                    data = json.loads(row[4] or "{}") if isinstance(row[4], str) else (row[4] or {})
                except Exception:
                    data = {}
                if not isinstance(data, dict):
                    data = {}
                data["commission_currency_code"] = comm
                payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
                ext_id = conn.execute(
                    text("SELECT id FROM api_fact_ext WHERE fact_id=:fid LIMIT 1"),
                    {"fid": row[0]}).scalar()
                if ext_id:
                    conn.execute(text("UPDATE api_fact_ext SET data_json=:data WHERE id=:id"),
                                 {"data": payload, "id": ext_id})
                else:
                    conn.execute(text("""INSERT INTO api_fact_ext(fact_id, template_id, data_json)
                                         VALUES(:fid, :tpl, :data)"""),
                                 {"fid": row[0], "tpl": row[1], "data": payload})
                archived += 1
            conn.execute(text("""UPDATE api_unified_fact
                                 SET currency_code=:s,
                                     currency_source=COALESCE(NULLIF(currency_source,''), 'migration:merge'),
                                     updated_at=CURRENT_TIMESTAMP
                                 WHERE id=:id"""),
                         {"s": sale, "id": row[0]})
        conn.execute(text("ALTER TABLE api_unified_fact DROP COLUMN commission_currency_code"))
    else:
        conn.execute(text("""UPDATE api_unified_fact SET currency_code='USD'
                             WHERE currency_code IS NULL OR currency_code=''"""))

    removed = conn.execute(text(
        "DELETE FROM api_field_label WHERE column_key='commission_currency_code'")).rowcount
    conn.execute(text("""UPDATE api_fact_item
                         SET currency_code=(SELECT f.currency_code FROM api_unified_fact f
                                            WHERE f.id=api_fact_item.fact_id)
                         WHERE currency_code IS NULL OR currency_code=''"""))
    return (f"币种合并完成；归档不同佣金币种 {archived} 行；"
            f"删除展示标签 {removed} 行；物理列已移除")


def _migrate_v4200_1(conn) -> str:
    """V4.200.1：广告主ID 与 广告主名称拆成两个独立列。

    - 列 advertiser_id 由 create_all / ensure_schema 的补列逻辑建立，本迁移不写 DDL；
    - 补一条可见展示名种子（advertiser_id → 广告主ID），幂等；
    - 各模板重新 seed 字段映射，写入 fact.advertiser_id 行（幂等，已存在不覆盖）；
    - 历史已落库行：从 api_fact_ext.data_json 反查原始 ID 回填 fact.advertiser_id
      （advertiser_id / company_key / company_id 键，按模板约定优先级）；
    - 不改动 advertiser_name：Rakuten 补查失败时名称列里的 MID 交由补全端点在
      有 token 时刷新为真实名称，迁移阶段不臆造、不误删。
    """
    labels = _seed_field_labels(conn)
    map_added = 0
    for tpl, seed in (
        (CJ_TEMPLATE_ID, CJ_FIELD_MAP_SEED),
        (AWIN_TEMPLATE_ID, AWIN_FIELD_MAP_SEED),
        (PARTNERSTACK_TEMPLATE_ID, PARTNERSTACK_FIELD_MAP_SEED),
        (RAKUTEN_TEMPLATE_ID, RAKUTEN_FIELD_MAP_SEED),
    ):
        map_added += _seed_field_map(conn, tpl, seed)

    # 表可能尚未有列（老库在 ensure_schema 补列之后才跑本迁移，这里再防御一次）。
    cols = {c["name"] for c in inspect(conn).get_columns("api_unified_fact")}
    backfilled = 0
    if "advertiser_id" in cols:
        rows = conn.execute(text("""SELECT f.id, f.template_id, x.data_json
                                    FROM api_unified_fact f
                                    LEFT JOIN api_fact_ext x ON x.fact_id=f.id
                                    WHERE f.advertiser_id IS NULL OR f.advertiser_id=''""")).all()
        for row in rows:
            raw = row[2]
            try:
                data = json.loads(raw or "{}") if isinstance(raw, str) else (raw or {})
            except Exception:
                data = {}
            if not isinstance(data, dict):
                data = {}
            # 优先级：显式 advertiser_id → company_key（PartnerStack）→ company_id
            value = (data.get("advertiser_id") or data.get("company_key")
                     or data.get("company_id") or "")
            value = str(value).strip() if value is not None else ""
            if value:
                conn.execute(text("""UPDATE api_unified_fact SET advertiser_id=:v,
                                     updated_at=CURRENT_TIMESTAMP WHERE id=:id"""),
                             {"v": value[:128], "id": row[0]})
                backfilled += 1
    return (f"广告主ID 独立列就绪；展示名 +{labels} 行，字段映射 +{map_added} 行；"
            f"历史回填 {backfilled} 行")


def _migrate_v4200_2(conn) -> str:
    """V4.200.2：清理「广告主名称 == 广告主ID」存量脏值与缓存污染。

    背景：V4.198 补查失败曾把 MID 写进 advertiser_name；V4.200 拆列时未清存量。
    本迁移做两件幂等清理（严格字符串相等，TRIM 后比较；纯展示数据，不臆造真名）：
      - api_unified_fact：名称非空且与 advertiser_id 相等的行，清空名称（报表显示 —）；
      - api_advertiser_name：name 与 mid 相等的污染缓存条目删除，交给补查重解。
    真名回填由补全端点在下次拉取 / 手动触发时完成，本迁移不请求上游、不用凭据。
    """
    cols = {c["name"] for c in inspect(conn).get_columns("api_unified_fact")}
    cleared = 0
    if "advertiser_id" in cols and "advertiser_name" in cols:
        cleared = conn.execute(text("""
            UPDATE api_unified_fact
               SET advertiser_name = NULL, updated_at = CURRENT_TIMESTAMP
             WHERE advertiser_name IS NOT NULL AND advertiser_name <> ''
               AND advertiser_id IS NOT NULL AND advertiser_id <> ''
               AND TRIM(advertiser_name) = TRIM(advertiser_id)
        """)).rowcount

    cache_cleared = 0
    try:
        cache_cols = {c["name"] for c in inspect(conn).get_columns("api_advertiser_name")}
        if {"name", "mid"}.issubset(cache_cols):
            cache_cleared = conn.execute(text("""
                DELETE FROM api_advertiser_name
                 WHERE name IS NOT NULL AND mid IS NOT NULL
                   AND TRIM(name) = TRIM(mid)
            """)).rowcount
    except Exception:
        cache_cleared = 0  # 老库可能无缓存表，跳过不影响主清理

    return (f"名称==ID 存量清理：事实表清空 {cleared} 行，"
            f"缓存污染删除 {cache_cleared} 行")


def _migrate_v4198_1(conn) -> str:
    """V4.198.1：Rakuten 广告主名称补查 + 产品名称/商品子表映射修正。

    - 删除旧映射：advertiser_id→fact.advertiser_name（改由补查层写 advertiser_name）；
      product_name→ext.product_name（键名与报表商品摘要列不匹配）。
      顶层 sku_number/quantity/sale_amount/commissions→item.* 映射保留作 coverage 登记，
      不删除，避免旧测试与已落库连接的覆盖度检查出现「未登记字段」告警。
    - 写入新 seed（_seed_field_map 幂等，已存在不覆盖）。
    - 新缓存表 api_advertiser_name 由 create_all 建立，本迁移不写 CREATE TABLE。
    - 历史已落库事实行不回填（补查需 token，在下次增量拉取时逐条刷新）；
      历史行仍显示 MID，属预期降级，不伪造名称。
    """
    stale = [
        ("advertiser_id", "fact.advertiser_name"),
        ("product_name", "ext.product_name"),
    ]
    removed = 0
    for source, target in stale:
        removed += conn.execute(
            text("""DELETE FROM api_field_map
                    WHERE template_id=:t AND source_path=:s AND target_field=:g"""),
            {"t": RAKUTEN_TEMPLATE_ID, "s": source, "g": target},
        ).rowcount
    added = _seed_field_map(conn, RAKUTEN_TEMPLATE_ID, RAKUTEN_FIELD_MAP_SEED)
    return (f"Rakuten 字段映射修正：删除失效映射 {removed} 行，"
            f"新增/确认映射 {added} 行；广告主名称补查缓存表已就绪")


MIGRATIONS = [
    ("V4.127.1", "advertiser_unified_schema", _migrate_v4127_1),
    ("V4.128.1", "advertiser_test_detail", _migrate_v4128_1),
    ("V4.130.1", "advertiser_field_map_seed", _migrate_v4130_1),
    ("V4.133.1", "advertiser_list_timestamps", _migrate_v4133_1),
    ("V4.134.1", "advertiser_fetch_run_mode", _migrate_v4134_1),
    ("V4.138.1", "advertiser_awin_field_map", _migrate_v4138_1),
    ("V4.143.1", "advertiser_partnerstack_field_map", _migrate_v4143_1),
    ("V4.144.2", "advertiser_partnerstack_template_id", _migrate_v4144_2),
    ("V4.145.1", "imitate_video_skeleton", _migrate_v4145_1),
    ("V4.148.1", "imitate_creation_script", _migrate_v4148_1),
    ("V4.150.1", "advertiser_rakuten_field_map", _migrate_v4150_1),
    ("V4.156.1", "advertiser_report_trace_columns", _migrate_v4156_1),
    ("V4.162.1", "advertiser_precise_event_time", _migrate_v4162_1),
    ("V4.175.1", "provider_submitted_at", _migrate_v4175_1),
    ("V4.190.1", "advertiser_impact_field_map", _migrate_v4190_1),
    ("V4.192.1", "advertiser_impact_agency_template", _migrate_v4192_1),
    ("V4.192.2", "advertiser_impact_campaign_case", _migrate_v4192_2),
    ("V4.193.1", "advertiser_impact_dual_report", _migrate_v4193_1),
    ("V4.195.1", "advertiser_currency_metadata", _migrate_v4195_1),
    ("V4.197.1", "advertiser_currency_merge", _migrate_v4197_1),
    ("V4.198.1", "advertiser_rakuten_enrich", _migrate_v4198_1),
    ("V4.200.1", "advertiser_id_name_split", _migrate_v4200_1),
    ("V4.200.2", "advertiser_name_equals_id_cleanup", _migrate_v4200_2),
]


def _run_versioned_migrations() -> list[str]:
    applied_log = []
    with engine.begin() as conn:
        applied = {r[0] for r in conn.execute(text("SELECT version FROM schema_migrations"))}
        for version, name, fn in MIGRATIONS:
            if version in applied:
                continue
            note = fn(conn) or ""
            conn.execute(
                text("INSERT INTO schema_migrations(version, name, applied_at, note) "
                     "VALUES (:v, :n, CURRENT_TIMESTAMP, :note)"),
                {"v": version, "n": name, "note": note},
            )
            applied_log.append(version)
    if applied_log:
        print("[migrate] schema versions applied:", ", ".join(applied_log))
    return applied_log


def ensure_schema() -> list[str]:
    """建表 + 补列 + 版本化迁移 + 视图同步（可重复执行）。"""
    Base.metadata.create_all(bind=engine)
    insp = inspect(engine)
    existing = set(insp.get_table_names())
    applied = []
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if table.name not in existing:
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl_type = col.type.compile(engine.dialect)
                conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {col.name} {ddl_type}"))
                applied.append(f"{table.name}.{col.name}")
    if applied:
        print("[migrate] added columns:", ", ".join(applied))
    _run_versioned_migrations()
    return applied


# ---------------------------------------------------------------------------
# rename_column：物理列改名 + 三处数据层同步 + 一处代码引用审计（保障三）。
# 语义变更才用；只改「叫法」优先改 api_field_label，不动物理列。
# ---------------------------------------------------------------------------
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CODE_DIRS = ("backend", "frontend/src")
_CODE_EXT = (".py", ".ts", ".tsx")
# 这些文件里的旧名是「迁移历史 / 测试断言」本身，不算待同步的业务引用
_IGNORE_FILES = ("migrations.py", "test_advertiser_schema_v4127.py", "models.py")


def audit_column_references(old: str) -> list[str]:
    """扫描写入代码 / 报表查询中仍使用旧列名的位置；返回 file:line:content。"""
    root = Path(__file__).resolve().parent.parent
    hits: list[str] = []
    for d in _CODE_DIRS:
        for path in (root / d).rglob("*"):
            if path.suffix not in _CODE_EXT or path.name in _IGNORE_FILES:
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            # 只认「列引用」形态：obj.column / ["column"] / 'column' / "column"，
            # 避免 english 文案里出现同名单词造成误报。
            pattern = re.compile(
                rf"\.{re.escape(old)}\b|[\"']{re.escape(old)}[\"']|\[\s*[\"']{re.escape(old)}[\"']\s*\]"
            )
            for i, line in enumerate(lines, 1):
                if pattern.search(line):
                    hits.append(f"{path.relative_to(root)}:{i}:{line.strip()[:160]}")
    return hits


def rename_column(old: str, new: str, table: str = "api_unified_fact", force: bool = False) -> dict:
    """一次同步四处：① 物理列 ② 映射表 ③ 视图 ④ 代码引用审计。

    默认 strategy：发现代码层仍有旧名引用就抛错（不再写库前先由人工改代码）；
    确认引用已全部处理或本就是历史文本时传 force=True 完成迁移。
    调用前必须已完成数据库备份（scripts/rollback.py backup-db）。
    """
    if not _IDENT.match(old) or not _IDENT.match(new) or not _IDENT.match(table):
        raise ValueError("列名/表名不合法，只允许字母、数字、下划线且不能以数字开头")
    refs = audit_column_references(old)
    if refs and not force:
        raise RuntimeError("以下代码仍引用旧列名，请先同步后再迁移（或确认后 force=True）：\n" + "\n".join(refs[:20]))

    with engine.begin() as conn:
        cols = {c["name"] for c in inspect(engine).get_columns(table)}
        if old not in cols:
            raise RuntimeError(f"{table} 中不存在列 {old}")
        if new in cols:
            raise RuntimeError(f"{table} 中已存在列 {new}，拒绝覆盖")
        conn.execute(text(f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}"))
        conn.execute(
            text("UPDATE api_field_map SET target_field = :new, updated_at = CURRENT_TIMESTAMP "
                 "WHERE target_field = :old"),
            {"old": f"fact.{old}", "new": f"fact.{new}"},
        )
        conn.execute(
            text("UPDATE api_field_label SET column_key = :new, updated_at = CURRENT_TIMESTAMP "
                 "WHERE scope = 'fact' AND column_key = :old"),
            {"old": old, "new": new},
        )
        # 视图定义同步：把持久化的 SQL 中旧列名整体替换为新列名（词边界精确匹配）
        view_sql = _current_order_view_sql(conn)
        new_sql = re.sub(rf"\b{re.escape(old)}\b", new, view_sql)
        conn.execute(
            text("INSERT INTO schema_view_def(name, sql, updated_at) VALUES (:n, :s, CURRENT_TIMESTAMP) "
                 "ON CONFLICT(name) DO UPDATE SET sql=excluded.sql, updated_at=CURRENT_TIMESTAMP"),
            {"n": ORDER_VIEW_NAME, "s": new_sql},
        )
        _sync_order_view(conn)
        conn.execute(
            text("INSERT INTO schema_migrations(version, name, applied_at, note) "
                 "VALUES (:v, :n, CURRENT_TIMESTAMP, :note)"),
            {"v": f"rename-{old}-to-{new}"[:32], "n": "rename_column",
             "note": f"{table}.{old} → {new}；映射/标签/视图已同步；代码引用 {len(refs)} 处"},
        )
    return {"table": table, "old": old, "new": new, "code_refs": refs}


def verify_schema() -> dict:
    """一致性校验：视图、事实表 20 字段、展示名种子是否齐全。"""
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    with SessionLocal() as db:
        fact_cols = {c["name"] for c in insp.get_columns("api_unified_fact")}
        labels = db.execute(text("SELECT column_key FROM api_field_label WHERE scope='fact'")).scalars().all()
        versions = db.execute(text("SELECT version FROM schema_migrations")).scalars().all()
        map_count = db.execute(
            text("SELECT COUNT(*) FROM api_field_map WHERE template_id=:t AND enabled=1"),
            {"t": CJ_TEMPLATE_ID},
        ).scalar()
    return {
        "tables_ok": all(t in tables for t in (
            "api_source_record", "api_unified_fact", "api_fact_item", "api_fact_ext",
            "api_field_map", "api_field_label", "schema_migrations", "schema_view_def",
            "api_fetch_task", "api_fetch_run")),
        "view_ok": ORDER_VIEW_NAME in set(insp.get_view_names()) or ORDER_VIEW_NAME in tables,
        "business_fields": len([
            c for c in fact_cols
            if c not in {
                "id", "source_record_id", "external_id", "template_id", "connection_id",
                "run_id", "original", "original_action_id", "created_at", "updated_at",
                "connection_name", "template_name", "event_at_utc",
                # V4.195 / V4.197：币种溯源元数据，不计入 20 业务字段
                "currency_code", "currency_source",
                # V4.200：广告主ID 与名称拆列，ID 归溯源元数据，不计入 20 业务字段
                "advertiser_id",
            }
        ]),
        "label_count": len(set(labels)),
        "map_count": int(map_count or 0),
        "versions": list(versions),
    }
