import datetime
import hashlib
import html
import json
import os
import re
import time
from urllib.parse import quote
import feedparser
import requests
import yfinance as yf

WEBHOOK_URL = os.environ.get("DISCORD_STOCK_WEBHOOK_URL", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
SEEN_FILE = "stock_seen.json"
IS_MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

# ==============================================================================
# 可自訂追蹤名單（隨時可在 GitHub 點鉛筆圖示增減美股代號）
# ==============================================================================
CORE_TICKERS = ["VT", "TSM", "NVDA", "ETN"]
AI_INFRA_TICKERS = ["MSFT", "AMZN", "GOOGL", "AVGO", "VRT", "ANET"]
WATCHLIST_TICKERS = ["NET", "TMO", "TMDX", "PL", "CRSP", "VKTX", "SPCX"]

ALL_TICKERS = CORE_TICKERS + AI_INFRA_TICKERS + WATCHLIST_TICKERS
ETF_TICKERS = {"VT", "SPCX"}

# 異常波動門檻（%）與爆量倍數
STOCK_MOVE_THRESHOLD = 4.0     # 個股單日漲跌幅 >= 4% 觸發異常標記
ETF_MOVE_THRESHOLD = 2.0       # ETF 單日漲跌幅 >= 2% 觸發異常標記
VOLUME_SPIKE_RATIO = 1.8       # 成交量 >= 20日均量 1.8倍 且漲跌幅 >= 2%
EARNINGS_ALERT_DAYS = 7        # 未來 7 天內有財報自動提醒

# SEC EDGAR 追蹤的重大申報表單（涵蓋美股 8-K/10-Q/10-K 與外國發行人如 TSM 的 6-K/20-F）
TRACKED_SEC_FORMS = {"8-K", "6-K", "10-Q", "10-K", "20-F"}

# SEC 官方要求必須帶有識別資訊的 User-Agent，否則會回傳 403
SEC_HEADERS = {
    "User-Agent": "USStockAISupplyChainRadar/1.0 (github-actions-monitor@users.noreply.github.com)",
    "Accept-Encoding": "gzip, deflate",
}

NEWS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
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
    return f"https://news.google.com/rss/search?q={quote(query)}&hl=en-US&gl=US&ceid=US:en"


# AI 基礎設施供應鏈與重點股新聞來源（全部免登入、雲端穩抓）
NEWS_FEEDS = [
    # 一手硬體與資料中心專業媒體
    ("Data Center Dynamics", "https://www.datacenterdynamics.com/en/rss/", "infra"),
    ("ServeTheHome", "https://www.servethehome.com/feed/", "infra"),
    ("Tom's Hardware", "https://www.tomshardware.com/feeds/all", "infra"),
    # Google News 精準主題追蹤
    (
        "GNews 電力架構與液冷散熱",
        gnews_rss('(Eaton OR Vertiv OR "GE Vernova" OR "liquid cooling" OR "direct-to-chip" OR "data center power" OR switchgear OR transformer) (AI OR "data center" OR NVIDIA OR Blackwell OR Rubin) when:2d'),
        "gnews",
    ),
    (
        "GNews 光通訊與先進封裝",
        gnews_rss('(TSMC OR CoWoS OR "co-packaged optics" OR CPO OR "optical networking" OR "800G" OR "1.6T" OR "HBM4" OR "silicon photonics" OR Arista OR Broadcom) (AI OR supply OR bottleneck OR earnings OR ramp) when:2d'),
        "gnews",
    ),
    (
        "GNews 核心持股財報與指引",
        gnews_rss('(TSMC OR NVIDIA OR Eaton OR Microsoft OR Amazon OR Alphabet OR Cloudflare OR "Thermo Fisher" OR TransMedics OR "Planet Labs" OR Viking Therapeutics OR CRISPR) (earnings OR guidance OR capex OR FDA OR contract OR downgrade OR upgrade) when:2d'),
        "gnews",
    ),
]

# 高訊號關鍵字過濾（排除純評測、消費級遊戲顯卡與雜訊）
AI_BOTTLENECK_KEYWORDS = [
    "cowos", "2nm", "a16", "n2", "foundry", "wafer", "hbm", "hbm4",
    "blackwell", "rubin", "gb200", "gb300", "asic", "custom silicon",
    "liquid cooling", "direct-to-chip", "immersion cooling", "cdu", "thermal",
    "data center power", "grid bottleneck", "switchgear", "transformer", "ups",
    "nuclear", "smr", "gigawatt", "power architecture", "800v",
    "co-packaged optics", "cpo", "silicon photonics", "optical networking",
    "800g", "1.6t", "transceiver", "infiniband", "ethernet switch",
    "capex", "ai infrastructure", "hyperscaler"
]

COMPANY_CATALYST_KEYWORDS = [
    "tsmc", "taiwan semiconductor", "nvidia", "eaton", "vertiv", "arista",
    "broadcom", "microsoft", "amazon", "aws", "alphabet", "google cloud",
    "cloudflare", "thermo fisher", "transmedics", "planet labs",
    "crispr therapeutics", "viking therapeutics", "spacex"
]

EARNINGS_EVENT_KEYWORDS = [
    "earnings", "guidance", "outlook", "revenue", "margin", "capex",
    "quarter", "q1", "q2", "q3", "q4", "fda", "phase 2", "phase 3",
    "clinical trial", "contract", "acquisition", "sec filing", "downgrade",
    "upgrade", "shortage", "delay", "bottleneck", "orders", "backlog"
]

NOISE_TITLE_WORDS = [
    "best gaming", "deal:", "deals:", "rtx 5060", "rtx 4060", "gaming laptop",
    "gaming pc", "monitor deal", "ssd deal", "keyboard", "mouse review",
    "how to", "wallpaper", "minecraft", "fortnite", "steam deck"
]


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
        resp = requests.get(url, headers=headers, timeout=15)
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
    candidates = ranked[:10]
    if "gemini-3.5-flash-lite" not in candidates:
        candidates.append("gemini-3.5-flash-lite")
    return candidates


def ask_gemini(prompt: str, candidate_models: list, max_chars: int = 280):
    if not GEMINI_API_KEY:
        return None, "未設定 GEMINI_API_KEY"

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 4096,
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
                candidates = resp.json().get("candidates") or []
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts") or []
                    text_parts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
                    result_text = re.sub(r"\s+", " ", " ".join(text_parts)).strip(" 「」\"'")
                    if result_text:
                        return result_text[:max_chars], model
                last_err = f"{model}(空回傳)"
            elif resp.status_code == 401:
                return None, "API Key 無效 (HTTP 401)"
            else:
                FAILED_MODELS_THIS_RUN.add(model)
                last_err = f"{model}(HTTP {resp.status_code})"
        except Exception as e:
            last_err = f"{model}({e})"

    return None, last_err


def summarize_news_item(title: str, summary: str, category: str, candidate_models: list):
    clean_summary = strip_html(summary)[:900]
    prompt = (
        "你是專注於美股與 AI 基礎設施供應鏈（電力架構、液冷散熱、光通訊、先進封裝半導體）的資深研究員。"
        "請用「繁體中文（台灣用語，絕對禁止簡體中文與中國大陸用語）」將以下情報濃縮成「剛好一句話」（約 45～80 字）。\n"
        "格式要求：開頭先標示一個影響標籤（四選一：[長線基本面]、[財報指引]、[供應鏈瓶頸]、[短線雜訊]），"
        "接著直接點出涉及公司、具體數字或事件，以及對長線投資邏輯的實質影響（不要給買進或賣出建議）。\n"
        "只輸出那一句話，不要換行或加引號。\n\n"
        f"類別：{category}\n"
        f"標題：{title}\n"
        f"摘錄：{clean_summary}"
    )
    return ask_gemini(prompt, candidate_models, max_chars=260)


def summarize_daily_market(market_rows: list, abnormal_rows: list, upcoming_earnings: list, candidate_models: list):
    lines = [f"{r['ticker']}: ${r['close']:.2f} ({r['pct']:+.2f}%, 量比{r['vol_ratio']:.1f}x)" for r in market_rows]
    ab_text = "、".join([f"{r['ticker']}({r['pct']:+.2f}%)" for r in abnormal_rows]) if abnormal_rows else "無"
    earn_text = "、".join(upcoming_earnings) if upcoming_earnings else "無"
    prompt = (
        "你是美股與 AI 基礎設施研究助理。請根據以下當日美股收盤快照，用「繁體中文（台灣用語，禁止簡體中文）」"
        "寫出 2 句精煉的盤後觀察（總計約 70～120 字）：點出今日強弱分化最明顯的族群或個股，"
        "以及近期財報或波動值得留意的焦點（客觀陳述，不要給買賣操作建議，不要條列、不要前綴）。\n\n"
        f"收盤數據：{'; '.join(lines)}\n"
        f"異常波動標的：{ab_text}\n"
        f"未來 7 天財報：{earn_text}"
    )
    return ask_gemini(prompt, candidate_models, max_chars=320)


# ==============================================================================
# 模組 1：美股收盤行情、異常波動與財報倒數（yfinance）
# ==============================================================================
def fetch_market_snapshot():
    rows = []
    abnormal = []
    upcoming_earnings = []
    latest_trade_date = ""
    today_utc = datetime.datetime.now(datetime.timezone.utc).date()

    for sym in ALL_TICKERS:
        try:
            tk = yf.Ticker(sym)
            hist = tk.history(period="1mo")
            if hist is None or len(hist) < 2:
                print(f"[WARN] yfinance 查無 {sym} 足夠歷史資料")
                continue

            last_close = float(hist["Close"].iloc[-1])
            prev_close = float(hist["Close"].iloc[-2])
            pct = ((last_close - prev_close) / prev_close) * 100.0 if prev_close else 0.0

            last_vol = float(hist["Volume"].iloc[-1])
            avg_vol = float(hist["Volume"].iloc[:-1].tail(20).mean())
            vol_ratio = (last_vol / avg_vol) if avg_vol > 0 else 1.0

            trade_date = hist.index[-1].strftime("%Y-%m-%d")
            if trade_date > latest_trade_date:
                latest_trade_date = trade_date

            threshold = ETF_MOVE_THRESHOLD if sym in ETF_TICKERS else STOCK_MOVE_THRESHOLD
            is_abnormal = (abs(pct) >= threshold) or (vol_ratio >= VOLUME_SPIKE_RATIO and abs(pct) >= 2.0)

            row = {
                "ticker": sym,
                "close": last_close,
                "pct": pct,
                "vol_ratio": vol_ratio,
                "trade_date": trade_date,
                "is_abnormal": is_abnormal,
            }
            rows.append(row)
            if is_abnormal:
                abnormal.append(row)

            # 檢查未來 7 天內是否即將公布財報（ETF 跳過）
            if sym not in ETF_TICKERS:
                try:
                    cal = tk.calendar
                    e_dates = None
                    if isinstance(cal, dict):
                        e_dates = cal.get("Earnings Date")
                    if e_dates:
                        first_dt = e_dates[0] if isinstance(e_dates, (list, tuple)) else e_dates
                        if isinstance(first_dt, datetime.datetime):
                            first_dt = first_dt.date()
                        if isinstance(first_dt, datetime.date):
                            delta = (first_dt - today_utc).days
                            if 0 <= delta <= EARNINGS_ALERT_DAYS:
                                upcoming_earnings.append(f"{sym} ({first_dt.strftime('%m/%d')})")
                except Exception:
                    pass

        except Exception as e:
            print(f"[WARN] yfinance 讀取 {sym} 失敗: {e}")

    print(f"[OK] yfinance 完成讀取 {len(rows)} / {len(ALL_TICKERS)} 檔標的（最新交易日：{latest_trade_date}）")
    return rows, abnormal, upcoming_earnings, latest_trade_date


# ==============================================================================
# 模組 2：SEC EDGAR 官方重大公告（8-K / 6-K / 10-Q / 10-K / 20-F）
# ==============================================================================
def fetch_sec_filings(seen_set: set, is_first_run: bool, new_ids: list):
    filings_found = []
    sample_filings = []

    try:
        resp = requests.get("https://www.sec.gov/files/company_tickers.json", headers=SEC_HEADERS, timeout=15)
        resp.raise_for_status()
        ticker_map = {
            str(v.get("ticker", "")).upper(): str(v.get("cik_str", "")).zfill(10)
            for v in resp.json().values()
        }
    except Exception as e:
        print(f"[WARN] SEC 代號對照表讀取失敗: {e}")
        return filings_found, sample_filings, False

    cutoff_date = (datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=5)).isoformat()
    sec_ok_count = 0

    for sym in ALL_TICKERS:
        if sym in ETF_TICKERS:
            continue
        cik10 = ticker_map.get(sym.upper())
        if not cik10:
            continue

        time.sleep(0.18)  # 遵守 SEC 每秒 10 次請求以內的公平存取規範
        try:
            sub_url = f"https://data.sec.gov/submissions/CIK{cik10}.json"
            r = requests.get(sub_url, headers=SEC_HEADERS, timeout=15)
            r.raise_for_status()
            sec_ok_count += 1
            recent = r.json().get("filings", {}).get("recent", {})
        except Exception as e:
            print(f"[WARN] SEC 讀取 {sym} 失敗: {e}")
            continue

        forms = recent.get("form") or []
        dates = recent.get("filingDate") or []
        accs = recent.get("accessionNumber") or []
        docs = recent.get("primaryDocument") or []
        descs = recent.get("primaryDocDescription") or []

        for i in range(min(12, len(forms))):
            form = forms[i]
            f_date = dates[i] if i < len(dates) else ""
            if form not in TRACKED_SEC_FORMS or f_date < cutoff_date:
                continue

            acc = accs[i] if i < len(accs) else ""
            doc = docs[i] if i < len(docs) else ""
            desc = descs[i] if i < len(descs) else ""

            uid = hashlib.md5(f"sec:{sym}:{acc}".encode("utf-8")).hexdigest()
            if uid in seen_set:
                continue

            seen_set.add(uid)
            new_ids.append(uid)

            cik_int = str(int(cik10))
            acc_clean = acc.replace("-", "")
            doc_url = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_clean}/{doc}" if doc else f"https://www.sec.gov/edgar/browse/?CIK={cik10}"

            form_label = {
                "8-K": "重大事件公告 (8-K)",
                "6-K": "海外發行人重大公告 (6-K)",
                "10-Q": "最新季報 (10-Q)",
                "10-K": "最新年報 (10-K)",
                "20-F": "海外發行人年報 (20-F)",
            }.get(form, form)

            title = f"[{sym}] SEC {form_label} ({f_date})"
            summary = f"公司 {sym} 於 {f_date} 向美國 SEC 申報 {form} 文件。說明：{desc or '請點開官方原文查看詳細內容'}。"
            item = ("🏛️ 【SEC 官方重大公告】", 15844367, "SEC EDGAR", title, doc_url, summary)

            if is_first_run:
                sample_filings.append(item)
            else:
                filings_found.append(item)

    print(f"[OK] SEC EDGAR 掃描完成：{sec_ok_count} 家公司，新申報 {len(filings_found)} 筆")
    return filings_found, sample_filings, True


