import calendar
import hashlib
import html
import json
import os
import re
import time
from urllib.parse import quote
import feedparser
import requests

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
SEEN_FILE = "seen_ids.json"
EVENT_DEDUP_HOURS = 72      # 跨媒體語意去重記憶時效（小時）
MAX_ARTICLE_AGE_DAYS = 14   # 硬性時間防線：超過 14 天的舊文章直接略過
IS_MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

# 備用預設模型清單（僅在自動查詢可用模型 API 失敗時使用）
FALLBACK_GEMINI_MODELS = [
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
]

# 排除非純文字摘要用途的模型關鍵字
EXCLUDED_MODEL_KEYWORDS = (
    "embedding", "imagen", "veo", "tts", "audio", "image", "live",
    "vision", "aqa", "robotics", "computer-use", "deep-research",
    "nano", "learnlm", "customtools", "gemma"
)

# 記錄本次執行中已確認不可用的模型，避免同一次執行重複浪費時間重試
FAILED_MODELS_THIS_RUN = set()
SKIPPED_MODEL_LOGS = []

# 舊版已確認成功讀取的來源（無痛升級不洗版）
LEGACY_SOURCES = [
    "Travel-Dealz",
    "Fly4free",
    "LoyaltyLobby",
    "One Mile at a Time",
    "Frequent Miler",
    "Head for Points",
    "美卡指南",
]


def gnews_rss(query: str, lang: str = "en") -> str:
    q = quote(query)
    if lang == "zh-TW":
        return f"https://news.google.com/rss/search?q={q}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


# 雲端穩抓的 32 個一手情報源：(來源名稱, RSS網址, 過濾模式)
FEEDS = [
    # --- 原有穩抓的 14 個核心情報站 ---
    ("Travel-Dealz", "https://travel-dealz.com/feed/", "standard"),
    ("Fly4free", "https://www.fly4free.com/feed/", "standard"),
    ("LoyaltyLobby", "https://loyaltylobby.com/feed/", "standard"),
    ("One Mile at a Time", "https://onemileatatime.com/feed/", "standard"),
    ("Frequent Miler", "https://frequentmiler.com/feed/", "standard"),
    ("Head for Points", "https://www.headforpoints.com/feed/", "standard"),
    ("美卡指南", "https://www.uscreditcardguide.com/feed/", "standard"),
    ("The MileLion", "https://milelion.com/feed/", "standard"),
    ("Mainly Miles", "https://mainlymiles.com/feed/", "standard"),
    ("OzBargain Travel", "https://www.ozbargain.com.au/cat/travel/feed", "standard"),
    ("AwardWallet Blog", "https://awardwallet.com/blog/feed/", "standard"),
    ("Miles to Memories", "https://milestomemories.com/feed/", "standard"),
    ("Turning Left for Less", "https://www.turningleftforless.com/feed/", "standard"),
    ("Prince of Travel", "https://princeoftravel.com/feed/", "standard"),
    # --- Trip+ 雙軌繞道（避開官網 Cloudflare 403，限定近 7 天） ---
    ("Trip+ 部落格 (GNews繞道)", gnews_rss("site:blog.tripplus.cc when:7d", lang="zh-TW"), "standard"),
    ("Trip+ YouTube 快訊", "https://www.youtube.com/feeds/videos.xml?channel_id=UC_8FORIWTUF6YcP_5LEgqFQ", "title_only"),
    # --- 10 個常見歐美與亞太主力情報源 ---
    ("View from the Wing", "https://viewfromthewing.com/feed/", "standard"),
    ("Dan's Deals", "https://www.dansdeals.com/feed/", "general_deals"),
    ("The Flight Deal", "https://www.theflightdeal.com/feed", "standard"),
    ("Thrifty Traveler", "https://thriftytraveler.com/feed/", "standard"),
    ("The Points Guy", "https://thepointsguy.com/feed/", "standard"),
    ("Upgraded Points", "https://upgradedpoints.com/feed/", "standard"),
    ("God Save The Points", "https://www.godsavethepoints.com/feed/", "standard"),
    ("Suitesmile", "https://suitesmile.com/feed/", "standard"),
    ("Point Hacks", "https://www.pointhacks.com.au/feed/", "standard"),
    ("Executive Traveller", "https://www.executivetraveller.com/home/index.rss", "standard"),
    # --- 台灣重點旅遊創作者（繞道 FB 封鎖，限定近 7 天） ---
    ("機票甜心甜甜哥 (部落格)", "https://mrbonbonstravelmap.com/feed/", "standard"),
    ("機票甜心甜甜哥 (GNews繞道)", gnews_rss('(site:mrbonbonstravelmap.com OR "機票甜心甜甜哥") when:7d', lang="zh-TW"), "standard"),
    ("旅程任意門 方格子 (GNews繞道)", gnews_rss('site:vocus.cc ("freedog" OR "旅程任意門" OR "Kumo0857") when:7d', lang="zh-TW"), "standard"),
    # --- Google News 繞道補位 ---
    (
        "GNews 全球錯誤票與標錯價",
        gnews_rss('("error fare" OR "mistake fare" OR "error rate" OR "mistake rate" OR "Secret Flying") when:2d'),
        "gnews",
    ),
    (
        "GNews OTA與五大飯店漏洞",
        gnews_rss('(Agoda OR Booking.com OR Trip.com OR Marriott OR Hilton OR IHG OR Hyatt OR Accor) ("pricing error" OR "currency glitch" OR "status match" OR "fast track" OR "loophole") when:2d'),
        "gnews",
    ),
    (
        "GNews 台灣Bug票與會籍情報",
        gnews_rss('(機票 OR 飯店 OR 訂房 OR Agoda OR Booking OR Trip.com OR 長榮 OR 星宇 OR 華航 OR 萬豪 OR 希爾頓) (標錯價 OR 錯誤票 OR Bug OR 會籍配對 OR 改表 OR 貶值 OR 促銷) when:7d', lang="zh-TW"),
        "gnews_tw",
    ),
]

