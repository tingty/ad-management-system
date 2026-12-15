from pydantic import BaseModel, model_validator, field_serializer
from typing import Optional, List, Any
from datetime import datetime, timezone

class ModelConfigIn(BaseModel):
    name: Optional[str] = None
    usage: Any = "analysis"          # 单用途字符串，或多用途数组
    provider: str
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    params: Optional[dict] = None
    is_active: bool = True

class ModelTestIn(BaseModel):
    """连通测试只需 provider + 连接信息，不依赖 usage（避免与创建校验耦合）。"""
    provider: str = "custom"
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    protocol: Optional[str] = None
    endpoint: Optional[str] = None
    # V4.75：视频/图像测试需要厂商契约参数（endpoint / body_shape / async_header / poll_path）。
    # 此前缺少该字段，routers.test_model 读取 req.params 会抛 AttributeError → 接口 500，
    # 前端「保存并测试」必然失败。
    params: Optional[dict] = None
    # V4.184：未保存配置的连通测试也要按用途决定是否跑识图探针。
    usage: Optional[Any] = None

class ModelConfigOut(BaseModel):
    id: int
    name: Optional[str] = None
    usage: Optional[str] = None        # 主用途（兼容旧数据）
    usages: Optional[List[str]] = None # 多用途数组（旧数据可能为 NULL）
    provider: str
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    params: Optional[Any] = None
    is_active: bool = True
    # V4.34 连通性健康状态（由每日自动测试 / 手动测试写回）
    last_test_ok: Optional[bool] = None          # None=未测试 / True=成功 / False=失败
    last_test_at: Optional[datetime] = None
    last_test_http_code: Optional[int] = None
    last_test_error: Optional[str] = None
    last_test_latency_ms: Optional[int] = None
    # V4.184：analysis 用途配置的真实识图探针结果（None=未测/不适用）。
    vision_probe_ok: Optional[bool] = None
    in_use: bool = False                          # 是否为该用途当前实际生效（被系统功能采用）的配置
    class Config:
        from_attributes = True

    @model_validator(mode="after")
    def _fill_usages(self):
        # 兼容未迁移的旧数据：usages 为 NULL 时由 usage(单字符串) 推导；
        # 始终保证返回的是 list（前端依赖 m.usages.length / .map），避免序列化直接 500。
        if self.usages is None:
            self.usages = [self.usage] if self.usage else []
        return self

    @field_serializer("last_test_at")
    def _ser_last_test_at(self, v: Optional[datetime]) -> Optional[str]:
        # SQLite 取回的是 naive UTC；补 +00:00 让前端按本地时区正确显示，避免差 8 小时
        if v is None:
            return None
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.isoformat()

class PromptOut(BaseModel):
    id: int
    key: str
    name: str
    module: str
    category: Optional[str] = None
    func_type: Optional[str] = None
    usage_type: Optional[str] = None
    intent: Optional[str] = None
    psychological_layers: Optional[str] = None
    description: Optional[str] = None
    content: str
    is_active: bool = True
    updated_at: Optional[Any] = None
    class Config:
        from_attributes = True

class PromptUpdate(BaseModel):
    content: str
    name: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    func_type: Optional[str] = None
    usage_type: Optional[str] = None
    intent: Optional[str] = None
    psychological_layers: Optional[str] = None
    is_active: Optional[bool] = None

class PromptDefaultIn(BaseModel):
    """V4.35：把总结库里的一条优秀提示词设为系统默认（id 为空 = 恢复系统内置默认）。"""
    kind: str                       # ad_copy / ad_image
    id: Optional[str] = None


class ImageQualityAuditIn(BaseModel):
    """V4.104 / 方案E：图片质量扩展质检开关（系统设置，默认打开）。"""
    enabled: bool


class LayerMatchIn(BaseModel):
    """V4.98：按产品分析内容自动匹配心理链条的请求体。"""
    analysis: dict = {}

# ----------------------------- 素材创作：落地页分析（8 字段 LLM 推理） -----------------------------
class LandingAnalysisRequest(BaseModel):
    """落地页分析请求：给 URL 抓取，或直接给正文。"""
    url: Optional[str] = None
    text: Optional[str] = None

class LandingChannel(BaseModel):
    """推广途径：媒体平台 + 推荐理由 / 数据依据。"""
    platform: str
    reason: str

class ModelInfo(BaseModel):
    """本次分析实际调用的大模型信息（V4.39 / F10：调用快照，不含任何凭据）。"""
    model_config = {"protected_namespaces": ()}   # 允许字段名 model_info 不被 "model_" 保护前缀拦截
    provider: str = ""          # 厂商，如 openai / dashscope / anthropic
    model: str = ""             # 具体模型标识
    role: str = "analysis"      # 实际用途：analysis / copy（分析模型未配时复用文案模型）
    fallback: bool = True       # True = 调用后确实走了 Mock 兜底
    config_id: Optional[int] = None    # 实际调用的配置 id（与设置页「系统采用」一致）
    source: str = "local"       # llm / mock / invalid_response / local
    request_id: str = ""        # 单次调用标识，便于日志追溯
    error_type: str = ""        # timeout / auth / rate_limit / network / upstream
    retries: int = 0

