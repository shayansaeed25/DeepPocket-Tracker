"""DeepPocket Terminal v8.0 — Binance-Grade Interactive Dark Web Terminal Builder.

Zero external dependencies (Python stdlib only). Reads the live persisted tracker state
(`deep_pocket_log.csv`, `open_trades.json`, `market_regime.json`, `backtest_rankings.json`,
`daily_board.json`, `recent_news.json`) and writes a self-contained interactive HTML5
exchange-grade terminal to `terminal/index.html`.
"""
from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import market_regime
import risk_manager

ROOT = Path(__file__).resolve().parent.parent
TERMINAL_OUT = ROOT / "terminal" / "index.html"
STARTING_EQUITY_USD = 150.0


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _f(val: Any, default: float = 0.0) -> float:
    try:
        return float(val) if val not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _load_closed_trades() -> list[dict[str, Any]]:
    log_path = ROOT / "deep_pocket_log.csv"
    if not log_path.exists():
        return []
    closed_by_id: dict[str, dict[str, Any]] = {}
    opened_by_id: dict[str, str] = {}
    try:
        with log_path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                eid = str(row.get("event_id") or "").strip()
                status = str(row.get("status") or "").upper()
                outcome = str(row.get("outcome") or "").upper()
                if status == "SIGNAL" and eid:
                    opened_by_id[eid] = str(row.get("event_time_utc") or "")
                if status == "CLOSED" and outcome in {"TP2_HIT", "BE_HIT", "SL_HIT"} and eid:
                    realized = _f(row.get("realized_pnl_usd"))
                    if outcome == "SL_HIT" and str(row.get("tp1_status") or "").upper() == "HIT" and realized > 0:
                        outcome = "BE_HIT"
                    details = {}
                    try:
                        details = json.loads(row.get("details") or "{}")
                    except ValueError:
                        pass
                    closed_by_id[eid] = {
                        "id": eid[:10],
                        "opened_utc": opened_by_id.get(eid, str(row.get("event_time_utc") or "")),
                        "closed_utc": str(row.get("event_time_utc") or ""),
                        "symbol": str(row.get("symbol") or ""),
                        "side": str(row.get("action") or ""),
                        "source": str(row.get("scanner") or ""),
                        "timeframe": str(row.get("timeframe") or ""),
                        "entry": _f(row.get("price")),
                        "sl": _f(row.get("stop_loss")),
                        "tp1": _f(row.get("take_profit_1")),
                        "tp2": _f(row.get("take_profit_2")),
                        "exit": _f(row.get("exit_price")),
                        "outcome": outcome,
                        "pnl": round(realized, 2),
                        "net_pnl": round(_f(row.get("net_pnl_usd"), realized - 0.30), 2),
                        "r_mult": round(_f(row.get("r_multiple")), 2),
                        "score": _f(row.get("quality_score"), _f(details.get("quality_score"))),
                        "tier": str(row.get("tier") or details.get("tier") or "A"),
                        "rsi": details.get("rsi_14"),
                        "regime": details.get("regime") or "",
                        "liq_bias": details.get("liq_magnet_bias") or "",
                    }
    except OSError:
        return []
    trades = list(closed_by_id.values())
    trades.sort(key=lambda t: t["closed_utc"])
    return trades