TRAVEL_CONTEXT_KEYWORDS = [
    "flight", "flights", "airfare", "airline", "airlines", "fare", "fares",
    "hotel", "hotels", "resort", "resorts", "lounge", "airport",
    "business class", "first class", "premium economy", "award", "miles", "mileage",
    "status match", "fast track", "frequent flyer",
    "booking.com", "agoda", "trip.com", "expedia", "hotels.com",
    "marriott", "bonvoy", "hilton", "ihg", "hyatt", "accor", "radisson", "wyndham",
    "eva air", "starlux", "china airlines", "jal", "ana", "cathay", "singapore airlines",
    "united", "delta", "american airlines", "alaska airlines", "qatar", "emirates", "lufthansa", "avios"
]

BUG_KEYWORDS = [
    "error fare", "mistake fare", "bug fare", "fare mistake",
    "error rate", "mistake rate", "hotel error", "pricing error",
    "price error", "rate error", "price glitch", "rate glitch",
    "glitch", "glitches", "fat finger", "mispriced", "misprice",
    "fuel dump", "crazy cheap", "insane fare", "unbelievable price",
    "錯誤票", "標錯價", "bug價", "bug 價", "bug票", "bug 票",
    "神價", "系統錯誤", "漏油票", "破盤價"
]

OTA_CURRENCY_KEYWORDS = [
    "currency glitch", "currency error", "wrong currency", "currency bug",
    "exchange rate error", "exchange rate glitch", "missing a zero",
    "missing zero", "ota glitch", "ota error", "booking.com glitch",
    "agoda glitch", "agoda error", "trip.com glitch", "expedia glitch",
    "匯率bug", "匯率 bug", "匯率錯誤", "匯率漏洞", "幣別錯誤", "少打一個零", "少一個零"
]

HOTEL_CHAIN_AND_OTA_KEYWORDS = [
    "booking.com", "agoda", "trip.com", "expedia", "hotels.com",
    "priceline", "klook", "kkday", "rakuten travel", "jalan", "訂房網",
    "ihg", "intercontinental", "kimpton", "regent", "six senses", "indigo", "holiday inn",
    "marriott", "bonvoy", "ritz-carlton", "ritz carlton", "st. regis", "jw marriott",
    "w hotel", "edition hotel", "sheraton", "westin", "le meridien", "courtyard",
    "hilton", "waldorf astoria", "conrad", "lxr", "curio", "doubletree", "canopy",
    "hyatt", "park hyatt", "grand hyatt", "andaz", "alila", "thompson", "slh",
    "accor", "fairmont", "sofitel", "raffles", "banyan tree", "pullman", "novotel",
    "radisson", "gha", "discovery", "wyndham", "choice hotels", "choice privileges",
    "萬豪", "希爾頓", "洲際", "凱悅", "雅高", "麗笙"
]

