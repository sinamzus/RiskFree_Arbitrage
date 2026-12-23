"""Flask web server for the inter-day arbitrage dashboard.

Endpoints
---------
GET  /                              → serves the single-page UI
GET  /api/funds                     → latest snapshot for every tracked fund
GET  /api/history                   → ?symbol=X&days=30  scan-snapshot time-series
GET  /api/daily_history             → ?symbol=X&days=365 daily OHLCV from daily_history table
GET  /api/stats                     → ?symbol=X&days=30  mean-reversion stats
GET  /api/all_stats                 → ?days=30  stats for all symbols
GET  /api/stream                    → SSE stream: pushed on every new scan
POST /api/scan                      → trigger an immediate scan (optional manual)
"""

import json
import logging
import queue
import threading
import time
from datetime import datetime
from typing import Optional


def _aggregate_ticks(ticks: list, interval_min: int, date_int: int = 0) -> list:
    """Aggregate tick rows into OHLCV bars of *interval_min* minutes.

    Each tick dict has: seq, time (HHMMSS int), price, volume, canceled.
    Returns list of bar dicts sorted ascending by bar_time (Unix UTC seconds).
    """
    from datetime import datetime as _dt, timezone, timedelta
    try:
        from zoneinfo import ZoneInfo
        _tz = ZoneInfo("Asia/Tehran")
    except Exception:
        # Fallback for Windows without tzdata: Iran Standard Time UTC+3:30
        _tz = timezone(timedelta(hours=3, minutes=30))

    d = str(date_int or 19700101)
    year, month, day = int(d[:4]), int(d[4:6]), int(d[6:8])

    bars: dict = {}
    for t in sorted(ticks, key=lambda x: x.get("seq", 0)):
        if t.get("canceled"):
            continue
        heven = t.get("time", 0)
        h = heven // 10000
        m = (heven % 10000) // 100
        bar_m   = (m // interval_min) * interval_min
        price   = t.get("price",  0)
        volume  = t.get("volume", 0)
        if price <= 0:
            continue

        # Proper Unix timestamp: Iran local time → UTC
        try:
            bar_unix = int(_dt(year, month, day, h, bar_m, 0, tzinfo=_tz).timestamp())
        except Exception:
            bar_unix = h * 3600 + bar_m * 60  # fallback

        if bar_unix not in bars:
            bars[bar_unix] = {
                "time":   bar_unix,
                "open":   price,
                "high":   price,
                "low":    price,
                "close":  price,
                "volume": 0,
                "count":  0,
            }
        b = bars[bar_unix]
        b["high"]   = max(b["high"], price)
        b["low"]    = min(b["low"],  price)
        b["close"]  = price
        b["volume"] += volume
        b["count"]  += 1
    return sorted(bars.values(), key=lambda x: x["time"])

from flask import Flask, jsonify, request, Response, send_from_directory
from pathlib import Path

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


def create_app(db, scan_callback=None):
    """
    Parameters
    ----------
    db            : Database  instance
    scan_callback : callable  called when POST /api/scan is triggered
    """
    app = Flask(__name__, static_folder=str(STATIC_DIR))
    app.config["JSON_AS_ASCII"] = False   # allow Persian text in JSON

    @app.before_request
    def _same_site_only():
        """The API has no login: another web page open in the same browser must not be able to call it."""
        if not request.path.startswith("/api/"):
            return None
        origin = request.headers.get("Origin")
        if request.headers.get("Sec-Fetch-Site") == "cross-site" or \
                (origin and origin.split("://", 1)[-1].lower() != request.host.lower()):
            return jsonify({"error": "cross-site request refused"}), 403
        return None

    # ── SSE subscriber registry ──────────────────────────────────────────
    _sse_queues: list[queue.Queue] = []
    _sse_lock = threading.Lock()

    def push_to_sse(data: dict):
        """Push *data* to all connected SSE clients."""
        payload = json.dumps(data, ensure_ascii=False)
        with _sse_lock:
            dead = []
            for q in _sse_queues:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                _sse_queues.remove(q)

    # Bootstrap state — updated by main.py via push_to_sse
    _bootstrap_state = {"status": "idle", "message": ""}

    _orig_push_to_sse = push_to_sse
    def push_to_sse(data: dict):
        # Track bootstrap status so late-connecting browsers can query it
        if data.get("type") == "bootstrap_start":
            _bootstrap_state["status"]  = "running"
            _bootstrap_state["message"] = data.get("message", "")
        elif data.get("type") == "bootstrap_complete":
            _bootstrap_state["status"]  = "done"
            _bootstrap_state["message"] = data.get("message", "")
        _orig_push_to_sse(data)

    # Store push function so the scanner thread can call it
    app.push_to_sse = push_to_sse

    # ── Routes ───────────────────────────────────────────────────────────

    @app.route("/")
    def index():
        return send_from_directory(str(STATIC_DIR), "index.html")

    @app.route("/api/bootstrap_status")
    def api_bootstrap_status():
        """Return current bootstrap state so the UI can show progress on page-load."""
        return jsonify(_bootstrap_state)

    @app.route("/api/funds")
    def api_funds():
        """All configured funds, enriched with latest scan snapshot where available.

        Always returns all configured funds — even those not yet scanned.
        Funds without a snapshot get zero/null values so the UI can show them.
        """
        from config import FIXED_INCOME_ETFS
        latest_map = {r["symbol"]: r for r in db.get_latest()}

        funds = []
        for f in FIXED_INCOME_ETFS:
            sym = f["symbol"]
            snap = latest_map.get(sym)
            if snap:
                row = dict(snap)
            else:
                # stub — fund is configured but not yet scanned
                row = {
                    "symbol":               sym,
                    "name":                 f.get("name", sym),
                    "market_price":         0,
                    "nav":                  0,
                    "issue_nav":            0,
                    "cancel_nav":           0,
                    "statistical_nav":      0,
                    "premium_discount_pct": 0,
                    "net_profit_pct":       0,
                    "volume":               0,
                    "value":                0,
                    "trade_count":          0,
                    "best_bid":             0,
                    "best_ask":             0,
                    "signal":               "HOLD",
                    "actionable":           0,
                    "intraday_trend":       "",
                    "trend_slope":          0,
                    "vwap":                 0,
                    "vwap_premium_pct":     0,
                    "tick_count_today":     0,
                    "tradable":             0,
                    "tradable_volume":      0,
                    "tradable_value":       0,
                    "spread_pct":           0,
                    "ob_score":             0,
                    "tradability_reason":   "",
                    "scanned_at":           None,
                }
            funds.append(row)

        # Sort: scanned funds first (by |premium_discount|), unscanned at bottom
        funds.sort(key=lambda r: (
            0 if r.get("scanned_at") else 1,
            -abs(r.get("premium_discount_pct") or 0),
        ))

        return jsonify({"funds": funds, "last_scan": db.last_scan_time()})

    @app.route("/api/history")
    def api_history():
        symbol = request.args.get("symbol", "")
        days   = int(request.args.get("days", 30))
        if not symbol:
            return jsonify({"error": "symbol required"}), 400
        history = db.get_history(symbol, days)
        stats   = db.get_stats(symbol, days)
        return jsonify({"symbol": symbol, "days": days,
                        "history": history, "stats": stats})

    @app.route("/api/stats")
    def api_stats():
        symbol = request.args.get("symbol", "")
        days   = int(request.args.get("days", 30))
        if not symbol:
            return jsonify({"error": "symbol required"}), 400
        return jsonify(db.get_stats(symbol, days))

    @app.route("/api/all_stats")
    def api_all_stats():
        days = int(request.args.get("days", 30))
        return jsonify(db.get_all_stats(days))

    @app.route("/api/daily_history")
    def api_daily_history():
        symbol = request.args.get("symbol", "")
        days   = int(request.args.get("days", 365))
        if not symbol:
            return jsonify({"error": "symbol required"}), 400
        history = db.get_daily_history(symbol, days)

        # Belt-and-suspenders: if today's bar is missing (scan hasn't written it
        # yet, or the fund had close_price=0 at bootstrap time), synthesise it
        # from the most recent snapshot row so the daily chart always shows today.
        today_int = int(datetime.now().strftime("%Y%m%d"))
        has_today = any(r.get("date") == today_int for r in history)
        if not has_today:
            latest_map = {r["symbol"]: r for r in db.get_latest()}
            snap = latest_map.get(symbol)
            if snap:
                close  = (snap.get("market_price") or snap.get("best_bid") or 0)
                nav    = (snap.get("cancel_nav") or snap.get("nav") or 0)
                prem   = round((close - nav) / nav * 100, 4) if nav > 0 and close > 0 else 0
                prev   = history[-1].get("close_price", 0) if history else 0
                today_row = {
                    "symbol":          symbol,
                    "ins_code":        snap.get("ins_code", ""),
                    "date":            today_int,
                    "open_price":      close,
                    "high_price":      close,
                    "low_price":       close,
                    "close_price":     close,
                    "yesterday_price": nav,
                    "volume":          snap.get("volume", 0),
                    "value":           snap.get("value", 0),
                    "trade_count":     snap.get("trade_count", 0),
                    "price_change":    close - prev,
                    "premium_pct":     prem,
                }
                history = history + [today_row]

        return jsonify({"symbol": symbol, "days": days, "history": history})

    def _nav_for_date(symbol: str, date_int: int) -> float:
        """Return NAV for *symbol* on *date_int* (YYYYMMDD).

        Uses daily_history.yesterday_price (≈ NAV) for historical dates.
        For today, falls back to the latest snapshot.
        """
        today_int = int(datetime.now().strftime("%Y%m%d"))
        if date_int < today_int:
            # Historical: use yesterday_price from daily_history
            rows = db.get_daily_history(symbol, days=365)
            for r in rows:
                if r.get("date") == date_int:
                    return r.get("yesterday_price", 0)
            return 0
        else:
            # Today or future: use latest snapshot NAV
            latest = {r["symbol"]: r for r in db.get_latest()}
            snap = latest.get(symbol, {})
            return snap.get("cancel_nav") or snap.get("nav") or 0

    @app.route("/api/intraday_bars")
    def api_intraday_bars():
        """Aggregate intraday tick trades into OHLCV bars + premium per bar.

        Query params:
          symbol   – fund symbol (required)
          days     – number of recent trading days to return (default: 1)
          date     – optional end date YYYYMMDD (limits to dates <= this)
          interval – minutes per bar: 1, 5, 15, 30, 60 (default: 5)

        Bar `time` field is UTC Unix timestamp (Asia/Tehran aware).
        Response includes ``nav`` (from most recent date with data).
        """
        symbol   = request.args.get("symbol", "")
        interval = int(request.args.get("interval", 5))
        days_back = int(request.args.get("days", 1))
        date_str  = request.args.get("date", "")

        if not symbol:
            return jsonify({"error": "symbol required"}), 400
        if interval not in (1, 2, 3, 5, 10, 15, 30, 60):
            interval = 5
        days_back = max(1, min(days_back, 60))

        # Determine dates to fetch
        available_dates = db.get_intraday_dates(symbol)
        if not available_dates:
            return jsonify({"symbol": symbol, "interval": interval,
                            "days": days_back, "nav": 0, "bars": []})

        if date_str:
            end_date = int(date_str)
            pool = [d for d in available_dates if d <= end_date]
        else:
            pool = list(available_dates)
        dates_to_fetch = pool[-days_back:]

        all_bars = []
        nav = 0.0
        for date_int in dates_to_fetch:
            ticks     = db.get_intraday_trades(symbol, date_int)
            if not ticks:
                continue
            date_nav  = _nav_for_date(symbol, date_int)
            if date_nav > 0 and nav == 0:
                nav = date_nav
            bars = _aggregate_ticks(ticks, interval, date_int)
            for b in bars:
                if date_nav > 0:
                    b["premium_pct"] = round((b["close"] - date_nav) / date_nav * 100, 4)
                else:
                    b["premium_pct"] = None
            all_bars.extend(bars)

        all_bars.sort(key=lambda x: x["time"])

        return jsonify({
            "symbol":   symbol,
            "interval": interval,
            "days":     days_back,
            "nav":      nav,
            "bars":     all_bars,
        })

    @app.route("/api/intraday_ticks")
    def api_intraday_ticks():
        """Return raw tick-level trades for *symbol*.

        Query params:
          symbol – fund symbol (required)
          days   – number of recent trading days (default: 1)
          date   – optional end date YYYYMMDD

        Each tick: seq, unix_time (UTC Unix seconds), time (HHMMSS int),
                   price, volume, premium_pct, date (YYYYMMDD int)
        """
        from zoneinfo import ZoneInfo
        from datetime import datetime as _dt
        _tz = ZoneInfo("Asia/Tehran")

        symbol    = request.args.get("symbol", "")
        days_back = int(request.args.get("days", 1))
        date_str  = request.args.get("date", "")

        if not symbol:
            return jsonify({"error": "symbol required"}), 400
        days_back = max(1, min(days_back, 60))

        available_dates = db.get_intraday_dates(symbol)
        if not available_dates:
            return jsonify({"symbol": symbol, "days": days_back,
                            "nav": 0, "tick_count": 0, "ticks": []})

        if date_str:
            end_date = int(date_str)
            pool = [d for d in available_dates if d <= end_date]
        else:
            pool = list(available_dates)
        dates_to_fetch = pool[-days_back:]

        result = []
        nav = 0.0
        for date_int in dates_to_fetch:
            ticks    = db.get_intraday_trades(symbol, date_int)
            date_nav = _nav_for_date(symbol, date_int)
            if date_nav > 0 and nav == 0:
                nav = date_nav

            d = str(date_int)
            year, month, day = int(d[:4]), int(d[4:6]), int(d[6:8])

            for t in ticks:
                if t.get("canceled"):
                    continue
                p = t.get("price", 0)
                if p <= 0:
                    continue
                heven = t.get("time", 0)
                h  = heven // 10000
                mi = (heven % 10000) // 100
                sec = heven % 100
                try:
                    unix_t = int(_dt(year, month, day, h, mi, sec, tzinfo=_tz).timestamp())
                except Exception:
                    unix_t = heven
                prem = round((p - date_nav) / date_nav * 100, 4) if date_nav > 0 else None
                result.append({
                    "seq":         t.get("seq", 0),
                    "unix_time":   unix_t,
                    "time":        heven,
                    "date":        date_int,
                    "price":       p,
                    "volume":      t.get("volume", 0),
                    "premium_pct": prem,
                })

        result.sort(key=lambda x: x["unix_time"])

        return jsonify({
            "symbol":     symbol,
            "days":       days_back,
            "nav":        nav,
            "tick_count": len(result),
            "ticks":      result,
        })

    @app.route("/api/intraday_dates")
    def api_intraday_dates():
        """Return list of dates (YYYYMMDD) that have intraday tick data."""
        symbol = request.args.get("symbol", "")
        if not symbol:
            return jsonify({"error": "symbol required"}), 400
        dates = db.get_intraday_dates(symbol)
        return jsonify({"symbol": symbol, "dates": dates})

    @app.route("/api/intraday_snapshots")
    def api_intraday_snapshots():
        """Return sub-minute price snapshots from intraday_price_history.

        Query params:
          symbol – fund symbol (required)
          days   – number of recent trading days (default: 1)
          date   – optional anchor date YYYYMMDD (returns days ≤ this)

        Each snapshot: {time (unix), date (YYYYMMDD int), hhmmss,
                        price, premium_pct, volume (per-snapshot diff),
                        cum_volume, trade_count}
        """
        from zoneinfo import ZoneInfo
        from datetime import datetime as _dt
        tz = ZoneInfo("Asia/Tehran")

        symbol    = request.args.get("symbol", "")
        days_back = max(1, min(int(request.args.get("days", 1)), 60))
        date_str  = request.args.get("date", "")

        if not symbol:
            return jsonify({"error": "symbol required"}), 400

        # Determine which dates have snapshot data
        up_to = int(date_str) if date_str else None
        avail = db.get_intraday_snapshot_dates(symbol, up_to)

        if not avail:
            return jsonify({"symbol": symbol, "days": days_back,
                            "nav": 0, "snapshots": []})

        dates_to_fetch = avail[-days_back:]

        out, nav = [], 0.0
        for date_int in dates_to_fetch:
            snaps = db.get_intraday_price_history(symbol, date_int)
            if not snaps:
                continue
            date_nav = _nav_for_date(symbol, date_int)
            if date_nav > 0 and nav == 0:
                nav = date_nav

            ystr = str(date_int)
            y, m, d = int(ystr[:4]), int(ystr[4:6]), int(ystr[6:])

            prev_vol = 0
            for s in snaps:
                t = int(s["time"])
                hh = t // 10000
                mm = (t // 100) % 100
                ss = t % 100
                if not (0 <= hh < 24 and 0 <= mm < 60 and 0 <= ss < 60):
                    continue
                try:
                    dt_local = _dt(y, m, d, hh, mm, ss, tzinfo=tz)
                except Exception:
                    continue
                price = s["last_price"] or s["close_price"] or 0
                cum   = int(s["cum_volume"] or 0)
                # Per-snapshot volume = diff from previous (clip negatives)
                diff = cum - prev_vol if cum >= prev_vol else cum
                prev_vol = cum

                out.append({
                    "time":        int(dt_local.timestamp()),
                    "date":        date_int,
                    "hhmmss":      t,
                    "price":       price,
                    "cum_volume":  cum,
                    "volume":      diff,
                    "trade_count": int(s["trade_count"] or 0),
                    "premium_pct": (round((price - date_nav) / date_nav * 100, 4)
                                    if date_nav > 0 else None),
                })

        out.sort(key=lambda x: x["time"])
        return jsonify({
            "symbol": symbol, "days": days_back,
            "nav": nav, "snapshots": out,
        })

    @app.route("/api/live_intraday")
    def api_live_intraday():
        """Today's LIVE intraday bars, fetched fresh from TSETMC on every call.

        Strategy (in priority order so the chart is never empty during a session):
          1. Aggregate today's raw ticks (Trade/GetTrade) into `interval`-minute
             OHLCV bars — true minute resolution, right up to the latest trade.
          2. Fall back to Trade/GetTradeIntraday (sparse ~2-min bars).
          3. Always fetch the current spot price (ClosingPriceInfo) and append it
             as the most-recent point so "price right now" is always visible.

        Query params:
          symbol   – fund symbol (required)
          interval – minutes per bar (default 1)

        Returns {symbol, date, nav, spot, fetched_at, source, bar_count, bars}
        Each bar: {time (UTC unix), hhmmss, open, high, low, close, volume, premium_pct}
        """
        from zoneinfo import ZoneInfo
        from datetime import datetime as _dt
        from data_fetcher import TSETMCFetcher
        from config import FIXED_INCOME_ETFS

        symbol   = request.args.get("symbol", "")
        interval = int(request.args.get("interval", 1) or 1)
        if interval not in (1, 2, 3, 5, 10, 15, 30, 60):
            interval = 1
        if not symbol:
            return jsonify({"error": "symbol required"}), 400

        # ── Resolve ins_code: config is authoritative (no DB dependency) ──────
        ins_code = ""
        for f in FIXED_INCOME_ETFS:
            if f.get("symbol") == symbol:
                ins_code = str(f.get("ins_code", "") or "")
                break
        latest_map = {r["symbol"]: r for r in db.get_latest()}
        snap = latest_map.get(symbol, {})
        if not ins_code:
            ins_code = snap.get("ins_code", "") or ""
        if not ins_code:
            ins_code = db.get_ins_code(symbol) or ""
        if not ins_code:
            return jsonify({"error": f"ins_code not found for {symbol}",
                            "bars": [], "bar_count": 0}), 404

        tz = ZoneInfo("Asia/Tehran")
        now = _dt.now(tz)
        today_int = int(now.strftime("%Y%m%d"))

        tsetmc = TSETMCFetcher()

        # ── NAV (for premium): snapshot → ClosingPriceInfo embedded → yesterday ──
        nav = snap.get("cancel_nav") or snap.get("nav") or 0
        cpi = tsetmc.get_closing_price_info(ins_code) or {}
        if nav <= 0:
            nav = cpi.get("embedded_nav") or cpi.get("yesterday_price") or 0

        def _prem(p):
            return round((p - nav) / nav * 100, 4) if (nav > 0 and p > 0) else None

        # ── 1) Aggregate today's raw ticks into interval-minute bars ──────────
        source = "trades"
        bars = []
        ticks = tsetmc.get_today_trades(ins_code)
        if ticks:
            raw = _aggregate_ticks(ticks, interval, today_int)
            for b in raw:
                b["premium_pct"] = _prem(b["close"])
                bars.append(b)

        # ── 2) Fall back to GetTradeIntraday sparse bars ──────────────────────
        if not bars:
            source = "intraday_bars"
            y, m, d = now.year, now.month, now.day
            for r in tsetmc.get_today_intraday_bars(ins_code):
                heven = r.get("time", 0)
                if not heven:
                    continue
                hh, mi, ss = heven // 10000, (heven % 10000) // 100, heven % 100
                if not (0 <= hh < 24 and 0 <= mi < 60 and 0 <= ss < 60):
                    continue
                close = r.get("close", 0) or 0
                if close <= 0:
                    continue
                try:
                    unix_t = int(_dt(y, m, d, hh, mi, ss, tzinfo=tz).timestamp())
                except Exception:
                    continue
                bars.append({
                    "time":   unix_t, "hhmmss": heven,
                    "open":   r.get("open", close), "high": r.get("high", close),
                    "low":    r.get("low", close),  "close": close,
                    "volume": r.get("volume", 0),   "premium_pct": _prem(close),
                })

        bars.sort(key=lambda x: x["time"])

        # ── 3) Current spot price — always show "right now" ───────────────────
        spot = cpi.get("last_price") or cpi.get("close_price") or 0
        if spot > 0:
            spot_unix = int(now.replace(second=0, microsecond=0).timestamp())
            spot_hhmmss = now.hour * 10000 + now.minute * 100
            if bars and bars[-1]["time"] >= spot_unix:
                # market gives us a fresher last bar; just refresh its close
                last = bars[-1]
                last["close"] = spot
                last["high"]  = max(last["high"], spot)
                last["low"]   = min(last["low"],  spot)
                last["premium_pct"] = _prem(spot)
            else:
                bars.append({
                    "time": spot_unix, "hhmmss": spot_hhmmss,
                    "open": spot, "high": spot, "low": spot, "close": spot,
                    "volume": 0, "premium_pct": _prem(spot),
                })

        logger.info("[live_intraday] %s ins=%s src=%s bars=%d spot=%s nav=%s",
                    symbol, ins_code, source, len(bars), spot, nav)
        return jsonify({
            "symbol":     symbol,
            "date":       today_int,
            "nav":        nav,
            "spot":       spot,
            "interval":   interval,
            "source":     source,
            "fetched_at": int(time.time()),
            "bar_count":  len(bars),
            "bars":       bars,
        })

    @app.route("/api/client_type")
    def api_client_type():
        """Return individual (حقیقی) vs legal (حقوقی) money flow history.

        Query params:
          symbol – fund symbol (required)
          days   – number of recent trading days (default: 30)
          date   – optional anchor date YYYYMMDD (default: latest)

        For each day returns:
          date, buy_i_vol, buy_n_vol, sell_i_vol, sell_n_vol,
          buy_i_val, buy_n_val, sell_i_val, sell_n_val,
          net_i_val (= buy_i_val - sell_i_val),
          net_n_val (= buy_n_val - sell_n_val)
        """
        symbol    = request.args.get("symbol", "")
        days_back = max(1, min(int(request.args.get("days", 30)), 365))
        date_str  = request.args.get("date", "")

        if not symbol:
            return jsonify({"error": "symbol required"}), 400

        anchor = int(date_str) if date_str else None
        rows = db.get_client_type_history(symbol, days_back, anchor)

        history = []
        for d in rows:
            d["net_i_val"] = d["buy_i_val"] - d["sell_i_val"]
            d["net_n_val"] = d["buy_n_val"] - d["sell_n_val"]
            d["net_i_vol"] = d["buy_i_vol"] - d["sell_i_vol"]
            d["net_n_vol"] = d["buy_n_vol"] - d["sell_n_vol"]
            history.append(d)

        return jsonify({"symbol": symbol, "days": days_back,
                        "history": history})

    @app.route("/api/orderbook")
    def api_orderbook():
        """Return the latest order-book snapshot + tradability for *symbol*.

        Query params:
          symbol  – fund symbol (required)
          nav     – optional NAV override for tradability calculation
          direction – optional "BUY"|"SELL" override
        """
        from orderbook import compute_tradability, orderbook_from_db_row
        symbol    = request.args.get("symbol", "")
        nav_param = float(request.args.get("nav", 0) or 0)
        dir_param = request.args.get("direction", "")

        if not symbol:
            return jsonify({"error": "symbol required"}), 400

        row = db.get_latest_orderbook(symbol)
        if not row:
            return jsonify({"symbol": symbol, "snapshot": None,
                            "tradability": None})

        ob = orderbook_from_db_row(row)
        nav = nav_param

        # Try to get NAV from latest scan snapshot
        if nav <= 0:
            latest_map = {r["symbol"]: r for r in db.get_latest()}
            snap = latest_map.get(symbol, {})
            nav = snap.get("cancel_nav") or snap.get("nav") or 0

        direction = dir_param or "BUY"
        td = compute_tradability(direction, nav, ob) if nav > 0 else None

        return jsonify({
            "symbol":   symbol,
            "snapshot": {
                "date":       row["date"],
                "time":       row["time"],
                "spread_pct": row["spread_pct"],
                "bid_depth":  row["bid_depth"],
                "ask_depth":  row["ask_depth"],
                "bids": [
                    {"price": row[f"bid{i}_price"],
                     "volume": row[f"bid{i}_vol"],
                     "count":  row[f"bid{i}_cnt"]}
                    for i in range(1, 6)
                ],
                "asks": [
                    {"price": row[f"ask{i}_price"],
                     "volume": row[f"ask{i}_vol"],
                     "count":  row[f"ask{i}_cnt"]}
                    for i in range(1, 6)
                ],
            },
            "tradability": {
                "tradeable":            td.tradeable,
                "direction":            td.direction,
                "threshold_price":      td.threshold_price,
                "best_executable_price": td.best_executable_price,
                "executable_volume":    td.executable_volume,
                "executable_value":     td.executable_value,
                "avg_fill_price":       td.avg_fill_price,
                "slippage_pct":         td.slippage_pct,
                "spread_pct":           td.spread_pct,
                "book_depth_score":     td.book_depth_score,
                "reason":               td.reason,
            } if td else None,
        })

    @app.route("/api/orderbook_history")
    def api_orderbook_history():
        """Return intraday order-book snapshots for *symbol* on *date*.

        Query params:
          symbol – fund symbol (required)
          date   – YYYYMMDD (default: today)
          limit  – max rows (default: 500)
        """
        from zoneinfo import ZoneInfo
        from datetime import datetime as _dt
        symbol   = request.args.get("symbol", "")
        date_str = request.args.get("date", "")
        limit    = int(request.args.get("limit", 500))

        if not symbol:
            return jsonify({"error": "symbol required"}), 400

        if date_str:
            date_int = int(date_str)
        else:
            date_int = int(_dt.now(ZoneInfo("Asia/Tehran")).strftime("%Y%m%d"))

        rows = db.get_orderbook_history(symbol, date_int, limit)
        logger.info("[OB-History] symbol=%s date=%s → %d snapshots", symbol, date_int, len(rows))

        # Convert to compact format for the chart:
        # Each entry: {time (HHMMSS), spread_pct, bid_depth, ask_depth,
        #              b1p, b1v, b2p, b2v, b3p, b3v, b4p, b4v, b5p, b5v,
        #              a1p, a1v, a2p, a2v, a3p, a3v, a4p, a4v, a5p, a5v}
        out = []
        for r in rows:
            entry = {
                "time":       r["time"],
                "spread_pct": r["spread_pct"],
                "bid_depth":  r["bid_depth"],
                "ask_depth":  r["ask_depth"],
            }
            for i in range(1, 6):
                entry[f"b{i}p"] = r[f"bid{i}_price"]
                entry[f"b{i}v"] = r[f"bid{i}_vol"]
                entry[f"a{i}p"] = r[f"ask{i}_price"]
                entry[f"a{i}v"] = r[f"ask{i}_vol"]
            out.append(entry)

        return jsonify({"symbol": symbol, "date": date_int,
                        "count": len(out), "snapshots": out})

    @app.route("/api/orderbook_dates")
    def api_orderbook_dates():
        """Return dates with OB snapshots — union of intraday_orderbook dates."""
        symbol = request.args.get("symbol", "")
        if not symbol:
            return jsonify({"error": "symbol required"}), 400
        dates = db.get_ob_dates(symbol)
        return jsonify({"symbol": symbol, "dates": dates})

    @app.route("/api/strategies")
    def api_strategies():
        """Return the catalogue of available NAV-free backtest strategies."""
        from backtest import STRATEGIES
        return jsonify({"strategies": STRATEGIES})

    @app.route("/api/backtest")
    def api_backtest():
        """Backtest a NAV-free intraday reversion strategy for *symbol*.

        Query params:
          symbol   – fund symbol (required)
          strategy – vwap | sma | prev_close (optional, default vwap)
          start    – YYYYMMDD inclusive (optional)
          end      – YYYYMMDD inclusive (optional)
          capital  – max Rials per position (optional)
          entry    – entry discount % vs reference (optional, default 0.15)
          exit     – exit premium % vs reference   (optional, default 0.15)
          window   – moving-average window in snapshots, "sma" only (default 20)
          force_eod– "1"/"0" liquidate open positions at day end (default 1)
        """
        from backtest import run_backtest, BacktestParams

        symbol = request.args.get("symbol", "")
        if not symbol:
            return jsonify({"error": "symbol required"}), 400

        def _int(name):
            v = request.args.get(name, "")
            return int(v) if v else None

        def _float(name, default):
            v = request.args.get(name, "")
            try:
                return float(v) if v != "" else default
            except ValueError:
                return default

        params = BacktestParams(
            capital=_float("capital", 1_000_000_000),
            strategy=request.args.get("strategy", "vwap") or "vwap",
            entry_discount_pct=_float("entry", 0.15),
            exit_premium_pct=_float("exit", 0.15),
            ma_window=int(_float("window", 20)) or 20,
            force_eod=request.args.get("force_eod", "1") != "0",
        )

        try:
            result = run_backtest(db, symbol, _int("start"), _int("end"), params)
        except Exception as e:
            logger.exception("backtest failed for %s", symbol)
            return jsonify({"error": str(e)}), 500

        logger.info("[Backtest] %s: %d days, %d trades, net=%s",
                    symbol, result["days_tested"],
                    result["summary"]["trade_count"],
                    result["summary"]["total_net_pnl"])
        return jsonify(result)

    # ──────────────────────────────────────────────────────────────────────
    #  Bond (اوراق بدهی) endpoints
    # ──────────────────────────────────────────────────────────────────────

    @app.route("/api/bonds/series")
    def api_bonds_series():
        """Return all registered bond series (registry)."""
        series = db.get_bond_series(active_only=False)
        return jsonify({"series": series})

    @app.route("/api/bonds/series", methods=["POST"])
    def api_bonds_series_save():
        """Upsert bond series from JSON body. Used by the Bond Registry UI."""
        from flask import request as req
        data = req.get_json(silent=True)
        if not data or "series" not in data:
            return jsonify({"error": "body must be {series:[...]}"}), 400
        try:
            n = db.upsert_bond_series(data["series"])
            return jsonify({"saved": n})
        except Exception as e:
            logger.exception("bond series save failed")
            return jsonify({"error": str(e)}), 500

    @app.route("/api/bonds/scan")
    def api_bonds_scan():
        """Live scan: fetch prices for all active bonds, compute yield curve & signals.

        Returns the full BondSnapshot list + yield curve coefficients.
        """
        from datetime import date as _date
        from bonds import run_bond_scan, AKHZA_SERIES, analyze_bonds
        from data_fetcher import TSETMCFetcher

        today = int(_date.today().strftime("%Y%m%d"))
        series = db.get_bond_series(active_only=True)

        # Seed DB with built-in series if registry is empty
        if not series:
            db.upsert_bond_series(AKHZA_SERIES)
            series = db.get_bond_series(active_only=True)

        price_basis = request.args.get('price_basis', 'close')
        fetcher = TSETMCFetcher()
        try:
            snapshots = run_bond_scan(db, fetcher, price_basis=price_basis)
        except Exception as e:
            logger.exception("bond scan failed")
            return jsonify({"error": str(e)}), 500

        # Persist today's results
        if snapshots:
            from dataclasses import asdict
            db.save_bond_prices([
                {**asdict(s), "date": today} for s in snapshots
            ])

        from bonds import fit_yield_curve
        valid_pts = [(s.days_to_mat, s.ytm) for s in snapshots if s.ytm > 0 and s.days_to_mat > 0]
        coeffs = fit_yield_curve(valid_pts)

        from dataclasses import asdict
        return jsonify({
            "date": today,
            "snapshots": [asdict(s) for s in snapshots],
            "curve_coeffs": coeffs,
        })

    @app.route("/api/bonds/latest")
    def api_bonds_latest():
        """Return most recent stored bond scan (from DB, no network call)."""
        from datetime import date as _date
        from bonds import AKHZA_SERIES, fit_yield_curve

        series = db.get_bond_series(active_only=True)
        if not series:
            db.upsert_bond_series(AKHZA_SERIES)
            series = db.get_bond_series(active_only=True)

        # Find latest date with bond_prices
        with db._conn() as conn:
            row = conn.execute("SELECT MAX(date) AS d FROM bond_prices").fetchone()
        latest = row["d"] if row and row["d"] else None

        if not latest:
            return jsonify({"date": None, "snapshots": [], "curve_coeffs": [],
                            "series": series})

        prices = db.get_bond_prices(latest)
        valid_pts = [(p["days_to_mat"], p["ytm"]) for p in prices if p.get("ytm",0) > 0]
        coeffs = fit_yield_curve(valid_pts)

        return jsonify({
            "date": latest,
            "snapshots": prices,
            "curve_coeffs": coeffs,
            "series": series,
        })

    @app.route("/api/bonds/history")
    def api_bonds_history():
        """Return price+yield history for a single bond series."""
        symbol = request.args.get("symbol", "")
        days   = int(request.args.get("days", 90))
        if not symbol:
            return jsonify({"error": "symbol required"}), 400
        return jsonify({"history": db.get_bond_price_history(symbol, days)})

    @app.route("/api/bonds/discover")
    def api_bonds_discover():
        """Discover ACTIVE اخزا treasury bills from TSETMC and rebuild the registry.

        Searches TSETMC, keeps only genuine treasury bills (drops options and
        derivatives), parses each instrument's maturity from its name, flags
        active vs matured, then REPLACES the registry with the clean set. This
        removes stale placeholders, matured bonds and options that previously
        polluted bond_series and caused HTTP 500 spam on price fetches.
        """
        from data_fetcher import TSETMCFetcher

        # Always purge unusable placeholder rows (no ins_code) — even if the
        # network call below fails, this clears stale junk that would otherwise
        # silently break the scan and empty the chart.
        purged = db.purge_placeholder_bond_series()

        fetcher = TSETMCFetcher()
        discovered = fetcher.discover_akhza()

        if not discovered:
            return jsonify({"discovered": 0, "active": 0, "purged": purged,
                            "series": db.get_bond_series(active_only=False),
                            "note": "no treasury bills found — TSE network reachable?"})

        # Replace the registry with the clean, verified set.
        db.clear_bond_series()
        db.upsert_bond_series(discovered)

        active = [d for d in discovered if d["active"]]
        return jsonify({
            "discovered": len(discovered),
            "active":     len(active),
            "matured":    len(discovered) - len(active),
            "series":     discovered,
        })

    # Guard against overlapping collection runs (it's network-heavy).
    _bond_collect_state = {"running": False, "last": None}
    _bond_collect_lock = threading.Lock()

    @app.route("/api/bonds/collect")
    def api_bonds_collect():
        """Collect historical daily + intraday-tick + order-book data for اخزا.

        Query params:
          days      – recent trading days of tick/OB to collect (default 30)
          daily     – days of daily OHLCV (default 365)
          full      – "1" force full daily re-download (default 0)
          no_ob     – "1" skip order-book history
          no_intraday – "1" skip tick trades
          workers   – thread-pool size (optional)
          async     – "1" run in background, return immediately (default 0)

        This is what makes اخزا tick-by-tick backtesting possible — it fills the
        same symbol-keyed tables the backtest reads.
        """
        from bonds import collect_bond_history
        from data_fetcher import TSETMCFetcher

        def _int(name, default):
            v = request.args.get(name, "")
            try:
                return int(v) if v != "" else default
            except ValueError:
                return default

        kwargs = dict(
            force_full=request.args.get("full", "0") == "1",
            daily_days=_int("daily", 365),
            intraday_days=_int("days", 30),
            fetch_intraday=request.args.get("no_intraday", "0") != "1",
            fetch_ob=request.args.get("no_ob", "0") != "1",
            workers=_int("workers", 0) or None,
        )

        def _run():
            with _bond_collect_lock:
                _bond_collect_state["running"] = True
            try:
                fetcher = TSETMCFetcher()
                summary = collect_bond_history(db, fetcher, **kwargs)
                _bond_collect_state["last"] = summary
                logger.info("Bond collection done: %s", summary)
            except Exception:
                logger.exception("bond collection failed")
            finally:
                with _bond_collect_lock:
                    _bond_collect_state["running"] = False

        if _bond_collect_state["running"]:
            return jsonify({"status": "already running"}), 409

        if request.args.get("async", "0") == "1":
            threading.Thread(target=_run, daemon=True, name="bond-collect").start()
            return jsonify({"status": "started", "params": kwargs})

        # Synchronous: run and return the summary.
        try:
            fetcher = TSETMCFetcher()
            summary = collect_bond_history(db, fetcher, **kwargs)
            _bond_collect_state["last"] = summary
            return jsonify({"status": "done", **summary})
        except Exception as e:
            logger.exception("bond collection failed")
            return jsonify({"error": str(e)}), 500

    @app.route("/api/bonds/collect/status")
    def api_bonds_collect_status():
        return jsonify({"running": _bond_collect_state["running"],
                        "last": _bond_collect_state["last"]})

    @app.route("/api/bonds/backtest")
    def api_bonds_backtest():
        """Tick-by-tick cross-sectional z-spread backtest over اخزا history.

        Query params:
          symbols   – comma-separated اخزا symbols (optional; default all)
          start     – YYYYMMDD inclusive (optional)
          end       – YYYYMMDD inclusive (optional)
          capital   – max Rials per position (default 1e9)
          entry_bps – BUY when z-spread ≥ this (default 50)
          exit_bps  – SELL when z-spread ≤ this (default 10)
          degree    – curve polynomial degree (default 2)
          min_pts   – min simultaneous series to fit a curve (default 3)
          step      – grid downsample in seconds, 0 = every snapshot (default 0)
          force_eod – "1"/"0" liquidate at day end (default 1)
        """
        from bond_backtest import run_bond_backtest, BondBacktestParams

        def _int(name):
            v = request.args.get(name, "")
            return int(v) if v else None

        def _float(name, default):
            v = request.args.get(name, "")
            try:
                return float(v) if v != "" else default
            except ValueError:
                return default

        syms_arg = request.args.get("symbols", "").strip()
        symbols = [s.strip() for s in syms_arg.split(",") if s.strip()] or None

        from bond_backtest import BUY_COST, SELL_COST
        strategy = request.args.get("strategy", "zspread")
        if strategy not in ("zspread", "outlier"):
            strategy = "zspread"
        degree = int(_float("degree", 2)) or 2
        degree = 1 if degree < 1 else (2 if degree > 2 else degree)   # curve degree 1 or 2 only
        params = BondBacktestParams(
            capital=_float("capital", 1_000_000_000),
            entry_bps=_float("entry_bps", 50.0),
            exit_bps=_float("exit_bps", 10.0),
            degree=degree,
            min_curve_points=int(_float("min_pts", 3)) or 3,
            step_secs=int(_float("step", 0)),
            force_eod=request.args.get("force_eod", "1") != "0",
            include_matured=request.args.get("include_matured", "1") != "0",
            buy_fee=_float("buy_fee", BUY_COST),
            sell_fee=_float("sell_fee", SELL_COST),
            strategy=strategy,
            min_exit_profit_bps=_float("min_exit_profit_bps", -1.0),
            total_capital=_float("total_capital", 10_000_000_000.0),
            max_position_pct=_float("max_position_pct", 0.5),
            signal_price=("mid" if request.args.get("signal_price") == "mid" else "exec"),
            entry_max_bps=_float("entry_max_bps", 150.0),
            curve_trim_bps=_float("curve_trim_bps", 150.0),
            min_dtm=int(_float("min_dtm", 30)),
            exit_needs_replacement=request.args.get("exit_needs_replacement", "1") != "0",
            min_hold_days=int(_float("min_hold_days", 1)),
            entry_confirm_ticks=int(_float("entry_confirm_ticks", 0)),
            entry_best_first=request.args.get("entry_best_first", "0") == "1",
        )

        try:
            result = run_bond_backtest(db, symbols, _int("start"), _int("end"), params)
        except Exception as e:
            logger.exception("bond backtest failed")
            return jsonify({"error": str(e)}), 500

        # Attach symbol → ins_code so the UI can deep-link each row to TSETMC.
        try:
            ins_codes = {s.get("symbol", ""): (s.get("ins_code") or "").strip()
                         for s in db.get_bond_series(active_only=False)
                         if s.get("symbol")}
        except Exception:
            ins_codes = {}
        result["ins_codes"] = ins_codes

        logger.info("[BondBacktest] %s, %d days, %d trades, net=%s",
                    strategy, result["days_tested"], result["summary"]["trade_count"],
                    result["summary"]["total_net_pnl"])
        return jsonify(result)

    # Guard + progress state for the (heavier) parameter optimizer.
    _bond_opt_state = {"running": False, "progress": {}, "result": None}
    _bond_opt_lock = threading.Lock()

    @app.route("/api/bonds/optimize", methods=["GET", "POST"])
    def api_bonds_optimize():
        """Grid-search اخزا backtest parameters; suggest the best combination.

        Params (query or JSON):
          symbols, start, end, capital, force_eod, min_trades
        Runs in the background; poll /api/bonds/optimize/status for progress
        and the final ranked result.
        """
        from bond_backtest import optimize_bond_backtest, BondBacktestParams

        body = request.get_json(silent=True) or {}
        def _get(name, default=None):
            if name in body:
                return body[name]
            return request.args.get(name, default)

        def _int(name):
            v = _get(name)
            try:
                return int(v) if v not in (None, "") else None
            except (ValueError, TypeError):
                return None

        def _float(name, default):
            v = _get(name)
            try:
                return float(v) if v not in (None, "") else default
            except (ValueError, TypeError):
                return default

        syms_arg = _get("symbols", "")
        if isinstance(syms_arg, list):
            symbols = [s for s in syms_arg if s] or None
        else:
            symbols = [s.strip() for s in str(syms_arg).split(",") if s.strip()] or None

        from bond_backtest import BUY_COST, SELL_COST
        opt_strategy = str(_get("strategy", "zspread"))
        if opt_strategy not in ("zspread", "outlier"):
            opt_strategy = "zspread"
        base = BondBacktestParams(
            capital=_float("capital", 1_000_000_000),
            step_secs=int(_float("step", 0)),
            force_eod=str(_get("force_eod", "1")) != "0",
            include_matured=str(_get("include_matured", "1")) != "0",
            buy_fee=_float("buy_fee", BUY_COST),
            sell_fee=_float("sell_fee", SELL_COST),
            strategy=opt_strategy,
            min_exit_profit_bps=_float("min_exit_profit_bps", -1.0),
            total_capital=_float("total_capital", 10_000_000_000.0),
            max_position_pct=_float("max_position_pct", 0.5),
            signal_price=("mid" if str(_get("signal_price", "exec")) == "mid" else "exec"),
            entry_max_bps=_float("entry_max_bps", 150.0),
            curve_trim_bps=_float("curve_trim_bps", 150.0),
            min_dtm=int(_float("min_dtm", 30)),
            exit_needs_replacement=str(_get("exit_needs_replacement", "1")) != "0",
            min_hold_days=int(_float("min_hold_days", 1)),
            entry_confirm_ticks=int(_float("entry_confirm_ticks", 0)),
            entry_best_first=str(_get("entry_best_first", "0")) == "1",
        )
        min_trades   = int(_float("min_trades", 3))
        opt_metric   = str(_get("opt_metric",   "sharpe"))
        walk_forward = str(_get("walk_forward", "1")) != "0"
        n_jobs       = int(_float("n_jobs", 0))   # 0 = auto (cores − 1)
        start, end   = _int("start"), _int("end")

        if _bond_opt_state["running"]:
            return jsonify({"status": "already running",
                            "progress": _bond_opt_state["progress"]}), 409

        def _run():
            with _bond_opt_lock:
                _bond_opt_state["running"] = True
                _bond_opt_state["progress"] = {"done": 0, "total": 0, "phase": "coarse"}
                _bond_opt_state["result"] = None
            try:
                res = optimize_bond_backtest(
                    db, symbols, start, end, base=base, min_trades=min_trades,
                    opt_metric=opt_metric, walk_forward=walk_forward,
                    progress=_bond_opt_state["progress"],
                    progress_lock=_bond_opt_lock,
                    n_jobs=n_jobs)
                _bond_opt_state["result"] = res
                logger.info("[BondOptimize] %d combos, best score=%s metric=%s",
                            res["tested_combos"],
                            res["best"]["score"] if res["best"] else None,
                            opt_metric)
            except Exception:
                logger.exception("bond optimize failed")
                _bond_opt_state["result"] = {"error": "optimization failed"}
            finally:
                with _bond_opt_lock:
                    _bond_opt_state["running"] = False

        threading.Thread(target=_run, daemon=True, name="bond-optimize").start()
        return jsonify({"status": "started"})

    @app.route("/api/bonds/optimize/status")
    def api_bonds_optimize_status():
        return jsonify({"running": _bond_opt_state["running"],
                        "progress": _bond_opt_state["progress"],
                        "result": _bond_opt_state["result"]})

    # ──────────────────────────────────────────────────────────────────────
    #  Market-making (بازارگردانی) — stocks بورس/فرابورس
    # ──────────────────────────────────────────────────────────────────────

    def _mm_params_from(getter):
        """Build MMParams from a param getter (request.args.get or body.get)."""
        from mm_backtest import MMParams

        def _f(name, default):
            v = getter(name, None)
            try:
                return float(v) if v not in (None, "") else default
            except (ValueError, TypeError):
                return default

        def _i(name, default):
            return int(_f(name, default))

        def _b(name, default):
            v = getter(name, None)
            if v in (None, ""):
                return default
            return str(v) == "1" or str(v).lower() == "true"

        return MMParams(
            cash=_f("cash", 10_000_000_000.0),
            initial_inventory=_i("initial_inventory", 0),
            target_inventory=_i("target_inventory", 0),
            quote_spread_pct=_f("quote_spread_pct", 0.015),
            max_spread_pct=_f("max_spread_pct", 0.02),
            order_volume=_i("order_volume", 10_000),
            price_band_pct=_f("price_band_pct", 0.05),
            ref_mode=str(getter("ref_mode", None) or "prev_close"),
            tick_size=_f("tick_size", 1.0),
            tick_pct=_f("tick_pct", 0.0),
            inventory_floor=_i("inventory_floor", -1_000_000),
            inventory_ceiling=_i("inventory_ceiling", 1_000_000),
            skew_pct_per_unit=_f("skew_pct_per_unit", 0.0),
            buy_fee=_f("buy_fee", 0.0005),
            sell_fee=_f("sell_fee", 0.0005),
            center_mode=str(getter("center_mode", None) or "mid"),
            flatten_eod=_b("flatten_eod", False),
            relieve_queue=_b("relieve_queue", True),
        )

    @app.route("/api/mm/symbols")
    def api_mm_symbols():
        """List instruments. ?watch=1 → watchlist only; ?market=/?type= filter."""
        try:
            watch_only = request.args.get("watch", "0") == "1"
            market = request.args.get("market") or None
            itype = request.args.get("type") or None
            rows = db.get_instruments(market=market, itype=itype,
                                      watch_only=watch_only)
        except Exception as e:
            logger.exception("mm symbols failed")
            return jsonify({"error": str(e)}), 500
        # also report which watchlist symbols actually have OB data collected
        for r in rows:
            try:
                r["ob_days"] = len(db.get_ob_dates(r["symbol"]))
            except Exception:
                r["ob_days"] = 0
        return jsonify({"instruments": rows, "count": len(rows)})

    @app.route("/api/mm/watch", methods=["POST"])
    def api_mm_watch():
        """Toggle watchlist membership: {symbols:[...], watch:true|false}."""
        body = request.get_json(silent=True) or {}
        syms = [s for s in (body.get("symbols") or []) if s]
        watch = bool(body.get("watch", True))
        try:
            n = db.set_instrument_watch(syms, watch)
        except Exception as e:
            logger.exception("mm watch failed")
            return jsonify({"error": str(e)}), 500
        return jsonify({"updated": n, "watch": watch})

    @app.route("/api/mm/backtest")
    def api_mm_backtest():
        """Market-making backtest for one stock symbol."""
        from mm_backtest import run_mm_backtest
        symbol = (request.args.get("symbol") or "").strip()
        if not symbol:
            return jsonify({"error": "symbol required"}), 400

        def _int(name):
            v = request.args.get(name, "")
            return int(v) if v else None

        params = _mm_params_from(request.args.get)
        try:
            result = run_mm_backtest(db, symbol, _int("start"), _int("end"), params)
        except Exception as e:
            logger.exception("mm backtest failed")
            return jsonify({"error": str(e)}), 500
        return jsonify(result)

    _mm_opt_state = {"running": False, "progress": {}, "result": None}
    _mm_opt_lock = threading.Lock()

    @app.route("/api/mm/optimize", methods=["GET", "POST"])
    def api_mm_optimize():
        from mm_backtest import optimize_mm_backtest
        body = request.get_json(silent=True) or {}

        def _get(name, default=None):
            if name in body:
                return body[name]
            return request.args.get(name, default)

        symbol = str(_get("symbol", "") or "").strip()
        if not symbol:
            return jsonify({"error": "symbol required"}), 400
        base = _mm_params_from(_get)
        opt_metric = str(_get("opt_metric", "sharpe"))
        try:
            min_presence = float(_get("min_presence_pct", 50.0))
        except (ValueError, TypeError):
            min_presence = 50.0
        try:
            n_jobs = int(float(_get("n_jobs", 0)))
        except (ValueError, TypeError):
            n_jobs = 0

        def _int(name):
            v = _get(name)
            try:
                return int(v) if v not in (None, "") else None
            except (ValueError, TypeError):
                return None
        start, end = _int("start"), _int("end")

        if _mm_opt_state["running"]:
            return jsonify({"status": "already running",
                            "progress": _mm_opt_state["progress"]}), 409

        def _run():
            with _mm_opt_lock:
                _mm_opt_state["running"] = True
                _mm_opt_state["progress"] = {"done": 0, "total": 0, "phase": "grid"}
                _mm_opt_state["result"] = None
            try:
                res = optimize_mm_backtest(
                    db, symbol, start, end, base=base, opt_metric=opt_metric,
                    min_presence_pct=min_presence,
                    progress=_mm_opt_state["progress"],
                    progress_lock=_mm_opt_lock, n_jobs=n_jobs)
                _mm_opt_state["result"] = res
                logger.info("[MMOptimize] %s: %d combos, best=%s",
                            symbol, res.get("tested_combos", 0),
                            res["best"]["score"] if res.get("best") else None)
            except Exception:
                logger.exception("mm optimize failed")
                _mm_opt_state["result"] = {"error": "optimization failed"}
            finally:
                with _mm_opt_lock:
                    _mm_opt_state["running"] = False

        threading.Thread(target=_run, daemon=True, name="mm-optimize").start()
        return jsonify({"status": "started"})

    @app.route("/api/mm/optimize/status")
    def api_mm_optimize_status():
        return jsonify({"running": _mm_opt_state["running"],
                        "progress": _mm_opt_state["progress"],
                        "result": _mm_opt_state["result"]})

    # ──────────────────────────────────────────────────────────────────────
    #  Options arbitrage (آربیتراژ اختيار معامله)
    # ──────────────────────────────────────────────────────────────────────

    def _opt_params_from(getter):
        from options_backtest import OptionsParams

        def _f(name, default):
            v = getter(name, None)
            try:
                return float(v) if v not in (None, "") else default
            except (ValueError, TypeError):
                return default

        def _i(name, default):
            return int(_f(name, default))

        def _b(name, default):
            v = getter(name, None)
            if v in (None, ""):
                return default
            return str(v) == "1" or str(v).lower() == "true"

        return OptionsParams(
            capital=_f("capital", 100_000_000_000.0),
            max_capital_per_trade=_f("max_capital_per_trade", 10_000_000_000.0),
            annual_rate=_f("annual_rate", 0.30),
            min_edge_ann_pct=_f("min_edge_ann_pct", 5.0),
            do_conversion=_b("do_conversion", True),
            do_reversal=_b("do_reversal", False),
            do_box=_b("do_box", True),
            allow_short=_b("allow_short", False),
            opt_fee=_f("opt_fee", 0.0005),
            stock_fee=_f("stock_fee", 0.0037),
            exercise_fee=_f("exercise_fee", 0.0005),
            step_secs=_i("step_secs", 60),
            quote_max_age_secs=_i("quote_max_age_secs", 600),
            min_days_to_expiry=_i("min_days_to_expiry", 1),
        )

    @app.route("/api/opt/underlyings")
    def api_opt_underlyings():
        """Underlyings that have option chains, with chain + OB-coverage counts."""
        try:
            rows = db.get_option_underlyings()
        except Exception as e:
            logger.exception("opt underlyings failed")
            return jsonify({"error": str(e)}), 500
        for r in rows:
            try:
                r["ob_days"] = len(db.get_ob_dates(r["underlying"]))
            except Exception:
                r["ob_days"] = 0
        return jsonify({"underlyings": rows, "count": len(rows)})

    @app.route("/api/opt/backtest")
    def api_opt_backtest():
        from options_backtest import run_options_backtest
        underlying = (request.args.get("underlying") or "").strip()
        if not underlying:
            return jsonify({"error": "underlying required"}), 400

        def _int(name):
            v = request.args.get(name, "")
            return int(v) if v else None

        params = _opt_params_from(request.args.get)
        try:
            result = run_options_backtest(db, underlying, _int("start"),
                                          _int("end"), params)
        except Exception as e:
            logger.exception("opt backtest failed")
            return jsonify({"error": str(e)}), 500
        return jsonify(result)

    @app.route("/api/opt/live")
    def api_opt_live():
        """اسکنِ لحظه‌ای آربیتراژِ آپشن با قیمت‌های زنده از TSETMC BestLimits."""
        from options_backtest import scan_options_live
        from data_fetcher import TSETMCFetcher
        underlying = (request.args.get("underlying") or "").strip()
        if not underlying:
            return jsonify({"error": "underlying required"}), 400
        params = _opt_params_from(request.args.get)
        try:
            result = scan_options_live(db, TSETMCFetcher(), underlying, params)
        except Exception as e:
            logger.exception("opt live scan failed")
            return jsonify({"error": str(e)}), 500
        return jsonify(result)

    @app.route("/api/opt/status")
    def api_opt_status():
        """Chain stats + data coverage for the data-management panel."""
        try:
            rows = db.get_option_underlyings()
        except Exception as e:
            logger.exception("opt status failed")
            return jsonify({"error": str(e)}), 500
        try:
            instr = {r["symbol"]: (r.get("ins_code") or "").strip()
                     for r in db.get_instruments()}
        except Exception:
            instr = {}
        result = []
        for r in rows:
            u = r["underlying"]
            try:
                und_ob = len(db.get_ob_dates(u))
            except Exception:
                und_ob = 0
            try:
                chain = db.get_option_series(underlying=u)
                opt_ob_days = sum(
                    len(db.get_ob_dates(o["symbol"])) for o in chain
                    if (o.get("ins_code") or "").strip())
                active_n = sum(1 for o in chain if o.get("active"))
            except Exception:
                opt_ob_days = 0; active_n = 0; chain = []
            result.append({
                "underlying": u,
                "n": r["n"],
                "watched": int(r.get("watched") or 0),
                "active": active_n,
                "has_ins_code": 1 if instr.get(u) else 0,
                "und_ob_days": und_ob,
                "opt_ob_days": opt_ob_days,
            })
        return jsonify({"underlyings": result, "count": len(result)})

    @app.route("/api/opt/discover", methods=["POST"])
    def api_opt_discover():
        """Discover option contracts from TSETMC and save to DB.
        Body JSON: {"underlyings": ["فولاد", "اهرم"]}  (empty = all listed)"""
        from data_fetcher import TSETMCFetcher, _normalize, classify_instrument
        from datetime import date as _date
        body = request.get_json(silent=True) or {}
        underlyings = [s.strip() for s in (body.get("underlyings") or []) if s.strip()]
        fetcher = TSETMCFetcher()
        today = int(_date.today().strftime("%Y%m%d"))
        try:
            rows = fetcher.discover_options(underlyings if underlyings else None)
        except Exception as e:
            logger.exception("discover_options failed")
            return jsonify({"error": str(e)}), 500
        if not rows:
            return jsonify({"error": "هیچ قراردادی کشف نشد — شبکه یا endpoint؟"}), 404
        norm_set = {_normalize(u) for u in underlyings} if underlyings else set()
        for r in rows:
            r["updated"] = today
            if norm_set and r.get("underlying") in norm_set:
                r["watch"] = 1
        n = db.upsert_option_series(rows)
        unds_found = sorted({r["underlying"] for r in rows if r.get("underlying")})
        # Resolve ins_codes for requested (or all discovered) underlyings
        resolve_list = underlyings if underlyings else unds_found[:10]
        resolved = []
        for u in resolve_list:
            un = _normalize(u)
            try:
                hits = fetcher.search_instrument(u)
            except Exception:
                continue
            match = next((h for h in hits if _normalize(h.get("symbol", "")) == un), None)
            if not match or not (match.get("ins_code") or "").strip():
                continue
            nm = match.get("full_name", "")
            try:
                db.upsert_instruments([{
                    "symbol": un, "ins_code": match["ins_code"].strip(),
                    "name": nm, "type": classify_instrument(match["symbol"], nm),
                    "market": "", "watch": 1, "updated": today,
                }])
                resolved.append(un)
            except Exception:
                pass
        return jsonify({
            "discovered": n,
            "contracts": len(rows),
            "underlyings_found": len(unds_found),
            "ins_codes_resolved": len(resolved),
            "resolved": resolved,
        })

    _opt_opt_state = {"running": False, "progress": {}, "result": None}
    _opt_opt_lock = threading.Lock()

    @app.route("/api/opt/optimize", methods=["GET", "POST"])
    def api_opt_optimize():
        from options_backtest import optimize_options_backtest
        body = request.get_json(silent=True) or {}

        def _get(name, default=None):
            if name in body:
                return body[name]
            return request.args.get(name, default)

        underlying = str(_get("underlying", "") or "").strip()
        if not underlying:
            return jsonify({"error": "underlying required"}), 400
        base = _opt_params_from(_get)
        opt_metric = str(_get("opt_metric", "total_profit"))
        try:
            n_jobs = int(float(_get("n_jobs", 0)))
        except (ValueError, TypeError):
            n_jobs = 0

        def _int(name):
            v = _get(name)
            try:
                return int(v) if v not in (None, "") else None
            except (ValueError, TypeError):
                return None
        start, end = _int("start"), _int("end")

        if _opt_opt_state["running"]:
            return jsonify({"status": "already running",
                            "progress": _opt_opt_state["progress"]}), 409

        def _run():
            with _opt_opt_lock:
                _opt_opt_state["running"] = True
                _opt_opt_state["progress"] = {"done": 0, "total": 0, "phase": "grid"}
                _opt_opt_state["result"] = None
            try:
                res = optimize_options_backtest(
                    db, underlying, start, end, base=base, opt_metric=opt_metric,
                    progress=_opt_opt_state["progress"],
                    progress_lock=_opt_opt_lock, n_jobs=n_jobs)
                _opt_opt_state["result"] = res
            except Exception:
                logger.exception("opt optimize failed")
                _opt_opt_state["result"] = {"error": "optimization failed"}
            finally:
                with _opt_opt_lock:
                    _opt_opt_state["running"] = False

        threading.Thread(target=_run, daemon=True, name="opt-optimize").start()
        return jsonify({"status": "started"})

    @app.route("/api/opt/optimize/status")
    def api_opt_optimize_status():
        return jsonify({"running": _opt_opt_state["running"],
                        "progress": _opt_opt_state["progress"],
                        "result": _opt_opt_state["result"]})

    # ──────────────────────────────────────────────────────────────────────
    #  NAV-discount strategy (خرید زیر NAV و تغییر پوزیشن)
    # ──────────────────────────────────────────────────────────────────────

    def _disc_params_from(get):
        """Build DiscountParams from a getter (query-string or JSON body).

        Percent fields arrive as plain percents (0.5 = 0.5%); fees too.
        """
        from discount_backtest import DiscountParams
        d = DiscountParams()

        def _f(name, default):
            v = get(name)
            try:
                return float(v) if v not in (None, "") else default
            except (ValueError, TypeError):
                return default

        def _b(name, default):
            v = get(name)
            if v in (None, ""):
                return default
            return str(v).lower() not in ("0", "false", "no", "off")

        def _hhmmss(v, default):
            """'09:00' / '0900' / '9' -> 90000 (HHMMSS)."""
            if v in (None, ""):
                return default
            try:
                digits = str(v).strip().replace(":", "")
                hh, mm = (int(digits[:-2]), int(digits[-2:])) if len(digits) > 2 else (int(digits), 0)
                return hh * 10000 + mm * 100 if 0 <= hh <= 23 and 0 <= mm <= 59 else default
            except ValueError:
                return default

        return DiscountParams(
            initial_capital=_f("initial", d.initial_capital),
            position_pct=_f("pos", d.position_pct),
            entry_discount_pct=_f("entry", d.entry_discount_pct),
            exit_discount_pct=_f("exit", d.exit_discount_pct),
            max_hold_days=int(_f("hold", d.max_hold_days)),
            stop_loss_pct=_f("stop", d.stop_loss_pct),
            stop_mode=(str(get("stopmode") or d.stop_mode)
                       if str(get("stopmode") or d.stop_mode) in ("nav_widen", "nav_level", "price")
                       else d.stop_mode),
            baseline_days=int(_f("base", d.baseline_days)),
            entry_mode=(str(get("entrymode") or d.entry_mode)
                        if str(get("entrymode") or d.entry_mode) in ("fund", "index", "both")
                        else d.entry_mode),
            mr_center=(str(get("mrcenter") or d.mr_center)
                       if str(get("mrcenter") or d.mr_center) in ("off", "zero", "category", "self")
                       else d.mr_center),
            mr_window_days=max(5, int(_f("mrwin", d.mr_window_days))),
            mr_min_score=_f("mrmin", d.mr_min_score),
            mr_horizon_days=max(1, int(_f("mrhor", d.mr_horizon_days))),
            fill_mode=(str(get("fillmode") or d.fill_mode) if str(get("fillmode") or d.fill_mode) in ("best", "hold") else "off"),
            fill_switch_pct=max(0.0, _f("fillswitch", d.fill_switch_pct)),
            fill_min_hold_min=max(0, int(_f("fillminhold", d.fill_min_hold_min))),
            fill_quote_age_min=max(1, int(_f("fillage", d.fill_quote_age_min))),
            fill_max_rel_pct=_f("fillmax", d.fill_max_rel_pct),
            fill_exit_rel_pct=_f("fillexit", d.fill_exit_rel_pct),
            crash_drop_pct=max(0.0, _f("crashdrop", d.crash_drop_pct)),
            rally_rise_pct=max(0.0, _f("rallyrise", d.rally_rise_pct)),
            crash_window_min=max(1, int(_f("crashwin", d.crash_window_min))),
            crash_cooldown_min=max(0, int(_f("crashcool", d.crash_cooldown_min))),
            crash_scope=("all" if str(get("crashscope") or d.crash_scope) == "all" else "category"),
            session_mode=("fixed" if str(get("smode") or d.session_mode) == "fixed" else "auto"),
            session_start=_hhmmss(get("sstart"), d.session_start),
            session_end=_hhmmss(get("send"), d.session_end),
            index_min_share=min(1.0, max(0.05, _f("imin", d.index_min_share * 100) / 100.0)),
            mr_lag=max(1, int(_f("mrlag", d.mr_lag))),
            index_entry_pct=_f("ientry", d.index_entry_pct),
            index_exit_pct=_f("iexit", d.index_exit_pct),
            half_spread_pct=_f("spread", d.half_spread_pct),
            participation_pct=_f("part", d.participation_pct),
            participation_basis=("day" if str(get("partbasis") or d.participation_basis) == "day" else "sofar"),
            dataset=(str(get("ds") or d.dataset) if str(get("ds") or d.dataset) in ("tse", "hybrid") else "dump"),
            tse_grid_sec=max(30, min(3600, int(_f("grid", d.tse_grid_sec)))),
            stray_pct=max(0.0, _f("straypct", d.stray_pct)),
            stray_latency_s=max(0, int(_f("straylat", d.stray_latency_s))),
            exec_delay_snaps=max(0, min(20, int(_f("delay", d.exec_delay_snaps)))),
            require_fresh=_b("fresh", d.require_fresh),
            max_nav_age_days=int(_f("navage", d.max_nav_age_days)),
            max_nav_age_min=max(0, int(_f("navmin", d.max_nav_age_min))),
            buy_fee=_f("buyfee", d.buy_fee * 100) / 100.0,
            sell_fee=_f("sellfee", d.sell_fee * 100) / 100.0,
        )

    def _disc_sel(get):
        """(cats, symbols, start, end) from a getter."""
        cats = [c for c in str(get("cats") or "").split(",") if c.strip()]
        syms = [c for c in str(get("symbols") or "").split(",") if c.strip()]

        def _int(name):
            v = get(name)
            try:
                return int(v) if v not in (None, "") else None
            except (ValueError, TypeError):
                return None
        return cats, syms, _int("start"), _int("end")

    @app.route("/api/disc/categories")
    def api_disc_categories():
        """Fund counts per category + date coverage of the intraday-NAV table."""
        from discount_backtest import CATEGORIES
        if not db.nav_intraday_available():
            return jsonify({"available": False, "categories": {}, "error":
                            "nav_intraday missing — run tools/import_nav_dump.py"})
        kinds = db.get_nav_symbol_category()
        if not kinds:
            # first time only: classify once and store it permanently
            try:
                import sqlite3
                from tools.import_nav_dump import classify
                conn = sqlite3.connect(db.path, timeout=60)
                try:
                    classify(conn)
                finally:
                    conn.close()
                kinds = db.get_nav_symbol_category()
            except Exception:
                logger.exception("auto-classification failed")
        names = db.get_nav_symbol_map()
        counts = {k: {"label": v, "funds": 0, "named": 0} for k, v in CATEGORIES.items()}
        for sid in db.get_nav_intraday_ids():
            k = kinds.get(sid, "other")
            counts[k]["funds"] += 1
            if sid in names:
                counts[k]["named"] += 1
        dates = db.get_nav_intraday_dates()
        return jsonify({"available": True, "categories": counts,
                        "first": dates[0] if dates else None,
                        "last": dates[-1] if dates else None, "days": len(dates)})

    @app.route("/api/disc/funds")
    def api_disc_funds():
        """Fund list with the matched ticker, category and data stats."""
        if not db.nav_intraday_available():
            return jsonify({"error": "nav_intraday missing"}), 400
        api_disc_categories()           # make sure auto-classification has run once
        return jsonify({"funds": db.get_nav_fund_table()})

    @app.route("/api/disc/fund_edit", methods=["POST"])
    def api_disc_fund_edit():
        body = request.get_json(silent=True) or {}
        try:
            sid = int(body.get("symbol_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "symbol_id required"}), 400
        cat = body.get("category")
        if cat is not None and cat not in ("fi", "equity", "gold", "other"):
            return jsonify({"error": "bad category"}), 400
        db.set_nav_fund(sid, body.get("symbol"), cat)
        return jsonify({"ok": True})

    _val_state = {"running": False, "progress": {}, "result": None}
    _val_lock = threading.Lock()
    _vol_state = {"running": False, "progress": {}, "result": None}
    _vol_lock = threading.Lock()

    @app.route("/api/disc/volume", methods=["GET", "POST"])
    def api_disc_volume():
        """Capacity study: the backtest repeated with several capitals (everything else as in the form)."""
        from discount_volume import run_volume_study
        body = request.get_json(silent=True) or {}

        def _get(name, default=None):
            return body[name] if name in body else request.args.get(name, default)

        cats, syms, start, end = _disc_sel(_get)
        base = _disc_params_from(_get)
        try:
            caps = [float(x) * 1e9 for x in str(_get("capitals", "") or "").replace("،", ",").split(",") if x.strip()]
        except ValueError:
            return jsonify({"error": "مقادیر سرمایه باید عدد (میلیارد ریال) باشند."}), 400
        if _vol_state["running"]:
            return jsonify({"status": "already running", "progress": _vol_state["progress"]}), 409

        def _run():
            with _vol_lock:
                _vol_state["running"] = True
                _vol_state["progress"] = {"phase": "شروع", "done": 0, "total": 0}
                _vol_state["result"] = None
            try:
                _vol_state["result"] = run_volume_study(db, cats, syms, start, end, base, caps or None,
                                                        _vol_state["progress"])
            except ValueError as e:
                _vol_state["result"] = {"error": str(e)}
            except Exception:
                logger.exception("volume study failed")
                _vol_state["result"] = {"error": "volume study failed"}
            finally:
                with _vol_lock:
                    _vol_state["running"] = False

        threading.Thread(target=_run, daemon=True, name="disc-volume").start()
        return jsonify({"status": "started"})

    _sig_state = {"running": False, "progress": {}, "result": None}
    _sig_lock = threading.Lock()

    @app.route("/api/disc/signal", methods=["GET", "POST"])
    def api_disc_signal():
        """Signal study: does the bubble (raw / vs own norm / its change) predict the funds' relative returns?"""
        from discount_signal import run_signal_study
        body = request.get_json(silent=True) or {}

        def _get(name, default=None):
            return body[name] if name in body else request.args.get(name, default)

        cats, syms, start, end = _disc_sel(_get)
        base = _disc_params_from(_get)
        try:
            step = max(5, min(120, int(float(_get("step_min", 30)))))
            norm_days = max(5, min(120, int(float(_get("norm_days", base.baseline_days or 20)))))
        except (TypeError, ValueError):
            step, norm_days = 30, 20
        if _sig_state["running"]:
            return jsonify({"status": "already running", "progress": _sig_state["progress"]}), 409

        def _run():
            with _sig_lock:
                _sig_state["running"] = True
                _sig_state["progress"] = {"phase": "شروع", "done": 0, "total": 0}
                _sig_state["result"] = None
            try:
                _sig_state["result"] = run_signal_study(db, cats, syms, start, end, base, _sig_state["progress"],
                                                        step_min=step, norm_days=norm_days)
            except ValueError as e:
                _sig_state["result"] = {"error": str(e)}
            except Exception:
                logger.exception("signal study failed")
                _sig_state["result"] = {"error": "signal study failed"}
            finally:
                with _sig_lock:
                    _sig_state["running"] = False

        threading.Thread(target=_run, daemon=True, name="disc-signal").start()
        return jsonify({"status": "started"})

    _stray_state = {"running": False, "progress": {}, "result": None}
    _stray_lock = threading.Lock()

    @app.route("/api/disc/stray", methods=["GET", "POST"])
    def api_disc_stray():
        """Stray orders: how often the book shows a fund far cheaper / dearer than its norm, how long it stays, and
        whether catching it (after a reaction delay) pays — replayed second by second from the TSE event stream."""
        from discount_stray import run_stray_study
        body = request.get_json(silent=True) or {}

        def _get(name, default=None):
            return body[name] if name in body else request.args.get(name, default)

        cats, syms, start, end = _disc_sel(_get)
        base = _disc_params_from(_get)
        try:
            norm_days = max(0, min(120, int(float(_get("norm_days", base.baseline_days)))))
            workers = max(0, min(64, int(float(_get("workers", 0) or 0))))
        except (TypeError, ValueError):
            norm_days, workers = 20, 0
        if _stray_state["running"]:
            return jsonify({"status": "already running", "progress": _stray_state["progress"]}), 409

        def _run():
            with _stray_lock:
                _stray_state["running"] = True
                _stray_state["progress"] = {"phase": "شروع", "done": 0, "total": 0}
                _stray_state["result"] = None
            try:
                _stray_state["result"] = run_stray_study(db, cats, syms, start, end, base, _stray_state["progress"],
                                                         norm_days=norm_days, workers=workers)
            except ValueError as e:
                _stray_state["result"] = {"error": str(e)}
            except Exception:
                logger.exception("stray-order study failed")
                _stray_state["result"] = {"error": "stray-order study failed"}
            finally:
                with _stray_lock:
                    _stray_state["running"] = False

        threading.Thread(target=_run, daemon=True, name="disc-stray").start()
        return jsonify({"status": "started"})

    @app.route("/api/disc/stray/status")
    def api_disc_stray_status():
        return jsonify({"running": _stray_state["running"], "progress": _stray_state["progress"],
                        "result": _stray_state["result"]})

    @app.route("/api/disc/signal/status")
    def api_disc_signal_status():
        return jsonify({"running": _sig_state["running"], "progress": _sig_state["progress"],
                        "result": _sig_state["result"]})

    @app.route("/api/disc/volume/status")
    def api_disc_volume_status():
        return jsonify({"running": _vol_state["running"], "progress": _vol_state["progress"],
                        "result": _vol_state["result"]})


    @app.route("/api/disc/validate", methods=["GET", "POST"])
    def api_disc_validate():
        """Run the validation suite (event study, placebo, surface, walk-forward, ...) in a thread."""
        import discount_validation as V
        body = request.get_json(silent=True) or {}

        def _get(name, default=None):
            return body[name] if name in body else request.args.get(name, default)

        cats, syms, start, end = _disc_sel(_get)
        base = _disc_params_from(_get)
        try:
            n_placebo = max(30, min(2000, int(float(_get("n_perm", _get("n_placebo", 300))))))
            max_sec = max(10.0, min(600.0, float(_get("max_seconds", 60))))
        except (TypeError, ValueError):
            n_placebo, max_sec = 300, 60.0
        if _val_state["running"]:
            return jsonify({"status": "already running", "progress": _val_state["progress"]}), 409

        def _run():
            with _val_lock:
                _val_state["running"] = True
                _val_state["progress"] = {"phase": "شروع", "done": 0, "total": 0}
                _val_state["result"] = None
            try:
                _val_state["result"] = V.run_validation(db, cats, syms, start, end, base, n_placebo,
                                                        max_sec, _val_state["progress"])
            except ValueError as e:
                _val_state["result"] = {"error": str(e)}
            except Exception:
                logger.exception("validation failed")
                _val_state["result"] = {"error": "validation failed"}
            finally:
                with _val_lock:
                    _val_state["running"] = False

        threading.Thread(target=_run, daemon=True, name="disc-validate").start()
        return jsonify({"status": "started"})

    @app.route("/api/disc/validate/status")
    def api_disc_validate_status():
        return jsonify({"running": _val_state["running"], "progress": _val_state["progress"],
                        "result": _val_state["result"]})

    @app.route("/api/disc/selftest")
    def api_disc_selftest():
        """Known-answer / causality / accounting checks of the simulator itself."""
        import discount_validation as V
        try:
            return jsonify(V.self_test())
        except Exception as e:
            logger.exception("selftest failed")
            return jsonify({"error": str(e)}), 500

    _disc_last: dict = {}                       # latest results, kept in memory for "send results for analysis"

    @app.route("/api/disc/backtest")
    def api_disc_backtest():
        from discount_backtest import run_discount_backtest
        cats, syms, start, end = _disc_sel(request.args.get)
        try:
            res = run_discount_backtest(db, cats, syms, start, end,
                                        _disc_params_from(request.args.get))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.exception("disc backtest failed")
            return jsonify({"error": str(e)}), 500
        _disc_last["backtest"] = res
        _disc_last.pop("verify", None)          # a verification belongs to the backtest it checked
        return jsonify(res)

    @app.route("/api/disc/bubble")
    def api_disc_bubble():
        """Intraday bubble series (per fund + simple-average index) for the chart."""
        from discount_backtest import bubble_series
        cats, syms, start, end = _disc_sel(request.args.get)
        show = [c for c in str(request.args.get("show") or "").split(",") if c.strip()]
        try:
            return jsonify(bubble_series(db, cats, syms, start, end, show,
                                         params=_disc_params_from(request.args.get)))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.exception("disc bubble failed")
            return jsonify({"error": str(e)}), 500

    @app.route("/api/disc/stats")
    def api_disc_stats():
        from discount_backtest import discount_stats
        cats, syms, start, end = _disc_sel(request.args.get)
        try:
            res = discount_stats(db, cats, syms, start, end,
                                 _disc_params_from(request.args.get))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.exception("disc stats failed")
            return jsonify({"error": str(e)}), 500
        _disc_last["stats"] = res
        return jsonify(res)

    _disc_opt_state = {"running": False, "progress": {}, "result": None}
    _disc_opt_lock = threading.Lock()

    _disc_test_state = {"running": False, "progress": {}, "result": None}

    @app.route("/api/disc/fulltest", methods=["POST"])
    def api_disc_fulltest():
        """Run the end-to-end suite (synthetic world) in the background."""
        if _disc_test_state["running"]:
            return jsonify({"status": "already running"}), 409

        _disc_test_state.update(running=True, progress={"phase": "start"}, result=None)

        def _run():
            from discount_fulltest import run_all
            try:
                _disc_test_state["result"] = run_all(ui=False, progress=_disc_test_state["progress"])
            except Exception as e:
                logger.exception("fulltest failed")
                _disc_test_state["result"] = {"error": f"{type(e).__name__}: {e}"}
            finally:
                _disc_test_state["running"] = False
        threading.Thread(target=_run, daemon=True, name="disc-fulltest").start()
        return jsonify({"status": "started"})

    @app.route("/api/disc/fulltest/status")
    def api_disc_fulltest_status():
        return jsonify({"running": _disc_test_state["running"], "progress": _disc_test_state["progress"],
                        "result": _disc_test_state["result"]})

    # ── TSE tick + order-book collection for the gold funds (see tse_gold.py) ─────────────────────
    _tse_state = {"running": False, "progress": {}, "stop": None, "last": None}
    _tse_lock = threading.Lock()

    def _tse_range(get):
        def _i(name):
            v = get(name)
            try:
                return int(v) if v not in (None, "") else None
            except (TypeError, ValueError):
                return None
        return _i("start"), _i("end")

    @app.route("/api/tse/coverage")
    def api_tse_coverage():
        import tse_gold as G
        start, end = _tse_range(request.args.get)
        try:
            rows = G.coverage(db, start, end)
        except Exception as e:
            logger.exception("tse coverage failed")
            return jsonify({"error": str(e)}), 500
        todo = sum(max(0, r["dump_days"] - r["trades_days"]) + max(0, r["dump_days"] - r["book_days"])
                   for r in rows if r["ins_code"])
        return jsonify({"funds": rows, "todo": todo, "running": _tse_state["running"],
                        "progress": _tse_state["progress"], "last": _tse_state["last"]})

    @app.route("/api/tse/ins", methods=["POST"])
    def api_tse_ins():
        """Set (manual) or re-discover (auto) the TSE instrument code of one gold fund."""
        import tse_gold as G
        body = request.get_json(silent=True) or {}
        try:
            sid = int(body.get("symbol_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "symbol_id"}), 400
        fund = next((f for f in G.gold_funds(db) if f["symbol_id"] == sid), None)
        if fund is None:
            return jsonify({"error": "این صندوق در فهرست صندوق‌های طلا نیست"}), 404
        code = str(body.get("ins_code") or "").strip()
        if code:
            G.set_ins(db, sid, fund["symbol"], code, str(body.get("tse_name") or ""), "manual")
            return jsonify({"ok": True, "ins_code": code, "source": "manual"})
        from data_fetcher import TSETMCFetcher
        code, name = G.find_ins_code(TSETMCFetcher(), fund["symbol"])
        G.set_ins(db, sid, fund["symbol"], code, name, "auto" if code else "notfound")
        return jsonify({"ok": bool(code), "ins_code": code, "tse_name": name})

    @app.route("/api/tse/collect", methods=["POST"])
    def api_tse_collect():
        import tse_gold as G
        from data_fetcher import TSETMCFetcher
        body = request.get_json(silent=True) or {}
        start, end = _tse_range(body.get)
        ids = [int(x) for x in (body.get("symbol_ids") or []) if str(x).strip().lstrip("-").isdigit()] or None
        kinds = tuple(k for k in (body.get("kinds") or G.KINDS) if k in G.KINDS) or G.KINDS
        try:
            workers = max(1, min(8, int(body.get("workers") or 3)))
        except (TypeError, ValueError):
            workers = 3
        with _tse_lock:
            if _tse_state["running"]:
                return jsonify({"status": "already running", "progress": _tse_state["progress"]}), 409
            _tse_state["running"] = True
            _tse_state["stop"] = threading.Event()
            _tse_state["progress"] = {"done": 0, "total": 0, "current": "شروع ..."}

        def _run():
            try:
                _tse_state["last"] = G.collect(db, TSETMCFetcher(), ids, start, end, kinds, workers,
                                               _tse_state["progress"], _tse_state["stop"], _tse_lock)
            except Exception as e:
                logger.exception("tse collection failed")
                _tse_state["last"] = {"error": f"{type(e).__name__}: {e}"}
            finally:
                _tse_state["running"] = False
        threading.Thread(target=_run, daemon=True, name="tse-collect").start()
        return jsonify({"status": "started"})

    @app.route("/api/tse/collect/stop", methods=["POST"])
    def api_tse_collect_stop():
        ev = _tse_state.get("stop")
        if ev is not None:
            ev.set()
        return jsonify({"ok": True})

    @app.route("/api/tse/collect/status")
    def api_tse_collect_status():
        return jsonify({"running": _tse_state["running"], "progress": _tse_state["progress"],
                        "last": _tse_state["last"]})

    @app.route("/api/disc/verify", methods=["GET", "POST"])
    def api_disc_verify():
        """Independent verification of the latest backtest against the raw data (verify_independent.py shares no
        code with the engine)."""
        import verify_independent as VI
        res = _disc_last.get("backtest")
        if not res or (isinstance(res, dict) and res.get("error")):
            return jsonify({"error": "ابتدا یک بک‌تست اجرا کنید."}), 400
        try:
            rep = VI.verify(str(db.path), json.loads(json.dumps(res, default=str)))
        except Exception as e:
            logger.exception("verify failed")
            return jsonify({"error": str(e)}), 500
        _disc_last["verify"] = rep
        return jsonify(rep)

    @app.route("/api/disc/push_results", methods=["POST"])
    def api_disc_push_results():
        """Save the latest backtest / optimizer / validation / stats results next to the app and push them to the
        ``analysis-results`` git branch (without touching the working tree) so they can be analysed."""
        from pathlib import Path
        import result_export as X
        root = Path(__file__).resolve().parent
        state = {"backtest": _disc_last.get("backtest"), "stats": _disc_last.get("stats"),
                 "study": _disc_opt_state.get("result"), "validation": _val_state.get("result"),
                 "verify": _disc_last.get("verify"), "signal": _sig_state.get("result"),
                 "stray": _stray_state.get("result")}
        state = {k: v for k, v in state.items() if v and not (isinstance(v, dict) and v.get("error"))}
        if not state:
            return jsonify({"ok": False, "message": "هنوز نتیجه‌ای نیست: ابتدا بک‌تست یا بهینه‌سازی را اجرا کنید."}), 400
        files = X.build_files(state, X.code_version(root))
        local = X.save_local(files, root)
        res = X.push_files(root, files)
        res["sent"] = sorted(state)
        res["local_dir"] = str(local)
        res["bytes"] = sum(len(v) for v in files.values())
        return jsonify(res), (200 if res.get("ok") else 502)

    @app.route("/api/disc/trade_moment")
    def api_disc_trade_moment():
        """Order book + every fund's bubble at a backtest trade's instant (hover in the trades table)."""
        from discount_inspect import trade_moment
        try:
            cats = [c for c in (request.args.get("cats") or "").split(",") if c]
            syms = [x for x in (request.args.get("symbols") or "").split(",") if x]
            try:                                   # the backtest's own parameters (dataset, NAV rules, norm window)
                params = json.loads(request.args.get("params") or "{}")
            except ValueError:
                params = {}
            res = trade_moment(db, cats or None, syms or None, request.args.get("focus", ""),
                               int(request.args.get("date")), int(request.args.get("time")),
                               float(request.args.get("base", 0) or 0), params if isinstance(params, dict) else None)
            return jsonify(res)
        except Exception as e:
            logger.exception("trade_moment failed")
            return jsonify({"error": str(e)}), 400

    @app.route("/api/disc/study_space")
    def api_disc_study_space():
        from discount_study import space_info
        return jsonify(space_info())

    @app.route("/api/disc/optimize", methods=["GET", "POST"])
    def api_disc_optimize():
        from discount_backtest import optimize_discount
        from discount_study import run_study, clean_space
        body = request.get_json(silent=True) or {}

        def _get(name, default=None):
            return body[name] if name in body else request.args.get(name, default)

        cats, syms, start, end = _disc_sel(_get)
        base = _disc_params_from(_get)
        metric = str(_get("opt_metric", "portfolio_return_pct"))
        mode = str(_get("mode", "study"))

        def _num(name, default, lo, hi, cast=float):
            try:
                return min(hi, max(lo, cast(float(_get(name, default)))))
            except (ValueError, TypeError):
                return default
        min_trades = _num("min_trades", 30, 1, 100000, int)
        test_frac = _num("test_frac", 0.3, 0.1, 0.6)

        if _disc_opt_state["running"]:
            return jsonify({"status": "already running",
                            "progress": _disc_opt_state["progress"]}), 409

        space = clean_space(_get("space") if isinstance(_get("space"), dict) else None)
        n_samples = _num("n_samples", 400, 20, 200000, int)
        blocks = _num("blocks", 6, 4, 12, int)
        max_seconds = _num("max_seconds", 300, 20, 7 * 86400)
        max_universes = _num("max_universes", 20, 1, 2000, int)
        if mode == "study" and body:
            try:                                   # so tools/run_study.py can repeat it headless (bigger, longer)
                from pathlib import Path as _P
                d = _P(__file__).resolve().parent / "analysis_results"
                d.mkdir(exist_ok=True)
                (d / "last_study_request.json").write_text(json.dumps(body, ensure_ascii=False, indent=1),
                                                           encoding="utf-8")
            except Exception:
                pass
        objective = str(_get("objective", "robust"))
        seed = _num("seed", 7, 0, 10**6, int)
        workers = _num("workers", 0, 0, 64, int) or None      # 0 = automatic (every core)

        with _disc_opt_lock:                       # set BEFORE the thread starts so the first poll cannot miss it
            _disc_opt_state["running"] = True
            _disc_opt_state["progress"] = {"done": 0, "total": 0, "phase": "setup"}
            _disc_opt_state["result"] = None

        def _run():
            try:
                if mode == "grid":
                    res = optimize_discount(
                        db, cats, syms, start, end, base=base, opt_metric=metric,
                        min_trades=min_trades, test_frac=test_frac,
                        progress=_disc_opt_state["progress"], progress_lock=_disc_opt_lock)
                    res["mode"] = "grid"
                else:
                    res = run_study(
                        db, cats, syms, start, end, base=base, space=space, n_samples=n_samples,
                        blocks=blocks, test_frac=test_frac, objective=objective, min_trades=min_trades,
                        max_seconds=max_seconds, max_universes=max_universes, seed=seed,
                        progress=_disc_opt_state["progress"], progress_lock=_disc_opt_lock, workers=workers)
                    res["mode"] = "study"
                _disc_opt_state["result"] = res
            except ValueError as e:
                _disc_opt_state["result"] = {"error": str(e)}
            except Exception as e:
                logger.exception("disc optimize failed")
                import traceback
                tb = traceback.extract_tb(e.__traceback__)[-1]
                _disc_opt_state["result"] = {"error": f"بهینه‌سازی با خطا متوقف شد: {type(e).__name__}: {e} "
                                                      f"(در {tb.filename.split('/')[-1].split(chr(92))[-1]}:{tb.lineno})"}
            finally:
                with _disc_opt_lock:
                    _disc_opt_state["running"] = False

        threading.Thread(target=_run, daemon=True, name="disc-optimize").start()
        return jsonify({"status": "started"})

    @app.route("/api/disc/optimize/status")
    def api_disc_optimize_status():
        return jsonify({"running": _disc_opt_state["running"],
                        "progress": _disc_opt_state["progress"],
                        "result": _disc_opt_state["result"]})

    # ──────────────────────────────────────────────────────────────────────
    #  Data coverage + on-demand collection (funds + اخزا)
    # ──────────────────────────────────────────────────────────────────────

    def _coverage_rows(kind: str, cov: dict) -> list[dict]:
        """Build coverage rows for *kind* ("funds" | "bonds")."""
        if kind == "bonds":
            try:
                series = db.get_bond_series(active_only=False)
            except Exception:
                series = []
            entries = [{"symbol": s.get("symbol", ""),
                        "name": s.get("name", s.get("symbol", "")),
                        "ins_code": (s.get("ins_code") or "").strip(),
                        "maturity_date": s.get("maturity_date", 0),
                        "active": bool(s.get("active", 1))}
                       for s in series]
        else:
            from config import FIXED_INCOME_ETFS
            entries = [{"symbol": f.get("symbol", ""),
                        "name": f.get("name", f.get("symbol", "")),
                        "ins_code": (f.get("ins_code") or "").strip(),
                        "maturity_date": 0, "active": True}
                       for f in FIXED_INCOME_ETFS]

        rows = []
        for e in entries:
            c = cov.get(e["symbol"], {})
            rows.append({**e,
                         "daily":     c.get("daily"),
                         "ticks":     c.get("ticks"),
                         "ob":        c.get("ob"),
                         "snapshots": c.get("snapshots"),
                         "client":    c.get("client")})
        return rows

    @app.route("/api/data_coverage")
    def api_data_coverage():
        """Per-symbol data completeness for funds and اخزا.

        Returns {today, funds:[…], bonds:[…]} where each row carries the
        symbol's coverage of every time-series table (daily/ticks/ob/snapshots).
        """
        cov = db.coverage_summary()
        today_int = int(datetime.now().strftime("%Y%m%d"))
        return jsonify({
            "today": today_int,
            "funds": _coverage_rows("funds", cov),
            "bonds": _coverage_rows("bonds", cov),
        })

    # Guard + progress state for on-demand collection (network-heavy).
    _collect_state = {"running": False, "progress": {}, "last": None}
    _collect_lock = threading.Lock()

    @app.route("/api/collect", methods=["POST"])
    def api_collect():
        """Collect history for selected symbols (funds or اخزا).

        JSON body:
          type      – "funds" | "bonds"  (default "funds")
          symbols   – list of symbols to collect (required; [] = all of type)
          days      – recent trading days of tick/OB (default 30)
          daily     – days of daily OHLCV (default 365)
          full      – force full daily re-download (default false)
          no_ob / no_intraday – skip those passes
          async     – run in background, return immediately (default true)
        """
        from collector import collect_history
        from data_fetcher import TSETMCFetcher

        body = request.get_json(silent=True) or {}
        kind = body.get("type", "funds")
        wanted = set(body.get("symbols") or [])

        # Resolve targets (symbol + ins_code) for the requested type.
        rows = _coverage_rows(kind, {})
        targets = [{"symbol": r["symbol"], "ins_code": r["ins_code"]}
                   for r in rows
                   if r["ins_code"] and (not wanted or r["symbol"] in wanted)]

        if not targets:
            return jsonify({"error": "no collectable symbols "
                            "(need a discovered ins_code)"}), 400

        kwargs = dict(
            force_full=bool(body.get("full", False)),
            daily_days=int(body.get("daily", 365) or 365),
            intraday_days=int(body.get("days", 30) or 30),
            fetch_intraday=not body.get("no_intraday", False),
            fetch_ob=not body.get("no_ob", False),
            workers=int(body.get("workers", 0)) or None,
        )

        if _collect_state["running"]:
            return jsonify({"status": "already running",
                            "progress": _collect_state["progress"]}), 409

        def _run():
            with _collect_lock:
                _collect_state["running"] = True
                _collect_state["progress"] = {"done": 0, "total": len(targets),
                                              "current": ""}
            try:
                fetcher = TSETMCFetcher()
                summary = collect_history(
                    db, fetcher, targets,
                    progress=_collect_state["progress"],
                    progress_lock=_collect_lock, **kwargs)
                summary["type"] = kind
                _collect_state["last"] = summary
                logger.info("Collection done (%s): %s", kind, summary)
            except Exception:
                logger.exception("collection failed")
            finally:
                with _collect_lock:
                    _collect_state["running"] = False

        if body.get("async", True):
            threading.Thread(target=_run, daemon=True, name="collect").start()
            return jsonify({"status": "started", "type": kind,
                            "count": len(targets)})

        # Synchronous
        try:
            fetcher = TSETMCFetcher()
            summary = collect_history(db, fetcher, targets, **kwargs)
            summary["type"] = kind
            _collect_state["last"] = summary
            return jsonify({"status": "done", **summary})
        except Exception as e:
            logger.exception("collection failed")
            return jsonify({"error": str(e)}), 500

    @app.route("/api/collect/status")
    def api_collect_status():
        return jsonify({"running": _collect_state["running"],
                        "progress": _collect_state["progress"],
                        "last": _collect_state["last"]})

    @app.route("/api/stream")
    def api_stream():
        """Server-Sent Events endpoint for real-time scan updates."""
        q: queue.Queue = queue.Queue(maxsize=20)
        with _sse_lock:
            _sse_queues.append(q)
        logger.debug("SSE client connected (%d total)", len(_sse_queues))

        def generate():
            # Send a heartbeat immediately so the browser doesn't time out
            yield "data: {\"type\":\"connected\"}\n\n"
            try:
                while True:
                    try:
                        payload = q.get(timeout=25)
                        yield f"data: {payload}\n\n"
                    except queue.Empty:
                        # Heartbeat to keep connection alive
                        yield ": heartbeat\n\n"
            except GeneratorExit:
                pass
            finally:
                with _sse_lock:
                    try:
                        _sse_queues.remove(q)
                    except ValueError:
                        pass
                logger.debug("SSE client disconnected (%d remaining)",
                             len(_sse_queues))

        return Response(
            generate(),
            content_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.route("/api/scan", methods=["POST"])
    def api_scan():
        """Trigger an immediate manual scan (runs in background thread)."""
        if scan_callback:
            threading.Thread(target=scan_callback, daemon=True).start()
            return jsonify({"status": "scan started"})
        return jsonify({"status": "no scanner configured"}), 503

    return app


def run_server(db, host: str = "127.0.0.1", port: int = 5000,
               scan_callback=None):
    """Start Flask in a daemon thread.  Returns the app object.  Only this computer can reach it unless ``host`` says
    otherwise: there is no login."""
    app = create_app(db, scan_callback)

    def _run():
        import logging as _log
        # Suppress Flask/Werkzeug request logs (clutters the console)
        _log.getLogger("werkzeug").setLevel(_log.WARNING)
        app.run(host=host, port=port, threaded=True, use_reloader=False)

    t = threading.Thread(target=_run, daemon=True, name="flask")
    t.start()
    logger.info("Web UI started at http://localhost:%d", port)
    return app
