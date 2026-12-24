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
# 持股追蹤清單（共 29 檔，依產業鏈族群分類；隨時可在此增減代號）
# ==============================================================================
HOLDING_GROUPS = [
    ("💻 算力、晶片與伺服器", ["NVDA", "AMD", "AVGO", "MRVL", "MU", "ALAB", "LRCX", "DELL"]),
    ("⚡ 電力、核能與散熱基建", ["ETN", "GEV", "VRT", "PWR", "NVT", "FPS", "CEG", "VST"]),
    ("🌐 光通訊與高速互連", ["APH", "TEL", "LITE", "NOK"]),
    ("☁️ 巨頭、算力雲與資安軟體", ["MSFT", "META", "TSLA", "NBIS", "PLTR", "CRWD", "RBRK"]),
    ("🏛️ 核心大盤與現金部位", ["VT", "SGOV"]),
]

ALL_TICKERS = [sym for _, grp in HOLDING_GROUPS for sym in grp]
ETF_TICKERS = {"VT", "SGOV"}
CASH_ETF_TICKERS = {"SGOV"}

# 異常波動門檻（%）與爆量倍數
STOCK_MOVE_THRESHOLD = 4.0     # 個股單日漲跌幅 >= 4% 標記異常
ETF_MOVE_THRESHOLD = 2.0       # 股票型 ETF（VT）>= 2% 標記異常
CASH_ETF_THRESHOLD = 0.8       # 短期美債 ETF（SGOV）>= 0.8% 才標記異常
VOLUME_SPIKE_RATIO = 1.8       # 成交量 >= 20日均量 1.8倍 且漲跌幅 >= 2%
EARNINGS_ALERT_DAYS = 7        # 未來 7 天內公布財報自動提醒

# SEC EDGAR 追蹤的重大申報表單（涵蓋美國本土 8-K/10-Q/10-K 與外國發行人 6-K/20-F）
TRACKED_SEC_FORMS = {"8-K", "6-K", "10-Q", "10-K", "20-F"}

