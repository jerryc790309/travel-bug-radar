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

WEBHOOK_URL = os.environ.get("DISCORD_CRYPTO_WEBHOOK_URL", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
SEEN_FILE = "crypto_seen.json"
IS_MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

# ==============================================================================
# 持倉清單（共 9 檔，依屬性分組；隨時可在此增減幣種）
# ==============================================================================
CRYPTO_GROUPS = [
    ("👑 主流核心雙雄", ["BTC", "ETH"]),
    ("⚡ 公鏈與交易所生態", ["SOL", "BNB", "ADA"]),
    ("🌉 支付、預言機與迷因", ["XRP", "XLM", "LINK", "DOGE"]),
]

# CoinGecko 官方 ID 對照表（同時支援 yfinance "{SYM}-USD" 自動備援）
COINGECKO_IDS = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "BNB": "binancecoin",
    "SOL": "solana",
    "XRP": "ripple",
    "XLM": "stellar",
    "LINK": "chainlink",
    "DOGE": "dogecoin",
    "ADA": "cardano",
}

ALL_COINS = [sym for _, grp in CRYPTO_GROUPS for sym in grp]
MAJOR_COINS = {"BTC", "ETH"}

# 24 小時劇烈波動警報門檻（%）與冷卻時間（防洗版）
MAJOR_MOVE_THRESHOLD = 6.0     # BTC / ETH 單日漲跌幅 >= 6% 觸發警報
ALT_MOVE_THRESHOLD = 10.0      # 其他持倉幣種單日漲跌幅 >= 10% 觸發警報
MOVE_ALERT_COOLDOWN_HRS = 12   # 同一幣種 12 小時內不重複報（除非波動再擴大 5% 以上）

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


def gnews_rss(query: str, lang: str = "en") -> str:
    q = quote(query)
    if lang == "zh-TW":
        return f"https://news.google.com/rss/search?q={q}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


# ==============================================================================
# 加密貨幣一手媒體與產業大事件情報源（共 11 源，雲端穩抓不封鎖）
# ==============================================================================
CRYPTO_FEEDS = [
    # 英文主流加密媒體（CoinDesk 改走 Google News 繞道避開 429 限流）
    ("CoinDesk (GNews繞道)", gnews_rss("site:coindesk.com when:2d"), "gnews_macro"),
    ("Cointelegraph", "https://cointelegraph.com/rss", "media"),
    ("Decrypt", "https://decrypt.co/feed", "media"),
    ("Blockworks", "https://blockworks.co/feed", "media"),
    ("The Block", "https://www.theblock.co/rss.xml", "media"),
    ("Bitcoin Magazine", "https://bitcoinmagazine.com/.rss/full/", "media"),
    # 台灣繁中加密媒體（ABMedia 改走 Google News 繞道避開 403 封鎖）
    ("動區 BlockTempo", "https://www.blocktempo.com/feed/", "media"),
    ("鏈新聞 ABMedia (GNews繞道)", gnews_rss("site:abmedia.io when:3d", lang="zh-TW"), "gnews_tw"),
    # Google News 精準鎖定持倉催化劑、監管／ETF 資金流與黑天鵝風險
    (
        "GNews 持倉幣種重大催化劑",
        gnews_rss('(Bitcoin OR Ethereum OR Solana OR BNB OR Ripple OR XRP OR Stellar OR XLM OR Chainlink OR Cardano OR Dogecoin) (ETF OR upgrade OR partnership OR SWIFT OR RWA OR SEC OR hack OR outage OR whale) when:2d'),
        "gnews_coin",
    ),
    (
        "GNews 加密監管ETF與產業大事件",
        gnews_rss('(crypto OR Bitcoin OR Ethereum OR stablecoin OR Tether OR USDC OR Binance OR Coinbase) ("spot ETF" OR "ETF inflow" OR "ETF outflow" OR SEC OR CFTC OR regulation OR "strategic reserve" OR hack OR exploit OR depeg OR FOMC) when:2d'),
        "gnews_macro",
    ),
    (
        "GNews 台灣繁中加密快訊",
        gnews_rss('(比特幣 OR 以太幣 OR 加密貨幣 OR Solana OR XRP OR Chainlink OR 穩定幣 OR 幣安) (ETF OR 監管 OR 駭客 OR 脫鉤 OR 升級 OR 大跌 OR 暴漲 OR 聯準會) when:3d', lang="zh-TW"),
        "gnews_tw",
    ),
]

