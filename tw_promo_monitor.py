import hashlib
import html
import json
import os
import re
import time
from urllib.parse import quote, urljoin
import feedparser
import requests

WEBHOOK_URL = os.environ.get("DISCORD_TW_PROMO_WEBHOOK_URL", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
SEEN_FILE = "tw_promo_seen.json"
IS_MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

FALLBACK_GEMINI_MODELS = [
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
]

EXCLUDED_MODEL_KEYWORDS = (
    "embedding", "imagen", "veo", "tts", "audio", "image", "live",
    "vision", "aqa", "robotics", "computer-use", "deep-research",
    "nano", "learnlm", "customtools", "gemma"
)

FAILED_MODELS_THIS_RUN = set()


def gnews_rss(query: str) -> str:
    return f"https://news.google.com/rss/search?q={quote(query)}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"


# ==============================================================================
# 第一層：航司官網促銷頁直連（輕量抓取，遇 403 自動跳過由下方繞道補位）
# ==============================================================================
OFFICIAL_PROMO_PAGES = [
    ("長榮航空官網促銷", "https://www.evaair.com/zh-tw/plan-and-book/special-offers/"),
    ("星宇航空官網優惠", "https://www.starlux-airlines.com/zh-TW/about-us/media-center/news"),
    ("台灣虎航官網促銷", "https://www.tigerairtw.com/zh-tw/ready-to-go/promotions"),
    ("樂桃航空官網促銷", "https://www.flypeach.com/tw/um/specials/sale/sale"),
]

# ==============================================================================
# 第二層：台灣出發全航司（排除中國籍）分區促銷與官網繞道（共 9 組）
# ==============================================================================
PROMO_FEEDS = [
    # 1. 國籍航空全線
    (
        "國籍航空促銷與線上旅展",
        gnews_rss('(長榮航空 OR 星宇航空 OR 中華航空 OR 華航 OR 台灣虎航 OR 華信航空 OR 立榮航空) (線上旅展 OR 旅展 OR 促銷 OR 特價 OR 優惠價 OR 限時 OR 折扣碼 OR 降價 OR 開賣) (機票 OR 航線 OR 航點) when:3d'),
    ),
    # 2. 日籍航空
    (
        "日籍航空台灣出發促銷",
        gnews_rss('(日本航空 OR JAL OR 全日空 OR ANA OR 樂桃航空 OR 捷星日本) (台灣出發 OR 台北出發 OR 高雄出發 OR 促銷 OR 特價 OR 旅展 OR 限時 OR 降價) (機票 OR 含稅 OR 未稅) when:4d'),
    ),
    # 3. 韓籍航空
    (
        "韓籍航空台灣出發促銷",
        gnews_rss('(大韓航空 OR 韓亞航空 OR 濟州航空 OR 真航空 OR 德威航空 OR 釜山航空 OR 易斯達航空 OR 可依航空 OR 普萊米婭航空) (台灣 OR 台北 OR 高雄 OR 台中) (促銷 OR 特價 OR 開賣 OR 限時 OR 單程 OR 來回) when:4d'),
    ),
    # 4. 東南亞（星、馬、汶萊）
    (
        "星馬汶萊航空台灣促銷",
        gnews_rss('(新加坡航空 OR 新航 OR 酷航 OR 馬來西亞航空 OR 馬航 OR 亞洲航空 OR AirAsia OR 峇迪航空 OR 皇家汶萊航空) (台灣 OR 台北 OR 高雄) (促銷 OR 特價 OR 旅展 OR 限時 OR 降價 OR 開賣) when:4d'),
    ),
    # 5. 東南亞（泰、越、菲）
    (
        "泰越菲航空台灣促銷",
        gnews_rss('(泰國航空 OR 泰亞航 OR 泰獅航 OR 泰越捷 OR 越南航空 OR 越捷航空 OR 菲律賓航空 OR 宿霧太平洋 OR 菲亞航) (台灣 OR 台北 OR 高雄 OR 台中) (促銷 OR 特價 OR 限時 OR 單程 OR 來回 OR 0元) when:4d'),
    ),
    # 6. 中東與歐洲籍航空
    (
        "中東歐洲航空台灣促銷",
        gnews_rss('(阿聯酋航空 OR 阿提哈德航空 OR 土耳其航空 OR 荷蘭皇家航空 OR KLM OR 卡達航空 OR 法國航空 OR 芬蘭航空 OR 漢莎航空) (台灣出發 OR 台北出發 OR 歐洲機票 OR 促銷 OR 降價 OR 特價 OR 旅展) when:5d'),
    ),
    # 7. 北美與紐澳籍航空
    (
        "北美紐澳航空台灣促銷",
        gnews_rss('(聯合航空 OR 達美航空 OR 紐西蘭航空 OR 加拿大航空 OR 澳洲航空) (台灣出發 OR 台北出發 OR 美洲機票 OR 紐澳機票 OR 促銷 OR 降價 OR 特價) when:5d'),
    ),
    # 8. 各大航司官網 site: 繞道
    (
        "航司官網活動 (GNews繞道)",
        gnews_rss('(site:evaair.com OR site:starlux-airlines.com OR site:china-airlines.com OR site:tigerairtw.com OR site:emirates.com OR site:etihad.com OR site:singaporeair.com OR site:turkishairlines.com OR site:jal.co.jp OR site:ana.co.jp OR site:united.com) (促銷 OR 優惠 OR 旅展 OR 特價 OR 折扣 OR sale OR offer) when:7d'),
    ),
    # 9. 全航線總撈（不限航司，抓台灣出發旅展、佳節特賣與不定期大降價）
    (
        "台灣出發全航線旅展與大降價",
        gnews_rss('(台北出發 OR 台灣出發 OR 桃園出發 OR 高雄出發 OR 台中出發) (機票促銷 OR 機票特價 OR 線上旅展 OR 歐洲機票 OR 日本機票 OR 機票降價) (含稅 OR 來回 OR 限時 OR 開賣) when:3d'),
    ),
]

# ==============================================================================
# 嚴格黑名單：全面排除中國籍航空與中國大陸轉機點
# ==============================================================================
EXCLUDED_CHINA_KEYWORDS = [
    # 中國大陸籍航空公司（中文＋英文）
    "中國國際航空", "國航", "air china",
    "中國東方航空", "東方航空", "東航", "china eastern",
    "中國南方航空", "南方航空", "南航", "china southern",
    "廈門航空", "廈航", "xiamen air", "xiamenair",
    "海南航空", "海航", "hainan airlines",
    "四川航空", "川航", "sichuan airlines",
    "吉祥航空", "juneyao",
    "春秋航空", "spring airlines",
    "山東航空", "shandong airlines",
    "深圳航空", "shenzhen airlines",
    "上海航空", "shanghai airlines",
    "中國聯合航空", "中國聯航", "china united airlines",
    "首都航空", "beijing capital airlines",
    "天津航空", "tianjin airlines",
    "祥鵬航空", "lucky air",
    "奧凱航空", "okay airways",
    "成都航空", "chengdu airlines",
    "長龍航空", "loong air",
    "河北航空", "九元航空", "瑞麗航空", "陸籍航空", "中籍航空",
    # 中國大陸轉機點
    "上海轉機", "北京轉機", "廣州轉機", "廈門轉機", "深圳轉機",
    "成都轉機", "重慶轉機", "杭州轉機", "南京轉機", "武漢轉機",
    "福州轉機", "青島轉機", "西安轉機", "昆明轉機", "天津轉機",
    "浦東轉機", "大興轉機", "白雲轉機", "天府轉機",
    "中國轉機", "大陸轉機", "經中國", "經大陸",
    # 若也想一併排除港澳轉機與港澳籍航空，將以下兩行前面的 # 號刪除即可：
    # "國泰航空", "香港快運", "香港航空", "大灣區航空", "澳門航空",
    # "香港轉機", "澳門轉機",
]

# 必須包含的促銷訊號關鍵字
PROMO_SIGNAL_KEYWORDS = [
    "促銷", "特價", "旅展", "優惠", "降價", "折扣", "開賣", "限時",
    "閃促", "特賣", "買一送一", "下殺", "最低", "含稅", "未稅", "0元",
    "sale", "offer", "promo"
]

# 排除無關雜訊（例如純開箱、財報、勞資、飛安新聞）
NOISE_KEYWORDS = [
    "財報", "股價", "營收", "EPS", "徵才", "招募", "罷工", "延誤",
    "迫降", "事故", "空服員", "機師", "貨運", "開箱", "評測", "年終獎金"
]


def strip_html(text: str) -> str:
    clean = html.unescape(text or "")
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = html.unescape(clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def is_valid_tw_promo(title: str, summary: str) -> bool:
    text = f"{title} {summary}".lower()
    if any(bad.lower() in text for bad in EXCLUDED_CHINA_KEYWORDS):
        return False
    if any(noise.lower() in title.lower() for noise in NOISE_KEYWORDS):
        return False
    return any(sig.lower() in text for sig in PROMO_SIGNAL_KEYWORDS)


def send_discord(embeds: list):
    resp = requests.post(WEBHOOK_URL, json={"embeds": embeds}, timeout=15)
    if not resp.ok:
        raise RuntimeError(f"Discord 推播失敗 ({resp.status_code}): {resp.text}")


# ==============================================================================
# Gemini API 自動偵測最聰明可用模型
# ==============================================================================
def score_model_name(model_id: str):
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

    if "lite" in m or "8b" in m:
        tier = 1
    elif "flash" in m:
        tier = 2
    elif any(k in m for k in ("pro", "ultra", "helium", "hydrogen", "neon", "carbon", "argon")):
        tier = 3
    else:
        tier = 2

    is_clean_alias = 0 if re.search(r"-(preview|exp|\d{2}-\d{2}|\d{3})", m) else 1
    return (tier, version, is_clean_alias)


def discover_gemini_models():
    if not GEMINI_API_KEY:
        return []

    url = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=100"
    headers = {"x-goog-api-key": GEMINI_API_KEY}
    detected = []

    try:
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code == 200:
            for item in resp.json().get("models") or []:
                if "generateContent" not in (item.get("supportedGenerationMethods") or []):
                    continue
                name = (item.get("name") or "").replace("models/", "").strip()
                low = name.lower()
                if not low.startswith("gemini-"):
                    continue
                if any(bad in low for bad in EXCLUDED_MODEL_KEYWORDS):
                    continue
                ver_match = re.search(r"gemini-(\d+(?:\.\d+)?)", low)
                if ver_match and float(ver_match.group(1)) < 2.5:
                    continue
                detected.append(name)
    except Exception as e:
        print(f"[WARN] 查詢 Gemini 模型清單失敗: {e}")

    if not detected:
        return list(FALLBACK_GEMINI_MODELS)

    ranked = sorted(set(detected), key=score_model_name, reverse=True)
    candidates = ranked[:6]
    if "gemini-3.5-flash-lite" not in candidates:
        candidates.append("gemini-3.5-flash-lite")
    return candidates


def summarize_promo_with_gemini(title: str, summary: str, source: str, candidate_models: list):
    """
    由 Gemini 結構化整理促銷重點：購票期間、適用出發區段、航點與價格、實戰判斷。
    若 Gemini 判斷屬於中國籍航空、需在中國大陸轉機、或非台灣出發機票促銷，回傳 'SKIP' 自動濾除。
    """
    if not GEMINI_API_KEY:
        return None, "未設定 GEMINI_API_KEY"

    clean_summary = strip_html(summary)[:1000]
    prompt = (
        "你是專為台灣旅客服務的機票促銷精算師。請閱讀以下機票促銷資訊，先做嚴格過濾：\n"
        "【強制過濾規則】如果這則資訊的主角是「任何中國大陸籍航空（如國航、東航、南航、廈航、海航、川航、吉祥、春秋、山航、深航等）」，"
        "或是「必須在中國大陸城市轉機」，或是「完全與台灣出發機票特價無關的一般新聞」，請**只輸出單獨四個英文字母 `SKIP`**，不要輸出其他任何文字。\n\n"
        "若符合「台灣出發、非中國籍且非中國轉機」的真實機票促銷，請用「繁體中文（台灣用語，禁止簡體中文）」嚴格依照以下 4 行格式輸出（總字數 160 字內，查無資訊的欄位請填「詳見官網」）：\n"
        "📅 **購票期間：** [例如：即日起～2026/12/31]\n"
        "🗓️ **適用出發區段：** [例如：2027/02～2027/06（註明連假是否除外）]\n"
        "📍 **重點航點與價格：** [列出最甜的 2～4 個航點、來回/單程與含稅/未稅價]\n"
        "💡 **實戰判斷：** [一句話點出是否含託運行李、CP 值高不高，或適合哪種行程]\n\n"
        f"來源：{source}\n"
        f"標題：{title}\n"
        f"內文摘錄：{clean_summary}"
    )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 2048,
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
            resp = requests.post(url, headers=headers, json=payload, timeout=25)
            if resp.status_code == 200:
                candidates = resp.json().get("candidates") or []
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts") or []
                    text_parts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
                    result_text = "\n".join(text_parts).strip()
                    if result_text:
                        return result_text[:600], model
                FAILED_MODELS_THIS_RUN.add(model)
                last_err = f"{model}(空回傳)"
            elif resp.status_code == 401:
                return None, "API Key 無效 (HTTP 401)"
            else:
                FAILED_MODELS_THIS_RUN.add(model)
                last_err = f"{model}(HTTP {resp.status_code})"
        except requests.exceptions.RequestException as e:
            FAILED_MODELS_THIS_RUN.add(model)
            last_err = f"{model}(逾時/連線異常)"
            print(f"[WARN] Gemini 跳過 {last_err}: {e}")

    return None, last_err


# ==============================================================================
# 抓取模組：官網直連（輕量 HTML 連結抽取）＋ Google News RSS
# ==============================================================================
def fetch_official_pages(seen_set: set, initialized_sources: set, is_first_run: bool, new_ids: list):
    alerts = []
    samples = []
    ok_sources = []
    failed_sources = []

    for src_name, page_url in OFFICIAL_PROMO_PAGES:
        try:
            resp = requests.get(page_url, headers=HEADERS, timeout=10)
            if resp.status_code != 200:
                print(f"[WARN] 官網直連 {src_name} 受限 (HTTP {resp.status_code})，已自動跳過")
                failed_sources.append(f"{src_name}({resp.status_code})")
                continue

            html_text = resp.text
            matches = re.findall(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html_text, re.IGNORECASE | re.DOTALL)
            found_links = []
            for href, inner in matches:
                title = strip_html(inner)
                if len(title) < 8 or len(title) > 120:
                    continue
                if is_valid_tw_promo(title, ""):
                    full_url = urljoin(page_url, href)
                    found_links.append((title, full_url))

            ok_sources.append(f"{src_name}({len(found_links)})")
            print(f"[OK] 官網直連 {src_name}: 掃描到 {len(found_links)} 筆促銷連結")

            is_new_src = src_name not in initialized_sources
            for title, link in found_links[:10]:
                uid = hashlib.md5(f"official:{src_name}:{title}".encode("utf-8")).hexdigest()
                if uid in seen_set:
                    continue
                seen_set.add(uid)
                new_ids.append(uid)
                item = (src_name, title, link, f"來自 {src_name} 官方頁面偵測到的最新促銷活動。")
                if is_first_run or is_new_src:
                    samples.append(item)
                else:
                    alerts.append(item)

            if is_new_src:
                initialized_sources.add(src_name)
        except Exception as e:
            print(f"[WARN] 官網直連 {src_name} 連線異常: {e}")
            failed_sources.append(src_name)

    return alerts, samples, ok_sources, failed_sources


def fetch_rss_promos(seen_set: set, initialized_sources: set, is_first_run: bool, new_ids: list):
    alerts = []
    samples = []
    ok_sources = []
    failed_sources = []

    for src_name, url in PROMO_FEEDS:
        time.sleep(0.5)
        try:
            resp = requests.get(url, headers=HEADERS, timeout=10)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            if not feed.entries:
                failed_sources.append(src_name)
                continue
            ok_sources.append(f"{src_name}({len(feed.entries)})")
            print(f"[OK] {src_name}: 讀取 {len(feed.entries)} 篇文章")
        except Exception as e:
            print(f"[WARN] {src_name} 讀取失敗: {e}")
            failed_sources.append(src_name)
            continue

        is_new_src = src_name not in initialized_sources

        for entry in feed.entries[:20]:
            title = strip_html(entry.get("title", "無標題"))
            link = (entry.get("link") or "").strip()
            summary = strip_html(entry.get("summary", "") or entry.get("description", ""))

            raw_id = entry.get("id") or link or title
            uid = hashlib.md5(f"twpromo:{raw_id}".encode("utf-8")).hexdigest()
            if uid in seen_set:
                continue

            seen_set.add(uid)
            new_ids.append(uid)

            if is_valid_tw_promo(title, summary):
                item = (src_name, title, link, summary)
                if is_first_run or is_new_src:
                    samples.append(item)
                else:
                    alerts.append(item)

        if is_new_src:
            initialized_sources.add(src_name)

    return alerts, samples, ok_sources, failed_sources


def build_promo_embed(source: str, title: str, link: str, ai_summary: str) -> dict:
    # 旅展、歐洲、長程或三大航促銷用金色，其餘一般促銷用藍色
    color = 15844367 if any(k in title for k in ("旅展", "歐洲", "阿聯酋", "阿提哈德", "長榮", "星宇", "華航")) else 3447003
    embed = {
        "author": {"name": f"✈️ 台灣出發機票促銷｜{source}"},
        "title": title[:250],
        "description": ai_summary,
        "color": color,
    }
    if link and link.startswith("http"):
        embed["url"] = link
    return embed


def load_state():
    if not os.path.exists(SEEN_FILE):
        return True, [], set()
    with open(SEEN_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return False, data.get("seen_ids", []), set(data.get("initialized_sources", []))


def main():
    if not WEBHOOK_URL:
        raise ValueError("找不到 DISCORD_TW_PROMO_WEBHOOK_URL，請檢查 GitHub Secrets 設定。")

    is_first_run, seen_ids, initialized_sources = load_state()
    seen_set = set(seen_ids)
    new_ids = []

    # 1. 執行官網直連掃描與 9 組分區促銷掃描
    off_alerts, off_samples, off_ok, off_fail = fetch_official_pages(
        seen_set, initialized_sources, is_first_run, new_ids
    )
    rss_alerts, rss_samples, rss_ok, rss_fail = fetch_rss_promos(
        seen_set, initialized_sources, is_first_run, new_ids
    )

    all_alerts = off_alerts + rss_alerts
    all_samples = off_samples + rss_samples

    need_ai = bool(all_alerts) or is_first_run or IS_MANUAL_RUN
    candidate_models = discover_gemini_models() if (need_ai and GEMINI_API_KEY) else []

    # A. 首次上線或手動測試：發送體檢卡＋最多 2 則近期促銷示範
    if is_first_run or IS_MANUAL_RUN:
        demo_embeds = []
        ai_model_used = "待觸發"
        for src, title, link, summary in all_samples[:6]:
            if len(demo_embeds) >= 2:
                break
            ai_txt, meta = summarize_promo_with_gemini(title, summary, src, candidate_models)
            if ai_txt and ai_txt.strip().upper() == "SKIP":
                continue
            if ai_txt:
                ai_model_used = meta
                demo_embeds.append(build_promo_embed(src, title, link, ai_txt))
                time.sleep(1.2)

        desc_lines = [
            f"🤖 **AI 結構化總結模型：**`{ai_model_used}`（已啟用全中國籍航司／轉機雙重排除）",
            f"🌐 **官網直連成功：**" + ("、".join(off_ok) if off_ok else "無（多數官網防爬蟲，由下方繞道補位）"),
            f"📡 **全航司促銷源成功（{len(rss_ok)}/{len(PROMO_FEEDS)}）：**\n" + ("、".join(rss_ok) if rss_ok else "無"),
            f"🗂️ **累積去重紀錄：**{len(seen_ids) + len(new_ids)} 筆｜**本次新命中：**{len(all_alerts)} 則",
        ]
        if off_fail:
            desc_lines.append("⚠️ **官網直連受限（已自動跳過）：**" + "、".join(off_fail))
        if rss_fail:
            desc_lines.append("⚠️ **暫時無新文章的群組：**" + "、".join(rss_fail))

        status_embed = {
            "title": "🩺 台灣出發全航司促銷雷達體檢回報",
            "description": "\n\n".join(desc_lines)[:3900],
            "color": 3066993,
        }
        send_discord([status_embed] + demo_embeds)
        print("台灣機票促銷雷達體檢卡已發送至 Discord。")

    # B. 正式推播全新促銷（單次上限 8 則防洗版）
    pushed = 0
    for src, title, link, summary in all_alerts[:14]:
        if pushed >= 8:
            break
        ai_txt, _ = summarize_promo_with_gemini(title, summary, src, candidate_models)
        if not ai_txt or ai_txt.strip().upper() == "SKIP":
            print(f"[SKIP] 已由 AI 過濾非目標促銷: {title}")
            continue
        send_discord([build_promo_embed(src, title, link, ai_txt)])
        pushed += 1
        time.sleep(1.5)

    print(f"本次實際推播 {pushed} 則台灣出發機票促銷。")

    # 儲存獨立去重檔
    state_to_save = {
        "seen_ids": (seen_ids + new_ids)[-6000:],
        "initialized_sources": sorted(initialized_sources),
    }
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state_to_save, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
