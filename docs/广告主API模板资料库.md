# 广告主 API 模板资料库

> 维护对象：广告管理系统 / 广告主数据 → 广告主 API → 广告主报表  
> 建立日期：2026-12-10  
> 资料库状态：持续更新；每个渠道一条独立条目，条目状态分为「仅文档调研 / 已真实验证 / 已上线」。  
> 硬性要求：本文件只记录官方文档与真实只读验证结果，不记录任何 API Token、SID、密钥或账号密码。

---

## 一、统一调研与输出规范（今后所有新模板强制）

### 1.1 为什么要有统一方案

现有系统已经把渠道差异收敛到三层：`advertiser_api.py` 模板声明、`advertiser_protocol.py` 通用协议能力、`migrations.py` 字段映射。新增渠道的目标仍然是：**文档取证 + 模板配置 + 字段映射 + 真实凭据验收**，不改业务代码、不改报表前端。

但过去调研输出散落在各渠道单独文档里，字段口径、币种口径、分页口径不统一。今后所有用户新提交的广告主 API 模板，统一按本文件的「调研卡片」输出，并直接归档到本资料库。

### 1.2 调研卡片固定 12 节

每个新渠道必须完整填写以下 12 节；没有结论的写「待真实验证」或「官方文档未声明」，禁止臆测。

| 节 | 名称 | 必填内容 |
|---:|---|---|
| 1 | 基础信息 | 渠道名、模板 code、合作身份（Advertiser / Publisher / Affiliate / Network）、官方文档 URL、OpenAPI/Swagger 版本、调研日期 |
| 2 | 鉴权与凭据 | 认证方式、凭据字段名、获取路径、有效期、刷新方式、是否支持长期自动调度、脱敏要求 |
| 3 | 接口清单 | 主数据接口、辅助接口、明确不可当佣金流水的接口；逐个说明用途 |
| 4 | 主接口详解 | HTTP 方法、完整 URL、查询参数、日期参数与格式、分页方式、响应结构、完成标志 |
| 5 | 字段字典 | 上游字段 → 统一事实表 / 商品子表 / 扩展层映射；类型、是否必填、示例值 |
| 6 | 订单粒度与幂等 | 一条事实行代表什么；幂等键；订单合并键；商品子表拆分规则 |
| 7 | 币种与金额 | 原币字段、销售/佣金是否同币种、缺失/非法币种处理、是否换算、跨币种汇总风险 |
| 8 | 状态与冲正 | 状态枚举、审核/批准/支付状态、取消/退款/冲正的表达方式、是否重复视角 |
| 9 | 分页 / 窗口 / 限流 | 每页上限、游标或 offset、日期窗口硬限制、回填边界、限流声明 |
| 10 | 真实凭据验证计划 | 验证步骤、最小窗口、需记录的字段、401/403/200 空数组处理、禁止写入凭据 |
| 11 | 接入改造清单 | 模板 code、required_fields、protocol 声明、字段映射迁移、专项测试、前端影响 |
| 12 | 风险与待确认问题 | 用 `Q-渠道-编号` 标记；未确认项不得进入开发冻结 |

### 1.3 输出与归档规则

1. 产出位置：本文件追加一条「渠道调研卡片」，不再新建散落的渠道文档。
2. 状态流转：`仅文档调研` → `已真实验证` → `已上线`，每步都要写验证证据摘要。
3. 文档与真实返回冲突时，以真实返回为准，但必须同时记录文档原文差异。
4. 第三方博客、MCP 说明、非官方文档只能作为线索，必须标注「非官方，未采信」。
5. 未拿到真实凭据或关键字段（幂等键、金额、币种、时间）无法确认时，不得进入模板开发。
6. 凭据只在当前会话用于接口验证，不写入代码、测试、仓库、日志、自动化任务或长期记忆。
7. 落库与报表口径继续遵守现有红线：`processed=inserted+updated+unchanged`、`fetched=processed+skipped`；报表只读统一事实表与订单最终视图。

### 1.4 与现有 9 步标准工作流的关系

