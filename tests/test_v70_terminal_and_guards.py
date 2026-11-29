"""Unit tests for DeepPocket Terminal v7.0 institutional guards & terminal builder."""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import google_sheets  # noqa: E402
import market_regime  # noqa: E402
import risk_manager  # noqa: E402
import screener  # noqa: E402
import smart_money  # noqa: E402
import strategy_policy  # noqa: E402
import terminal_builder  # noqa: E402
import trade_tracker  # noqa: E402


class V70ProtectionAndTerminalTests(unittest.TestCase):
    def test_intraday_bounce_veto_blocks_shorts_when_btc_1h_bounces(self):
        # Construct 35 hourly bars: downtrend then sharp 4-bar green bounce above EMA20
        closes = [62000.0 - i * 80.0 for i in range(28)]
        last = closes[-1]
        closes.extend([last + 250, last + 550, last + 900, last + 1350, last + 1400])
        intra = market_regime.score_btc_intraday({"close": closes})
        self.assertIsNotNone(intra)
        self.assertTrue(intra["veto_short"])
        self.assertFalse(intra["veto_long"])

        # Legacy cached note fallback ("1h ↑ RSI 66") also vetoes SHORTs immediately
        legacy_regime = {
            "score": -27.3,
            "label": "BEARISH",
            "components": {"btc_momentum": {"score": -31.4, "note": "1h ↑ RSI 66 · 4h ↓ RSI 55 · 1d ↓ RSI 31"}},
        }
        blocked, reason = market_regime.intraday_blocks_signal(legacy_regime, is_long=False)
        self.assertTrue(blocked)
        self.assertIn("Intraday Bounce Veto", reason)

        # Gate integration blocks SHORT in screener even when composite regime is BEARISH
        sig = {
            "symbol": "ENAUSDT", "direction": "SHORT", "action": "SELL",
            "details": {
                "session_name": "LONDON_NY_OVERLAP", "trend_alignment": "ALIGNED",
                "taker_buy_share_pct": 44.0, "volume_ratio": 2.0, "adx": 28.0, "rsi_14": 42.0,
            },
        }
        old_reg = screener.CURRENT_REGIME
        try:
            screener.CURRENT_REGIME = legacy_regime
            ok, why = screener.passes_institutional_v3_gates(sig)
            self.assertFalse(ok)
            self.assertIn("Intraday Bounce Veto", why)
        finally:
            screener.CURRENT_REGIME = old_reg

    def test_extreme_fear_contrarian_dampening(self):
        # Extreme Fear (11) should no longer emit -46.8 bearish drag
        score_11 = market_regime.score_fear_greed(11)
        self.assertGreater(score_11, -25.0)
        self.assertLess(score_11, 0.0)

    def test_directional_breaker_pauses_after_two_same_side_sls(self):
        now = datetime(2026, 11, 29, 14, 0, tzinfo=timezone.utc)
        rows = [
            {"status": "CLOSED", "outcome": "SL_HIT", "action": "SELL", "event_time_utc": (now - timedelta(hours=2)).isoformat(), "r_multiple": "-1.0", "scanner": "STRATEGY"},
            {"status": "CLOSED", "outcome": "SL_HIT", "action": "SELL", "event_time_utc": (now - timedelta(minutes=30)).isoformat(), "r_multiple": "-1.0", "scanner": "STRATEGY"},
        ]
        short_pause = risk_manager.directional_breaker_reason("SHORT", rows=rows, now=now)
        long_pause = risk_manager.directional_breaker_reason("LONG", rows=rows, now=now)
        self.assertIsNotNone(short_pause)
        self.assertIn("2 consecutive SHORT stop-outs", short_pause)
        self.assertIsNone(long_pause)

    def test_oversold_rsi_and_positive_cvd_zscore_block_shorts(self):
        bear_reg = {"score": -32.0, "label": "BEARISH"}
        sig_oversold = {
            "symbol": "ADAUSDT", "direction": "SHORT", "action": "SELL",
            "details": {
                "session_name": "LONDON_NY_OVERLAP", "trend_alignment": "ALIGNED",
                "taker_buy_share_pct": 44.0, "volume_ratio": 1.8, "adx": 30.0, "rsi_14": 18.5,
            },
        }
        sig_pos_cvd = {
            "symbol": "TRXUSDT", "direction": "SHORT", "action": "SELL",
            "details": {
                "session_name": "US_SESSION", "trend_alignment": "ALIGNED",
                "taker_buy_share_pct": 47.0, "cvd_zscore": 1.62, "volume_ratio": 1.5, "adx_14": 54.0, "rsi_14": 40.0,
            },
        }
        old_reg = screener.CURRENT_REGIME
        try:
            screener.CURRENT_REGIME = bear_reg
            ok1, r1 = screener.passes_institutional_v3_gates(sig_oversold)
            self.assertFalse(ok1)
            self.assertIn("oversold bottom-chase", r1)

            ok2, r2 = screener.passes_institutional_v3_gates(sig_pos_cvd)
            self.assertFalse(ok2)
            self.assertIn("positive buyer CVD", r2)
        finally:
            screener.CURRENT_REGIME = old_reg

    def test_future_admiral_has_honest_family_count_and_wider_stop_floor(self):
        self.assertEqual(strategy_policy.independent_family_count(["Future Admiral"]), 1)
        self.assertGreaterEqual(smart_money.MIN_STOP_PCT, 1.40)

    def test_tp1_hit_position_never_mislabeled_sl_hit_after_recovery(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            open_f = os.path.join(tmp, "o.json")
            log_f = os.path.join(tmp, "l.csv")
            pend_f = os.path.join(tmp, "p.json")
            old_o, old_l, old_p = trade_tracker.OPEN_FILE, trade_tracker.JOURNAL_FILE, trade_tracker.PENDING_SHEET_FILE
            trade_tracker.OPEN_FILE, trade_tracker.JOURNAL_FILE, trade_tracker.PENDING_SHEET_FILE = open_f, log_f, pend_f
            try:
                # Simulate a recovered TP1_HIT trade missing break_even_activated
                trade_tracker.save_open([{
                    "event_id": "rec-tp1", "symbol": "TRXUSDT", "scanner": "STRATEGY",
                    "direction": "SHORT", "action": "SELL", "price": 100.0,
                    "stop_loss": 99.0, "take_profit_1": 99.0, "take_profit_2": 97.5,
                    "tp1_hit": True, "partial_tp1_pct": 0.5, "created_ts": 0, "quantity": 1.0,
                }])
                candles = {
                    "open_time": [60_000, 120_000],
                    "open": [98.5, 99.2], "high": [99.5, 99.6], "low": [98.4, 98.8], "close": [99.1, 99.2],
                }
                rows = trade_tracker.settle_open(lambda *a, **k: candles)
                closed = [r for r in rows if r.get("outcome")]
                self.assertEqual(closed[0]["outcome"], "BE_HIT")
            finally:
                trade_tracker.OPEN_FILE, trade_tracker.JOURNAL_FILE, trade_tracker.PENDING_SHEET_FILE = old_o, old_l, old_p

    def test_google_sheets_percent_parsing_and_market_radar_rows(self):
        self.assertAlmostEqual(google_sheets._number("2.45%"), 0.0245, places=6)
        self.assertAlmostEqual(google_sheets._number("$1,234.50"), 1234.5, places=4)
        radar = google_sheets.build_market_radar_rows()
        self.assertGreaterEqual(len(radar), 6)
        self.assertIn("Market Regime & Risk Radar", radar[0][0])

    def test_terminal_builder_generates_valid_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "index.html"
            built = terminal_builder.build_terminal(out)
            self.assertTrue(built.exists())
            txt = built.read_text(encoding="utf-8")
            self.assertIn("DeepPocket Terminal", txt)
            self.assertNotIn("__DATA_JSON__", txt)
            self.assertIn("LIVE EQUITY CURVE", txt)


    def test_v71_anti_paralysis_allows_normal_downtrend_momentum_winners(self):
        bear_reg = {"score": -38.0, "label": "BEARISH", "components": {"btc_momentum": {"score": -35.0, "note": "1h ↓ RSI 46 · 4h ↓ RSI 40"}}}
        sig_dot = {
            "symbol": "DOTUSDT", "direction": "SHORT", "action": "SELL",
            "details": {
                "session_name": "LONDON_NY_OVERLAP", "trend_alignment": "ALIGNED",
                "taker_buy_share_pct": 48.0, "cvd_zscore": 0.37, "volume_ratio": 1.3,
                "adx": 26.0, "rsi_14": 27.5,
            },
        }
        old_reg = screener.CURRENT_REGIME
        try:
            screener.CURRENT_REGIME = bear_reg
            ok, why = screener.passes_institutional_v3_gates(sig_dot)
            self.assertTrue(ok, f"Anti-paralysis violation! Winning momentum setup was blocked: {why}")
        finally:
            screener.CURRENT_REGIME = old_reg

if __name__ == "__main__":
    unittest.main()
