"""
DeepPocket Tracker - News Monitor & Catalyst Engine (v8.0)
----------------------------------------------------------
Watches free crypto & macro RSS feeds (no API key needed) for HIGH-SIGNAL
fundamental catalysts (ETF inflows/outflows, Fed/CPI/Jobs macro shocks,
exchange listings/delistings, real hacks/exploits, SEC/regulatory rulings,
major upgrades/partnerships), filters out politics/clickbait/duplicate spam,
accurately scores Bullish vs Bearish direction, posts crystal-clear Discord
cards, and saves structured catalyst records to `recent_news.json` so
`screener.py` and `market_regime.py` actively trade WITH breaking news.
"""

import calendar
import hashlib
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import requests

try:
    import feedparser
except ImportError:
    feedparser = None

from quality_filter import get_quality_symbols, DEFAULT_TOP_N

# ----------------------------- CONFIG ---------------------------------

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
_PKT_TZ = ZoneInfo("Asia/Karachi")

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}

RSS_FEEDS = [
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://www.theblock.co/rss.xml",
    "https://cryptopotato.com/feed/",
    "https://news.google.com/rss/search?q=cryptocurrency+OR+bitcoin+OR+ethereum+OR+crypto+etf+when:1d&hl=en-US&gl=US&ceid=US:en",
    # US / world macro tape (Fed, inflation, tariffs, recession, geopolitics) - only headlines that also hit
    # CRYPTO_OR_MACRO_RELEVANCE survive is_noise_headline(), so this widens macro coverage without adding noise.
    "https://news.google.com/rss/search?q=federal+reserve+OR+inflation+OR+tariff+OR+recession+OR+stock+market+OR+geopolitics+when:1d&hl=en-US&gl=US&ceid=US:en",
]

EXCLUDED_BASE_ASSETS = set()

COIN_NAME_TO_TICKER = {
    "bitcoin": "BTC", "ethereum": "ETH", "solana": "SOL",
    "binance coin": "BNB", "bnb chain": "BNB", "ripple": "XRP",
    "cardano": "ADA", "avalanche": "AVAX", "dogecoin": "DOGE",
    "polkadot": "DOT", "chainlink": "LINK", "polygon": "POL",
    "uniswap": "UNI", "litecoin": "LTC", "near protocol": "NEAR",
    "aptos": "APT", "arbitrum": "ARB", "optimism": "OP",
    "sui network": "SUI", "injective": "INJ", "celestia": "TIA",
    "bittensor": "TAO", "render": "RENDER", "fetch.ai": "FET",
    "aave": "AAVE", "makerdao": "MKR", "lido": "LDO",
    "pendle": "PENDLE", "ethena": "ENA", "ondo": "ONDO",
    "toncoin": "TON", "tron": "TRX", "stellar": "XLM",
    "hedera": "HBAR", "cosmos": "ATOM", "filecoin": "FIL",
    "immutable": "IMX", "arweave": "AR", "vechain": "VET",
    "zcash": "ZEC", "monero": "XMR", "algorand": "ALGO",
    "worldcoin": "WLD", "jupiter": "JUP", "pyth": "PYTH",
    "sei network": "SEI", "starknet": "STRK", "eigenlayer": "EIGEN",
}

# Reject clickbait, politics, sports-betting noise, and hypotheticals that previously spammed Discord
NOISE_REJECT_PATTERNS = (
    "sports betting", "prediction markets", "bernie sanders", "superintelligence",
    "price prediction", "what happens if", "could satoshi", "why i bought",
    "sponsored", "press release", "opinion:", "top 5 altcoins", "best meme coins",
    "meme coin", "casino", "gambling",
)

CRYPTO_OR_MACRO_RELEVANCE = (
    "bitcoin", "btc", "ethereum", "eth", "crypto", "etf", "ibit", "fbtc",
    "blackrock", "fidelity", "binance", "coinbase", "sec ", "federal reserve",
    "fed rate", "fomc", "powell", "cpi", "inflation", "nonfarm", "payroll",
    "jobs", "treasury yield", "rate cut", "rate hike", "tariff", "recession",
    "stablecoin", "blockchain", "solana", "xrp", "bnb", "chainlink", "defi",
)

