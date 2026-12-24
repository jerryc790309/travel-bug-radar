import hashlib
import json
import os
import re
import time
import feedparser
import requests

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
SEEN_FILE = "seen_ids.json"

# 一手情報 RSS 清單
FEEDS = [
    ("Secret Flying", "https://www.secretflying.com/feed/"),
    ("Travel-Dealz", "https://travel-dealz.com/feed/"),
    ("Fly4free", "https://www.fly4free.com/feed/"),
    ("LoyaltyLobby", "https://loyaltylobby.com/feed/"),
    ("One Mile at a Time", "https://onemileatatime.com/feed/"),
    ("Frequent Miler", "https://frequentmiler.com/feed/"),
    ("Head for Points", "https://www.headforpoints.com/feed/"),
    ("美卡指南", "https://www.uscreditcardguide.com/feed/"),
    ("Reddit ErrorFares", "https://www.reddit.com/r/errorfares/new/.rss"),
    ("Reddit FlightDeals", "https://www.reddit.com/r/flightdeals/new/.rss"),
]

# 1. 機票／飯店 Bug 價與系統標錯價關鍵字（最高優先：紅／橘色卡片）
BUG_KEYWORDS = [
    "error fare", "mistake fare", "bug fare", "fare mistake",
    "error rate", "mistake rate", "hotel error", "pricing error",
    "price glitch", "glitch", "fat finger", "mispriced",
    "fuel dump", "crazy cheap", "insane fare", "unbelievable price",
    "錯誤票", "標錯價", "bug價", "bug 價", "bug票", "bug 票",
    "神價", "系統錯誤", "漏油票", "破盤價"
]

# 2. 航空／飯店會籍配對、快速挑戰、免住秒升漏洞與規則異動（金色卡片）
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

# 3. 哩程／點數史低特賣、轉點加碼、大放票與改表貶值（紫色卡片）
MILES_POINTS_KEYWORDS = [
    "transfer bonus", "buy miles", "buy points", "purchase miles",
    "purchase points", "points sale", "miles sale", "100% bonus",
    "80% bonus", "75% bonus", "award space", "award availability",
    "wide open", "devaluation", "award chart", "promo awards",
    "轉點加碼", "哩程特賣", "點數特賣", "買哩程", "買點數", "賣分",