class LandingAnalysis(BaseModel):
    """落地页分析结果：8 个必要字段 + 模型信息 + 来源标记。"""
    url: str = ""               # (1) 网站地址 —— 仅展示，不做分析
    logo: str = ""              # 从落地页抓取到的品牌 / 公司 logo（绝对 URL，可空）
    language: str = ""          # (2) 语言
    industry: str = ""          # (3) 行业
    type: str = ""              # (4) 类型（网站属性：公益/电商/技术服务/家政/旅游/政府…）
    audience: str = ""          # (5) 对象（目标人群 / 对象 / 地区）
    competitors: List[str] = []  # (6) 竞品（全球排名 top 3）
    advantages: List[str] = []   # (7) 优势（提炼核心卖点，非功能罗列，默认 ≤5）
    channels: List[LandingChannel] = []  # (8) 推广途径（媒体平台 + 推荐理由，默认 ≤5）
    model_info: ModelInfo = ModelInfo()
    source: str = "local"       # llm / mock / local —— 结果真的来自大模型、Mock 还是本地兜底
    # V4.39 / F02：抓取环境与品牌 / Logo 证据，输入链接保留用于追踪，不作为产品身份
    brand: str = ""
    brand_status: str = "needs_input"       # confirmed / unverified / needs_input
    brand_candidates: List[str] = []
    brand_reason: str = ""
    logo_source: str = ""
    logo_verified: bool = False
    logo_reason: str = ""
    input_url: str = ""
    final_url: str = ""
    redirect_chain: List[str] = []
    fetch_quality: str = "not_fetched"      # ok / thin_content / fetch_failed / manual_text
    industry_profile: str = "general"       # 行业画像 key（前端可覆盖，实现局部调整）
    industry_profile_label: str = "通用 / 未分类"
    # V4.42 / F09：事实证据链与空证据阻断
    facts: List[str] = []                   # 已验证事实（须有 evidence_ids 可引用）
    assumptions: List[str] = []             # 营销假设，不能当已验证事实投放
    gaps: List[str] = []                    # 资料缺口
    evidence_ids: List[str] = []            # V4.44：本次快照唯一可用编号 [E###]
    evidence_chain: List[Any] = []          # [{claim, evidence_ids, kind, rejected}]
    evidence_index: List[Any] = []          # 原文 / 来源 / 区块 / 字符区间 / 核验状态
    evidence_coverage: List[Any] = []       # 实际送入模型的字符区间
    evidence_dropped_chars: int = 0
    evidence_source_chars: int = 0
    evidence_expired_offers: List[Any] = [] # 已过期优惠，不得沿用
    evidence_note: str = ""
    evidence_gate: str = "ok"               # ok / needs_input
    gate_status: str = "ok"                 # ok / needs_input（router 据此阻断）
    # V4.172/R01：非成功原因的可读归因（error_type/reason/config_id/request_id），不含密钥或上游原文。
    failure: dict = {}
    blocked_reasons: List[str] = []
    legacy_unverified: bool = False         # 旧数据无证据 ID，不自动补成已验证
    # V4.44 / N01：不可变证据快照与无效引用审计
    evidence_snapshot_id: str = ""
    evidence_fetched_at: str = ""
    evidence_review_status: str = "locatable_not_reviewed"
    evidence_invalid_ids: List[str] = []
    evidence_ref_audit: dict = {}
    sections_index: List[Any] = []
    # V4.108：创作意图必须随分析一起进到出图任务里。此前只在 _build_cw_result 的
    # analysis 字典上写 creative_intent，而 MediaImageRequest.analysis 是强类型模型，
    # 序列化时会被裁掉 → 图片提示词拿不到受众 / 禁止项。这里显式落成正式字段。
    creative_intent: dict = {}
    @model_validator(mode="before")
    @classmethod
    def _coerce_model_shapes(cls, data):
        """V4.112：真实大模型输出的类型不稳定，入参前先收敛到本模型声明的类型。

        只改类型不改语义：industry 给成 `{"main": "..."}`、advantages 给成
        `"a, b, c"`、channels 给成 `["Meta"]` 等都能被接受，原文完整保留。
        历史方案里已落库的旧分析同样走这里，避免老数据在新接口上 422。
        """
        if isinstance(data, dict):
            from analysis_contract import normalize_analysis
            return normalize_analysis(data)
        return data

    class Config:
        from_attributes = True
        protected_namespaces = ()   # 允许字段名 model_info 不被 "model_" 保护前缀拦截

# ----------------------------- 素材创作：营销推广的媒体平台设置 -----------------------------
class MediaCopyRequest(BaseModel):
    """生成媒体平台广告文案：以落地页 8 字段分析结论为依据，调用大模型产出可编辑文案。"""
    analysis: LandingAnalysis      # 落地页分析结论（生成依据）
    platform: str                  # 选中的媒体推广平台
    lang: str = "en"              # 文案语言
    # V4.40 / F08：可选广告产品，用于把 Google RSA 与 UAC 之类不同产品的文案 schema 分开。
    ad_product: str = ""
    # V4.41 / F04：编辑过的方向 / 风格 / 配色预设必须参与文案生成。
    # 只注入 ResolvedCreativeConfig.strategy；纯视觉字段不进入文案大模型。
    style_opts: dict = {}
    # V4.101 / P1：用户在「完善并确认」后提交的创意 brief（必须 confirmed=true 才生效）。
    brief: dict = {}

    @model_validator(mode="before")
    @classmethod
    def _coerce_none_dicts(cls, data):
        # V4.115：未确认 brief 时前端 confirmedBrief() 返回 null；显式 null 在
        # Pydantic v2 下会报 dict_type 422。null 与缺省等价，统一收敛成 {}。
        if not isinstance(data, dict):
            return data
        from analysis_contract import coerce_request_dicts
        return coerce_request_dicts(data, ("style_opts", "brief"))


class CreativeBriefPreviewIn(BaseModel):
    """V4.101 / P4：用户原始提示词 → 系统补全预览（不生成素材、不触发付费出片）。"""
    raw_input: str = ""
    analysis: dict = {}
    platform: str = ""
    framework: str = ""
    layers: List[str] = []