`docs/Rakuten_Advertising_API接入说明与广告主API标准工作流.md` 的第 3–9 步（模板配置、协议层能力、字段映射、测试拉取、报表验收、测试发版、真实数据验收）继续有效。本资料库补齐的是第 1–2 步「官方文档取证」和「真实凭据验证」的标准化输出格式。

---

## 二、资料库索引

| 渠道 | 模板 code | 文档状态 | 真实凭据验证 | 已上线版本 | 关键结论 | 更新时间 |
|---|---|---|---|---|---|---|
| Goaffpro | `goaffpro_affiliate_orders`（已冻结，待真实验证） | 仅文档调研，基于官方 `swagger.json`；合作身份已确认推广者 | 未验证 | — | 推广者路径以 `GET /user/feed/orders` 为主数据候选，`GET /user/sites` 补广告主；官方未给订单字段字典与逐笔币种，需真实采样 | 2026-12-10 |
| Rakuten Advertising | `rakuten_advertising` | 已归档 | 已真实验证 | V4.153 | 主数据为 `/events/1.0/transactions`，仅取 `is_event=N`，窗口 ≤30 天 | 2026-11-26 |
| CJ Affiliate | `cj` | 已归档 | 已真实验证 | 多版本迭代 | 主数据为 `publisherCommissions` GraphQL 对象 | 2026-11-24 |
| Awin | `awin` | 已归档 | 已真实验证 | V4.138 起 | 主数据为 Publisher API 逐笔交易 | 2026-11-24 |
| PartnerStack | `partnerstack` | 已归档 | 已真实验证 | V4.144 起 | 无 CID；按 transaction / reward 拉取 | 2026-11-24 |
| Impact | `impact_agency` | 已归档 | 已真实验证 | V4.195 | 仅 Partner API Reference，双报表按 ActionId 关联 | 2026-12-10 |

---

## 三、Goaffpro 调研卡片

### 3.1 基础信息

| 项 | 内容 |
|---|---|
| 渠道名 | Goaffpro |
| 官方文档入口 | <https://api.goaffpro.com/docs/admin/> |
| OpenAPI 定义 | <https://api.goaffpro.com/docs/swagger.json>（OpenAPI 3.0.0，title `GOAFFPRO API`，version 1.0.0） |
| API Base URL | `https://api.goaffpro.com/v1/` |
| 文档规模 | 92 条 path，18 个 tag：affiliate、orders、rewards、payments、user、commissions、multi-level、connections、creatives、assets、files、groups、traffic、config、sdk、public、webhooks、transactions |
| 合作身份 | **已确认：推广者 / Affiliate**。本条目只按 User API 路径冻结接入；Admin API 仅作为字段参考，不作为当前模板路径 |
| 模板 code | `goaffpro_affiliate_orders`（已冻结，待真实验证） |
| 调研日期 | 2026-12-10 |
| 资料状态 | 仅文档调研，未做真实凭据验证；未拿到推广者只读凭据前不得进入模板开发 |

> 非官方文档线索：网络上有第三方资料提到 `/v1/admin/sales`、`/v1/admin/payouts` 等路径，但官方 `swagger.json` 未列出这些接口。**本次不采信、不纳入模板。**

### 3.2 鉴权与凭据

官方 `components.securitySchemes` 明确定义四种鉴权：

| 名称 | 类型 | Header / 位置 | 官方说明摘要 | 适用场景 |
|---|---|---|---|---|
| `admin` | apiKey | `x-goaffpro-access-token` | Access token for the store，来自店铺 Settings → Advanced → API Keys | 店铺管理员拉取全部推广订单 |
| `user` | HTTP Bearer (JWT) | `Authorization: Bearer <access_token>` | Affiliate access token，用 `/user/login` 获取 | 推广者拉取自己的订单 |
| `userAdmin` | apiKey | `x-goaffpro-access-token` | Affiliate dashboard Settings → Access token 生成 | 推广者路径，可与 Bearer 二选一 |
| `sdk` | apiKey | `x-goaffpro-public-token` | Public token，SDK 接口使用，CORS 开放 | 店铺前台 SDK 场景，不建议用于后端报表 |

要点：