SEC_HEADERS = {
    "User-Agent": "USStockAISupplyChainRadar/1.1 (github-actions-monitor@users.noreply.github.com)",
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


# ==============================================================================
# 新聞與產業大事件情報源（持股催化劑 ＋ 跨公司產業瓶頸與總經風向）
# ==============================================================================
NEWS_FEEDS = [
    # 一手資料中心、半導體與硬體媒體
    ("Data Center Dynamics", "https://www.datacenterdynamics.com/en/rss/", "infra"),
    ("Semiconductor Engineering", "https://semiengineering.com/feed/", "infra"),
    ("ServeTheHome", "https://www.servethehome.com/feed/", "infra"),
    ("Tom's Hardware", "https://www.tomshardware.com/feeds/all", "infra"),
    # 族群 1：電力、核能、電網與液冷散熱
    (
        "GNews 電力核能與液冷基建",
        gnews_rss('(Eaton OR Vertiv OR "GE Vernova" OR "Quanta Services" OR nVent OR "Forgent Power" OR "Constellation Energy" OR Vistra OR "liquid cooling" OR "data center power" OR FERC OR PJM OR nuclear) (AI OR grid OR earnings OR contract OR capacity) when:2d'),
        "gnews_infra",
    ),
    # 族群 2：算力、記憶體、半導體設備與光通訊互連
    (
        "GNews 晶片封裝與光通訊互連",
        gnews_rss('(NVIDIA OR AMD OR Broadcom OR Marvell OR Micron OR "Astera Labs" OR "Lam Research" OR Dell OR Amphenol OR Lumentum OR Nokia OR "TE Connectivity" OR CoWoS OR HBM4 OR "co-packaged optics") (AI OR earnings OR supply OR bottleneck OR guidance) when:2d'),
        "gnews_infra",
    ),
    # 族群 3：巨頭資本支出、算力雲與軟體資安
    (
        "GNews 巨頭CapEx與軟體資安",
        gnews_rss('(Microsoft OR Meta OR Tesla OR Palantir OR CrowdStrike OR Rubrik OR Nebius OR Alphabet OR Amazon OR Oracle OR OpenAI OR Anthropic) ("AI capex" OR "data center" OR earnings OR guidance OR contract OR cybersecurity) when:2d'),
        "gnews_company",
    ),
    # 族群 4：非持股之「產業大事件與總經政策」（影響整體估值與供應鏈）
    (
        "GNews 產業大事件與總經政策",
        gnews_rss('("Federal Reserve" OR FOMC OR "Treasury yield" OR CPI OR PCE OR "export controls" OR "chip tariff" OR TSMC OR ASML OR "SK Hynix" OR "AI infrastructure") (semiconductor OR AI OR rates OR guidance OR tariff OR supply) when:2d'),
        "gnews_macro",
    ),
]

# 關鍵字規則
HOLDING_COMPANY_KEYWORDS = [
    "nvidia", "amd", "advanced micro", "broadcom", "marvell", "micron",
    "astera labs", "lam research", "dell",
    "eaton", "ge vernova", "vertiv", "quanta services", "nvent",
    "forgent power", "constellation energy", "vistra",
    "amphenol", "te connectivity", "lumentum", "nokia",
    "microsoft", "meta platforms", "tesla", "nebius", "palantir",
    "crowdstrike", "rubrik",
    "nvda", "avgo", "mrvl", "alab", "lrcx", "vrt", "pwr", "nvt",
    "ceg", "vst", "etn", "gev", "aph", "lite", "nbis", "pltr", "crwd", "rbrk"
]

INDUSTRY_MACRO_KEYWORDS = [
    # 供應鏈物理瓶頸與關鍵上游
    "tsmc", "asml", "sk hynix", "cowos", "2nm", "a16", "hbm", "hbm4",
    "blackwell", "rubin", "gb200", "gb300", "asic", "custom silicon",
    "liquid cooling", "direct-to-chip", "immersion cooling", "cdu",
    "data center power", "grid bottleneck", "switchgear", "transformer",
    "nuclear", "smr", "gigawatt", "800v", "hvdc", "ferc", "pjm",
    "co-packaged optics", "cpo", "silicon photonics", "optical networking",
    "800g", "1.6t", "3.2t", "transceiver", "infiniband", "pcie",
    # 雲端巨頭與 AI 模型廠資本支出風向
    "hyperscaler", "ai capex", "capex", "stargate", "openai", "anthropic",
    "xai", "google cloud", "aws", "oracle cloud",
    # 總經與地緣政治／監管政策
    "federal reserve", "fomc", "interest rate", "rate cut", "rate hike",
    "cpi", "pce", "payroll", "treasury yield", "tariff", "tariffs",
    "export control", "export controls", "chip ban", "bis", "antitrust"
]

CATALYST_EVENT_KEYWORDS = [
    "earnings", "guidance", "outlook", "revenue", "margin", "capex",
    "backlog", "orders", "contract", "partnership", "acquisition",
    "downgrade", "upgrade", "shortage", "delay", "bottleneck", "ramp",
    "breakthrough", "breach", "outage", "regulation", "approval"
]

NOISE_TITLE_WORDS = [
    "best gaming", "deal:", "deals:", "rtx 5060", "rtx 4060", "gaming laptop",
    "gaming pc", "monitor deal", "ssd deal", "keyboard", "mouse review",
    "how to", "wallpaper", "minecraft", "fortnite", "steam deck", "hands-on"
]


def strip_html(text: str) -> str:
    clean = html.unescape(text or "")
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = html.unescape(clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def has_keyword(text_lower: str, keywords: list) -> bool:
    for k in keywords:
        # 5 碼以內的純英文縮寫或代號（如 cpo, hbm, cpi, pce, vrt）須獨立成字避免誤判
        if len(k) <= 5 and k.isascii():
            if re.search(rf"\b{re.escape(k)}\b", text_lower):
                return True
        elif k in text_lower:
            return True
    return False


def send_discord(embeds: list, content: str = ""):
    payload = {"embeds": embeds}
    if content:
        payload["content"] = content

    resp = requests.post(WEBHOOK_URL, json=payload, timeout=15)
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


def ask_gemini(prompt: str, candidate_models: list, max_chars: int = 320, preserve_newlines: bool = False):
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
            resp = requests.post(url, headers=headers, json=payload, timeout=35)
            if resp.status_code == 200:
                candidates = resp.json().get("candidates") or []
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts") or []
                    text_parts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
                    raw_out = "\n".join(text_parts).strip()
                    if preserve_newlines:
                        result_text = re.sub(r"\n{3,}", "\n\n", raw_out).strip()
                    else:
                        result_text = re.sub(r"\s+", " ", raw_out).strip(" 「」\"'")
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
        "你是專注於美股與 AI 基礎設施供應鏈（算力晶片、電力核能、液冷散熱、光通訊互連、資安軟體）的資深研究員。"
        "請用「繁體中文（台灣用語，絕對禁止簡體中文與中國大陸用語）」將以下情報濃縮成「剛好一句話」（約 45～80 字）。\n"
        "格式要求：開頭先標示一個影響標籤（五選一：[產業大事件]、[供應鏈瓶頸]、[財報指引]、[總經政策]、[短線雜訊]），"
        "接著點出涉及公司或機構、核心事實，以及對投資組合相關族群的連動影響（客觀陳述，不要給買賣操作建議）。\n"
        "只輸出那一句話，不要換行或加引號。\n\n"
        f"類別：{category}\n"
        f"標題：{title}\n"
        f"摘錄：{clean_summary}"
    )
    return ask_gemini(prompt, candidate_models, max_chars=260, preserve_newlines=False)


def summarize_daily_market(market_rows: list, abnormal_rows: list, upcoming_earnings: list, candidate_models: list):
    lines = [f"{r['ticker']}: {r['pct']:+.2f}% (量比{r['vol_ratio']:.1f}x)" for r in market_rows]
    ab_text = "、".join([f"{r['ticker']}({r['pct']:+.2f}%)" for r in abnormal_rows]) if abnormal_rows else "無"
    earn_text = "、".join(upcoming_earnings) if upcoming_earnings else "無"
    prompt = (
        "你是美股與 AI 基礎設施研究助理。請根據以下 29 檔持股當日收盤表現，用「繁體中文（台灣用語，禁止簡體中文）」"
        "寫出 2 句精煉的盤後觀察（總計約 75～130 字）：點出今日「算力晶片、電力核能散熱、光通訊互連、軟體資安」"
        "四大族群中哪一塊最強或最弱，以及異常波動與近期財報焦點（客觀陳述，不要給買賣建議，不要條列、不要前綴）。\n\n"
        f"收盤數據：{'; '.join(lines)}\n"
        f"異常波動標的：{ab_text}\n"
        f"未來 7 天財報：{earn_text}"
    )
    return ask_gemini(prompt, candidate_models, max_chars=340, preserve_newlines=False)


def synthesize_industry_big_events(recent_headlines: list, candidate_models: list):
    """將多來源的近期產業與總經新聞綜合成 4～5 條高含金量跨公司簡報"""
    if not recent_headlines:
        return None, "無足夠近期產業新聞"

    bullet_input = "\n".join(
        [f"- [{src}] {title}" for src, title in recent_headlines[:35]]
    )
    prompt = (
        "你是專注於 AI 基礎設施供應鏈與美股科技業的產業策略師。以下是過去 24～48 小時從資料中心媒體、半導體媒體與財經新聞抓到的原始標題。\n"
        "使用者的持股集中在五大領域：算力晶片(NVDA/AMD/AVGO/MRVL/MU/ALAB/LRCX/DELL)、"
        "電力核能與液冷(ETN/GEV/VRT/PWR/NVT/FPS/CEG/VST)、光通訊互連(APH/TEL/LITE/NOK)、"
        "雲端巨頭與資安軟體(MSFT/META/TSLA/NBIS/PLTR/CRWD/RBRK)、大盤與美債(VT/SGOV)。\n\n"
        "請用「繁體中文（台灣用語，絕對禁止簡體中文與中國大陸用語）」，從這些新聞中歸納出 **4 到 5 件最重要的「產業／總經大事件綜合」**"
        "（務必優先涵蓋未持股但牽動全產業的大事，例如雲端巨頭 CapEx、台積電/ASML/HBM 產能、電網核電政策、晶片關稅或聯準會利率）。\n"
        "輸出格式嚴格要求：\n"
        "• 每點一行，格式為：`🔹 **[主題標籤]** 事件核心重點 → 連動影響：[點出受影響的族群或標的]`\n"
        "• 每點控制在 60～90 字內，總字數不超過 650 字。\n"
        "• 濾掉重複報導與消費級硬體雜訊，不要加開場白、不要加結語、不要給買賣建議。\n\n"
        f"原始標題清單：\n{bullet_input}"
    )
    return ask_gemini(prompt, candidate_models, max_chars=1800, preserve_newlines=True)


# ==============================================================================
# 模組 1：美股 29 檔收盤行情、異常波動與財報倒數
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

            if sym in CASH_ETF_TICKERS:
                is_abnormal = abs(pct) >= CASH_ETF_THRESHOLD
            elif sym in ETF_TICKERS:
                is_abnormal = abs(pct) >= ETF_MOVE_THRESHOLD
            else:
                is_abnormal = (abs(pct) >= STOCK_MOVE_THRESHOLD) or (vol_ratio >= VOLUME_SPIKE_RATIO and abs(pct) >= 2.0)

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

            # 檢查未來 7 天內財報（ETF 跳過）
            if sym not in ETF_TICKERS:
                try:
                    cal = tk.calendar
                    e_dates = cal.get("Earnings Date") if isinstance(cal, dict) else None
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
# 模組 2：SEC EDGAR 官方重大公告（27 檔個股全掃描）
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

        time.sleep(0.18)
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
            doc_url = (
                f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_clean}/{doc}"
                if doc
                else f"https://www.sec.gov/edgar/browse/?CIK={cik10}"
            )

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
# 模組 3：持股突發快訊 ＋ 跨公司產業大事件素材收集
# ==============================================================================
def classify_news(title: str, summary: str, mode: str):
    title_l = (title or "").lower()
    text_l = f"{title} {summary}".lower()

    if any(bad in title_l for bad in NOISE_TITLE_WORDS):
        return None

    has_holding = has_keyword(text_l, HOLDING_COMPANY_KEYWORDS)
    has_macro = has_keyword(text_l, INDUSTRY_MACRO_KEYWORDS)
    has_event = has_keyword(text_l, CATALYST_EVENT_KEYWORDS)

    # 總經與跨產業重大事件（未持股但牽動整個 AI／半導體／電網生態）
    if mode == "gnews_macro" and has_macro:
        return ("🌍 【產業大事件與總經政策】", 15105570)  # 橘色

    # AI 基礎設施物理瓶頸（電力、液冷、先進封裝、光通訊）
    if has_macro and (has_holding or mode in ("infra", "gnews_infra")):
        return ("⚡ 【AI 供應鏈／物理瓶頸快訊】", 10181046)  # 紫色

    # 持股公司的財報、合約、評等與關鍵催化劑
    if has_holding and has_event:
        return ("📰 【持股財報／催化劑快訊】", 3447003)    # 藍色

    return None