class MediaImageSlot(BaseModel):
    """V4.40 / F07 + F08：任务矩阵中的一行（一个版位 × 尺寸 × 概念）。

    `size` 仍是自由字符串（旧调用兼容），但格式、允许尺寸与像素上限由服务端规则目录
    `media_platforms.validate_task_matrix()` 在调用模型前统一校验并给出明确错误。
    广告产品 / 资产角色 / 规则版本一律由服务端目录重新解析，不接受客户端自报。
    """
    size: str                     # 尺寸，如 1080x1080
    placement: str = ""          # 广告版位名称（旧调用只传这个）
    placement_id: str = ""       # 广告版位 id（V4.40 任务矩阵传）
    concept_index: Optional[int] = None   # 本任务使用的创意文案组合下标（旧调用为空 → 顺序轮换）
    concept_id: str = ""         # 前端可展示的概念标识（不参与服务端解析）
    spec_id: str = ""            # V4.103 / 方案H：服务端下发的稳定规格 ID，优先于展示名解析
    route_key: str = ""          # V4.104 / 方案B：本组创意路线标识，用于绑定独立 concept

class MediaCopyVariant(BaseModel):
    """V4.38：一条被用户勾选的「创意文案组合」，作为一张推广图的叠加文案。"""
    headline: str = ""
    sub: str = ""
    cta: str = ""
    brand: str = ""
    label: str = ""

class MediaImageRequest(BaseModel):
    """生成推广图片：依据「勾选的创意文案组合」+ 落地页分析结论 + 风格/样式/颜色选项。"""
    analysis: LandingAnalysis
    platform: str
    lang: str = "en"
    copy_fields: dict = {}       # 编辑后的文案字段（覆盖平台 schema，保留完整文案库）
    # V4.38：不传时兼容旧行为（取每个字段第 1 条）；传入后按版位顺序轮换叠加。
    copy_variants: List[MediaCopyVariant] = []
    style_opts: dict = {}         # {creative_direction, content_style, color_scheme}
    slots: List[MediaImageSlot] = []
    logo: str = ""               # 品牌 logo（/files/... 已上传路径 或 远程 http(s) URL），用于合成到图片
    # V4.40 / F08：客户端声明的规则版本与像素总量，仅用于一致性核对，不作为放行依据。
    spec_version: str = ""
    total_pixels: Optional[int] = None
    # V4.62：叠加模式，控制成图是否含文字/按钮/logo。可选值：
    #   "pure"         — 纯图片，无文字、无按钮、无 logo
    #   "text"         — 图片 + 文字（标题/副标/品牌）+ logo，无按钮
    #   "text_button"  — 图片 + 文字 + 按钮 + logo（默认，保持旧行为向后兼容）
    overlay_mode: str = "text_button"

    @model_validator(mode="before")
    @classmethod
    def _coerce_none_dicts(cls, data):
        # V4.115：同 MediaCopyRequest，避免未确认 brief=null 触发 dict_type 422。
        if not isinstance(data, dict):
            return data
        from analysis_contract import coerce_request_dicts
        return coerce_request_dicts(data, ("copy_fields", "style_opts"))


# ----------------------------- V4.108 素材工作坊（独立一级模块） -----------------------------
class WorkshopAnalyzeRequest(BaseModel):
    """素材工作坊·解析：一个链接或一段产品描述 → 统一分析结论（复用工作台同一份分析）。"""
    input: str = ""                  # 落地页链接（整行）或产品描述文本
    platforms: List[str] = []        # 目标平台（用于平台推荐，不参与尺寸决定）
    creative_intent: dict = {}
    intent_text: str = ""
    demo_mode: bool = False


class WorkshopTarget(BaseModel):
    """一个平台的尺寸选择；尺寸一律由服务端标准库复核后才出图。"""
    platform: str = ""
    sizes: List[str] = []


class WorkshopGenerateRequest(BaseModel):
    """素材工作坊·生成：基于工作坊自己产出的分析，逐个平台生成文案并按尺寸出图。

    V4.120：可选 template_id 只驱动图片骨架，文案链路完全不读模板。
    """
    analysis: dict = {}
    plan_id: Optional[int] = None
    targets: List[WorkshopTarget] = []
    lang: str = "en"
    template_id: Optional[int] = None


# ----------------------------- V4.50 创意工作台：全球创意分析 -----------------------------
class CreativeAnalysisRequest(BaseModel):
    """全球创意分析请求：给参考素材链接，或直接给参考文案/描述。"""
    urls: List[str] = []          # 参考素材链接（广告/落地页/竞品创意）
    text: str = ""                # 或直接粘贴参考文案 / 素材描述
    title: Optional[str] = None   # 用户自定义分析标题

class CreativeCategory(BaseModel):
    """LLM 归类出的一种创意风格/类型，附带可复用提示词模板。"""
    name: str = ""                # 创意类型/风格名，如「极简产品特写」
    description: str = ""         # 该类型的定义与适用场景
    traits: List[str] = []        # 关键特征（构图/色调/情绪/文案语气…）
    examples: List[str] = []      # 典型应用场景 / 示例
    image_prompt: str = ""        # 可复用的图片提示词模板
    video_prompt: str = ""        # 可复用的视频提示词模板（本期预留，可空）

class CreativeAnalysisResult(BaseModel):
    """全球创意分析结果：整体洞察 + 归类创意类型 + 实际调用模型快照。"""
    model_config = {"protected_namespaces": ()}   # 允许字段名 model_info 不被 "model_" 保护前缀拦截
    id: Optional[int] = None      # 落库记录 id
    title: str = ""
    summary: str = ""             # 对参考素材的整体洞察与可借鉴点
    categories: List[CreativeCategory] = []
    model_info: ModelInfo = ModelInfo()
    source: str = "local"         # llm / mock / local

