import hashlib
import json
import os
import re
import time
import feedparser
import requests

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
SEEN_FILE = "seen_ids.json"

# 舊版已初始化過的來源名稱（確保從舊版 seen_ids.json 無痛升級、不洗版）
LEGACY_SOURCES = [
    "Secret Flying",
    "Travel-Dealz",
    "Fly4free",
    "LoyaltyLobby",
    "One Mile at a Time",
    "Frequent Miler",
    "Head for Points",
    "美卡指南",
    "Reddit ErrorFares",
    "Reddit FlightDeals",
]

# 一手情報 RSS 清單：(來源名稱, RSS網址, 過濾模式)
# 模式說明：
#   standard     = 一般情報站，走完整五色分類
#   ft_hotel     = FlyerTalk 飯店神價／Bug 專版，濾掉過期文後直推
#   ft_flight    = FlyerTalk 機票神價專版，推全球 Bug 票＋亞太特價票
#   chain_strict = 飯店集團 Reddit 專版，嚴格鎖定標錯價／點數異常跳水／會籍漏洞
FEEDS = [
    # --- 原有 10 大機票／常客情報站 ---
    ("Secret Flying", "https://www.secretflying.com/feed/", "standard"),
    ("Travel-Dealz", "https://travel-dealz.com/feed/", "standard"),
    ("Fly4free", "https://www.fly4free.com/feed/", "standard"),
    ("LoyaltyLobby", "https://loyaltylobby.com/feed/", "standard"),
    ("One Mile at a Time", "https://onemileatatime.com/feed/", "standard"),
    ("Frequent Miler", "https://frequentmiler.com/feed/", "standard"),
    ("Head for Points", "https://www.headforpoints.com/feed/", "standard"),
    ("美卡指南", "https://www.uscreditcardguide.com/feed/", "standard"),
    ("Reddit ErrorFares", "https://www.reddit.com/r/errorfares/new/.rss", "standard"),
    ("Reddit FlightDeals", "https://www.reddit.com/r/flightdeals/new/.rss", "standard"),
    # --- 新增：FlyerTalk 全球飯店與機票一手神價專版 ---
    ("FlyerTalk Hotel Deals", "https://www.flyertalk.com/forum/external.php?type=RSS2&forumids=607", "ft_hotel"),
    ("FlyerTalk Premium Fares", "https://www.flyertalk.com/forum/external.php?type=RSS2&forumids=740", "ft_flight"),
    ("FlyerTalk Mileage Runs", "https://www.flyertalk.com/forum/external.php?type=RSS2&forumids=372", "ft_flight"),
    # --- 新增：各大飯店集團與點數常客 Reddit（嚴格 Bug 鎖定，避免客訴洗版） ---
    ("Reddit IHG", "https://www.reddit.com/r/ihghotelsresorts/new/.rss", "chain_strict"),
    ("Reddit Marriott", "https://www.reddit.com/r/marriott/new/.rss", "chain_strict"),
    ("Reddit Hilton", "https://www.reddit.com/r/Hilton/new/.rss", "chain_strict"),
    ("Reddit Hyatt", "https://www.reddit.com/r/hyatt/new/.rss", "chain_strict"),
    ("Reddit AwardTravel", "https://www.reddit.com/r/awardtravel/new/.rss", "chain_strict"),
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
    "匯率bug", "匯率 bug", "匯率錯誤", "幣別錯誤", "少打一個零", "少一個零"
]

# 3. 飯店集團與 OTA 品牌識別（用於判定是否為飯店／訂房網標的）
HOTEL_CHAIN_AND_OTA_KEYWORDS = [
    # OTA 訂房網
    "booking.com", "agoda", "trip.com", "expedia", "hotels.com",
    "priceline", "klook", "kkday", "rakuten travel", "jalan", "訂房網",
    # 五大飯店集團與旗下高階品牌
    "ihg", "intercontinental", "kimpton", "regent", "six senses", "indigo", "holiday inn",
    "marriott", "bonvoy", "ritz-carlton", "ritz carlton", "st. regis", "jw marriott",
    "w hotel", "edition hotel", "sheraton", "westin", "le meridien", "courtyard",
    "hilton", "waldorf astoria", "conrad", "lxr", "curio", "doubletree", "canopy",
    "hyatt", "park hyatt", "grand hyatt", "andaz", "alila", "thompson", "slh",
    "accor", "fairmont", "sofitel", "raffles", "banyan tree", "pullman", "novotel",
    "radisson", "gha", "discovery", "wyndham", "choice hotels", "choice privileges",
    "萬豪", "希爾頓", "洲際", "凱悅", "雅高", "麗笙"
]

# 4. 集團專版「嚴格 Bug 鎖定」關鍵字（專抓集團標錯價、動態點數異常跳水、BRG 與會籍漏洞）
STRICT_HOTEL_BUG_KEYWORDS = [
    "error rate", "mistake rate", "pricing error", "price error", "rate error",
    "price glitch", "rate glitch", "booking glitch", "website glitch", "app glitch",
    "currency glitch", "currency error", "wrong currency", "missing a zero",
    "fat finger", "mispriced", "misprice", "points drop", "points glitch",
    "award glitch", "0 points", "massive drop", "dropped overnight",
    "status match", "tier match", "fast track", "loophole",
    "instant vip", "instant platinum", "instant gold", "instant diamond",
    "instant titanium", "instant globalist", "best rate guarantee", "brg"
]

# 5. 航空／飯店會籍配對、快速挑戰、免住秒升漏洞與規則異動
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
    "臻享卡", "會籍配對", "會籍挑戰", "會籍漏洞",
    "免費會籍", "秒升", "保級", "白金挑戰", "鑽石挑戰",
    "環球客挑戰", "雙倍房晚", "房晚疊加", "規則調整", "會籍規則"
]

#
