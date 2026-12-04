"""Unit tests for DeepPocket Terminal v8.0:
  - News Monitor accuracy (fixes false Bullish on $716M ETF outflows/exodus/losses/hemorrhage)
  - Spam/politics/clickbait rejection + story similarity deduplication
  - Breaking News Catalyst Engine (boosts aligned crash SHORTs, blocks counter-news LONGs)
  - Dec 3 SL guards (RS+L2 bid wall trap, Exhausted parabolic dump ADX>=42 & RSI<=24)
  - 100% Crisp White / Light Google Sheets theme verification
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import backtester  # noqa: E402
import google_sheets  # noqa: E402
import news_monitor  # noqa: E402
import screener  # noqa: E402
import smart_money  # noqa: E402


class V80NewsAndWhiteSheetTests(unittest.TestCase):
    def test_bearish_etf_crash_headlines_never_labeled_bullish(self):
        bearish_titles = [
            "Bitcoin ETFs Lose $716M as IBIT, FBTC ETFs Lead Fresh Investor Exodus",
            "Bitcoin ETF investors are sitting on $28 billion in losses as the exodus spreads beyond BlackRock",
            "Blackrock, Fidelity Lead $716M Bitcoin ETF Exit in Worst Day Since May",
            "Bitcoin ETF: BlackRock and Fidelity cause a hemorrhage of 716 million dollars",
            "Bitcoin Breaks $50,000 for First Time Since August 2024 as ETF Outflows Snowball",
        ]
        for title in bearish_titles:
            impact = news_monitor.determine_impact("ETF / Institutional Flow", title.lower())
            self.assertEqual(impact, "Bearish", f"Expected Bearish for: {title}")
            sev = news_monitor.determine_severity("ETF / Institutional Flow", title, impact)
            self.assertEqual(sev, "HIGH", f"Expected HIGH severity for: {title}")

    def test_noise_and_duplicate_stories_are_filtered_out(self):
        self.assertTrue(news_monitor.is_noise_headline("Bernie Sanders Calls AI a 'National Emergency', Demands Ban on Superintelligence"))
        self.assertTrue(news_monitor.is_noise_headline("CFTC moves to cement sports betting oversight with public interest rule"))
        self.assertTrue(news_monitor.is_noise_headline("Could Satoshi's Bitcoin Become the Market's Biggest Supply Shock?"))
        self.assertFalse(news_monitor.is_noise_headline("Bitcoin ETF Outflows Hit $716M as BTC Falls Below $50K"))

        now = 1_796_400_000.0
        existing = [{"title": "Bitcoin ETF Outflows Hit $716M as IBIT Leads Fresh Exodus", "timestamp": now - 600}]
        self.assertTrue(news_monitor.is_similar_recent_story("Bitcoin ETF Outflows Hit $716M as IBIT Leads Fresh Exodus - Yahoo Finance", existing, now_ts=now))
        self.assertFalse(news_monitor.is_similar_recent_story("Binance Lists New SOL Staking Product", existing, now_ts=now))

    def test_breaking_bearish_news_boosts_shorts_and_blocks_counter_longs(self):
        now = datetime(2026, 12, 4, 18, 15, tzinfo=timezone.utc)
        news_items = [
            {
                "coin": "BTC", "category": "ETF / Institutional Flow", "impact": "Bearish", "severity": "HIGH",
                "title": "Bitcoin ETF Outflows Hit $716M as BTC Breaks Below $50,000",
                "published_ts": now.timestamp() - 900,
            },
            {
                "coin": "BTC", "category": "Macro / Fed / CPI", "impact": "Bearish", "severity": "HIGH",
                "title": "US economy loses 6,000 jobs ahead of Fed rate hike decision",
                "published_ts": now.timestamp() - 600,
            },
        ]
        short_cat = smart_money.evaluate_news_catalyst(news_items, "SHORT", symbol="BNBUSDT", now_utc=now)
        self.assertEqual(short_cat["bias"], "BEARISH")
        self.assertEqual(short_cat["alignment"], "TAILWIND")
        self.assertFalse(short_cat["blocks_signal"])
        self.assertEqual(short_cat["score_bonus"], 8.0)

        long_cat = smart_money.evaluate_news_catalyst(news_items, "LONG", symbol="BNBUSDT", now_utc=now)
        self.assertTrue(long_cat["blocks_signal"])
        self.assertEqual(long_cat["alignment"], "COUNTER-NEWS")

        bear_reg = {"score": -55.0, "label": "STRONG BEARISH"}
        sig_short = {
            "symbol": "BNBUSDT", "direction": "SHORT", "action": "SELL",
            "details": {
                "session_name": "US_SESSION", "trend_alignment": "ALIGNED",
                "taker_buy_share_pct": 44.0, "volume_ratio": 1.6, "adx": 26.0, "rsi_14": 34.0,
                "quality_score": 82.0,
            },
        }
        old_reg = screener.CURRENT_REGIME
        try:
            screener.CURRENT_REGIME = bear_reg
            ok, why = screener.passes_institutional_v3_gates(sig_short, recent_news_items=news_items, now_utc=now)
            self.assertTrue(ok, f"Expected SHORT to ride Bearish crash news, got blocked: {why}")
            self.assertEqual(sig_short["details"]["news_catalyst_alignment"], "TAILWIND")
            self.assertEqual(sig_short["details"]["quality_score"], 90.0)
        finally:
            screener.CURRENT_REGIME = old_reg

    def test_dec3_sl_traps_blocked_and_faster_tp1_policy(self):
        self.assertEqual(smart_money.SNIPER_TP1_MIN_PCT, 0.80)
        self.assertEqual(smart_money.SNIPER_TP1_MAX_PCT, 1.00)
        self.assertEqual(backtester.MIN_PROFIT_FACTOR, 1.15)

        bear_reg = {"score": -56.0, "label": "STRONG BEARISH"}
        sig_xrp = {
            "symbol": "XRPUSDT", "direction": "SHORT", "action": "SELL",
            "details": {
                "session_name": "US_SESSION", "trend_alignment": "ALIGNED",
                "taker_buy_share_pct": 35.5, "volume_ratio": 1.96, "adx": 47.02, "rsi_14": 22.99,
            },
        }
        sig_hbar = {
            "symbol": "HBARUSDT", "direction": "SHORT", "action": "SELL", "price": 0.0488, "take_profit_1": 0.0482,
            "details": {
                "session_name": "LONDON_SESSION", "trend_alignment": "ALIGNED",
                "taker_buy_share_pct": 45.6, "volume_ratio": 2.27, "adx": 23.5, "rsi_14": 29.5,
                "rs_vs_btc_pct": 1.96,
            },
        }
        ob_heavy_bids = {
            "bids": [["0.0487", "10000"], ["0.0486", "10000"], ["0.0485", "10000"], ["0.0484", "10000"]],
            "asks": [["0.0489", "8000"], ["0.0490", "8000"], ["0.0491", "8000"], ["0.0492", "8000"]],
        }
        old_reg = screener.CURRENT_REGIME
        try:
            screener.CURRENT_REGIME = bear_reg
            ok1, r1 = screener.passes_institutional_v3_gates(sig_xrp)
            self.assertFalse(ok1)
            self.assertIn("exhausted parabolic dump", r1)

            ok2, r2 = screener.passes_institutional_v3_gates(sig_hbar, orderbook=ob_heavy_bids)
            self.assertFalse(ok2)
            self.assertIn("strong relative-strength altcoin", r2)
        finally:
            screener.CURRENT_REGIME = old_reg

    def test_google_sheets_uses_clean_white_light_theme(self):
        gs_src = (ROOT / "src" / "google_sheets.py").read_text(encoding="utf-8")
        self.assertNotIn('"red": 11 / 255, "green": 14 / 255, "blue": 17 / 255', gs_src)
        self.assertIn('"backgroundColor": {"red": 1, "green": 1, "blue": 1}', gs_src)


if __name__ == "__main__":
    unittest.main()
