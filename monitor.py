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