NEWS_CATEGORIES = {
    "Listing": [
        "lists", "listing", "to list", "will list", "adds trading", "launches trading",
        "binance lists", "coinbase lists", "upbit lists", "perpetual futures for",
    ],
    "Delisting": [
        "delist", "delisting", "removes trading", "suspends trading", "will delist",
    ],
    "Hack / Exploit": [
        "hack", "hacked", "exploit", "exploited", "drained", "rug pull", "rugpull",
        "stolen", "breach", "security incident", "private key compromised",
    ],
    "ETF / Institutional Flow": [
        "etf inflow", "etf inflows", "etf outflow", "etf outflows", "spot etf",
        "files for etf", "etf approval", "blackrock", "ibit", "fbtc", "fidelity",
        "microstrategy", "strategy buys", "institutional buying", "whale bought",
        "whale accumulation", "treasury reserve", "bitcoin etf", "crypto etf",
    ],
    "Macro / Fed / CPI": [
        "federal reserve", "fed rate", "rate cut", "rate hike", "fomc", "jerome powell",
        "cpi inflation", "cpi data", "core cpi", "nonfarm payroll", "jobless claims",
        "us treasury yield", "pce inflation", "tariff", "us economy loses", "us jobs",
    ],
    "Regulation": [
        "sec charges", "sec sues", "sec approves", "sec drops", "lawsuit",
        "cftc charges", "banned", "ban on", "settles with sec", "class action",
        "doj charges", "stablecoin bill", "crypto bill",
    ],
    "Mainnet / Upgrade": [
        "mainnet launch", "mainnet live", "hard fork", "token burn", "token buyback",
        "major upgrade", "v2 launch", "v3 launch", "v4 launch", "staking upgrade",
        "token unlock",
    ],
    "Partnership": [
        "partners with", "partnership with", "teams up with", "collaborat", "integrat",
        "selected by", "adopts",
    ],
}

MARKET_WIDE_CATEGORIES = {"Macro / Fed / CPI", "ETF / Institutional Flow", "Regulation"}

REQUEST_TIMEOUT = 15
STATE_FILE = os.path.join(os.path.dirname(__file__), "..", "seen_news.txt")
SEEN_CACHE_MAX = 800

IMPACT_BY_CATEGORY = {
    "Listing": "Bullish",
    "Delisting": "Bearish",
    "Hack / Exploit": "Bearish",
    "Partnership": "Bullish",
    "Mainnet / Upgrade": "Bullish",
}

GENERAL_BEARISH_KEYWORDS = [
    "outflow", "outflows", "exodus", "hemorrhage", "bleed", "bleeding", "sheds",
    "lose $", "loses $", "losses", "worst day", "exit in", "etf exit", "investor exit",
    "withdraw", "redemption", "sell-off", "selloff", "sell off", "dump", "crash",
    "crashes", "plunge", "plunges", "tumble", "tumbles", "slides", "slumps",
    "breaks below", "falls below", "drops 50%", "drops ", "sinks below",
    "rate hike", "hikes rates", "hawkish", "hotter inflation", "inflation rises",
    "loses 6,000 jobs", "jobs stall", "recession", "tariff", "yields surge",
    "hacked", "exploit", "drained", "breach", "bankruptcy", "insolven", "delist",
    "sec sues", "sec charges", "doj charges", "quantum selloff", "quantum fears",
    "record low", "panic", "liquidat",
]

GENERAL_BULLISH_KEYWORDS = [
    "inflow", "inflows", "rate cut", "cuts rates", "dovish", "inflation cools",
    "inflation slows", "cpi lower", "sec approves", "etf approval", "approves",
    "files for", "files s-1", "strategic reserve", "buys bitcoin", "whale bought",
    "whale accumulation", "binance lists", "coinbase lists", "upbit lists",
    "all-time high", "record high", "surges", "rallies", "rebounds", "breakout",
    "adds support", "partners with", "partnership", "token burn", "buyback",
]

HIGH_IMPACT_KEYWORDS = (
    "etf outflow", "etf outflows", "etf inflow", "etf inflows", "exodus", "hemorrhage",
    "rate hike", "rate cut", "fomc", "cpi", "nonfarm", "payroll", "jobs",
    "sec charges", "sec sues", "sec approves", "hack", "hacked", "exploit", "drained",
    "delist", "binance lists", "coinbase lists", "breaks below", "crashes", "plunges",
    "record outflow", "etf exit", "worst day", "billion in losses", "tariff", "recession",
)

RECENT_NEWS_FILE = os.path.join(os.path.dirname(__file__), "..", "recent_news.json")
RECENT_NEWS_RETENTION_HOURS = 72
SIMILARITY_DEDUPE_HOURS = 12
SIMILARITY_THRESHOLD = 0.52


def _fmt_pkt(ts=None):
    dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts else datetime.now(timezone.utc)
    return dt.astimezone(_PKT_TZ).strftime("%Y-%m-%d %H:%M PKT")


