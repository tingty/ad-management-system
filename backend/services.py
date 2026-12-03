"""
素材创作平台 · 共用服务层（V4.37 精简版）。

仅保留仍被使用的三块能力：
  1) 系统提示词注册表 / 默认值同步（PROMPT_REGISTRY、get_prompt、sync_prompt_defaults）；
  2) 落地页抓取与页面结构解析（fetch_page、parse_page_meta、extract_logo）；
  3) 「素材创作」落地页 8 字段大模型推理（analyze_landing_concise）。

原「素材管理」（创作工作台 / 批量生成 / 素材库 / 规格库）专用的
Campaign / Material / Angle 生产链路、报告、优化、批量任务等已整体移除。
"""
import asyncio
import html as html_lib
import re
from urllib.parse import urljoin, urlparse

import httpx

from models import PromptConfig
from providers import parse_json, resolve_analysis_llm, finalize_invocation
from prompt_catalog import PROMPT_META, EXTRA_PROMPTS, preset_prompt_entries
from industry_profiles import brand_from_page, resolve_profile
# V4.42 / F09：事实证据链、分区预算采样与空证据阻断
from evidence import build_evidence_pack, evidence_contract
from claims import EvidenceSnapshot, claim_contract, validate_evidence_chain

# V4.37：旧的 5 条系统级提示词（网站核心内容分析 / 创意方向 / 文案 / 视频分镜 / 图片设计）
# 只服务于已删除的「创作工作台 / 批量生成」，故从注册表移除。
PROMPT_REGISTRY: list = []
# 这些 key 的库内自定义内容随模块一起归档清理，避免「素材提示词」里出现失效条目。
REMOVED_PROMPT_KEYS = ("site_analysis", "angle", "copy", "video", "image")

# ----------------------------- 素材创作（落地页分析）：8 字段 LLM 推理提示词框架 -----------------------------
# 5 段提示词在运行时拼接为「系统提示词」一次调用大模型，输出 8 个必要字段。
# 每段可单独在「素材提示词」中编辑；category 用于在提示词库里分门别类展示。
# 注意：本框架不依赖 MARKER 标记（解析走稳健 JSON 提取），编辑时无需保留特定结尾标记。
LANDING_MODULE = "素材创作（落地页分析）"

SYS_LANDING_FRAMEWORK = (
    "你是海外效果广告投放策略师。给定落地页 URL 与正文，请基于页面真实内容，用大模型推理能力提炼该网站的关键信息。\n"
    "任务：输出以下 8 个字段的结构化 JSON（只输出 JSON，不要任何解释文字）：\n"
    "{\n"
    '  "language": "网站主要语言（如 中文 / English / Español）",\n'
    '  "industry": "从网站主营信息推断出的行业（如 在线教育 / 跨境电商 / SaaS 工具 / 移动游戏）",\n'
    '  "type": "网站属性/类型（如 电商网站 / 技术服务 / 公益平台 / 政府网站 / 旅游服务 / 家政服务 / 营销·广告平台 / SaaS 工具 / 其他）",\n'
    '  "audience": "目标对象：面向哪些人群 / 企业 / 渠道 / 地区",\n'
    '  "competitors": ["全球排名 top 3 的主要竞品名称"],\n'
    '  "advantages": ["核心优势/卖点，提炼而非功能罗列，最多 5 条"],\n'
    '  "channels": [{"platform": "推荐用于用户增长的媒体平台", "reason": "推荐理由 / 数据依据"}]\n'
    "}\n"
    "硬性约束：\n"
    "1. 所有结论必须来自给定正文与页面结构，禁止编造；缺信息时对应字段填空字符串或空数组，不要补通用套话。\n"
    "2. type 与 industry 要区分：industry 是所处行业，type 是『这个网站是什么』（它的本质属性）。\n"
    "3. competitors 最多 3 个、advantages 最多 5 条、channels 最多 5 个；不足则少给，不要硬凑。\n"
    "4. channels 的 reason 必须具体（结合受众 / 产品形态 / 行业惯例或数据依据），避免『流量大』这类空话。"
)

SYS_LANDING_BASIC = (
    "请重点核对以下字段的提取准确性：\n"
    "- language：以页面正文与 <html lang> 的实际语言为准，不要被个别英文术语误导；多语站点取主语言。\n"
    "- industry：依据网站『在做什么业务、服务谁』来定，而不是页面装饰。页面有教程/博客不代表就是教育行业——要看它实际售卖/提供的核心服务。\n"
    "- type：判定网站本质属性，从「电商网站 / 技术服务 / 公益平台 / 政府网站 / 旅游服务 / 家政服务 / 媒体平台 / SaaS 工具 / 其他」中选最贴切者；"
    "若网站用于帮助广告主获客、对接渠道与流量、提供广告/营销/变现/代理服务，应判为「营销·广告平台」相关类型，不要因页面含教程或案例就误判。\n"
    "- audience：明确对象是谁（终端消费者 / 企业客户 / 渠道代理 / 流量主），以及主要覆盖地区。"
)

SYS_LANDING_COMPETITORS = (
    "competitors：列出该网站在『全球市场』上最主要的 3 个竞品（按知名度 / 市场份额 / 直接替代关系取 top 3），仅给名称数组。\n"
    "若网站为 niche / 新兴产品导致难以判定，给出最相近的 3 个替代方案名称；实在无参考则给空数组。不要编造不存在的竞品。"
)