STATUS_KEYWORDS = [
    "status match", "tier match", "status challenge", "fast track",
    "corporate challenge", "status extension", "soft landing", "loophole",
    "instant vip", "instant platinum", "instant gold", "instant diamond",
    "instant titanium", "instant globalist", "instant senator",
    "instant emerald", "instant sapphire", "free status", "complimentary status",
    "match to", "double elite", "2x elite", "double nights",
    "bonus elite nights", "qualifying nights",
    "radisson vip", "avolta", "gha titanium", "discovery titanium",
    "accor all plus", "ibis business", "star alliance gold",
    "oneworld emerald", "oneworld sapphire", "skyteam elite plus",
    "臻享卡", "會籍配對", "會籍匹配", "會籍挑戰", "會籍漏洞",
    "免費會籍", "秒升", "保級", "白金挑戰", "鑽石挑戰",
    "環球客挑戰", "雙倍房晚", "房晚疊加", "規則調整", "會籍規則"
]

MILES_POINTS_KEYWORDS = [
    "transfer bonus", "buy miles", "buy points", "purchase miles",
    "purchase points", "points sale", "miles sale", "100% bonus",
    "80% bonus", "75% bonus", "award space", "award availability",
    "wide open", "devaluation", "award chart", "promo awards",
    "轉點加碼", "哩程特賣", "點數特賣", "買哩程", "買點數", "賣分",
    "大放票", "放票", "改表", "貶值"
]

ASIA_KEYWORDS = [
    "taipei", "tpe", "taoyuan", "kaohsiung", "khh", "taichung", "rmq", "taiwan",
    "台灣", "台北", "桃園", "高雄", "台中",
    "tokyo", "nrt", "hnd", "osaka", "kix", "kyoto", "nagoya", "fukuoka", "fuk",
    "sapporo", "cts", "hokkaido", "okinawa", "oka", "sendai", "sdj", "hiroshima",
    "japan", "japanese", "日本", "東京", "大阪", "京都", "名古屋", "福岡", "札幌", "北海道", "沖繩", "仙台",
    "seoul", "icn", "gmp", "busan", "jeju", "cju", "korea", "korean",
    "韓國", "首爾", "釜山", "濟州",
    "hong kong", "hkg", "macau", "mfm", "shanghai", "pvg", "beijing", "pek",
    "shenzhen", "szx", "guangzhou", "香港", "澳門", "上海", "深圳", "廣州",
    "bangkok", "bkk", "phuket", "hkt", "chiang mai", "cnx", "thailand",
    "singapore", "kuala lumpur", "kul", "malaysia", "manila", "mnl", "cebu", "ceb", "philippines",
    "ho chi minh", "sgn", "hanoi", "da nang", "vietnam",
    "jakarta", "cgk", "bali", "dps", "indonesia",
    "曼谷", "普吉", "清邁", "泰國", "新加坡", "吉隆坡", "馬來西亞",
    "馬尼拉", "宿霧", "胡志明", "河內", "峴港", "越南", "雅加達", "峇里島",
    "asia", "asian", "eva air", "starlux", "china airlines", "jal", "japan airlines",
    "ana", "all nippon", "cathay pacific", "singapore airlines", "korean air",
    "asiana", "thai airways", "zipair",
    "亞太", "亞洲", "長榮", "星宇", "華航", "日航", "全日空", "國泰", "新航"
]

ASIA_UPPER_CODES = ["SIN"]

SWEET_DEAL_KEYWORDS = [
    "business class", "first class", "premium economy", "lie-flat", "flat bed",
    "companion fare", "2-for-1", "two for one", "open jaw",
    "flash sale", "mega sale", "travel tuesday", "black friday",
    "40% off", "50% off", "60% off", "70% off", "80% off",
    "3rd night free", "4th night free", "stay 2 get 1",
    "stay 3 pay 2", "stay 4 pay 3", "hotel deal", "hotel sale",
    "best rate guarantee", "brg",
    "商務艙", "頭等艙", "豪經艙", "外站", "開口票", "限時特賣", "閃促",
    "大促", "促銷", "特賣", "免房", "住二送一", "住三付二", "住四付三"
]

EXPIRED_TITLE_MARKERS = [
    "[expired]", "expired:", "expired -", "[dead]", "dead:", "[gone]", "tbt:",
    "已結束", "已失效", "已下架"
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}


