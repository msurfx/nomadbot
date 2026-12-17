"""Serve the Nomad Bot dashboard locally, plus prices, candles, and wallet info.

Usage:  python scripts/serve_dashboard.py
Then open: http://localhost:8787

Data sources (all no-auth free tiers):
  prices     — CoinGecko
  candles    — CryptoCompare (primary) with CoinGecko fallback
  wallet     — Helius if HELIUS_API_KEY in .env, else public Solana mainnet RPC
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

# News — free RSS feeds (no API key, no new deps: stdlib XML parser)
import xml.etree.ElementTree as _ET
from email.utils import parsedate_to_datetime as _parse_rfc822

NEWS_TICKER_RE = re.compile(r'\b(SOL|BTC|ETH|JUP|BONK|JTO|WIF|USDC|PYTH)\b')
RSS_FEEDS = [
    ("Decrypt",        "https://decrypt.co/feed"),
    ("Cointelegraph",  "https://cointelegraph.com/rss"),
    ("The Defiant",    "https://thedefiant.io/api/feed"),
    # CoinDesk 429s from Vercel IPs — swapped for The Block
    ("The Block",      "https://www.theblock.co/rss.xml"),
]
RSS_NS = {
    "media":   "http://search.yahoo.com/mrss/",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc":      "http://purl.org/dc/elements/1.1/",
    "atom":    "http://www.w3.org/2005/Atom",
}
_UA = "Mozilla/5.0 (NomadBot/1.0; +https://nomadbot-6ddk.vercel.app)"


def _rss_image(item):
    for tag in ("media:content", "media:thumbnail"):
        for el in item.findall(tag, RSS_NS):
            if el.get("url"):
                return el.get("url")
    for enc in item.findall("enclosure"):
        if (enc.get("type") or "").startswith("image/") and enc.get("url"):
            return enc.get("url")
    for tag in ("{%s}encoded" % RSS_NS["content"], "description"):
        el = item.find(tag)
        if el is not None and el.text:
            m = re.search(r'<img[^>]+src=["\']([^"\']+)', el.text, re.I)
            if m:
                return m.group(1)
    return None


def _rss_date(s):
    if not s:
        return int(time.time())
    try:
        return int(_parse_rfc822(s).timestamp())
    except Exception:
        return int(time.time())


def _strip_html(s):
    if not s:
        return ""
    s = re.sub(r'<[^>]+>', ' ', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def fetch_news() -> dict:
    """Pull latest crypto news from multiple free RSS feeds, enrich each
    article with live CoinGecko prices for the tokens it mentions.
    Returns per-feed status in _debug so empty results can be diagnosed live."""
    all_items = []
    debug = []
    # Browser-like UA — some RSS hosts (Cointelegraph, CoinDesk) reject
    # requests with "python-requests" or short UAs.
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                      "Version/17.0 Safari/605.1.15",
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
    }
    for source_name, url in RSS_FEEDS:
        feed_dbg = {"source": source_name, "url": url}
        try:
            r = requests.get(url, timeout=8, headers=headers, allow_redirects=True)
            feed_dbg["http"] = r.status_code
            feed_dbg["bytes"] = len(r.content)
            r.raise_for_status()
            root = _ET.fromstring(r.content)
            feed_dbg["root_tag"] = root.tag
            items = root.findall(".//item") or root.findall(".//atom:entry", RSS_NS)
            feed_dbg["items_found"] = len(items)
            added = 0

            def _first(elem, *paths):
                # Explicit `is not None` — Element objects with text but no
                # sub-children evaluate as False in `or`, which silently
                # throws out every article. Do NOT use `a or b` here.
                for p in paths:
                    found = elem.find(p, RSS_NS) if ":" in p else elem.find(p)
                    if found is not None:
                        return found
                return None

            for item in items[:8]:
                title_el = _first(item, "title", "atom:title")
                link_el  = _first(item, "link", "atom:link", "guid")
                desc_el  = _first(item, "description", "atom:summary",
                                        "{%s}encoded" % RSS_NS["content"])
                pub_el   = _first(item, "pubDate", "atom:published",
                                        "atom:updated", "dc:date")

                title = (title_el.text or "").strip() if title_el is not None else ""
                link = ""
                if link_el is not None:
                    link = (link_el.text or link_el.get("href") or "").strip()
                body_text = _strip_html(desc_el.text if desc_el is not None else "")

                if not title or not link:
                    continue

                all_items.append({
                    "id": link,
                    "title": title,
                    "url": link,
                    "image": _rss_image(item),
                    "source": source_name,
                    "published_on": _rss_date(pub_el.text if pub_el is not None else None),
                    "body": body_text[:260],
                })
                added += 1
            feed_dbg["added"] = added
        except Exception as e:
            feed_dbg["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            print(f"  [news] {source_name} failed: {e}", file=sys.stderr)
        debug.append(feed_dbg)

    # Newest first, cap at 24
    all_items.sort(key=lambda a: a.get("published_on", 0), reverse=True)
    all_items = all_items[:24]

    # Enrich tokens with live prices
    try:
        prices = fetch_prices()
    except Exception:
        prices = {}

    pos = {"surge", "rally", "soar", "gain", "jump", "pump", "bullish", "high",
           "breakthrough", "record", "up", "boom", "climb", "advance", "win"}
    neg = {"crash", "dump", "plunge", "fall", "drop", "bearish", "low", "down",
           "sell", "loss", "decline", "slump", "tumble", "sink", "hack", "exploit"}
    sentiment_by_coin: dict[str, list[int]] = {}

    for art in all_items:
        body_text = art["title"] + " " + art["body"]
        tickers = sorted(set(NEWS_TICKER_RE.findall(body_text.upper())))
        tokens = []
        for sym in tickers[:4]:
            info = prices.get(f"{sym}/USD")
            if info:
                tokens.append({
                    "symbol": sym,
                    "price": info.get("price"),
                    "change_24h": info.get("change_24h"),
                })
        art["tokens"] = tokens
        words = set(w.strip(".,!?()[]\"'").lower() for w in body_text.split())
        score = len(words & pos) - len(words & neg)
        for t in tokens:
            sentiment_by_coin.setdefault(t["symbol"], []).append(score)

    sentiment = {
        k: round(sum(v) / max(len(v), 1) / 3.0, 2)
        for k, v in sentiment_by_coin.items()
    }

    return {
        "articles": all_items,
        "sentiment_by_coin": sentiment,
        "generated_at": int(time.time()),
        "_debug": debug,
    }

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# HTML lives in /public (Vercel serves /public/* statically; local server
# reads the same files). Falls back to /dashboard if /public is missing.
PUBLIC_DIR = ROOT / "public"
LEGACY_DIR = ROOT / "dashboard"
_HTML_ROOT = PUBLIC_DIR if PUBLIC_DIR.exists() else LEGACY_DIR
DASHBOARD = _HTML_ROOT / "index.html"
ABOUT = _HTML_ROOT / "about.html"
PORT = 8787

# CoinGecko: free public API by default. If COINGECKO_API_KEY is set in the
# env (e.g. the hackathon Analyst key), swap to the Pro host and auth header
# automatically — no code change needed on key arrival. Supports both the
# Analyst/Pro key ("x-cg-pro-api-key") and the Demo key ("x-cg-demo-api-key"):
# set COINGECKO_PLAN to "demo" to use the demo auth header instead.
_CG_KEY = os.environ.get("COINGECKO_API_KEY", "").strip()
_CG_PLAN = os.environ.get("COINGECKO_PLAN", "pro").strip().lower()
if _CG_KEY and _CG_PLAN != "demo":
    COINGECKO = "https://pro-api.coingecko.com/api/v3"
    _CG_HEADERS = {"x-cg-pro-api-key": _CG_KEY}
elif _CG_KEY:
    COINGECKO = "https://api.coingecko.com/api/v3"
    _CG_HEADERS = {"x-cg-demo-api-key": _CG_KEY}
else:
    COINGECKO = "https://api.coingecko.com/api/v3"
    _CG_HEADERS = {}


def _cg_get(path: str, params: dict | None = None, timeout: int = 10):
    """CoinGecko GET with auto Pro/Demo/public routing based on env."""
    return requests.get(f"{COINGECKO}{path}", params=params or {},
                        headers=_CG_HEADERS, timeout=timeout)


COINGECKO_IDS = {
    "SOL/USD": "solana",
    "BTC/USD": "bitcoin",
    "ETH/USD": "ethereum",
    "JUP/USD": "jupiter-exchange-solana",
    "ZEC/USD": "zcash",
}

CRYPTOCOMPARE = "https://min-api.cryptocompare.com/data/v2"
TIMEFRAMES_CC = {
    "1m":  ("histominute", 1,   300),
    "5m":  ("histominute", 5,   288),
    "15m": ("histominute", 15,  192),
    "1h":  ("histohour",   1,   168),
    "4h":  ("histohour",   4,   180),
    "1d":  ("histoday",    1,   120),
}

# Kraken REST OHLC — primary (reliable, no auth, true interval control)
KRAKEN = "https://api.kraken.com/0/public/OHLC"
KRAKEN_INTERVAL_MIN = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}
KRAKEN_PAIRS = {
    "SOL": "SOLUSD",
    "BTC": "XBTUSD",
    "ETH": "ETHUSD",
    "ZEC": "ZECUSD",
    # JUP isn't on Kraken; falls through to CoinGecko
}

# Jupiter-style TF -> CoinGecko days (CG picks the resolution for us)
TIMEFRAMES_CG = {
    "1m":  1,
    "5m":  1,
    "15m": 1,
    "1h":  7,
    "4h":  30,
    "1d":  90,
}

# Solana RPC — switchable per-request via ?network=mainnet|devnet
HELIUS_KEY = os.environ.get("HELIUS_API_KEY", "").strip()
SOLANA_RPC_MAINNET = (
    f"https://mainnet.helius-rpc.com/?api-key={HELIUS_KEY}"
    if HELIUS_KEY else "https://api.mainnet-beta.solana.com"
)
SOLANA_RPC_DEVNET = (
    f"https://devnet.helius-rpc.com/?api-key={HELIUS_KEY}"
    if HELIUS_KEY else "https://api.devnet.solana.com"
)
SOLANA_RPC = SOLANA_RPC_MAINNET  # default, overridable per call
print(f"  RPC mainnet: {'Helius' if HELIUS_KEY else 'public mainnet-beta'}")
print(f"  RPC devnet : {'Helius' if HELIUS_KEY else 'public devnet'}")

USDC_MINT_MAINNET = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDC_MINT_DEVNET  = "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"  # Circle devnet USDC
USDC_MINT = USDC_MINT_MAINNET  # legacy alias
SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"

# Ticker icon sources
ICON_URLS = {
    "SOL": "https://assets.coingecko.com/coins/images/4128/small/solana.png",
    "BTC": "https://assets.coingecko.com/coins/images/1/small/bitcoin.png",
    "ETH": "https://assets.coingecko.com/coins/images/279/small/ethereum.png",
    "JUP": "https://assets.coingecko.com/coins/images/34188/small/jup.png",
    "ZEC": "https://assets.coingecko.com/coins/images/486/small/circle-zcash-color.png",
}
ICON_FALLBACK_COLOR = {
    "SOL": "#9945FF", "JUP": "#FBA43A", "BTC": "#F7931A",
    "ETH": "#627EEA", "ZEC": "#F7B618",
}

# In-memory armed trades (per-session; cleared on server restart).
_armed_trades: list[dict] = []
_trade_id_counter = 0

_cache: dict[str, tuple[float, bytes]] = {}


def cached(key: str, ttl: float, fetch):
    now = time.time()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    body = fetch()
    _cache[key] = (now + ttl, body)
    return body


def fetch_prices() -> dict:
    ids = ",".join(COINGECKO_IDS.values())
    r = _cg_get(
        "/simple/price",
        params={"ids": ids, "vs_currencies": "usd", "include_24hr_change": "true"},
    )
    r.raise_for_status()
    data = r.json()
    out = {}
    for sym, cg_id in COINGECKO_IDS.items():
        info = data.get(cg_id, {})
        if "usd" in info:
            out[sym] = {"price": info["usd"], "change_24h": info.get("usd_24h_change")}
    return out


def fetch_candles_cc(symbol: str, tf: str) -> list[dict]:
    endpoint, aggregate, limit = TIMEFRAMES_CC[tf]
    base = symbol.split("/")[0]
    r = requests.get(
        f"{CRYPTOCOMPARE}/{endpoint}",
        params={"fsym": base, "tsym": "USD", "limit": limit, "aggregate": aggregate},
        timeout=15,
    )
    r.raise_for_status()
    body = r.json()
    if body.get("Response") != "Success":
        raise RuntimeError(body.get("Message") or "cryptocompare error")
    bars = body["Data"]["Data"]
    out = []
    for bar in bars:
        if (bar.get("open") in (0, None)) and (bar.get("close") in (0, None)):
            continue
        out.append({
            "time": int(bar["time"]),
            "open": bar["open"], "high": bar["high"],
            "low": bar["low"], "close": bar["close"],
            "volume": bar.get("volumefrom", 0) or 0,
        })
    return out


def fetch_candles_cg(symbol: str, tf: str) -> list[dict]:
    """CoinGecko fallback. OHLC endpoint has no volume, so we pull volume from
    /market_chart and best-effort-match it to each candle by nearest timestamp.
    """
    days = TIMEFRAMES_CG.get(tf, 7)
    cg_id = COINGECKO_IDS.get(symbol)
    if not cg_id:
        raise ValueError(f"unknown symbol {symbol}")
    r = _cg_get(
        f"/coins/{cg_id}/ohlc",
        params={"vs_currency": "usd", "days": days},
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json()
    candles = [
        {"time": int(row[0] / 1000), "open": row[1], "high": row[2],
         "low": row[3], "close": row[4], "volume": 0}
        for row in rows
    ]

    # Best-effort volume: /market_chart returns [[ms, usd_volume], ...]
    try:
        rv = _cg_get(
            f"/coins/{cg_id}/market_chart",
            params={"vs_currency": "usd", "days": days},
            timeout=15,
        )
        rv.raise_for_status()
        vol_rows = rv.json().get("total_volumes", [])
        if vol_rows and candles:
            vol_by_sec = [(int(v[0] / 1000), float(v[1])) for v in vol_rows]
            # Scale USD volume to a "base-asset-shaped" number using close price
            # so the histogram's magnitudes feel right relative to OHLC
            j = 0
            for c in candles:
                while j < len(vol_by_sec) - 1 and vol_by_sec[j + 1][0] <= c["time"]:
                    j += 1
                usd_vol = vol_by_sec[j][1]
                c["volume"] = usd_vol / max(c["close"], 1e-9)
    except Exception as e:
        print(f"  [candles] coingecko volume lookup failed: {e}", file=sys.stderr)

    return candles


def fetch_candles_kraken(symbol: str, tf: str) -> list[dict]:
    interval = KRAKEN_INTERVAL_MIN.get(tf)
    if not interval:
        raise ValueError(f"kraken: no interval for {tf}")
    base = symbol.split("/")[0]
    pair = KRAKEN_PAIRS.get(base)
    if not pair:
        raise ValueError(f"kraken: no pair for {base}")

    r = requests.get(
        KRAKEN,
        params={"pair": pair, "interval": interval},
        timeout=15,
    )
    r.raise_for_status()
    body = r.json()
    if body.get("error"):
        raise RuntimeError(f"kraken: {body['error']}")
    result = body.get("result", {})
    # Pair key is pair-dependent (e.g. SOLUSD, XXBTZUSD). Grab the first list.
    bars = None
    for key, val in result.items():
        if key != "last" and isinstance(val, list):
            bars = val
            break
    if not bars:
        raise RuntimeError("kraken: no bars in result")

    return [
        {
            "time": int(bar[0]),
            "open": float(bar[1]),
            "high": float(bar[2]),
            "low": float(bar[3]),
            "close": float(bar[4]),
            "volume": float(bar[6]),
        }
        for bar in bars
    ]


def fetch_candles(symbol: str, tf: str) -> list[dict]:
    """Primary: Kraken (real interval control, no auth). Fallback: CoinGecko."""
    if tf not in TIMEFRAMES_CC:
        raise ValueError(f"unknown timeframe {tf}; try {list(TIMEFRAMES_CC)}")

    # Kraken first — proper intraday intervals with volume
    try:
        out = fetch_candles_kraken(symbol, tf)
        if out:
            return out
    except Exception as e:
        print(f"  [candles] kraken failed, trying cryptocompare: {e}", file=sys.stderr)

    # CryptoCompare second (requires key now, but try)
    try:
        out = fetch_candles_cc(symbol, tf)
        if out:
            return out
    except Exception as e:
        print(f"  [candles] cryptocompare failed, falling back to coingecko: {e}",
              file=sys.stderr)

    return fetch_candles_cg(symbol, tf)


def rpc_call(method: str, params: list, network: str = "mainnet") -> dict:
    url = SOLANA_RPC_DEVNET if network == "devnet" else SOLANA_RPC_MAINNET
    r = requests.post(
        url,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=15,
    )
    r.raise_for_status()
    body = r.json()
    if "error" in body:
        raise RuntimeError(body["error"].get("message") or "rpc error")
    return body["result"]


def devnet_airdrop(pubkey: str, lamports: int = 2_000_000_000) -> dict:
    """Request devnet airdrop. Max 2 SOL per call, 2 SOL/day per wallet by Solana faucet."""
    return rpc_call("requestAirdrop", [pubkey, lamports], network="devnet")


@lru_cache(maxsize=32)
def fetch_icon(sym: str) -> tuple[bytes, str]:
    """Return (bytes, content_type) for a token icon. Falls back to inline SVG."""
    url = ICON_URLS.get(sym)
    if url:
        try:
            r = requests.get(url, timeout=10)
            r.raise_for_status()
            ctype = "image/png" if url.lower().endswith(".png") else "image/svg+xml"
            return r.content, ctype
        except Exception as e:
            print(f"  [icon] {sym} fetch failed, using fallback: {e}", file=sys.stderr)
    color = ICON_FALLBACK_COLOR.get(sym, "#9945FF")
    letter = sym[:1]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        f'<circle cx="16" cy="16" r="16" fill="{color}"/>'
        f'<text x="16" y="22" text-anchor="middle" font-family="sans-serif" '
        f'font-size="16" font-weight="700" fill="#fff">{letter}</text>'
        f"</svg>"
    )
    return svg.encode(), "image/svg+xml"


def arm_trade(cfg: dict) -> dict:
    """Validate and store an armed trade configuration. No execution yet —
    actual order submission to Drift is the next build phase."""
    global _trade_id_counter
    required = ["market", "direction", "collateral_usd", "leverage", "trigger"]
    for k in required:
        if k not in cfg:
            raise ValueError(f"missing {k}")
    direction = cfg["direction"].lower()
    if direction not in ("long", "short"):
        raise ValueError("direction must be long or short")
    try:
        collateral = float(cfg["collateral_usd"])
        leverage = float(cfg["leverage"])
    except (TypeError, ValueError):
        raise ValueError("collateral and leverage must be numbers")
    if collateral <= 0 or leverage < 1 or leverage > 100:
        raise ValueError("collateral > 0 and leverage in [1, 100]")

    _trade_id_counter += 1
    entry = {
        "id": _trade_id_counter,
        "ts": int(time.time()),
        "market": cfg["market"],
        "direction": direction,
        "collateral_usd": collateral,
        "leverage": leverage,
        "position_usd": collateral * leverage,
        "trigger": cfg["trigger"],         # e.g. "bb_capitulation_1m" or "market"
        "stop_pct": float(cfg.get("stop_pct", 2.5)),
        "take_profit": cfg.get("take_profit", "bb_midline"),
        "status": "armed",                   # armed | triggered | executed | cancelled
        "note": "UI-armed only. Drift execution not wired yet.",
    }
    _armed_trades.insert(0, entry)
    return entry


def compute_bb_status(
    candles: list[dict],
    period: int = 20,
    std_mult: float = 2.0,
) -> dict | None:
    """Compute BB status for the latest candle. Always returns the %B value if
    enough history exists, regardless of whether it crosses a threshold."""
    if len(candles) < period + 1:
        return None
    closes = [c["close"] for c in candles]
    recent = closes[-period:]
    mean = sum(recent) / period
    var = sum((c - mean) ** 2 for c in recent) / period
    std = var ** 0.5
    upper = mean + std_mult * std
    lower = mean - std_mult * std
    close = closes[-1]
    if upper == lower:
        return None
    pct_b = (close - lower) / (upper - lower)
    return {
        "percent_b": round(pct_b, 4),
        "price": round(close, 6),
        "bb_lower": round(lower, 6),
        "bb_mid": round(mean, 6),
        "bb_upper": round(upper, 6),
    }


def scan_opportunities(
    symbols: list[str],
    timeframes: list[str],
    long_threshold: float = 0.15,
    short_threshold: float = 0.85,
) -> tuple[list[dict], list[dict]]:
    """Scan symbols × timeframes. Returns (firing, watching).

    firing: %B crosses long/short threshold → an actual entry setup
    watching: %B inside the neutral zone → still scanning, nothing fired
    """
    firing, watching = [], []
    now = int(time.time())
    for sym in symbols:
        full_sym = f"{sym}/USD"
        for tf in timeframes:
            if tf not in TIMEFRAMES_CC:
                continue
            try:
                candles = fetch_candles(full_sym, tf)
                status = compute_bb_status(candles)
                if not status:
                    continue
                status["symbol"] = sym
                status["timeframe"] = tf
                status["detected_at"] = now
                pb = status["percent_b"]
                if pb <= long_threshold:
                    status["side"] = "long"
                    firing.append(status)
                elif pb >= short_threshold:
                    status["side"] = "short"
                    firing.append(status)
                else:
                    watching.append(status)
            except Exception as e:
                print(f"  [opp] {sym} {tf} failed: {e}", file=sys.stderr)
    return firing, watching


def compute_macro_bias(candles: list[dict], period: int = 20, window: int = 10) -> dict:
    """Compute macro trend bias from a higher-timeframe candle series.

    Measures the slope of the 20-period BB mid-band over the last `window` bars.
    Compares current slope to the distribution of historical slopes so "BULL"
    means "upward momentum stronger than 70% of the time" — data-defined, not
    a hand-picked threshold."""
    if len(candles) < period + window + 20:
        return {"bias": "NEUTRAL", "slope_pct": 0.0, "percentile": 50.0,
                "reason": "insufficient history"}

    closes = [c["close"] for c in candles]
    # Mid-band is just the 20-SMA
    sma = []
    for i in range(period - 1, len(closes)):
        sma.append(sum(closes[i - period + 1 : i + 1]) / period)
    # Slope over `window` bars, in % per bar
    slopes = []
    for i in range(window, len(sma)):
        s_now = sma[i]
        s_then = sma[i - window]
        slopes.append(((s_now - s_then) / s_then) / window * 100.0)
    if not slopes:
        return {"bias": "NEUTRAL", "slope_pct": 0.0, "percentile": 50.0,
                "reason": "no slopes"}

    current = slopes[-1]
    sorted_hist = sorted(slopes[:-1]) if len(slopes) > 1 else slopes
    # Percentile of current slope within historical distribution
    import bisect
    rank = bisect.bisect_left(sorted_hist, current)
    pct = rank / max(len(sorted_hist), 1) * 100.0

    # Also compute the thresholds themselves so the frontend can show them
    p30 = sorted_hist[int(len(sorted_hist) * 0.30)] if sorted_hist else 0.0
    p70 = sorted_hist[int(len(sorted_hist) * 0.70)] if sorted_hist else 0.0

    if current >= p70:
        bias = "BULL"
    elif current <= p30:
        bias = "BEAR"
    else:
        bias = "NEUTRAL"

    return {
        "bias": bias,
        "slope_pct": round(current, 5),
        "percentile": round(pct, 1),
        "threshold_bull": round(p70, 5),
        "threshold_bear": round(p30, 5),
        "sample_bars": len(sorted_hist),
    }


def backtest_strategy(
    candles: list[dict],
    period: int = 20,
    std_mult: float = 2.0,
    long_threshold: float = 0.15,
    short_threshold: float = 0.85,
    max_hold_bars: int = 24,
    starting_equity: float = 10000.0,
    risk_per_trade_pct: float = 5.0,
) -> dict:
    """Walk candles bar-by-bar, apply the LIVE strategy (Bollinger %B
    mean-reversion), record every paper trade. TP = mid-band, SL = band-edge.
    Exits on TP hit, SL hit, reverse signal, or max_hold_bars timeout.

    Returns trades + per-trade equity curve + summary stats. Honest to the
    scan_opportunities logic used live — no cherry-picking."""
    if len(candles) < period + 2:
        return {"trades": [], "equity_curve": [], "stats": {}}

    trades: list[dict] = []
    equity = starting_equity
    equity_curve: list[dict] = [{"time": candles[period]["time"], "equity": equity}]
    position: dict | None = None

    for i in range(period, len(candles) - 1):
        # Build %B using the prior `period` closes
        window = candles[i - period + 1 : i + 1]
        closes = [c["close"] for c in window]
        mean = sum(closes) / period
        var = sum((c - mean) ** 2 for c in closes) / period
        std = var ** 0.5
        if std == 0:
            continue
        upper = mean + std_mult * std
        lower = mean - std_mult * std
        close = closes[-1]
        pct_b = (close - lower) / (upper - lower)

        bar = candles[i]
        nxt = candles[i + 1]  # next bar is where we fill TP/SL

        if position:
            position["bars_held"] += 1
            hit_tp = hit_sl = reverse = timeout = False

            if position["side"] == "long":
                if nxt["high"] >= position["tp"]:
                    hit_tp, exit_price = True, position["tp"]
                elif nxt["low"] <= position["sl"]:
                    hit_sl, exit_price = True, position["sl"]
                elif pct_b >= short_threshold:
                    reverse, exit_price = True, nxt["open"]
                elif position["bars_held"] >= max_hold_bars:
                    timeout, exit_price = True, nxt["open"]
                else:
                    exit_price = None
            else:  # short
                if nxt["low"] <= position["tp"]:
                    hit_tp, exit_price = True, position["tp"]
                elif nxt["high"] >= position["sl"]:
                    hit_sl, exit_price = True, position["sl"]
                elif pct_b <= long_threshold:
                    reverse, exit_price = True, nxt["open"]
                elif position["bars_held"] >= max_hold_bars:
                    timeout, exit_price = True, nxt["open"]
                else:
                    exit_price = None

            if exit_price is not None:
                direction = 1 if position["side"] == "long" else -1
                pnl_pct = direction * (exit_price - position["entry"]) / position["entry"]
                pnl_usd = position["size_usd"] * pnl_pct
                equity += pnl_usd
                outcome = ("TP" if hit_tp else "SL" if hit_sl
                           else "Reverse" if reverse else "Timeout")
                trades.append({
                    "entry_time": position["entry_time"],
                    "exit_time": nxt["time"],
                    "side": position["side"],
                    "entry": round(position["entry"], 4),
                    "exit": round(exit_price, 4),
                    "tp": round(position["tp"], 4),
                    "sl": round(position["sl"], 4),
                    "pnl_pct": round(pnl_pct * 100, 3),
                    "pnl_usd": round(pnl_usd, 2),
                    "outcome": outcome,
                    "win": pnl_pct > 0,
                    "bars_held": position["bars_held"],
                    "size_usd": round(position["size_usd"], 2),
                })
                equity_curve.append({"time": nxt["time"], "equity": round(equity, 2)})
                position = None

        # New entry only if flat
        if not position:
            side = None
            if pct_b <= long_threshold:
                side = "long"
            elif pct_b >= short_threshold:
                side = "short"
            if side:
                entry = nxt["open"]  # fill next bar's open (realistic)
                size_usd = equity * risk_per_trade_pct / 100.0
                if side == "long":
                    tp = mean
                    # SL must ALWAYS be below entry. Use band-edge as the
                    # preferred stop, but floor it at 0.3% below entry so a
                    # gap-down open can't invert it into a profit target.
                    sl = min(lower - (mean - lower) * 0.25, entry * 0.997)
                    # Skip entry if TP isn't above entry (reward < 0)
                    if tp <= entry:
                        position = None
                        continue
                else:
                    tp = mean
                    sl = max(upper + (upper - mean) * 0.25, entry * 1.003)
                    if tp >= entry:
                        position = None
                        continue
                position = {
                    "side": side, "entry": entry, "tp": tp, "sl": sl,
                    "size_usd": size_usd, "entry_time": nxt["time"],
                    "bars_held": 0,
                }

    # Stats
    if trades:
        wins = [t for t in trades if t["win"]]
        losses = [t for t in trades if not t["win"]]
        total_pnl_pct = (equity - starting_equity) / starting_equity * 100
        # Current streak
        streak = 0
        streak_kind = None
        for t in reversed(trades):
            kind = "W" if t["win"] else "L"
            if streak_kind is None:
                streak_kind = kind
                streak = 1
            elif kind == streak_kind:
                streak += 1
            else:
                break
        stats = {
            "total_trades": len(trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(len(wins) / len(trades) * 100, 1),
            "total_pnl_pct": round(total_pnl_pct, 2),
            "total_pnl_usd": round(equity - starting_equity, 2),
            "best_pct": round(max(t["pnl_pct"] for t in trades), 3),
            "worst_pct": round(min(t["pnl_pct"] for t in trades), 3),
            "avg_pct": round(sum(t["pnl_pct"] for t in trades) / len(trades), 3),
            "streak": streak,
            "streak_kind": streak_kind,
            "equity_final": round(equity, 2),
            "equity_start": starting_equity,
        }
    else:
        stats = {"total_trades": 0}

    return {
        "trades": trades,
        "equity_curve": equity_curve,
        "stats": stats,
    }


# ----- Reader mode (in-app article extraction, no new deps) -----
# Not a full Readability port — a pragmatic heuristic that works for the
# four RSS sources (Decrypt, Cointelegraph, The Defiant, The Block).

_READER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"
_READER_HOST_ALLOW = ("decrypt.co", "cointelegraph.com", "thedefiant.io",
                       "theblock.co", "coindesk.com")

_RE_SCRIPT = re.compile(r"<script\b[^>]*>.*?</script>", re.I | re.S)
_RE_STYLE  = re.compile(r"<style\b[^>]*>.*?</style>",  re.I | re.S)
_RE_NAV    = re.compile(r"<(nav|header|footer|aside|form|iframe|noscript|button|svg)\b[^>]*>.*?</\1>", re.I | re.S)
_RE_COMMENT = re.compile(r"<!--.*?-->", re.S)
_RE_ARTICLE = re.compile(r"<article\b[^>]*>(.*?)</article>", re.I | re.S)
_RE_MAIN    = re.compile(r"<main\b[^>]*>(.*?)</main>",       re.I | re.S)
_RE_BODY    = re.compile(r"<body\b[^>]*>(.*?)</body>",       re.I | re.S)
_RE_PARA    = re.compile(r"<p\b[^>]*>(.*?)</p>", re.I | re.S)
_RE_TAG_KEEP = re.compile(r"</?(p|br|h2|h3|strong|em|a|blockquote|ul|ol|li|img)\b", re.I)


def _reader_sanitize(html: str) -> str:
    """Strip dangerous tags, keep content-bearing ones."""
    # Remove whole blocks
    html = _RE_COMMENT.sub("", html)
    html = _RE_SCRIPT.sub("", html)
    html = _RE_STYLE.sub("", html)
    html = _RE_NAV.sub("", html)
    # Strip every tag we don't keep, leaving its inner text
    out = []
    i = 0
    while i < len(html):
        lt = html.find("<", i)
        if lt == -1:
            out.append(html[i:])
            break
        out.append(html[i:lt])
        gt = html.find(">", lt + 1)
        if gt == -1:
            break
        tag = html[lt:gt + 1]
        if _RE_TAG_KEEP.match(tag):
            # Remove inline event handlers and style attrs
            tag = re.sub(r"\s(on\w+|style|class|id)=(['\"]).*?\2", "", tag, flags=re.I)
            out.append(tag)
        i = gt + 1
    text = "".join(out)
    # Collapse whitespace
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_article(url: str) -> dict:
    """Fetch URL and extract the main article HTML. Allow-listed hosts only."""
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    if not any(host.endswith(h) for h in _READER_HOST_ALLOW):
        return {"html": None, "error": f"host not allowed: {host}"}
    try:
        r = requests.get(url, timeout=10, headers={"User-Agent": _READER_UA})
        r.raise_for_status()
    except Exception as e:
        return {"html": None, "error": str(e)}
    raw = r.text

    # Prefer <article>, then <main>, then paragraph aggregation
    m = _RE_ARTICLE.search(raw) or _RE_MAIN.search(raw) or _RE_BODY.search(raw)
    region = m.group(1) if m else raw

    cleaned = _reader_sanitize(region)
    # Must have at least a few paragraphs of text to be useful
    paras = _RE_PARA.findall(cleaned)
    if len(paras) < 2:
        # Fallback: gather every <p> in the whole doc
        paras = _RE_PARA.findall(_reader_sanitize(raw))
        if len(paras) < 2:
            return {"html": None, "error": "no article body found"}
        cleaned = "\n\n".join(f"<p>{p.strip()}</p>" for p in paras)
    return {"html": cleaned, "source_host": host}


def get_wallet(pubkey: str, network: str = "mainnet") -> dict:
    # SOL balance (lamports -> SOL)
    bal = rpc_call("getBalance", [pubkey], network=network)
    sol = bal.get("value", 0) / 1e9

    # USDC balance (sum across all owner accounts for that mint)
    # Devnet USDC uses Circle's devnet mint — different from mainnet
    usdc_mint = USDC_MINT_MAINNET if network == "mainnet" else USDC_MINT_DEVNET
    usdc = 0.0
    try:
        accounts = rpc_call(
            "getTokenAccountsByOwner",
            [pubkey, {"mint": usdc_mint}, {"encoding": "jsonParsed"}],
            network=network,
        )
        for acc in accounts.get("value", []):
            info = acc["account"]["data"]["parsed"]["info"]
            amt = info.get("tokenAmount", {}).get("uiAmount")
            if amt:
                usdc += float(amt)
    except Exception as e:
        print(f"  [wallet] USDC lookup failed: {e}", file=sys.stderr)

    sol_price = 0.0
    try:
        prices = fetch_prices()
        sol_price = float(prices.get("SOL/USD", {}).get("price", 0))
    except Exception as e:
        print(f"  [wallet] sol_price via fetch_prices failed: {e}", file=sys.stderr)
    # Fallback if main prices failed — hit CoinGecko simple/price directly
    if sol_price == 0 and sol > 0:
        try:
            r = _cg_get("/simple/price", params={"ids": "solana", "vs_currencies": "usd"})
            sol_price = float(r.json().get("solana", {}).get("usd", 0))
        except Exception as e:
            print(f"  [wallet] sol_price fallback failed: {e}", file=sys.stderr)

    return {
        "pubkey": pubkey,
        "network": network,
        "sol_balance": sol,
        "usdc_balance": usdc,
        "sol_price_usd": sol_price,
        "total_usd": sol * sol_price + usdc,
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json")

    @staticmethod
    def _strip_vercel_prefix(path: str) -> str:
        for prefix in ("/api/index.py", "/api/index", "/scripts/serve_dashboard"):
            if path == prefix:
                return "/"
            if path.startswith(prefix + "/"):
                return path[len(prefix):]
        return path

    def do_GET(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        path = self._strip_vercel_prefix(u.path)
        qs = parse_qs(u.query)

        if path in ("/", "/index.html"):
            if not DASHBOARD.exists():
                self._send(500, b"dashboard/index.html missing", "text/plain")
                return
            self._send(200, DASHBOARD.read_bytes(), "text/html; charset=utf-8")
            return

        if path in ("/about", "/about.html", "/about/"):
            if not ABOUT.exists():
                self._send(500, b"dashboard/about.html missing", "text/plain")
                return
            self._send(200, ABOUT.read_bytes(), "text/html; charset=utf-8")
            return

        if path == "/api/prices":
            try:
                body = cached("prices", 10.0, lambda: json.dumps(fetch_prices()).encode())
                self._send(200, body, "application/json")
            except Exception as e:
                self._json(500, {"error": str(e)})
            return

        if path.startswith("/api/candles/"):
            sym_part = path.rsplit("/", 1)[-1].upper()
            symbol = f"{sym_part}/USD"
            tf = qs.get("tf", ["1h"])[0].lower()
            key = f"candles:{symbol}:{tf}"
            ttl = 20.0 if tf in ("5m", "15m") else 60.0 if tf in ("1h", "4h") else 300.0
            try:
                body = cached(key, ttl, lambda: json.dumps(fetch_candles(symbol, tf)).encode())
                self._send(200, body, "application/json")
            except Exception as e:
                self._json(500, {"error": str(e)})
            return

        if path == "/api/news":
            try:
                if qs.get("nocache", [""])[0] in ("1", "true"):
                    body = json.dumps(fetch_news()).encode()
                else:
                    body = cached("news", ttl=90.0, fetch=lambda: json.dumps(fetch_news()).encode())
                self._send(200, body, "application/json")
            except Exception as e:
                self._json(500, {"error": str(e)})
            return

        if path == "/api/article":
            url = qs.get("url", [""])[0]
            if not url:
                self._json(400, {"error": "url parameter required"})
                return
            try:
                # Cache keyed by URL since article content is static
                import hashlib
                key = "article:" + hashlib.sha1(url.encode()).hexdigest()[:16]
                body = cached(key, ttl=3600.0,
                              fetch=lambda: json.dumps(extract_article(url)).encode())
                self._send(200, body, "application/json")
            except Exception as e:
                self._json(500, {"error": str(e)})
            return

        if path == "/api/macro":
            # Macro bias for SOL + BTC on the given reference timeframe
            tf = qs.get("tf", ["4h"])[0].lower()
            syms = [s.strip().upper() for s in qs.get("symbols", ["SOL,BTC"])[0].split(",") if s.strip()]
            key = f"macro:{','.join(syms)}:{tf}"
            try:
                def _run():
                    out = {}
                    for s in syms:
                        try:
                            candles = fetch_candles(f"{s}/USD", tf)
                            out[s] = compute_macro_bias(candles)
                            out[s]["symbol"] = s
                            out[s]["reference_tf"] = tf
                        except Exception as e:
                            out[s] = {"bias": "NEUTRAL", "error": str(e)[:120], "symbol": s}
                    out["generated_at"] = int(time.time())
                    return json.dumps(out).encode()
                body = cached(key, ttl=300.0, fetch=_run)
                self._send(200, body, "application/json")
            except Exception as e:
                self._json(500, {"error": str(e)})
            return

        if path == "/api/backtest":
            sym = qs.get("symbol", ["SOL"])[0].upper()
            tf = qs.get("tf", ["1h"])[0].lower()
            days = int(qs.get("days", ["14"])[0])
            key = f"backtest:{sym}:{tf}:{days}"
            try:
                def _run():
                    candles = fetch_candles(f"{sym}/USD", tf)
                    # Trim to requested days (candles come back as full history)
                    cutoff = int(time.time()) - days * 86400
                    candles = [c for c in candles if c["time"] >= cutoff]
                    result = backtest_strategy(candles)
                    result["symbol"] = sym
                    result["timeframe"] = tf
                    result["days"] = days
                    return json.dumps(result).encode()
                body = cached(key, ttl=120.0, fetch=_run)
                self._send(200, body, "application/json")
            except Exception as e:
                self._json(500, {"error": str(e)})
            return

        if path == "/api/opportunities":
            tf_str = qs.get("timeframes", ["5m,15m,1h"])[0]
            sym_str = qs.get("symbols", ["SOL,BTC"])[0]
            tfs = [x.strip() for x in tf_str.split(",") if x.strip()]
            syms = [x.strip().upper() for x in sym_str.split(",") if x.strip()]
            # Only allow traded symbols
            syms = [s for s in syms if s in ("SOL", "BTC")]
            if not syms:
                syms = ["SOL", "BTC"]
            key = f"opp:{','.join(syms)}:{','.join(tfs)}"

            def do_scan():
                firing, watching = scan_opportunities(syms, tfs)
                return json.dumps({
                    "generated_at": int(time.time()),
                    "opportunities": firing,
                    "watching": watching,
                }).encode()

            try:
                body = cached(key, ttl=20.0, fetch=do_scan)
                self._send(200, body, "application/json")
            except Exception as e:
                self._json(500, {"error": str(e)})
            return

        if path.startswith("/api/wallet/"):
            pubkey = path.rsplit("/", 1)[-1]
            if not (32 <= len(pubkey) <= 44):
                self._json(400, {"error": "pubkey looks wrong"})
                return
            network = qs.get("network", ["mainnet"])[0].lower()
            if network not in ("mainnet", "devnet"):
                network = "mainnet"
            key = f"wallet:{network}:{pubkey}"
            try:
                body = cached(key, 8.0, lambda: json.dumps(get_wallet(pubkey, network)).encode())
                self._send(200, body, "application/json")
            except Exception as e:
                self._json(500, {"error": str(e)})
            return

        if path == "/api/airdrop":
            # Request a 1 SOL devnet airdrop (POST with pubkey query param)
            pubkey = qs.get("pubkey", [""])[0]
            if not (32 <= len(pubkey) <= 44):
                self._json(400, {"error": "pubkey required"})
                return
            try:
                sig = devnet_airdrop(pubkey)
                self._json(200, {"ok": True, "signature": sig,
                                 "message": "1 SOL requested on devnet. Takes ~10s to confirm."})
            except Exception as e:
                self._json(500, {"error": str(e),
                                 "hint": "Faucet is rate limited to 2 SOL/day per wallet. Try again in a minute."})
            return

        if path.startswith("/api/icon/"):
            sym = path.rsplit("/", 1)[-1].upper()
            try:
                data, ctype = fetch_icon(sym)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self._send(500, str(e).encode(), "text/plain")
            return

        if path == "/api/trades":
            self._json(200, {"armed": _armed_trades})
            return

        if path == "/api/health":
            self._send(200, b'{"ok":true}', "application/json")
            return

        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        path = self._strip_vercel_prefix(u.path)
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            self._json(400, {"error": "invalid JSON"})
            return

        if path == "/api/trades/arm":
            try:
                entry = arm_trade(payload)
                self._json(200, entry)
            except ValueError as e:
                self._json(400, {"error": str(e)})
            except Exception as e:
                self._json(500, {"error": str(e)})
            return

        if path == "/api/trades/cancel":
            trade_id = payload.get("id")
            global _armed_trades
            before = len(_armed_trades)
            _armed_trades = [t for t in _armed_trades if t["id"] != trade_id]
            self._json(200, {"removed": before - len(_armed_trades)})
            return

        self._send(404, b"not found", "text/plain")

    def log_message(self, fmt, *args):
        try:
            sys.stderr.write(f"  {self.address_string()} {fmt % args}\n")
        except Exception:
            pass


def main() -> int:
    print(f"\n  Nomad dashboard  →  http://localhost:{PORT}")
    print(f"  Prices           →  http://localhost:{PORT}/api/prices")
    print(f"  Candles          →  http://localhost:{PORT}/api/candles/SOL?tf=1h")
    print(f"  Wallet           →  http://localhost:{PORT}/api/wallet/<pubkey>")
    print(f"  Timeframes       →  5m / 15m / 1h / 4h / 1d")
    print("  Ctrl-C to stop.\n")

    class _Server(ThreadingHTTPServer):
        allow_reuse_address = True

    try:
        _Server(("127.0.0.1", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