SYS_LANDING_ADVANTAGES = (
    "advantages：从该网站的真实卖点中提炼『核心优势 / 差异化价值』，而不是罗列功能清单。\n"
    "每条是一句可独立成立的价值陈述（如『覆盖 200+ 国家的一件代发网络』『AI 自动生成投放创意，节省 70% 素材制作时间』）。\n"
    "聚焦技术特质、服务承诺、资源壁垒、性价比等真正构成竞争力的点；默认最多 5 条，不足则少给，不要硬凑。"
)

SYS_LANDING_CHANNELS = (
    "channels：推荐该网站用于『获取用户增长』的媒体 / 广告平台，最多 5 个。\n"
    "每个对象含 platform（平台名，如 Google / Meta / TikTok / 行业垂直媒体 / 应用商店 ASO）与 reason（为什么适合它的推荐理由，"
    "可结合受众、产品形态、行业惯例或数据依据，如『目标用户为 Z 世代，TikTok 短视频种草转化高』）。"
)

LANDING_PROMPTS = [
    {
        "key": "landing_framework",
        "name": "落地页分析 · 分析总框架",
        "module": LANDING_MODULE,
        "category": "分析框架",
        "description": "落地页分析的顶层指令：明确任务、输出 JSON 结构与硬性约束。其余提示词分别细化各字段的提取规则。",
        "content": SYS_LANDING_FRAMEWORK,
    },
    {
        "key": "landing_basic",
        "name": "落地页分析 · 基础识别",
        "module": LANDING_MODULE,
        "category": "基础识别",
        "description": "细化 language / industry / type / audience 四个字段的提取规则与判定要点（行业与类型区分、本质属性判定）。",
        "content": SYS_LANDING_BASIC,
    },
    {
        "key": "landing_competitors",
        "name": "落地页分析 · 竞品识别",
        "module": LANDING_MODULE,
        "category": "竞争分析",
        "description": "细化 competitors 字段：全球排名 top 3 竞品，含判定口径，禁止编造。",
        "content": SYS_LANDING_COMPETITORS,
    },
    {
        "key": "landing_advantages",
        "name": "落地页分析 · 优势提炼",
        "module": LANDING_MODULE,
        "category": "价值提炼",
        "description": "细化 advantages 字段：提炼核心优势，非功能罗列，默认 ≤5 条。",
        "content": SYS_LANDING_ADVANTAGES,
    },
    {
        "key": "landing_channels",
        "name": "落地页分析 · 推广途径",
        "module": LANDING_MODULE,
        "category": "增长推广",
        "description": "细化 channels 字段：推荐用于用户增长的媒体平台，每个含平台名 + 推荐理由/数据依据，默认 ≤5 个。",
        "content": SYS_LANDING_CHANNELS,
    },
]

# 把落地页分析提示词并入注册表（提示词管理 / 素材提示词 单一数据源）
PROMPT_REGISTRY = PROMPT_REGISTRY + LANDING_PROMPTS

# V4.35「素材提示词」全量目录：
#   1) 既有 10 条系统提示词补齐「功能类型 / 使用类型」标签（prompt_catalog.PROMPT_META）；
#   2) 合入从 media_ad.py 抽出的 3 条广告推广文案 / 图片提示词（此前硬编码、不可管理）；
#   3) 合入三大预设库 D/S/C 共 62 条提示词片段（此前页面完全看不到，编辑后可回写生效）。
# 这样「素材创作」涉及的全部提示词都在同一注册表里，「素材提示词」页一次展示、统一编辑。
from prompt_catalog import PROMPT_META, EXTRA_PROMPTS, preset_prompt_entries
from material_prompt_manage import material_prompt_entries


def _normalize_prompt_registry(items: list) -> list:
    out = []
    for item in items:
        d = dict(item)
        meta = PROMPT_META.get(d["key"], {})
        for field in ("func_type", "usage_type", "category"):
            if not d.get(field) and meta.get(field):
                d[field] = meta[field]
        d.setdefault("func_type", "production")
        d.setdefault("usage_type", "system")
        d.setdefault("category", "未分类")
        out.append(d)
    return out


# V4.98：合入「素材提示管理」三类通用模板（文案 / 图片 / 视频），带 intent 与心理链条字段。
PROMPT_REGISTRY = _normalize_prompt_registry(
    PROMPT_REGISTRY + EXTRA_PROMPTS + preset_prompt_entries() + material_prompt_entries()
)

_PROMPT_FALLBACK = {p["key"]: p["content"] for p in PROMPT_REGISTRY}

# 旧版默认提示词快照，只用于升级迁移：库里内容仍是这段未改动的默认值时刷新为新版，
# 用户自己编辑过的内容（已不等于快照）绝不覆盖。
_PROMPT_LEGACY: dict = {}   # 已下线模块的旧默认快照，无需再迁移

def get_prompt(db, key: str) -> str:
    """读取当前生效的提示词：DB 中启用版本优先，未配置/停用/读取失败回退内置默认。"""
    try:
        row = db.query(PromptConfig).filter_by(key=key, is_active=True).first()
        if row and (row.content or "").strip():
            return row.content
    except Exception:
        pass
    return _PROMPT_FALLBACK.get(key, "")