- 本次合作身份已确认是推广者，正式路径优先用推广者后台生成的 `userAdmin` access token：`x-goaffpro-access-token`。它可直接调用 `/user/feed/orders`、`/user/sites` 等接口。
- `POST /user/login` + `email/password` 可换 JWT，但**不推荐长期保存账号密码**；如需验证，只允许在当前会话临时使用，验证结束即丢弃。
- 官方 Swagger **未声明 token 有效期、刷新接口、限流或 429 行为**。真实接入前必须验证；不得臆造 refresh token 机制。
- Admin token 需要店铺管理员权限，当前推广者路径不应依赖；`/admin/transactions`、`/admin/store/config` 等接口只作字段参考，不进入默认模板链路。
- 所有 token 只在内存解密使用，测试链路 Header 固定脱敏为 `***`。

### 3.3 接口清单（按广告主数据模块用途分类）

#### A. 主数据候选接口（推广者正式路径）

| 接口 | 方法 | 合作身份 | 用途 | 是否建议作为主数据 |
|---|---|---|---|---|
| `/user/feed/orders` | GET | Affiliate | 拉取当前推广者订单 feed，支持 `site_ids`、`since_id`/`max_id`、`created_at_min`/`created_at_max`、`limit`/`offset` | **是，当前唯一主数据候选**；需真实验证 `orders` 实际类型、字段字典与币种来源 |
| `/admin/orders` | GET | Admin | 官方字段较完整，但需店铺管理员 token | 否；当前身份不是 Admin，只作字段参考，不进入模板默认链路 |

#### B. 辅助接口（用于补全字段，不作为佣金流水）

| 接口 | 方法 | 用途 | 备注 |
|---|---|---|---|
| `/user/sites` | GET | 推广者加入的店铺列表，返回 `id` / `name` / `logo` | 推广者路径补 `advertiser_name`（店铺名）与 `ext.site_id` |
| `/user/stats/aggregate` | GET | 汇总数据，含 `total_sales` / `currency` / `sale_commission_earned` / `revenue_generated` / `commission_paid` | 只对账，不做订单明细；币种为汇总口径，不可当逐笔币种 |
| `/user/commissions` | GET | 佣金结构 standard / special / royalties / mlm | 规则，不是流水 |
| `/admin/transactions` | GET | 交易流水，含 `currency`、`amount`、`entity_type`、`entity_id`、`is_paid`、`metadata`、`created_at` | 仅在另有 Admin token 时可作币种/支付状态参考；当前推广者模板不默认调用 |
| `/admin/affiliates` | GET | 推广者列表 | 仅 Admin 路径参考；推广者路径无需补自身 ID |
| `/admin/store/config` | GET | 店铺配置，示例含 `default_currency: USD` | 仅 Admin 路径币种兜底参考，不能替代逐笔真实币种 |
| `/admin/rewards` | GET | 奖励记录 | 不是订单佣金，当前路径不接 |
| `/admin/orders/system` | GET/POST | 获取店铺系统订单 ID 并排队处理 | 仅 Admin 路径补录/回填参考 |
| `/admin/traffic` | GET | 点击/访问流水 | Admin 路径归因参考，不涉及金额 |

#### C. 明确不可当佣金流水的接口

- `/admin/orders`：官方字段完整，但当前推广者身份无 Admin token，不作为当前模板接口。
- `/admin/commissions`、`/admin/affiliates/{id}/commissions`：佣金规则/特殊费率，不是已产生订单佣金。
- `/admin/payments`、`/admin/payments/transactions/unpaid`：付款/应付款，不是订单级转化。
- `/user/stats/aggregate`：聚合统计，不是逐笔订单。
- `/public/sites`、`/public/products`：商品/店铺目录，不是转化数据。
- `/sdk/track/visit`、`/sdk/track/conversion`、`/sdk/track/lead`：埋点上报写入接口，本系统只读不调用。

### 3.4 主接口详解

#### 3.4.1 推广者正式路径：`GET /user/feed/orders`