class LoginRequest(BaseModel):
    email: str
    password: str

class UserOut(BaseModel):
    id: int
    username: str
    email: Optional[str] = None
    display_name: Optional[str] = None
    role: str
    active: bool = True
    class Config:
        from_attributes = True

class UserCreate(BaseModel):
    email: str
    username: Optional[str] = None
    password: str
    display_name: Optional[str] = None
    role: str = "editor"

class UserUpdate(BaseModel):
    display_name: Optional[str] = None
    role: Optional[str] = None
    active: Optional[bool] = None
    password: Optional[str] = None



# ----------------------------- V4.52 创意工作台：创意策略 / 路线规划 -----------------------------
class CreativeRoute(BaseModel):
    """LLM 为单个媒体平台规划的创意路线。"""
    platform: str = ""              # 媒体平台
    concept: str = ""               # 创意概念
    angle: str = ""                 # 切入角度
    visual_style: str = ""          # 视觉风格
    copy_direction: str = ""        # 文案方向
    image_prompt: str = ""          # 用于文生图的创意方向 / 提示词
    notes: str = ""                 # 补充说明


class CreativePlanRequest(BaseModel):
    """创意工作台·创意策略请求：产品分析结论 + 所选媒体平台 → 大模型规划每平台创意路线。"""
    title: Optional[str] = None
    analysis: dict = {}             # LandingAnalysis 结论（dict）
    platforms: List[str] = []
    gen_image: bool = True
    gen_video: bool = False


class CreativePlanResult(BaseModel):
    """创意策略结果：每平台创意路线 + 实际调用模型快照。"""
    model_config = {"protected_namespaces": ()}   # 允许字段名 model_info 不被 "model_" 保护前缀拦截
    id: Optional[int] = None
    title: str = ""
    platforms: List[str] = []
    gen_image: bool = True
    gen_video: bool = False
    routes: List[CreativeRoute] = []
    status: str = "draft"
    asset_count: int = 0
    history_id: Optional[int] = None
    model_info: ModelInfo = ModelInfo()
    source: str = "local"



# ----------------------------- V4.59 / B1：产品来源快照（真实抓取 / 演示 / 手动文本） -----------------------------
class ProductSnapshot(BaseModel):
    """V4.59 / B1：本次产品分析的来源快照，保证结论可追溯、可区分「真实抓取 / 演示 / 手动文本 / 抓取失败」。

    - source: real_fetch（服务端真实抓取并带入证据）/ demo（演示模式样例，非真实结论）/
      pasted（用户粘贴文本）/ fetch_failed（链接不可达，已在调用模型前阻断）/ local（兜底）
    - 仅记录可追溯元数据，绝不带任何凭据；evidence_ids 为本次抓取证据包的可引用编号。
    """
    model_config = {"protected_namespaces": ()}
    source: str = "local"          # real_fetch / demo / pasted / fetch_failed / local
    url: str = ""
    final_url: str = ""            # 抓取后的最终地址（含重定向链终点）
    fetched_at: str = ""           # 抓取时间（ISO UTC）
    fetch_quality: str = "not_fetched"  # ok / thin_content / fetch_failed / manual_text / demo
    snapshot_id: str = ""          # 证据包唯一 id（可追溯到 [E###] 采样）
    title: str = ""                # 抓到的页面标题（或演示标识）
    evidence_ids: List[str] = []


# ----------------------------- V4.53 创意工作台：设计对齐的产品分析 + 3 条创意路线 -----------------------------
class CWAnalyzeRequest(BaseModel):
    """创意工作台·产品分析请求：产品链接 / 文本 + 所选媒体平台 → 大模型产出产品定位与项目简报。

    V4.59 / B1：新增 `demo_mode` —— 仅当它显式为 True 时才返回「降噪耳机」样例数据，
    并标注 source=demo；默认关闭，避免解析失败时静默套用演示数据冒充真实分析。

    V4.105 / 方案C：新增 `creative_intent`（结构化：受众 / 目标 / 核心价值 / 场景 / 风格 /
    禁止项）与 `intent_text`（一段自然语言，按规则解析成 patch 后合并）。意图随分析一起
    进入路线规划与三类素材生成，事实与授权参考不变。
    """
    url: str = ""
    text: str = ""
    platforms: List[str] = []
    demo_mode: bool = False
    creative_intent: dict = {}
    intent_text: str = ""


class CWIntentParseRequest(BaseModel):
    """V4.105 / 方案C：分析前的「确认创作要求」——把一句话解析成结构化意图（不调模型）。"""
    intent: dict = {}
    text: str = ""


class CWIntentParseResult(BaseModel):
    """意图解析结果：合并后的意图 + 变更摘要 + 冲突提示 + 改动类型（none/visual/concept）。"""
    model_config = {"protected_namespaces": ()}
    intent: dict = {}
    patch: dict = {}
    changes: List[str] = []
    notes: List[str] = []
    conflicts: List[str] = []
    change_kind: str = "none"
    summary: str = ""


