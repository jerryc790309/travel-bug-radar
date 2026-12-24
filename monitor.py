import hashlib
import json
import os
import re
import time
from urllib.parse import quote
import feedparser
import requests

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
SEEN_FILE = "seen_ids.json"
IS_MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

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


# 雲端穩抓的 29 個一手情報源：(來源名稱, RSS網址, 過濾模式)
# 模式說明：
#   standard      = 一般旅遊／常客情報站，走完整五色分類
#   title_only    = 僅依標題分類（避免 YouTube 說明欄固定文案造成誤報）
#   general_deals = 綜合省錢論壇／網站，須先確認含旅遊字詞才進分類（濾掉 3C 電商特價）
#   gnews         = 英文 Google News，嚴格鎖定 Bug／OTA／會籍
#   gnews_tw      = 繁中 Google News，鎖定 Bug／OTA／會籍／哩程改表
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
    # --- Trip+ 雙軌繞道（避開官網 Cloudflare 403） ---
    ("Trip+ 部落格 (GNews繞道)", gnews_rss("site:blog.tripplus.cc", lang="zh-TW"), "standard"),
    ("Trip+ YouTube 快訊", "https://www.youtube.com/feeds/videos.xml?channel_id=UC_8FORIWTUF6YcP_5LEgqFQ", "title_only"),
    # --- 新增 10 個常見歐美與亞太主力情報源 ---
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
    # --- Google News 繞道補位（全球錯誤票、OTA／五大集團漏洞與台灣新聞） ---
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

# 用於過濾綜合省錢網（如 Dan's Deals），確保只抓取旅遊／航空／飯店／訂房相關文章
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

# 1. 機票／飯店通用 Bug 價與系統標錯價關鍵字
BUG_KEYWORDS = [
    "error fare", "mistake fare", "bug fare", "fare mistake",
    "error rate", "mistake rate", "hotel error", "pricing error",
    "price error", "rate error", "price glitch", "rate glitch",
    "glitch", "glitches", "fat finger", "mispriced", "misprice",
    "fuel dump", "crazy cheap", "insane fare", "unbelievable price",
    "錯誤票", "標錯價", "bug價", "bug 價", "bug票", "bug 票",
    "神價", "系統錯誤", "漏油票", "破盤價"
]

# 2. OTA 訂房網匯率／幣別換算 Bug 專屬關鍵字
OTA_CURRENCY_KEYWORDS = [
    "currency glitch", "currency error", "wrong currency", "currency bug",
    "exchange rate error", "exchange rate glitch", "missing a zero",
    "missing zero", "ota glitch", "ota error", "booking.com glitch",
    "agoda glitch", "agoda error", "trip.com glitch", "expedia glitch",
    "匯率bug", "匯率 bug", "匯率錯誤", "匯率漏洞", "幣別錯誤", "少打一個零", "少一個零"
]

# 3. 飯店集團與 OTA 品牌識別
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

# 4. 航空／飯店會籍配對、快速挑戰、免住秒升漏洞與規則異動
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

# 5. 哩程／點數史低特賣、轉點加碼、大放票與改表貶值
MILES_POINTS_KEYWORDS = [
    "transfer bonus", "buy miles", "buy points", "purchase miles",
    "purchase points", "points sale", "miles sale", "100% bonus",
    "80% bonus", "75% bonus", "award space", "award availability",
    "wide open", "devaluation", "award chart", "promo awards",
    "轉點加碼", "哩程特賣", "點數特賣", "買哩程", "買點數", "賣分",
    "大放票", "放票", "改表", "貶值"
]

# 6. 台灣與東亞／東南亞外站出發與主力航空關鍵字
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

# 必須全大寫獨立出現的機場代碼（避免將 business 裡的 sin 誤判為新加坡）
ASIA_UPPER_CODES = ["SIN"]

# 7. 搭配亞太地區篩選的高價值機票／飯店促銷關鍵字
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
    "[expired]", "expired:", "expired -", "[dead]", "dead:", "[gone]", "tbt:"
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}


def strip_html(text: str) -> str:
    clean = re.sub(r"<[^>]+>", " ", text or "")
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def send_discord(embeds: list, content: str = ""):
    payload = {"embeds": embeds}
    if content:
        payload["content"] = content

    resp = requests.post(WEBHOOK_URL, json=payload, timeout=15)
    if not resp.ok:
        raise RuntimeError(f"Discord 推播失敗 ({resp.status_code}): {resp.text}")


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
    # title_only 模式只看標題（避免 YouTube 說明欄固定連結造成誤抓）
    raw_text = title if mode == "title_only" else f"{title} {summary}"
    t = raw_text.lower()
    title_lower = (title or "").lower().strip()

    if any(m in title_lower for m in EXPIRED_TITLE_MARKERS):
        return None

    # 綜合省錢網（如 Dan's Deals）必須包含旅遊／機票／飯店脈絡才放行
    if mode == "general_deals" and not has_keyword(t, TRAVEL_CONTEXT_KEYWORDS):
        return None

    is_asia = is_asia_related(raw_text, t)
    is_hotel_or_ota = has_keyword(t, HOTEL_CHAIN_AND_OTA_KEYWORDS)

    # 1. OTA 匯率錯價／飯店集團標錯價（最高優先）
    if has_keyword(t, OTA_CURRENCY_KEYWORDS) or (is_hotel_or_ota and has_keyword(t, BUG_KEYWORDS)):
        return ("🏨🚨 【OTA／飯店標錯價與匯率 Bug】", 15158332)  # 紅色

    # 2. 通用機票／旅遊 Bug 價
    if has_keyword(t, BUG_KEYWORDS):
        if is_asia:
            return ("🚨 【亞太 BUG 價警報】", 15158332)  # 紅色
        return ("⚠️ 【全球 BUG 價警報】", 15105570)      # 橘色

    # 3. 航空／飯店會籍配對、漏洞、規則變動
    if has_keyword(t, STATUS_KEYWORDS):
        return ("👑 【會籍配對／漏洞／規則】", 15844367)  # 金色

    # 英文 Google News 專抓 Bug 與會籍，未命中則跳過防雜訊
    if mode == "gnews":
        return None

    # 4. 哩程／點數史低特賣、轉點加碼、放票、改表
    if has_keyword(t, MILES_POINTS_KEYWORDS):
        return ("💎 【哩程特賣／轉點／放票／改表】", 10181046)  # 紫色

    # 繁中 Google News 到哩程改表／貶值為止，不抓一般旅遊促銷廣告
    if mode == "gnews_tw":
        return None

    # 5. 亞太機票／飯店促銷甜價（排除純開箱心得文）
    is_review = title_lower.startswith("review") or "trip report" in title_lower
    if is_asia and not is_review and has_keyword(t, SWEET_DEAL_KEYWORDS):
        return ("✈️ 【亞太機票／飯店甜價】", 3447003)  # 藍色

    return None


