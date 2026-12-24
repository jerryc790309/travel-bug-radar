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

# 6. 哩程／點數史低特賣、轉點加碼、大放票與改表貶值
MILES_POINTS_KEYWORDS = [
    "transfer bonus", "buy miles", "buy points", "purchase miles",
    "purchase points", "points sale", "miles sale", "100% bonus",
    "80% bonus", "75% bonus", "award space", "award availability",
    "wide open", "devaluation", "award chart", "promo awards",
    "轉點加碼", "哩程特賣", "點數特賣", "買哩程", "買點數", "賣分",
    "大放票", "放票", "改表", "貶值"
]

# 7. 台灣與東亞／東南亞外站出發與主力航空關鍵字
ASIA_KEYWORDS = [
    # 台灣
    "taipei", "tpe", "taoyuan", "kaohsiung", "khh", "taichung", "rmq", "taiwan",
    "台灣", "台北", "桃園", "高雄", "台中",
    # 日本
    "tokyo", "nrt", "hnd", "osaka", "kix", "kyoto", "nagoya", "fukuoka", "fuk",
    "sapporo", "cts", "hokkaido", "okinawa", "oka", "sendai", "sdj", "hiroshima",
    "japan", "japanese", "日本", "東京", "大阪", "京都", "名古屋", "福岡", "札幌", "北海道", "沖繩", "仙台",
    # 韓國
    "seoul", "icn", "gmp", "busan", "jeju", "cju", "korea", "korean",
    "韓國", "首爾", "釜山", "濟州",
    # 港澳與周邊轉機外站
    "hong kong", "hkg", "macau", "mfm", "shanghai", "pvg", "beijing", "pek",
    "shenzhen", "szx", "guangzhou", "香港", "澳門", "上海", "深圳", "廣州",
    # 東南亞
    "bangkok", "bkk", "phuket", "hkt", "chiang mai", "cnx", "thailand",
    "singapore", "kuala lumpur", "kul", "malaysia", "manila", "mnl", "cebu", "ceb", "philippines",
    "ho chi minh", "sgn", "hanoi", "da nang", "vietnam",
    "jakarta", "cgk", "bali", "dps", "indonesia",
    "曼谷", "普吉", "清邁", "泰國", "新加坡", "吉隆坡", "馬來西亞",
    "馬尼拉", "宿霧", "胡志明", "河內", "峴港", "越南", "雅加達", "峇里島",
    # 亞太泛稱與主力航空
    "asia", "asian", "eva air", "starlux", "china airlines", "jal", "japan airlines",
    "ana", "all nippon", "cathay pacific", "singapore airlines", "korean air",
    "asiana", "thai airways", "zipair",
    "亞太", "亞洲", "長榮", "星宇", "華航", "日航", "全日空", "國泰", "新航"
]

# 必須為全大寫獨立出現的機場代碼（避免將英文單字 sin 誤判為新加坡）
ASIA_UPPER_CODES = ["SIN"]

# 8. 搭配亞太地區篩選的高價值機票／飯店促銷關鍵字
SWEET_DEAL_KEYWORDS = [
    "business class", "first class", "premium economy", "lie-flat", "flat bed",
    "companion fare", "2-for-1", "two for one", "open jaw",
    "flash sale", "mega sale", "travel tuesday", "black friday",
    "40% off", "50% off", "60% off", "70% off", "80% off",
    "3rd night free", "4th night free", "stay 2 get 1",
    "stay 3 pay 2", "stay 4 pay 3", "hotel deal", "hotel sale",
    "商務艙", "頭等艙", "豪經艙", "外站", "開口票", "限時特賣", "閃促",
    "大促", "促銷", "特賣", "免房", "住二送一", "住三付二", "住四付三"
]