class CWAnalysisResult(BaseModel):
    """产品分析结果：一句话定位 + 4 个分析盒 + 项目简报（推广目标 / 目标受众 / 核心卖点）。

    V4.58 / B2：新增 `analysis`，作为「生成素材」的唯一权威依据（替代前端再调一次
    landing-analysis 产生的第二份分析），保证路线规划与图片生成都来自同一份结论。
    `analysis` 兼容媒体生成链路（media_ad）读取的字段（industry/type/audience/advantages/
    channels/language/industry_profile 等），并保留 boxes/brief 嵌套以便前端展示。
    """
    model_config = {"protected_namespaces": ()}
    id: Optional[int] = None
    title: str = ""
    summary: str = ""
    boxes: dict = {}                 # {industry, coreAudience, purchaseMotivation, priceBand}
    brief: dict = {}                 # {promotionGoal, targetAudience:[], sellingPoints:[]}
    recommendedPlatforms: List[str] = []
    analysis: dict = {}              # 生成所需统一分析来源（B2：消除二次模型理解）
    snapshot: ProductSnapshot = ProductSnapshot()   # V4.59 / B1：来源快照（真实抓取/演示/手动文本）
    model_info: ModelInfo = ModelInfo()
    source: str = "local"
    # V4.105 / 方案C：结构化创作意图（同时写入 analysis.creative_intent 供生成链路读取）
    intent: dict = {}
    intent_notes: List[str] = []
    intent_conflicts: List[str] = []
    intent_change: str = "none"
    intent_summary: str = ""


class CWRoutesRequest(BaseModel):
    """创意工作台·创意路线请求：产品分析 + 所选平台 + 项目简报 → 大模型规划创意概念路线。

    V4.96：新增 count（1–10，默认 3 保持既有调用兼容）；创意工作台前端显式传 10。
    """
    plan_id: Optional[int] = None
    analysis: dict = {}
    platforms: List[str] = []
    brief: dict = {}
    count: int = 3
    # V4.101 / P2：换一批路线用；framework 限定框架，user_brief 为已确认的补全 brief，
    # seed / exclude_names 让同一产品可规划出真正不同的路线，而不是固定 10 条。
    framework: str = ""
    user_brief: dict = {}
    seed: str = ""
    exclude_names: List[str] = []
    # V4.105 / 方案C：已确认的结构化创作意图（受众 / 目标 / 核心价值 / 场景 / 风格 / 禁止项）
    creative_intent: dict = {}

    @model_validator(mode="before")
    @classmethod
    def _coerce_none_dicts(cls, data):
        # V4.115：换一批路线时 user_brief 来自 confirmedBrief()，未确认时为 null。
        if not isinstance(data, dict):
            return data
        from analysis_contract import coerce_request_dicts
        return coerce_request_dicts(data, ("brief", "user_brief", "creative_intent"))


# ----------------------------- V4.61 / B4：创意工作台「素材沉淀库」 -----------------------------
class CwLibraryOut(BaseModel):
    """素材沉淀库条目（响应）。"""
    model_config = {"protected_namespaces": ()}
    id: int
    owner_id: Optional[int] = None
    owner_name: Optional[str] = None
    kind: str                                  # reference / product / brand
    title: str = ""
    file: Optional[str] = None                 # /files/<name>，仅 reference 必填
    url: Optional[str] = None                  # 产品链接（kind=product）
    meta_json: Optional[dict] = None
    source_plan_id: Optional[int] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class CwLibraryCreate(BaseModel):
    """新增/沉淀一条素材库条目（后端按 kind 去重 upsert）。"""
    model_config = {"protected_namespaces": ()}
    kind: str                                  # reference / product / brand
    title: str = ""
    file: Optional[str] = None
    url: Optional[str] = None
    meta: Optional[dict] = None
    source_plan_id: Optional[int] = None


# ============ V4.117 素材创意模板库：三层数据模型 schema ============
class AssetSourceOut(BaseModel):
    model_config = {"protected_namespaces": ()}
    id: int
    owner_id: Optional[int] = None
    owner_name: Optional[str] = None
    title: str = ""
    source_type: str = "upload"
    file: Optional[str] = None
    thumb: Optional[str] = None
    source_url: Optional[str] = None
    platform: Optional[str] = None
    media_kind: str = "image"
    width: Optional[int] = None
    height: Optional[int] = None
    duration_sec: Optional[float] = None
    status: str = "imported"
    merged_template_id: Optional[int] = None  # V4.119 软归并归属模板（原件保留）
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class AssetSourceCreate(BaseModel):
    """手动登记一条素材条目（上传/截图由专用接口先落文件，再带 file 登记）。"""
    model_config = {"protected_namespaces": ()}
    title: str = ""
    source_type: str = "upload"
    file: Optional[str] = None
    thumb: Optional[str] = None
    source_url: Optional[str] = None
    platform: Optional[str] = None
    media_kind: str = "image"
    width: Optional[int] = None
    height: Optional[int] = None
    duration_sec: Optional[float] = None


class AssetAnalysisOut(BaseModel):
    model_config = {"protected_namespaces": ()}
    id: int
    asset_id: Optional[int] = None
    owner_id: Optional[int] = None
    framework_version: Optional[str] = None
    model_info: Optional[dict] = None
    dims_json: Optional[dict] = None
    category_json: Optional[dict] = None
    template_guess: Optional[dict] = None
    completeness: Optional[float] = None
    confidence: Optional[float] = None
    status: str = "analyzed"
    created_at: Optional[str] = None


class AssetAnalysisCreate(BaseModel):
    """写入一条解构分析结果（V4.118 解构引擎落库用；V4.117 提供接口骨架）。"""
    model_config = {"protected_namespaces": ()}
    asset_id: int
    framework_version: str = "asset-deconstruct/1.0"
    model_info: Optional[dict] = None
    dims_json: Optional[dict] = None
    category_json: Optional[dict] = None
    template_guess: Optional[dict] = None
    completeness: Optional[float] = None
    confidence: Optional[float] = None
    status: str = "analyzed"