def strip_html(text: str) -> str:
    clean = html.unescape(text or "")
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = html.unescape(clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def send_discord(embeds: list, content: str = ""):
    payload = {"embeds": embeds}
    if content:
        payload["content"] = content

    resp = requests.post(WEBHOOK_URL, json=payload, timeout=15)
    if not resp.ok:
        raise RuntimeError(f"Discord 推播失敗 ({resp.status_code}): {resp.text}")


def score_model_name(model_id: str):
    """由聰明到輕量排序：Pro/旗艦 > 標準 Flash > Flash-Lite，同等級取最新版本"""
    m = model_id.lower()
    ver_match = re.search(r"gemini-(\d+(?:\.\d+)?)", m)
    if ver_match:
        version = float(ver_match.group(1))
    elif any(k in m for k in ("helium", "hydrogen", "neon", "carbon", "argon")):
        version = 4.0
    elif m.endswith("-latest"):
        version = 3.0
    else:
        version = 1.0

    # 等級：3 = Pro/旗艦，2 = 標準 Flash，1 = Lite/輕量
    if "lite" in m or "8b" in m:
        tier = 1
    elif "flash" in m:
        tier = 2
    elif any(k in m for k in ("pro", "ultra", "helium", "hydrogen", "neon", "carbon", "argon")):
        tier = 3
    else:
        tier = 2

    # 正式短名稱優先於 preview/exp 與日期快照
    is_clean_alias = 0 if re.search(r"-(preview|exp|\d{2}-\d{2}|\d{3})", m) else 1
    return (tier, version, is_clean_alias)


def discover_gemini_models():
    """直接向 Google AI Studio 查詢此 API Key 真實可用的文字模型並由聰明到輕量排序"""
    if not GEMINI_API_KEY:
        return []

    url = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=100"
    headers = {"x-goog-api-key": GEMINI_API_KEY}
    detected = []

    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code == 200:
            models = resp.json().get("models") or []
            for item in models:
                methods = item.get("supportedGenerationMethods") or []
                if "generateContent" not in methods:
                    continue
                name = (item.get("name") or "").replace("models/", "").strip()
                low = name.lower()
                if not low.startswith("gemini-"):
                    continue
                if any(bad in low for bad in EXCLUDED_MODEL_KEYWORDS):
                    continue
                # 排除過舊版本（< 2.5）
                ver_match = re.search(r"gemini-(\d+(?:\.\d+)?)", low)
                if ver_match and float(ver_match.group(1)) < 2.5:
                    continue
                detected.append(name)
        else:
            print(f"[WARN] 無法查詢模型清單 (HTTP {resp.status_code})，改用預設清單")
    except Exception as e:
        print(f"[WARN] 查詢模型清單失敗: {e}")

    if not detected:
        return list(FALLBACK_GEMINI_MODELS)

    ranked = sorted(set(detected), key=score_model_name, reverse=True)
    candidates = ranked[:10]
    if "gemini-3.5-flash-lite" not in candidates:
        candidates.append("gemini-3.5-flash-lite")

    print(f"[INFO] 偵測到可用候選模型順序: {', '.join(candidates)}")
    return candidates


def parse_gatekeeper_json(raw_text: str):
    """安全解析 AI 回傳的 JSON，相容可能殘留的 Markdown 標記"""
    text = (raw_text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        return None
    try:
        obj = json.loads(match.group(0))
        if isinstance(obj, dict) and "should_push" in obj:
            return obj
    except Exception:
        return None
    return None


def evaluate_with_gemini(
    title: str,
    summary: str,
    tag: str,
    candidate_models: list,
    recent_events: list,
):
    """
    AI 守門員＋真偽／台灣適用性判定＋一句話摘要。
    回傳 dict:
      {
        "should_push": bool,
        "ai_failed": bool,
        "summary": str | None,
        "fingerprint": str,
        "reason": str,
        "model_meta": str,
      }
    """
    if not GEMINI_API_KEY:
        return {
            "should_push": True,
            "ai_failed": False,
            "summary": None,
            "fingerprint": "",
            "reason": "未設定 GEMINI_API_KEY，略過 AI 審查",
            "model_meta": "未設定 GEMINI_API_KEY",
        }

    clean_summary = strip_html(summary)[:900]
    recent_fps = [e.get("fp", "").strip() for e in recent_events if e.get("fp")]
    recent_block = "\n".join(f"- {fp}" for fp in recent_fps[-40:]) if recent_fps else "無"

    prompt = (
        "你是專為台灣常客服務的「旅遊 Bug 價與高價值哩程情報守門員兼精算師」。\n"
        "請先嚴格審查以下新聞是否值得推播至台灣旅客的 Discord，再決定放行（should_push: true）或攔截（should_push: false）。\n\n"
        "【嚴格攔截規則（符合以下任一條件，一律回傳 should_push: false）】\n"
        "1. 非旅遊誤抓：與機票、飯店、航空哩程、酒店會籍無關的新聞（例如 AI 科技、財經、軟體錯誤率等）。\n"
        "2. 缺乏台灣實用性：純美國／歐美當地信用卡活動（例如 Chase、Amex US、Bilt、Capital One 轉點加碼或福利調整）、歐美限定禮品卡／返利網（如 Rove、Instacart），或僅限歐美居民參與的冷門活動。\n"
        "3. 中國大陸籍航空排除：純粹關於中國大陸籍航空（國航、東航、南航、廈航、海航、川航、吉祥、春秋等）或需在中國大陸轉機的機票促銷。\n"
        "4. 無效或非即時情報：已經確定失效／下架、純盤點「歷年標錯價懶人包」、教學科普文、事後回顧新聞、多則無關雜訊拼湊的週報懶人包，或毫無實戰價值的空泛報導。\n"
        "5. 短時間重複事件：與下方「過去 72 小時已推播事件清單」屬於同一事件（例如不同媒體報導同一件標錯價、業者澄清或後續追蹤）。\n\n"
        f"【過去 72 小時已推播事件清單】\n{recent_block}\n\n"
        "【待審查情報】\n"
        f"分類：{tag}\n"
        f"標題：{title}\n"
        f"內文摘要：{clean_summary}\n\n"
        "【輸出規範】\n"
        "請嚴格只回傳合法 JSON（台灣繁體中文與台灣用語，絕對禁止簡體中文與中國大陸用語）：\n"
        "{\n"
        '  "should_push": true 或 false,\n'
        '  "reason": "15～30 字簡短說明放行或攔截原因",\n'
        '  "event_fingerprint": "若放行，用 10～20 字濃縮事件核心供 72 小時去重（例：達美歐美商務艙1400美元標錯價）；若攔截則留空字串",\n'
        '  "summary": "若放行，請固定用以下格式回傳（約 55～100 字）：【真偽與台灣適用性】真實有效／疑似系統烏龍／需外站出發（擇一簡述對台灣旅客的適用門檻）｜【一句話簡介】直接點出航司／飯店／折扣或改表重點與實戰建議；若攔截則留空字串"\n'
        "}"
    )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 2048,
            "responseMimeType": "application/json",
        },
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY,
    }

    last_err = "未知錯誤"
    for model in candidate_models:
        if model in FAILED_MODELS_THIS_RUN:
            continue

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=30)
            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates") or []
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts") or []
                    text_parts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
                    raw_out = " ".join(text_parts).strip()
                    parsed = parse_gatekeeper_json(raw_out)
                    if parsed is not None:
                        should_push = bool(parsed.get("should_push", False))
                        ai_summary = re.sub(r"\s+", " ", str(parsed.get("summary") or "")).strip(" 「」\"'")[:280]
                        fingerprint = re.sub(r"\s+", " ", str(parsed.get("event_fingerprint") or "")).strip()[:60]
                        reason = re.sub(r"\s+", " ", str(parsed.get("reason") or "")).strip()[:80]
                        return {
                            "should_push": should_push,
                            "ai_failed": False,
                            "summary": ai_summary or None,
                            "fingerprint": fingerprint,
                            "reason": reason or ("放行" if should_push else "AI 判定攔截"),
                            "model_meta": model,
                        }
                reason = f"{model}(回傳非合法JSON)"
                print(f"[WARN] {reason}")
                SKIPPED_MODEL_LOGS.append(reason)
                last_err = reason
            elif resp.status_code == 401:
                last_err = "API Key 無效 (HTTP 401)"
                break
            else:
                reason = f"{model}(HTTP {resp.status_code})"
                print(f"[WARN] 跳過 {reason}")
                FAILED_MODELS_THIS_RUN.add(model)
                SKIPPED_MODEL_LOGS.append(reason)
                last_err = reason
        except Exception as e:
            reason = f"{model}(逾時/連線異常)"
            print(f"[WARN] 跳過 {reason}: {e}")
            SKIPPED_MODEL_LOGS.append(reason)
            last_err = reason

    # 失敗改採 Fail-Closed：不硬推無 AI 總結的原文，交給下一輪排程重審
    print(f"[WARN] 所有 Gemini 模型皆失敗，暫不推播並保留下輪重試: {last_err}")
    return {
        "should_push": False,
        "ai_failed": True,
        "summary": None,
        "fingerprint": "",
        "reason": f"AI 暫時無法連線（{last_err}），本輪略過待重試",
        "model_meta": last_err,
    }