# ==============================================================================
# 模組 3：AI 基礎設施供應鏈與重點股新聞
# ==============================================================================
def classify_news(title: str, summary: str, mode: str):
    title_l = (title or "").lower()
    text_l = f"{title} {summary}".lower()

    if any(bad in title_l for bad in NOISE_TITLE_WORDS):
        return None

    has_infra = any(k in text_l for k in AI_BOTTLENECK_KEYWORDS)
    has_company = any(k in text_l for k in COMPANY_CATALYST_KEYWORDS)
    has_event = any(k in text_l for k in EARNINGS_EVENT_KEYWORDS)

    if has_infra and (has_company or mode == "infra"):
        return ("⚡ 【AI 供應鏈／物理瓶頸快訊】", 10181046)  # 紫色

    if has_company and has_event:
        return ("📰 【重點股財報／催化劑快訊】", 3447003)    # 藍色

    return None


def fetch_news_alerts(seen_set: set, initialized_sources: set, is_first_run: bool, new_ids: list):
    alerts = []
    samples = []
    ok_sources = []
    failed_sources = []
    newly_initialized = []

    for src_name, url, mode in NEWS_FEEDS:
        if "news.google.com" in url:
            time.sleep(1.0)

        try:
            resp = requests.get(url, headers=NEWS_HEADERS, timeout=15)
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
            raw_id = entry.get("id") or entry.get("link") or entry.get("title", "")
            uid = hashlib.md5(f"news:{raw_id}".encode("utf-8")).hexdigest()
            if uid in seen_set:
                continue

            seen_set.add(uid)
            new_ids.append(uid)

            title = strip_html(entry.get("title", "無標題"))
            link = (entry.get("link") or "").strip()
            summary = strip_html(entry.get("summary", "") or entry.get("description", ""))

            res = classify_news(title, summary, mode)
            if res:
                tag, color = res
                item = (tag, color, src_name, title, link, summary)
                if is_first_run or is_new_src:
                    samples.append(item)
                else:
                    alerts.append(item)

        if is_new_src:
            initialized_sources.add(src_name)
            newly_initialized.append(src_name)

    return alerts, samples, ok_sources, failed_sources, newly_initialized