class AssetImportRequest(BaseModel):
    """V4.118 统一素材导入：先由前端把文件落到 /files/*，再带元信息登记入库。"""
    model_config = {"protected_namespaces": ()}
    title: str = ""
    source_type: str = "upload"          # upload / url / screenshot / video
    file: Optional[str] = None           # /files/<name>
    thumb: Optional[str] = None
    source_url: Optional[str] = None
    platform: Optional[str] = None
    media_kind: str = "image"            # image / video
    width: Optional[int] = None
    height: Optional[int] = None
    duration_sec: Optional[float] = None
    note: Optional[str] = None           # 截图的内容完整性标注等


class TemplateOut(BaseModel):
    model_config = {"protected_namespaces": ()}
    id: int
    owner_id: Optional[int] = None
    owner_name: Optional[str] = None
    name: str = ""
    primary_category: Optional[str] = None
    purpose: Optional[list] = None
    platform_tags: Optional[list] = None
    image_skeleton_json: Optional[dict] = None
    variables_json: Optional[dict] = None
    golden_asset_id: Optional[int] = None
    merged_asset_ids: Optional[list] = None
    edit_note: Optional[str] = None
    version: int = 1
    status: str = "active"
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class TemplateCreate(BaseModel):
    model_config = {"protected_namespaces": ()}
    name: str = ""
    primary_category: str = ""
    purpose: Optional[list] = None
    platform_tags: Optional[list] = None
    image_skeleton_json: Optional[dict] = None
    variables_json: Optional[dict] = None
    golden_asset_id: Optional[int] = None
    merged_asset_ids: Optional[list] = None
    edit_note: Optional[str] = None
    status: str = "active"


class TemplateUpdate(BaseModel):
    """人工编辑模板：可改任意可编辑字段；version 由后端自增。"""
    model_config = {"protected_namespaces": ()}
    name: Optional[str] = None
    primary_category: Optional[str] = None
    purpose: Optional[list] = None
    platform_tags: Optional[list] = None
    image_skeleton_json: Optional[dict] = None
    variables_json: Optional[dict] = None
    golden_asset_id: Optional[int] = None
    merged_asset_ids: Optional[list] = None
    edit_note: Optional[str] = None
    status: Optional[str] = None
    reset_to_ai: bool = False   # 为 true 时清空 edit_note，回到 AI 原始建议（V4.119 用，此处预留）


# ============ V4.119 素材创意模板库：分类确认 / 归并候选 / golden 沉淀 ============
class CategoryConfirmIn(BaseModel):
    """人工确认或修正一条解构的分类（12 类主分类 + 目的 + 钩子）。"""
    model_config = {"protected_namespaces": ()}
    primary: str
    purposes: List[str] = []
    hooks: List[str] = []


class MergeConfirmIn(BaseModel):
    """人工确认归并候选组，沉淀为一条图片模板（golden 可人工覆盖）。"""
    model_config = {"protected_namespaces": ()}
    asset_ids: List[int]
    name: Optional[str] = None
    golden_asset_id: Optional[int] = None
    edit_note: Optional[str] = None


class GoldenOverrideIn(BaseModel):
    """人工覆盖 golden：只能从本模板已归并素材中选，且必须满足候选资格。"""
    model_config = {"protected_namespaces": ()}
    asset_id: int
    edit_note: Optional[str] = None


class UnmergeIn(BaseModel):
    """撤销软归并：原件与解构保留，仅清除归并归属标记。"""
    model_config = {"protected_namespaces": ()}
    asset_ids: List[int]


class CWRoute(BaseModel):
    """单条创意路线（概念级，非逐平台）。"""
    key: str = ""                    # A–J（V4.96 起最多 10 条）
    name: str = ""
    description: str = ""
    tags: List[str] = []
    angle: str = ""
    selected: bool = True
    # V4.101 / P2：高转化框架与细化的钩子/证据/视觉表达（可选，向后兼容）
    framework: str = ""
    framework_label: str = ""
    hook: str = ""
    proof: str = ""
    visual_hook: str = ""
    cta_role: str = ""
    # V4.114：用户对本条路线的修改意见（「改一句」输入的调整要求），
    # 会作为本路线最高优先级的视觉调整指令进入出图提示词，不覆盖原规划内容。
    user_note: str = ""


class CWRoutesResult(BaseModel):
    """创意路线结果（V4.96：条数由请求 count 决定，最多 10 条）。"""
    model_config = {"protected_namespaces": ()}
    id: Optional[int] = None
    title: str = ""
    routes: List[CWRoute] = []
    model_info: ModelInfo = ModelInfo()
    source: str = "local"
    # V4.105 / 方案C：路线规划实际使用的意图（前端回填展示，便于对照）
    intent: dict = {}
    intent_summary: str = ""


# ----------------------------- V4.66 创意工作台 · 视频素材创作区 -----------------------------
class CWVideoMessage(BaseModel):
    """视频策划对话的一条消息（多轮微调提示词 / 构想 / 方案）。"""
    role: str = "user"          # user / assistant
    content: str = ""


class CWVideoPlanRequest(BaseModel):
    """视频分镜策划请求：产品分析 + 平台 + 参考图 + 对话历史 + 当前方案（可空）→ 大模型产出/微调分镜 JSON。"""
    model_config = {"protected_namespaces": ()}
    analysis: dict = {}             # 创意工作台「统一分析来源」（同 cw/analyze 的 analysis 字段）
    platform: str = ""
    reference_image: str = ""      # /files/<name> 或 URL（图生视频参考图）
    messages: List[CWVideoMessage] = []   # 多轮对话（含 user 微调 + assistant 上一轮回复）
    current_plan: Optional[dict] = None   # 已有的分镜方案（微调时带入，由模型增量修订）
    options: dict = {}             # {mode, voiceover, duration, aspect, lang}
    # V4.101 / P3：换一批分镜 / 框架化规划。regenerate=true 时不带 current_plan，
    # 让模型重出而非被旧方案锚定；user_brief 必须为已确认 brief。
    framework: str = ""
    user_brief: dict = {}
    regenerate: bool = False
    seed: str = ""