def has_keyword(text_lower: str, keywords: list) -> bool:
    for k in keywords:
        if len(k) <= 5 and k.isascii():
            if re.search(rf"\b{re.escape(k)}\b", text_lower):
                return True
        elif k in text_lower:
            return True
    return False


def is_asia_related(raw_text: str, text_lower: str) -> bool:
    if has_keyword(text_lower, ASIA_KEYWORDS):
        return True
    for code in ASIA_UPPER_CODES:
        if re.search(rf"\b{re.escape(code)}\b", raw_text):
            return True
    return False


def classify_entry(title: str, summary: str, mode: str):
    """回傳 (標籤, Discord 卡片顏色碼)，不符合條件則回傳 None"""
    raw_text = title if mode == "title_only" else f"{title} {summary}"
    t = raw_text.lower()
    title_lower = (title or "").lower().strip()

    if any(m in title_lower for m in EXPIRED_TITLE_MARKERS):
        return None

    if mode == "general_deals" and not has_keyword(t, TRAVEL_CONTEXT_KEYWORDS):
        return None

    is_asia = is_asia_related(raw_text, t)
    is_hotel_or_ota = has_keyword(t, HOTEL_CHAIN_AND_OTA_KEYWORDS)

    if has_keyword(t, OTA_CURRENCY_KEYWORDS) or (is_hotel_or_ota and has_keyword(t, BUG_KEYWORDS)):
        return ("🏨🚨 【OTA／飯店標錯價與匯率 Bug】", 15158332)  # 紅色

    if has_keyword(t, BUG_KEYWORDS):
        if is_asia:
            return ("🚨 【亞太 BUG 價警報】", 15158332)  # 紅色
        return ("⚠️ 【全球 BUG 價警報】", 15105570)      # 橘色

    if has_keyword(t, STATUS_KEYWORDS):
        return ("👑 【會籍配對／漏洞／規則】", 15844367)  # 金色

    if mode == "gnews":
        return None

    if has_keyword(t, MILES_POINTS_KEYWORDS):
        return ("💎 【哩程特賣／轉點／放票／改表】", 10181046)  # 紫色

    if mode == "gnews_tw":
        return None

    is_review = title_lower.startswith("review") or "trip report" in title_lower
    if is_asia and not is_review and has_keyword(t, SWEET_DEAL_KEYWORDS):
        return ("✈️ 【亞太機票／飯店甜價】", 3447003)  # 藍色

    return None