def format_group_block(title: str, tickers: list, row_map: dict) -> str:
    lines = []
    for sym in tickers:
        r = row_map.get(sym)
        if not r:
            continue
        arrow = "🟢" if r["pct"] >= 0 else "🔴"
        flag = " 🚨" if r["is_abnormal"] else ""
        vol_tag = f" (量{r['vol_ratio']:.1f}x)" if r["vol_ratio"] >= VOLUME_SPIKE_RATIO else ""
        lines.append(f"{arrow} `{sym:<5}` `${r['close']:>7.2f}` `({r['pct']:+6.2f}%)`{vol_tag}{flag}")
    if not lines:
        return ""
    return f"**{title}**\n" + "\n".join(lines)


def build_alert_embed(tag: str, color: int, source: str, title: str, link: str, summary: str, ai_summary: str = "") -> dict:
    clean_title = strip_html(title) or "無標題"
    clean_summary = strip_html(summary)
    if ai_summary:
        short_orig = clean_summary[:120] + ("..." if len(clean_summary) > 120 else "")
        desc = f"💡 **AI 重點解讀：**\n{ai_summary}"
        if short_orig:
            desc += f"\n\n📝 原文摘錄：{short_orig}"
    else:
        desc = clean_summary[:220] + ("..." if len(clean_summary) > 220 else "")
        if not desc:
            desc = "點擊上方標題查看完整原文。"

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
        return True, [], set(), ""

    with open(SEEN_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    return (
        False,
        data.get("seen_ids", []),
        set(data.get("initialized_sources", [])),
        data.get("last_daily_summary_date", ""),
    )


def main():
    if not WEBHOOK_URL:
        raise ValueError("找不到 DISCORD_STOCK_WEBHOOK_URL，請檢查 GitHub Secrets 設定。")

    is_first_run, seen_ids, initialized_sources, last_summary_date = load_state()
    seen_set = set(seen_ids)
    new_ids = []

    # 1. 抓美股最新行情與財報倒數
    market_rows, abnormal_rows, upcoming_earnings, latest_trade_date = fetch_market_snapshot()

    # 2. 抓 SEC 官方最新申報（8-K / 6-K / 10-Q / 10-K / 20-F）
    sec_alerts, sec_samples, sec_ok = fetch_sec_filings(seen_set, is_first_run, new_ids)

    # 3. 抓 AI 基礎設施與重點股突發新聞
    news_alerts, news_samples, ok_news, failed_news, newly_init = fetch_news_alerts(
        seen_set, initialized_sources, is_first_run, new_ids
    )

    # 判斷是否該發「每日美股盤後總覽卡」：美股收盤後（UTC 21:00～06:00，即台灣 05:00～14:00）且該交易日尚未發送，或手動測試
    now_utc_hour = datetime.datetime.now(datetime.timezone.utc).hour
    is_post_close_window = (now_utc_hour >= 21 or now_utc_hour <= 6)
    should_send_daily = (
        bool(market_rows)
        and (
            IS_MANUAL_RUN
            or is_first_run
            or (is_post_close_window and latest_trade_date and latest_trade_date != last_summary_date)
        )
    )

    all_new_alerts = sec_alerts + news_alerts
    need_ai = should_send_daily or bool(all_new_alerts) or is_first_run or IS_MANUAL_RUN
    candidate_models = discover_gemini_models() if (need_ai and GEMINI_API_KEY) else []

    ai_model_used = "未啟用"

    # A. 發送盤後總覽卡（含 AI 盤後重點總結＋異常波動＋財報倒數）
    if should_send_daily:
        ai_market_note, ai_meta = summarize_daily_market(
            market_rows, abnormal_rows, upcoming_earnings, candidate_models
        )
        if ai_market_note:
            ai_model_used = ai_meta

        row_map = {r["ticker"]: r for r in market_rows}
        sections = []
        if ai_market_note:
            sections.append(f"🧠 **AI 盤後重點觀察（`{ai_meta}`）：**\n{ai_market_note}")

        if abnormal_rows:
            ab_lines = [
                f"• **{r['ticker']}**：`${r['close']:.2f}` (**{r['pct']:+.2f}%**，量比 {r['vol_ratio']:.1f}x)"
                for r in sorted(abnormal_rows, key=lambda x: abs(x["pct"]), reverse=True)
            ]
            sections.append("🚨 **今日異常波動／爆量警報：**\n" + "\n".join(ab_lines))

        if upcoming_earnings:
            sections.append("📅 **未來 7 天即將公布財報：**\n" + "、".join(upcoming_earnings))

        for grp_title, grp_list in [
            ("🏛️ 核心配置", CORE_TICKERS),
            ("⚡ AI 基礎設施與巨頭", AI_INFRA_TICKERS),
            ("🔭 觀察與成長名單", WATCHLIST_TICKERS),
        ]:
            blk = format_group_block(grp_title, grp_list, row_map)
            if blk:
                sections.append(blk)

        if IS_MANUAL_RUN or is_first_run:
            sec_status = "正常" if sec_ok else "連線受限"
            sections.append(
                f"🩺 **雷達體檢狀態**：行情 {len(market_rows)}/{len(ALL_TICKERS)} 檔｜"
                f"SEC 官方 {sec_status}｜新聞 {len(ok_news)}/{len(NEWS_FEEDS)} 源"
                + (f"\n⚠️ 跳過來源：{'、'.join(failed_news)}" if failed_news else "")
            )

        card_color = 15158332 if abnormal_rows else 3066993
        daily_embed = {
            "title": f"📊 美股與 AI 供應鏈日報（{latest_trade_date}）",
            "description": "\n\n".join(sections)[:3950],
            "color": card_color,
        }

        embeds_to_send = [daily_embed]
        # 首次部署或手動測試時，額外附帶 1 則近期新聞或 SEC 公告示範 AI 解讀效果
        demo_pool = (sec_samples + news_samples)[:1]
        for tag, color, src, title, link, summary in demo_pool:
            ai_txt, _ = summarize_news_item(title, summary, tag, candidate_models)
            embeds_to_send.append(build_alert_embed(tag, color, src, title, link, summary, ai_summary=ai_txt or ""))

        send_discord(embeds_to_send)
        print("美股盤後總覽卡片已發送至 Discord。")
        if latest_trade_date:
            last_summary_date = latest_trade_date

    # B. 逐則推播全新 SEC 公告與 AI 供應鏈突發快訊（單次上限 8 則防洗版）
    print(f"本次新命中 SEC/新聞快訊共 {len(all_new_alerts)} 則。")
    for tag, color, src, title, link, summary in all_new_alerts[:8]:
        ai_txt, _ = summarize_news_item(title, summary, tag, candidate_models)
        embed = build_alert_embed(tag, color, src, title, link, summary, ai_summary=ai_txt or "")
        send_discord([embed])
        time.sleep(2.0)

    # 儲存狀態檔（獨立存於 stock_seen.json，不干擾旅遊雷達）
    state_to_save = {
        "seen_ids": (seen_ids + new_ids)[-4000:],
        "initialized_sources": sorted(initialized_sources),
        "last_daily_summary_date": last_summary_date,
    }
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state_to_save, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