def fetch_news_alerts(seen_set: set, initialized_sources: set, is_first_run: bool, new_ids: list):
    alerts = []
    samples = []
    recent_digest_headlines = []
    seen_headline_titles = set()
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
            title = strip_html(entry.get("title", "無標題"))
            link = (entry.get("link") or "").strip()
            summary = strip_html(entry.get("summary", "") or entry.get("description", ""))

            res = classify_news(title, summary, mode)

            # 收集最新高訊號標題，供每日「產業與總經大事件綜合卡」統整使用（不因已讀而漏掉當日全貌）
            if res and title.lower() not in seen_headline_titles:
                seen_headline_titles.add(title.lower())
                recent_digest_headlines.append((src_name, title))

            raw_id = entry.get("id") or entry.get("link") or title
            uid = hashlib.md5(f"news:{raw_id}".encode("utf-8")).hexdigest()
            if uid in seen_set:
                continue

            seen_set.add(uid)
            new_ids.append(uid)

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

    return alerts, samples, recent_digest_headlines, ok_sources, failed_sources, newly_initialized


def format_group_block(title: str, tickers: list, row_map: dict) -> str:
    lines = []
    for sym in tickers:
        r = row_map.get(sym)
        if not r:
            continue
        arrow = "🟢" if r["pct"] >= 0 else "🔴"
        flag = " 🚨" if r["is_abnormal"] else ""
        vol_tag = f" 量{r['vol_ratio']:.1f}x" if (r["vol_ratio"] >= VOLUME_SPIKE_RATIO and sym not in ETF_TICKERS) else ""
        lines.append(f"{arrow} `{sym:<4}` `${r['close']:>7.2f}` `({r['pct']:+6.2f}%)`{vol_tag}{flag}")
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

    # 1. 抓取 29 檔持股最新行情與未來 7 天財報倒數
    market_rows, abnormal_rows, upcoming_earnings, latest_trade_date = fetch_market_snapshot()

    # 2. 抓取 27 檔個股 SEC 官方最新申報（8-K / 6-K / 10-Q / 10-K / 20-F）
    sec_alerts, sec_samples, sec_ok = fetch_sec_filings(seen_set, is_first_run, new_ids)

    # 3. 抓取持股催化劑與跨公司產業／總經大事件新聞
    news_alerts, news_samples, recent_digest_headlines, ok_news, failed_news, _ = fetch_news_alerts(
        seen_set, initialized_sources, is_first_run, new_ids
    )

    # 判斷是否發送「每日盤後總覽卡 ＋ 產業與總經大事件綜合卡」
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

    # A. 發送【卡片 1：29 檔持股盤後總覽】＋【卡片 2：產業與總經大事件綜合】
    if should_send_daily:
        ai_market_note, ai_meta = summarize_daily_market(
            market_rows, abnormal_rows, upcoming_earnings, candidate_models
        )

        row_map = {r["ticker"]: r for r in market_rows}
        sections = []
        if ai_market_note:
            sections.append(f"🧠 **AI 盤後族群強弱觀察（`{ai_meta}`）：**\n{ai_market_note}")

        if abnormal_rows:
            ab_lines = [
                f"• **{r['ticker']}**：`${r['close']:.2f}` (**{r['pct']:+.2f}%**，量比 {r['vol_ratio']:.1f}x)"
                for r in sorted(abnormal_rows, key=lambda x: abs(x["pct"]), reverse=True)
            ]
            sections.append("🚨 **今日異常波動／爆量警報：**\n" + "\n".join(ab_lines))

        if upcoming_earnings:
            sections.append("📅 **未來 7 天即將公布財報：**\n" + "、".join(upcoming_earnings))

        for grp_title, grp_list in HOLDING_GROUPS:
            blk = format_group_block(grp_title, grp_list, row_map)
            if blk:
                sections.append(blk)

        if IS_MANUAL_RUN or is_first_run:
            sec_status = "正常" if sec_ok else "連線受限"
            sections.append(
                f"🩺 **雷達體檢**：行情 {len(market_rows)}/{len(ALL_TICKERS)} 檔｜"
                f"SEC 官方 {sec_status}｜新聞 {len(ok_news)}/{len(NEWS_FEEDS)} 源"
                + (f"\n⚠️ 跳過來源：{'、'.join(failed_news)}" if failed_news else "")
            )

        card_color = 15158332 if abnormal_rows else 3066993
        daily_embed = {
            "title": f"📊 持股盤後總覽與異動（{latest_trade_date}）",
            "description": "\n\n".join(sections)[:3950],
            "color": card_color,
        }
        send_discord([daily_embed])
        print("卡片 1（持股盤後總覽）已發送至 Discord。")
        time.sleep(1.2)

        # 獨立發送卡片 2：跨公司產業與總經大事件綜合（涵蓋非持股之 AI 供應鏈／雲端巨頭／政策與聯準會）
        industry_digest, ind_meta = synthesize_industry_big_events(recent_digest_headlines, candidate_models)
        if industry_digest:
            industry_embed = {
                "title": f"🌍 產業與總經大事件綜合（{latest_trade_date}）",
                "description": (
                    f"{industry_digest}\n\n"
                    f"📡 *由 `{ind_meta}` 彙整自過去 48 小時 {len(recent_digest_headlines)} 則高訊號產業／總經新聞*"
                )[:3950],
                "color": 15105570,  # 橘色
            }
            send_discord([industry_embed])
            print("卡片 2（產業與總經大事件綜合）已發送至 Discord。")
            time.sleep(1.2)

        if latest_trade_date:
            last_summary_date = latest_trade_date

    # B. 盤中／日常突發推播：全新 SEC 公告、持股催化劑與產業重大事件（單次上限 8 則防洗版）
    print(f"本次新命中 SEC/突發快訊共 {len(all_new_alerts)} 則。")
    for tag, color, src, title, link, summary in all_new_alerts[:8]:
        ai_txt, _ = summarize_news_item(title, summary, tag, candidate_models)
        embed = build_alert_embed(tag, color, src, title, link, summary, ai_summary=ai_txt or "")
        send_discord([embed])
        time.sleep(2.0)

    # 儲存狀態檔（獨立存於 stock_seen.json，不干擾旅遊雷達）
    state_to_save = {
        "seen_ids": (seen_ids + new_ids)[-5000:],
        "initialized_sources": sorted(initialized_sources),
        "last_daily_summary_date": last_summary_date,
    }
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state_to_save, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