def build_embed(tag: str, color: int, source: str, title: str, link: str, summary: str, ai_summary: str = "") -> dict:
    clean_title = strip_html(title) or "無標題"
    clean_summary = strip_html(summary)
    if ai_summary:
        short_orig = clean_summary[:120] + ("..." if len(clean_summary) > 120 else "")
        desc = f"💡 **AI 查證與一句話總結：**\n{ai_summary}"
        if short_orig:
            desc += f"\n\n📝 原文摘錄：{short_orig}"
    else:
        snippet = clean_summary[:220] + ("..." if len(clean_summary) > 220 else "")
        desc = snippet if snippet else "點擊上方標題查看完整原文。"

    embed = {
        "author": {"name": f"{tag}｜{source}"},
        "title": clean_title[:250],
        "description": desc,
        "color": color,
    }
    if link and link.startswith("http"):
        embed["url"] = link
    return embed


def load_state():
    if not os.path.exists(SEEN_FILE):
        return True, [], set(), []

    with open(SEEN_FILE, "r", encoding="utf-8") as f:
        raw_data = json.load(f)

    if isinstance(raw_data, list):
        return False, raw_data, set(LEGACY_SOURCES), []

    now_ts = int(time.time())
    cutoff_ts = now_ts - EVENT_DEDUP_HOURS * 3600
    raw_events = raw_data.get("recent_events", [])
    valid_events = [
        e for e in raw_events
        if isinstance(e, dict) and e.get("fp") and int(e.get("ts", 0)) >= cutoff_ts
    ]

    return (
        False,
        raw_data.get("seen_ids", []),
        set(raw_data.get("initialized_sources", [])),
        valid_events,
    )