# 論壇已失效或公告置頂貼文排除字詞
EXPIRED_TITLE_MARKERS = [
    "[expired]", "expired:", "expired -", "[dead]", "dead:", "[gone]",
    "read me", "sticky", "tbt:"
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
        # 5 碼以內的純英文單字／機場代碼（如 tpe, ihg, accor, hyatt）必須獨立成字，避免誤抓長單字內部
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
    raw_text = f"{title} {summary}"
    t = raw_text.lower()
    title_lower = (title or "").lower().strip()

    # 排除論壇已失效、置頂公告或懷舊文
    if any(m in title_lower for m in EXPIRED_TITLE_MARKERS):
        return None

    is_asia = is_asia_related(raw_text, t)
    is_hotel_or_ota = has_keyword(t, HOTEL_CHAIN_AND_OTA_KEYWORDS)

    # 模式 A：FlyerTalk 飯店神價專版（極低雜訊，幾乎全為標錯價／神價／BRG）
    if mode == "ft_hotel":
        if has_keyword(t, BUG_KEYWORDS) or has_keyword(t, OTA_CURRENCY_KEYWORDS):
            return ("🏨🚨 【飯店標錯價／匯率 Bug（FT一手）】", 15158332)  # 紅色
        if is_asia:
            return ("🏨🔥 【亞太飯店神價（FT一手）】", 15158332)          # 紅色
        return ("🏨 【全球飯店神價／BRG（FT一手）】", 15105570)           # 橘色

    # 模式 B：FlyerTalk 機票專版（推全球 Bug 票＋亞太高艙等／哩程票）
    if mode == "ft_flight":
        if has_keyword(t, BUG_KEYWORDS):
            if is_asia:
                return ("🚨 【亞太 BUG 機票（FT一手）】", 15158332)
            return ("⚠️ 【全球 BUG 機票（FT一手）】", 15105570)
        if is_asia:
            return ("✈️ 【亞太商務艙／哩程票（FT一手）】", 3447003)
        return None

    # 模式 C：飯店集團 Reddit 專版（嚴格 Bug 鎖定，濾掉客訴與日常問答）
    if mode == "chain_strict":
        if not has_keyword(t, STRICT_HOTEL_BUG_KEYWORDS):
            return None
        if has_keyword(t, STATUS_KEYWORDS):
            return ("👑 【集團會籍漏洞／配對】", 15844367)               # 金色
        return ("🏨🚨 【集團飯店 Bug／點數跳水／BRG】", 15158332)         # 紅色

    # 模式 D：一般情報站（standard 完整五色分類）
    if has_keyword(t, OTA_CURRENCY_KEYWORDS) or (is_hotel_or_ota and has_keyword(t, BUG_KEYWORDS)):
        return ("🏨🚨 【OTA／飯店標錯價與匯率 Bug】", 15158332)           # 紅色

    if has_keyword(t, BUG_KEYWORDS):
        if is_asia:
            return ("🚨 【亞太 BUG 價警報】", 15158332)                  # 紅色
        return ("⚠️ 【全球 BUG 價警報】", 15105570)                      # 橘色

    if has_keyword(t, STATUS_KEYWORDS):
        return ("👑 【會籍配對／漏洞／規則】", 15844367)                  # 金色

    if has_keyword(t, MILES_POINTS_KEYWORDS):
        return ("💎 【哩程特賣／轉點／放票／改表】", 10181046)            # 紫色

    # 排除純飛行／飯店開箱心得文，只抓亞太機票與飯店促銷甜價
    is_review = title_lower.startswith("review") or "trip report" in title_lower
    if is_asia and not is_review and has_keyword(t, SWEET_DEAL_KEYWORDS):
        return ("✈️ 【亞太機票／飯店甜價】", 3447003)                    # 藍色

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

    # 相容舊版純清單格式，自動升級為含已初始化來源的新格式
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
    failed_sources = []
    new_ids = []

    for source_name, url, mode in FEEDS:
        # 對 Reddit 來源加入短暫間隔，避免短時間內連續請求被限流
        if "reddit.com" in url:
            time.sleep(1.5)

        try:
            resp = requests.get(url, headers=HEADERS, timeout=15)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            if not feed.entries:
                print(f"[WARN] {source_name} 回傳空內容，已跳過")
                failed_sources.append(source_name)
                continue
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

    # 儲存去重紀錄（保留最新 4000 筆，避免慢速專版舊文被重複推播）
    state_to_save = {
        "seen_ids": (seen_ids + new_ids)[-4000:],
        "initialized_sources": sorted(initialized_sources),
    }
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state_to_save, f, indent=2, ensure_ascii=False)

    # 若為首次啟動或剛接入新監控來源，發送一張綠色升級確認卡（不洗版舊文）
    if is_first_run or newly_initialized:
        ok_text = "、".join(newly_initialized) if newly_initialized else "無"
        desc_lines = [
            f"📦 **已成功接入並完成基準建檔：**\n{ok_text}",
            f"🗂️ 目前共追蹤 **{len(initialized_sources)}** 個情報源、累積 **{len(state_to_save['seen_ids'])}** 筆去重紀錄。",
        ]
        if failed_sources:
            desc_lines.append(
                f"⚠️ **本次連線受限（系統會自動重試，不影響其他來源）：**\n{'、'.join(failed_sources)}"
            )

        status_embed = {
            "title": "✅ 旅遊 Bug 雷達升級完成（OTA＋五大飯店集團已上線）",
            "description": "\n\n".join(desc_lines),
            "color": 3066993,  # 綠色
        }
        embeds = [status_embed]
        for tag, color, src, title, link, summary in new_source_samples[:2]:
            embeds.append(build_embed(tag, color, src, title, link, summary))

        send_discord(embeds)
        print("升級確認卡片已發送至 Discord。")

    # 正式推播既有來源的新發現警報（單次上限 10 則）
    print(f"本次命中 {len(matched_alerts)} 則新情報。")
    for tag, color, src, title, link, summary in matched_alerts[:10]:
        embed = build_embed(tag, color, src, title, link, summary)
        send_discord([embed])
        time.sleep(1.5)


if __name__ == "__main__":
    main()