def collect_terminal_data() -> dict[str, Any]:
    closed = _load_closed_trades()
    open_trades = _read_json(ROOT / "open_trades.json", [])
    regime = _read_json(ROOT / "market_regime.json", {})
    bt_raw = _read_json(ROOT / "backtest_rankings.json", {})
    rankings = bt_raw.get("rankings") if isinstance(bt_raw, dict) else {}
    board = _read_json(ROOT / "daily_board.json", {})
    news = _read_json(ROOT / "recent_news.json", [])

    equity = STARTING_EQUITY_USD
    peak = STARTING_EQUITY_USD
    max_dd_pct = 0.0
    curve = [{"t": "Start", "eq": round(equity, 2), "pnl": 0.0}]
    gross_win = 0.0
    gross_loss = 0.0
    tp2_cnt = be_cnt = sl_cnt = 0
    daily_pnl: dict[str, float] = {}

    for t in closed:
        pnl = t["pnl"]
        equity += pnl
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
        if dd > max_dd_pct:
            max_dd_pct = dd
        if pnl > 0:
            gross_win += pnl
        elif pnl < 0:
            gross_loss += abs(pnl)
        if t["outcome"] == "TP2_HIT":
            tp2_cnt += 1
        elif t["outcome"] == "BE_HIT":
            be_cnt += 1
        elif t["outcome"] == "SL_HIT":
            sl_cnt += 1
        day = t["closed_utc"][:10] or "Unknown"
        daily_pnl[day] = round(daily_pnl.get(day, 0.0) + pnl, 2)
        curve.append({"t": t["closed_utc"][5:16].replace("T", " "), "eq": round(equity, 2), "pnl": pnl, "sym": t["symbol"], "out": t["outcome"]})

    total_closed = len(closed)
    wins_total = tp2_cnt + be_cnt
    win_rate = round((wins_total / total_closed * 100.0), 1) if total_closed else 0.0
    pf = round((gross_win / gross_loss), 2) if gross_loss > 0 else (9.99 if gross_win > 0 else 0.0)
    realized_total = round(equity - STARTING_EQUITY_USD, 2)
    roi_pct = round((realized_total / STARTING_EQUITY_USD * 100.0), 1) if STARTING_EQUITY_USD > 0 else 0.0

    short_vetoed, short_veto_reason = market_regime.intraday_blocks_signal(regime, is_long=False)
    long_vetoed, long_veto_reason = market_regime.intraday_blocks_signal(regime, is_long=True)

    global_breaker = risk_manager.breaker_reason()
    short_breaker = risk_manager.directional_breaker_reason("SHORT")
    long_breaker = risk_manager.directional_breaker_reason("LONG")

    return {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "kpis": {
            "starting_equity": STARTING_EQUITY_USD,
            "current_equity": round(equity, 2),
            "realized_pnl": realized_total,
            "roi_pct": roi_pct,
            "total_closed": total_closed,
            "open_count": len(open_trades) if isinstance(open_trades, list) else 0,
            "tp2_hits": tp2_cnt,
            "be_hits": be_cnt,
            "sl_hits": sl_cnt,
            "win_rate_pct": win_rate,
            "profit_factor": pf,
            "max_dd_pct": round(max_dd_pct, 2),
            "gross_win": round(gross_win, 2),
            "gross_loss": round(gross_loss, 2),
        },
        "breakers": {
            "global": global_breaker,
            "short": short_breaker,
            "long": long_breaker,
            "intraday_short_veto": short_veto_reason if short_vetoed else None,
            "intraday_long_veto": long_veto_reason if long_vetoed else None,
        },
        "regime": regime if isinstance(regime, dict) else {},
        "open_trades": open_trades if isinstance(open_trades, list) else [],
        "closed_trades": list(reversed(closed[-120:])),
        "equity_curve": curve,
        "daily_pnl": [{"day": k, "pnl": v} for k, v in sorted(daily_pnl.items())[-21:]],
        "rankings": sorted(
            list((rankings or {}).values()),
            key=lambda x: (bool(x.get("approved")), float(x.get("profit_factor") or 0), float(x.get("net_pnl_usd") or 0)),
            reverse=True,
        ),
        "board": board if isinstance(board, dict) else {},
        "news": list(reversed((news if isinstance(news, list) else [])[-12:])),
    }


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>DeepPocket Terminal v8.0 · Institutional Crypto Command Center</title>
<style>
  :root {
    --bg: #F8FAFC;
    --surface: #FFFFFF;
    --surface2: #F1F5F9;
    --border: #E2E8F0;
    --gold: #1E3A5F;
    --green: #15803D;
    --green-bg: #DCFCE7;
    --red: #B91C1C;
    --red-bg: #FEE2E2;
    --cyan: #0369A1;
    --cyan-bg: #E0F2FE;
    --amber-bg: #FEF3C7;
    --text: #0F172A;
    --muted: #475569;
    --font: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
    --mono: "JetBrains Mono", "Fira Code", ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  body.dark {
    --bg: #0B0E11;
    --surface: #181A20;
    --surface2: #1E2329;
    --border: #2B3139;
    --gold: #F0B90B;
    --green: #0ECB81;
    --green-bg: rgba(14, 203, 129, 0.14);
    --red: #F6465D;
    --red-bg: rgba(246, 70, 93, 0.14);
    --cyan: #38BDF8;
    --cyan-bg: rgba(56, 189, 248, 0.14);
    --amber-bg: rgba(240, 185, 11, 0.14);
    --text: #EAECEF;
    --muted: #848E9C;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: var(--bg); color: var(--text); font-family: var(--font); font-size: 13px; line-height: 1.45; }
  .topbar {
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px;
    background: var(--surface); border-bottom: 1px solid var(--border);
    padding: 12px 20px; position: sticky; top: 0; z-index: 20;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .logo {
    width: 32px; height: 32px; border-radius: 8px;
    background: linear-gradient(135deg, #F0B90B 0%, #D99B00 100%);
    color: #0B0E11; font-weight: 900; font-size: 15px; display: grid; place-items: center;
  }
  .brand h1 { font-size: 16px; font-weight: 700; }
  .brand span { font-size: 11px; color: var(--gold); background: var(--amber-bg); padding: 2px 7px; border-radius: 4px; font-weight: 600; }
  .top-badges { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .pill {
    display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px; border-radius: 6px;
    font-size: 12px; font-weight: 600; border: 1px solid var(--border); background: var(--surface2);
  }
  .pill.green { color: var(--green); background: var(--green-bg); border-color: rgba(14,203,129,.35); }
  .pill.red { color: var(--red); background: var(--red-bg); border-color: rgba(246,70,93,.35); }
  .pill.gold { color: var(--gold); background: var(--amber-bg); border-color: rgba(240,185,11,.35); }
  .pill.cyan { color: var(--cyan); background: var(--cyan-bg); border-color: rgba(56,189,248,.35); }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
  .container { max-width: 1480px; margin: 0 auto; padding: 16px 20px 40px; }
  .alert-banner {
    display: none; padding: 11px 16px; border-radius: 8px; margin-bottom: 14px;
    background: var(--red-bg); border: 1px solid rgba(246,70,93,.45); color: var(--red);
    font-weight: 600; align-items: center; gap: 10px;
  }
  .alert-banner.show { display: flex; }
  .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .kpi { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
  .kpi-label { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px; }
  .kpi-val { font-family: var(--mono); font-size: 22px; font-weight: 700; margin: 4px 0 2px; }
  .kpi-sub { font-size: 11px; color: var(--muted); font-family: var(--mono); }
  .pos { color: var(--green); }
  .neg { color: var(--red); }
  .gold-txt { color: var(--gold); }
  .grid-2 { display: grid; grid-template-columns: 1.55fr 1fr; gap: 14px; margin-bottom: 16px; }
  .grid-equal { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-bottom: 16px; }
  @media (max-width: 1024px) { .grid-2, .grid-equal { grid-template-columns: 1fr; } }
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
  .card-head {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    padding: 12px 16px; background: var(--surface2); border-bottom: 1px solid var(--border);
  }
  .card-title { font-size: 13px; font-weight: 700; color: var(--gold); letter-spacing: 0.3px; }
  .card-body { padding: 14px 16px; }
  .factor-row { display: grid; grid-template-columns: 140px 1fr 56px; align-items: center; gap: 10px; margin-bottom: 10px; }
  .factor-name { font-weight: 600; font-size: 12px; }
  .factor-note { font-size: 11px; color: var(--muted); margin-top: 2px; }
  .bar-track { height: 8px; background: var(--surface2); border-radius: 99px; position: relative; overflow: hidden; border: 1px solid var(--border); }
  .bar-mid { position: absolute; left: 50%; top: 0; bottom: 0; width: 1px; background: #474D57; }
  .bar-fill { position: absolute; top: 0; bottom: 0; border-radius: 99px; }
  .factor-score { font-family: var(--mono); text-align: right; font-weight: 700; font-size: 12px; }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th { text-align: left; padding: 9px 10px; color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; border-bottom: 1px solid var(--border); white-space: nowrap; }
  td { padding: 9px 10px; border-bottom: 1px solid rgba(43,49,57,0.65); vertical-align: middle; }
  tr:hover td { background: rgba(255,255,255,0.025); }
  .mono { font-family: var(--mono); white-space: nowrap; }
  .badge { display: inline-block; padding: 2px 7px; border-radius: 4px; font-size: 11px; font-weight: 700; font-family: var(--mono); white-space: nowrap; }
  .b-green { background: var(--green-bg); color: var(--green); }
  .b-red { background: var(--red-bg); color: var(--red); }
  .b-gold { background: var(--amber-bg); color: var(--gold); }
  .b-cyan { background: var(--cyan-bg); color: var(--cyan); }
  .controls { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .ctrl-input, .ctrl-btn { background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 5px 10px; font-size: 12px; outline: none; }
  .ctrl-btn { cursor: pointer; font-weight: 600; }
  .ctrl-btn.active, .ctrl-btn:hover { border-color: var(--gold); color: var(--gold); }
  .chart-box { width: 100%; height: 235px; }
  .daily-bars { display: flex; align-items: flex-end; gap: 6px; height: 150px; padding-top: 12px; }
  .dbar-col { flex: 1; display: flex; flex-direction: column; align-items: center; height: 100%; justify-content: flex-end; }
  .dbar-val { font-family: var(--mono); font-size: 10px; margin-bottom: 3px; }
  .dbar { width: 100%; max-width: 34px; border-radius: 4px 4px 0 0; min-height: 4px; }
  .dbar-lbl { font-family: var(--mono); font-size: 10px; color: var(--muted); margin-top: 4px; }
  .news-item { padding: 8px 0; border-bottom: 1px solid rgba(43,49,57,0.6); display: flex; gap: 8px; align-items: flex-start; }
  .news-item:last-child { border-bottom: none; }
  .news-title { color: var(--text); text-decoration: none; font-size: 12px; }
  .news-title:hover { color: var(--gold); }
  .footer { text-align: center; color: var(--muted); font-size: 11px; margin-top: 24px; }
</style>
</head>
<body>
<div class="topbar">
  <div class="brand">
    <div class="logo">DP</div>
    <div><h1>DeepPocket Terminal <span>v8.0 PRO</span></h1></div>
  </div>
  <div class="top-badges"><span id="topBadges" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;"></span><button class="ctrl-btn" onclick="document.body.classList.toggle('dark')">🌗 Light / Dark</button></div>
</div>
<div class="container">
  <div id="alertBanner" class="alert-banner"></div>
  <div class="kpi-grid" id="kpiGrid"></div>
  <div class="grid-2">
    <div class="card">
      <div class="card-head">
        <div class="card-title">📈 LIVE EQUITY CURVE ($100 PAPER NOTIONAL)</div>
        <div class="mono" style="color:var(--muted);font-size:11px;" id="curveMeta"></div>
      </div>
      <div class="card-body"><svg id="equitySvg" class="chart-box" viewBox="0 0 760 235" preserveAspectRatio="none"></svg></div>
    </div>
    <div class="card">
      <div class="card-head">
        <div class="card-title">🌍 MARKET REGIME &amp; INTRADAY REVERSAL RADAR</div>
        <span id="regimePill" class="pill">--</span>
      </div>
      <div class="card-body" id="regimeBody"></div>
    </div>
  </div>
  <div class="grid-equal">
    <div class="card">
      <div class="card-head">
        <div class="card-title">⚡ ACTIVE OPEN POSITIONS</div>
        <span id="openCountBadge" class="badge b-cyan">0 OPEN</span>
      </div>
      <div class="card-body table-wrap" id="openPositionsWrap"></div>
    </div>
    <div class="card">
      <div class="card-head">
        <div class="card-title">📊 DAILY REALIZED P&amp;L (USD)</div>
        <span class="mono" style="font-size:11px;color:var(--muted);">Last 21 Active Days</span>
      </div>
      <div class="card-body"><div id="dailyBars" class="daily-bars"></div></div>
    </div>
  </div>
  <div class="grid-equal">
    <div class="card">
      <div class="card-head">
        <div class="card-title">🏆 AUTO-SELECTOR STRATEGY LEADERBOARD (15 STRATEGIES)</div>
        <span class="mono" style="font-size:11px;color:var(--muted);">PF ≥ 1.15 · WR ≥ 52% · News Catalyst ON</span>
      </div>
      <div class="card-body table-wrap" id="strategyTableWrap"></div>
    </div>
    <div class="card">
      <div class="card-head">
        <div class="card-title">📰 LIVE MACRO &amp; CRYPTO NEWS WIRE</div>
        <span class="mono" style="font-size:11px;color:var(--muted);">Directional News Catalyst Engine v8.0</span>
      </div>
      <div class="card-body" id="newsWrap"></div>
    </div>
  </div>
  <div class="card">
    <div class="card-head">
      <div class="card-title">🧾 CLOSED TRADE LEDGER (SELF-HEALED TELEMETRY)</div>
      <div class="controls">
        <input id="searchCoin" class="ctrl-input" placeholder="Search coin or strategy..." />
        <button class="ctrl-btn active" data-filter="ALL">All</button>
        <button class="ctrl-btn" data-filter="TP2_HIT">TP2 Wins</button>
        <button class="ctrl-btn" data-filter="BE_HIT">TP1+BE</button>
        <button class="ctrl-btn" data-filter="SL_HIT">SL Hits</button>
      </div>
    </div>
    <div class="card-body table-wrap" id="ledgerWrap"></div>
  </div>
  <div class="footer" id="footerTxt"></div>
</div>
<script>
const DATA = __DATA_JSON__;
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmtUsd = v => (v >= 0 ? `+$${v.toFixed(2)}` : `-$${Math.abs(v).toFixed(2)}`);

function renderTop() {
  const b = DATA.breakers || {};
  const r = DATA.regime || {};
  const badges = [];
  const regLabel = r.label || "UNKNOWN";
  const regCls = regLabel.includes("BULL") ? "green" : (regLabel.includes("BEAR") ? "red" : "gold");
  badges.push(`<span class="pill ${regCls}"><span class="dot"></span>Regime: ${esc(regLabel)} (${r.score ?? 'n/a'})</span>`);
  if (b.intraday_short_veto) badges.push(`<span class="pill gold">⚡ SHORT VETO: 1H BOUNCE</span>`);
  else if (b.intraday_long_veto) badges.push(`<span class="pill gold">⚡ LONG VETO: 1H DUMP</span>`);
  else badges.push(`<span class="pill green">⚡ 1H Radar: Clear</span>`);
  const anyBreaker = b.global || b.short || b.long;
  badges.push(anyBreaker ? `<span class="pill red">🛡️ BREAKER ACTIVE</span>` : `<span class="pill green">🛡️ Risk Guards: GREEN</span>`);
  badges.push(`<span class="pill">🕒 ${esc(DATA.generated_utc)}</span>`);
  document.getElementById("topBadges").innerHTML = badges.join("");
  const alerts = [b.global, b.short, b.long, b.intraday_short_veto, b.intraday_long_veto].filter(Boolean);
  if (alerts.length) {
    const el = document.getElementById("alertBanner");
    el.classList.add("show");
    el.innerHTML = `<span>🛡️ ACTIVE PROTECTION SHIELD:</span> <span>${alerts.map(esc).join(" &nbsp;|&nbsp; ")}</span>`;
  }
}

function renderKPIs() {
  const k = DATA.kpis;
  const items = [
    { lbl: "Estimated Equity", val: `$${k.current_equity.toFixed(2)}`, sub: `Start $${k.starting_equity.toFixed(0)} · ROI ${k.roi_pct >= 0 ? '+' : ''}${k.roi_pct}%`, cls: k.realized_pnl >= 0 ? "pos" : "neg" },
    { lbl: "Realized P&L", val: fmtUsd(k.realized_pnl), sub: `Gross +$${k.gross_win.toFixed(2)} / -$${k.gross_loss.toFixed(2)}`, cls: k.realized_pnl >= 0 ? "pos" : "neg" },
    { lbl: "TP1+ Win Rate", val: `${k.win_rate_pct.toFixed(1)}%`, sub: `${k.tp2_hits} TP2 · ${k.be_hits} BE · ${k.sl_hits} SL`, cls: k.win_rate_pct >= 60 ? "pos" : "gold-txt" },
    { lbl: "Profit Factor", val: k.profit_factor.toFixed(2), sub: `${k.total_closed} Closed Paper Trades`, cls: k.profit_factor >= 1.5 ? "pos" : "gold-txt" },
    { lbl: "Max Drawdown", val: `${k.max_dd_pct.toFixed(2)}%`, sub: `SL 1.4–3.2% · TP1 0.8–1.0%`, cls: k.max_dd_pct <= 10 ? "gold-txt" : "neg" },
    { lbl: "Protection Engine", val: "v8.0 ON", sub: `2-SL Dir. Breaker · Anti-Paralysis`, cls: "pos" },
  ];
  document.getElementById("kpiGrid").innerHTML = items.map(it => `<div class="kpi"><div class="kpi-label">${it.lbl}</div><div class="kpi-val ${it.cls}">${it.val}</div><div class="kpi-sub">${it.sub}</div></div>`).join("");
}

function renderEquityChart() {
  const pts = DATA.equity_curve || [];
  const svg = document.getElementById("equitySvg");
  if (pts.length < 2) { svg.innerHTML = `<text x="20" y="120" fill="#848E9C">No closed trades yet.</text>`; return; }
  const W = 760, H = 235, padL = 52, padR = 16, padT = 18, padB = 26;
  const vals = pts.map(p => p.eq);
  const minV = Math.min(...vals) - 2, maxV = Math.max(...vals) + 2;
  const span = Math.max(maxV - minV, 1);
  const x = i => padL + (i / (pts.length - 1)) * (W - padL - padR);
  const y = v => padT + (1 - (v - minV) / span) * (H - padT - padB);
  const linePts = pts.map((p, i) => `${x(i).toFixed(1)},${y(p.eq).toFixed(1)}`).join(" ");
  const areaPts = `${padL},${H - padB} ${linePts} ${x(pts.length - 1).toFixed(1)},${H - padB}`;
  const isUp = vals[vals.length - 1] >= vals[0];
  const stroke = isUp ? "#0ECB81" : "#F6465D";
  const fill = isUp ? "rgba(14,203,129,0.16)" : "rgba(246,70,93,0.16)";
  const baseY = y(vals[0]);
  let grid = "";
  for (let g = 0; g <= 4; g++) {
    const gv = minV + (span * g / 4);
    const gy = y(gv);
    grid += `<line x1="${padL}" y1="${gy}" x2="${W - padR}" y2="${gy}" stroke="#2B3139" stroke-dasharray="3 3" />`;
    grid += `<text x="4" y="${gy + 4}" fill="#848E9C" font-size="10" font-family="monospace">$${gv.toFixed(0)}</text>`;
  }
  svg.innerHTML = `${grid}<line x1="${padL}" y1="${baseY}" x2="${W - padR}" y2="${baseY}" stroke="#F0B90B" stroke-opacity="0.4" stroke-dasharray="4 4" /><polygon points="${areaPts}" fill="${fill}" /><polyline points="${linePts}" fill="none" stroke="${stroke}" stroke-width="2.4" /><circle cx="${x(pts.length - 1)}" cy="${y(vals[vals.length - 1])}" r="4.5" fill="${stroke}" />`;
  document.getElementById("curveMeta").textContent = `Peak $${Math.max(...vals).toFixed(2)} · Latest $${vals[vals.length - 1].toFixed(2)}`;
}

function renderRegime() {
  const r = DATA.regime || {};
  const comps = r.components || {};
  const pill = document.getElementById("regimePill");
  const lbl = r.label || "UNKNOWN";
  pill.className = "pill " + (lbl.includes("BULL") ? "green" : lbl.includes("BEAR") ? "red" : "gold");
  pill.textContent = `${lbl} (${r.score ?? 'n/a'})`;
  const labels = {
    btc_momentum: "BTC Trend (30%)", news: "News Pulse (20%)", macro: "Macro S&P/DXY (10%)",
    us10y: "US 10Y Yield (10%)", sentiment: "Fear & Greed (10%)", global: "Global Mcap (10%)", derivatives: "Funding/CVD (10%)",
  };
  let html = "";
  for (const [k, name] of Object.entries(labels)) {
    const c = comps[k] || {};
    const s = c.score;
    const width = s == null ? 0 : Math.min(50, Math.abs(s) / 2);
    const left = s == null ? 50 : (s >= 0 ? 50 : 50 - width);
    const col = s == null ? "#848E9C" : (s >= 10 ? "#0ECB81" : (s <= -10 ? "#F6465D" : "#F0B90B"));
    html += `<div class="factor-row"><div><div class="factor-name">${name}</div><div class="factor-note">${esc(c.note || "n/a")}</div></div><div class="bar-track"><div class="bar-mid"></div><div class="bar-fill" style="left:${left}%;width:${width}%;background:${col};"></div></div><div class="factor-score" style="color:${col};">${s == null ? 'n/a' : (s > 0 ? '+' + s : s)}</div></div>`;
  }
  document.getElementById("regimeBody").innerHTML = html;
}

function renderOpenPositions() {
  const list = DATA.open_trades || [];
  document.getElementById("openCountBadge").textContent = `${list.length} OPEN`;
  const wrap = document.getElementById("openPositionsWrap");
  if (!list.length) { wrap.innerHTML = `<div style="color:var(--muted);padding:12px 0;">No open positions currently tracked.</div>`; return; }
  wrap.innerHTML = `<table><thead><tr><th>Coin</th><th>Side</th><th>Strategy</th><th>Entry</th><th>SL</th><th>TP1 / TP2</th><th>Risk</th><th>Liq Magnet</th></tr></thead><tbody>${list.map(t => {
    const d = t.details || {};
    const sideCls = t.action === "BUY" ? "b-green" : "b-red";
    return `<tr><td class="mono"><strong>${esc(t.symbol)}</strong></td><td><span class="badge ${sideCls}">${esc(t.action)}</span></td><td>${esc(t.strategy_name || t.scanner)} <span class="badge b-gold">${esc(t.timeframe || '')}</span></td><td class="mono">$${t.price}</td><td class="mono neg">$${t.stop_loss}</td><td class="mono pos">$${t.take_profit_1} / $${t.take_profit_2}</td><td class="mono">${t.risk_pct ?? d.sl_usd ?? 'n/a'}%</td><td class="mono">${esc(d.liq_magnet_bias || 'n/a')} (${d.liq_short_share_pct ?? '--'}%)</td></tr>`;
  }).join("")}</tbody></table>`;
}

function renderDailyBars() {
  const days = DATA.daily_pnl || [];
  const el = document.getElementById("dailyBars");
  if (!days.length) { el.innerHTML = `<div style="color:var(--muted);">No daily data yet.</div>`; return; }
  const maxAbs = Math.max(...days.map(d => Math.abs(d.pnl)), 1);
  el.innerHTML = days.map(d => {
    const h = Math.max(6, Math.round((Math.abs(d.pnl) / maxAbs) * 105));
    const col = d.pnl >= 0 ? "var(--green)" : "var(--red)";
    return `<div class="dbar-col" title="${d.day}: ${fmtUsd(d.pnl)}"><div class="dbar-val" style="color:${col};">${d.pnl >= 0 ? '+' : ''}${d.pnl.toFixed(1)}</div><div class="dbar" style="height:${h}px;background:${col};"></div><div class="dbar-lbl">${d.day.slice(5)}</div></div>`;
  }).join("");
}

function renderStrategies() {
  const list = DATA.rankings || [];
  const wrap = document.getElementById("strategyTableWrap");
  if (!list.length) { wrap.innerHTML = `<div style="color:var(--muted);">Pending backtest run.</div>`; return; }
  wrap.innerHTML = `<table><thead><tr><th>Strategy</th><th>Trades</th><th>Win %</th><th>PF</th><th>Max DD</th><th>Net $</th><th>Status</th></tr></thead><tbody>${list.map(s => {
    const stCls = s.approved ? "b-green" : "b-red";
    return `<tr><td><strong>${esc(s.strategy)}</strong></td><td class="mono">${s.trades}</td><td class="mono">${Number(s.win_rate_pct || 0).toFixed(1)}%</td><td class="mono ${s.profit_factor >= 1.35 ? 'pos' : 'neg'}">${Number(s.profit_factor || 0).toFixed(2)}</td><td class="mono">${Number(s.max_drawdown_pct || 0).toFixed(1)}%</td><td class="mono ${s.net_pnl_usd >= 0 ? 'pos' : 'neg'}">${fmtUsd(Number(s.net_pnl_usd || 0))}</td><td><span class="badge ${stCls}">${s.approved ? 'ACTIVE' : 'KICKED OUT'}</span></td></tr>`;
  }).join("")}</tbody></table>`;
}

function renderNews() {
  const list = DATA.news || [];
  const wrap = document.getElementById("newsWrap");
  if (!list.length) { wrap.innerHTML = `<div style="color:var(--muted);">No recent headlines cached.</div>`; return; }
  wrap.innerHTML = list.slice(0, 10).map(n => {
    const cls = n.impact === "Bullish" ? "b-green" : (n.impact === "Bearish" ? "b-red" : "b-gold");
    return `<div class="news-item"><span class="badge ${cls}">${esc(n.coin || 'BTC')} · ${esc(n.impact || 'Mixed')}</span><a class="news-title" href="${esc(n.link || '#')}" target="_blank" rel="noopener">${esc(n.title || '')}</a></div>`;
  }).join("");
}

let activeFilter = "ALL";
function renderLedger() {
  const q = (document.getElementById("searchCoin").value || "").trim().toLowerCase();
  const rows = (DATA.closed_trades || []).filter(t => {
    if (activeFilter !== "ALL" && t.outcome !== activeFilter) return false;
    if (q && !(t.symbol.toLowerCase().includes(q) || t.source.toLowerCase().includes(q))) return false;
    return true;
  });
  const wrap = document.getElementById("ledgerWrap");
  if (!rows.length) { wrap.innerHTML = `<div style="color:var(--muted);padding:10px 0;">No matching trades found.</div>`; return; }
  wrap.innerHTML = `<table><thead><tr><th>Closed (UTC)</th><th>Coin</th><th>Side</th><th>Strategy / Consensus</th><th>Entry</th><th>Exit</th><th>Outcome</th><th>P&amp;L</th><th>R-Mult</th><th>RSI</th></tr></thead><tbody>${rows.slice(0, 80).map(t => {
    const outCls = t.outcome === "TP2_HIT" ? "b-green" : (t.outcome === "BE_HIT" ? "b-gold" : "b-red");
    const sideCls = t.side === "BUY" ? "b-green" : "b-red";
    return `<tr><td class="mono" style="color:var(--muted);">${esc(t.closed_utc.replace("T"," ").slice(0,16))}</td><td class="mono"><strong>${esc(t.symbol)}</strong></td><td><span class="badge ${sideCls}">${esc(t.side)}</span></td><td style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(t.source)}">${esc(t.source.replace("STRATEGY · ",""))}</td><td class="mono">$${t.entry}</td><td class="mono">$${t.exit}</td><td><span class="badge ${outCls}">${esc(t.outcome)}</span></td><td class="mono ${t.pnl >= 0 ? 'pos' : 'neg'}"><strong>${fmtUsd(t.pnl)}</strong></td><td class="mono ${t.r_mult >= 0 ? 'pos' : 'neg'}">${t.r_mult >= 0 ? '+' : ''}${t.r_mult.toFixed(2)}R</td><td class="mono">${t.rsi != null ? t.rsi : '--'}</td></tr>`;
  }).join("")}</tbody></table>`;
}

document.querySelectorAll(".ctrl-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".ctrl-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    activeFilter = btn.dataset.filter;
    renderLedger();
  });
});
document.getElementById("searchCoin").addEventListener("input", renderLedger);
renderTop(); renderKPIs(); renderEquityChart(); renderRegime(); renderOpenPositions(); renderDailyBars(); renderStrategies(); renderNews(); renderLedger();
document.getElementById("footerTxt").textContent = `DeepPocket Terminal v8.0 · Generated ${DATA.generated_utc} · Paper Forward-Test Analytics (Not Financial Advice)`;
</script>
</body>
</html>
"""


def build_terminal(output_path: Path | None = None) -> Path:
    out = Path(output_path) if output_path else TERMINAL_OUT
    out.parent.mkdir(parents=True, exist_ok=True)
    data = collect_terminal_data()
    data_json = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    out.write_text(HTML_TEMPLATE.replace("__DATA_JSON__", data_json), encoding="utf-8")
    return out


if __name__ == "__main__":
    p = build_terminal()
    print(f"Built DeepPocket Terminal v8.0 at: {p}")