# 1. 黑天鵝、資安駭客、脫鉤與交易所風險關鍵字（最高優先：紅色）
SECURITY_RISK_KEYWORDS = [
    "hack", "hacked", "exploit", "exploited", "drained", "stolen", "breach",
    "depeg", "depegged", "insolvency", "bankrupt", "bankruptcy",
    "halt withdrawals", "withdrawals halted", "suspended withdrawals",
    "network outage", "chain halted", "51% attack", "rug pull", "sec sues",
    "doj", "indictment", "sanctions",
    "駭客", "遭駭", "漏洞被盜", "脫鉤", "暫停提幣", "宕機", "停機", "破產", "起訴"
]

# 2. 加密產業與總經大事件（ETF 資金流、監管法案、穩定幣、RWA、機構配置）
MACRO_INDUSTRY_KEYWORDS = [
    "spot etf", "etf approval", "etf filing", "etf inflow", "etf outflow",
    "etf flows", "blackrock", "fidelity", "grayscale", "microstrategy", "strategy",
    "strategic reserve", "bitcoin reserve", "sec", "cftc", "genius act",
    "clarity act", "mica", "stablecoin bill", "stablecoin", "tether", "usdt", "usdc",
    "rwa", "tokenization", "tokenized", "swift", "cbdc", "fed", "fomc",
    "interest rate", "rate cut", "cpi", "pce", "liquidity", "treasury",
    "binance", "coinbase", "kraken", "bybit", "okx", "hyperliquid",
    "現貨etf", "資金流入", "資金流出", "監管", "穩定幣法案", "戰略儲備", "代幣化", "聯準會", "降息"
]

# 3. 持倉幣種識別關鍵字
HOLDING_COIN_KEYWORDS = [
    "bitcoin", "btc", "ethereum", "eth", "ether", "binance coin", "bnb", "bnb chain",
    "solana", "sol", "ripple", "xrp", "rlusd", "stellar", "xlm",
    "chainlink", "link", "ccip", "dogecoin", "doge", "cardano", "ada",
    "比特幣", "以太坊", "以太幣", "幣安幣", "瑞波", "恆星幣", "預言機", "狗狗幣", "艾達幣"
]

# 4. 幣種重大催化劑字詞（搭配持倉幣種過濾掉無意義的日常價格預測文）
CATALYST_KEYWORDS = [
    "etf", "upgrade", "hard fork", "mainnet", "pectra", "firedancer", "alpenglow",
    "ccip", "swift", "rwa", "partnership", "integration", "institutional",
    "treasury", "burn", "unlock", "token unlock", "lawsuit", "settlement",
    "approval", "filing", "outage", "listing", "delisting", "whale", "liquidation",
    "升級", "分叉", "合作", "解鎖", "銷毀", "爆倉", "清算", "巨鯨", "核准", "申請", "上架", "下架"
]

# 排除純價格喊單與點擊誘餌雜訊
NOISE_TITLE_WORDS = [
    "price prediction", "will hit $", "could reach $", "100x", "1000x",
    "top 5 altcoins", "best meme coins", "best crypto to buy", "presale",
    "sponsored", "price analysis:", "here's why", "analyst predicts",
    "價格預測", "百倍幣", "千倍幣", "預售", "業配"
]