def sync_prompt_defaults(db) -> list:
    """把提示词默认值升级到当前版本：元信息（名称/模块/说明）始终跟随代码版本；
    正文只在库里仍是旧默认快照时刷新，用户自己改过的不动。返回被更新的 key 列表。
    """
    touched = []
    for item in PROMPT_REGISTRY:
        row = db.query(PromptConfig).filter_by(key=item["key"]).first()
        if not row:
            continue
        changed = False
        meta = (item["name"], item["module"], item["description"], item.get("category"),
                item.get("func_type"), item.get("usage_type"))
        if (row.name, row.module, row.description, row.category,
                row.func_type, row.usage_type) != meta:
            row.name, row.module, row.description = item["name"], item["module"], item["description"]
            row.category = item.get("category")
            row.func_type = item.get("func_type")
            row.usage_type = item.get("usage_type")
            changed = True
        legacy = (_PROMPT_LEGACY.get(item["key"]) or "").strip()
        if legacy and (row.content or "").strip() == legacy:
            row.content = item["content"]
            changed = True
        if changed:
            touched.append(item["key"])
    if touched:
        db.commit()
    return touched



# ----------------------------- 落地页抓取与页面结构解析 -----------------------------

# ----------------------------- 分析 -----------------------------
# 页面上的按钮/链接文案：判断这个落地页让用户"做什么"，是分析报告里转化路径的依据
CTA_TEXT_RE = re.compile(
    r"^(?:learn more|see more|read more|see how|shop now|buy now|order now|download(?: now)?|"
    r"install(?: now)?|try (?:it )?free|try [\w' .]{0,24}for free|get started|get offer|"
    r"sign ?up|start (?:free|now|trial)|subscribe|play (?:now|free)|book (?:now|a demo)|"
    r"了解更多|立即下载|立即体验|免费试用|立即购买|查看详情|开始使用|注册|预约)", re.I)

_PAGE_META_KEYS = ("title", "description", "lang", "h1", "h2", "ctas", "images",
                   "has_video", "final_url", "og_site_name", "jsonld_brand", "canonical_url")


def _tag_text(inner: str) -> str:
    txt = re.sub(r"(?s)<[^>]+>", " ", inner or "")
    return re.sub(r"\s+", " ", html_lib.unescape(txt)).strip()


def _jsonld_brand(html: str) -> str:
    """V4.39 / F02：从 JSON-LD 的 Organization / Brand 节点读取官方品牌名。

    只取结构化的官方资料，不从 URL 猜品牌；解析失败返回空串。
    """
    for block in re.findall(r"(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>", html or ""):
        for m in re.finditer(r"""(?is)["']@type["']\s*:\s*["'](?:Organization|Brand|Corporation)["']""", block):
            seg = block[max(0, m.start() - 200): m.end() + 400]
            nm = re.search(r"""(?i)["']name["']\s*:\s*["']([^"']{2,80})["']""", seg)
            if nm:
                return _tag_text(nm.group(1))[:80]
    return ""