完整请求：`GET https://api.goaffpro.com/v1/user/feed/orders`  
推荐鉴权：`x-goaffpro-access-token: <affiliate dashboard access token>`；也支持 `Authorization: Bearer <access_token>`。  
官方安全声明：`security: [{"user": []}, {"userAdmin": []}]`。

查询参数（官方明确列出）：

| 参数 | 官方含义 |
|---|---|
| `site_ids` | 逗号分隔的店铺 ID，限定推广者参与的店铺 |
| `since_id` | 返回指定订单 ID 之后的订单 |
| `max_id` | 返回指定订单 ID 之前的订单 |
| `created_at_min` | 创建时间 ≥ 此值；官方未给日期格式 |
| `created_at_max` | 创建时间 ≤ 此值；官方未给日期格式 |
| `fields` | 逗号分隔返回字段；官方未列字段清单 |
| `limit` | 限制返回条数；官方未写上限 |
| `offset` | 分页偏移 |

响应 Schema 官方声明为：

```json
{
  "orders": {},
  "limit": 0,
  "offset": 0,
  "count": 0
}
```

关键限制：

- 官方把 `orders` 声明为 `object`，不是 array。**必须用真实凭据确认实际返回是数组、对象包装还是以 ID 为 key 的 map**，未确认前不得写解析代码。
- 官方没有给 `orders` 内订单对象的字段字典。金额、币种、订单号、状态、商品、时间全部需要真实采样后冻结。
- `count` / `limit` / `offset` 可辅助分页；`since_id` / `max_id` 是否可与 `offset` 稳定组合使用，需连续翻页验证。
- 完成条件暂定：按 `count` 过滤 + `limit`/`offset` 翻页，或按 `since_id`/`max_id` 游标；最终以真实返回为准。

如需用登录方式临时验证：

```http
POST https://api.goaffpro.com/v1/user/login
Content-Type: application/x-www-form-urlencoded

email=<affiliate email>&password=<password>
```

响应：`{"access_token": "..."}`。该 token 仅用于当前会话验证 `/user/` 接口；**不保存邮箱密码、不把账号密码写入模板凭据字段**。

#### 3.4.2 Admin 路径参考（当前不接入）

完整请求：`GET https://api.goaffpro.com/v1/admin/orders`  
鉴权：`x-goaffpro-access-token: <admin token>`，当前推广者身份不应依赖。官方字段仅作映射参考：

`id`、`total`、`subtotal`、`affiliate_id`、`commission`、`status`、`data`、`created`。其中 `data` 是 RAW ORDER DATA，商品/SKU/数量/币种可能藏在原始对象里。  
Admin 路径时间参数格式为 `Sun Jul 26 2019 12:10:07 GMT+0530`，但 `/user/feed/orders` 未声明日期格式，**不能把该格式直接套到推广者接口**。

#### 3.4.3 币种补全现状（推广者路径）

- `/user/feed/orders` 官方响应未声明 `currency`；必须在真实采样中确认订单对象是否实际返回币种字段。
- `/user/stats/aggregate` 的 `currency` 是店铺/汇总口径，只能对账，不能当逐笔订单币种。
- `/admin/transactions` 有明确逐笔 `currency`，但属于 Admin 权限接口；当前推广者路径不默认调用。
- 因此，Goaffpro 推广者模板的真实币种来源暂时是 `Q-GAFF-03`，未采样前不得冻结。若订单接口确实无币种，按系统 V4.195 口径回退 `USD` 并在 `currency_source` 标明来源。

### 3.5 字段字典与统一映射（建议稿，待真实验证冻结）

> 重要：官方未给 `/user/feed/orders` 订单对象的字段字典。下表是**目标映射与候选字段**，不表示上游字段已存在。真实采样后逐项确认，未出现的字段写 `unavailable`，不得臆造。