def build_embed(tag: str, color: int, source: str, title: str, link: str, summary: str) -> dict:
    clean_summary = strip_html(summary)
    snippet = clean_summary[:220]
    if len(clean_summary) > 220:
        snippet += "..."

    embed = {
        "author": {"name": f"{tag}｜{source}"},
        "title": (title or "無標題")[:250],
        "description": snippet if snippet else "點擊上方標題查看完整原文。",
        "color": color,
    }
    if link and link.startswith("http"):
        embed["url"] = link
    return embed


def load_state():
    if not os.path.exists(SEEN_FILE):
        return True, [], set()

    with open(SEEN_FILE, "r", encoding="utf-8") as f:
        raw_data = json.load(f)

    if isinstance(raw_data, list):
        return False, raw_data, set(LEGACY_SOURCES)

    return False, raw_data.get("seen_ids", []), set(raw_data.get("initialized_sources", []))


def main():
    if not WEBHOOK_URL:
        raise ValueError("找不到 DISCORD_WEBHOOK_URL，請檢查 GitHub Secrets 設定。")

    is_first_run, seen_ids, initialized_sources = load_state()
    seen_set = set(seen_ids)

    matched_alerts = []
    new_source_samples = []
    newly_initialized = []
    ok_sources = []
    failed_sources = []
    new_ids = []

    for source_name, url, mode in FEEDS:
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
            raw_id = entry.get("id") or entry.get("link") or entry.get("title", "")
            entry_hash = hashlib.md5(raw_id.encode("utf-8")).hexdigest()

            if entry_hash in seen_set:
                continue

            seen_set.add(entry_hash)
            new_ids.append(entry_hash)

            title = entry.get("title", "無標題").strip()
            link = entry.get("link", "").strip()
            summary = entry.get("summary", "") or entry.get("description", "")

            result = classify_entry(title, summary, mode)
            if result:
                tag, color = result
                item = (tag, color, source_name, title, link, summary)
                if is_first_run or is_new_source:
                    new_source_samples.append(item)
                else:
                    matched_alerts.append(item)

        if is_new_source:
            initialized_sources.add(source_name)
            newly_initialized.append(source_name)

    state_to_save = {
        "seen_ids": (seen_ids + new_ids)[-6000:],
        "initialized_sources": sorted(initialized_sources),
    }
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state_to_save, f, indent=2, ensure_ascii=False)

    # 首次啟動、有新來源上線、或使用者手動按 Run workflow 時，必定發送綠色體檢卡片
    if is_first_run or newly_initialized or IS_MANUAL_RUN:
        desc_lines = [
            f"📡 **本次成功連線（{len(ok_sources)} / {len(FEEDS)} 個來源）：**\n" + ("、".join(ok_sources) if ok_sources else "無"),
            f"🗂️ **累積去重紀錄：**{len(state_to_save['seen_ids'])} 筆｜**本次新命中警報：**{len(matched_alerts)} 則",
        ]
        if newly_initialized:
            desc_lines.append("🆕 **本次新接入並建檔完成：**\n" + "、".join(newly_initialized))
        if failed_sources:
            desc_lines.append("⚠️ **本次連線失敗（已自動跳過）：**\n" + "、".join(failed_sources))

        title_text = "✅ 旅遊 Bug 雷達升級與體檢完成" if (is_first_run or newly_initialized) else "🩺 旅遊 Bug 雷達手動測試回報"
        status_embed = {
            "title": title_text,
            "description": "\n\n".join(desc_lines),
            "color": 3066993,  # 綠色
        }
        embeds = [status_embed]
        for tag, color, src, title, link, summary in new_source_samples[:2]:
            embeds.append(build_embed(tag, color, src, title, link, summary))

        send_discord(embeds)
        print("狀態體檢卡片已發送至 Discord。")

    # 正式推播既有來源的新警報（單次上限 10 則）
    print(f"本次命中 {len(matched_alerts)} 則新情報。")
    for tag, color, src, title, link, summary in matched_alerts[:10]:
        embed = build_embed(tag, color, src, title, link, summary)
        send_discord([embed])
        time.sleep(1.5)


if __name__ == "__main__":
    main()
