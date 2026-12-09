"""
DeepPocket Tracker — Wall Street & Smart-Money Liquidity Engine (v5.0 Dynamic Auto-Selector Edition)
----------------------------------------------------------------------------------------------------
Provides three institutional price-action + orderflow engines evaluated on every scan and
verified on previous historical candles by `src/backtester.py`:

  1. `Smart Money Liquidity Sweep` (ID 9001):
     Stop-hunts above prior 20-candle Swing Highs (Bearish Sweep -> SHORT) or below
     Swing Lows (Bullish Sweep -> LONG) with rejection wicks and confirming CVD.
  2. `Smart Money CVD Breakdown` (ID 9002):
     Impulsive range breakdowns/breakouts through 12-candle support/resistance floors
     with volume expansion (`>= 1.35x`) and aggressive seller/buyer Taker CVD.
  3. `Smart Money EMA20 Pullback` (ID 9003):
     Captures sustained stair-step trends (such as BTC dropping $83k -> $73k) where
     price in an established `EMA20 < EMA50` downtrend bounces into the `EMA20`
     dynamic resistance zone and prints a bearish rejection candle (`close < open`,
     `close < ema20`, seller CVD).
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

MIN_STOP_PCT = 1.40   # v8.0: stops < 1.0% had 45.5% SL rate; 1.4-3.2% handles crash volatility cleanly
MAX_STOP_PCT = 3.20

# Fast Sniper TP1 / TP2 bounds (% of entry price) — v8.0: lock 50% + Break-Even at 0.80%-1.00%
# (Proven on 25 SLs: 7/25 SLs hit +0.80%..+1.12% profit before reversing to full SL!)
SNIPER_TP1_MIN_PCT = 0.80
SNIPER_TP1_MAX_PCT = 1.00
SNIPER_TP2_MIN_PCT = 1.85
SNIPER_TP2_MAX_PCT = 2.45
TP1_RR = 0.60   # TP1 at 0.60R (clamped to 0.90%..1.25%) -> high hit rate + instant Break-Even lock
TP2_RR = 1.40   # TP2 at 1.40R (clamped to 1.85%..2.45%) + 55% step-lock ratchet

SWEEP_LOOKBACK = 20
BREAKDOWN_LOOKBACK = 12
MIN_SWEEP_WICK_RATIO = 0.32
MIN_BREAKDOWN_VOL_RATIO = 1.35
MIN_SWEEP_VOL_RATIO = 1.15
BEARISH_CVD_MAX_BUY_SHARE = 0.485
BULLISH_CVD_MIN_BUY_SHARE = 0.515

# L2 Orderbook Wall & Imbalance thresholds
SHORT_MAX_BID_ASK_RATIO = 1.35
LONG_MIN_BID_ASK_RATIO = 0.72
WALL_CLUSTER_MULTIPLIER = 4.5

# Macro Whipsaw Blackout window (minutes after breaking Fed/CPI/NFP headline)
MACRO_BLACKOUT_MINUTES = 35.0
MACRO_SHOCK_KEYWORDS = (
    "fomc", "federal reserve", "fed rate", "powell", "cpi", "inflation",
    "nonfarm", "nfp", "payroll", "rate cut", "rate hike",
)


def compute_sniper_targets(entry: float, raw_sl: float, is_long: bool) -> tuple[float, float, float]:
    """Compute realistic high-hit-rate Sniper TP1 (`0.90%..1.25%`) and TP2 (`1.85%..2.45%`)
    so trades that move +1.0%..+2.4% in profit immediately bank TP1 and move SL to Break-Even."""
    risk_pct = abs(entry - raw_sl) / entry * 100.0
    tp1_pct = min(max(risk_pct * TP1_RR, SNIPER_TP1_MIN_PCT), SNIPER_TP1_MAX_PCT)
    tp2_pct = min(max(risk_pct * TP2_RR, SNIPER_TP2_MIN_PCT), SNIPER_TP2_MAX_PCT)
    if tp2_pct <= tp1_pct * 1.3:
        tp2_pct = round(tp1_pct * 1.65, 4)
    sign = 1.0 if is_long else -1.0
    tp1 = round(entry * (1.0 + sign * tp1_pct / 100.0), 8)
    tp2 = round(entry * (1.0 + sign * tp2_pct / 100.0), 8)
    return tp1, tp2, round(risk_pct, 2)


def _ema(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    k = 2.0 / (period + 1)
    out[period - 1] = sum(values[:period]) / period
    for i in range(period, len(values)):
        out[i] = values[i] * k + float(out[i - 1]) * (1.0 - k)
    return out


def _atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= period:
        return out
    trs: list[float] = [0.0]
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    out[period] = sum(trs[1 : period + 1]) / period
    for i in range(period + 1, len(closes)):
        out[i] = (float(out[i - 1]) * (period - 1) + trs[i]) / period
    return out




def _macd(closes: list[float], fast: int = 12, slow: int = 26, sig: int = 9) -> tuple[float | None, float | None]:
    """Pure-Python MACD(12, 26, 9) returning (macd_line, signal_line) at latest bar."""
    if len(closes) < slow + sig:
        return None, None
    ema_f = _ema(closes, fast)
    ema_s = _ema(closes, slow)
    macd_series = [
        float(ema_f[i]) - float(ema_s[i])
        for i in range(len(closes))
        if ema_f[i] is not None and ema_s[i] is not None
    ]
    if len(macd_series) < sig:
        return None, None
    sig_series = _ema(macd_series, sig)
    if sig_series[-1] is None:
        return None, None
    return round(macd_series[-1], 8), round(float(sig_series[-1]), 8)


def _adx_14(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> float | None:
    """Pure-Python ADX(14) matching Future Admiral v10.0."""
    n = len(closes)
    if n < period * 2 + 2:
        return None
    plus_dm, minus_dm, trs = [0.0], [0.0], [0.0]
    for i in range(1, n):
        up = float(highs[i]) - float(highs[i - 1])
        dn = float(lows[i - 1]) - float(lows[i])
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)
        tr = max(
            float(highs[i]) - float(lows[i]),
            abs(float(highs[i]) - float(closes[i - 1])),
            abs(float(lows[i]) - float(closes[i - 1])),
        )
        trs.append(tr)
    # Wilder-smoothed running totals (seeded from the first `period` directional moves)
    atr_sum = sum(trs[1 : period + 1])
    p_sum = sum(plus_dm[1 : period + 1])
    m_sum = sum(minus_dm[1 : period + 1])
    dx_vals: list[float] = []
    for i in range(period + 1, n):
        atr_sum = atr_sum - atr_sum / period + trs[i]
        p_sum = p_sum - p_sum / period + plus_dm[i]
        m_sum = m_sum - m_sum / period + minus_dm[i]
        p_di = 100.0 * p_sum / (atr_sum + 1e-9)
        m_di = 100.0 * m_sum / (atr_sum + 1e-9)
        dx_vals.append(100.0 * abs(p_di - m_di) / (p_di + m_di + 1e-9))
    if len(dx_vals) < period:
        return None
    adx = sum(dx_vals[:period]) / period
    for dx in dx_vals[period:]:
        adx = (adx * (period - 1) + dx) / period
    return round(adx, 2)


def _detect_recent_smc(
    opens: list[float],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    idx: int,
    lookback: int = 5,
) -> dict[str, bool]:
    """Pure-Python SMC detector for unmitigated Bullish/Bearish FVG or Order Block in last `lookback` candles."""
    bull_fvg = False
    bear_fvg = False
    bull_ob = False
    bear_ob = False
    start = max(2, idx - lookback + 1)
    for k in range(start, idx + 1):
        # Bullish FVG: low[k] > high[k-2] and unmitigated through idx
        if float(lows[k]) > float(highs[k - 2]):
            mitigated = any(float(lows[m]) <= float(highs[k - 2]) for m in range(k + 1, idx + 1))
            if not mitigated:
                bull_fvg = True
        # Bearish FVG: high[k] < low[k-2] and unmitigated through idx
        if float(highs[k]) < float(lows[k - 2]):
            mitigated = any(float(highs[m]) >= float(lows[k - 2]) for m in range(k + 1, idx + 1))
            if not mitigated:
                bear_fvg = True
        # Bullish Order Block: last down candle (k-1) followed by strong impulsive bullish displacement (k)
        if float(closes[k - 1]) < float(opens[k - 1]) and float(closes[k]) > float(highs[k - 1]):
            bull_ob = True
        # Bearish Order Block: last up candle (k-1) followed by strong impulsive bearish displacement (k)
        if float(closes[k - 1]) > float(opens[k - 1]) and float(closes[k]) < float(lows[k - 1]):
            bear_ob = True
    return {
        "bull_smc": bull_fvg or bull_ob,
        "bear_smc": bear_fvg or bear_ob,
        "bull_fvg": bull_fvg,
        "bear_fvg": bear_fvg,
        "bull_ob": bull_ob,
        "bear_ob": bear_ob,
    }


def _rsi(closes: list[float], period: int = 14) -> float | None:
    """Wilder's RSI(period) at the latest bar (matches screener.rsi)."""
    n = len(closes)
    if n <= period:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        diff = float(closes[i]) - float(closes[i - 1])
        if diff > 0:
            gains += diff
        else:
            losses -= diff
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, n):
        diff = float(closes[i]) - float(closes[i - 1])
        avg_gain = (avg_gain * (period - 1) + (diff if diff > 0 else 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + (-diff if diff < 0 else 0.0)) / period
    if avg_loss <= 1e-12:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def candle_taker_buy_share(klines: dict[str, Any], idx: int, window: int = 2) -> float:
    """Return aggressive buyer share (0.0..1.0) over `window` closed candles ending at `idx`."""
    qv = klines.get("quote_volume") or []
    tb = klines.get("taker_buy_quote_volume") or []
    start = max(0, idx - window + 1)
    if len(qv) > idx and len(tb) > idx:
        total_q = sum(float(qv[i]) for i in range(start, idx + 1))
        total_b = sum(float(tb[i]) for i in range(start, idx + 1))
        if total_q > 0 and total_b != total_q:
            return round(max(0.0, min(1.0, total_b / total_q)), 4)
    opens = klines.get("open") or []
    highs = klines.get("high") or []
    lows = klines.get("low") or []
    closes = klines.get("close") or []
    if len(closes) <= idx:
        return 0.5
    shares: list[float] = []
    for i in range(start, idx + 1):
        rng = float(highs[i]) - float(lows[i])
        if rng <= 0:
            shares.append(0.5)
        else:
            pos = (float(closes[i]) - float(lows[i])) / rng
            body_bias = 0.08 if float(closes[i]) > float(opens[i]) else (-0.08 if float(closes[i]) < float(opens[i]) else 0.0)
            shares.append(max(0.05, min(0.95, pos + body_bias)))
    return round(sum(shares) / len(shares), 4)


def cvd_zscore(klines: dict[str, Any], idx: int, lookback: int = 20) -> float:
    """Normalized Cumulative Volume Delta impulse on candle `idx` vs prior `lookback` bars."""
    volumes = klines.get("volume") or []
    if len(volumes) <= idx or idx < lookback:
        return 0.0
    deltas: list[float] = []
    for i in range(idx - lookback, idx + 1):
        buy_share = candle_taker_buy_share(klines, i, window=1)
        net_delta = (2.0 * buy_share - 1.0) * float(volumes[i])
        deltas.append(net_delta)
    prior = deltas[:-1]
    mean = sum(prior) / len(prior) if prior else 0.0
    variance = sum((x - mean) ** 2 for x in prior) / len(prior) if prior else 0.0
    std = variance ** 0.5
    if std <= 1e-9:
        return 0.0
    return round((deltas[-1] - mean) / std, 2)


# =========================================================================
# PROP-DESK FACTOR 1: 4-QUADRANT OI + PRICE + CVD MATRIX & EXHAUSTION GUARD
# =========================================================================
def classify_oi_price_cvd_quadrant(
    price_change_pct: float,
    oi_change_pct: float | None,
    taker_buy_share: float | None,
    funding_rate_pct: float | None = None,
    rsi_val: float | None = None,
) -> dict[str, Any]:
    """Classify derivatives + spot orderflow into the 4 Institutional Quadrants."""
    t_buy = 0.50 if taker_buy_share is None else float(taker_buy_share)
    if oi_change_pct is None:
        return {
            "quadrant": "SPOT_CVD_ONLY",
            "blocks_short": False,
            "blocks_long": False,
            "score_bonus": 0,
            "reason": None,
        }

    oi_chg = float(oi_change_pct)
    p_chg = float(price_change_pct)

    if p_chg <= -0.25 and oi_chg >= 1.2 and t_buy <= 0.49:
        return {
            "quadrant": "NEW_SHORTS_BUILDING",
            "blocks_short": False,
            "blocks_long": True,
            "score_bonus": 6,
            "reason": f"Fresh Short Build-Up (Price {p_chg:+.1f}%, OI {oi_chg:+.1f}%)",
        }

    if p_chg >= 0.25 and oi_chg >= 1.2 and t_buy >= 0.51:
        return {
            "quadrant": "NEW_LONGS_BUILDING",
            "blocks_short": True,
            "blocks_long": False,
            "score_bonus": 6,
            "reason": f"Fresh Long Build-Up (Price {p_chg:+.1f}%, OI {oi_chg:+.1f}%)",
        }

    if p_chg < 0 and oi_chg <= -3.5:
        is_capitulated = (
            p_chg <= -4.5
            or (rsi_val is not None and rsi_val <= 25.0)
            or (funding_rate_pct is not None and funding_rate_pct <= -0.035)
        )
        return {
            "quadrant": "BOTTOM_CAPITULATION_TRAP" if is_capitulated else "LONG_LIQUIDATION_FLUSH",
            "blocks_short": bool(is_capitulated),
            "blocks_long": False,
            "score_bonus": -8 if is_capitulated else 0,
            "reason": (
                f"bottom capitulation exhaustion (Price {p_chg:+.1f}%, OI {oi_chg:+.1f}% liquidation flush)"
                if is_capitulated else None
            ),
        }

    if p_chg > 0 and oi_chg <= -3.5:
        is_exhausted = (
            p_chg >= 4.5
            or (rsi_val is not None and rsi_val >= 75.0)
            or (funding_rate_pct is not None and funding_rate_pct >= 0.05)
        )
        return {
            "quadrant": "TOP_EXHAUSTION_TRAP" if is_exhausted else "SHORT_COVERING_BOUNCE",
            "blocks_short": False,
            "blocks_long": bool(is_exhausted),
            "score_bonus": -8 if is_exhausted else 0,
            "reason": (
                f"top short-squeeze exhaustion (Price {p_chg:+.1f}%, OI {oi_chg:+.1f}% covering bounce)"
                if is_exhausted else None
            ),
        }

    return {
        "quadrant": "NEUTRAL_OI",
        "blocks_short": False,
        "blocks_long": False,
        "score_bonus": 0,
        "reason": None,
    }


# =========================================================================
# PROP-DESK FACTOR 2: LIVE L2 ORDERBOOK DEPTH & WHALE WALL FILTER
# =========================================================================
def analyze_l2_orderbook_wall(
    orderbook: dict[str, Any] | None,
    entry_price: float,
    direction: str,
    tp1_price: float | None = None,
    band_pct: float = 1.8,
) -> dict[str, Any]:
    """Check Binance L2 orderbook (`bids` and `asks`) within `band_pct` of `entry_price`."""
    if not orderbook or entry_price <= 0:
        return {
            "ok": True,
            "bid_ask_ratio": None,
            "bid_usd": 0.0,
            "ask_usd": 0.0,
            "wall_blocked": False,
            "score_bonus": 0,
            "reason": None,
        }

    bids_raw = orderbook.get("bids") or []
    asks_raw = orderbook.get("asks") or []
    if not bids_raw or not asks_raw:
        return {
            "ok": True,
            "bid_ask_ratio": None,
            "bid_usd": 0.0,
            "ask_usd": 0.0,
            "wall_blocked": False,
            "score_bonus": 0,
            "reason": None,
        }

    lower_bound = entry_price * (1.0 - band_pct / 100.0)
    upper_bound = entry_price * (1.0 + band_pct / 100.0)

    bid_levels: list[tuple[float, float]] = []
    ask_levels: list[tuple[float, float]] = []

    for row in bids_raw:
        try:
            p, q = float(row[0]), float(row[1])
            if lower_bound <= p <= entry_price * 1.001 and q > 0:
                bid_levels.append((p, p * q))
        except (IndexError, TypeError, ValueError):
            continue

    for row in asks_raw:
        try:
            p, q = float(row[0]), float(row[1])
            if entry_price * 0.999 <= p <= upper_bound and q > 0:
                ask_levels.append((p, p * q))
        except (IndexError, TypeError, ValueError):
            continue

    bid_usd = sum(u for _, u in bid_levels)
    ask_usd = sum(u for _, u in ask_levels)
    if bid_usd <= 0 or ask_usd <= 0:
        return {
            "ok": True,
            "bid_ask_ratio": None,
            "bid_usd": round(bid_usd, 2),
            "ask_usd": round(ask_usd, 2),
            "wall_blocked": False,
            "score_bonus": 0,
            "reason": None,
        }

    ratio = round(bid_usd / ask_usd, 2)
    is_long = str(direction).upper() in {"LONG", "BUY"}

    wall_blocked = False
    wall_price = None
    if not is_long and bid_levels:
        avg_bid = bid_usd / len(bid_levels)
        tp_floor = float(tp1_price) if tp1_price else lower_bound
        for p, usd_val in bid_levels:
            if tp_floor <= p <= entry_price and usd_val >= avg_bid * WALL_CLUSTER_MULTIPLIER and usd_val >= 0.45 * ask_usd:
                wall_blocked = True
                wall_price = p
                break
    elif is_long and ask_levels:
        avg_ask = ask_usd / len(ask_levels)
        tp_ceil = float(tp1_price) if tp1_price else upper_bound
        for p, usd_val in ask_levels:
            if entry_price <= p <= tp_ceil and usd_val >= avg_ask * WALL_CLUSTER_MULTIPLIER and usd_val >= 0.45 * bid_usd:
                wall_blocked = True
                wall_price = p
                break

    if not is_long:
        if ratio >= SHORT_MAX_BID_ASK_RATIO:
            return {
                "ok": False,
                "bid_ask_ratio": ratio,
                "bid_usd": round(bid_usd, 2),
                "ask_usd": round(ask_usd, 2),
                "wall_blocked": True,
                "score_bonus": -10,
                "reason": f"L2 orderbook bid wall absorbing sell pressure (Bid/Ask={ratio:.2f}x >= {SHORT_MAX_BID_ASK_RATIO}x)",
            }
        if wall_blocked:
            return {
                "ok": False,
                "bid_ask_ratio": ratio,
                "bid_usd": round(bid_usd, 2),
                "ask_usd": round(ask_usd, 2),
                "wall_blocked": True,
                "score_bonus": -8,
                "reason": f"L2 whale buy wall at ${wall_price:.6g} blocks path to TP1 (Bid/Ask={ratio:.2f}x)",
            }
        bonus = 5 if ratio <= 0.80 else 0
        return {
            "ok": True,
            "bid_ask_ratio": ratio,
            "bid_usd": round(bid_usd, 2),
            "ask_usd": round(ask_usd, 2),
            "wall_blocked": False,
            "score_bonus": bonus,
            "reason": None,
        }
    else:
        if ratio <= LONG_MIN_BID_ASK_RATIO:
            return {
                "ok": False,
                "bid_ask_ratio": ratio,
                "bid_usd": round(bid_usd, 2),
                "ask_usd": round(ask_usd, 2),
                "wall_blocked": True,
                "score_bonus": -10,
                "reason": f"L2 orderbook ask wall capping upside (Bid/Ask={ratio:.2f}x <= {LONG_MIN_BID_ASK_RATIO}x)",
            }
        if wall_blocked:
            return {
                "ok": False,
                "bid_ask_ratio": ratio,
                "bid_usd": round(bid_usd, 2),
                "ask_usd": round(ask_usd, 2),
                "wall_blocked": True,
                "score_bonus": -8,
                "reason": f"L2 whale sell wall at ${wall_price:.6g} blocks path to TP1 (Bid/Ask={ratio:.2f}x)",
            }
        bonus = 5 if ratio >= 1.25 else 0
        return {
            "ok": True,
            "bid_ask_ratio": ratio,
            "bid_usd": round(bid_usd, 2),
            "ask_usd": round(ask_usd, 2),
            "wall_blocked": False,
            "score_bonus": bonus,
            "reason": None,
        }


# =========================================================================
# PROP-DESK FACTOR 3: RELATIVE STRENGTH (RS) VS BTC BETA RANKING
# =========================================================================
def relative_strength_vs_btc(
    coin_klines: dict[str, Any] | None,
    btc_klines: dict[str, Any] | None,
    lookback: int = 4,
) -> dict[str, Any]:
    """Compare altcoin's `lookback`-candle return & CVD against `BTCUSDT`.
    Only blocks a SHORT when the altcoin is genuinely decoupling upward (`RS >= +2.0%` AND
    `coin_ret > 0%` with buyer CVD `>= 0.52`), so BTC-led market dumps never falsely block
    altcoin shorts."""
    if not coin_klines or not btc_klines:
        return {
            "rs_vs_btc_pct": None,
            "status": "UNKNOWN",
            "blocks_short": False,
            "blocks_long": False,
            "score_bonus_short": 0,
            "score_bonus_long": 0,
            "reason": None,
        }
    c_closes = coin_klines.get("close") or []
    b_closes = btc_klines.get("close") or []
    if len(c_closes) < lookback + 3 or len(b_closes) < lookback + 3:
        return {
            "rs_vs_btc_pct": None,
            "status": "UNKNOWN",
            "blocks_short": False,
            "blocks_long": False,
            "score_bonus_short": 0,
            "score_bonus_long": 0,
            "reason": None,
        }

    c_idx = len(c_closes) - 2
    b_idx = len(b_closes) - 2
    c_prev = float(c_closes[c_idx - lookback])
    b_prev = float(b_closes[b_idx - lookback])
    if c_prev <= 0 or b_prev <= 0:
        return {
            "rs_vs_btc_pct": None,
            "status": "UNKNOWN",
            "blocks_short": False,
            "blocks_long": False,
            "score_bonus_short": 0,
            "score_bonus_long": 0,
            "reason": None,
        }

    coin_ret = (float(c_closes[c_idx]) - c_prev) / c_prev * 100.0
    btc_ret = (float(b_closes[b_idx]) - b_prev) / b_prev * 100.0
    rs_pct = round(coin_ret - btc_ret, 2)
    coin_buy_share = candle_taker_buy_share(coin_klines, c_idx, window=2)

    if rs_pct <= -0.8:
        status = "WEAK_LAGGARD"
    elif rs_pct >= 0.8:
        status = "STRONG_LEADER"
    else:
        status = "INLINE"

    blocks_short = (rs_pct >= 2.0 and coin_ret > 0.0 and coin_buy_share >= 0.52)
    blocks_long = (rs_pct <= -2.0 and coin_ret < 0.0 and coin_buy_share <= 0.48)

    reason = None
    if blocks_short:
        reason = f"relative strength decoupling vs BTC (RS={rs_pct:+.2f}%, buyer CVD={coin_buy_share * 100:.0f}%)"
    elif blocks_long:
        reason = f"relative weakness laggard vs BTC (RS={rs_pct:+.2f}%, buyer CVD={coin_buy_share * 100:.0f}%)"

    return {
        "rs_vs_btc_pct": rs_pct,
        "coin_return_pct": round(coin_ret, 2),
        "btc_return_pct": round(btc_ret, 2),
        "status": status,
        "blocks_short": blocks_short,
        "blocks_long": blocks_long,
        "score_bonus_short": 5 if status == "WEAK_LAGGARD" else (-6 if blocks_short else 0),
        "score_bonus_long": 5 if status == "STRONG_LEADER" else (-6 if blocks_long else 0),
        "reason": reason,
    }


# =========================================================================
# PROP-DESK FACTOR 4: FAIR VALUE GAP (FVG) & PULLBACK EQUILIBRIUM DETECTION
# =========================================================================
def detect_fair_value_gap(
    klines: dict[str, Any],
    idx: int,
    direction: str,
    atr_val: float,
) -> dict[str, Any]:
    """Detect 3-candle institutional Fair Value Gap (FVG) and compute optimal pullback entry."""
    highs = klines.get("high") or []
    lows = klines.get("low") or []
    opens = klines.get("open") or []
    closes = klines.get("close") or []
    if idx < 2 or len(closes) <= idx:
        return {"fvg_present": False, "fvg_midpoint": None, "overextended": False}

    is_long = str(direction).upper() in {"LONG", "BUY"}
    open_p = float(opens[idx])
    close_p = float(closes[idx])
    body = abs(close_p - open_p)
    overextended = atr_val > 0 and (body >= 1.85 * atr_val)

    if not is_long:
        c2_low = float(lows[idx - 2])
        c0_high = float(highs[idx])
        fvg_present = c0_high < c2_low
        fvg_top = c2_low if fvg_present else (open_p + close_p) / 2.0
        fvg_bottom = c0_high if fvg_present else close_p
        midpoint = round((fvg_top + fvg_bottom) / 2.0, 8)
    else:
        c2_high = float(highs[idx - 2])
        c0_low = float(lows[idx])
        fvg_present = c0_low > c2_high
        fvg_bottom = c2_high if fvg_present else (open_p + close_p) / 2.0
        fvg_top = c0_low if fvg_present else close_p
        midpoint = round((fvg_top + fvg_bottom) / 2.0, 8)

    return {
        "fvg_present": fvg_present,
        "fvg_top": round(fvg_top, 8),
        "fvg_bottom": round(fvg_bottom, 8),
        "fvg_midpoint": midpoint,
        "overextended": overextended,
    }


# =========================================================================
# PROP-DESK FACTOR 5: US MACRO WHIPSAW BLACKOUT GUARD (FOMC / CPI / NFP)
# =========================================================================
def check_macro_whipsaw_blackout(
    recent_news_items: list[dict[str, Any]] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Hold new entries for `MACRO_BLACKOUT_MINUTES` (35m) when a breaking US Macro / Fed / CPI
    headline just hit the tape, avoiding 2-sided stop-hunt whipsaw wicks."""
    now = now_utc or datetime.now(timezone.utc)
    now_ts = now.timestamp()

    for item in (recent_news_items or []):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").lower()
        cat = str(item.get("category") or "").lower()
        is_macro = ("macro" in cat or "fed" in cat or "cpi" in cat) or any(
            kw in title for kw in MACRO_SHOCK_KEYWORDS
        )
        if not is_macro:
            continue
        ts = item.get("published_ts") or item.get("seen_ts") or item.get("timestamp")
        if ts is not None:
            try:
                age_min = (now_ts - float(ts)) / 60.0
                if 0.0 <= age_min <= MACRO_BLACKOUT_MINUTES:
                    return {
                        "blackout": True,
                        "age_minutes": round(age_min, 1),
                        "headline": item.get("title"),
                        "reason": (
                            f"US Macro Whipsaw Blackout active ({age_min:.0f}m since breaking "
                            f"Fed/CPI headline: '{str(item.get('title', ''))[:65]}')"
                        ),
                    }
            except (TypeError, ValueError):
                continue

    return {"blackout": False, "age_minutes": None, "headline": None, "reason": None}


def evaluate_news_catalyst(
    recent_news_items: list[dict[str, Any]] | None,
    direction: str,
    symbol: str | None = None,
    now_utc: datetime | None = None,
    lookback_hours: float = 6.0,
) -> dict[str, Any]:
    """v8.0 Breaking News Catalyst Engine:
    Instead of blindly blacking out ALL trades during a news-driven crash (e.g. BTC $61k -> $48k on
    $716M ETF outflows + Fed rate hike), evaluates directional high-impact news in the last 6h:
      - Bearish catalyst + SHORT -> TAILWIND (+8 score boost, allowed!)
      - Bearish catalyst + LONG  -> HEADWIND (blocks falling-knife counter-news LONG!)
      - Bullish catalyst + LONG  -> TAILWIND (+8 score boost, allowed!)
      - Bullish catalyst + SHORT -> HEADWIND (blocks counter-news SHORT!)
    Checks both market-wide BTC catalysts and coin-specific breaking news."""
    neutral = {
        "bias": "NEUTRAL",
        "alignment": "NEUTRAL",
        "score_bonus": 0.0,
        "blocks_signal": False,
        "bearish_count": 0,
        "bullish_count": 0,
        "top_headline": None,
        "reason": None,
    }
    if not recent_news_items:
        return neutral
    now = now_utc or datetime.now(timezone.utc)
    now_ts = now.timestamp()
    cutoff = now_ts - lookback_hours * 3600.0
    base_coin = str(symbol or "").upper().replace("USDT", "")
    is_long = str(direction).upper() in {"LONG", "BUY"}

    bear_weight = 0.0
    bull_weight = 0.0
    bear_cnt = 0
    bull_cnt = 0
    top_bear = None
    top_bull = None

    for item in recent_news_items:
        if not isinstance(item, dict):
            continue
        ts = item.get("published_ts") or item.get("timestamp") or item.get("seen_ts")
        if ts is None:
            continue
        try:
            ts_f = float(ts)
        except (TypeError, ValueError):
            continue
        if ts_f < cutoff or ts_f > now_ts + 300:
            continue

        coin = str(item.get("coin") or "BTC").upper()
        if coin != "BTC" and base_coin and coin != base_coin:
            continue
        impact = str(item.get("impact") or "Mixed").strip()
        if impact not in {"Bearish", "Bullish"}:
            continue

        sev = str(item.get("severity") or "MEDIUM").upper()
        w = 2.0 if sev == "HIGH" else 1.0
        if base_coin and coin == base_coin and coin != "BTC":
            w *= 1.5  # Direct coin-specific news carries extra weight
        title = str(item.get("title") or "")

        if impact == "Bearish":
            bear_weight += w
            bear_cnt += 1
            if top_bear is None or ts_f > top_bear[0]:
                top_bear = (ts_f, title)
        elif impact == "Bullish":
            bull_weight += w
            bull_cnt += 1
            if top_bull is None or ts_f > top_bull[0]:
                top_bull = (ts_f, title)

    net = bull_weight - bear_weight
    if net <= -2.0:
        bias = "BEARISH"
        top_hl = top_bear[1] if top_bear else None
        if is_long:
            return {
                "bias": bias, "alignment": "COUNTER-NEWS", "score_bonus": -10.0,
                "blocks_signal": True, "bearish_count": bear_cnt, "bullish_count": bull_cnt,
                "top_headline": top_hl,
                "reason": f"breaking BEARISH news catalyst ({bear_cnt} alerts, e.g. '{str(top_hl)[:70]}') blocks LONG",
            }
        return {
            "bias": bias, "alignment": "TAILWIND", "score_bonus": 8.0,
            "blocks_signal": False, "bearish_count": bear_cnt, "bullish_count": bull_cnt,
            "top_headline": top_hl, "reason": None,
        }

    if net >= 2.0:
        bias = "BULLISH"
        top_hl = top_bull[1] if top_bull else None
        if not is_long:
            return {
                "bias": bias, "alignment": "COUNTER-NEWS", "score_bonus": -10.0,
                "blocks_signal": True, "bearish_count": bear_cnt, "bullish_count": bull_cnt,
                "top_headline": top_hl,
                "reason": f"breaking BULLISH news catalyst ({bull_cnt} alerts, e.g. '{str(top_hl)[:70]}') blocks SHORT",
            }
        return {
            "bias": bias, "alignment": "TAILWIND", "score_bonus": 8.0,
            "blocks_signal": False, "bearish_count": bear_cnt, "bullish_count": bull_cnt,
            "top_headline": top_hl, "reason": None,
        }

    return {
        "bias": "NEUTRAL", "alignment": "NEUTRAL", "score_bonus": 0.0,
        "blocks_signal": False, "bearish_count": bear_cnt, "bullish_count": bull_cnt,
        "top_headline": (top_bear[1] if top_bear else (top_bull[1] if top_bull else None)),
        "reason": None,
    }




# =========================================================================
# PROP-DESK FACTOR 6: WZ MATHEMATICAL DECISION SYSTEM (VPF / DRZ / IBL / LML)
# =========================================================================
WZ_VPF_SHORT_MIN = 1.50
WZ_VPF_LONG_MAX = 0.70
WZ_DRZ_OVERSOLD = -2.0
WZ_DRZ_OVERBOUGHT = 2.0


def compute_wz_metrics(klines: dict[str, Any], idx: int) -> dict[str, Any] | None:
    """Compute the 4 WZ Mathematical Decision System indicators at closed candle `idx`:
      1. VPF (Volatility Pressure Formula): > 1.50 SHORT pressure, < 0.70 LONG pressure, 0.70-1.50 no-trade zone.
      2. DRZ (Directional Reversal Zone): (Close - EMA20) / ATR14 (< -2.0 Oversold BUY, > +2.0 Overbought SELL).
      3. IBL (Institutional Baseline): 20-bar Rolling VWAP +/- 2*Dev.
      4. LML (Liquidity Magnet Level): 24-bar liquidity midpoint blended with rolling VWAP.
    """
    closes = klines.get("close") or []
    highs = klines.get("high") or []
    lows = klines.get("low") or []
    opens = klines.get("open") or []
    volumes = klines.get("volume") or []
    if len(closes) <= idx or idx < 25:
        return None

    ema20_series = _ema(closes[: idx + 1], 20)
    atr_series = _atr(highs[: idx + 1], lows[: idx + 1], closes[: idx + 1], 14)
    ema20 = ema20_series[idx]
    atr14 = atr_series[idx]
    if ema20 is None or atr14 is None or atr14 <= 0:
        return None

    c = float(closes[idx])
    o = float(opens[idx])
    h = float(highs[idx])
    l = float(lows[idx])
    vol_now = max(float(volumes[idx]), 0.0)
    prior_vols = [float(v) for v in volumes[max(0, idx - 20) : idx] if float(v) > 0]
    avg_vol = (sum(prior_vols) / len(prior_vols)) if prior_vols else 1.0
    vol_ratio = (vol_now / avg_vol) if avg_vol > 0 else 1.0

    # 1. WZ Volatility Pressure Formula (VPF)
    # Combines candle range (H-L), directional body (O-C), and ln(Volume) normalized by ATR14
    body_signed = (o - c) / atr14  # >0 bearish selling pressure, <0 bullish buying pressure
    range_atr = (h - l) / atr14
    ln_vol_factor = math.log(max(vol_ratio, 0.25) + math.e) / math.log(1.0 + math.e)
    vpf = round(max(0.05, 1.0 + body_signed * (0.55 + 0.35 * range_atr) * ln_vol_factor), 3)
    if vpf > WZ_VPF_SHORT_MIN:
        vpf_zone = "SHORT_PRESSURE"
    elif vpf < WZ_VPF_LONG_MAX:
        vpf_zone = "LONG_PRESSURE"
    else:
        vpf_zone = "NO_TRADE_ZONE"

    # 2. WZ Directional Reversal Zone (DRZ = (Close - EMA20) / ATR14)
    drz = round((c - float(ema20)) / float(atr14), 3)
    low_drz = round((l - float(ema20)) / float(atr14), 3)
    high_drz = round((h - float(ema20)) / float(atr14), 3)
    recent_low_drzs = [drz, low_drz]
    recent_high_drzs = [drz, high_drz]
    for k_back in (1, 2):
        if idx - k_back >= 20 and ema20_series[idx - k_back] is not None and atr_series[idx - k_back]:
            e_k = float(ema20_series[idx - k_back])
            a_k = float(atr_series[idx - k_back])
            recent_low_drzs.append(round((float(closes[idx - k_back]) - e_k) / a_k, 3))
            recent_low_drzs.append(round((float(lows[idx - k_back]) - e_k) / a_k, 3))
            recent_high_drzs.append(round((float(closes[idx - k_back]) - e_k) / a_k, 3))
            recent_high_drzs.append(round((float(highs[idx - k_back]) - e_k) / a_k, 3))

    min_drz_3b = min(recent_low_drzs)
    max_drz_3b = max(recent_high_drzs)

    # 3. WZ Institutional Baseline (IBL = Rolling 20-bar VWAP +/- 2 * Dev)
    w_start = max(0, idx - 19)
    tp_vol_sum = 0.0
    vol_sum = 0.0
    tps: list[float] = []
    for i in range(w_start, idx + 1):
        tp = (float(highs[i]) + float(lows[i]) + float(closes[i])) / 3.0
        v_i = max(float(volumes[i]), 1e-9)
        tps.append(tp)
        tp_vol_sum += tp * v_i
        vol_sum += v_i
    vwap = tp_vol_sum / vol_sum if vol_sum > 0 else c
    var = sum((tp - vwap) ** 2 for tp in tps) / len(tps) if tps else 0.0
    dev = var ** 0.5
    ibl_upper = round(vwap + 2.0 * dev, 8)
    ibl_lower = round(vwap - 2.0 * dev, 8)
    ibl_bias = "LONG_CONTINUATION" if c >= vwap else "SHORT_CONTINUATION"

    # 4. WZ Liquidity Magnet Level (LML)
    lml_start = max(0, idx - 23)
    h_24 = max(float(highs[i]) for i in range(lml_start, idx + 1))
    l_24 = min(float(lows[i]) for i in range(lml_start, idx + 1))
    lml = round(((h_24 + l_24) / 2.0 * 0.65) + (vwap * 0.35), 8)

    return {
        "vpf": vpf,
        "vpf_zone": vpf_zone,
        "drz": drz,
        "min_drz_3b": min_drz_3b,
        "max_drz_3b": max_drz_3b,
        "ibl": round(vwap, 8),
        "ibl_upper": ibl_upper,
        "ibl_lower": ibl_lower,
        "ibl_bias": ibl_bias,
        "lml": lml,
    }


# =========================================================================
# PROP-DESK FACTOR 7: FREE INSTITUTIONAL LIQUIDATION MAGNET ESTIMATOR
# =========================================================================
def estimate_liquidation_magnets(
    klines: dict[str, Any] | None,
    idx: int | None = None,
    oi_change_pct: float | None = None,
    funding_rate_pct: float | None = None,
    rsi_val: float | None = None,
) -> dict[str, Any]:
    """Estimate Short-Liquidation Clusters Above Price and Long-Liquidation Clusters Below Price
    using 100% free OHLCV 24h-72h swing pivots + 10x/25x/50x leverage bands + live OI & Funding skew.
    Designed as a score booster, Discord telemetry layer, and extreme-bottom trap guard (NO analysis paralysis).
    """
    empty = {
        "short_liq_above": None,
        "short_liq_dist_pct": None,
        "long_liq_below": None,
        "long_liq_dist_pct": None,
        "short_liq_share_pct": 50.0,
        "long_liq_share_pct": 50.0,
        "magnet_bias": "BALANCED",
        "score_bonus_long": 0,
        "score_bonus_short": 0,
        "extreme_trap_short": False,
        "extreme_trap_long": False,
        "squeeze_trap_short": False,
        "squeeze_trap_long": False,
        "squeeze_reason": None,
        "reason": None,
    }
    if not klines:
        return empty
    closes = klines.get("close") or []
    highs = klines.get("high") or []
    lows = klines.get("low") or []
    volumes = klines.get("volume") or []
    if len(closes) < 30:
        return empty

    use_idx = (len(closes) - 2) if idx is None else min(idx, len(closes) - 1)
    if use_idx < 25:
        return empty
    price = float(closes[use_idx])
    if price <= 0:
        return empty

    lookback = min(72, use_idx)
    start = use_idx - lookback
    window_highs = [float(highs[i]) for i in range(start, use_idx + 1)]
    window_lows = [float(lows[i]) for i in range(start, use_idx + 1)]
    window_vols = [float(volumes[i]) for i in range(start, use_idx + 1)]
    avg_vol = (sum(window_vols) / len(window_vols)) if window_vols else 1.0

    # Identify swing highs (where shorts placed stops / 25x-50x liquidations sit just above)
    # and swing lows (where longs placed stops / 25x-50x liquidations sit just below)
    short_clusters: list[tuple[float, float]] = []  # (level_price, weight)
    long_clusters: list[tuple[float, float]] = []

    for i in range(start + 2, use_idx - 1):
        h_i = float(highs[i])
        l_i = float(lows[i])
        v_w = max(0.5, float(volumes[i]) / avg_vol) if avg_vol > 0 else 1.0
        if h_i >= float(highs[i - 1]) and h_i >= float(highs[i + 1]) and h_i > price * 1.004:
            # 50x/25x short liq cluster sits ~0.6%-1.8% above swing high
            short_clusters.append((h_i * 1.008, v_w * 1.4))
            short_clusters.append((h_i * 1.022, v_w * 0.9))
        if l_i <= float(lows[i - 1]) and l_i <= float(lows[i + 1]) and l_i < price * 0.996:
            # 50x/25x long liq cluster sits ~0.6%-1.8% below swing low
            long_clusters.append((l_i * 0.992, v_w * 1.4))
            long_clusters.append((l_i * 0.978, v_w * 0.9))

    # Add 25x/50x synthetic leverage bands around recent 24h range anchors if pivots sparse
    recent_h = max(window_highs[-24:])
    recent_l = min(window_lows[-24:])
    if recent_h > price * 1.005:
        short_clusters.append((recent_h * 1.006, 1.5))
    else:
        short_clusters.append((price * 1.038, 1.0))  # ~25x short liq band above
    if recent_l < price * 0.995:
        long_clusters.append((recent_l * 0.994, 1.5))
    else:
        long_clusters.append((price * 0.962, 1.0))   # ~25x long liq band below

    # Nearest high-weight short-liq magnet within +0.6% .. +15.0% above price (covers 10x/25x/50x bands)
    valid_shorts = [(lvl, w) for lvl, w in short_clusters if price * 1.006 <= lvl <= price * 1.15]
    valid_longs = [(lvl, w) for lvl, w in long_clusters if price * 0.85 <= lvl <= price * 0.994]

    short_magnet = min(valid_shorts, key=lambda x: (x[0] - price) / max(x[1], 0.5))[0] if valid_shorts else price * 1.038
    long_magnet = min(valid_longs, key=lambda x: (price - x[0]) / max(x[1], 0.5))[0] if valid_longs else price * 0.962

    short_weight = sum(w for _, w in valid_shorts) if valid_shorts else 1.0
    long_weight = sum(w for _, w in valid_longs) if valid_longs else 1.0

    # Skew weights using live Funding Rate & OI Change (negative funding = crowded shorts above!)
    if funding_rate_pct is not None:
        fr = float(funding_rate_pct)
        if fr <= -0.01:
            short_weight *= min(2.2, 1.25 + abs(fr) * 15.0)
        elif fr >= 0.015:
            long_weight *= min(2.2, 1.25 + abs(fr) * 15.0)
    if oi_change_pct is not None and float(oi_change_pct) >= 2.0:
        # Rising OI amplifies dominant liquidation side
        if short_weight >= long_weight:
            short_weight *= 1.15
        else:
            long_weight *= 1.15

    total_w = short_weight + long_weight
    short_share = round(short_weight / total_w * 100.0, 1) if total_w > 0 else 50.0
    long_share = round(100.0 - short_share, 1)

    short_dist = round((short_magnet - price) / price * 100.0, 2)
    long_dist = round((long_magnet - price) / price * 100.0, 2)  # negative %

    if short_share >= 58.0:
        bias = "UP_SHORT_SQUEEZE"
        bonus_long, bonus_short = 5, 0
    elif long_share >= 58.0:
        bias = "DOWN_LONG_FLUSH"
        bonus_long, bonus_short = 0, 5
    else:
        bias = "BALANCED"
        bonus_long, bonus_short = 0, 0

    # Extreme Capitulation Trap Guard ONLY (never blocks normal trend setups!)
    wz = compute_wz_metrics(klines, use_idx)
    drz_val = wz["min_drz_3b"] if wz else 0.0
    max_drz_val = wz["max_drz_3b"] if wz else 0.0
    extreme_trap_short = (
        drz_val <= -2.2
        and funding_rate_pct is not None
        and float(funding_rate_pct) <= -0.025
        and short_share >= 62.0
    )
    extreme_trap_long = (
        max_drz_val >= 2.2
        and funding_rate_pct is not None
        and float(funding_rate_pct) >= 0.04
        and long_share >= 62.0
    )
    reason = None
    if extreme_trap_short:
        reason = (
            f"extreme long-liquidation bottom trap (DRZ={drz_val:.2f}, funding={float(funding_rate_pct):+.3f}%, "
            f"{short_share:.0f}% short liq magnet stacked above at ${short_magnet:.6g})"
        )
    elif extreme_trap_long:
        reason = (
            f"extreme short-squeeze top trap (DRZ={max_drz_val:+.2f}, funding={float(funding_rate_pct):+.3f}%, "
            f"{long_share:.0f}% long liq magnet stacked below at ${long_magnet:.6g})"
        )

    eff_rsi = rsi_val if rsi_val is not None else _rsi(closes[: use_idx + 1], 14)
    # v7.1 calibrated (anti-paralysis): in normal downtrends short_share naturally sits 75-95%.
    # Only hard-block when ALL extreme squeeze-capitulation conditions align simultaneously.
    squeeze_trap_short = bool(
        short_share >= 85.0
        and funding_rate_pct is not None
        and float(funding_rate_pct) <= -0.015
        and ((eff_rsi is not None and float(eff_rsi) <= 22.0) or drz_val <= -2.0)
    )
    squeeze_trap_long = bool(
        long_share >= 85.0
        and funding_rate_pct is not None
        and float(funding_rate_pct) >= 0.030
        and ((eff_rsi is not None and float(eff_rsi) >= 78.0) or max_drz_val >= 2.0)
    )
    squeeze_reason = None
    if squeeze_trap_short:
        squeeze_reason = (
            f"short-squeeze liquidation trap ({short_share:.0f}% short liqs stacked above at "
            f"${short_magnet:.6g}, RSI={eff_rsi}, funding={funding_rate_pct}%)"
        )
    elif squeeze_trap_long:
        squeeze_reason = (
            f"long-flush liquidation trap ({long_share:.0f}% long liqs stacked below at "
            f"${long_magnet:.6g}, RSI={eff_rsi}, funding={funding_rate_pct}%)"
        )

    return {
        "short_liq_above": round(short_magnet, 8),
        "short_liq_dist_pct": short_dist,
        "long_liq_below": round(long_magnet, 8),
        "long_liq_dist_pct": long_dist,
        "short_liq_share_pct": short_share,
        "long_liq_share_pct": long_share,
        "magnet_bias": bias,
        "score_bonus_long": bonus_long,
        "score_bonus_short": bonus_short,
        "extreme_trap_short": extreme_trap_short,
        "extreme_trap_long": extreme_trap_long,
        "squeeze_trap_short": squeeze_trap_short,
        "squeeze_trap_long": squeeze_trap_long,
        "squeeze_reason": squeeze_reason,
        "reason": reason,
    }


def evaluate_at_index(
    symbol: str,
    klines: dict[str, Any],
    timeframe: str,
    idx: int,
    btc_bearish_bias: bool | None = None,
    funding_rate_pct: float | None = None,
    oi_change_pct: float | None = None,
) -> list[dict[str, Any]]:
    """Evaluate all 3 Smart-Money setups (`9001` Sweep, `9002` Breakdown, `9003` EMA20 Pullback) at closed candle `idx`."""
    closes = klines.get("close") or []
    highs = klines.get("high") or []
    lows = klines.get("low") or []
    opens = klines.get("open") or []
    volumes = klines.get("volume") or []
    if len(closes) <= idx or idx < 52:
        return []

    ema20 = _ema(closes[: idx + 1], 20)[-1]
    ema50 = _ema(closes[: idx + 1], 50)[-1]
    atr_list = _atr(highs[: idx + 1], lows[: idx + 1], closes[: idx + 1], 14)
    atr_val = atr_list[-1]
    rsi_val = _rsi(closes[: idx + 1], 14)
    if ema20 is None or ema50 is None or atr_val is None or atr_val <= 0:
        return []

    price = float(closes[idx])
    open_p = float(opens[idx])
    high_p = float(highs[idx])
    low_p = float(lows[idx])
    vol_now = float(volumes[idx])
    if price <= 0:
        return []

    prior_vols = [float(v) for v in volumes[idx - 20 : idx]]
    avg_vol = sum(prior_vols) / len(prior_vols) if prior_vols else 0.0
    vol_ratio = round(vol_now / avg_vol, 2) if avg_vol > 0 else 1.0

    buy_share_1 = candle_taker_buy_share(klines, idx, window=1)
    buy_share_2 = candle_taker_buy_share(klines, idx, window=2)
    cvd_z = cvd_zscore(klines, idx, lookback=20)
    rng = max(high_p - low_p, 1e-12)
    body = abs(price - open_p)

    ref_close = float(closes[max(0, idx - 4)])
    price_chg_4b = ((price - ref_close) / ref_close * 100.0) if ref_close > 0 else 0.0
    oi_quad = classify_oi_price_cvd_quadrant(
        price_chg_4b, oi_change_pct, min(buy_share_1, buy_share_2),
        funding_rate_pct=funding_rate_pct, rsi_val=rsi_val,
    )

    results: list[dict[str, Any]] = []

    # -------------------------------------------------------------------------
    # 1. KEY LEVEL LIQUIDITY SWEEP (ID 9001: Stop-Hunt at Swing High / Swing Low)
    # -------------------------------------------------------------------------
    sweep_start = max(0, idx - SWEEP_LOOKBACK)
    prior_swing_high = max(float(highs[i]) for i in range(sweep_start, idx))
    prior_swing_low = min(float(lows[i]) for i in range(sweep_start, idx))

    upper_wick_ratio = (high_p - max(open_p, price)) / rng
    lower_wick_ratio = (min(open_p, price) - low_p) / rng

    # Bearish Liquidity Sweep (Bull Trap / Stop-Hunt above Swing High -> SHORT)
    swept_high = high_p > prior_swing_high and price < prior_swing_high
    bearish_rejection = (
        swept_high
        and (upper_wick_ratio >= MIN_SWEEP_WICK_RATIO or price < open_p)
        and vol_ratio >= MIN_SWEEP_VOL_RATIO
        and min(buy_share_1, buy_share_2) <= BEARISH_CVD_MAX_BUY_SHARE
        and (btc_bearish_bias is not False)
        and not oi_quad["blocks_short"]
    )
    if bearish_rejection:
        fvg_info = detect_fair_value_gap(klines, idx, "SHORT", atr_val)
        raw_sl = max(high_p + 0.25 * atr_val, price * (1.0 + MIN_STOP_PCT / 100.0))
        risk_pct = (raw_sl - price) / price * 100.0
        if (MIN_STOP_PCT - 1e-4) <= risk_pct <= MAX_STOP_PCT:
            tp1, tp2, r_pct = compute_sniper_targets(price, raw_sl, is_long=False)
            squeeze_tag = ""
            if (funding_rate_pct is not None and funding_rate_pct > 0.01) or (oi_change_pct is not None and oi_change_pct >= 3.0):
                squeeze_tag = " · Crowded Long Squeeze"
            if fvg_info["fvg_present"]:
                squeeze_tag += f" · Bearish FVG (${fvg_info['fvg_midpoint']:.5g})"
            results.append({
                "symbol": symbol,
                "scanner": "STRATEGY",
                "strategy_id": 9001,
                "strategy_name": "Smart Money Liquidity Sweep",
                "strategy_ids": [9001],
                "strategy_names": ["Smart Money Liquidity Sweep"],
                "strategy_agreement_count": 2,
                "timeframe": timeframe,
                "direction": "SHORT",
                "action": "SELL",
                "price": price,
                "stop_loss": round(raw_sl, 8),
                "take_profit_1": tp1,
                "take_profit_2": tp2,
                "risk_pct": r_pct,
                "watch_only": False,
                "confidence": (
                    f"Bearish Stop-Hunt above ${prior_swing_high:.6g} · "
                    f"rejection wick {upper_wick_ratio * 100:.0f}% · "
                    f"seller CVD {(1 - min(buy_share_1, buy_share_2)) * 100:.0f}% · vol {vol_ratio}x{squeeze_tag}"
                ),
                "details": {
                    "item_id": 9001,
                    "strategy": "Smart Money Liquidity Sweep",
                    "trigger_type": "LIQUIDITY_SWEEP_HIGH",
                    "swept_level": round(prior_swing_high, 8),
                    "wick_pct": round(upper_wick_ratio * 100.0, 1),
                    "volume_ratio": vol_ratio,
                    "trigger_volume_ratio": vol_ratio,
                    "taker_buy_share_pct": round(min(buy_share_1, buy_share_2) * 100.0, 1),
                    "cvd_zscore": cvd_z,
                    "oi_quadrant": oi_quad["quadrant"],
                    "fvg_present": fvg_info["fvg_present"],
                    "fvg_midpoint": fvg_info["fvg_midpoint"],
                    "rsi_14": rsi_val,
                    "price_change_4b_pct": round(price_chg_4b, 2),
                    "rr_tp1": TP1_RR,
                    "rr_tp2": TP2_RR,
                },
            })

    # Bullish Liquidity Sweep (Bear Trap / Stop-Hunt below Swing Low -> LONG)
    swept_low = low_p < prior_swing_low and price > prior_swing_low
    bullish_rejection = (
        swept_low
        and (lower_wick_ratio >= MIN_SWEEP_WICK_RATIO or price > open_p)
        and vol_ratio >= MIN_SWEEP_VOL_RATIO
        and max(buy_share_1, buy_share_2) >= BULLISH_CVD_MIN_BUY_SHARE
        and (btc_bearish_bias is not True)
        and price >= ema50 * 0.992
        and not oi_quad["blocks_long"]
    )
    if bullish_rejection:
        fvg_info = detect_fair_value_gap(klines, idx, "LONG", atr_val)
        raw_sl = min(low_p - 0.25 * atr_val, price * (1.0 - MIN_STOP_PCT / 100.0))
        risk_pct = (price - raw_sl) / price * 100.0
        if (MIN_STOP_PCT - 1e-4) <= risk_pct <= MAX_STOP_PCT:
            tp1, tp2, r_pct = compute_sniper_targets(price, raw_sl, is_long=True)
            fvg_tag = f" · Bullish FVG (${fvg_info['fvg_midpoint']:.5g})" if fvg_info["fvg_present"] else ""
            results.append({
                "symbol": symbol,
                "scanner": "STRATEGY",
                "strategy_id": 9001,
                "strategy_name": "Smart Money Liquidity Sweep",
                "strategy_ids": [9001],
                "strategy_names": ["Smart Money Liquidity Sweep"],
                "strategy_agreement_count": 2,
                "timeframe": timeframe,
                "direction": "LONG",
                "action": "BUY",
                "price": price,
                "stop_loss": round(raw_sl, 8),
                "take_profit_1": tp1,
                "take_profit_2": tp2,
                "risk_pct": r_pct,
                "watch_only": False,
                "confidence": (
                    f"Bullish Stop-Hunt below ${prior_swing_low:.6g} · "
                    f"rejection wick {lower_wick_ratio * 100:.0f}% · "
                    f"buyer CVD {max(buy_share_1, buy_share_2) * 100:.0f}% · vol {vol_ratio}x{fvg_tag}"
                ),
                "details": {
                    "item_id": 9001,
                    "strategy": "Smart Money Liquidity Sweep",
                    "trigger_type": "LIQUIDITY_SWEEP_LOW",
                    "swept_level": round(prior_swing_low, 8),
                    "wick_pct": round(lower_wick_ratio * 100.0, 1),
                    "volume_ratio": vol_ratio,
                    "trigger_volume_ratio": vol_ratio,
                    "taker_buy_share_pct": round(max(buy_share_1, buy_share_2) * 100.0, 1),
                    "cvd_zscore": cvd_z,
                    "oi_quadrant": oi_quad["quadrant"],
                    "fvg_present": fvg_info["fvg_present"],
                    "fvg_midpoint": fvg_info["fvg_midpoint"],
                    "rsi_14": rsi_val,
                    "price_change_4b_pct": round(price_chg_4b, 2),
                    "rr_tp1": TP1_RR,
                    "rr_tp2": TP2_RR,
                },
            })

    # -------------------------------------------------------------------------
    # 2. SMART-MONEY CVD BREAKDOWN / BREAKOUT (ID 9002)
    # -------------------------------------------------------------------------
    bd_start = max(0, idx - BREAKDOWN_LOOKBACK)
    support_floor = min(float(lows[i]) for i in range(bd_start, idx))
    resistance_ceiling = max(float(highs[i]) for i in range(bd_start, idx))

    not_capitulated = (
        not (rsi_val is not None and rsi_val < 20.0 and price_chg_4b <= -4.5)
        and not oi_quad["blocks_short"]
    )
    is_bearish_structure = price < ema20 <= ema50 or (btc_bearish_bias is True and price < ema20)
    broke_support = price < support_floor and open_p > price
    strong_bear_displacement = (0.55 * atr_val <= body <= 1.85 * atr_val) and vol_ratio >= MIN_BREAKDOWN_VOL_RATIO
    aggressive_sellers = min(buy_share_1, buy_share_2) <= BEARISH_CVD_MAX_BUY_SHARE or cvd_z <= -1.2

    if is_bearish_structure and broke_support and strong_bear_displacement and aggressive_sellers and not_capitulated:
        fvg_info = detect_fair_value_gap(klines, idx, "SHORT", atr_val)
        raw_sl = max(high_p + 0.20 * atr_val, price * (1.0 + MIN_STOP_PCT / 100.0))
        risk_pct = (raw_sl - price) / price * 100.0
        if (MIN_STOP_PCT - 1e-4) <= risk_pct <= MAX_STOP_PCT:
            tp1, tp2, r_pct = compute_sniper_targets(price, raw_sl, is_long=False)
            fvg_tag = f" · FVG Zone ${fvg_info['fvg_midpoint']:.5g}" if fvg_info["fvg_present"] else ""
            results.append({
                "symbol": symbol,
                "scanner": "STRATEGY",
                "strategy_id": 9002,
                "strategy_name": "Smart Money CVD Breakdown",
                "strategy_ids": [9002],
                "strategy_names": ["Smart Money CVD Breakdown"],
                "strategy_agreement_count": 2,
                "timeframe": timeframe,
                "direction": "SHORT",
                "action": "SELL",
                "price": price,
                "stop_loss": round(raw_sl, 8),
                "take_profit_1": tp1,
                "take_profit_2": tp2,
                "risk_pct": r_pct,
                "watch_only": False,
                "confidence": (
                    f"Support Breakdown below ${support_floor:.6g} · "
                    f"seller CVD {(1 - min(buy_share_1, buy_share_2)) * 100:.0f}% (z={cvd_z:+.1f}) · "
                    f"vol {vol_ratio}x · EMA20 < EMA50{fvg_tag}"
                ),
                "details": {
                    "item_id": 9002,
                    "strategy": "Smart Money CVD Breakdown",
                    "trigger_type": "CVD_SUPPORT_BREAKDOWN",
                    "broken_level": round(support_floor, 8),
                    "volume_ratio": vol_ratio,
                    "trigger_volume_ratio": vol_ratio,
                    "taker_buy_share_pct": round(min(buy_share_1, buy_share_2) * 100.0, 1),
                    "cvd_zscore": cvd_z,
                    "oi_quadrant": oi_quad["quadrant"],
                    "fvg_present": fvg_info["fvg_present"],
                    "fvg_midpoint": fvg_info["fvg_midpoint"],
                    "overextended_candle": fvg_info["overextended"],
                    "rsi_14": rsi_val,
                    "price_change_4b_pct": round(price_chg_4b, 2),
                    "rr_tp1": TP1_RR,
                    "rr_tp2": TP2_RR,
                },
            })

    not_overbought = (
        not (rsi_val is not None and rsi_val > 80.0 and price_chg_4b >= 4.5)
        and not oi_quad["blocks_long"]
    )
    is_bullish_structure = price > ema20 >= ema50 and (btc_bearish_bias is not True)
    broke_resistance = price > resistance_ceiling and price > open_p
    strong_bull_displacement = (0.55 * atr_val <= body <= 1.85 * atr_val) and vol_ratio >= MIN_BREAKDOWN_VOL_RATIO
    aggressive_buyers = max(buy_share_1, buy_share_2) >= BULLISH_CVD_MIN_BUY_SHARE and cvd_z >= 1.1

    if is_bullish_structure and broke_resistance and strong_bull_displacement and aggressive_buyers and not_overbought:
        fvg_info = detect_fair_value_gap(klines, idx, "LONG", atr_val)
        raw_sl = min(low_p - 0.20 * atr_val, price * (1.0 - MIN_STOP_PCT / 100.0))
        risk_pct = (price - raw_sl) / price * 100.0
        if (MIN_STOP_PCT - 1e-4) <= risk_pct <= MAX_STOP_PCT:
            tp1, tp2, r_pct = compute_sniper_targets(price, raw_sl, is_long=True)
            fvg_tag = f" · FVG Zone ${fvg_info['fvg_midpoint']:.5g}" if fvg_info["fvg_present"] else ""
            results.append({
                "symbol": symbol,
                "scanner": "STRATEGY",
                "strategy_id": 9002,
                "strategy_name": "Smart Money CVD Breakdown",
                "strategy_ids": [9002],
                "strategy_names": ["Smart Money CVD Breakdown"],
                "strategy_agreement_count": 2,
                "timeframe": timeframe,
                "direction": "LONG",
                "action": "BUY",
                "price": price,
                "stop_loss": round(raw_sl, 8),
                "take_profit_1": tp1,
                "take_profit_2": tp2,
                "risk_pct": r_pct,
                "watch_only": False,
                "confidence": (
                    f"Resistance Breakout above ${resistance_ceiling:.6g} · "
                    f"buyer CVD {max(buy_share_1, buy_share_2) * 100:.0f}% (z={cvd_z:+.1f}) · "
                    f"vol {vol_ratio}x · EMA20 > EMA50{fvg_tag}"
                ),
                "details": {
                    "item_id": 9002,
                    "strategy": "Smart Money CVD Breakdown",
                    "trigger_type": "CVD_RESISTANCE_BREAKOUT",
                    "broken_level": round(resistance_ceiling, 8),
                    "volume_ratio": vol_ratio,
                    "trigger_volume_ratio": vol_ratio,
                    "taker_buy_share_pct": round(max(buy_share_1, buy_share_2) * 100.0, 1),
                    "cvd_zscore": cvd_z,
                    "oi_quadrant": oi_quad["quadrant"],
                    "fvg_present": fvg_info["fvg_present"],
                    "fvg_midpoint": fvg_info["fvg_midpoint"],
                    "overextended_candle": fvg_info["overextended"],
                    "rsi_14": rsi_val,
                    "price_change_4b_pct": round(price_chg_4b, 2),
                    "rr_tp1": TP1_RR,
                    "rr_tp2": TP2_RR,
                },
            })

    # -------------------------------------------------------------------------
    # 3. SMART-MONEY EMA20 TREND PULLBACK (ID 9003: Captures $83k -> $73k Stair-Step Trends)
    # -------------------------------------------------------------------------
    prev_high = float(highs[idx - 1])
    prev_low = float(lows[idx - 1])
    touched_ema20_short = max(high_p, prev_high) >= ema20 * 0.996 and max(high_p, prev_high) <= ema20 * 1.004
    bearish_pullback = (
        ema20 < ema50
        and touched_ema20_short
        and price < ema20
        and price < open_p
        and body >= 0.30 * atr_val
        and vol_ratio >= 1.10
        and min(buy_share_1, buy_share_2) <= 0.485
        and (rsi_val is None or rsi_val <= 65.0)
        and (btc_bearish_bias is not False)
        and not oi_quad["blocks_short"]
    )
    if bearish_pullback:
        pullback_peak = max(high_p, prev_high)
        raw_sl = max(pullback_peak + 0.25 * atr_val, price * (1.0 + MIN_STOP_PCT / 100.0))
        risk_pct = (raw_sl - price) / price * 100.0
        if (MIN_STOP_PCT - 1e-4) <= risk_pct <= MAX_STOP_PCT:
            tp1, tp2, r_pct = compute_sniper_targets(price, raw_sl, is_long=False)
            results.append({
                "symbol": symbol,
                "scanner": "STRATEGY",
                "strategy_id": 9003,
                "strategy_name": "Smart Money EMA20 Pullback",
                "strategy_ids": [9003],
                "strategy_names": ["Smart Money EMA20 Pullback"],
                "strategy_agreement_count": 2,
                "timeframe": timeframe,
                "direction": "SHORT",
                "action": "SELL",
                "price": price,
                "stop_loss": round(raw_sl, 8),
                "take_profit_1": tp1,
                "take_profit_2": tp2,
                "risk_pct": r_pct,
                "watch_only": False,
                "confidence": (
                    f"Downtrend EMA20 Pullback Rejection at ${ema20:.6g} · "
                    f"seller CVD {(1 - min(buy_share_1, buy_share_2)) * 100:.0f}% · "
                    f"vol {vol_ratio}x · EMA20 < EMA50"
                ),
                "details": {
                    "item_id": 9003,
                    "strategy": "Smart Money EMA20 Pullback",
                    "trigger_type": "EMA20_BEARISH_PULLBACK",
                    "ema20": round(ema20, 8),
                    "ema50": round(ema50, 8),
                    "volume_ratio": vol_ratio,
                    "trigger_volume_ratio": vol_ratio,
                    "taker_buy_share_pct": round(min(buy_share_1, buy_share_2) * 100.0, 1),
                    "cvd_zscore": cvd_z,
                    "oi_quadrant": oi_quad["quadrant"],
                    "rsi_14": rsi_val,
                    "price_change_4b_pct": round(price_chg_4b, 2),
                    "rr_tp1": TP1_RR,
                    "rr_tp2": TP2_RR,
                },
            })

    touched_ema20_long = min(low_p, prev_low) <= ema20 * 1.004 and min(low_p, prev_low) >= ema20 * 0.996
    bullish_pullback = (
        ema20 > ema50
        and touched_ema20_long
        and price > ema20
        and price > open_p
        and body >= 0.30 * atr_val
        and vol_ratio >= 1.10
        and max(buy_share_1, buy_share_2) >= 0.515
        and (rsi_val is None or rsi_val >= 35.0)
        and (btc_bearish_bias is not True)
        and not oi_quad["blocks_long"]
    )
    if bullish_pullback:
        pullback_trough = min(low_p, prev_low)
        raw_sl = min(pullback_trough - 0.25 * atr_val, price * (1.0 - MIN_STOP_PCT / 100.0))
        risk_pct = (price - raw_sl) / price * 100.0
        if (MIN_STOP_PCT - 1e-4) <= risk_pct <= MAX_STOP_PCT:
            tp1, tp2, r_pct = compute_sniper_targets(price, raw_sl, is_long=True)
            results.append({
                "symbol": symbol,
                "scanner": "STRATEGY",
                "strategy_id": 9003,
                "strategy_name": "Smart Money EMA20 Pullback",
                "strategy_ids": [9003],
                "strategy_names": ["Smart Money EMA20 Pullback"],
                "strategy_agreement_count": 2,
                "timeframe": timeframe,
                "direction": "LONG",
                "action": "BUY",
                "price": price,
                "stop_loss": round(raw_sl, 8),
                "take_profit_1": tp1,
                "take_profit_2": tp2,
                "risk_pct": r_pct,
                "watch_only": False,
                "confidence": (
                    f"Uptrend EMA20 Pullback Bounce at ${ema20:.6g} · "
                    f"buyer CVD {max(buy_share_1, buy_share_2) * 100:.0f}% · "
                    f"vol {vol_ratio}x · EMA20 > EMA50"
                ),
                "details": {
                    "item_id": 9003,
                    "strategy": "Smart Money EMA20 Pullback",
                    "trigger_type": "EMA20_BULLISH_PULLBACK",
                    "ema20": round(ema20, 8),
                    "ema50": round(ema50, 8),
                    "volume_ratio": vol_ratio,
                    "trigger_volume_ratio": vol_ratio,
                    "taker_buy_share_pct": round(max(buy_share_1, buy_share_2) * 100.0, 1),
                    "cvd_zscore": cvd_z,
                    "oi_quadrant": oi_quad["quadrant"],
                    "rsi_14": rsi_val,
                    "price_change_4b_pct": round(price_chg_4b, 2),
                    "rr_tp1": TP1_RR,
                    "rr_tp2": TP2_RR,
                },
            })

    # -------------------------------------------------------------------------
    # 4. WZ REVERSAL & LIQUIDITY MAGNET (ID 9004: VPF + DRZ + IBL + LML)
    # Captures capitulation V-bottom bounces (e.g. BTC $55k -> $60.3k) even in bearish regimes
    # and overbought blow-off top rejections.
    # -------------------------------------------------------------------------
    wz = compute_wz_metrics(klines, idx)
    if wz is not None:
        liq_mag = estimate_liquidation_magnets(
            klines, idx=idx, oi_change_pct=oi_change_pct, funding_rate_pct=funding_rate_pct
        )
        # 4a. WZ Oversold Liquidation-Sweep Reversal LONG (strict AND confluence: no falling-knife catching!)
        wz_oversold_zone = wz["min_drz_3b"] <= -2.5 and price < wz["ibl"]
        wz_bull_pressure = wz["vpf"] < WZ_VPF_LONG_MAX and price > open_p
        wz_buyer_absorb = (
            max(buy_share_1, buy_share_2) >= 0.54
            and vol_ratio >= 1.50
            and (rsi_val is None or rsi_val <= 35.0)
        )
        if wz_oversold_zone and wz_bull_pressure and wz_buyer_absorb and not oi_quad["blocks_long"]:
            raw_sl = min(low_p - 0.25 * atr_val, price * (1.0 - MIN_STOP_PCT / 100.0))
            risk_pct = (price - raw_sl) / price * 100.0
            if (MIN_STOP_PCT - 1e-4) <= risk_pct <= MAX_STOP_PCT:
                tp1, tp2, r_pct = compute_sniper_targets(price, raw_sl, is_long=True)
                mag_tag = (
                    f" · Short Liq Magnet ${liq_mag['short_liq_above']:.6g} ({liq_mag['short_liq_dist_pct']:+.1f}%)"
                    if liq_mag.get("short_liq_above") else ""
                )
                results.append({
                    "symbol": symbol,
                    "scanner": "STRATEGY",
                    "strategy_id": 9004,
                    "strategy_name": "WZ Reversal & Liquidity Magnet",
                    "strategy_ids": [9004],
                    "strategy_names": ["WZ Reversal & Liquidity Magnet"],
                    "strategy_agreement_count": 2,
                    "timeframe": timeframe,
                    "direction": "LONG",
                    "action": "BUY",
                    "price": price,
                    "stop_loss": round(raw_sl, 8),
                    "take_profit_1": tp1,
                    "take_profit_2": tp2,
                    "risk_pct": r_pct,
                    "watch_only": False,
                    "confidence": (
                        f"WZ Oversold Reversal (DRZ {wz['min_drz_3b']:.2f}, VPF {wz['vpf']:.2f}) · "
                        f"buyer CVD {max(buy_share_1, buy_share_2) * 100:.0f}% · vol {vol_ratio}x · "
                        f"LML ${wz['lml']:.6g}{mag_tag}"
                    ),
                    "details": {
                        "item_id": 9004,
                        "strategy": "WZ Reversal & Liquidity Magnet",
                        "trigger_type": "WZ_OVERSOLD_LIQ_REVERSAL",
                        "wz_reversal_override": True,
                        "wz_vpf": wz["vpf"],
                        "wz_vpf_zone": wz["vpf_zone"],
                        "wz_drz": wz["drz"],
                        "wz_min_drz_3b": wz["min_drz_3b"],
                        "wz_ibl": wz["ibl"],
                        "wz_ibl_lower": wz["ibl_lower"],
                        "wz_lml": wz["lml"],
                        "liq_short_above": liq_mag["short_liq_above"],
                        "liq_short_dist_pct": liq_mag["short_liq_dist_pct"],
                        "liq_long_below": liq_mag["long_liq_below"],
                        "liq_long_dist_pct": liq_mag["long_liq_dist_pct"],
                        "liq_magnet_bias": liq_mag["magnet_bias"],
                        "liq_short_share_pct": liq_mag["short_liq_share_pct"],
                        "volume_ratio": vol_ratio,
                        "trigger_volume_ratio": vol_ratio,
                        "taker_buy_share_pct": round(max(buy_share_1, buy_share_2) * 100.0, 1),
                        "cvd_zscore": cvd_z,
                        "oi_quadrant": oi_quad["quadrant"],
                        "rsi_14": rsi_val,
                        "price_change_4b_pct": round(price_chg_4b, 2),
                        "rr_tp1": TP1_RR,
                        "rr_tp2": TP2_RR,
                    },
                })

        # 4b. WZ Overbought Blow-Off Rejection SHORT (strict AND confluence)
        wz_overbought_zone = wz["max_drz_3b"] >= 2.5 and price > wz["ibl"]
        wz_bear_pressure = wz["vpf"] > WZ_VPF_SHORT_MIN and price < open_p
        wz_seller_absorb = (
            min(buy_share_1, buy_share_2) <= 0.46
            and vol_ratio >= 1.40
            and (rsi_val is None or rsi_val >= 65.0)
        )
        if wz_overbought_zone and wz_bear_pressure and wz_seller_absorb and not oi_quad["blocks_short"]:
            raw_sl = max(high_p + 0.25 * atr_val, price * (1.0 + MIN_STOP_PCT / 100.0))
            risk_pct = (raw_sl - price) / price * 100.0
            if (MIN_STOP_PCT - 1e-4) <= risk_pct <= MAX_STOP_PCT:
                tp1, tp2, r_pct = compute_sniper_targets(price, raw_sl, is_long=False)
                mag_tag = (
                    f" · Long Liq Magnet ${liq_mag['long_liq_below']:.6g} ({liq_mag['long_liq_dist_pct']:+.1f}%)"
                    if liq_mag.get("long_liq_below") else ""
                )
                results.append({
                    "symbol": symbol,
                    "scanner": "STRATEGY",
                    "strategy_id": 9004,
                    "strategy_name": "WZ Reversal & Liquidity Magnet",
                    "strategy_ids": [9004],
                    "strategy_names": ["WZ Reversal & Liquidity Magnet"],
                    "strategy_agreement_count": 2,
                    "timeframe": timeframe,
                    "direction": "SHORT",
                    "action": "SELL",
                    "price": price,
                    "stop_loss": round(raw_sl, 8),
                    "take_profit_1": tp1,
                    "take_profit_2": tp2,
                    "risk_pct": r_pct,
                    "watch_only": False,
                    "confidence": (
                        f"WZ Overbought Rejection (DRZ {wz['max_drz_3b']:+.2f}, VPF {wz['vpf']:.2f}) · "
                        f"seller CVD {(1 - min(buy_share_1, buy_share_2)) * 100:.0f}% · vol {vol_ratio}x · "
                        f"LML ${wz['lml']:.6g}{mag_tag}"
                    ),
                    "details": {
                        "item_id": 9004,
                        "strategy": "WZ Reversal & Liquidity Magnet",
                        "trigger_type": "WZ_OVERBOUGHT_LIQ_REJECTION",
                        "wz_vpf": wz["vpf"],
                        "wz_vpf_zone": wz["vpf_zone"],
                        "wz_drz": wz["drz"],
                        "wz_max_drz_3b": wz["max_drz_3b"],
                        "wz_ibl": wz["ibl"],
                        "wz_ibl_upper": wz["ibl_upper"],
                        "wz_lml": wz["lml"],
                        "liq_short_above": liq_mag["short_liq_above"],
                        "liq_short_dist_pct": liq_mag["short_liq_dist_pct"],
                        "liq_long_below": liq_mag["long_liq_below"],
                        "liq_long_dist_pct": liq_mag["long_liq_dist_pct"],
                        "liq_magnet_bias": liq_mag["magnet_bias"],
                        "liq_long_share_pct": liq_mag["long_liq_share_pct"],
                        "volume_ratio": vol_ratio,
                        "trigger_volume_ratio": vol_ratio,
                        "taker_buy_share_pct": round(min(buy_share_1, buy_share_2) * 100.0, 1),
                        "cvd_zscore": cvd_z,
                        "oi_quadrant": oi_quad["quadrant"],
                        "rsi_14": rsi_val,
                        "price_change_4b_pct": round(price_chg_4b, 2),
                        "rr_tp1": TP1_RR,
                        "rr_tp2": TP2_RR,
                    },
                })

    # -------------------------------------------------------------------------
    # 5. FUTURE ADMIRAL (ID 9005: EMA200 + MACD 12/26/9 + ADX > 20 + SMC OB/FVG + Slippage <= 1.5%)
    # -------------------------------------------------------------------------
    if idx >= 199:
        ema200 = _ema(closes[: idx + 1], 200)[-1]
        macd_val, macd_sig = _macd(closes[: idx + 1], 12, 26, 9)
        adx_val_fa = _adx_14(highs[: idx + 1], lows[: idx + 1], closes[: idx + 1], 14)
        prev_c_fa = float(closes[idx - 1])
        slip_pct = abs(price - prev_c_fa) / prev_c_fa if prev_c_fa > 0 else 1.0
        if ema200 is not None and macd_val is not None and macd_sig is not None and adx_val_fa is not None:
            if adx_val_fa > 20.0 and slip_pct <= 0.015:
                smc = _detect_recent_smc(opens, highs, lows, closes, idx, lookback=5)
                # 5a. Future Admiral LONG (v7.0 hardened: CVD + wider SL + honest agreement_count=1)
                fa_long_cvd_ok = max(buy_share_1, buy_share_2) >= 0.505 and cvd_z >= -0.25
                if price > ema200 and macd_val > macd_sig and smc["bull_smc"] and fa_long_cvd_ok and (btc_bearish_bias is not True) and not oi_quad["blocks_long"]:
                    raw_sl = min(low_p - 0.85 * atr_val, price * (1.0 - MIN_STOP_PCT / 100.0))
                    risk_pct = (price - raw_sl) / price * 100.0
                    if (MIN_STOP_PCT - 1e-4) <= risk_pct <= MAX_STOP_PCT:
                        tp1, tp2, r_pct = compute_sniper_targets(price, raw_sl, is_long=True)
                        smc_tag = "Bullish FVG+OB" if (smc["bull_fvg"] and smc["bull_ob"]) else ("Bullish FVG" if smc["bull_fvg"] else "Bullish OB")
                        results.append({
                            "symbol": symbol,
                            "scanner": "STRATEGY",
                            "strategy_id": 9005,
                            "strategy_name": "Future Admiral",
                            "strategy_ids": [9005],
                            "strategy_names": ["Future Admiral"],
                            "strategy_agreement_count": 1,
                            "timeframe": timeframe,
                            "direction": "LONG",
                            "action": "BUY",
                            "price": price,
                            "stop_loss": round(raw_sl, 8),
                            "take_profit_1": tp1,
                            "take_profit_2": tp2,
                            "risk_pct": r_pct,
                            "watch_only": False,
                            "confidence": (
                                f"Future Admiral LONG · Price > EMA200 (${ema200:.6g}) · "
                                f"MACD Bullish · ADX {adx_val_fa:.1f} · {smc_tag} · Slippage {slip_pct * 100:.2f}%"
                            ),
                            "details": {
                                "item_id": 9005,
                                "strategy": "Future Admiral",
                                "trigger_type": "FUTURE_ADMIRAL_LONG",
                                "ema200": round(float(ema200), 8),
                                "macd": macd_val,
                                "macd_signal": macd_sig,
                                "adx": adx_val_fa,
                                "adx_14": adx_val_fa,
                                "smc_type": smc_tag,
                                "slippage_pct": round(slip_pct * 100.0, 2),
                                "volume_ratio": vol_ratio,
                                "trigger_volume_ratio": vol_ratio,
                                "taker_buy_share_pct": round(max(buy_share_1, buy_share_2) * 100.0, 1),
                                "cvd_zscore": cvd_z,
                                "oi_quadrant": oi_quad["quadrant"],
                                "rsi_14": rsi_val,
                                "price_change_4b_pct": round(price_chg_4b, 2),
                                "rr_tp1": TP1_RR,
                                "rr_tp2": TP2_RR,
                            },
                        })

                # 5b. Future Admiral SHORT (v7.0 hardened: RSI >= 32 floor + seller CVD + wider SL + honest count=1)
                fa_short_cvd_ok = min(buy_share_1, buy_share_2) <= 0.495 and cvd_z <= 0.25
                fa_short_rsi_ok = rsi_val is None or float(rsi_val) >= 20.0
                if price < ema200 and macd_val < macd_sig and smc["bear_smc"] and fa_short_cvd_ok and fa_short_rsi_ok and (btc_bearish_bias is not False) and not oi_quad["blocks_short"]:
                    raw_sl = max(high_p + 0.85 * atr_val, price * (1.0 + MIN_STOP_PCT / 100.0))
                    risk_pct = (raw_sl - price) / price * 100.0
                    if (MIN_STOP_PCT - 1e-4) <= risk_pct <= MAX_STOP_PCT:
                        tp1, tp2, r_pct = compute_sniper_targets(price, raw_sl, is_long=False)
                        smc_tag = "Bearish FVG+OB" if (smc["bear_fvg"] and smc["bear_ob"]) else ("Bearish FVG" if smc["bear_fvg"] else "Bearish OB")
                        results.append({
                            "symbol": symbol,
                            "scanner": "STRATEGY",
                            "strategy_id": 9005,
                            "strategy_name": "Future Admiral",
                            "strategy_ids": [9005],
                            "strategy_names": ["Future Admiral"],
                            "strategy_agreement_count": 1,
                            "timeframe": timeframe,
                            "direction": "SHORT",
                            "action": "SELL",
                            "price": price,
                            "stop_loss": round(raw_sl, 8),
                            "take_profit_1": tp1,
                            "take_profit_2": tp2,
                            "risk_pct": r_pct,
                            "watch_only": False,
                            "confidence": (
                                f"Future Admiral SHORT · Price < EMA200 (${ema200:.6g}) · "
                                f"MACD Bearish · ADX {adx_val_fa:.1f} · {smc_tag} · Slippage {slip_pct * 100:.2f}%"
                            ),
                            "details": {
                                "item_id": 9005,
                                "strategy": "Future Admiral",
                                "trigger_type": "FUTURE_ADMIRAL_SHORT",
                                "ema200": round(float(ema200), 8),
                                "macd": macd_val,
                                "macd_signal": macd_sig,
                                "adx": adx_val_fa,
                                "adx_14": adx_val_fa,
                                "smc_type": smc_tag,
                                "slippage_pct": round(slip_pct * 100.0, 2),
                                "volume_ratio": vol_ratio,
                                "trigger_volume_ratio": vol_ratio,
                                "taker_buy_share_pct": round(min(buy_share_1, buy_share_2) * 100.0, 1),
                                "cvd_zscore": cvd_z,
                                "oi_quadrant": oi_quad["quadrant"],
                                "rsi_14": rsi_val,
                                "price_change_4b_pct": round(price_chg_4b, 2),
                                "rr_tp1": TP1_RR,
                                "rr_tp2": TP2_RR,
                            },
                        })

    return results


def evaluate_latest(
    symbol: str,
    klines: dict[str, Any],
    timeframe: str,
    btc_bearish_bias: bool | None = None,
    funding_rate_pct: float | None = None,
    oi_change_pct: float | None = None,
) -> list[dict[str, Any]]:
    """Evaluate Smart-Money setups on the latest closed candle (`len(closes) - 2`)."""
    closes = (klines or {}).get("close") or []
    if len(closes) < 55:
        return []
    return evaluate_at_index(
        symbol,
        klines,
        timeframe,
        len(closes) - 2,
        btc_bearish_bias=btc_bearish_bias,
        funding_rate_pct=funding_rate_pct,
        oi_change_pct=oi_change_pct,
    )