| 上游字段 / 候选 | 来源接口 | 统一目标 | 转换 | 说明 / 风险 |
|---|---|---|---|---|
| `id` / `order_id` / `order.id` 等候选 | `/user/feed/orders` | `fact.commission_id` + `source_record.external_id` | 待采样后 direct | 幂等键候选；需确认一笔订单是否一条事实行 |
| `number` / `order_number` 等候选 | `/user/feed/orders` | `fact.order_id` | 待采样后 direct | 若真实返回只有订单 ID，则用订单 ID 作 `order_id` |
| `site_id` / `site.id` 等候选 | `/user/feed/orders` 或 `/user/sites` | `ext.site_id` / `fact.advertiser_id` | direct / lookup | 推广者路径按店铺区分广告主 |
| `name` | `/user/sites` | `fact.advertiser_name` | lookup | 用推广者加入的店铺名作广告主名 |
| `created` / `created_at` / `date` 等候选 | `/user/feed/orders` | `fact.event_date` / `fact.posting_date` | 待采样后解析 | 官方未给 User API 日期格式，不得套用 Admin 的 `GMT+0530` 示例 |
| `status` / `state` 等候选 | `/user/feed/orders` | `fact.action_status` / `fact.validation_status` | enum_map | 枚举与冲正语义待真实采样确认 |
| `subtotal` / `total` 等候选 | `/user/feed/orders` | `fact.sale_amount_usd` | decimal | 若两者都存在，倾向用佣金计算基础金额；最终与后台账单核对 |
| `commission` / `commission_amount` 等候选 | `/user/feed/orders` | `fact.commission_amount_usd` | decimal | 推广者佣金；需确认是否为负值冲正 |
| `currency` 候选项 | `/user/feed/orders` | `fact.currency_code` | direct | 官方未声明，需真实采样；若不存在则按系统口径回退并标来源 |
| `data` / `metadata` / `line_items` 等候选 | `/user/feed/orders` | `ext.raw_order_data` / `api_fact_item.*` | json / 拆行 | 商品名、SKU、数量、单价、币种可能在原始对象内，需真实样例后登记 |
| `campaign_name` / `ad_id` / `click_date` / `country` / `coupon` | 官方文档未给出 | `fact.*` | unavailable | 不得臆造；只有真实返回或明确映射证据才能填 |
| `/admin/orders` 的 `id`/`total`/`subtotal`/`affiliate_id`/`commission`/`status`/`data`/`created` | 仅 Admin 参考 | 参考字段 | 不接入 | 用于理解字段语义，不作为当前推广者模板来源 |
| `/admin/transactions.currency` | 仅 Admin 参考 | 参考字段 | 不接入 | 当前身份无 Admin token，不能作为默认币种补全链路 |
| `/user/stats/aggregate` 的 `total_sales`/`currency`/`sale_commission_earned`/`revenue_generated`/`commission_paid` | `/user/stats/aggregate` | 对账字段 | 不写事实 | 只允许汇总校验，不写逐笔订单事实 |

### 3.6 订单粒度与幂等

- 当前推广者路径以 `/user/feed/orders` 真实返回为准：一条转化订单暂按一条事实行处理，幂等键候选为订单 ID。
- 若真实返回中同一订单有多条佣金记录、多商品或调整记录，必须改用「订单 + 佣金流水 ID / 行 ID」做幂等键，不能只按订单号。
- 商品子表：`api_fact_item` 需要真实商品结构（可能在 `data` / `metadata` / `line_items` 中）才能拆行；未采样前不得凭空生成商品行。
- Admin 路径的幂等口径仅作参考，不与推广者路径混用。

### 3.7 币种与金额

- `/user/feed/orders` 官方响应未声明逐笔币种；必须在真实采样中确认订单对象是否返回 `currency` 或等价字段。
- `/user/stats/aggregate` 的 `currency` 是汇总口径，可用于对账，不可替代逐笔订单币种。
- `/admin/transactions` 有明确逐笔 `currency`，但属于 Admin 权限接口；当前推广者路径不默认调用。
- 按系统 V4.195 口径：原币标识不换算；缺失或非法币种默认 `USD`，并在 `currency_source` 标明来源；报表按行显示真实符号。
- 销售金额候选字段需在采样后冻结。若同时存在 `subtotal` 与 `total`，倾向用佣金计算基础金额；最终以后台 3–5 笔订单人工核对为准。

### 3.8 状态与冲正