def save_state(seen_ids: list, initialized_sources: set, recent_events: list):
    now_ts = int(time.time())
    cutoff_ts = now_ts - EVENT_DEDUP_HOURS * 3600
    valid_events = [
        e for e in recent_events
        if isinstance(e, dict) and e.get("fp") and int(e.get("ts", 0)) >= cutoff_ts
    ][-80:]

    state_to_save = {
        "seen_ids": seen_ids[-6000:],
        "initialized_sources": sorted(initialized_sources),
        "recent_events": valid_events,
    }
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state_to_save, f, indent=2, ensure_ascii=False)
    return state_to_save


def main():
    if not WEBHOOK_URL:
        raise ValueError("找不到 DISCORD_WEBHOOK_URL，請檢查 GitHub Secrets 設定。")

    is_first_run, seen_ids, initialized_sources, recent_events = load_state()
    seen_set = set(seen_ids)

    matched_alerts = []
    new_source_samples = []
    manual_demo_item = None
    newly_initialized = []
    ok_sources = []
    failed_sources = []
    new_ids = []

    for source_name, url, mode in FEEDS:
        if "news.google.com" in url:
            time.sleep(1.0)

        try:
            resp = requests.get(url, headers=HEADERS, timeout=15)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            if not feed.entries:
                print(f"[WARN] {source_name} 回傳空內容，已跳過")
                failed_sources.append(source_name)
                continue
            ok_sources.append(f"{source_name}({len(feed.entries)})")
            print(f"[OK] {source_name}: 讀取 {len(feed.entries)} 篇文章")
        except Exception as e:
            print(f"[WARN] {source_name} 讀取失敗，已跳過: {e}")
            failed_sources.append(source_name)
            continue

        is_new_source = source_name not in initialized_sources

        for entry in feed.entries[:20]:
            # 硬性時間防線：超過 14 天的舊文章直接略過（不進 AI、不推播）
            pub_struct = entry.get("published_parsed") or entry.get("updated_parsed")
            if pub_struct:
                pub_ts = calendar.timegm(pub_struct)
                if (time.time() - pub_ts) > MAX_ARTICLE_AGE_DAYS * 86400:
                    continue

            raw_id = entry.get("id") or entry.get("link") or entry.get("title", "")
            entry_hash = hashlib.md5(raw_id.encode("utf-8")).hexdigest()

            title = entry.get("title", "無標題").strip()
            link = entry.get("link", "").strip()
            summary = entry.get("summary", "") or entry.get("description", "")

            if entry_hash in seen_set:
                if IS_MANUAL_RUN and manual_demo_item is None:
                    demo_res = classify_entry(title, summary, mode)
                    if demo_res:
                        tag, color = demo_res
                        manual_demo_item = (tag, color, source_name, title, link, summary, entry_hash)
                continue

            seen_set.add(entry_hash)
            new_ids.append(entry_hash)

            result = classify_entry(title, summary, mode)
            if result:
                tag, color = result
                item = (tag, color, source_name, title, link, summary, entry_hash)
                if is_first_run or is_new_source:
                    new_source_samples.append(item)
                else:
                    matched_alerts.append(item)

        if is_new_source:
            initialized_sources.add(source_name)
            newly_initialized.append(source_name)

    all_seen_ids = seen_ids + new_ids
    retry_hashes = set()

    # 僅在需要呼叫 AI 時才向 Google AI Studio 查詢模型清單
    need_ai = bool(matched_alerts) or is_first_run or bool(newly_initialized) or IS_MANUAL_RUN
    candidate_models = discover_gemini_models() if (need_ai and GEMINI_API_KEY) else []

    ai_status_text = "未設定 GEMINI_API_KEY（目前僅顯示原文摘錄）" if not GEMINI_API_KEY else "待命中情報時自動觸發"

    # 1. 正式審查並推播既有來源的新警報（單次上限 10 則，通過 AI 守門員才推播）
    pushed_count = 0
    blocked_logs = []
    print(f"初篩命中 {len(matched_alerts)} 則新情報，啟動 AI 守門員與 72 小時去重審查...")

    for tag, color, src, title, link, summary, entry_hash in matched_alerts[:15]:
        if pushed_count >= 10:
            break

        eval_res = evaluate_with_gemini(title, summary, tag, candidate_models, recent_events)
        if eval_res["summary"]:
            ai_status_text = f"守門員運作正常（模型：`{eval_res['model_meta']}`）"

        if not eval_res["should_push"]:
            if eval_res.get("ai_failed"):
                # 若是 API 限流／逾時，移出已讀清單讓下一輪排程自動重審
                retry_hashes.add(entry_hash)
            msg = f"🚫 [攔截] {title[:40]}...（{eval_res['reason']}）"
            print(msg)
            blocked_logs.append(f"• {title[:35]}（{eval_res['reason']}）")
            time.sleep(1.0)
            continue

        embed = build_embed(tag, color, src, title, link, summary, ai_summary=eval_res["summary"] or "")
        send_discord([embed])
        pushed_count += 1

        # 立即寫入去重清單，防止同一輪掃描的其他媒體重複推播
        fp = eval_res["fingerprint"] or strip_html(title)[:30]
        recent_events.append({"ts": int(time.time()), "fp": fp})
        print(f"✅ [放行推播] {title[:40]}...（指紋：{fp}）")
        time.sleep(2.0)

    # 將因 AI 暫時連線失敗而略過的文章 ID 移除，保留下輪重試
    if retry_hashes:
        all_seen_ids = [h for h in all_seen_ids if h not in retry_hashes]

    # 儲存最新狀態（含剛推播的 72 小時事件指紋）
    saved_state = save_state(all_seen_ids, initialized_sources, recent_events)

    # 2. 體檢卡片與手動測試回報
    if is_first_run or newly_initialized or IS_MANUAL_RUN:
        preview_items = new_source_samples[:2]
        if IS_MANUAL_RUN and not preview_items and not matched_alerts and manual_demo_item:
            preview_items = [manual_demo_item]

        preview_embeds = []
        for tag, color, src, title, link, summary, _ in preview_items:
            eval_res = evaluate_with_gemini(title, summary, tag, candidate_models, recent_events)
            if eval_res["model_meta"] and GEMINI_API_KEY and not eval_res.get("ai_failed"):
                ai_status_text = f"守門員運作正常（模型：`{eval_res['model_meta']}`）"
            elif GEMINI_API_KEY:
                ai_status_text = f"呼叫異常（{eval_res['model_meta']}）"

            verdict_prefix = (
                f"✅ 守門員判定：放行（{eval_res['reason']}）\n"
                if eval_res["should_push"]
                else f"🚫 守門員判定：正式排程將攔截（{eval_res['reason']}）\n"
            )
            demo_summary = verdict_prefix + (eval_res["summary"] or "（攔截項目不產出推播摘要）")
            preview_embeds.append(build_embed(tag, color, src, title, link, summary, ai_summary=demo_summary))
            time.sleep(1.5)

        desc_lines = [
            f"🛡️ **AI 守門員狀態：**{ai_status_text}",
            f"📡 **本次成功連線（{len(ok_sources)} / {len(FEEDS)} 個來源）：**\n" + ("、".join(ok_sources) if ok_sources else "無"),
            (
                f"🗂️ **網址去重：**{len(saved_state['seen_ids'])} 筆｜"
                f"**72h 事件記憶：**{len(saved_state['recent_events'])} 件\n"
                f"📊 **本次審查：**初篩 {len(matched_alerts)} 則 → ✅ 放行 {pushed_count} 則 / 🚫 攔截 {len(blocked_logs)} 則（含重試保留 {len(retry_hashes)} 則）"
            ),
        ]
        if candidate_models:
            desc_lines.append("🧠 **候選模型（聰明→輕量）：**\n" + " → ".join(candidate_models[:6]))
        if blocked_logs:
            desc_lines.append("🚫 **本次攔截紀錄：**\n" + "\n".join(blocked_logs[:5]))
        if SKIPPED_MODEL_LOGS:
            desc_lines.append("⏭️ **已自動跳過模型：**\n" + "、".join(SKIPPED_MODEL_LOGS[:6]))
        if newly_initialized:
            desc_lines.append("🆕 **本次新接入並建檔完成：**\n" + "、".join(newly_initialized))
        if failed_sources:
            desc_lines.append("⚠️ **本次連線失敗（已自動跳過）：**\n" + "、".join(failed_sources))

        title_text = "✅ 旅遊 Bug 雷達（含 AI 防線）升級完成" if (is_first_run or newly_initialized) else "🩺 旅遊 Bug 雷達（含 AI 防線）手動測試回報"
        status_embed = {
            "title": title_text,
            "description": "\n\n".join(desc_lines)[:3900],
            "color": 3066993,  # 綠色
        }
        send_discord([status_embed] + preview_embeds)
        print("狀態體檢卡片已發送至 Discord。")


if __name__ == "__main__":
    main()