def strip_html(text: str) -> str:
    clean = html.unescape(text or "")
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = html.unescape(clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def has_keyword(text_lower: str, keywords: list) -> bool:
    for k in keywords:
        # 5 碼以內的純英文縮寫（如 sol, ada, link, sec, fed, cpi）必須獨立成字避免誤判
        if len(k) <= 5 and k.isascii():
            if re.search(rf"\b{re.escape(k)}\b", text_lower):
                return True
        elif k in text_lower:
            return True
    return False


def format_price(price: float) -> str:
    if price >= 1000:
        return f"${price:>9,.2f}"
    if price >= 10:
        return f"${price:>9.2f}"
    if price >= 1:
        return f"${price:>9.3f}"
    return f"${price:>9.4f}"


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
        else:
            print(f"[WARN] 查詢 Gemini 模型清單受限 (HTTP {resp.status_code})，改用預設清單")
    except Exception as e:
        print(f"[WARN] 查詢 Gemini 模型清單失敗: {e}")

    if not detected:
        return list(FALLBACK_GEMINI_MODELS)

    ranked = sorted(set(detected), key=score_model_name, reverse=True)
    candidates = ranked[:6]
    if "gemini-3.5-flash-lite" not in candidates:
        candidates.append("gemini-3.5-flash-lite")

    print(f"[INFO] 偵測到 Gemini 候選模型順序: {', '.join(candidates)}")
    return candidates


def ask_gemini(prompt: str, candidate_models: list, max_chars: int = 340, preserve_newlines: bool = False):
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
            resp = requests.post(url, headers=headers, json=payload, timeout=25)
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
                        print(f"[OK] Gemini 回應成功: {model}")
                        return result_text[:max_chars], model
                FAILED_MODELS_THIS_RUN.add(model)
                last_err = f"{model}(空回傳)"
                print(f"[WARN] Gemini 跳過 {last_err}")
            elif resp.status_code == 401:
                return None, "API Key 無效 (HTTP 401)"
            else:
                FAILED_MODELS_THIS_RUN.add(model)
                last_err = f"{model}(HTTP {resp.status_code})"
                print(f"[WARN] Gemini 跳過 {last_err}")
        except requests.exceptions.RequestException as e:
            FAILED_MODELS_THIS_RUN.add(model)
            last_err = f"{model}(逾時/連線異常)"
            print(f"[WARN] Gemini 跳過 {last_err}: {e}")

    return None, last_err


def summarize_crypto_news(title: str, summary: str, category: str, candidate_models: list):
    clean_summary = strip_html(summary)[:900]
    prompt = (
        "你是專注於加密貨幣市場、公鏈生態與總經流動性的資深研究員。"
        "請用「繁體中文（台灣用語，絕對禁止簡體中文與中國大陸用語）」將以下快訊濃縮成「剛好一句話」（約 45～80 字）。\n"
        "格式要求：開頭先標示一個影響標籤（五選一：[資安風險]、[監管與ETF]、[生態催化劑]、[總經流動性]、[短線雜訊]），"
        "接著直接點出涉及幣種或專案、核心事實，以及對市場或持倉幣種（BTC/ETH/BNB/SOL/XRP/XLM/LINK/DOGE/ADA）的實質影響（客觀陳述，不要給買賣操作建議）。\n"
        "只輸出那一句話，不要換行或加引號。\n\n"
        f"類別：{category}\n"
        f"標題：{title}\n"
        f"摘錄：{clean_summary}"
    )
    return ask_gemini(prompt, candidate_models, max_chars=260, preserve_newlines=False)


def summarize_daily_crypto_market(price_map: dict, mood: dict, candidate_models: list):
    lines = []
    for sym in ALL_COINS:
        d = price_map.get(sym)
        if d:
            lines.append(f"{sym}: 24h {d['chg_24h']:+.2f}% / 7d {d['chg_7d']:+.2f}%")
    mood_str = f"恐懼貪婪指數 {mood.get('fng_val', 'N/A')} ({mood.get('fng_label', '')}), BTC市佔率 {mood.get('btc_dom', 'N/A')}%"
    prompt = (
        "你是加密貨幣市場研究助理。請根據以下 9 檔持倉幣種的 24 小時與 7 天表現及市場情緒指標，用「繁體中文（台灣用語，禁止簡體中文）」"
        "寫出 2 句精煉的晨間市場脈動觀察（總計約 75～130 字）：點出目前資金偏向主流幣（BTC/ETH）還是山寨幣輪動、"
        "強弱表現最突出的幣種，以及情緒指標處於什麼區間（客觀陳述，不要給買賣建議、不要條列、不要前綴）。\n\n"
        f"情緒與大盤：{mood_str}\n"
        f"持倉數據：{'; '.join(lines)}"
    )
    return ask_gemini(prompt, candidate_models, max_chars=340, preserve_newlines=False)


def synthesize_crypto_big_events(recent_headlines: list, candidate_models: list):
    if not recent_headlines:
        return None, "無足夠近期加密新聞"

    bullet_input = "\n".join([f"- [{src}] {title}" for src, title in recent_headlines[:40]])
    prompt = (
        "你是專注於加密貨幣產業與總經流動性的策略研究員。以下是過去 24～48 小時從主流加密媒體與新聞抓到的原始標題。\n"
        "使用者的核心持倉包含：BTC、ETH、BNB、SOL、XRP、XLM、LINK、DOGE、ADA。\n\n"
        "請用「繁體中文（台灣用語，絕對禁止簡體中文與中國大陸用語）」，從這些新聞中歸納出 **4 到 5 件最重要的「加密貨幣產業與總經大事件綜合」**"
        "（務必涵蓋整體產業風向，例如：現貨 ETF 資金流與新申請進度、SEC／監管法案、穩定幣與 RWA 傳統金融採用、重大資安／交易所事件、聯準會總經流動性，以及持倉幣種核心升級或合作）。\n"
        "輸出格式嚴格要求：\n"
        "• 每點一行，格式為：`🔹 **[主題標籤]** 事件核心重點 → 連動影響：[點出受影響的板塊或持倉幣種]`\n"
        "• 每點控制在 60～90 字內，總字數不超過 650 字。\n"
        "• 濾掉重複報導與純價格喊單文，不要加開場白、不要加結語、不要給買賣建議。\n\n"
        f"原始標題清單：\n{bullet_input}"
    )
    return ask_gemini(prompt, candidate_models, max_chars=1850, preserve_newlines=True)


# ==============================================================================
# 模組 1：加密貨幣報價（CoinGecko 為主 ＋ yfinance 自動備援）與市場情緒指標
# ==============================================================================
def fetch_crypto_prices():
    price_map = {}
    source_used = []

    # 第一順位：CoinGecko 單次批次查詢（一次取得 9 幣種的即時價、24h 與 7d 漲跌）
    try:
        ids_param = ",".join(COINGECKO_IDS.values())
        url = (
            "https://api.coingecko.com/api/v3/coins/markets"
            f"?vs_currency=usd&ids={ids_param}&price_change_percentage=24h,7d"
        )
        resp = requests.get(url, headers={"User-Agent": "CryptoRadar/1.1"}, timeout=10)
        if resp.status_code == 200:
            id_to_sym = {v: k for k, v in COINGECKO_IDS.items()}
            for item in resp.json():
                sym = id_to_sym.get(item.get("id"))
                if not sym:
                    continue
                price_map[sym] = {
                    "price": float(item.get("current_price") or 0.0),
                    "chg_24h": float(item.get("price_change_percentage_24h") or 0.0),
                    "chg_7d": float(item.get("price_change_percentage_7d_in_currency") or 0.0),
                }
            if price_map:
                source_used.append(f"CoinGecko({len(price_map)})")
                print(f"[OK] CoinGecko 成功讀取 {len(price_map)} 檔幣種報價")
        else:
            print(f"[WARN] CoinGecko 報價受限 (HTTP {resp.status_code})，啟動 yfinance 備援")
    except Exception as e:
        print(f"[WARN] CoinGecko 連線異常，啟動 yfinance 備援: {e}")

    # 第二順位備援：若有幣種漏抓或 CoinGecko 限流，用 yfinance 自動補齊
    missing = [s for s in ALL_COINS if s not in price_map]
    if missing:
        yf_ok = 0
        for sym in missing:
            try:
                hist = yf.Ticker(f"{sym}-USD").history(period="10d")
                if hist is None or len(hist) < 2:
                    continue
                cur = float(hist["Close"].iloc[-1])
                prev_1d = float(hist["Close"].iloc[-2])
                prev_7d = float(hist["Close"].iloc[-8]) if len(hist) >= 8 else float(hist["Close"].iloc[0])
                price_map[sym] = {
                    "price": cur,
                    "chg_24h": ((cur - prev_1d) / prev_1d) * 100.0 if prev_1d else 0.0,
                    "chg_7d": ((cur - prev_7d) / prev_7d) * 100.0 if prev_7d else 0.0,
                }
                yf_ok += 1
            except Exception as e:
                print(f"[WARN] yfinance 備援讀取 {sym}-USD 失敗: {e}")
        if yf_ok:
            source_used.append(f"yfinance({yf_ok})")
            print(f"[OK] yfinance 備援補齊 {yf_ok} 檔幣種報價")

    return price_map, " + ".join(source_used) if source_used else "報價讀取失敗"


def fetch_market_mood():
    mood = {}
    # 1. Alternative.me 恐懼與貪婪指數
    try:
        r = requests.get("https://api.alternative.me/fng/?limit=2", timeout=10)
        if r.status_code == 200:
            data = r.json().get("data") or []
            if data:
                val = int(data[0].get("value", 0))
                raw_cls = data[0].get("value_classification", "")
                zh_cls = {
                    "Extreme Fear": "極度恐懼",
                    "Fear": "恐懼",
                    "Neutral": "中性",
                    "Greed": "貪婪",
                    "Extreme Greed": "極度貪婪",
                }.get(raw_cls, raw_cls)
                mood["fng_val"] = val
                mood["fng_label"] = zh_cls
                if len(data) > 1:
                    mood["fng_prev"] = int(data[1].get("value", val))
    except Exception as e:
        print(f"[WARN] 恐懼貪婪指數讀取失敗: {e}")

    # 2. CoinGecko 全球加密總市值與 BTC 市佔率
    try:
        r = requests.get("https://api.coingecko.com/api/v3/global", headers={"User-Agent": "CryptoRadar/1.1"}, timeout=10)
        if r.status_code == 200:
            g = r.json().get("data") or {}
            btc_dom = (g.get("market_cap_percentage") or {}).get("btc")
            mcap_chg = g.get("market_cap_change_percentage_24h_usd")
            total_mcap = (g.get("total_market_cap") or {}).get("usd")
            if btc_dom is not None:
                mood["btc_dom"] = round(float(btc_dom), 2)
            if mcap_chg is not None:
                mood["mcap_chg_24h"] = round(float(mcap_chg), 2)
            if total_mcap is not None:
                mood["total_mcap_t"] = round(float(total_mcap) / 1e12, 2)
    except Exception as e:
        print(f"[WARN] CoinGecko 全球總市值讀取失敗: {e}")

    return mood


# ==============================================================================
# 模組 2：加密新聞與產業大事件分類抓取
# ==============================================================================
def classify_crypto_news(title: str, summary: str, mode: str):
    title_l = (title or "").lower()
    text_l = f"{title} {summary}".lower()

    if any(bad in title_l for bad in NOISE_TITLE_WORDS):
        return None

    has_risk = has_keyword(text_l, SECURITY_RISK_KEYWORDS)
    has_macro = has_keyword(text_l, MACRO_INDUSTRY_KEYWORDS)
    has_coin = has_keyword(text_l, HOLDING_COIN_KEYWORDS)
    has_cat = has_keyword(text_l, CATALYST_KEYWORDS)

    # 1. 黑天鵝、資安駭客、脫鉤、暫停提幣（最高優先：紅色）
    if has_risk and (has_coin or has_macro or mode == "media"):
        return ("🚨 【資安駭客／脫鉤／重大風險】", 15158332)

    # 2. ETF 資金流、監管法案、穩定幣與總經流動性（橘色）
    if has_macro and (mode in ("gnews_macro", "gnews_tw") or has_cat or has_coin):
        return ("🏛️ 【ETF／監管／總經大事件】", 15105570)

    # 3. 持倉幣種重大催化劑（藍色）
    if has_coin and has_cat:
        return ("🪙 【持倉幣種重大催化劑】", 3447003)

    return None


def fetch_crypto_news(seen_set: set, initialized_sources: set, is_first_run: bool, new_ids: list):
    alerts = []
    samples = []
    recent_digest_headlines = []
    seen_titles = set()
    ok_sources = []
    failed_sources = []

    for src_name, url, mode in CRYPTO_FEEDS:
        if "news.google.com" in url:
            time.sleep(0.5)

        try:
            resp = requests.get(url, headers=NEWS_HEADERS, timeout=10)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            if not feed.entries:
                print(f"[WARN] {src_name} 回傳空內容，已跳過")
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

            res = classify_crypto_news(title, summary, mode)

            # 收集過去 24-48 小時的高訊號標題，供每日「產業與總經大事件綜合卡」統整
            if res and title.lower() not in seen_titles:
                seen_titles.add(title.lower())
                recent_digest_headlines.append((src_name, title))

            raw_id = entry.get("id") or entry.get("link") or title
            uid = hashlib.md5(f"crypto:{raw_id}".encode("utf-8")).hexdigest()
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

    return alerts, samples, recent_digest_headlines, ok_sources, failed_sources


def check_volatility_alerts(price_map: dict, alerted_moves: dict):
    """檢查 24 小時劇烈波動並套用 12 小時冷卻防洗版"""
    now_ts = int(time.time())
    triggered = []

    for sym in ALL_COINS:
        d = price_map.get(sym)
        if not d:
            continue
        pct = d["chg_24h"]
        threshold = MAJOR_MOVE_THRESHOLD if sym in MAJOR_COINS else ALT_MOVE_THRESHOLD
        if abs(pct) < threshold:
            continue

        prev = alerted_moves.get(sym) or {}
        last_ts = int(prev.get("ts", 0))
        last_pct = float(prev.get("pct", 0.0))
        hours_passed = (now_ts - last_ts) / 3600.0

        # 超過冷卻時間，或波動幅度比上次通知又擴大 5% 以上才推播
        if hours_passed >= MOVE_ALERT_COOLDOWN_HRS or (abs(pct) - abs(last_pct)) >= 5.0:
            triggered.append((sym, d["price"], pct, d["chg_7d"]))
            alerted_moves[sym] = {"ts": now_ts, "pct": round(pct, 2)}

    return triggered


def format_group_block(title: str, coins: list, price_map: dict) -> str:
    lines = []
    for sym in coins:
        d = price_map.get(sym)
        if not d:
            continue
        arrow = "🟢" if d["chg_24h"] >= 0 else "🔴"
        threshold = MAJOR_MOVE_THRESHOLD if sym in MAJOR_COINS else ALT_MOVE_THRESHOLD
        flag = " 🚨" if abs(d["chg_24h"]) >= threshold else ""
        lines.append(
            f"{arrow} `{sym:<4}` `{format_price(d['price'])}` "
            f"`24h {d['chg_24h']:+6.2f}%` `7d {d['chg_7d']:+6.2f}%`{flag}"
        )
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
        return True, [], set(), "", {}

    with open(SEEN_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    return (
        False,
        data.get("seen_ids", []),
        set(data.get("initialized_sources", [])),
        data.get("last_daily_summary_date", ""),
        data.get("alerted_moves", {}),
    )


def main():
    if not WEBHOOK_URL:
        raise ValueError("找不到 DISCORD_CRYPTO_WEBHOOK_URL，請檢查 GitHub Secrets 設定。")

    is_first_run, seen_ids, initialized_sources, last_summary_date, alerted_moves = load_state()
    seen_set = set(seen_ids)
    new_ids = []

    # 台灣時間（UTC+8），作為每日早報判斷基準
    tw_tz = datetime.timezone(datetime.timedelta(hours=8))
    now_tw = datetime.datetime.now(tw_tz)
    today_tw_str = now_tw.strftime("%Y-%m-%d")

    # 1. 抓取 9 檔持倉報價與全球市場情緒指標
    price_map, price_src = fetch_crypto_prices()
    mood = fetch_market_mood()

    # 2. 抓取加密媒體與產業／監管／資安新聞
    news_alerts, news_samples, recent_digest_headlines, ok_news, failed_news = fetch_crypto_news(
        seen_set, initialized_sources, is_first_run, new_ids
    )

    # 3. 檢查是否有 24h 劇烈波動
    vol_alerts = check_volatility_alerts(price_map, alerted_moves)

    # 每日台灣時間 08:00 後發一次早報＋產業大事件綜合（首次啟動與手動測試必定發送）
    should_send_daily = (
        bool(price_map)
        and (
            IS_MANUAL_RUN
            or is_first_run
            or (now_tw.hour >= 8 and today_tw_str != last_summary_date)
        )
    )

    need_ai = should_send_daily or bool(news_alerts) or is_first_run or IS_MANUAL_RUN
    candidate_models = discover_gemini_models() if (need_ai and GEMINI_API_KEY) else []

    # A. 發送【卡片 1：9 檔持倉早報＋情緒指標】＋【卡片 2：加密產業與總經大事件綜合】
    if should_send_daily:
        ai_market_note, ai_meta = summarize_daily_crypto_market(price_map, mood, candidate_models)

        sections = []
        if ai_market_note:
            sections.append(f"🧠 **AI 晨間盤勢脈動（`{ai_meta}`）：**\n{ai_market_note}")

        # 市場大盤與情緒列
        mood_parts = []
        if "fng_val" in mood:
            prev_txt = f" (昨 {mood['fng_prev']})" if "fng_prev" in mood else ""
            mood_parts.append(f"恐懼貪婪：**{mood['fng_val']} {mood['fng_label']}**{prev_txt}")
        if "btc_dom" in mood:
            mood_parts.append(f"BTC 市佔率：**{mood['btc_dom']}%**")
        if "total_mcap_t" in mood and "mcap_chg_24h" in mood:
            mood_parts.append(f"總市值：**${mood['total_mcap_t']}T** (`{mood['mcap_chg_24h']:+.2f}%`)")
        if mood_parts:
            sections.append("🌡️ **市場情緒與大盤指標：**\n" + " ｜ ".join(mood_parts))

        for grp_title, grp_list in CRYPTO_GROUPS:
            blk = format_group_block(grp_title, grp_list, price_map)
            if blk:
                sections.append(blk)

        if IS_MANUAL_RUN or is_first_run:
            sections.append(
                f"🩺 **雷達體檢**：報價 {len(price_map)}/{len(ALL_COINS)} 檔 ({price_src})｜"
                f"新聞 {len(ok_news)}/{len(CRYPTO_FEEDS)} 源"
                + (f"\n⚠️ 跳過來源：{'、'.join(failed_news)}" if failed_news else "")
            )

        has_big_move = any(
            abs(price_map[s]["chg_24h"]) >= (MAJOR_MOVE_THRESHOLD if s in MAJOR_COINS else ALT_MOVE_THRESHOLD)
            for s in price_map
        )
        daily_embed = {
            "title": f"🪙 加密貨幣持倉早報（{today_tw_str} {now_tw.strftime('%H:%M')}）",
            "description": "\n\n".join(sections)[:3950],
            "color": 15158332 if has_big_move else 3066993,
        }
        send_discord([daily_embed])
        print("卡片 1（加密持倉早報）已發送至 Discord。")
        time.sleep(1.0)

        # 獨立發送卡片 2：加密貨幣產業與總經大事件綜合
        industry_digest, ind_meta = synthesize_crypto_big_events(recent_digest_headlines, candidate_models)
        if industry_digest:
            industry_embed = {
                "title": f"🌍 加密貨幣產業與總經大事件綜合（{today_tw_str}）",
                "description": (
                    f"{industry_digest}\n\n"
                    f"📡 *由 `{ind_meta}` 彙整自過去 48 小時 {len(recent_digest_headlines)} 則高訊號加密／總經新聞*"
                )[:3950],
                "color": 15105570,  # 橘色
            }
            send_discord([industry_embed])
            print("卡片 2（加密產業大事件綜合）已發送至 Discord。")
            time.sleep(1.0)

        last_summary_date = today_tw_str

    # B. 非早報時段的 24 小時劇烈波動警報（避免與剛發過的早報重複洗版）
    elif vol_alerts and not is_first_run:
        lines = [
            f"{'🚀' if pct > 0 else '📉'} **{sym}**：`{format_price(p).strip()}`（24h **`{pct:+.2f}%`**｜7d `{chg7:+.2f}%`）"
            for sym, p, pct, chg7 in vol_alerts
        ]
        vol_embed = {
            "title": f"🚨 持倉幣種劇烈波動警報（{now_tw.strftime('%m/%d %H:%M')}）",
            "description": "\n".join(lines),
            "color": 15158332,
        }
        send_discord([vol_embed])
        print(f"已發送 {len(vol_alerts)} 檔幣種劇烈波動警報。")
        time.sleep(1.0)

    # C. 盤中即時快訊：資安駭客／脫鉤、ETF 與監管、持倉催化劑（單次上限 6 則防洗版）
    print(f"本次新命中加密快訊共 {len(news_alerts)} 則。")
    for tag, color, src, title, link, summary in news_alerts[:6]:
        ai_txt, _ = summarize_crypto_news(title, summary, tag, candidate_models)
        embed = build_alert_embed(tag, color, src, title, link, summary, ai_summary=ai_txt or "")
        send_discord([embed])
        time.sleep(1.5)

    # 儲存獨立狀態檔（crypto_seen.json，與旅遊、美股雷達完全隔離）
    state_to_save = {
        "seen_ids": (seen_ids + new_ids)[-5000:],
        "initialized_sources": sorted(initialized_sources),
        "last_daily_summary_date": last_summary_date,
        "alerted_moves": alerted_moves,
    }
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state_to_save, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