- User API 官方未给 `/user/feed/orders` 的状态枚举；Admin 路径 `new` / `approved` / `rejected` 只能作参考，不能直接照搬到推广者模板。
- 必须真实采样确认状态字段、审核状态、付款状态与负金额/冲正记录的表达方式。
- 不能把 `rejected` 直接等同取消；不能把汇总付款状态当订单级 `is_void`。
- 没有发现类似 CJ `REVERSED` 或 Rakuten `commissions < 0` 的明确冲正表达；未确认前不得自行推断。

### 3.9 分页 / 窗口 / 限流

| 项 | 官方声明 |
|---|---|
| `/user/feed/orders` 分页 | `since_id` / `max_id`、`limit` / `offset`，响应含 `count` |
| `/user/feed/orders` 日期过滤 | `created_at_min` / `created_at_max`，官方未给日期格式 |
| `/user/sites` 分页 | `limit` / `offset`，另有 `status` 过滤（approved / pending / blocked） |
| `/user/stats/aggregate` 时间过滤 | `start_time` / `end_time`，官方未给日期格式 |
| Admin 参考时间格式 | `/admin/orders`：`Sun Jul 26 2019 12:10:07 GMT+0530`；不得套用到 User API |
| 日期窗口硬限制 | 官方未声明 |
| 限流 / 429 | 官方未声明 |
| 回填边界 | 待真实验证；建议先用 7 天窗口试跑，再按返回和后台核对扩展 |

### 3.10 真实凭据验证计划

身份已确认，以下为推广者路径执行清单；不写入任何凭据值：

1. 在推广者后台生成只读 access token，优先用于 `x-goaffpro-access-token`；不保存邮箱密码。
2. 调 `GET /user/sites`，确认可访问店铺、`id`/`name`/`logo` 字段及 `approved` 状态过滤。
3. 用最近 2–7 天窗口调用 `GET /user/feed/orders`，记录 HTTP 状态、`count`、`limit`、`offset`、字段名与样例值。
4. 确认 `/user/feed/orders` 的 `orders` 实际类型是 array、object 还是以 ID 为 key 的 map。
5. 确认订单 ID、订单号、事件时间、状态、销售金额、佣金金额、币种、原始商品对象的真实字段名。
6. 检查 `fields` 参数是否可显式请求币种或商品字段；若官方字段清单不可用，以真实返回为准。
7. `/user/stats/aggregate` 仅用于按店铺/时间窗对账，不写逐笔事实，也不拿汇总币种覆盖订单行。
8. 用 `since_id`/`max_id` 与 `limit`/`offset` 各连续翻两页，确认游标、偏移与完成判断。
9. 检查负金额、状态变化、是否有冲正记录；401/403 如实记为凭据无效，不用 Mock 冒充；200 空数组先核对账号、店铺和窗口。
10. 验证结束后不在任何文件、日志、自动化或记忆中保留凭据。

### 3.11 接入改造清单（待真实验证后执行）

- 模板 code：`goaffpro_affiliate_orders`（已冻结）。
- `required_fields`：只收推广者 dashboard access token，字段语义为 `x-goaffpro-access-token`；不把 email/password 作为长期凭据字段。
- `protocol` 需新增/复用：
  - apiKey header 已支持，可复用；
  - 需要支持响应根节点 `orders` 的类型归一化（array / object / map）；
  - `since_id` / `max_id` 游标与 `limit` / `offset` 分页需真实采样后确认；
  - User API 日期格式需真实采样后再写解析，不套用 Admin `GMT+0530`；
  - 多接口链路按 `/user/sites` + `/user/feed/orders`（+ 可选 `/user/stats/aggregate` 对账）展示，类似 Impact 的 trace 链路；
  - Admin `transactions` / `store` / `affiliates` 不进入默认链路。
- 字段映射迁移：新增 `GOAFFPRO_AFFILIATE_TEMPLATE_ID` 与 `GOAFFPRO_AFFILIATE_FIELD_MAP_SEED`，所有真实字段登记，未用字段写 `__skip__`。
- 前端：只改测试抽屉模板文案与凭据字段声明；报表表头继续读 `api_field_label`，禁止硬编码渠道字段。
- 测试：模板契约、orders 根节点解析、币种回退、状态映射、分页完成判断、多接口 trace 脱敏、落库与报表可见性。