def get_coin_universe():
    """Base assets pulled from Binance's tradable USDT pairs, intersected with quality filter."""
    resp = requests.get("https://data-api.binance.vision/api/v3/exchangeInfo", timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    bases = set()
    for s in data["symbols"]:
        if s["status"] == "TRADING" and s["quoteAsset"] == "USDT" and s["isSpotTradingAllowed"]:
            base = s["baseAsset"]
            if base in EXCLUDED_BASE_ASSETS or len(base) < 2:
                continue
            bases.add(base.upper())

    quality_symbols = get_quality_symbols(DEFAULT_TOP_N)
    if quality_symbols is not None:
        filtered = bases & quality_symbols
        filtered |= (bases & set(COIN_NAME_TO_TICKER.values()))
        bases = filtered
    else:
        print("Quality filter unavailable this run -- proceeding without it (fundamentals check skipped).")
    return bases


def is_noise_headline(title):
    t = str(title or "").lower()
    if any(p in t for p in NOISE_REJECT_PATTERNS):
        return True
    if not any(k in t for k in CRYPTO_OR_MACRO_RELEVANCE):
        return True
    return False


def find_category(text):
    text_lower = str(text or "").lower()
    if any(p in text_lower for p in NOISE_REJECT_PATTERNS):
        return None
    for category, keywords in NEWS_CATEGORIES.items():
        for kw in keywords:
            if kw in text_lower:
                return category
    return None


def determine_impact(category, text_lower):
    """Accurate directional impact scoring (v8.0).
    Explicitly catches bearish ETF exits/losses/hemorrhage/crashes instead of defaulting to Bullish."""
    t = str(text_lower or "").lower()
    bear_hits = sum(1 for kw in GENERAL_BEARISH_KEYWORDS if kw in t)
    bull_hits = sum(1 for kw in GENERAL_BULLISH_KEYWORDS if kw in t)

    if category in {"Delisting", "Hack / Exploit"}:
        return "Bearish"

    if category in {"ETF / Institutional Flow", "Macro / Fed / CPI", "Regulation"}:
        if bear_hits > bull_hits:
            return "Bearish"
        if bull_hits > bear_hits:
            return "Bullish"
        if bear_hits > 0:
            return "Bearish"
        return "Mixed"

    if category == "Mainnet / Upgrade" and "token unlock" in t:
        return "Bearish"

    if bear_hits > bull_hits and bear_hits >= 2:
        return "Bearish"
    return IMPACT_BY_CATEGORY.get(category, "Mixed")


def determine_severity(category, title, impact):
    t = str(title or "").lower()
    if impact == "Mixed":
        return "LOW"
    if category in {"Hack / Exploit", "Delisting", "Listing"}:
        return "HIGH"
    if any(kw in t for kw in HIGH_IMPACT_KEYWORDS):
        return "HIGH"
    if category in {"ETF / Institutional Flow", "Macro / Fed / CPI"}:
        return "MEDIUM"
    return "MEDIUM"


AMBIGUOUS_TICKERS = {"ONE", "GAS", "SUN", "WIN", "HOT", "FUN", "KEY", "AMP", "FOR", "OUT", "NOW", "NEW", "ACT", "THE", "CAT", "DOG", "AI"}


def find_mentioned_coin(text, universe, category=None):
    """Look for a coin ticker (e.g. '$ARB' or 'ARB') or full project name."""
    tokens = re.findall(r"\$?[A-Za-z0-9]{2,10}", text)
    for token in tokens:
        has_dollar = token.startswith("$")
        clean = token.lstrip("$").upper()
        if clean not in universe:
            continue
        if clean in AMBIGUOUS_TICKERS and not (has_dollar or token.isupper()):
            continue
        if has_dollar or token.isupper():
            return clean

    text_lower = text.lower()
    for name, ticker in COIN_NAME_TO_TICKER.items():
        if ticker in universe and re.search(r"\b" + re.escape(name) + r"\b", text_lower):
            return ticker

    for token in tokens:
        clean = token.lstrip("$").upper()
        if clean in universe and clean not in AMBIGUOUS_TICKERS and len(clean) >= 3:
            return clean

    if category in MARKET_WIDE_CATEGORIES and "BTC" in universe:
        return "BTC"
    return None


def _clean_title(title):
    return re.sub(r"\s+[-–|]\s+[^-–|]{2,45}$", "", str(title or "")).strip()


def _title_tokens(title):
    stop = {"the", "and", "for", "with", "that", "from", "this", "into", "amid", "after", "over", "under", "news", "today", "price", "crypto"}
    words = re.findall(r"[a-z0-9]{3,}", _clean_title(title).lower())
    return {w for w in words if w not in stop}


def is_similar_recent_story(title, recent_entries, now_ts=None):
    """Prevent 6 outlets from spamming Discord with the exact same headline."""
    now_ts = now_ts or time.time()
    cutoff = now_ts - SIMILARITY_DEDUPE_HOURS * 3600
    toks = _title_tokens(title)
    if len(toks) < 3:
        return False
    for entry in recent_entries:
        ts = float(entry.get("timestamp") or 0)
        if ts < cutoff:
            continue
        other = _title_tokens(entry.get("title", ""))
        if not other:
            continue
        inter = len(toks & other)
        union = len(toks | other)
        if union > 0 and (inter / union) >= SIMILARITY_THRESHOLD:
            return True
    return False


def _entry_published_ts(entry, fallback_ts):
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        try:
            ts = float(calendar.timegm(parsed))
            if ts > 0:
                return ts
        except (TypeError, ValueError, OverflowError):
            pass
    return fallback_ts


def _parse_xml_bytes(xml_bytes, fallback_title=""):
    root = ET.fromstring(xml_bytes)
    feed_title = (root.findtext("./channel/title") or root.findtext("{http://www.w3.org/2005/Atom}title") or fallback_title).strip()
    entries = []
    for item in root.findall(".//item"):
        entries.append({
            "title": (item.findtext("title") or "").strip(),
            "link": (item.findtext("link") or "").strip(),
            "summary": (item.findtext("description") or "").strip(),
        })
    if not entries:
        ns = "{http://www.w3.org/2005/Atom}"
        for entry in root.findall(f".//{ns}entry"):
            link_el = entry.find(f"{ns}link")
            link = (link_el.get("href") if link_el is not None else "") or (entry.findtext(f"{ns}link") or "")
            entries.append({
                "title": (entry.findtext(f"{ns}title") or "").strip(),
                "link": link.strip(),
                "summary": (entry.findtext(f"{ns}summary") or entry.findtext(f"{ns}content") or "").strip(),
            })
    return SimpleNamespace(feed={"title": feed_title}, entries=entries)


def fetch_feed(feed_url):
    try:
        resp = requests.get(feed_url, headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT)
        if resp.status_code == 200 and resp.content:
            if feedparser is not None:
                parsed = feedparser.parse(resp.content)
                if getattr(parsed, "entries", None):
                    return parsed
            return _parse_xml_bytes(resp.content, fallback_title=feed_url)
    except Exception:
        pass
    if feedparser is not None:
        return feedparser.parse(feed_url)
    return SimpleNamespace(feed={"title": feed_url}, entries=[])


# ----------------------------- STATE ---------------------------------

def headline_hash(title, link):
    norm_title = re.sub(r"\s+", " ", _clean_title(title).lower())
    return hashlib.sha256(norm_title.encode("utf-8")).hexdigest()


def load_seen():
    if not os.path.exists(STATE_FILE):
        return []
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def save_seen(seen_list):
    trimmed = seen_list[-SEEN_CACHE_MAX:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(trimmed) + ("\n" if trimmed else ""))


def load_recent_news_state():
    if not os.path.exists(RECENT_NEWS_FILE):
        return []
    try:
        with open(RECENT_NEWS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (ValueError, OSError):
        return []


def save_recent_news_state(entries):
    cutoff = time.time() - RECENT_NEWS_RETENTION_HOURS * 3600
    trimmed = [e for e in entries if e.get("timestamp", 0) >= cutoff]
    with open(RECENT_NEWS_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, indent=1)


def record_recent_news(entries, coin, category, impact, title, link, severity="MEDIUM", published_ts=None):
    now = time.time()
    entries.append({
        "coin": coin,
        "category": category,
        "impact": impact,
        "severity": severity,
        "title": _clean_title(title),
        "link": link,
        "timestamp": now,
        "published_ts": published_ts or now,
    })


# ----------------------------- DISCORD ---------------------------------

def send_news_alert(coin, category, title, link, source, impact, severity="MEDIUM"):
    if not DISCORD_WEBHOOK_URL:
        print(f"No DISCORD_WEBHOOK_URL set, skipping send. [{severity} {impact}] [{category}] {coin}: {title}")
        return
    if severity == "LOW" or impact == "Mixed":
        return

    clean_t = _clean_title(title)
    is_bear = impact == "Bearish"
    is_bull = impact == "Bullish"
    color = 15158332 if is_bear else (3066993 if is_bull else 15844367)
    sev_badge = "🚨 HIGH IMPACT" if severity == "HIGH" else "📰 MARKET NEWS"
    dir_badge = "🔴 BEARISH" if is_bear else ("🟢 BULLISH" if is_bull else "🟡 MIXED")
    scope_txt = "BTC / Overall Market" if coin == "BTC" else f"{coin}/USDT"

    if is_bear:
        bot_action = (
            "📉 **SHORT Catalyst Active:** Favors SHORT setups (+8 Catalyst Boost) · "
            "Counter-news LONGs guarded/blocked."
        )
    elif is_bull:
        bot_action = (
            "📈 **LONG Catalyst Active:** Favors LONG setups (+8 Catalyst Boost) · "
            "Counter-news SHORTs guarded/blocked."
        )
    else:
        bot_action = "ℹ️ Informational only — monitor price action before entry."

    embed = {
        "title": f"{sev_badge} · {dir_badge} ({scope_txt})",
        "description": f"**[{clean_t}]({link})**",
        "color": color,
        "fields": [
            {"name": "Category", "value": category, "inline": True},
            {"name": "Asset / Scope", "value": scope_txt, "inline": True},
            {"name": "Market Impact", "value": f"{dir_badge} ({severity})", "inline": True},
            {"name": "🤖 How DeepPocket Bot Uses This News", "value": bot_action, "inline": False},
        ],
        "footer": {"text": f"Source: {str(source)[:45]} · {_fmt_pkt()} · DeepPocket News Catalyst Engine v8.0"},
    }
    try:
        resp = requests.post(DISCORD_WEBHOOK_URL, json={"embeds": [embed]}, timeout=REQUEST_TIMEOUT)
        if resp.status_code >= 300:
            print(f"Discord send failed ({resp.status_code}): {resp.text}", file=sys.stderr)
    except requests.RequestException as e:
        print(f"Discord send error: {e}", file=sys.stderr)


# ----------------------------- MAIN ---------------------------------

def main():
    print("DeepPocket Tracker News Catalyst Engine v8.0: starting scan...")
    try:
        universe = get_coin_universe()
    except requests.RequestException as e:
        print(f"Failed to fetch coin universe: {e}", file=sys.stderr)
        sys.exit(1)

    seen = load_seen()
    seen_set = set(seen)
    new_seen = list(seen)
    recent_news_entries = load_recent_news_state()
    alerts_sent = 0
    max_alerts_per_run = 4

    for feed_url in RSS_FEEDS:
        try:
            parsed = fetch_feed(feed_url)
        except Exception as e:
            print(f"Feed error {feed_url}: {e}", file=sys.stderr)
            continue

        source_name = getattr(parsed, "feed", {}).get("title", feed_url) if hasattr(parsed, "feed") else feed_url
        entries = getattr(parsed, "entries", []) or []

        for entry in entries[:35]:
            title = (entry.get("title") or "").strip()
            link = (entry.get("link") or "").strip()
            summary = (entry.get("summary") or entry.get("description") or "")
            if not title or not link:
                continue

            h = headline_hash(title, link)
            if h in seen_set:
                continue

            if is_noise_headline(title):
                new_seen.append(h)
                seen_set.add(h)
                continue

            combined_text = f"{title} {summary[:240]}"
            category = find_category(title) or find_category(combined_text)
            if not category:
                new_seen.append(h)
                seen_set.add(h)
                continue

            coin = find_mentioned_coin(title, universe, category=category) or find_mentioned_coin(combined_text, universe, category=category)
            if not coin:
                new_seen.append(h)
                seen_set.add(h)
                continue

            if is_similar_recent_story(title, recent_news_entries):
                new_seen.append(h)
                seen_set.add(h)
                continue

            impact = determine_impact(category, title.lower())
            if impact == "Mixed":
                impact = determine_impact(category, combined_text.lower())
            severity = determine_severity(category, title, impact)
            pub_ts = _entry_published_ts(entry, time.time())

            record_recent_news(recent_news_entries, coin, category, impact, title, link, severity=severity, published_ts=pub_ts)
            if severity in {"HIGH", "MEDIUM"} and impact != "Mixed" and alerts_sent < max_alerts_per_run:
                print(f"NEWS CATALYST [{severity} {impact}] [{category}] {coin}: {_clean_title(title)}")
                send_news_alert(coin, category, title, link, source_name, impact, severity=severity)
                alerts_sent += 1
                time.sleep(0.3)

            new_seen.append(h)
            seen_set.add(h)

    save_seen(new_seen)
    save_recent_news_state(recent_news_entries)
    print(f"News Catalyst scan complete. {alerts_sent} high-signal alert(s) sent.")


if __name__ == "__main__":
    main()