def parse_page_meta(html: str, final_url: str = "") -> dict:
    """从 HTML 里取"页面结构"，而不是只取正文。

    投放人员看落地页先看三件事：主标题在说什么、卖点怎么分层、按钮让用户做什么。
    这三件事在纯文本里会丢失，所以单独解析出来放进分析报告。
    """
    if not html:
        return {"title": "", "description": "", "lang": "", "h1": [], "h2": [],
                "ctas": [], "images": 0, "has_video": False, "final_url": final_url,
                "og_site_name": "", "jsonld_brand": "", "canonical_url": ""}

    def _first(pattern: str) -> str:
        m = re.search(pattern, html, re.I | re.S)
        return _tag_text(m.group(1)) if m else ""

    title = _first(r"<title[^>]*>(.*?)</title>")
    description = (_first(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)')
                   or _first(r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)'))
    lang = ""
    m = re.search(r"<html[^>]+lang=[\"']([\w\-]+)", html, re.I)
    if m:
        lang = m.group(1).lower()

    def _heads(tag: str, limit: int) -> list[str]:
        out = []
        for inner in re.findall(rf"(?is)<{tag}[^>]*>(.*?)</{tag}>", html)[:limit * 2]:
            t = _tag_text(inner)
            if 2 <= len(t) <= 140 and t not in out:
                out.append(t)
            if len(out) >= limit:
                break
        return out

    ctas = []
    for inner in re.findall(r"(?is)<(?:a|button)\b[^>]*>(.*?)</(?:a|button)>", html):
        t = _tag_text(inner)
        if 2 <= len(t) <= 40 and CTA_TEXT_RE.match(t) and t.lower() not in [c.lower() for c in ctas]:
            ctas.append(t)
        if len(ctas) >= 6:
            break

    site_name = (_first(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)')
                 or _first(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:site_name["\']'))
    canonical = (_first(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)')
                 or _first(r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\']canonical["\']'))
    return {
        "title": title[:180], "description": description[:300], "lang": lang,
        "h1": _heads("h1", 3), "h2": _heads("h2", 8), "ctas": ctas,
        "images": len(re.findall(r"(?i)<img\b", html)),
        "has_video": bool(re.search(r"(?i)<video\b|youtube\.com/embed|player\.vimeo\.com", html)),
        "final_url": final_url,
        "og_site_name": _tag_text(site_name)[:80],
        "jsonld_brand": _jsonld_brand(html),
        "canonical_url": canonical[:300],
    }


def extract_logo_checked(html: str, base_url: str = "", final_url: str = "") -> dict:
    """V4.39 / F02：启发式提取 Logo，并**如实标注来源与核验状态**。

    - 相对路径一律用 `final_url`（跳转后的最终地址）解析，不再用输入 URL；
    - og:image 不再被无条件当作 Logo：它通常是社交分享图，只能作为待核验候选；
    - 所有自动来源 `verified=False`，只有用户上传 / 人工确认的 Logo 才算已核验。
    返回 {url, source, verified, reason}；url 为空表示未抓到。
    """
    empty = {"url": "", "source": "", "verified": False, "reason": "未发现可用 Logo"}
    if not html:
        return empty
    base = final_url or base_url

    def _abs(u: str) -> str:
        u = (u or "").strip()
        if not u or u.startswith("data:"):
            return ""
        if u.startswith("//"):
            scheme = (urlparse(base).scheme or "https")
            return f"{scheme}:{u}"
        if u.startswith("http://") or u.startswith("https://"):
            return u
        if base:
            try:
                return urljoin(base, u)
            except Exception:
                return ""
        return ""

    def hit(url: str, source: str, reason: str) -> dict:
        return {"url": url, "source": source, "verified": False, "reason": reason}

    # 1) 含 logo 关键字的 <img>（class / id / alt / title / src）
    for m in re.finditer(r"(?is)<img\b([^>]*)>", html):
        attrs = m.group(1)
        if (re.search(r"(?i)(class|id|alt|title)\s*=\s*[\"'][^\"']*logo[^\"']*[\"']", attrs)
                or re.search(r"(?i)\bsrc\s*=\s*[\"'][^\"']*logo[^\"']*[\"']", attrs)):
            src = re.search(r"(?i)\bsrc\s*=\s*[\"']([^\"']+)[\"']", attrs)
            if src:
                a = _abs(src.group(1))
                if a:
                    return hit(a, "img[logo]", "自动识别到 logo 图片，需人工核验是否为品牌 Logo")

    # 2) apple-touch-icon
    m = re.search(r"(?i)<link\b[^>]*rel=[\"'][^\"']*apple-touch-icon[^\"']*[\"'][^>]*>", html)
    if m:
        href = re.search(r"(?i)\bhref\s*=\s*[\"']([^\"']+)[\"']", m.group(0))
        if href:
            a = _abs(href.group(1))
            if a:
                return hit(a, "apple-touch-icon", "来自站点图标，需人工核验是否为品牌 Logo")

    # 3) og:image —— 明确标注不可直接当作 Logo
    m = re.search(r"(?i)<meta\b[^>]*property=[\"']og:image[\"'][^>]*content=[\"']([^\"']+)[\"']", html)
    if not m:
        m = re.search(r"(?i)<meta\b[^>]*content=[\"']([^\"']+)[\"'][^>]*property=[\"']og:image[\"']", html)
    if m:
        a = _abs(m.group(1))
        if a:
            return hit(a, "og:image", "og:image 通常是社交分享图，不能直接当作 Logo；请上传或确认品牌 Logo")

    # 4) favicon / icon
    for rel in ("icon", "shortcut icon"):
        m = re.search(r"(?i)<link\b[^>]*rel=[\"'][^\"']*" + re.escape(rel) + r"[^\"']*[\"'][^>]*>", html)
        if m:
            href = re.search(r"(?i)\bhref\s*=\s*[\"']([^\"']+)[\"']", m.group(0))
            if href:
                a = _abs(href.group(1))
                if a:
                    return hit(a, "favicon", "来自站点 favicon，需人工核验是否为品牌 Logo")
    return empty


def extract_logo(html: str, base_url: str = "", final_url: str = "") -> str:
    """兼容旧调用：只返回 Logo URL。需要核验信息的调用点用 extract_logo_checked。"""
    return extract_logo_checked(html, base_url, final_url)["url"]


# V4.87：抓取健壮性上限——防止「大文件链接 / 二进制直链」把单次分析拖到网关超时（502/504）
# 或把整个 uvicorn worker 的内存吃满导致进程重启（nginx 随即 502）。
MAX_FETCH_BYTES = 8 * 1024 * 1024          # 单页最多读 8MB，超出的正文不送模型（落地页正文通常 <1MB）
MAX_REDIRECTS = 5                          # 显式限制跳转链，避免跳转环绕圈
_FETCH_TIMEOUT = httpx.Timeout(connect=5.0, read=12.0, write=5.0, pool=5.0)
# 只接受「文本型」落地页；图片 / PDF / 视频 / 压缩包不是落地页，r.text 会把二进制解成巨型乱码 → OOM
_TEXTUAL_CONTENT = ("text/html", "application/xhtml+xml", "text/plain", "application/json", "text/xml", "application/xml")
_ALLOWED_SCHEMES = ("http", "https")


def _parse_fetched_html(html: str, final_url: str) -> dict:
    """同步的页面解析（正则 / unescape / 元信息），在线程里执行，不阻塞事件循环。"""
    meta = parse_page_meta(html, final_url)
    cleaned = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html)
    cleaned = re.sub(r"(?is)<br\s*/?>|</(p|div|li|h[1-6]|section|header|footer|td)>", "\n", cleaned)
    text = re.sub(r"(?s)<[^>]+>", " ", cleaned)
    text = html_lib.unescape(text)
    lines = [re.sub(r"\s+", " ", l).strip() for l in text.splitlines()]
    body = "\n".join([l for l in lines if l])
    return {**meta, "text": body, "chars": len(body),
            "fetch_quality": "ok" if len(body) >= 200 else "thin_content"}


async def fetch_page(url: str) -> dict:
    """抓一次落地页，返回正文 + 页面结构 + 抓取环境（V4.39 / F02，V4.87 健壮化）。

    分别保存 input_url / final_url / redirect_chain / status / content_type / fetch_quality，
    所有相对链接解析都以最终地址为准。抓取失败不抛异常，交由上层明确写"没抓到"。

    V4.87：加响应体上限（8MB）+ 文本型 content-type 白名单 + 分层超时 + 流式读取，
    并把 CPU 密集的解析放进线程，避免异常链接拖垮 worker 引发网关 502。
    """
    empty = {"text": "", "chars": 0, "status": 0, "fetched": False,
             "title": "", "description": "", "lang": "", "h1": [], "h2": [],
             "ctas": [], "images": 0, "has_video": False,
             "final_url": url, "input_url": url, "redirect_chain": [],
             "content_type": "", "fetch_quality": "not_fetched",
             "og_site_name": "", "jsonld_brand": "", "canonical_url": "", "html": ""}
    if not url:
        return empty
    try:
        scheme = (urlparse(url).scheme or "").lower()
    except Exception:
        scheme = ""
    if scheme not in _ALLOWED_SCHEMES:
        return {**empty, "fetch_quality": "unsupported_scheme"}

    html, status = "", 0
    final_url, redirects, content_type = url, [], ""
    too_large = False
    for attempt in range(2):          # 网关偶发 502，重试一次比直接失败更划算
        try:
            async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT, follow_redirects=True,
                                         max_redirects=MAX_REDIRECTS,
                                         headers={"User-Agent": "Mozilla/5.0 (compatible; AdFactory/3.2)"}) as cli:
                async with cli.stream("GET", url) as r:
                    status = r.status_code
                    final_url = str(r.url) or url
                    redirects = [str(x.url) for x in (r.history or [])]
                    content_type = (r.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    if r.status_code >= 400:
                        print("[fetch] http", r.status_code, url)
                        continue
                    # 二进制直链不当落地页解析：避免 r.text 解码成巨型乱码吃满内存
                    if content_type and not any(t in content_type for t in _TEXTUAL_CONTENT):
                        return {**empty, "status": status, "final_url": final_url,
                                "input_url": url, "redirect_chain": redirects,
                                "content_type": content_type, "fetch_quality": "unsupported_content_type"}
                    # 流式读取，超出上限即停止（不把整页读进内存）
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) >= MAX_FETCH_BYTES:
                            too_large = True
                            break
                    html = buf.decode(r.encoding or "utf-8", errors="replace")
                    break
        except httpx.HTTPError as e:
            print("[fetch] http error:", url, str(e)[:120])
        except Exception as e:
            print("[fetch] failed:", url, type(e).__name__, str(e)[:120])
        await asyncio.sleep(0.8)

    env = {"status": status, "final_url": final_url, "input_url": url,
           "redirect_chain": redirects, "content_type": content_type}
    if not html:
        quality = "too_large" if too_large else "fetch_failed"
        return {**empty, **env, "fetch_quality": quality}
    # CPU 密集解析移出事件循环：大 HTML 的正则清洗不再卡住整个 worker
    parsed = await asyncio.to_thread(_parse_fetched_html, html[:MAX_FETCH_BYTES], final_url)
    return {**empty, **parsed, **env, "fetched": True, "html": html[:MAX_FETCH_BYTES],
            "fetch_quality": "too_large" if too_large else parsed["fetch_quality"]}


async def fetch_page_text(url: str) -> str:
    """兼容旧调用：只要正文。"""
    return (await fetch_page(url))["text"]


# ----------------------------- 素材创作：落地页分析（8 字段 LLM 推理） -----------------------------

LANDING_KEYS = ["landing_framework", "landing_basic", "landing_competitors", "landing_advantages", "landing_channels"]


def get_landing_prompt(db) -> str:
    """拼接 5 段提示词为一份系统提示词（按注册顺序）。每段都可单独在「素材提示词」编辑。"""
    parts = [get_prompt(db, k) for k in LANDING_KEYS]
    return "\n\n".join([p for p in parts if p]).strip()


def build_landing_prompt(url: str, text: str, page: dict,
                         evidence_pack: dict | None = None) -> str:
    """V4.42 / F09：不再只送正文前 4000 字符。

    改为「首尾窗口 + 关键条款区块」的预算内采样，每段带 [E###] 证据编号，
    并要求模型把已验证事实 / 营销假设 / 缺口分开、每条承诺引用证据编号。
    旧调用（不传 evidence_pack）也会自动按新规则采样，不再静默截断长页面。
    """
    page = page or {}
    pack = evidence_pack if isinstance(evidence_pack, dict) else build_evidence_pack(page, text)
    meta_bits = []
    if page.get("title"):
        meta_bits.append(f"标题: {page.get('title')}")
    if page.get("h1"):
        meta_bits.append(f"H1: {page.get('h1')}")
    if page.get("h2"):
        meta_bits.append(f"H2: {page.get('h2')}")
    if page.get("ctas"):
        meta_bits.append(f"CTA: {page.get('ctas')}")
    if page.get("description"):
        meta_bits.append(f"META描述: {page.get('description')}")
    meta_str = "；".join(meta_bits) if meta_bits else "无"
    return (
        f"输入 URL（仅用于追踪，不代表产品身份）: {page.get('input_url') or url or '无'}\n"
        f"最终落地页 URL（相对链接以此为准）: {page.get('final_url') or url or '无'}\n"
        f"页面结构: {meta_str}\n"
        f"正文采样（共 {pack.get('source_chars', 0)} 字符，本次送入 "
        f"{len(pack.get('coverage') or [])} 个带编号片段，未覆盖 {pack.get('dropped_chars', 0)} 字符）:\n"
        f"{pack.get('budgeted_text') or '（无正文）'}\n\n"
        + evidence_contract(pack) + "\n"
        + claim_contract(EvidenceSnapshot(
            pack.get("evidence"), snapshot_id=pack.get("evidence_snapshot_id") or "",
            source_url=pack.get("final_url") or "",
            fetched_at=pack.get("fetched_at") or "")) + "\n"
        "请基于以上页面真实内容，输出 8 字段 JSON，并额外输出 facts / assumptions / gaps / "
        "evidence_ids / evidence_chain（每条事实引用 [E###] 编号）。"
        "不得从域名推断品牌，不得编造页面未出现的价格、优惠、评价或效果数据；缺资料时留空并写进 gaps。"
    )


def _resolve_model(db):
    """返回 (llm, info)（V4.39 / F10 修复）。

    此前本函数自己按 `is_active` 挑一次配置，`get_llm` 又按 `last_test_ok` 挑一次，
    页面展示的模型可能与实际调用的模型不同；且 `used_fallback` 在调用之前读取，
    永远是 False。现在统一走 providers.resolve_analysis_llm，展示与调用共用同一
    config_id / request_id，回退状态由 finalize_invocation 在调用结束后定稿。
    """
    return resolve_analysis_llm(db)


def _landing_identity(url: str, page: dict, logo_info: dict,
                      brand_info: dict, profile: dict) -> dict:
    """F02：把「输入链接 / 最终地址 / 跳转记录 / 抓取质量 / 品牌与 Logo 证据」独立保存。"""
    input_url = page.get("input_url") or url or ""
    final_url = page.get("final_url") or input_url
    return {
        "logo": logo_info.get("url", ""),
        "logo_source": logo_info.get("source", ""),
        "logo_verified": bool(logo_info.get("verified")),
        "logo_reason": logo_info.get("reason", ""),
        "brand": brand_info.get("brand", ""),
        "brand_status": brand_info.get("status", "needs_input"),
        "brand_candidates": brand_info.get("candidates", []),
        "brand_reason": brand_info.get("reason", ""),
        "input_url": input_url,
        "final_url": final_url,
        "redirect_chain": list(page.get("redirect_chain") or []),
        "fetch_quality": page.get("fetch_quality") or ("manual_text" if (page.get("text") or url) else "not_fetched"),
        "industry_profile": profile["key"],
        "industry_profile_label": profile["label"],
    }


def _normalize_landing(raw: dict, url: str, evidence_pack: dict | None = None) -> dict:
    """把模型原始输出规整为 8 字段结构（裁剪长度、保证类型）。

    V4.44 / N01：接受 `evidence_pack` 后，所有 `evidence_ids` 引用必须在本次
    `[E###]` 快照中存在且能定位原文；不存在的编号直接剔除并记入审计，
    对应 claim 标 `rejected`，不会静默进入下游文案依据。
    """
    raw = raw if isinstance(raw, dict) else {}

    def as_str(v):
        return (str(v).strip() if v is not None else "")

    def as_str_list(v, limit):
        out = []
        if isinstance(v, list):
            for x in v:
                s = as_str(x)
                if s:
                    out.append(s)
                if len(out) >= limit:
                    break
        return out

    chs = []
    for c in (raw.get("channels") or []):
        if isinstance(c, dict):
            p = as_str(c.get("platform"))
            r = as_str(c.get("reason"))
            if p:
                chs.append({"platform": p, "reason": r})
        elif isinstance(c, str):
            s = as_str(c)
            if s:
                chs.append({"platform": s, "reason": ""})
        if len(chs) >= 5:
            break

    pack = evidence_pack if isinstance(evidence_pack, dict) else {}
    snap = EvidenceSnapshot(pack.get("evidence"),
                            snapshot_id=pack.get("evidence_snapshot_id") or "",
                            source_url=pack.get("final_url") or "",
                            fetched_at=pack.get("fetched_at") or "")
    valid = snap.valid_ids
    invalid_ids: list[str] = []

    def as_evidence_ids(v):
        items = ([as_str(x)[:24] for x in v if as_str(x)] if isinstance(v, list)
                 else [as_str(v)[:24]] if as_str(v) else [])
        if not valid:
            return items[:24]          # 无快照的旧调用：保留原样，但下游标 legacy_unverified
        good, bad = [], []
        for x in items:
            if x in valid and snap.quote_of(x):
                good.append(x)
            else:
                bad.append(x)
        invalid_ids.extend(bad)
        return good[:24]

    chain = []
    for item in (raw.get("evidence_chain") or [])[:16]:
        if isinstance(item, dict):
            original_ids = item.get("evidence_ids")
            had_refs = bool(original_ids)
            ids = as_evidence_ids(original_ids)
            chain.append({"claim": as_str(item.get("claim"))[:240],
                          "evidence_ids": ids,
                          "kind": as_str(item.get("kind"))[:32] or "fact",
                          "rejected": bool(had_refs and not ids)})
        elif isinstance(item, str) and as_str(item):
            chain.append({"claim": as_str(item)[:240], "evidence_ids": [], "kind": "fact",
                          "rejected": False})
    ref_audit = (validate_evidence_chain(chain, snap) if snap.available else
                 {"checked": len(chain), "invalid": 0, "items": [],
                  "status": "legacy_unverified", "note": "无证据快照，引用未校验"})

    return {
        "url": url or as_str(raw.get("url")),
        "language": as_str(raw.get("language")),
        "industry": as_str(raw.get("industry")),
        "type": as_str(raw.get("type")),
        "audience": as_str(raw.get("audience")),
        "competitors": as_str_list(raw.get("competitors"), 3),
        "advantages": as_str_list(raw.get("advantages"), 5),
        "channels": chs,
        # V4.42 / F09：已验证事实 / 营销假设 / 缺口分离，每条承诺可引用证据编号
        "facts": as_str_list(raw.get("facts"), 12),
        "assumptions": as_str_list(raw.get("assumptions"), 8),
        "gaps": as_str_list(raw.get("gaps"), 8),
        "evidence_ids": as_evidence_ids(raw.get("evidence_ids")),
        "evidence_chain": chain,
        # V4.44 / N01：无效引用与不可变快照审计，下游文案生成必须消费
        "evidence_invalid_ids": sorted({x for x in invalid_ids if x})[:24],
        "evidence_snapshot_id": snap.snapshot_id,
        "evidence_fetched_at": snap.fetched_at,
        "evidence_ref_audit": ref_audit,
        "evidence_review_status": "locatable_not_reviewed" if snap.available else "legacy_unverified",
    }


def _local_landing(url: str, page: dict) -> dict:
    """无模型 / 模型失败时的本地兜底：只做最小识别（语言），其余留空，明确表示未用大模型推理。

    用户要求必须用大模型推理，因此兜底结果必须如实标注 source=local，前端提示需配置大模型。
    """
    lang = (page or {}).get("lang") or ""
    return {
        "url": url, "language": lang, "industry": "", "type": "", "audience": "",
        "competitors": [], "advantages": [], "channels": [],
    }


def landing_failure(result: dict) -> dict:
    """V4.172/R01：把落地页分析的非成功原因归类为前端可读结构。

    只输出 error_type / reason / 建议配置 id / request_id，绝不携带 api_key、
    base_url 或上游原始响应。成功（source=llm 且非 fallback）返回空 dict。
    """
    src = str((result or {}).get("source") or "")
    gate = str((result or {}).get("gate_status") or "")
    info = (result or {}).get("model_info") or {}
    if src == "llm" and not info.get("fallback"):
        return {}
    etype = str(info.get("error_type") or "")
    # V4.176：source=invalid_response 但 error_type 漏标时（旧数据 / 未走 finalize 的调用点）
    # 从这里兜底归类，避免前端只看到「模型调用未成功」；未知错误附上异常类型便于取证。
    if not etype and src == "invalid_response":
        etype = "invalid_response"
    if not etype and info.get("exception_type"):
        etype = "upstream"
    reason = ""
    if gate == "needs_input":
        etype = etype or "evidence_insufficient"
        reasons = (result or {}).get("blocked_reasons") or []
        reason = "落地页证据不足，调用模型前已阻断" + (
            "：" + "；".join(str(x)[:60] for x in reasons[:3]) if reasons else "")
    else:
        try:
            from providers import llm_error_text
            reason, _ = llm_error_text(etype)
        except Exception:
            reason = ""
        if not info.get("provider"):
            etype = etype or "model_not_configured"
            reason = "未配置可用的真实大模型（analysis/copy）"
        if not reason:
            reason = ("模型未返回有效结果" if etype in ("invalid_response", "parse_error")
                      else "产品链接未通过真实模型分析")
        # V4.176：未知错误附上异常类型（只含类型名，不含密钥 / 上游原文），便于定位。
        exc_type = str(info.get("exception_type") or "")
        if exc_type and etype not in ("invalid_response", "parse_error"):
            reason = f"{reason}（异常：{exc_type[:40]}）"
    return {
        "error_type": etype or "analysis_failed",
        "reason": reason[:300],
        "config_id": info.get("config_id"),
        "request_id": str(info.get("request_id") or "")[:80],
    }


async def analyze_landing_concise(db, url, text, page=None) -> dict:
    """素材创作：落地页分析。抓取 → 拼接提示词 → 调用已配置大模型推理 → 规整 8 字段。

    V4.39：
    - F02：返回 input_url / final_url / redirect_chain / fetch_quality / 品牌与 Logo 的
      证据来源与核验状态；相对 Logo 用最终地址解析，og:image 不再无条件当 Logo。
    - F10：模型展示与真实调用共用同一路由与 config_id；回退标记在 `chat()` 之后刷新，
      Mock 返回可解析 JSON 时 source 必须写 mock，不能误标 llm。
    V4.42 / F09：
    - 正文按「首尾窗口 + 关键条款区块」预算采样，不再 `text[:4000]`；
    - 返回证据编号、采样覆盖、已验证事实 / 营销假设 / 缺口；
    - 空页、抓取失败、薄内容、过期优惠在调用模型**之前**阻断为 needs_input。
    """
    url = (url or "").strip()
    text = (text or "").strip()
    if page is None and url and not text:
        page = await fetch_page(url)
    page = page or {}
    if not text and page.get("text"):
        text = page["text"]

    input_url = page.get("input_url") or url or ""
    final_url = page.get("final_url") or input_url
    logo_info = extract_logo_checked(page.get("html") or "", input_url, final_url)
    profile = resolve_profile({"url": input_url}, text, key=page.get("industry_profile") or "")
    brand_info = brand_from_page({}, page, final_url, input_url)
    identity = _landing_identity(url, page, logo_info, brand_info, profile)

    # V4.42 / F09：证据包与阻断门（纯函数，先于任何模型调用）
    pack = build_evidence_pack(page, text)
    gate = pack["gate"]
    evidence_fields = {
        # V4.44 / N01：evidence_ids 是本次快照的**可用编号全集**，唯一命名空间 [E###]
        "facts": [], "assumptions": [], "gaps": [], "evidence_ids": pack["evidence_ids"],
        "evidence_chain": [], "evidence_gate": gate["status"],
        "blocked_reasons": gate["reasons"],
        "evidence_coverage": pack["coverage"],
        "evidence_dropped_chars": pack["dropped_chars"],
        "evidence_source_chars": pack["source_chars"],
        "evidence_index": pack["evidence"],
        "sections_index": pack["sections_index"],
        "evidence_snapshot_id": pack["evidence_snapshot_id"],
        "evidence_fetched_at": pack["fetched_at"],
        "evidence_review_status": "locatable_not_reviewed" if pack["evidence"] else "legacy_unverified",
        "evidence_expired_offers": gate["expired_offers"],
        "legacy_unverified": pack["legacy_unverified"],
        "evidence_note": pack["note"],
    }
    if not gate["allowed"]:
        # 没有事实证据就不进模型，也不从 URL / 行业常识猜产品事实。
        # 由 router 把 needs_input 转成结构化 422，前端展示具体原因。
        _blocked_llm, _blocked_info = _resolve_model(db)
        _out = {
            **evidence_fields, **_local_landing(url, page), **identity,
            "model_info": finalize_invocation(_blocked_info, _blocked_llm, False),
            "source": "blocked", "gate_status": "needs_input",
        }
        _out["failure"] = landing_failure(_out)
        return _out

    sys_prompt = get_landing_prompt(db)
    user_prompt = build_landing_prompt(url, text, page, evidence_pack=pack)
    llm, info = _resolve_model(db)

    # 没有任何可用的真实模型配置：直接走本地兜底，明确标注
    if not info["provider"]:
        _out = {**evidence_fields, **_local_landing(url, page), **identity,
                "model_info": finalize_invocation(info, llm, False),
                "source": "local", "gate_status": "ok"}
        _out["failure"] = landing_failure(_out)
        return _out

    try:
        resp = await llm.chat(sys_prompt, user_prompt)
        raw = parse_json(resp)
        parsed_ok = isinstance(raw, dict) and bool(
            raw.get("industry") or raw.get("type") or raw.get("audience")
            or raw.get("language") or raw.get("advantages") or raw.get("channels"))
        info = finalize_invocation(info, llm, parsed_ok)
        if parsed_ok:
            data = _normalize_landing(raw, input_url, pack)
            _out = {**evidence_fields, **data, **identity, "model_info": info,
                    # 模型引用的编号写入 evidence_chain / evidence_invalid_ids；
                    # evidence_ids 恒定表示本次可用快照全集，供下游校验
                    "evidence_ids": evidence_fields["evidence_ids"],
                    "evidence_index": evidence_fields["evidence_index"],
                    "evidence_snapshot_id": evidence_fields["evidence_snapshot_id"],
                    "source": "mock" if info["fallback"] else "llm",
                    "gate_status": "ok"}
            _out["failure"] = landing_failure(_out)
            return _out
        print(f"[landing] 模型返回无法解析为 8 字段 JSON（len={len(resp)}），回退本地构造")
    except Exception as e:
        print("[landing] llm failed:", str(e)[:140])
        info = finalize_invocation(info, llm, False)
    # 模型调用 / 解析失败：本地兜底，但保留实际调用信息与证据链进行追溯
    _out = {**evidence_fields, **_local_landing(url, page), **identity,
            "model_info": info, "source": "local", "gate_status": "ok"}
    _out["failure"] = landing_failure(_out)
    return _out