### 3.12 风险与待确认问题

| 编号 | 问题 | 状态 | 影响 | 建议确认方式 |
|---|---|---|---|---|
| Q-GAFF-01 | 我们是 Goaffpro 店铺管理员还是推广者？ | 已确认：推广者 / Affiliate | 已决定用 User API，模板 code 冻结为 `goaffpro_affiliate_orders` | 用户已确认 |
| Q-GAFF-02 | `/user/feed/orders` 的 `orders` 实际类型 | 待验证 | 决定解析代码 | 真实凭据采样 |
| Q-GAFF-03 | 订单对象的字段字典与商品原始结构 | 待验证 | 决定幂等键、订单号、时间、金额、商品子表映射 | 真实凭据采样 1–3 条 |
| Q-GAFF-04 | 逐笔币种从哪里取 | 待验证 | 决定 `currency_code` 与 `currency_source` 映射 | 优先查订单返回；聚合仅对账 |
| Q-GAFF-05 | 销售金额取哪个字段 | 待验证 | 决定 KPI 与佣金率口径 | 与后台 3–5 笔订单人工核对 |
| Q-GAFF-06 | 状态枚举与冲正/负金额语义 | 待验证 | 决定 `is_void` 与净额规则 | 真实样例 + 后台状态对照 |
| Q-GAFF-07 | User API 日期格式、分页完成标志与窗口限制 | 待验证 | 决定增量/回填可靠性 | 连续两页采样 |
| Q-GAFF-08 | token 有效期、刷新、限流 | 待验证 | 决定长期调度可行性 | 真实验证 + 官方支持确认 |

### 3.13 验收清单

- [x] 合作身份确认：推广者 / Affiliate；模板 code 冻结为 `goaffpro_affiliate_orders`。
- [ ] 推广者 dashboard token 验证通过，测试抽屉展示所有请求链路且凭据脱敏。
- [ ] `/user/feed/orders` 返回至少 1 条真实订单，字段与本文候选映射逐项核对。
- [ ] `orders` 根节点类型冻结，解析代码不依赖未验证假设。
- [ ] 幂等键、订单号、事件时间、销售金额、佣金金额映射冻结。
- [ ] 币种来源冻结，报表按行显示真实符号，缺失按确认口径回退并标来源。
- [ ] 商品子表能拆行或明确标注 unavailable，不伪造商品数据。
- [ ] 状态枚举与取消/冲正口径冻结。
- [ ] 连续两页验证通过，完成判断可靠。
- [ ] 落库守恒、报表 KPI / 明细 / 下钻可见，前端 build 与发版校验通过。

---

## 四、空白调研卡片模板（复制后填写）

```markdown
### N.N 渠道名调研卡片

#### N.N.1 基础信息
- 渠道名：
- 模板 code：
- 合作身份：
- 官方文档 URL：
- OpenAPI 版本：
- 调研日期：
- 资料状态：

#### N.N.2 鉴权与凭据
- 认证方式：
- 凭据字段：
- 获取路径：
- 有效期 / 刷新：
- 脱敏要求：

#### N.N.3 接口清单
| 接口 | 方法 | 用途 | 主数据 / 辅助 / 禁用 |
|---|---|---|---|

#### N.N.4 主接口详解
- 完整 URL：
- 参数：
- 日期格式：
- 分页：
- 响应结构：
- 完成标志：

#### N.N.5 字段字典
| 上游字段 | 来源接口 | 统一目标 | 转换 | 备注 |
|---|---|---|---|---|

#### N.N.6 订单粒度与幂等

#### N.N.7 币种与金额

#### N.N.8 状态与冲正

#### N.N.9 分页 / 窗口 / 限流

#### N.N.10 真实凭据验证计划

#### N.N.11 接入改造清单

#### N.N.12 风险与待确认问题
| 编号 | 问题 | 影响 | 确认方式 |
|---|---|---|---|

#### N.N.13 验收清单
```
