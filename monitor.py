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

# 1. Bug 票 / 錯誤票關鍵字
BUG_KEYWORDS = [
    "error fare", "mistake fare", "bug fare", "glitch",
    "錯誤票", "bug價", "bug 價", "神價"
]

# 2. 航空／飯店會籍漏洞、配對、規則變動關鍵字
STATUS_KEYWORDS = [
    "status match", "fast track", "instant vip", "instant platinum",
    "instant gold", "loophole", "radisson vip", "avolta", "match to",
    "accor all plus", "臻享卡", "會籍配對", "會籍匹配", "會籍挑戰",
    "秒升", "保級漏洞", "白金挑戰", "鑽石挑戰"
]

# 3. 台灣與東亞／東南亞外站出發關鍵字
ASIA_KEYWORDS = [
    "taipei", "tpe", "taiwan", "tokyo", "nrt", "hnd", "osaka", "kix",
    "japan", "seoul", "icn", "jeju", "cju", "korea", "hong kong", "hkg",
    "bangkok", "bkk", "thailand", "singapore", "sin", "manila", "mnl",
    "kuala lumpur", "kul", "asia", "台灣", "台北", "東京", "大阪",
    "首爾", "濟州", "香港", "曼谷", "新加坡"
]

# 4. 搭配亞太地區篩選的高價值特價關鍵字
SWEET_DEAL_KEYWORDS = [
    "business class", "first class", "flash sale", "50% off",
    "60% off", "70% off", "商務艙", "頭等艙", "促銷", "特賣"
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; TravelBugRadar/1.0; +https://github.com/)"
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


def classify_entry(text: str):
    """回傳 (標籤, Discord 卡片顏色碼)，不符合則回傳 None"""
    t = text.lower()
    is_asia = any(k in t for k in ASIA_KEYWORDS)

    if any(k in t for k in BUG_KEYWORDS):
        if is_asia:
            return ("🚨 【亞太 BUG 價警報】", 15158332)  # 紅色
        return ("⚠️ 【全球 BUG 價警報】", 15105570)      # 橘色

    if any(k in t for k in STATUS_KEYWORDS):
        return ("👑 【會籍配對／漏洞／規則】", 15844367)  # 金色

    if is_asia and any(k in t for k in SWEET_DEAL_KEYWORDS):
        return ("✈️ 【亞太高 CP 值甜價】", 3447003)      # 藍色

    return None


def build_embed(tag: str, color: int, source: str, title: str, link: str, summary: str) -> dict:
    snippet = strip_html(summary)[:220]
    if len(strip_html(summary)) > 220:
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


def main():
    if not WEBHOOK_URL:
        raise ValueError("找不到 DISCORD_WEBHOOK_URL，請檢查 GitHub Secrets 設定。")

    is_first_run = not os.path.exists(SEEN_FILE)
    if is_first_run:
        seen_ids = []
    else:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            seen_ids = json.load(f)

    seen_set = set(seen_ids)
    matched_alerts = []
    new_ids = []

    for source_name, url in FEEDS:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=15)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            print(f"[OK] {source_name}: 讀取 {len(feed.entries)} 篇文章")
        except Exception as e:
            print(f"[WARN] {source_name} 讀取失敗，已跳過: {e}")
            continue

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

            result = classify_entry(f"{title} {summary}")
            if result:
                tag, color = result
                matched_alerts.append((tag, color, source_name, title, link, summary))

    # 儲存去重紀錄（保留最新 2000 筆）
    updated_seen = (seen_ids + new_ids)[-2000:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(updated_seen, f, indent=2)

    if is_first_run:
        welcome_embed = {
            "title": "✅ 旅遊 Bug 雷達部署成功！",
            "description": (
                f"已建立 **{len(updated_seen)}** 筆基準文章紀錄，避免舊訊洗版。\n"
                "接下來只要歐美／亞洲情報源發布新的 Bug 票或會籍漏洞，就會自動推播到這裡。"
            ),
            "color": 3066993,  # 綠色
        }
        embeds = [welcome_embed]
        for tag, color, src, title, link, summary in matched_alerts[:2]:
            embeds.append(build_embed(tag, color, src, title, link, summary))

        send_discord(embeds)
        print("首次啟動測試卡片已發送至 Discord。")
        return

    print(f"本次命中 {len(matched_alerts)} 則新情報。")
    for tag, color, src, title, link, summary in matched_alerts[:10]:
        embed = build_embed(tag, color, src, title, link, summary)
        send_discord([embed])
        time.sleep(1.5)


if __name__ == "__main__":
    main()