class CWVideoPlanResult(BaseModel):
    """视频分镜策划结果：自然语言回复 + 分镜方案 JSON + 模型快照。

    V4.78 起把「分镜文案模型」与「出片模型」彻底分开：
    - `model_info`：本次分镜策划实际调用的**文本**模型（role=analysis）——它只写分镜文案；
    - `video_model_info`：真正负责出片的**视频**模型（role=video），未配置时 provider=storyboard。
    此前两者共用 `model_info`，导致视频面板把文本模型（如 deepseek）显示成视频模型。
    """
    model_config = {"protected_namespaces": ()}
    reply: str = ""                # 给用户的自然语言回复 / 建议
    plan: dict = {}                # VIDEO_JSON v2 风格的分镜方案（duration/shots/...）
    model_info: ModelInfo = ModelInfo()
    video_model_info: ModelInfo = ModelInfo()   # 实际出片模型（V4.78）
    video_model_ready: bool = False             # 出片模型是否就绪（未就绪将回退分镜）
    output_aspect: str = ""        # 实际输出比例（如 9:16）；视频模型固定比例时显式标注
    source: str = "local"          # llm / mock / local
    # V4.186：导演模型未正常处理本次微调（上游失败 / 回退 / 返回不可解析），
    # 此时 plan 是兜底草案、reply 不得伪装成「导演已按你的要求调整」。
    planning_degraded: bool = False
    planning_degraded_reason: str = ""
    # V4.82：分镜已过证据 / 限定审计；generation_blocked 时提交端会拒绝入队
    claim_status: str = "ok"
    # V4.90：视频文字 / 文案预检状态；needs_revision 时提交端会拒绝入队
    text_guard_status: str = "ok"
    generation_blocked: bool = False
    delivery_grade: str = "draft"


class CWVideoGenerateRequest(BaseModel):
    """视频生成请求：分镜方案 + 选项 + 分析/平台/参考图 → 调用真实视频模型或回退分镜脚本。"""
    model_config = {"protected_namespaces": ()}
    analysis: dict = {}
    platform: str = ""
    reference_image: str = ""
    plan: dict = {}                # 来自 /cw-video/plan 的 plan（含 shots / duration / aspect / ...）
    options: dict = {}             # {mode, voiceover, duration, aspect, lang, prompt_hint}


class CWVideoAsset(BaseModel):
    """单个视频产物（本地 /files 直链或外部 URL）。"""
    type: str = "video"
    url: str = ""
    caption: str = ""
    shot_index: Optional[int] = None
    duration_sec: float = 0            # 实测成片时长（读 mvhd / ffprobe），拿不到时退回计划时长
    duration_source: str = ""          # measured（实测）/ planned（计划值兜底）


class CWVideoGenerateResult(BaseModel):
    """视频生成结果：实际视频产物（若有）+ 分镜方案（始终返回）+ 模型快照。

    V4.79：失败不再伪装成成功。`error_code` 非空即表示本次出片失败，`videos` 必为空，
    但仍回传 `storyboard`（可执行分镜）作为兜底交付物；`error_action` 是唯一建议动作，
    `evidence` 是脱敏证据链（提交/轮询/下载各阶段原文），供用户与管理员定位。
    """
    model_config = {"protected_namespaces": ()}
    provider: str = "storyboard"   # model / kling / storyboard
    model: str = ""
    videos: List[CWVideoAsset] = []
    storyboard: dict = {}          # VIDEO_JSON v2 分镜方案（展示 + 可下载）
    model_info: ModelInfo = ModelInfo()
    note: str = ""                 # 人类可读说明（如「未配置视频模型，已回退分镜」）
    output_aspect: str = ""        # 实际输出比例（如 9:16）；视频模型固定比例时显式标注
    source: str = "local"
    # ---- V4.79 失败可分类 ----
    stage: str = ""                # 失败阶段：config / submit / poll / download / storage
    error_code: str = ""           # 空 = 成功；非空见 providers._VIDEO_ERROR_ACTIONS
    error_message: str = ""        # 厂商原文摘要（已脱敏）
    error_action: str = ""         # 唯一可执行动作
    error_task_id: str = ""        # 厂商任务号（POLL_TIMEOUT 时可凭它继续查询）
    evidence: dict = {}            # 脱敏证据链
    # V4.83 / C05：交付时长判定（实测来自媒体探测，不由计划值回填）
    requested_duration: float = 0
    measured_duration: float = 0
    delivery_status: str = ""      # compliant / noncompliant / unverified
    # V4.84：标准库规格复核（生成前冻结 spec_ref → 交付时用实测值复核）
    spec_check: dict = {}          # {status, spec_ok, reasons, note, verification, library_version}
    spec_ref: dict = {}            # 生成前冻结的平台规格目标（比例/尺寸/时长区间/伴随素材/来源）


class CWVideoJobOut(BaseModel):
    """视频出片后台任务状态（V4.76 / V4.79）。

    出片是分钟级长任务，直接放在 HTTP 请求里会被反向代理（nginx 默认 60s、
    Cloudflare 100s）掐断成 504。这里改为「提交即返回 + 前端轮询」：
    - queued / running：任务在后台跑，前端按 elapsed_sec 展示已等待时长；
    - done：真的出了成片（result.videos 非空）；
    - needs_attention：链路跑完但没出片，result 里带 error_code / error_action / evidence，
      分镜仍可用；**不再用 done 掩盖失败**；
    - error：任务本身异常终止（服务端 bug / 进程被杀）。
    """
    model_config = {"protected_namespaces": ()}
    job_id: str = ""
    status: str = "queued"         # queued / running / done / needs_attention / error
    stage: str = ""                # 阶段描述（提交中 / 等待模型出片 / 取片写入 / 完成）
    elapsed_sec: int = 0
    error: str = ""
    error_code: str = ""
    error_action: str = ""
    batch_id: str = ""             # V4.81：所属创作批次（任务抽屉按批次聚合展示）
    result: Optional[CWVideoGenerateResult] = None


# ============ V4.124 广告主数据模块 ============
class ApiTemplateOut(BaseModel):
    code: str
    name: str
    vendor: str = ""
    description: str = ""
    method: str = "POST"
    auth_type: str = "bearer"
    default_endpoint: str = ""
    required_fields: List[dict] = []
    # V4.153：模板声明的组合凭据采集规则（前端把多个输入框拼成 token 字符串）
    credential_compose: Optional[dict] = None
    limits: str = ""
    # V4.189：模板声明的单次日期窗口上限（天），调度回填按此分片。
    max_window_days: Optional[int] = None
    framework_version: str = ""
    status: str = "active"
    # V4.129：模板声明的明细对象（不是结果包装 PublisherCommissions）
    record_object: str = ""
    record_object_desc: str = ""


class ApiConnectionIn(BaseModel):
    name: str
    template_code: str
    token: str
    cid: str
    endpoint: Optional[str] = None


class ApiConnectionUpdate(BaseModel):
    name: Optional[str] = None
    cid: Optional[str] = None
    endpoint: Optional[str] = None
    token: Optional[str] = None
    status: Optional[str] = None
    schedule: Optional[dict] = None          # V4.125 定期任务设置


class ApiConnectionOut(BaseModel):
    id: int
    name: str
    template_code: str
    cid: str
    endpoint: str
    token_mask: str
    status: str
    last_test_ok: Optional[bool] = None
    last_test_at: Optional[str] = None
    last_test_error: str = ""
    last_test_http_code: Optional[int] = None
    last_test_count: Optional[int] = None
    # V4.128：测试详情留痕，供列表「测试」右侧滑窗查阅
    last_test_url: str = ""
    last_test_request_body: dict = {}
    last_test_response_text: str = ""
    schedule: dict = {}
    created_at: Optional[str] = None
    # V4.133：列表时间列（配置更新时间 / 最近一次请求时间），与 onupdate 语义分离
    config_updated_at: Optional[str] = None
    last_sync_at: Optional[str] = None


class ApiTestIn(BaseModel):
    """测试连接：可用已保存连接，也可临时代入（新建前测试）。"""
    connection_id: Optional[int] = None
    template_code: Optional[str] = None
    token: Optional[str] = None
    cid: Optional[str] = None
    endpoint: Optional[str] = None
    # V4.131：测试窗口可指定；留空用默认 7 天（CJ 佣金数据有延迟，1 天窗口常为空）
    since_event_date: Optional[str] = None
    before_event_date: Optional[str] = None


class ApiBackfillIn(BaseModel):
    """V4.134 / P1-C：历史回填天数，留空取任务的 backfill_days（默认 90）。"""
    days: Optional[int] = None


class ApiCallOut(BaseModel):
    """V4.195：一次真实上游 HTTP 调用的脱敏快照（测试抽屉逐条展示）。"""
    step: int = 0
    label: str = ""
    kind: str = ""                      # credential / report / export / jobs / download / merge
    method: str = "GET"
    url: str = ""
    params: dict = {}
    headers: dict = {}
    request_body: Any = None
    http_code: int = 0
    status: str = ""                    # success / failed / fallback / info
    duration_ms: int = 0
    record_count: int = 0
    response: Optional[Any] = None
    response_text: str = ""
    error: str = ""


class ApiTestOut(BaseModel):
    ok: bool
    error: str = ""
    count: int = 0
    http_code: int = 0
    payload_complete: bool = False
    max_commission_id: str = ""
    # V4.128：完整请求 / 响应明细，右侧滑窗直接消费
    request_url: str = ""
    request_method: str = "POST"
    request_body: dict = {}
    response_text: str = ""
    # V4.159：上游（Rakuten / Awin 等 REST 模板）可能返回顶层数组，
    # 强制 dict 会让 Pydantic 序列化抛 ValidationError → HTTP 500。
    response: Optional[Any] = None
    tested_at: str = ""
    # V4.129：实际拉取的订单佣金明细对象与条数
    record_object: str = ""
    record_count: int = 0
    sample_records: List[dict] = []
    # V4.131：把实际查询窗口与空明细提示明确返回，避免用户误以为查到的是聚合报表
    window_since: str = ""
    window_before: str = ""
    hint: str = ""
    # V4.195：多接口链路明细；单接口模板也返回一条，兼容既有抽屉内容。
    request_calls: List[ApiCallOut] = []
    mode: str = ""
    account_type: str = ""
    report_id: str = ""
    sku_report_id: str = ""
    job_id: str = ""
    credential_note: str = ""
    notes: List[str] = []
    merge_stats: dict = {}
    product_coverage: float = 0.0
    # V4.198：广告主名称补查 / 商品组装统计（缓存命中、补查成功、失败降级）
    enrich_stats: dict = {}
