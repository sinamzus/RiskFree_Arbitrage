"""Backtest: buy ETFs trading BELOW NAV, hold, exit when the discount closes.

Idea
----
When an exchange-traded fund trades below its NAV, buy it on the secondary
market (no creation/redemption) and later change position — sell — once the
price has moved back toward NAV, a time limit is hit, or a stop-loss triggers.

Data
----
``nav_intraday`` (imported from the PostgreSQL dump by
``tools/import_nav_dump.py``): ~16 snapshots per fund per day with the NAV that
was *visible at that moment*, the last traded price and the cumulative day
volume.  Because the NAV is the one on screen at the snapshot, the signal has no
look-ahead: at every snapshot we only use that row.

Honest P&L
----------
Profit is ALWAYS computed from traded prices, never from NAV:

* buy  at  last · (1 + half_spread)      (assumed spread — no order book here)
* sell at  last · (1 − half_spread)
* fees:    0.12% on the buy and 0.12% on the sell (DiscountParams.buy_fee / sell_fee, editable in the UI)
* size:    position_pct % of the CURRENT capital (cash + cost of open positions),
           limited by cash, and by participation% of that day's total volume
* a quote is only used when the cumulative volume grew since the previous
  snapshot (``require_fresh``) so a stale "last" price never fills an order.

NAV only decides *when* to trade.  For gold / equity funds the published NAV can
be stale (the underlying moved after it was computed), so a "discount" may just
be market movement; ``max_nav_age_days`` and the per-fund NAV-age statistics in
``discount_stats`` exist to expose that.

Rules (all parameters)
----------------------
"fair value" F = NAV · (1 + baseline), where baseline is THIS fund's own typical
discount/premium (median of its end-of-day price/NAV−1 over the previous
``baseline_days`` trading days — past data only).  A fund that always trades 3 %
below NAV therefore only signals when it is cheaper than its own norm, and a fund
with a permanent +2 % premium can still signal on dips.  ``baseline_days = 0``
turns this off (F = NAV).

Bubble index B(t) = simple average, over the active funds, of each fund's current bubble
last/F − 1 (so each fund's own permanent premium/discount is already removed; with
baseline_days = 0 it is the raw price/NAV − 1).  Only data up to time t is used, funds
without a fresh quote today are ignored, and B is undefined until at least
``index_min_share`` of the funds have quoted that day.

Mean-reversion eligibility filter (optional, ``mr_center`` != "off"): a fund may be bought on a
day only if its bubble has been mean-reverting over the PREVIOUS ``mr_window_days`` trading days.
Score = expected share (0-100) of a deviation from the centre that closes within
``mr_horizon_days``, from the AR(1) coefficient of the intraday bubble series (lag ``mr_lag``
snapshots).  Centre: "zero" (raw price/NAV−1), "category" (simple average bubble of all funds
of the same category at that moment), "self" (the fund's own mean over the window).  A fund
below ``mr_min_score`` is excluded until its score recovers; open positions are not touched.

entry_mode = "fund"  (default) : the fund itself is cheap (rule below)
           = "index"           : B(t) ≤ −index_entry_pct/100  → buy EVERY active fund
           = "both"            : the fund is cheap AND B(t) ≤ −index_entry_pct/100
entry : last ≤ F·(1 − entry_discount_pct/100)              → buy   (mode "fund"/"both")
exit  : last ≥ F·(1 − exit_discount_pct/100)               → sell  ("signal"; mode "fund"/"both")
        B(t) ≥ −index_exit_pct/100                          → sell  ("signal"; mode "index")
        held ≥ max_hold_days calendar days                  → sell  ("time")
        NAV-based stop (stop_mode, stop_loss_pct = S):                 → sell  ("stop")
          nav_widen : last/F − 1 ≤ (last/F − 1 at entry) − S/100   (discount widened by S points)
          nav_level : last ≤ F·(1 − S/100)                          (discount reached S %)
          price     : bid ≤ entry_price·(1 − S/100)                 (classic price stop)
        data ends while holding                             → sell  ("end")
After any exit the same fund is not re-entered on the same calendar day.
One shared capital pool: every fund is simulated at its maximum liquidity, then all
trades are replayed in time order against a single account that starts with
``initial_capital`` and sizes each new position at ``position_pct`` % of the capital
at that moment (compounding).  If cash is short the position is scaled down (or
skipped when less than MIN_ORDER_FRAC (1/20) of the intended size is affordable).
"""

from __future__ import annotations

import bisect
import datetime as _dt
import itertools
import logging
import math
import statistics
import threading
from dataclasses import dataclass, asdict, replace

from config import BUYER_COMMISSION, SELLER_COMMISSION, SELLER_TAX

logger = logging.getLogger(__name__)

CATEGORIES = {
    "fi":     "درآمد ثابت",
    "equity": "سهامی",
    "gold":   "طلا",
    "other":  "سایر / نامشخص",
}


# --------------------------------------------------------------------------- #
#  Parameters & results                                                        #
# --------------------------------------------------------------------------- #

# The defaults are the configuration the studies settled on (TSE book on a 10-minute grid; always invested; switch
# to a fund at least 1 point cheaper against its own 20-day norm, held at least 2 days, bought only below its norm −0.3;
# a fifth of the capital per fund; no new entry/switch for 2 hours after a 1.5 % group fall).
@dataclass
class DiscountParams:
    initial_capital: float = 10_000_000_000   # rials, one shared pool
    position_pct: float = 20.0          # max % of the CURRENT capital in one position
    entry_discount_pct: float = 0.50    # buy when price ≤ NAV·(1−this/100)
    exit_discount_pct: float = 0.0      # sell when price ≥ NAV·(1−this/100); <0 = wait for premium
    max_hold_days: int = 10             # calendar days; 0 = no limit
    entry_mode: str = "fund"            # fund | index | both
    index_entry_pct: float = 0.30       # enter (index modes) when the bubble index ≤ −this %
    index_exit_pct: float = 0.0         # exit  (mode "index") when the bubble index ≥ −this %
    index_min_share: float = 0.5        # share of the funds that must have quoted today
    mr_center: str = "off"              # off | zero | category | self  (mean-reversion eligibility filter)
    mr_window_days: int = 20            # trading days of history the score is computed from
    mr_min_score: float = 50.0          # 0-100; below this the fund is not tradable that day
    mr_horizon_days: int = 5            # score = share of the gap expected to close within this
    mr_lag: int = 8                     # snapshots between the AR(1) pairs (≈ 1 hour)
    fill_mode: str = "hold"             # off | best (park idle cash in the best-ranked fund) | hold (always invested: the
                                        #   parker IS the strategy; a position is sold ONLY to switch into a better candidate)
    fill_switch_pct: float = 1.0        # hold: switch only if the candidate's bubble is this many % points below the held fund's
    fill_min_hold_min: int = 2880       # hold: a holding cannot be switched out before it was held this many minutes (0 = off)
    fill_quote_age_min: int = 90        # a fund's latest quote counts as "current" (candidate / sellable) for this many minutes
    fill_max_rel_pct: float = -0.3      # park only into a fund trading at or below its own norm + this %
    fill_exit_rel_pct: float = 0.3      # sell a parked position once it trades this % above its norm
    crash_drop_pct: float = 1.5         # 0 = off. Market-fall filter: no NEW entry while the group's average price fell ≥ this %
    crash_window_min: int = 30          # look-back (minutes) over which the group's price change is measured
    crash_cooldown_min: int = 120       # temporary stop: entries stay blocked this many minutes after the last trigger
    crash_scope: str = "category"       # category = funds of the same category | all = every selected fund
    rally_rise_pct: float = 0.0         # 0 = off. Market-rally filter: no NEW entry / switch while the group's average
                                        # price ROSE ≥ this % (same window, cooldown and group as the fall filter)
    stop_loss_pct: float = 0.0          # 0 = off; meaning depends on stop_mode
    stop_mode: str = "nav_widen"        # nav_widen | nav_level | price
    baseline_days: int = 20             # per-fund typical discount window (trading days); 0 = off
    half_spread_pct: float = 0.02       # assumed half bid-ask spread (each side)
    participation_pct: float = 10.0     # max share of the volume we can trade; 0 = unlimited
    participation_basis: str = "sofar"  # sofar = volume traded UP TO the snapshot (known then) | day = the whole day's volume (look-ahead)
    dataset: str = "tse"                # dump = the NAV dump's snapshots (price = last, assumed spread) |
                                        # tse = TSE trades + order book on a time grid (real bid/ask, depth) |
                                        # hybrid = signal from the dump's snapshots, execution against the TSE book
    tse_grid_sec: int = 600             # tse: sampling step of the book / tape (seconds)
    stray_pct: float = 0.0              # tse: 0 = off. Stray sell orders: the instants at which a fund-specific sell order
                                        # at least this % under the fund's fair price (and under the whole group) had
                                        # been in the queue for stray_latency_s seconds are added to the time grid —
                                        # the strategy sees the book there (between two grid instants) with its own rules
    stray_latency_s: int = 10           # reaction delay of the stray-order catcher (seconds)
    exec_delay_snaps: int = 0           # orders fill at the fund's N-th next fresh snapshot (same day) instead of the signal's; 0 = instantly
    require_fresh: bool = True          # only trade on snapshots where volume grew
    max_nav_age_days: int = 2           # ignore snapshots whose NAV is older than this (calendar days; -1 = off);
                                        # only used when max_nav_age_min is 0 (the minute limit is the finer rule)
    max_nav_age_min: int = 5            # ... or older than this many MINUTES (nav_date/nav_time vs the snapshot; 0 = off)
    session_mode: str = "auto"          # auto = per fund & day from the volume | fixed = clock window below
    session_start: int = 90000          # HHMMSS (Tehran) — only for session_mode "fixed"
    session_end: int = 123000
    buy_fee: float = 0.00125            # 0.125% each side (all-in broker + exchange fee for these ETFs)
    sell_fee: float = 0.00125

    def __post_init__(self):
        if self.dataset in ("tse", "hybrid"):
            self.half_spread_pct = 0.0      # every fill walks the real order book: no assumed spread anywhere


def fill_on(p: "DiscountParams") -> bool:
    """Does the portfolio parker run (idle-capital parking, or the always-invested "hold" strategy)?"""
    return p.fill_mode in ("best", "hold")


@dataclass
class Trade:
    symbol: str
    entry_date: int
    entry_time: int
    exit_date: int
    exit_time: int
    volume: int
    entry_price: float
    exit_price: float
    nav_entry: float
    nav_exit: float
    disc_entry_pct: float       # (entry_price/NAV − 1)·100, negative = discount
    disc_exit_pct: float
    buy_notional: float
    sell_notional: float
    fees: float
    net_pnl: float
    net_pct: float
    hold_days: int
    exit_reason: str            # signal | time | stop | end
    scale: float = 1.0          # share of the maximum-liquidity position actually taken
    rel_entry_pct: float = 0.0  # entry price vs the fund's own fair value (NAV·(1+baseline))
    rel_exit_pct: float = 0.0
    base_pct: float = 0.0       # the fund's typical discount used at entry (baseline, %)
    mr_score: float | None = None        # mean-reversion score of the fund at entry (None = filter off)
    idx_entry_pct: float | None = None   # bubble index at entry / exit (None = undefined)
    idx_exit_pct: float | None = None
    origin: str = "signal"               # "signal" = normal entry rule | "fill" = idle-capital parking
    spread_in: float | None = None       # share of the buy notional paid OVER the mid (half spread + book impact)
    spread_out: float | None = None      # share of the sell notional received UNDER the mid


# --------------------------------------------------------------------------- #
#  Helpers                                                                     #
# --------------------------------------------------------------------------- #

_ORD: dict[int, int] = {}
_SIM_CAPITAL = 1e15      # per-fund simulation is liquidity-limited only; sizing happens in _replay


def _ord(date_int: int) -> int:
    o = _ORD.get(date_int)
    if o is None:
        try:
            o = _dt.date(date_int // 10000, (date_int // 100) % 100,
                         date_int % 100).toordinal()
        except ValueError:
            o = 0
        _ORD[date_int] = o
    return o


def _universe(db, cats: list[str] | None, symbols: list[str] | None) -> list[tuple[int, str]]:
    """Resolve the fund selection to [(symbol_id, label)].

    cats    : subset of {fi, equity, gold, other}; None/[] = every category.
              Funds that were never classified count as "other".
    symbols : optional explicit tickers / "#id" / ids — overrides ``cats``.
    """
    if not db.nav_intraday_available():
        raise ValueError("جدول nav_intraday وجود ندارد — اول tools/import_nav_dump.py را اجرا کنید.")
    names = db.get_nav_symbol_map()
    kinds = db.get_nav_symbol_category()
    dups = db.get_nav_dup_ids()
    all_ids = db.get_nav_intraday_ids()
    ids = [i for i in all_ids if i not in dups] if not symbols else all_ids
    label = {i: names.get(i, f"#{i}") for i in all_ids}
    if symbols:
        want = {s.strip() for s in symbols if s.strip()}
        return [(i, label[i]) for i in ids if label[i] in want or str(i) in want]
    want_c = {c for c in (cats or []) if c in CATEGORIES}
    if not want_c:
        return [(i, label[i]) for i in ids]
    return [(i, label[i]) for i in ids if kinds.get(i, "other") in want_c]


def warmup_days(p: DiscountParams) -> int:
    """Trading days of history the strategy needs before it can trade at all: the per-fund baseline needs
    ``max(3, baseline_days // 3)`` days, the mean-reversion score ``max(3, N // 3)`` days (plus the N days of
    its centre for "self"). Both are computed from the same raw rows, side by side, so the larger one counts."""
    b = max(3, p.baseline_days // 3) if p.baseline_days > 0 else 0
    m = 0
    if p.mr_center != "off":
        n = max(3, int(p.mr_window_days))
        m = max(3, n // 3) + (n if p.mr_center == "self" else 0)
    return max(b, m)


def effective_start(db, sids: list[int], start: int | None, end: int | None, p: DiscountParams,
                    warm: int | None = None) -> int | None:
    """First day the strategy is fully warmed up: the requested start, or — when the data begins less than
    ``warm`` trading days before it — the trading day ``warm`` days after the first day with data. Measuring
    returns from there compares like with like: in real operation the history already exists, so the days a
    backtest spends gathering it (no trades possible, the benchmarks running) are not part of the result."""
    w = warmup_days(p) if warm is None else warm
    if w <= 0:
        return start
    dates = dataset_dates(db, sids, None, end, p)
    if len(dates) <= w:
        return start
    first_ready = dates[w]
    return first_ready if not start or start < first_ready else start


def _warmup_start(start: int | None, p: DiscountParams) -> int | None:
    """Date to start LOADING from so the per-fund baseline already has history on
    ``start`` (≈ 2 calendar days per trading day + a week of slack)."""
    need = max(p.baseline_days, (p.mr_window_days * (2 if p.mr_center == "self" else 1))
               if p.mr_center != "off" else 0)
    if not start or need <= 0:
        return start
    o = _ord(start) - (need * 2 + 7)
    try:
        d = _dt.date.fromordinal(max(o, 1))
    except ValueError:
        return start
    return d.year * 10000 + d.month * 100 + d.day


def _raw_for(db, sid: int, start: int | None, end: int | None, p: "DiscountParams"):
    """(raw rows shaped like Database.get_nav_intraday, order book or None) for the chosen dataset."""
    if p.dataset in ("tse", "hybrid"):
        # the fund's WHOLE history is prepared once (and cached in memory and on disk) and then sliced: the start
        # date varies with the warm-up the parameters need, and a cache keyed on it would rebuild the data for every
        # structural combination of the optimizer. Always read through the real database (not a study's row cache,
        # which may hold only part of the history).
        import bisect as _bs
        import tse_dataset as TD
        real = getattr(db, "_db", db)
        if p.dataset == "tse":
            raw, book = TD.load_raw(real, sid, None, None, p.tse_grid_sec)
            ex = _stray_extra(real, sid, p)
            if ex:                            # stray sell orders: their instants added to the grid
                raw, book = TD.add_instants(real, sid, raw, book, ex)
        else:
            raw, book = TD.load_hybrid(real, sid, None, None)
        raw = _feed_nav(real, sid, raw, (p.dataset, p.tse_grid_sec if p.dataset == "tse" else 0,
                                         p.stray_pct if p.dataset == "tse" else 0,
                                         p.stray_latency_s if p.dataset == "tse" and p.stray_pct > 0 else 0))
        raw, book = _unsplit(sid, raw, book)
        if start or end:
            ds = [r[0] for r in raw]
            a = _bs.bisect_left(ds, start) if start else 0
            b = _bs.bisect_right(ds, end) if end else len(raw)
            raw = raw[a:b]
        return _dedupe(raw), book
    raw = _feed_nav(db, sid, db.get_nav_intraday(sid, start, end), ("dump", start, end))
    return _dedupe(_unsplit(sid, raw, None)[0]), None


SPLITS: dict = {}           # fund -> [(first day in the new units, factor)] found at its latest load


def _unsplit(sid: int, raw: list, book):
    """Rows and book with the fund's unit splits taken out (everything in the latest units, see ``fund_splits``)."""
    import fund_splits as FS
    SPLITS[sid] = found = FS.detect(raw)
    return FS.adjust(raw, book, found)


def _stray_extra(db, sid: int, p: "DiscountParams") -> list:
    """[(date, HHMMSS)] the stray-order catcher adds to this fund's TSE grid (empty when off)."""
    if p.dataset != "tse" or p.stray_pct <= 0:
        return []
    import discount_stray as ST
    real = getattr(db, "_db", db)
    return ST.stray_instants(real, p.baseline_days, p.stray_pct, p.stray_latency_s).get(sid) or []


NAV_SOURCE: dict = {}       # fund -> statistics of the NAV source of its latest load (see nav_feed.overlay)


def _feed_nav(db, sid: int, raw: list, key: tuple) -> list:
    """The NAV known at each row's instant from the fine-grained feed (``nav_feed``) when it has the fund — it
    carries the moment every NAV was RECEIVED, so no row can show a NAV before it was known. Else the dump's."""
    import nav_feed as NF
    k = key + (len(raw), tuple(raw[0][:2]) if raw else None, tuple(raw[-1][:2]) if raw else None)
    out, st = NF.overlay(db, sid, raw, k)
    NAV_SOURCE[sid] = st
    return out


def _nav_source_info(loaded: list[dict]) -> dict:
    """Where the backtest's NAVs came from: the feed (NAV known at each instant) or the sampled dump."""
    per = []
    for l in loaded:
        st = NAV_SOURCE.get(l["sid"]) or {}
        per.append({"symbol": l.get("label"), "feed": bool(st.get("feed")), "first_report": st.get("first_report"),
                    "rows_feed": st.get("rows_feed", 0), "rows_before_feed": st.get("rows_before_feed", 0),
                    "rows_nav_changed": st.get("rows_nav_changed", 0)})
    n_feed = sum(x["rows_feed"] for x in per)
    return {"source": "feed" if per and all(x["feed"] for x in per) else ("mixed" if any(x["feed"] for x in per)
                                                                          else "dump"),
            "funds_feed": sum(1 for x in per if x["feed"]), "funds": len(per),
            "rows_feed": n_feed, "rows_before_feed": sum(x["rows_before_feed"] for x in per),
            "nav_changed_pct": round(sum(x["rows_nav_changed"] for x in per) / n_feed * 100, 2) if n_feed else 0.0,
            "per_fund": per}


def _dedupe(raw: list) -> list:
    """One row per (date, time): the NAV table has no uniqueness constraint, and a duplicated snapshot would let the
    same fund be bought twice from the same asks at one instant (the later copy is kept)."""
    out = []
    for r in raw:
        if out and out[-1][0] == r[0] and out[-1][1] == r[1]:
            out[-1] = r
        else:
            out.append(r)
    return out


def _book_side(book, d: int, t: int, side: int):
    if not book:
        return None
    b = book.get((d, t))
    return b[side] if b and b[side] else None


def _buy_exec(book, d: int, t: int, units: float, last: float, hs: float) -> tuple[float, float]:
    """(units bought, average price): walks the real asks when an order book is known (never beyond the visible
    depth), else last·(1+half spread)."""
    asks = _book_side(book, d, t, 1)
    if asks is None:
        return units, last * (1 + hs)
    import tse_dataset as TD
    got, avg, _w = TD.fill(asks, units)
    return got, avg


def _sell_exec(book, d: int, t: int, units: float, last: float, hs: float) -> tuple[float, float]:
    """(units sold, average price): walks the real bids; a position must stay closable, so what exceeds the visible
    depth is assumed to fill at the worst visible bid. Without a book: last·(1−half spread)."""
    bids = _book_side(book, d, t, 0)
    if bids is None:
        return units, last * (1 - hs)
    import tse_dataset as TD
    got, avg, worst = TD.fill(bids, units)
    if got < units:
        avg = (avg * got + worst * (units - got)) / units
    return units, avg


def _best(book, d: int, t: int, side: int, default: float) -> float:
    lv = _book_side(book, d, t, side)
    return lv[0][0] if lv else default


def _fill_lv(levels, units: float) -> tuple[float, float, float]:
    """Walk ``levels`` ([[price, vol], ...], best first) for ``units``: (filled within the visible depth, their
    average price, worst price touched). Same arithmetic as ``tse_dataset.fill``."""
    left, cost, got, worst = float(units), 0.0, 0.0, 0.0
    for px, v in levels:
        if left <= 0:
            break
        q = min(left, float(v))
        cost += q * px
        got += q
        left -= q
        worst = px
    return got, (cost / got if got > 0 else 0.0), worst


_INF = float("inf")
# smallest order worth placing, as a share of the intended position (a buy, the part of an order a price limit
# allows, what a switch sale leaves behind); 1/20
MIN_ORDER_FRAC = 0.05


def _lim_units(levels, lim_px: float) -> float:
    """Most units that can be bought walking ``levels`` (asks, best first) with an AVERAGE price at or below
    ``lim_px`` — every level at or below the limit in full, then as much of the next dearer ones as the room left
    under the limit pays for. Never beyond the visible depth."""
    cost, got = 0.0, 0.0
    for px, v in levels:
        if px <= lim_px:
            cost += v * px
            got += v
            continue
        room = lim_px * got - cost
        if room <= 0:
            break
        q = room / (px - lim_px)
        if q >= v:
            cost += v * px
            got += v
            continue
        got += q
        break
    return got


def _consume(levels, used: float):
    """``levels`` (best first) after ``used`` units were already taken from the top of them at this instant."""
    out, left = [], used
    for px, v in levels or []:
        if left >= v:
            left -= v
            continue
        out.append([px, v - left])
        left = 0.0
    return out


def _units_for_cash(levels, need: float, sf: float, total: float) -> float:
    """Units to sell walking ``levels`` (bids, best first) line by line so the proceeds net of the sell fee reach
    ``need``; beyond the visible depth at the worst bid (the convention of every sale). At most ``total``."""
    left, got, worst = need, 0.0, 0.0
    for px, v in levels:
        if left <= 0 or got >= total:
            break
        per = px * (1 - sf)
        q = left / per
        if q > v:
            q = v
        if q > total - got:
            q = total - got
        got += q
        left -= q * per
        worst = px
    if left > 0 and got < total and worst > 0:
        q = left / (worst * (1 - sf))
        got = got + q if q < total - got else total
    return got


def _book_mid(book, d: int, t: int, default: float) -> float:
    """Mid of the real book at (d, t) — the reference the paid spread is measured against; ``default`` without one."""
    b, a = _best(book, d, t, 0, 0.0), _best(book, d, t, 1, 0.0)
    return (b + a) / 2.0 if b > 0 and a > b else default


def dataset_dates(db, sids: list[int], start: int | None, end: int | None, p: "DiscountParams") -> list[int]:
    """Trading days of the backtest period: the NAV dump's days, or — for the TSE dataset — the days on which TSE
    data of these funds was collected (so the period, the passive benchmark and the exposure use the same days)."""
    if p.dataset in ("tse", "hybrid"):
        import tse_dataset as TD
        return TD.tse_dates(db, sids, start, end)
    real = getattr(db, "_db", db)
    try:                                       # the selected funds' days only (not every fund in the database)
        return real.get_nav_intraday_dates(start, end, list(sids) if sids else None)
    except TypeError:
        return db.get_nav_intraday_dates(start, end)


_LOAD_T = {"raw": 0.0, "prep": 0.0}     # time spent reading the dataset / preparing the rows (diagnostics)


def _load_ex(db, sid: int, start: int | None, end: int | None, p: DiscountParams) -> dict:
    """Like _load but also returns the warm-up rows and the offset of the first kept row."""
    import time as _time
    t0 = _time.time()
    raw_all, book = _raw_for(db, sid, _warmup_start(start, p), end, p)
    t1 = _time.time()
    pstats: dict = {}
    extra = set(_stray_extra(db, sid, p))
    rows_all, day_vol = _prep(raw_all, p, pstats, start or 0, extra)
    _LOAD_T["raw"] += t1 - t0
    _LOAD_T["prep"] += _time.time() - t1
    if start:
        off = next((i for i, r in enumerate(rows_all) if r[1] >= start), len(rows_all))
        raw = [r for r in raw_all if r[0] >= start]
    else:
        off, raw = 0, raw_all
    return {"sid": sid, "raw": raw, "rows": rows_all[off:], "day_vol": day_vol,
            "rows_all": rows_all, "off": off, "prep_stats": pstats, "book": book}


def _load(db, sid: int, start: int | None, end: int | None, p: DiscountParams):
    """(raw_in_range, rows, day_vol): rows are built from the warm-up-extended raw data
    (so the baseline is ready on day one) but only rows with date >= start are kept."""
    d = _load_ex(db, sid, start, end, p)
    return d["raw"], d["rows"], d["day_vol"]


# --------------------------------------------------------------------------- #
#  Mean-reversion eligibility score                                            #
# --------------------------------------------------------------------------- #

def _mr_scores(rows_all: list[tuple], dev: list, p: DiscountParams, centered: bool) -> list:
    """Score (0-100) for every row = score of that row's DAY, computed only from the
    previous ``mr_window_days`` trading days of this fund (causal).

    dev[i] is the deviation of the bubble from its centre at row i (None = unusable).
    AR(1) coefficient phi of consecutive-by-``mr_lag`` snapshots of the same day; the
    score is the share of a deviation expected to close within ``mr_horizon_days``:
        100·(1 − phi_day^horizon),  phi_day = phi^(snapshots_per_day / lag)
    (phi <= 0 → 100, phi >= 1 → 0).  ``centered`` ("self") measures the deviation from the
    fund's mean bubble over the N days before the scoring window."""
    L = max(1, int(p.mr_lag))
    by_day: dict[int, list[float]] = {}
    for i, r in enumerate(rows_all):
        if r[5] and dev[i] is not None:
            by_day.setdefault(r[1], []).append(dev[i])
    days = sorted(by_day)
    st = []
    for d in days:
        v = by_day[d]
        n = 0
        sa = sb = saa = sbb = sab = 0.0
        for k in range(len(v) - L):
            a, b = v[k], v[k + L]
            n += 1
            sa += a
            sb += b
            saa += a * a
            sbb += b * b
            sab += a * b
        st.append((n, sa, sb, saa, sbb, sab, len(v), sum(v)))
    N = max(3, int(p.mr_window_days))
    H = max(1, int(p.mr_horizon_days))
    score_of: dict[int, float] = {}
    for j, d in enumerate(days):
        lo = max(0, j - N)
        win = st[lo:j]                                   # previous days only
        if len(win) < max(3, N // 3):
            continue
        n = sum(w[0] for w in win)
        if n < 8:
            continue
        sa = sum(w[1] for w in win)
        sb = sum(w[2] for w in win)
        saa = sum(w[3] for w in win)
        sbb = sum(w[4] for w in win)
        sab = sum(w[5] for w in win)
        m = 0.0
        if centered:
            # the centre is the fund's mean bubble over the N days BEFORE the scoring window.
            # (Centering on the scoring window itself makes any short random walk look
            #  mean-reverting — measured score 57-65 for pure random walks.)
            older = st[max(0, lo - N):lo]
            if len(older) < max(3, N // 3):
                continue
            cnt = sum(w[6] for w in older)
            if cnt < 8:
                continue
            m = sum(w[7] for w in older) / cnt
        num = sab - m * (sa + sb) + n * m * m
        den = 0.5 * ((saa - 2 * m * sa + n * m * m) + (sbb - 2 * m * sb + n * m * m))
        if den <= 1e-18:
            continue
        phi = num / den
        spd = sum(w[6] for w in win) / len(win)
        if phi <= 0:
            score = 100.0
        elif phi >= 1:
            score = 0.0
        else:
            score = 100.0 * (1.0 - math.exp((spd * H / L) * math.log(phi)))
        score_of[d] = max(0.0, min(100.0, score))
    return [score_of.get(r[1]) for r in rows_all]


def _timeline(rows_by_fund: list[list[tuple]], min_share: float):
    """Simple-average RAW bubble (price/NAV−1) of the funds at every instant, causal
    (same-day quotes up to that instant, carried forward).  Returns (keys, values)."""
    n = len(rows_by_fund)
    need = max(1, min(n, int(-(-n * min_share // 1)))) if n else 1
    events = []
    for k, rows in enumerate(rows_by_fund):
        for r in rows:
            if r[5]:
                events.append((r[1], r[2], k, r[4] / r[6] - 1.0))
    events.sort()
    keys, vals = [], []
    cur: dict[int, float] = {}
    total = 0.0
    day = None
    j = 0
    while j < len(events):
        d, t = events[j][0], events[j][1]
        if d != day:
            day, cur, total = d, {}, 0.0
        while j < len(events) and events[j][0] == d and events[j][1] == t:
            _d, _t, k, b = events[j]
            total += b - cur.get(k, 0.0)
            cur[k] = b
            j += 1
        keys.append((d, t))
        vals.append(total / len(cur) if len(cur) >= need else None)
    return keys, vals


def _cat_at(keys: list, vals: list, d: int, t: int):
    i = bisect.bisect_right(keys, (d, t)) - 1
    if i < 0 or keys[i][0] != d:
        return None
    return vals[i]


def _category_of(db) -> dict[int, str]:
    kinds = db.get_nav_symbol_category()
    return {i: kinds.get(i, "other") for i in db.get_nav_intraday_ids()}


def _compute_mr(db, loaded: list[dict], p: DiscountParams, start, end) -> None:
    """Fill ``l["mr"]`` (scores aligned to ``l["rows"]``) for every loaded fund."""
    if p.mr_center == "off":
        return
    cat_tl: dict[str, tuple] = {}
    if p.mr_center == "category":
        cats_of = _category_of(db)
        for c in {cats_of.get(l["sid"], "other") for l in loaded}:
            rows_by = []
            for sid, _lab in _universe(db, [c], None):
                raw_all = _raw_for(db, sid, _warmup_start(start, p), end, p)[0]
                rr, _ = _prep(raw_all, replace(p, baseline_days=0))
                if rr:
                    rows_by.append(rr)
            cat_tl[c] = _timeline(rows_by, 0.3)
        for l in loaded:
            l["cat"] = cats_of.get(l["sid"], "other")
    for l in loaded:
        rows_all = getattr(l.get("day_vol"), "pre", None) or l["rows_all"]
        if p.mr_center == "category":
            keys, vals = cat_tl.get(l["cat"], ([], []))
            dev = []
            for r in rows_all:
                cv = _cat_at(keys, vals, r[1], r[2])
                dev.append(None if cv is None else r[4] / r[6] - 1.0 - cv)
        else:
            dev = [r[4] / r[6] - 1.0 for r in rows_all]
        sc = _mr_scores(rows_all, dev, p, centered=(p.mr_center == "self"))
        if rows_all is l["rows_all"]:
            l["mr"] = sc[l["off"]:]
        else:                                  # a score belongs to a whole day: map it onto the traded rows
            by_day = {r[1]: s for r, s in zip(rows_all, sc)}
            l["mr"] = [by_day.get(r[1]) for r in l["rows"]]


def _mr_summary(label: str, rows: list[tuple], mr: list, p: DiscountParams) -> dict:
    by_day: dict[int, float] = {}
    for r, sc in zip(rows, mr):
        if sc is not None:
            by_day[r[1]] = sc
    days = sorted(by_day)
    if not days:
        return {"symbol": label, "scored_days": 0, "eligible_days_pct": 0.0, "avg_score": None,
                "last_score": None, "eligible_now": False}
    elig = sum(1 for d in days if by_day[d] >= p.mr_min_score)
    return {"symbol": label, "scored_days": len(days),
            "eligible_days_pct": round(elig / len(days) * 100, 1),
            "avg_score": round(sum(by_day.values()) / len(days), 1),
            "last_score": round(by_day[days[-1]], 1), "last_date": days[-1],
            "eligible_now": by_day[days[-1]] >= p.mr_min_score}


class _DayVol(dict):
    """{date: total volume traded that day}; ``cum`` = {(date, time): volume traded up to that snapshot}.
    It travels wherever ``day_vol`` does (a plain ``{}`` — e.g. synthetic worlds — simply has no ``cum``)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.cum: dict = {}
        self.stale: list = []         # instants (ordinal·86400 + seconds) of in-session snapshots whose NAV was stale
        self.navts: dict = {}         # snapshot instant -> instant the snapshot's NAV was computed (when known)
        self.pre: list | None = None  # every usable row incl. the baseline warm-up (mean-reversion score only)


def _vol_cap(day_vol, p: "DiscountParams", d: int, t: int | None) -> float:
    """Units-volume we may trade at snapshot (d, t): participation × (volume so far | whole day). 0 pct = unlimited."""
    if p.participation_pct <= 0:
        return float(1 << 60)
    v = None
    if p.participation_basis == "sofar" and t is not None:
        cum = getattr(day_vol, "cum", None)
        if cum:
            v = cum.get((d, t))
    if v is None:
        v = day_vol.get(d, 0)
    return v * p.participation_pct / 100.0


def _day_windows(raw: list[tuple]) -> dict[int, tuple[int, int]]:
    """{date: (t_first, t_last)} — first / last snapshot of the day at which the
    cumulative volume GREW.  That is the real continuous-trading window of this fund
    on this day: before it the quote is a pre-open indication (volume still 0, orders
    cannot execute), after it the quote is stale.  Gold funds, for example, trade
    11:00-15:00 on some days and 12:00-18:00 on others, so a fixed clock window is wrong."""
    win: dict[int, list[int]] = {}
    day, prev = None, 0
    for r in raw:
        d, t, vol = r[0], r[1], (r[5] or 0)
        if d != day:
            day, prev = d, 0
        if vol > prev:
            w = win.get(d)
            if w is None:
                win[d] = [t, t]
            else:
                w[1] = t
        prev = max(prev, vol)
    return {d: (w[0], w[1]) for d, w in win.items()}


def _in_session(p: DiscountParams, win: tuple[int, int] | None, t: int) -> bool:
    if p.session_mode == "fixed":
        return p.session_start <= t <= p.session_end
    return win is not None and win[0] <= t <= win[1]


def _prep(raw: list[tuple], p: DiscountParams, stats: dict | None = None, count_from: int = 0,
          extra: set | None = None):
    """Raw DB rows -> (rows, day_vol).

    rows: [(ordinal, date, time, fair, last, fresh, nav_raw)] — only in-session
    snapshots with a positive price/NAV and a NAV no older than ``max_nav_age_days``.
    ``fair`` = NAV·(1+baseline) where baseline is the fund's median discount over the
    previous ``baseline_days`` trading days (past data only; snapshots during the
    warm-up, before enough history exists, are dropped).  baseline_days = 0 → fair = NAV.
    day_vol: {date: total volume traded that day}.
    ``extra``: (date, time) of instants added to the grid for stray sell orders — tradable (fresh = 2: the book
    changed), but never part of the fund's norm (a stray order would pull it down).
    """
    base_rows = []
    day_vol = _DayVol()
    prev_vol = 0
    prev_date = 0
    windows = _day_windows(raw) if p.session_mode != "fixed" else {}
    nav_age_s = p.max_nav_age_min * 60
    for d, t, nav, nav_d, last, vol, nav_t in raw:
        if d != prev_date:
            prev_date, prev_vol = d, 0
        vol = vol or 0
        if vol > day_vol.get(d, 0):
            day_vol[d] = vol
        fresh = 2 if extra and (d, t) in extra else vol > prev_vol
        prev_vol = max(prev_vol, vol)
        day_vol.cum[(d, t)] = prev_vol                # volume traded up to this snapshot (known at that moment)
        if not _in_session(p, windows.get(d), t):
            continue
        if not last or last <= 0 or not nav or nav <= 0:
            continue
        o = _ord(d)
        counted = stats is not None and d >= count_from
        if counted:
            stats["rows"] = stats.get("rows", 0) + 1
        if nav_d and nav_age_s <= 0 and p.max_nav_age_days >= 0 and o - _ord(nav_d) > p.max_nav_age_days:
            if counted:
                stats["stale_days"] = stats.get("stale_days", 0) + 1
            day_vol.stale.append(o * 86400 + _sec(t))
            continue                                  # the NAV is from an older DAY: not a candidate
        if nav_d and (nav_d > d or (nav_d == d and nav_t and _sec(nav_t) > _sec(t) + 60)):
            if counted:                               # a NAV stamped after the snapshot (beyond clock jitter) is not
                stats["stale_min"] = stats.get("stale_min", 0) + 1     # usable: it would be a look into the future
            day_vol.stale.append(o * 86400 + _sec(t))
            continue
        if nav_age_s > 0 and not (nav_d and nav_t):
            if counted:                               # no NAV time (or exactly 00:00:00, a date-only NAV): its
                stats["stale_min"] = stats.get("stale_min", 0) + 1     # freshness cannot be shown → not traded
            day_vol.stale.append(o * 86400 + _sec(t))
            continue
        if nav_age_s > 0:
            age = (o * 86400 + _sec(t)) - (_ord(nav_d) * 86400 + _sec(nav_t))
            if age > nav_age_s:
                if counted:
                    stats["stale_min"] = stats.get("stale_min", 0) + 1
                day_vol.stale.append(o * 86400 + _sec(t))
                continue                              # the NAV was computed too long ago (minutes): not a candidate
        if nav_d and nav_t:
            day_vol.navts[o * 86400 + _sec(t)] = _ord(nav_d) * 86400 + _sec(nav_t)
        base_rows.append((o, d, t, nav, last, fresh))

    if p.baseline_days <= 0:
        return [(o, d, t, nav, last, fr, nav) for o, d, t, nav, last, fr in base_rows], day_vol
    if p.mr_center != "off":
        # the mean-reversion score reads the raw bubble, so it warms up on the same days as the baseline
        # (not only after it): the rows before the baseline exists are kept for it
        day_vol.pre = [(o, d, t, nav, last, fr, nav) for o, d, t, nav, last, fr in base_rows]

    # per-day typical discount (median of the day's fresh snapshots), then a causal
    # rolling median over the previous baseline_days trading days
    per_day: dict[int, list[float]] = {}
    for o, d, t, nav, last, fr in base_rows:
        if fr and fr != 2:                    # (an added stray-order instant never shapes the norm)
            per_day.setdefault(d, []).append(last / nav - 1.0)
    days = sorted(per_day)
    daily = [statistics.median(per_day[d]) for d in days]
    min_hist = max(3, p.baseline_days // 3)
    base_of: dict[int, float] = {}
    for i, d in enumerate(days):
        window = daily[max(0, i - p.baseline_days):i]
        if len(window) >= min_hist:
            base_of[d] = statistics.median(window)
    rows = []
    for o, d, t, nav, last, fr in base_rows:
        b = base_of.get(d)
        if b is None:
            continue
        rows.append((o, d, t, nav * (1.0 + b), last, fr, nav))
    return rows, day_vol


# --------------------------------------------------------------------------- #
#  Bubble index (simple average of the funds' bubbles)                         #
# --------------------------------------------------------------------------- #

def _bubble_index(rows_by_fund: list[list[tuple]], p: DiscountParams):
    """Index value at every snapshot of every fund.

    Returns (idx, curve, share_below): idx[k][i] is B at fund k's row i (None while
    fewer than ``index_min_share`` of the funds have quoted that day); curve is
    [[date, mean B in %]] per day; share_below = share of snapshots with
    B <= −index_entry_pct.
    """
    n_funds = sum(1 for r in rows_by_fund if r)
    need = max(1, min(n_funds, int(-(-n_funds * p.index_min_share // 1)))) if n_funds else 1
    events = []
    for k, rows in enumerate(rows_by_fund):
        for i, (o, d, t, nav, last, fresh, _raw) in enumerate(rows):
            events.append((d, t, k, i, last / nav - 1.0, fresh))
    events.sort(key=lambda e: (e[0], e[1], e[2]))
    idx = [[None] * len(r) for r in rows_by_fund]
    cur: dict[int, float] = {}
    total = 0.0
    day = None
    per_day: dict[int, list[float]] = {}
    n_all = n_below = 0
    thr = -p.index_entry_pct / 100.0
    j = 0
    while j < len(events):
        d, t = events[j][0], events[j][1]
        if d != day:                                   # new day: forget yesterday's quotes
            day, cur, total = d, {}, 0.0
        group = []
        while j < len(events) and events[j][0] == d and events[j][1] == t:
            group.append(events[j]); j += 1
        for _d, _t, k, i, rel, fresh in group:         # all quotes up to and incl. this instant
            if fresh:
                total += rel - cur.get(k, 0.0)
                cur[k] = rel
        val = total / len(cur) if len(cur) >= need else None
        for _d, _t, k, i, rel, fresh in group:
            idx[k][i] = val
        if val is not None:
            per_day.setdefault(d, []).append(val)
            n_all += 1
            n_below += 1 if val <= thr else 0
    curve = [[d, round(sum(v) / len(v) * 100, 4)] for d, v in sorted(per_day.items())]
    return idx, curve, (n_below / n_all if n_all else 0.0)


# --------------------------------------------------------------------------- #
#  Market-fall filter (group price momentum)                                   #
# --------------------------------------------------------------------------- #

def _minutes(d: int, t: int) -> int:
    t = int(t)
    return _ord(d) * 1440 + (t // 10000) * 60 + (t // 100 % 100)


def market_on(p: DiscountParams) -> bool:
    """Is a market filter (fall or rally) on?"""
    return p.crash_drop_pct > 0 or p.rally_rise_pct > 0


def market_block(v, p: DiscountParams) -> str | None:
    """Why a row's market state ``v`` = (lowest, highest group return within the cooldown) blocks a new entry:
    "crash" (the group fell ≥ crash_drop_pct), "rally" (it rose ≥ rally_rise_pct) or None."""
    if v is None:
        return None
    lo, hi = v
    if p.crash_drop_pct > 0 and lo is not None and lo <= -p.crash_drop_pct / 100.0:
        return "crash"
    if p.rally_rise_pct > 0 and hi is not None and hi >= p.rally_rise_pct / 100.0:
        return "rally"
    return None


def _market_series(rows_by_fund: list[list[tuple]], groups: list, p: DiscountParams) -> list[list]:
    """For every row of every fund: (lowest, highest) group return seen in the last ``crash_cooldown_min`` minutes,
    or None while the group is not measurable — see ``_crash_series`` (the lowest) for the definition."""
    return _crash_series(rows_by_fund, groups, p, both=True)


def _crash_series(rows_by_fund: list[list[tuple]], groups: list, p: DiscountParams, both: bool = False) -> list[list]:
    """For every row of every fund: the LOWEST group return seen in the last ``crash_cooldown_min``
    minutes (None while the group is not measurable).  Causal: only prices up to that instant.

    Fund return at a snapshot = price / price at the latest snapshot at or before (now − window)
    − 1 (the reference may be the previous day's last price, so an opening gap counts).  Group
    return at an instant = equal-weight mean of the latest return of every group member that quoted
    within the window (needs at least half of the members that have data).  The entry filter is
    "that minimum ≤ −crash_drop_pct".
    """
    W, C = max(1, int(p.crash_window_min)), max(0, int(p.crash_cooldown_min))
    n_f = len(rows_by_fund)
    mins = [[_minutes(r[1], r[2]) for r in rows] for rows in rows_by_fund]
    ret: list[list] = []
    for k, rows in enumerate(rows_by_fund):
        mk = mins[k]
        rk = []
        for i, r in enumerate(rows):
            j = bisect.bisect_right(mk, mk[i] - W) - 1
            rk.append(r[4] / rows[j][4] - 1.0 if j >= 0 and j < i and rows[j][4] > 0 else None)
        ret.append(rk)
    members: dict = {}
    for k in range(n_f):
        members.setdefault(groups[k], []).append(k)
    need = {g: max(1, (len(ks) + 1) // 2) for g, ks in members.items()}
    events = sorted(((mins[k][i], k, i) for k in range(n_f) for i in range(len(rows_by_fund[k]))))
    cur: list = [None] * n_f                 # (minute, return) of the latest measurable snapshot
    recent: dict = {g: [] for g in members}  # [(minute, group_return)] within the cooldown
    out = [[None] * len(r) for r in rows_by_fund]
    a = 0
    while a < len(events):
        b = a
        while b < len(events) and events[b][0] == events[a][0]:
            b += 1
        T = events[a][0]
        for _m, k, i in events[a:b]:
            if ret[k][i] is not None:
                cur[k] = (T, ret[k][i])
        gret = {}
        for g, ks in members.items():
            vals = [cur[k][1] for k in ks if cur[k] is not None and T - cur[k][0] <= W]
            gret[g] = (sum(vals) / len(vals)) if len(vals) >= need[g] else None
            lst = recent[g]
            if gret[g] is not None:
                lst.append((T, gret[g]))
            while lst and T - lst[0][0] > C:
                lst.pop(0)
        for _m, k, i in events[a:b]:
            lst = recent[groups[k]]
            if both:                         # (lowest, highest): the fall and the rally filter
                out[k][i] = (min(v for _t, v in lst), max(v for _t, v in lst)) if lst else None
            else:
                out[k][i] = min(v for _t, v in lst) if lst else None
        a = b
    return out


def _crash_groups(db, loaded: list[dict], p: DiscountParams) -> list:
    if p.crash_scope == "category":
        cats = _category_of(db)
        return [cats.get(l["sid"], "other") for l in loaded]
    return ["all"] * len(loaded)


# --------------------------------------------------------------------------- #
#  Simulation (one fund)                                                       #
# --------------------------------------------------------------------------- #

def _simulate(label: str, rows: list[tuple], day_vol: dict, p: DiscountParams,
              idx: list | None = None, rel: list | None = None,
              mr: list | None = None, crash: list | None = None,
              diag: dict | None = None, book: dict | None = None) -> list[Trade]:
    """``diag`` (optional dict) counts, for every snapshot at which the fund was flat, WHY no position was
    opened (stale price, same-day block, last snapshot, mean-reversion filter, market-fall filter, no signal,
    no liquidity) — used to explain idle capital.

    ``rel`` (optional) replaces last/fair − 1 as the fund-level signal — used by the
    validation placebo test to feed the same rules a signal that is unrelated to prices."""
    trades: list[Trade] = []
    if not rows or p.fill_mode == "hold":      # "hold": the portfolio parker runs the whole strategy (see _Parker)
        return trades
    hs = p.half_spread_pct / 100.0
    ent_thr = -p.entry_discount_pct / 100.0
    ex_thr = -p.exit_discount_pct / 100.0
    stop_mult = 1.0 - p.stop_loss_pct / 100.0
    big = 1 << 60

    pos = 0
    cost = 0.0           # cost basis (excl. fees) of the units held
    e_ord = e_date = e_time = 0
    e_nav = 0.0          # raw NAV at entry
    e_fair = 0.0         # fair value (NAV·(1+baseline)) at entry
    e_rel = 0.0          # last/fair − 1 at the entry signal
    e_px = 0.0
    blocked_date = 0
    stop_s = p.stop_loss_pct / 100.0
    mode = p.entry_mode if p.entry_mode in ("fund", "index", "both") else "fund"
    if mode != "fund" and idx is None:
        mode = "fund"                      # no index available (caller did not build it)
    ix_entry = -p.index_entry_pct / 100.0
    ix_exit = -p.index_exit_pct / 100.0
    e_idx = None
    mr_on = p.mr_center != "off" and mr is not None
    e_mr = None
    crash_on = market_on(p) and crash is not None       # crash[i] = (lowest, highest) group return (see market_block)

    used = {"d": None, "u": 0}                # units this fund already traded today (entry + exit chunks share it)

    def _cap(date_int: int, t_int: int | None = None) -> int:
        c = _vol_cap(day_vol, p, date_int, t_int) - (used["u"] if used["d"] == date_int else 0)
        return int(c) if c > 0 else 0

    def _use(date_int: int, units) -> None:
        if used["d"] != date_int:
            used["d"], used["u"] = date_int, 0
        used["u"] += units

    dl = max(0, int(p.exec_delay_snaps))
    skip_until = -1

    def xi(i: int):
        """Index of the row the order is filled at: the dl-th next fresh snapshot of the SAME day (None = no fill)."""
        if dl <= 0:
            return i
        day, n = rows[i][1], 0
        for j in range(i + 1, len(rows)):
            if rows[j][1] != day:
                return None
            if not p.require_fresh or rows[j][5]:
                n += 1
                if n >= dl:
                    return j
        return None

    e_mid = 0.0

    def _close(units: int, px: float, d: int, t: int, nav: float, fair: float, reason: str,
               x_idx: float | None = None, x_mid: float = 0.0):
        nonlocal pos, cost
        frac = units / pos
        cost_part = cost * frac
        sell_notional = units * px
        buy_fee = cost_part * p.buy_fee
        sell_fee = sell_notional * p.sell_fee
        invested = cost_part + buy_fee
        net = sell_notional - sell_fee - invested
        trades.append(Trade(
            symbol=label, entry_date=e_date, entry_time=e_time,
            exit_date=d, exit_time=t, volume=units,
            entry_price=round(cost_part / units, 2), exit_price=round(px, 2),
            nav_entry=round(e_nav, 2), nav_exit=round(nav, 2),
            disc_entry_pct=round((cost_part / units / e_nav - 1) * 100, 4) if e_nav else 0,
            disc_exit_pct=round((px / nav - 1) * 100, 4) if nav else 0,
            rel_entry_pct=round((cost_part / units / e_fair - 1) * 100, 4) if e_fair else 0,
            rel_exit_pct=round((px / fair - 1) * 100, 4) if fair else 0,
            base_pct=round((e_fair / e_nav - 1) * 100, 4) if e_nav else 0,
            mr_score=round(e_mr, 1) if e_mr is not None else None,
            idx_entry_pct=round(e_idx * 100, 4) if e_idx is not None else None,
            idx_exit_pct=round(x_idx * 100, 4) if x_idx is not None else None,
            buy_notional=round(cost_part, 0), sell_notional=round(sell_notional, 0),
            fees=round(buy_fee + sell_fee, 0), net_pnl=round(net, 0),
            net_pct=round(net / invested * 100, 4) if invested else 0,
            hold_days=max(0, _ord(d) - e_ord), exit_reason=reason,
            spread_in=(1 - e_mid * units / cost_part) if e_mid > 0 and cost_part > 0 else None,
            spread_out=(x_mid / px - 1) if x_mid > 0 and px > 0 else None))
        pos -= units
        cost -= cost_part

    last_i = len(rows) - 1
    for i, (o, d, t, nav, last, fresh, nav_raw) in enumerate(rows):
        if i < skip_until:
            continue                                  # an order is "in flight" until its fill snapshot
        if p.require_fresh and not fresh:
            if diag is not None and pos == 0:
                diag["flat"] = diag.get("flat", 0) + 1
                diag["stale"] = diag.get("stale", 0) + 1
            continue
        r = rel[i] if rel is not None else last / nav - 1.0       # fund-level signal
        if pos == 0:
            if diag is not None:
                diag["flat"] = diag.get("flat", 0) + 1
            if i == last_i:
                if diag is not None:
                    diag["last_snapshot"] = diag.get("last_snapshot", 0) + 1
                continue                  # never open a position on the final snapshot
            if d == blocked_date:
                if diag is not None:
                    diag["same_day"] = diag.get("same_day", 0) + 1
                continue
            if mr_on and (mr[i] is None or mr[i] < p.mr_min_score):
                if diag is not None:
                    diag["mr"] = diag.get("mr", 0) + 1
                continue                      # not mean-reverting enough lately: not tradable today
            why = market_block(crash[i], p) if crash_on else None
            if why is not None:
                if diag is not None:
                    diag[why] = diag.get(why, 0) + 1
                continue                      # the group is falling / rising fast (or just did): no new entry
            ix = idx[i] if idx is not None else None
            r_in = r
            lim_n = _INF                      # units that keep the average buy price within the entry threshold
            if book and rel is None and nav > 0:
                # confirmed at the AVERAGE price of the order it would place (walking the ask levels), never easier
                asks = _book_side(book, d, t, 1)
                if asks:
                    a1 = asks[0][0]
                    want = p.position_pct / 100.0 * p.initial_capital / a1
                    cp_ = _cap(d, t)
                    if cp_ < want:
                        want = cp_
                    got_, avg_, _w = _fill_lv(asks, want)
                    r_in = r + max(0.0, ((avg_ if got_ > 0 else a1) - last) / nav)
                    if r_in > ent_thr and r <= ent_thr and mode in ("fund", "both"):
                        # the whole order costs too much on average, the first levels do not: buy only the part
                        # whose average price stays within the threshold — if it is worth 1/20 of a position
                        lu = _lim_units(asks, nav * (1 + ent_thr))
                        if lu > 0:
                            g2, a2, _w = _fill_lv(asks, lu)
                            if g2 * a2 >= MIN_ORDER_FRAC * p.position_pct / 100.0 * p.initial_capital:
                                r_in = r + max(0.0, (a2 - last) / nav)
                                lim_n = lu
                                if r_in > ent_thr:          # (rounding: the average sits exactly on the limit)
                                    r_in = ent_thr
            fund_ok = r_in <= ent_thr
            idx_ok = ix is not None and ix <= ix_entry
            if not ((mode == "fund" and fund_ok) or (mode == "index" and idx_ok)
                    or (mode == "both" and fund_ok and idx_ok)):
                if diag is not None:
                    diag["no_signal"] = diag.get("no_signal", 0) + 1
                    if mode in ("fund", "both"):          # how far from the threshold are we (median-ish bookkeeping)
                        diag["gap_sum"] = diag.get("gap_sum", 0.0) + (r_in - ent_thr)
                        diag["gap_n"] = diag.get("gap_n", 0) + 1
                continue
            j = xi(i)                                  # the order fills a little later when a delay is modelled
            if j is None:
                if diag is not None:
                    diag["liquidity"] = diag.get("liquidity", 0) + 1
                continue
            if j != i:
                o, d, t, nav, last, _fr, nav_raw = rows[j]
            ask = last * (1 + hs)
            if book:
                # real order book: buy against the asks; the order is sized as the replay will roughly size it
                # (position_pct of the initial capital) so the average price reflects the depth actually eaten
                a1 = _best(book, d, t, 1, ask)
                want = min(p.position_pct / 100.0 * p.initial_capital / a1, _cap(d, t), lim_n)
                got, ask = _buy_exec(book, d, t, want, last, hs)
                units = int(got)
            else:
                units = min(int(_SIM_CAPITAL // ask), _cap(d, t))
            if units <= 0:
                if diag is not None:
                    diag["liquidity"] = diag.get("liquidity", 0) + 1
                continue
            if diag is not None:
                diag["signal"] = diag.get("signal", 0) + 1
            skip_until = j + 1                         # (the fill row itself is not re-evaluated)
            e_mid = _book_mid(book, d, t, last)
            pos, cost = units, units * ask
            _use(d, units)
            e_ord, e_date, e_time, e_nav, e_px = o, d, t, nav_raw, ask
            e_fair, e_rel = nav, r
            e_idx = ix
            e_mr = mr[i] if mr_on else None
        else:
            bid = _best(book, d, t, 0, last * (1 - hs))
            r_out = r
            if book and rel is None and nav > 0:
                # confirmed at the AVERAGE price of selling the whole position (walking the bid levels)
                bids_ = _book_side(book, d, t, 0)
                if bids_:
                    got_, avg_, w_ = _fill_lv(bids_, pos)
                    if got_ < pos:
                        avg_ = (avg_ * got_ + w_ * (pos - got_)) / pos
                    r_out = r - max(0.0, (last - avg_) / nav)
            reason = None
            if p.max_hold_days > 0 and o - e_ord >= p.max_hold_days:
                reason = "time"
            elif stop_s > 0 and (
                    (p.stop_mode == "price" and bid <= e_px * stop_mult)
                    or (p.stop_mode == "nav_level" and r <= -stop_s)
                    or (p.stop_mode not in ("price", "nav_level")
                        and r <= e_rel - stop_s)):
                reason = "stop"
            elif ((mode == "index" and idx is not None and idx[i] is not None and idx[i] >= ix_exit)
                  or (mode != "index" and r_out >= ex_thr)):
                reason = "signal"
            if reason:
                j = xi(i)
                if j is None:
                    continue                          # no fill today: still holding, try again on the next snapshot
                if j != i:
                    o, d, t, nav, last, _fr, nav_raw = rows[j]
                units = min(pos, _cap(d, t))
                if book:                              # never beyond the visible bids (the rest is sold later)
                    units = min(units, int(sum(v for _p, v in (_book_side(book, d, t, 0) or []))))
                if units > 0:
                    _use(d, units)
                    _u, bid = _sell_exec(book, d, t, units, last, hs)
                    _close(units, bid, d, t, nav_raw, nav, reason,
                           idx[j] if idx is not None else None, _book_mid(book, d, t, last))
                    skip_until = j + 1
                    if pos == 0:
                        blocked_date = d

    if pos > 0:                       # data ended while holding
        o, d, t, nav, last, _, nav_raw = rows[-1]
        _close(pos, _sell_exec(book, d, t, pos, last, hs)[1], d, t, nav_raw, nav, "end",
               idx[-1] if idx is not None else None, _book_mid(book, d, t, last))
    return trades


# --------------------------------------------------------------------------- #
#  Summary                                                                     #
# --------------------------------------------------------------------------- #

def _summarize(trades: list[Trade], base_capital: float) -> dict:
    if not trades:
        return {"trade_count": 0, "win_count": 0, "loss_count": 0, "win_rate": 0,
                "total_net_pnl": 0, "total_invested": 0, "total_return_pct": 0,
                "annualized_pct": 0, "avg_net_pct": 0, "best_pct": 0, "worst_pct": 0,
                "avg_hold_days": 0, "total_fees": 0, "profit_factor": 0,
                "avg_disc_entry_pct": 0, "avg_disc_exit_pct": 0,
                "max_drawdown_pct": 0, "exit_reasons": {}}
    inv_fee = lambda t: t.buy_notional + (t.fees - t.fees)   # noqa: E731 (clarity)
    invested = sum(t.buy_notional for t in trades)
    net = sum(t.net_pnl for t in trades)
    wins = [t for t in trades if t.net_pnl > 0]
    gross_win = sum(t.net_pnl for t in wins)
    gross_loss = -sum(t.net_pnl for t in trades if t.net_pnl <= 0)
    # capital-time weighted: rial-years actually deployed (≥1 day per trade)
    rial_years = sum(t.buy_notional * max(t.hold_days, 1) / 365.0 for t in trades)
    reasons: dict[str, int] = {}
    for t in trades:
        reasons[t.exit_reason] = reasons.get(t.exit_reason, 0) + 1
    # drawdown of cumulative P&L ordered by exit time
    cum = peak = dd = 0.0
    for t in sorted(trades, key=lambda x: (x.exit_date, x.exit_time)):
        cum += t.net_pnl
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return {
        "trade_count": len(trades),
        "win_count": len(wins),
        "loss_count": len(trades) - len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1),
        "total_net_pnl": round(net, 0),
        "total_invested": round(invested, 0),
        "total_return_pct": round(net / invested * 100, 4) if invested else 0,
        "annualized_pct": round(net / rial_years * 100, 2) if rial_years else 0,
        "avg_net_pct": round(sum(t.net_pct for t in trades) / len(trades), 4),
        "best_pct": round(max(t.net_pct for t in trades), 4),
        "worst_pct": round(min(t.net_pct for t in trades), 4),
        "avg_hold_days": round(sum(t.hold_days for t in trades) / len(trades), 2),
        "total_fees": round(sum(t.fees for t in trades), 0),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else (999.0 if gross_win > 0 else 0),
        "avg_disc_entry_pct": round(sum(t.disc_entry_pct for t in trades) / len(trades), 3),
        "avg_disc_exit_pct": round(sum(t.disc_exit_pct for t in trades) / len(trades), 3),
        "max_drawdown_pct": round(dd / base_capital * 100, 3) if base_capital else 0,
        "exit_reasons": reasons,
    }


def _sec(t: int) -> int:
    t = int(t)
    return (t // 10000) * 3600 + (t // 100 % 100) * 60 + t % 100


def _replay(trades: list[Trade], p: DiscountParams, d0: int, d1: int, want_exposure: bool = False,
            fill: dict | None = None, marks: list | None = None):
    """Replay maximum-liquidity trades against ONE capital pool, in time order.

    Returns (accepted_trades, portfolio_dict, equity_curve, skipped_positions).

    ``marks`` (a list, "hold" mode): receives one entry per trading day, (date, liquidation equity at the end of the
    day, cumulative exposure-seconds, elapsed seconds) — the open positions valued at the bid net of the sell fee —
    so any sub-period's return, drawdown and exposure can be read from ONE run.
    A position (all its exit chunks) is scaled by f = min(1, affordable/intended):
    intended = position_pct % of book capital (cash + open cost); affordable = cash.
    P&L is linear in size, so scaling a trade is exact (no market impact modelled).

    ``fill`` ({"loaded": ..., "crash": ...}) switches on idle-capital parking (see ``_Parker``): between the
    normal events the parker may put idle cash into the best-ranked fund and gives it back when a normal entry
    needs it, all in the same cash / equity.
    """
    bf, sf = p.buy_fee, p.sell_fee
    groups: dict[tuple, list[Trade]] = {}
    for t in trades:
        groups.setdefault((t.symbol, t.entry_date, t.entry_time), []).append(t)
    events = []
    for key, chunks in groups.items():
        events.append((key[1], key[2], 1, groups[key][0].rel_entry_pct, key[0], key, -1))
        for i, t in enumerate(chunks):
            same = (t.exit_date, t.exit_time) == (key[1], key[2])
            events.append((t.exit_date, t.exit_time, 2 if same else 0, 0.0, key[0], key, i))
    # at a tie: other exits, then entries (deepest discount vs own norm first), then own-instant exits
    events.sort(key=lambda e: (e[0], e[1], e[2], e[3], e[4]))

    parker = _Parker(fill["loaded"], p, fill.get("crash"), fill.get("pre")) if fill else None
    real_open: dict[str, int] = {}
    if parker is not None:
        parker.real_open = real_open

    cash = float(p.initial_capital)
    invested = 0.0                         # book cost of open positions
    factor: dict[tuple, float] = {}
    accepted: list[Trade] = []
    skipped = 0
    curve: dict[int, float] = {d0: cash}
    peak = cash
    max_dd = 0.0
    # Exposure = invested book cost / book capital, integrated over REAL clock time (seconds), so a
    # position held for two hours counts for two hours and a same-day round trip is not ignored.
    exp_area = 0.0                         # ∑ (invested/equity) · seconds
    inv_area = 0.0                         # ∑ invested rial · seconds (for the independent cross-check)
    peak_exp = 0.0
    first_ord = _ord(d0)
    start_ts = first_ord * 86400
    end_ts = (_ord(d1) + 1) * 86400
    last_ts = start_ts
    exp_curve = [[d0, 0, 0.0]] if want_exposure else None
    buckets = [0.0, 0.0, 0.0, 0.0]         # seconds flat / <25% / 25-50% / >=50% engaged
    sz = {"n": 0, "ratio_sum": 0.0, "small": 0, "liq": 0, "cash": 0, "skip_cash": 0, "skip_tiny": 0}

    def advance(ts: int):
        nonlocal last_ts, exp_area, inv_area
        if ts > last_ts:
            eq_ = cash + invested
            frac = (invested / eq_) if eq_ > 0 else 0.0
            exp_area += frac * (ts - last_ts)
            inv_area += invested * (ts - last_ts)
            if want_exposure:
                buckets[0 if frac < 1e-9 else 1 if frac < 0.25 else 2 if frac < 0.5 else 3] += ts - last_ts
            last_ts = ts

    def mark_parked(n0: int):
        """(kept for the call sites) with parking, the equity curve and the drawdown come from the daily
        mark-to-market below — a realised-only curve (cash + purchase cost) stays flat while the holdings move."""
        return

    def mark_day(date: int, eq_m: float):
        """End of a trading day: the book at its liquidation value (parked funds at their best bid net of the sell
        fee; normal-trade positions at cost — no intraday prices for them here)."""
        nonlocal peak, max_dd
        curve[date] = eq_m
        peak = max(peak, eq_m)
        if peak > 0:
            max_dd = max(max_dd, (peak - eq_m) / peak)

    mk = {"day": None, "date": None}

    def run_parker(limit_ts):
        nonlocal cash, invested, peak_exp
        while parker is not None and parker.peek_ts() is not None and (limit_ts is None or parker.peek_ts() < limit_ts):
            T, grp = parker.pop_group()
            if T // 86400 != mk["day"]:
                if mk["day"] is not None:                   # the previous day is over: value the book as it stands
                    advance(T)
                    mv = parker.mtm(cash, invested)
                    if marks is not None:
                        marks.append((mk["date"], mv, exp_area, last_ts - start_ts))
                    mark_day(mk["date"], mv + invested - sum(x["cost"] for x in parker.parked.values()))
                mk["day"] = T // 86400
            k0_, i0_ = grp[0]
            mk["date"] = parker.rows[k0_][i0_][1]
            advance(T)
            n0 = len(parker.out)
            cash, invested = parker.step(T, grp, cash, invested)
            mark_parked(n0)
            eq_ = cash + invested
            if eq_ > 0:
                peak_exp = max(peak_exp, invested / eq_)
            if want_exposure:
                k0, i0 = grp[0]
                r0 = parker.rows[k0][i0]
                exp_curve.append([r0[1], r0[2], round(invested / eq_ * 100, 3) if eq_ > 0 else 0.0])

    for d, t, kind, _tie, _sym, key, i in events:
        ts = _ord(d) * 86400 + _sec(t)
        run_parker(ts)                                            # snapshots strictly before this event
        advance(ts)
        eq = cash + invested
        o = _ord(d)
        if kind == 1:                                            # entry (kind 0/2 = exit chunk)
            chunks = groups[key]
            full_cost = sum(c.buy_notional for c in chunks)
            if full_cost <= 0:
                continue
            if parker is not None:                               # hand back parked cash (and the same fund) first
                n0 = len(parker.out)
                cash, invested = parker.make_room(key[0], p.position_pct / 100.0 * eq * (1 + bf), cash, invested, ts)
                mark_parked(n0)
                eq = cash + invested
            intended = p.position_pct / 100.0 * eq * (1 + bf)    # cash needed incl. fee
            amount = min(intended, cash)
            if intended <= 0 or amount < MIN_ORDER_FRAC * intended:
                skipped += 1
                sz["skip_cash"] += 1
                continue
            f = min(1.0, amount / (full_cost * (1 + bf)))
            if f * chunks[0].volume < 1 and len(chunks) == 1:
                skipped += 1
                sz["skip_tiny"] += 1
                continue
            realized = f * full_cost * (1 + bf)
            ratio = min(1.0, realized / intended) if intended > 0 else 0.0
            sz["n"] += 1
            sz["ratio_sum"] += ratio
            if ratio < 0.5:
                sz["small"] += 1
            if ratio < 0.999:                       # what limited the size: the volume cap or the cash at hand?
                sz["liq" if full_cost * (1 + bf) < min(intended, cash) * 0.999 else "cash"] += 1
            factor[key] = f
            real_open[key[0]] = real_open.get(key[0], 0) + len(chunks)
            cash -= f * full_cost * (1 + bf)
            invested += f * full_cost
            if eq > 0:
                peak_exp = max(peak_exp, invested / (cash + invested))
        else:                                                    # exit chunk
            f = factor.get(key)
            if f is None:
                continue
            c = groups[key][i]
            buy_n, sell_n = f * c.buy_notional, f * c.sell_notional
            cash += sell_n * (1 - sf)
            invested -= buy_n
            real_open[key[0]] = real_open.get(key[0], 0) - 1
            net = sell_n * (1 - sf) - buy_n * (1 + bf)
            accepted.append(replace(
                c, volume=int(c.volume * f), buy_notional=round(buy_n, 0),
                sell_notional=round(sell_n, 0), fees=round(buy_n * bf + sell_n * sf, 0),
                net_pnl=round(net, 0), scale=round(f, 4)))
            if parker is None:               # without parking: realised equity at exits (no prices of open trades here)
                eq2 = cash + invested
                curve[d] = eq2
                peak = max(peak, eq2)
                if peak > 0:
                    max_dd = max(max_dd, (peak - eq2) / peak)
        if want_exposure:
            e_now = cash + invested
            exp_curve.append([d, t, round(invested / e_now * 100, 3) if e_now > 0 else 0.0])

    if parker is not None:
        run_parker(None)                                          # the remaining snapshots
        n0 = len(parker.out)
        cash, invested = parker.flush(cash, invested)             # still parked when the data ends
        mark_parked(n0)
        accepted.extend(parker.out)
        for key in ("n", "ratio_sum", "small", "liq", "cash"):      # the parker's positions count in the sizing stats too
            sz[key] += parker.sz[key]
    final = cash + invested
    if end_ts > last_ts:                                          # tail up to the end of the last day
        advance(end_ts)
        if want_exposure:
            eq = cash + invested
            exp_curve.append([d1, 235959, round(invested / eq * 100, 3) if eq > 0 else 0.0])
    if marks is not None and mk["date"] is not None:
        marks.append((mk["date"], final, exp_area, last_ts - start_ts))
    if parker is not None and mk["date"] is not None:
        mark_day(mk["date"], final)
    total_s = max(1, end_ts - start_ts)
    span_days = max(1, _ord(d1) - first_ord)
    years = span_days / 365.0
    cagr = None
    if final > 0 and p.initial_capital > 0 and years >= 30 / 365.0:
        cagr = ((final / p.initial_capital) ** (1 / years) - 1) * 100
    pf = {
        "initial_capital": round(p.initial_capital, 0),
        "final_capital": round(final, 0),
        "net_profit": round(final - p.initial_capital, 0),
        "portfolio_return_pct": round((final / p.initial_capital - 1) * 100, 3) if p.initial_capital else 0,
        "cagr_pct": round(cagr, 2) if cagr is not None else None,
        "max_equity_drawdown_pct": round(max_dd * 100, 3),
        "avg_exposure_pct": round(exp_area / total_s * 100, 1),
        "peak_exposure_pct": round(peak_exp * 100, 1),
        "skipped_positions": skipped,
        "size_info": {"positions": sz["n"],
                      "avg_size_ratio_pct": round(sz["ratio_sum"] / sz["n"] * 100, 1) if sz["n"] else None,
                      "small_positions_pct": round(sz["small"] / sz["n"] * 100, 1) if sz["n"] else None,
                      "limited_by_volume": sz["liq"], "limited_by_cash": sz["cash"],
                      "skipped_no_cash": sz["skip_cash"], "skipped_tiny": sz["skip_tiny"],
                      **({"switch_blocked_by_volume": parker.sz["skip_cap"],
                          "limited_by_price": parker.sz["price"], "switch_partial_sales": parker.sz["partial_sales"],
                          "topups": parker.sz["topups"], "sales_cut_at_depth": parker.sz["sales_cut_at_depth"],
                          "switch_sales": parker.sz["sales"], "switch_sales_over_cap": parker.sz["sales_over_cap"],
                          "switch_sale_value_over_cap_pct": round(parker.sz["sale_value_over_cap"] / parker.sz["sale_value"] * 100, 1)
                          if parker.sz["sale_value"] > 0 else 0.0,
                          "book_sales": parker.sz["book_sales"], "sales_over_depth": parker.sz["sales_over_depth"],
                          "sale_value_over_depth_pct": round(parker.sz["sale_value_over_depth"] / parker.sz["book_sale_value"] * 100, 2)
                          if parker.sz["book_sale_value"] > 0 else 0.0} if parker is not None else {})},
        "accepted_positions": len(factor),
        "period_days": span_days,
    }
    if want_exposure:
        pf["exposure"] = {"curve": exp_curve, "flat_time_pct": round(buckets[0] / total_s * 100, 1),
                          "low_time_pct": round(buckets[1] / total_s * 100, 1),
                          "mid_time_pct": round(buckets[2] / total_s * 100, 1),
                          "high_time_pct": round(buckets[3] / total_s * 100, 1),
                          "exposure_seconds_area": exp_area, "invested_rial_seconds": inv_area, "total_seconds": total_s}
    ds = sorted(curve)
    curve_list = [[d, round(curve[d], 0)] for d in ds]
    return accepted, pf, curve_list, skipped


# --------------------------------------------------------------------------- #
#  Idle-capital parking ("fill")                                               #
# --------------------------------------------------------------------------- #

def _ts_to_dt(ts: int) -> tuple[int, int]:
    """(ordinal*86400 + seconds) -> (YYYYMMDD, HHMMSS)."""
    o, sec = divmod(int(ts), 86400)
    d = _dt.date.fromordinal(max(1, o))
    return d.year * 10000 + d.month * 100 + d.day, (sec // 3600) * 10000 + (sec // 60 % 60) * 100 + sec % 60


class _Parker:
    """Put idle cash to work in the best-ranked fund, inside the SAME capital pool as the normal trades.

    Driven by ``_replay``: it is told every fund snapshot (``step``), may be asked to hand cash back
    (``make_room``) when a normal entry needs it, and is flushed at the end of the data.

      * candidate at a snapshot: fresh quote, in session, not the fund's last snapshot, no same-day re-entry,
        mean-reversion and market-fall gates respected, not held by a normal trade, and the fund trades at or
        below its own norm + ``fill_max_rel_pct`` (a fund at a premium is never bought);
      * "best" = the lowest bubble versus its own norm among candidates seen in the last 90 minutes;
      * size = ``position_pct`` of book capital, limited by idle cash and by the volume cap — and, with a real
        book, by what keeps the AVERAGE price of the asks walked within the entry limit (a partial buy, if that
        part is still worth 1/20 of a position); a "hold" switch sells only as much of the held fund as the
        buy needs (all of it when the rest would be smaller than 1/20 of a position);
      * exit = time limit / stop-loss (same rules as normal trades), the fund trading ``fill_exit_rel_pct`` above
        its norm, rotation (a normal entry needs the cash — or the same fund), or the end of the data.
    Parked trades are ``Trade`` objects with ``origin == "fill"``.
    """

    @staticmethod
    def prepare(loaded: list[dict]) -> dict:
        """Everything that depends only on the rows (not on the parameters): reusable across many replays."""
        rows = [l["rows"] for l in loaded]
        rel = [[r[4] / r[3] - 1.0 for r in rr] for rr in rows]
        snaps = sorted((_ord(r[1]) * 86400 + _sec(r[2]), k, i)
                       for k, rr in enumerate(rows) for i, r in enumerate(rr))
        groups: list[tuple] = []
        for ts, k, i in snaps:
            if groups and groups[-1][0] == ts:
                groups[-1][1].append((k, i))
            else:
                groups.append((ts, [(k, i)]))
        # executable-price corrections of the bubble (real book only): (ask − last)/fair to buy, (last − bid)/fair
        # to sell — fixed by the data, so computed once instead of at every step of every replay. Never negative:
        # a signal must hold on the last price AND be confirmed at the head of the opposite queue (best ask to
        # buy, best bid to sell); the book can only make it harder, never easier
        xb, xs = [], []
        for l, rr in zip(loaded, rows):
            bk = l.get("book")
            if not bk:
                xb.append(None)
                xs.append(None)
                continue
            b_, s_ = [], []
            for r in rr:
                f, last = r[3], r[4]
                a, b = _best(bk, r[1], r[2], 1, 0.0), _best(bk, r[1], r[2], 0, 0.0)
                b_.append(max(0.0, (a - last) / f) if a > 0 and f > 0 else 0.0)
                s_.append(max(0.0, (last - b) / f) if b > 0 and f > 0 else 0.0)
            xb.append(b_)
            xs.append(s_)
        return {"rows": rows, "rel": rel, "groups": groups, "xb": xb, "xs": xs}

    def __init__(self, loaded: list[dict], p: DiscountParams, crash_all: list | None, pre: dict | None = None):
        self.p = p
        self.loaded = loaded
        self.n = len(loaded)
        pre = pre or _Parker.prepare(loaded)
        self.rows = pre["rows"]
        self.labels = [l["label"] for l in loaded]
        self.book = [l.get("book") for l in loaded]         # real order book per fund (TSE dataset) or None
        self.k_of = {lab: k for k, lab in enumerate(self.labels)}
        self.rel = pre["rel"]
        # what candidates are RANKED by (best = lowest; switching compares it too). Normally the bubble itself;
        # the validation placebo passes independent surrogate series here while eligibility stays on the real bubble.
        self.rank = pre.get("rank") or self.rel
        self.xb = pre.get("xb") or [None] * self.n
        self.xs = pre.get("xs") or [None] * self.n
        # a fund whose latest snapshot carries a stale NAV is not traded at all — neither bought nor sold
        self.stale = [sorted(getattr(l.get("day_vol"), "stale", None) or []) for l in loaded]
        # ... nor while its NAV is older than the limit AT THE INSTANT of the trade (not only at its snapshot)
        self.max_nav_s = max(0, int(p.max_nav_age_min)) * 60
        self.nav_ts = []
        for l, rr in zip(loaded, self.rows):
            nt = getattr(l.get("day_vol"), "navts", None) or {}
            self.nav_ts.append([nt.get(r[0] * 86400 + _sec(r[2])) for r in rr] if nt else None)
        self.crash = crash_all
        self.mr = [l.get("mr") for l in loaded]
        self.groups = pre["groups"]
        self.gi = 0
        self.parked: dict[int, dict] = {}
        self.out: list[Trade] = []
        self.blocked_day: dict[int, int] = {}
        self.cand: dict[int, tuple | None] = {}
        self.cand_lim: dict[int, float] = {}          # units that keep the average buy price within the entry limit
        self.vol_used = [(0, 0.0)] * self.n           # (day ordinal, units traded by us that day) per fund
        self.sold_now: dict[tuple, float] = {}        # (fund, instant) -> units already sold into its bids then
        self.row_ts = [[r[0] * 86400 + _sec(r[2]) for r in rr] for rr in self.rows]
        self.cur_i = [-1] * self.n
        self.cur_ts = [0] * self.n                    # instant of the latest snapshot of each fund
        self.hold = p.fill_mode == "hold"
        self.switch = p.fill_switch_pct / 100.0
        self.min_hold_s = max(0, int(p.fill_min_hold_min)) * 60
        self.max_age_s = max(1, int(p.fill_quote_age_min)) * 60
        # sizing / liquidity diagnostics of the parker's own trades (merged into the replay's size_info)
        self.sz = {"n": 0, "ratio_sum": 0.0, "small": 0, "liq": 0, "cash": 0, "skip_cap": 0, "price": 0,
                   "sales_cut_at_depth": 0,
                   "partial_sales": 0, "topups": 0,
                   "sales": 0, "sales_over_cap": 0, "sale_value": 0.0, "sale_value_over_cap": 0.0,
                   # sales larger than the visible bids (the rest is assumed sold at the worst visible bid)
                   "book_sales": 0, "sales_over_depth": 0, "book_sale_value": 0.0, "sale_value_over_depth": 0.0}
        self.real_open: dict[str, int] = {}           # set by _replay: fund label -> open chunks of a NORMAL trade
        self.max_rel = p.fill_max_rel_pct / 100.0
        self.exit_rel = p.fill_exit_rel_pct / 100.0
        self.big = float(1 << 60)

    def _stale_now(self, j: int, T: int) -> bool:
        """Is fund ``j``'s NAV stale at instant ``T``: a snapshot dropped for its stale NAV came after the fund's
        latest valid snapshot (so its price can no longer be compared with a current NAV)?"""
        if self.max_nav_s and self.cur_i[j] >= 0 and self.nav_ts[j] is not None:
            nt = self.nav_ts[j][self.cur_i[j]]
            if nt is not None and T - nt > self.max_nav_s:
                return True                   # the NAV it would be traded on is too old by now
        lst = self.stale[j]
        if not lst:
            return False
        x = bisect.bisect_right(lst, T) - 1
        return x >= 0 and lst[x] > self.cur_ts[j]

    def _buy_adj(self, k: int, i: int, size: float, slot: float) -> tuple[float, float, bool]:
        """Bubble correction for BUYING fund ``k`` at row ``i`` an order of ``size`` rial (incl. fee; the whole
        position ``slot``, or what tops a held fund up to it):
        (average price of walking the ask levels for that size, capped by the volume cap − last) / fair, never
        negative — the book can only make a buy signal harder. 0 without a book.

        Returns (correction, unit limit, price ok). When the whole order would pay too much on average but the
        first levels are cheap enough, only the part that keeps the AVERAGE price at or below the entry limit is
        bought (the unit limit) — provided it is still worth at least 1/20 of ``slot``; the correction is
        then that of the smaller order. Unit limit = inf when the whole order is fine."""
        r = self.rel[k][i]
        bk = self.book[k]
        if not bk:
            return 0.0, _INF, r <= self.max_rel
        _o, d, t, fair, last, _f, _n = self.rows[k][i]
        asks = _book_side(bk, d, t, 1)
        if not asks or fair <= 0:
            return 0.0, _INF, r <= self.max_rel
        a1 = asks[0][0]
        bf = self.p.buy_fee
        want = size / (a1 * (1 + bf))
        cp = self._cap(k, d, t)
        if cp < want:
            want = cp
        got, avg, _w = _fill_lv(asks, want)
        px = avg if got > 0 else a1
        x = (px - last) / fair
        x = x if x > 0.0 else 0.0
        if r + x <= self.max_rel or r > self.max_rel:
            return x, _INF, r + x <= self.max_rel
        lim = _lim_units(asks, fair * (1 + self.max_rel))
        if lim <= 0:
            return x, _INF, False
        g2, a2, _w = _fill_lv(asks, lim)
        if g2 * a2 * (1 + bf) < MIN_ORDER_FRAC * slot:
            return x, _INF, False             # what fits under the limit is too small to be worth an order
        x2 = (a2 - last) / fair
        return (x2 if x2 > 0.0 else 0.0), lim, True

    def _sell_adj(self, j: int, i: int, units: float) -> float:
        """Bubble correction for SELLING ``units`` of fund ``j`` at row ``i``: (last − average price of walking the
        bid levels; beyond the visible depth at the worst bid) / fair, never negative. 0 without a book."""
        bk = self.book[j]
        if not bk:
            return 0.0
        _o, d, t, fair, last, _f, _n = self.rows[j][i]
        bids = _book_side(bk, d, t, 0)
        if not bids or fair <= 0:
            return 0.0
        got, avg, worst = _fill_lv(bids, units)
        if got < units:
            avg = (avg * got + worst * (units - got)) / units
        return max(0.0, (last - avg) / fair)

    def peek_ts(self):
        return self.groups[self.gi][0] if self.gi < len(self.groups) else None

    def pop_group(self):
        g = self.groups[self.gi]
        self.gi += 1
        return g

    def _cap(self, k: int, d: int, t: int | None = None) -> float:
        """Units still allowed for fund ``k`` at (d, t): the participation cap of the day so far minus what this
        book already traded in that fund that day (buys, top-ups and sales share one budget)."""
        c = _vol_cap(self.loaded[k]["day_vol"], self.p, d, t)
        u = self.vol_used[k]
        if u[0] == _ord(d):
            c -= u[1]
        return c if c > 0 else 0.0

    def _use(self, k: int, o: int, units: float) -> None:
        u = self.vol_used[k]
        self.vol_used[k] = (o, (u[1] if u[0] == o else 0.0) + units)

    def _xi(self, k: int, i: int, not_before: int | None = None):
        """Row index at which an order on fund ``k`` decided at its row ``i`` is filled: the ``exec_delay_snaps``-th next
        fresh snapshot of the same day (and, if given, not earlier than instant ``not_before``). None = no fill today."""
        dl = max(0, int(self.p.exec_delay_snaps))
        rows = self.rows[k]
        if dl <= 0:
            return i
        day, n = rows[i][1], 0
        for j in range(i + 1, len(rows)):
            r = rows[j]
            if r[1] != day:
                return None
            if self.p.require_fresh and not r[5]:
                continue
            n += 1
            if n >= dl and (not_before is None or r[0] * 86400 + _sec(r[2]) >= not_before):
                return j
        return None

    def _close(self, k: int, units: float, i: int, reason: str, at_ts: int | None = None,
               state: tuple | None = None) -> tuple[float, float]:
        """Sell ``units`` of the parked fund at the bid of its quote at snapshot ``i``.  ``at_ts`` (rotation)
        is the instant the cash is needed: the sale is booked at that instant with the latest known quote.
        ``state`` = (bids, asks) to sell into instead (the book at that instant minus what was already sold)."""
        p = self.p
        hs, bf, sf = p.half_spread_pct / 100.0, p.buy_fee, p.sell_fee
        pos = self.parked[k]
        o, d, t, nav, last, _f, nav_raw = self.rows[k][i]
        bk = self.book[k]
        if state is not None:
            bk = {(d, t): state}
        elif at_ts is not None and bk is not None and hasattr(bk, "at"):
            # the real book of the held fund at the very instant of the sale (not at its last snapshot)
            d2, t2 = _ts_to_dt(at_ts)
            st = bk.at(d2, t2)
            if st[0]:                         # bids at that instant (the sell side may be empty: a buying queue)
                bk = {(d, t): st}
        _u, px = _sell_exec(bk, d, t, units, last, hs)      # the quote's own book (before re-dating)
        mid = _book_mid(bk, d, t, last)
        bids = _book_side(bk, d, t, 0)
        if bids:
            depth = sum(v for _p, v in bids)
            self.sz["book_sales"] += 1
            self.sz["book_sale_value"] += units * px
            if units > depth + 1e-9:
                self.sz["sales_over_depth"] += 1
                self.sz["sale_value_over_depth"] += (units - depth) * px
        if at_ts is not None:
            d, t = _ts_to_dt(at_ts)
            o = _ord(d)
        # the position is made of lots (the first buy and any top-ups): sold first-in-first-out, one trade per lot
        full = units >= pos["units"] * (1 - 1e-12)
        left, dcash, dinv = units, 0.0, 0.0
        lots = pos["lots"]
        while lots:
            if not full and left <= 1e-9:
                break
            lot = lots[0]
            lu = lot["units"]
            q = lu if (full or left >= lu) else left
            cost_part = lot["cost"] * (q / lu)
            sell_n = q * px
            bfee, sfee = cost_part * bf, sell_n * sf
            net = sell_n - sfee - (cost_part + bfee)
            self.out.append(Trade(
                symbol=self.labels[k], entry_date=lot["d"], entry_time=lot["t"], exit_date=d, exit_time=t,
                volume=int(q), entry_price=round(lot["ask"], 2), exit_price=round(px, 2),
                nav_entry=round(lot["nav_raw"], 2), nav_exit=round(nav_raw, 2),
                disc_entry_pct=round((lot["ask"] / lot["nav_raw"] - 1) * 100, 4) if lot["nav_raw"] else 0,
                disc_exit_pct=round((px / nav_raw - 1) * 100, 4) if nav_raw else 0,
                rel_entry_pct=round((lot["ask"] / lot["fair"] - 1) * 100, 4) if lot["fair"] else 0,
                rel_exit_pct=round((px / nav - 1) * 100, 4) if nav else 0,
                base_pct=round((lot["fair"] / lot["nav_raw"] - 1) * 100, 4) if lot["nav_raw"] else 0,
                mr_score=lot["mr"], buy_notional=round(cost_part, 0), sell_notional=round(sell_n, 0),
                fees=round(bfee + sfee, 0), net_pnl=round(net, 0),
                net_pct=round(net / (cost_part + bfee) * 100, 4) if cost_part + bfee else 0,
                hold_days=max(0, _ord(d) - lot["o"]), exit_reason=reason, origin="fill",
                spread_in=(1 - lot["mid"] / lot["ask"]) if lot.get("mid") and lot["ask"] > 0 else None,
                spread_out=(mid / px - 1) if mid > 0 and px > 0 else None))
            lot["units"] -= q
            lot["cost"] -= cost_part
            if lot["units"] <= 1e-9:
                lots.pop(0)
            left -= q
            dcash += sell_n * (1 - sf)
            dinv -= cost_part
        pos["units"] -= units
        pos["cost"] += dinv
        if pos["units"] <= 1e-9:
            del self.parked[k]
        self._use(k, o, units)
        return dcash, dinv

    def mtm(self, cash: float, invested: float) -> float:
        """Liquidation value of the book now: cash + every parked position at its latest bid, net of the sell fee."""
        p = self.p
        hs, sf = p.half_spread_pct / 100.0, p.sell_fee
        v = cash
        for k, pos in self.parked.items():
            i = self.cur_i[k]
            if i < 0:
                v += pos["cost"]
                continue
            _o, d, t, _n, last, _f, _r = self.rows[k][i]
            v += pos["units"] * _best(self.book[k], d, t, 0, last * (1 - hs)) * (1 - sf)
        return v

    def make_room(self, symbol: str, need_cash: float, cash: float, invested: float, ts: int) -> tuple[float, float]:
        """A normal entry on ``symbol`` needs ``need_cash`` at instant ``ts``: hand back the same fund, then the
        biggest others (sold at the latest known bid)."""
        k = self.k_of.get(symbol)

        def row_at(x):                        # the fund's latest quote AT the instant (its snapshot at ts included)
            return bisect.bisect_right(self.row_ts[x], ts) - 1

        def sellable(x):                      # units the bids take right now (all of it without a real book)
            bk = self.book[x]
            if bk is None:
                return self.parked[x]["units"]
            if hasattr(bk, "at"):
                bids = bk.at(*_ts_to_dt(ts))[0]
            else:
                r = self.rows[x][row_at(x)]
                bids = _book_side(bk, r[1], r[2], 0)
            return min(self.parked[x]["units"], sum(v for _p, v in (bids or [])))
        # the same fund is always handed back: the normal entry itself happens on a snapshot with a current NAV
        if k is not None and k in self.parked and row_at(k) >= 0 and sellable(k) > 0:
            dc, di = self._close(k, sellable(k), row_at(k), "rotate", ts)
            cash, invested = cash + dc, invested + di
        tried = set()
        while cash < need_cash and self.parked:
            # a stale-NAV holding, or one with no bid right now, is not sold; never beyond the visible bids
            ok = [x for x in self.parked if x not in tried and not self._stale_now(x, ts) and row_at(x) >= 0
                  and sellable(x) > 0]
            if not ok:
                break
            j = max(ok, key=lambda x: self.parked[x]["cost"])
            tried.add(j)
            dc, di = self._close(j, sellable(j), row_at(j), "rotate", ts)
            cash, invested = cash + dc, invested + di
        return cash, invested

    def step(self, T: int, group: list, cash: float, invested: float) -> tuple[float, float]:
        p = self.p
        hs, bf = p.half_spread_pct / 100.0, p.buy_fee
        stop_s = p.stop_loss_pct / 100.0
        mr_on = p.mr_center != "off"
        mkt_on = self.crash is not None and market_on(p)
        for k, i in group:
            self.cur_i[k] = i
            self.cur_ts[k] = T
        # exits of parked positions ("hold" has none: it sells only to switch, see below)
        for k, i in group:
            if self.hold or k not in self.parked or (p.require_fresh and not self.rows[k][i][5]):
                continue
            o, d, t, nav, last, _f, nav_raw = self.rows[k][i]
            pos = self.parked[k]
            r = self.rel[k][i]
            bid = _best(self.book[k], d, t, 0, last * (1 - hs))
            reason = None
            if p.max_hold_days > 0 and o - pos["o"] >= p.max_hold_days:
                reason = "time"
            elif stop_s > 0 and ((p.stop_mode == "price" and bid <= pos["ask"] * (1 - stop_s))
                                 or (p.stop_mode == "nav_level" and r <= -stop_s)
                                 or (p.stop_mode not in ("price", "nav_level") and r <= pos["rel"] - stop_s)):
                reason = "stop"
            elif r - self._sell_adj(k, i, pos["units"]) >= self.exit_rel:   # at the average price of selling it all
                reason = "signal"
            if reason:
                jx = self._xi(k, i)                   # fill row (a later snapshot when a delay is modelled)
                if jx is None:
                    continue
                rj = self.rows[k][jx]
                units = min(pos["units"], self._cap(k, rj[1], rj[2]))
                if self.book[k] is not None:          # never beyond the visible bids (the rest is sold later)
                    units = min(units, sum(v for _p, v in (_book_side(self.book[k], rj[1], rj[2], 0) or [])))
                if units > 0:
                    dc, di = self._close(k, units, jx, reason)
                    cash, invested = cash + dc, invested + di
                    if k not in self.parked:
                        self.blocked_day[k] = rj[1]
        # the fund's data ends here: sell what is still parked (same convention as normal trades)
        for k, i in group:
            if k in self.parked and i == len(self.rows[k]) - 1:
                dc, di = self._close(k, self.parked[k]["units"], i, "end")
                cash, invested = cash + dc, invested + di
        # which funds are candidates right now — judged at the average price of buying the intended position
        slot_c = p.position_pct / 100.0 * (cash + invested) * (1 + bf)
        for k, i in group:
            if p.require_fresh and not self.rows[k][i][5]:
                continue
            d = self.rows[k][i][1]
            # a fund already held but below its target size is judged at the order that would top it up
            size = slot_c
            if k in self.parked:
                room = slot_c - self.parked[k]["cost"] * (1 + bf)
                if room >= MIN_ORDER_FRAC * slot_c:
                    size = room
            # at the average price of the order we would place (or of the part of it the entry limit allows)
            xa, lim, okp = self._buy_adj(k, i, size, slot_c)
            self.cand_lim[k] = lim
            ok = (i != len(self.rows[k]) - 1 and self.blocked_day.get(k) != d and okp
                  and not (mr_on and (self.mr[k] is None or self.mr[k][i] is None or self.mr[k][i] < p.mr_min_score))
                  and not (mkt_on and market_block(self.crash[k][i], p) is not None))
            self.cand[k] = (T, self.rank[k][i] + xa) if ok else None
        # entries: the lowest bubble first, only if it is also the best among recently seen candidates
        for k, i in sorted(group, key=lambda g: (self.cand.get(g[0]) or (0, self.rank[g[0]][g[1]]))[1]):
            c = self.cand.get(k)
            if c is None or c[0] != T or self.real_open.get(self.labels[k], 0) > 0:
                continue
            held = self.parked.get(k)          # held already: only topped up to its target size
            if held is not None and p.position_pct / 100.0 * (cash + invested) * (1 + bf) - held["cost"] * (1 + bf) \
                    < MIN_ORDER_FRAC * p.position_pct / 100.0 * (cash + invested) * (1 + bf):
                continue
            better = False
            for k2, c2 in self.cand.items():
                if k2 == k or c2 is None or T - c2[0] > self.max_age_s or k2 in self.parked \
                        or self.real_open.get(self.labels[k2], 0) > 0 or self._stale_now(k2, T):
                    continue
                if c2[1] < c[1] - 1e-12:
                    better = True
                    break
            if better:
                continue
            o, d, t, nav, last, _f, nav_raw = self.rows[k][i]
            lim = self.cand_lim.get(k, _INF)
            slot = p.position_pct / 100.0 * (cash + invested) * (1 + bf)
            target = slot - held["cost"] * (1 + bf) if held is not None else slot
            amount = min(target, cash)
            self._sale_ts = None
            if self.hold and slot > 0 and amount < MIN_ORDER_FRAC * slot:
                # no cash: sell the least attractive holding, but only if this candidate is clearly better —
                # and only if the candidate can then actually be bought (volume cap, depth, entry limit), or we
                # would sell for nothing
                cap_pre = min(self._cap(k, d, t), lim)
                if self.book[k] is not None:
                    cap_pre = min(cap_pre, sum(v for _p, v in (_book_side(self.book[k], d, t, 1) or [])))
                if cap_pre * _best(self.book[k], d, t, 1, last * (1 + hs)) * (1 + bf) < MIN_ORDER_FRAC * slot:
                    self.sz["skip_cap"] += 1
                    continue
                # the cash the buy needs: the intended order (volume cap, depth and entry limit) at its average price
                asks = _book_side(self.book[k], d, t, 1)
                if asks:
                    want = min(target / (asks[0][0] * (1 + bf)), self._cap(k, d, t), lim)
                    g_, a_, _w = _fill_lv(asks, want)
                    need = g_ * a_ * (1 + bf)
                else:
                    ask0 = last * (1 + hs)
                    need = min(target / (ask0 * (1 + bf)), self._cap(k, d, t)) * ask0 * (1 + bf)
                cash, invested = self._switch_out(k, i, T, cash, invested, need - cash)
                slot = p.position_pct / 100.0 * (cash + invested) * (1 + bf)
                target = slot - held["cost"] * (1 + bf) if held is not None else slot
                amount = min(target, cash)
            if slot <= 0 or amount < MIN_ORDER_FRAC * slot:
                continue
            jb = self._xi(k, i, not_before=self._sale_ts)       # the buy fills at the fund's next snapshot when a delay is modelled
            if jb is None:
                continue
            if jb != i:
                o, d, t, nav, last, _f, nav_raw = self.rows[k][jb]
            t_in = o * 86400 + _sec(t)
            ask = last * (1 + hs)
            cap_u = self._cap(k, d, t)
            units = min(amount / (ask * (1 + bf)), cap_u)
            lim_hit = False
            if self.book[k] is not None:
                # real book: walk the asks (never beyond the visible depth, nor beyond what keeps the average price
                # within the entry limit); keep the cost within the cash
                a1 = _best(self.book[k], d, t, 1, ask)
                want = min(amount / (a1 * (1 + bf)), cap_u)
                if lim < want:
                    want, lim_hit = lim, True
                units, ask = _buy_exec(self.book[k], d, t, want, last, hs)
                if units > 0 and units * ask * (1 + bf) > amount:
                    units, ask = _buy_exec(self.book[k], d, t, amount / (ask * (1 + bf)), last, hs)
                asks = _book_side(self.book[k], d, t, 1) or []
                cap_u = min(cap_u, sum(v for _p, v in asks))             # the visible depth also limits the size
            if units <= 0 or units * ask * (1 + bf) < MIN_ORDER_FRAC * slot:
                continue
            ratio = min(1.0, units * ask * (1 + bf) / target)
            self.sz["n"] += 1
            self.sz["ratio_sum"] += ratio
            if ratio < 0.5:
                self.sz["small"] += 1
            if ratio < 0.999:                 # what limited the size: the entry limit, the volume cap or the cash?
                if lim_hit and units >= lim * (1 - 1e-9):
                    self.sz["price"] += 1
                else:
                    self.sz["liq" if cap_u * ask * (1 + bf) < amount * 0.999 else "cash"] += 1
            mr_score = round(self.mr[k][i], 1) if mr_on and self.mr[k] and self.mr[k][i] is not None else None
            lot = {"units": units, "cost": units * ask, "ask": ask, "o": o, "d": d, "t": t, "nav_raw": nav_raw,
                   "fair": nav, "mr": mr_score, "mid": _book_mid(self.book[k], d, t, last)}
            if held is not None:
                # top-up: a new lot of the same position (its own trade record: own time, price and NAV). The
                # minimum-hold clock restarts (no unit is switched out sooner than that after it was bought); the
                # time limit keeps running from the first buy
                held["lots"].append(lot)
                held["ts"] = t_in
                held["units"] += units
                held["cost"] += units * ask
                self.sz["topups"] += 1
            else:
                self.parked[k] = {"units": units, "cost": units * ask, "ask": ask, "o": o, "d": d, "t": t, "ts": t_in,
                                  "nav_raw": nav_raw, "fair": nav, "rel": self.rel[k][i], "mr": mr_score,
                                  "lots": [dict(lot)]}
            cash -= units * ask * (1 + bf)
            invested += units * ask
            self._use(k, o, units)
        return cash, invested

    def _units_to_sell(self, j: int, i: int, need: float, slot: float, bids) -> float:
        """Units of held fund ``j`` to sell (quote of row ``i``, bid levels ``bids`` or None) so the proceeds net of
        fees cover ``need`` rial — walked line by line over the bids. The whole holding when what would be left is
        smaller than a minimum position (1/20 of ``slot``): no crumbs are kept."""
        p = self.p
        total = self.parked[j]["units"]
        last = self.rows[j][i][4]
        if bids:
            u = _units_for_cash(bids, need, p.sell_fee, total)
        else:
            per = last * (1 - p.half_spread_pct / 100.0) * (1 - p.sell_fee)
            u = min(total, need / per) if per > 0 else total
        if (total - u) * last < MIN_ORDER_FRAC * slot:
            u = total
        return u

    def _switch_out(self, k: int, i: int, T: int, cash: float, invested: float,
                    need: float) -> tuple[float, float]:
        """"hold": sell the held fund with the HIGHEST current bubble — provided candidate ``k`` is at least
        ``fill_switch_pct`` points below it (and the held fund's latest quote is recent enough to be sold at).
        Only as much of it is sold as the buy of ``k`` needs (``need`` rial beyond the cash at hand)."""
        if need <= 0:
            return cash, invested
        p = self.p
        slot = p.position_pct / 100.0 * (cash + invested) * (1 + p.buy_fee)
        worst, w_rel = None, None
        for j in self.parked:
            if j == k or self.cur_i[j] < 0 or T - self.cur_ts[j] > self.max_age_s:
                continue
            if self.parked[j]["ts"] > T:
                continue                      # its (delayed) buy has not filled yet
            if self.min_hold_s and T - self.parked[j]["ts"] < self.min_hold_s:
                continue                      # bought too recently to be switched out
            if self._stale_now(j, T):
                continue                      # its NAV is stale right now: not sold
            # at the average price of selling what the switch needs (walking the bids of its latest snapshot)
            ci = self.cur_i[j]
            rj = self.rows[j][ci]
            bj = _book_side(self.book[j], rj[1], rj[2], 0)
            u = self._units_to_sell(j, ci, need, slot, bj)
            if bj:
                u = min(u, sum(v for _p, v in bj))     # never more than the visible bids
            r = self.rank[j][ci] - self._sell_adj(j, ci, u)
            if w_rel is None or r > w_rel:
                worst, w_rel = j, r
        # the candidate's value as judged this instant (average price of buying the intended position)
        if worst is None or self.cand[k][1] > w_rel - self.switch:
            return cash, invested
        pw = self.parked[worst]
        if self.p.exec_delay_snaps > 0:
            # the sale fills at the held fund's next snapshot; the buy not before that instant (so the cash exists)
            ja = self._xi(worst, self.cur_i[worst])
            if ja is None:
                return cash, invested
            ra = self.rows[worst][ja]
            ta = ra[0] * 86400 + _sec(ra[2])
            if self._xi(k, i, not_before=ta) is None:
                return cash, invested
            self._sale_ts = ta
            sale_i, at_ts = ja, None
        else:
            sale_i, at_ts = self.cur_i[worst], T
        rs = self.rows[worst][sale_i]
        # the sale must free enough cash for the new position (a buy below 1/20 of its target is not placed):
        # never sell for nothing
        if cash + pw["units"] * rs[4] * (1 - p.half_spread_pct / 100.0) * (1 - p.sell_fee) < MIN_ORDER_FRAC * slot:
            self._sale_ts = None
            return cash, invested
        # how much to sell, line by line over the bids the sale will actually meet (same book as ``_close``)
        bk = self.book[worst]
        sbids, sasks = None, None
        if at_ts is not None and bk is not None and hasattr(bk, "at"):
            st = bk.at(*_ts_to_dt(at_ts))
            if not st[0]:                     # no bid at the instant of the sale: nothing can be sold now
                self._sale_ts = None
                return cash, invested
            sbids, sasks = st[0], st[1]
        if sbids is None and bk:
            sbids, sasks = _book_side(bk, rs[1], rs[2], 0), _book_side(bk, rs[1], rs[2], 1)
            if not sbids:                     # a real book with no bid: nothing can be sold
                self._sale_ts = None
                return cash, invested
        state = None
        if sbids:
            # another switch may already have sold into these bids at this same instant: what is left of them
            inst = at_ts if at_ts is not None else rs[0] * 86400 + _sec(rs[2])
            used = self.sold_now.get((worst, inst), 0.0)
            if used > 0:
                sbids = _consume(sbids, used)
                if not sbids:
                    self._sale_ts = None
                    return cash, invested
            state = (sbids, sasks or [])
        units = self._units_to_sell(worst, sale_i, need, slot, sbids)
        if sbids:
            # never beyond the visible bids: what they cannot take stays held (the queue refills; sold later)
            depth = sum(v for _p, v in sbids)
            if units > depth:
                units = depth
                self.sz["sales_cut_at_depth"] += 1
                if cash + units * rs[4] * (1 - p.half_spread_pct / 100.0) * (1 - p.sell_fee) < MIN_ORDER_FRAC * slot:
                    self._sale_ts = None
                    return cash, invested         # what the bids take would not pay for a minimum buy
        if units < pw["units"]:
            self.sz["partial_sales"] += 1
        cap_u = self._cap(worst, rs[1], rs[2])
        val = units * rs[4]
        self.sz["sales"] += 1
        self.sz["sale_value"] += val
        if units > cap_u:                     # more than the volume cap would let us sell at once (still sold)
            self.sz["sales_over_cap"] += 1
            self.sz["sale_value_over_cap"] += val * (1 - cap_u / units)
        if state is not None:
            self.sold_now[(worst, inst)] = self.sold_now.get((worst, inst), 0.0) + units
        dc, di = self._close(worst, units, sale_i, "rotate", at_ts, state)
        return cash + dc, invested + di

    def flush(self, cash: float, invested: float) -> tuple[float, float]:
        """Safety net: anything still parked after the last snapshot (e.g. a partial exit left over)."""
        for k in list(self.parked):
            if self.cur_i[k] >= 0:
                dc, di = self._close(k, self.parked[k]["units"], len(self.rows[k]) - 1, "end")
                cash, invested = cash + dc, invested + di
        return cash, invested


def _nav_ages(trade_dicts: list[dict], loaded: list[dict]) -> None:
    """Independent check written into every trade: how old the fund's NAV was at the instant of the buy and of the
    sale (minutes) — from the raw NAV file, the latest snapshot at or before that instant, stale ones included."""
    idx = {}
    for l in loaded:
        ts, nts = [], []
        for r in l.get("raw") or []:
            d, t, _nav, nav_d, _last, _vol, nav_t = r
            ts.append(_ord(d) * 86400 + _sec(t))
            nts.append(_ord(nav_d) * 86400 + _sec(nav_t) if nav_d and nav_t else None)
        idx[l["label"]] = (ts, nts)

    def age(sym, d, t):
        ts, nts = idx.get(sym, ([], []))
        T = _ord(d) * 86400 + _sec(t)
        j = bisect.bisect_right(ts, T) - 1
        if j < 0 or nts[j] is None:
            return None
        return round((T - nts[j]) / 60.0, 1)
    for t in trade_dicts:
        t["nav_age_in_min"] = age(t["symbol"], t["entry_date"], t["entry_time"])
        t["nav_age_out_min"] = age(t["symbol"], t["exit_date"], t["exit_time"])


def _portfolio_summary(trades: list[Trade], p: DiscountParams, d0: int, d1: int, want_exposure: bool = False,
                       fill: dict | None = None, marks: list | None = None):
    accepted, pf, curve, skipped = _replay(trades, p, d0, d1, want_exposure, fill, marks)
    s = _summarize(accepted, p.initial_capital)
    s.update(pf)
    s["max_drawdown_pct"] = pf["max_equity_drawdown_pct"]
    return accepted, s, curve


def _per_symbol(trades: list[Trade], capital: float) -> list[dict]:
    by: dict[str, list[Trade]] = {}
    for t in trades:
        by.setdefault(t.symbol, []).append(t)
    out = []
    for sym, ts in by.items():
        s = _summarize(ts, capital)
        out.append({"symbol": sym, "trade_count": s["trade_count"],
                    "win_rate": s["win_rate"], "total_net_pnl": s["total_net_pnl"],
                    "total_return_pct": s["total_return_pct"],
                    "annualized_pct": s["annualized_pct"],
                    "avg_hold_days": s["avg_hold_days"]})
    out.sort(key=lambda r: -r["total_net_pnl"])
    return out


# --------------------------------------------------------------------------- #
#  Passive benchmark: equal-weight index of the selected funds                 #
# --------------------------------------------------------------------------- #

TRADING_DAYS = 240          # Tehran market: ~240 trading days a year


def _daily_series(raw: list[tuple], p: DiscountParams) -> tuple[dict, dict]:
    """Raw snapshots -> ({date: end-of-day traded price}, {date: end-of-day NAV})."""
    price: dict[int, float] = {}
    nav: dict[int, float] = {}
    windows = _day_windows(raw) if p.session_mode != "fixed" else {}
    for d, t, n, nav_d, last, vol, _nt in raw:        # rows arrive in time order
        if n and n > 0:
            nav[d] = n
        if last and last > 0 and (vol or 0) > 0 and _in_session(p, windows.get(d), t):
            price[d] = last
    return price, nav


def _returns_by_date(series: list[dict]) -> tuple[int | None, dict[int, dict[int, float]]]:
    """{date: {fund_index: return}} from per-fund price series.

    A return is vs the fund's own previous observation (across any gap — a market holiday or a pause in the data
    collection must not erase the move made meanwhile); returns beyond ±30% are treated as data errors and dropped.
    """
    by_date: dict[int, dict[int, float]] = {}
    first = None
    for k, ser in enumerate(series):
        ds = sorted(ser)
        if not ds:
            continue
        first = ds[0] if first is None else min(first, ds[0])
        for a, b in zip(ds, ds[1:]):
            r = ser[b] / ser[a] - 1.0
            if abs(r) <= 0.30:
                by_date.setdefault(b, {})[k] = r
    return first, by_date


def _equal_weight_index(series: list[dict]) -> tuple[list[tuple[int, float]], list[int]]:
    """Theoretical daily-rebalanced equal-weight index (level 1.0 at the first
    observation, NO trading costs): each day's return is the mean return of every
    fund observed that day.  Returns ([(date, level)], [n_funds per day])."""
    first, by_date = _returns_by_date(series)
    if first is None:
        return [], []
    level = 1.0
    out = [(first, 1.0)]
    counts = []
    for d in sorted(by_date):
        rs = list(by_date[d].values())
        level *= 1.0 + sum(rs) / len(rs)
        out.append((d, level))
        counts.append(len(rs))
    return out, counts


def _rebalanced_with_fees(series: list[dict], initial: float, bf: float, sf: float) -> dict:
    """Passive account that REALLY rebalances to equal weights every day and pays
    the buy fee on every purchase and the sell fee on every sale.

    Day-1: ``initial`` is invested (buy fee).  Each day the funds observed that day
    grow by their return, then are trimmed/topped-up to equal weight (sell fee on
    what is sold, buy fee on what is bought).  Funds with no observation that day
    are left untouched.  On the last date everything is sold (sell fee).
    """
    first, by_date = _returns_by_date(series)
    if first is None or not by_date:
        return {}
    hold: dict[int, float] = {}
    fees = 0.0
    turnover: list[float] = []                 # traded value / portfolio value, per day
    curve: list[tuple[int, float]] = [(first, float(initial))]
    # day 1: spend the initial cash equally on the funds that already trade
    start_pool = [k for k, ser in enumerate(series) if first in ser]
    if not start_pool:
        return {}
    spend = initial / (1.0 + bf)
    for k in start_pool:
        hold[k] = spend / len(start_pool)
    fees += spend * bf
    for d in sorted(by_date):
        rets = by_date[d]
        for k, r in rets.items():              # grow what we hold
            if k in hold:
                hold[k] *= 1.0 + r
        pool = list(rets)                      # funds we equalise today
        base = sum(hold.get(k, 0.0) for k in pool)
        n = len(pool)
        if n == 0 or base <= 0:
            continue
        tgt = base / n
        buys = sum(max(tgt - hold.get(k, 0.0), 0.0) for k in pool)
        sells = sum(max(hold.get(k, 0.0) - tgt, 0.0) for k in pool)
        fee = buys * bf + sells * sf
        tgt = (base - fee) / n                 # fees are paid out of the pool
        for k in pool:
            hold[k] = tgt
        fees += fee
        total = sum(hold.values())
        if total > 0:
            turnover.append((buys + sells) / total)
        curve.append((d, total))
    last_d = curve[-1][0]
    total = sum(hold.values())
    exit_fee = total * sf                      # sell everything at the end
    fees += exit_fee
    curve[-1] = (last_d, total - exit_fee)
    st = _level_stats(curve)
    st.update({
        "final_capital": round(total - exit_fee, 0),
        "fees_total": round(fees, 0),
        "avg_daily_turnover_pct": round(sum(turnover) / len(turnover) * 100, 2) if turnover else 0,
    })
    return {"stats": st, "curve": curve}


def _level_stats(levels: list[tuple[int, float]], daily: bool = True) -> dict:
    if len(levels) < 2:
        return {}
    d0, d1 = levels[0][0], levels[-1][0]
    total = levels[-1][1] / levels[0][1] - 1.0
    years = max(1, _ord(d1) - _ord(d0)) / 365.0
    cagr = ((1 + total) ** (1 / years) - 1) * 100 if years >= 30 / 365.0 and total > -1 else None
    rets = [b[1] / a[1] - 1.0 for a, b in zip(levels, levels[1:]) if a[1] > 0]
    vol = statistics.pstdev(rets) * (TRADING_DAYS ** 0.5) * 100 if len(rets) > 2 else 0.0
    peak, dd = levels[0][1], 0.0
    for _, v in levels:
        peak = max(peak, v)
        dd = max(dd, (peak - v) / peak if peak > 0 else 0.0)
    return {"total_return_pct": round(total * 100, 3),
            "cagr_pct": round(cagr, 2) if cagr is not None else None,
            "vol_pct": round(vol, 2), "max_dd_pct": round(dd * 100, 3),
            "up_days_pct": round(sum(1 for r in rets if r > 0) / len(rets) * 100, 1) if rets else 0}


def _buy_and_hold(series: list[dict], initial: float, bf: float, sf: float) -> dict:
    """Equal-weight buy-and-hold of the funds that trade within the first week of the period.

    ``initial`` capital is split equally; each fund is bought (incl. buy fee) on its first traded day in that week
    (its share waits as cash until then — a fund that simply did not trade on day 1 is not left out); a fund whose
    data ends is held at its last price; everything is sold (sell fee) at the end. Funds listed later are not part
    of it (there was nothing to buy at the start).
    """
    series = [s for s in series if s]
    if not series:
        return {}
    all_dates = sorted({d for s in series for d in s})
    d_first = all_dates[0]
    first_week = set(all_dates[:5])
    start = [s for s in series if min(s) in first_week]
    if not start:
        return {}
    per = initial / (1 + bf) / len(start)
    buy_d = [min(s) for s in start]
    units = [per / s[b] for s, b in zip(start, buy_d)]
    last_px = [s[b] for s, b in zip(start, buy_d)]
    curve = []
    for d in all_dates:
        tot = 0.0
        for k, s in enumerate(start):
            if d < buy_d[k]:
                tot += per * (1 + bf)              # not bought yet: its share is still cash
                continue
            if d in s:
                last_px[k] = s[d]
            tot += units[k] * last_px[k]
        curve.append((d, tot))
    final = curve[-1][1] * (1 - sf)
    d1 = curve[-1][0]
    years = max(1, _ord(d1) - _ord(d_first)) / 365.0
    ret = final / initial - 1.0
    cagr = ((1 + ret) ** (1 / years) - 1) * 100 if years >= 30 / 365.0 and ret > -1 else None
    peak, dd = curve[0][1], 0.0
    for _, v in curve:
        peak = max(peak, v)
        dd = max(dd, (peak - v) / peak if peak > 0 else 0.0)
    return {"funds": len(start), "final_capital": round(final, 0),
            "return_pct": round(ret * 100, 3),
            "cagr_pct": round(cagr, 2) if cagr is not None else None,
            "max_dd_pct": round(dd * 100, 3),
            "curve": [[d, round(v * (1 - sf), 0)] for d, v in curve]}   # value if sold that day (sell fee)


def build_benchmark(price_series: list[dict], nav_series: list[dict],
                    p: DiscountParams) -> dict | None:
    """Passive alternatives over the same funds and period (see module docstring)."""
    levels, counts = _equal_weight_index(price_series)
    if len(levels) < 2:
        return None
    init = p.initial_capital
    st = _level_stats(levels)                                  # theoretical, no costs
    st["final_capital"] = round(init * levels[-1][1], 0)
    st["avg_funds"] = round(sum(counts) / len(counts), 1) if counts else 0
    nav_levels, _ = _equal_weight_index(nav_series)
    nav_st = _level_stats(nav_levels)
    reb = _rebalanced_with_fees(price_series, init, p.buy_fee, p.sell_fee)
    if reb.get("stats") is not None:
        reb["stats"]["avg_funds"] = st["avg_funds"]
    curve_src = reb.get("curve") or [(d, init * lv) for d, lv in levels]
    curve = [[d, round(v, 0)] for d, v in curve_src]
    if len(curve) > 400:
        step = len(curve) / 400.0
        curve = [curve[int(i * step)] for i in range(400)] + [curve[-1]]
    bh = _buy_and_hold(price_series, init, p.buy_fee, p.sell_fee)
    bh_curve = bh.pop("curve", None) or []
    if len(bh_curve) > 400:
        step = len(bh_curve) / 400.0
        bh_curve = [bh_curve[int(i * step)] for i in range(400)] + [bh_curve[-1]]
    return {
        "first": levels[0][0], "last": levels[-1][0],
        "funds": sum(1 for s in price_series if len(s) >= 2),
        "rebalanced": reb.get("stats", {}),                    # daily rebalance WITH fees
        "buyhold": bh,
        "curve_buyhold": bh_curve,                             # the chart's passive line (buy once, hold)
        "nav_index": nav_st,
        "curve": curve,                                        # = the fee-paying account
    }


# --------------------------------------------------------------------------- #
#  Public: single backtest                                                     #
# --------------------------------------------------------------------------- #


_IDLE_LABELS = {
    "no_signal": "هیچ سیگنالی نبود (تخفیف به آستانهٔ ورود نرسید)",
    "nav_days": "NAV کهنه بود (تاریخ NAV قدیمی‌تر از حداکثر سن روزی): صندوق از فهرست کاندیداها حذف شد",
    "nav_min": "NAV کهنه بود (زمان محاسبهٔ NAV بیش از حداکثر دقیقه قبل): صندوق از فهرست کاندیداها حذف شد",
    "stale": "قیمت تازه نبود (حجم بالا نرفته بود)",
    "mr": "فیلتر بازگشت به میانگین صندوق را حذف کرد",
    "crash": "فیلتر ریزش بازار ورود را بست",
    "rally": "فیلتر صعود بازار ورود را بست",
    "same_day": "بلوک ورود مجدد در همان روزِ فروش",
    "last_snapshot": "آخرین اسنپ‌شات داده",
    "liquidity": "سیگنال بود ولی حجم روز اجازهٔ معامله نداد",
}


def _idle_info(loaded: list[dict], diags: list[dict], summary: dict, p: DiscountParams) -> dict | None:
    """Why was capital idle?  Counts of fund-snapshots at which a flat fund did not open a position,
    plus how large the positions that WERE opened were compared with the intended size."""
    if not loaded:
        return None
    tot: dict = {}
    for dg in diags:
        for k, v in dg.items():
            tot[k] = tot.get(k, 0) + v
    flat = tot.get("flat", 0)
    ps = {"rows": 0, "stale_days": 0, "stale_min": 0}
    for l in loaded:
        for k, v in (l.get("prep_stats") or {}).items():
            ps[k] = ps.get(k, 0) + v
    tot["nav_days"], tot["nav_min"] = ps["stale_days"], ps["stale_min"]
    flat_all = flat + ps["stale_days"] + ps["stale_min"]          # NAV-stale snapshots never reach the simulator
    reasons = []
    for k in ("no_signal", "nav_days", "nav_min", "stale", "mr", "crash", "rally", "same_day", "last_snapshot", "liquidity"):
        v = tot.get(k, 0)
        reasons.append({"code": k, "label": _IDLE_LABELS[k], "count": v,
                        "pct": round(v / flat_all * 100, 1) if flat_all else 0.0})
    reasons.sort(key=lambda r: -r["count"])
    gap = tot.get("gap_sum", 0.0) / tot["gap_n"] * 100 if tot.get("gap_n") else None
    per = []
    for l, dg in zip(loaded, diags):
        f = dg.get("flat", 0)
        per.append({"symbol": l["label"], "flat_snapshots": f,
                    "no_signal_pct": round(dg.get("no_signal", 0) / f * 100, 1) if f else 0.0,
                    "taken": dg.get("signal", 0)})
    si = summary.get("size_info") or {}
    return {"flat_snapshots": flat_all, "signals_taken": tot.get("signal", 0), "reasons": reasons,
            "nav_dropped_snapshots": ps["stale_days"] + ps["stale_min"],
            "avg_gap_to_threshold_pct": round(gap, 3) if gap is not None else None,
            "entry_threshold_pct": p.entry_discount_pct, "per_fund": per, "size": si,
            "skipped_positions": summary.get("skipped_positions"), "accepted_positions": summary.get("accepted_positions")}


def run_discount_backtest(db, cats: list[str] | None = None, symbols: list[str] | None = None,
                          start: int | None = None, end: int | None = None,
                          params: DiscountParams | None = None) -> dict:
    p = params or DiscountParams()
    import time as _time
    t_start = _time.time()
    _LOAD_T["raw"] = _LOAD_T["prep"] = 0.0
    try:
        import tse_dataset as _TD
        cs0 = dict(_TD.CACHE_STATS)
    except Exception:
        _TD, cs0 = None, None
    funds = _universe(db, cats, symbols)
    # returns (and the benchmarks) are measured from the end of the warm-up, never from inside it
    req_start = start
    start = effective_start(db, [sid for sid, _l in funds], start, end, p)
    warm_info = {"days": warmup_days(p), "requested_start": req_start, "effective_start": start,
                 "shifted": start != req_start}
    use_index = p.entry_mode in ("index", "both")
    raw_trades: list[Trade] = []
    tested = skipped_funds = 0
    price_series: list[dict] = []
    nav_series: list[dict] = []
    loaded: list[dict] = []
    for sid, label in funds:
        d = _load_ex(db, sid, start, end, p)
        ps, ns = _daily_series(d["raw"], p)
        price_series.append(ps)
        nav_series.append(ns)
        if not d["rows"]:
            skipped_funds += 1
            continue
        d["label"] = label
        loaded.append(d)
    tested = len(loaded)
    t_loaded = _time.time()
    _compute_mr(db, loaded, p, start, end)
    crash_all = None
    crash_info = None
    if market_on(p) and loaded:
        crash_all = _market_series([l["rows"] for l in loaded], _crash_groups(db, loaded, p), p)
        tot = sum(len(c) for c in crash_all)
        whys = [[market_block(v, p) for v in c] for c in crash_all]
        blocked = sum(1 for w in whys for x in w if x)
        crash_info = {"blocked_share_pct": round(blocked / tot * 100, 1) if tot else 0.0,
                      "blocked_snapshots": blocked, "snapshots": tot,
                      "fall_share_pct": round(sum(1 for w in whys for x in w if x == "crash") / tot * 100, 1) if tot else 0.0,
                      "rally_share_pct": round(sum(1 for w in whys for x in w if x == "rally") / tot * 100, 1) if tot else 0.0,
                      "per_fund": [{"symbol": l["label"], "blocked_pct": round(
                          sum(1 for x in w if x) / len(w) * 100, 1) if w else 0.0}
                          for l, w in zip(loaded, whys)]}
    diags: list[dict] = [{} for _ in loaded]
    mr_info = None
    if p.mr_center != "off":
        mr_info = sorted((_mr_summary(l["label"], l["rows"], l["mr"], p) for l in loaded),
                         key=lambda x: -(x["last_score"] if x["last_score"] is not None else -1))
    bubble = None
    if use_index and loaded:
        idx, curve_b, share = _bubble_index([l["rows"] for l in loaded], p)
        for fi, (l, ix) in enumerate(zip(loaded, idx)):
            raw_trades.extend(_simulate(l["label"], l["rows"], l["day_vol"], p, ix, None, l.get("mr"),
                                        crash_all[fi] if crash_all else None, diags[fi], l.get("book")))
        bubble = {"curve": curve_b, "share_below_entry_pct": round(share * 100, 1),
                  "entry_pct": p.index_entry_pct, "exit_pct": p.index_exit_pct}
    else:
        for fi, l in enumerate(loaded):
            raw_trades.extend(_simulate(l["label"], l["rows"], l["day_vol"], p, None, None, l.get("mr"),
                                        crash_all[fi] if crash_all else None, diags[fi], l.get("book")))
    dates = dataset_dates(db, [l["sid"] for l in loaded], start, end, p)
    d0 = dates[0] if dates else (start or 0)
    d1 = dates[-1] if dates else (end or 0)
    fill_ctx = {"loaded": loaded, "crash": crash_all} if (fill_on(p) and loaded) else None
    accepted, summary, curve = _portfolio_summary(raw_trades, p, d0, d1, want_exposure=True, fill=fill_ctx)
    exposure = summary.pop("exposure", None)
    fill_info = None
    if fill_ctx is not None:
        _a0, s0, _c0 = _portfolio_summary(raw_trades, replace(p, fill_mode="off"), d0, d1)
        parked = [t for t in accepted if t.origin == "fill"]
        net_fill = sum(t.net_pnl for t in parked)
        fill_info = {"enabled": True, "trades": len(parked), "wins": sum(1 for t in parked if t.net_pnl > 0),
                     "net_pnl": round(net_fill, 0), "fees": round(sum(t.fees for t in parked), 0),
                     "rotations": sum(1 for t in parked if t.exit_reason == "rotate"),
                     "avg_hold_days": round(sum(t.hold_days for t in parked) / len(parked), 1) if parked else 0,
                     "base_final_capital": s0["final_capital"], "base_return_pct": s0["portfolio_return_pct"],
                     "base_avg_exposure_pct": s0["avg_exposure_pct"], "base_drawdown_pct": s0["max_drawdown_pct"],
                     "final_capital": summary["final_capital"], "return_pct": summary["portfolio_return_pct"],
                     "avg_exposure_pct": summary["avg_exposure_pct"], "drawdown_pct": summary["max_drawdown_pct"]}
    if exposure is not None:
        ec = exposure["curve"]
        if len(ec) > 3000:
            step = len(ec) / 3000.0
            ec = [ec[int(i * step)] for i in range(3000)] + [ec[-1]]
        exposure["curve"] = ec
        exposure["funds"] = tested
        exposure["position_pct"] = p.position_pct
        exposure["ceiling_pct"] = round(min(100.0, tested * p.position_pct), 1)
        exposure["avg_pct"] = summary.get("avg_exposure_pct")
        exposure["peak_pct"] = summary.get("peak_exposure_pct")
    accepted.sort(key=lambda t: (t.entry_date, t.entry_time))
    if len(curve) > 400:                       # keep the payload small
        step = len(curve) / 400.0
        curve = [curve[int(i * step)] for i in range(400)] + [curve[-1]]
    idle_info = _idle_info(loaded, diags, summary, p)
    trade_dicts = [asdict(t) for t in accepted]
    _nav_ages(trade_dicts, loaded)
    from discount_explain import attribute_trades, explain_trades
    loss_causes = explain_trades(trade_dicts, loaded, p)        # adds "why" to every losing trade
    attribution = attribute_trades(trade_dicts, p, p.initial_capital)
    t_sim = _time.time()
    clock = None
    if p.dataset in ("tse", "hybrid") and loaded:
        import tse_dataset as TD
        try:
            clock = TD.clock_check(db, [(l["sid"], l["label"]) for l in loaded], start, end, trade_dicts)
        except Exception as e:                # a diagnostic must never break the backtest
            clock = {"error": str(e)}
    return {
        "cats": cats or [],
        "dataset": {"name": p.dataset, "grid_sec": p.tse_grid_sec if p.dataset == "tse" else None,
                    "days": len(dates), "first": d0, "last": d1, "clock": clock},
        # where the time went: reading / preparing the data vs simulating (+ explaining) vs the clock check
        "timing": {"load_s": round(t_loaded - t_start, 2), "read_s": round(_LOAD_T["raw"], 2),
                   "prep_s": round(_LOAD_T["prep"], 2), "sim_s": round(t_sim - t_loaded, 2),
                   "check_s": round(_time.time() - t_sim, 2), "total_s": round(_time.time() - t_start, 2),
                   "cache": ({k: (round(v - cs0[k], 2) if isinstance(v, float) else v - cs0[k])
                              for k, v in _TD.CACHE_STATS.items()} if cs0 is not None else None)},
        "funds_tested": tested, "funds_skipped": skipped_funds,
        "fund_labels": [l["label"] for l in loaded],
        "params": asdict(p),
        "period": [d0, d1],
        "warmup": warm_info,
        "nav_source": _nav_source_info(loaded),
        # unit splits taken out of the data (prices, NAVs and units of earlier days are in the latest units)
        "splits": [{"symbol": l["label"], "date": day, "factor": f} for l in loaded for day, f in SPLITS.get(l["sid"]) or []],
        "signals": len({(t.symbol, t.entry_date, t.entry_time) for t in raw_trades}),
        "trades": trade_dicts,
        "loss_causes": loss_causes,
        "attribution": attribution,
        "exposure": exposure,
        "crash_info": crash_info,
        "idle_info": idle_info,
        "fill_info": fill_info,
        "per_symbol": _per_symbol(accepted, p.initial_capital),
        "equity_curve": curve,
        "benchmark": build_benchmark(price_series, nav_series, p),
        "bubble_index": bubble,
        "mr_info": mr_info,
        "summary": summary,
    }


# --------------------------------------------------------------------------- #
#  Public: discount statistics (calibrate thresholds, spot stale NAVs)         #
# --------------------------------------------------------------------------- #

def bubble_series(db, cats: list[str] | None = None, symbols: list[str] | None = None,
                  start: int | None = None, end: int | None = None,
                  show: list[str] | None = None, min_share: float = 0.5,
                  max_show: int = 12, params: DiscountParams | None = None) -> dict:
    """Intraday bubble (price vs NAV, %) for charting.

    ``symbols`` / ``cats`` pick the universe that the simple-average index is built
    from (same selection as the backtest); ``show`` lists funds whose own series is
    returned as well (labels or "#id").  Bubble = last / NAV − 1 against the raw NAV;
    only snapshots with a fresh price and a usable NAV inside the session count.
    The index at an instant is the plain mean of the latest same-day bubble of every
    fund that has quoted so far (needs ``min_share`` of the funds, like the backtest).
    Points are [date, HHMMSS, bubble %].
    """
    base = params or DiscountParams()
    p = replace(base, baseline_days=0, require_fresh=True)
    funds = _universe(db, cats, symbols)
    want = {s.strip() for s in (show or []) if s.strip()}
    rows_by_fund, labels = [], []
    for sid, label in funds:
        raw = _raw_for(db, sid, start, end, p)[0]
        rows, _vol = _prep(raw, p)
        rows = [r for r in rows if r[5]]
        if rows:
            rows_by_fund.append(rows)
            labels.append((sid, label))
    out_funds = []
    if rows_by_fund:
        idx, curve, _share = _bubble_index(rows_by_fund, DiscountParams(
            baseline_days=0, index_min_share=min_share))
    else:
        idx, curve = [], []
    # the index as a time series (one point per distinct instant)
    pts: dict[tuple, float] = {}
    for rows, ix in zip(rows_by_fund, idx):
        for r, v in zip(rows, ix):
            if v is not None:
                pts[(r[1], r[2])] = v
    index_pts = [[d, t, round(v * 100, 4)] for (d, t), v in sorted(pts.items())]
    for (sid, label), rows in zip(labels, rows_by_fund):
        if label in want or str(sid) in want:
            out_funds.append({"symbol": label, "symbol_id": sid, "points": [
                [r[1], r[2], round((r[4] / r[6] - 1.0) * 100, 4)] for r in rows]})
    return {"funds_in_index": len(rows_by_fund), "index": index_pts,
            "daily_index": curve, "funds": out_funds[:max_show],
            "period": [min((r[0][1] for r in rows_by_fund), default=None),
                       max((r[-1][1] for r in rows_by_fund), default=None)]}


def _pct(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    i = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return sorted_vals[i]


def discount_stats(db, cats: list[str] | None = None, symbols: list[str] | None = None,
                   start: int | None = None, end: int | None = None,
                   params: DiscountParams | None = None) -> dict:
    """Per-fund distribution of (price/NAV − 1)% and NAV freshness, plus the fund's category."""
    p = params or DiscountParams()
    rows_out = []
    kinds = db.get_nav_symbol_category()
    for sid, label in _universe(db, cats, symbols):
        raw = _raw_for(db, sid, start, end, p)[0]
        if not raw:
            continue
        rows, _ = _prep(raw, replace(p, max_nav_age_days=-1, max_nav_age_min=0, baseline_days=0))
        rows = [r for r in rows if r[5]]                      # fresh only
        if len(rows) < 20:
            continue
        disc = sorted((last / nav - 1) * 100 for _, _, _, nav, last, _, _ in rows)
        # NAV freshness: age of the NAV at each raw snapshot, NAV changes per day
        ages, ages_min, changes, days = [], [], 0, set()
        prev = None
        for d, t, nav, nav_d, last, vol, nav_t in raw:
            if nav_d:
                ages.append(_ord(d) - _ord(nav_d))
                if nav_t:
                    ages_min.append(max(0.0, ((_ord(d) * 86400 + _sec(t)) - (_ord(nav_d) * 86400 + _sec(nav_t))) / 60.0))
            if prev is not None and nav != prev[0] and d == prev[1]:
                changes += 1
            prev = (nav, d)
            days.add(d)
        ent = -p.entry_discount_pct
        rows_out.append({
            "symbol": label, "category": kinds.get(sid, "other"),
            "snapshots": len(rows), "days": len(days),
            "median_disc_pct": round(_pct(disc, .5), 3),
            "p5_disc_pct": round(_pct(disc, .05), 3),
            "p95_disc_pct": round(_pct(disc, .95), 3),
            "share_below_entry_pct": round(sum(1 for x in disc if x <= ent) / len(disc) * 100, 1),
            "median_nav_age_days": statistics.median(ages) if ages else 0,
            "median_nav_age_min": round(statistics.median(ages_min), 1) if ages_min else None,
            "p95_nav_age_min": round(_pct(sorted(ages_min), .95), 1) if ages_min else None,
            "stale_share_pct": round(sum(1 for x in ages_min if p.max_nav_age_min > 0 and x > p.max_nav_age_min) / len(ages_min) * 100, 1) if ages_min else None,
            "nav_changes_per_day": round(changes / max(len(days), 1), 2),
        })
    rows_out.sort(key=lambda r: -r["share_below_entry_pct"])
    return {"cats": cats or [], "entry_discount_pct": p.entry_discount_pct,
            "funds": rows_out}


# --------------------------------------------------------------------------- #
#  Public: optimizer with out-of-sample (walk-forward style) check             #
# --------------------------------------------------------------------------- #

GRID_DEFAULT = {
    "entry_discount_pct": [0.5, 0.75, 1.0, 1.5, 2.0],
    "exit_discount_pct":  [0.5, 0.25, 0.0, -0.25],
    "max_hold_days":      [3, 7, 15, 30],
    "stop_loss_pct":      [0.0, 1.5, 3.0],
}

GRID_INDEX = {
    "index_entry_pct":    [0.1, 0.2, 0.3, 0.5, 1.0],
    "index_exit_pct":     [0.2, 0.1, 0.0, -0.1],
    "max_hold_days":      [3, 7, 15, 30],
    "stop_loss_pct":      [0.0, 1.5, 3.0],
}

METRICS = {
    "portfolio_return_pct": "بازده کل پرتفوی ٪ (سرمایهٔ نهایی)",
    "cagr_pct":             "بازده سالانهٔ مرکب ٪",
    "net_profit":           "سود خالص (ریال)",
    "annualized_pct":       "بازده سالانهٔ سرمایهٔ درگیر ٪",
    "profit_factor":        "Profit Factor",
}


def _combos(base: DiscountParams, grid: dict) -> list[DiscountParams]:
    keys = list(grid)
    out = []
    for vals in itertools.product(*(grid[k] for k in keys)):
        c = replace(base, **dict(zip(keys, vals)))
        if c.entry_mode == "index":
            if c.index_exit_pct >= c.index_entry_pct - 0.02:
                continue                  # index exit must be meaningfully above its entry
        elif c.exit_discount_pct >= c.entry_discount_pct - 0.05:
            continue                      # exit must be meaningfully above entry
        out.append(c)
    return out


def optimize_discount(db, cats: list[str] | None = None, symbols: list[str] | None = None,
                      start: int | None = None, end: int | None = None,
                      base: DiscountParams | None = None, opt_metric: str = "portfolio_return_pct",
                      min_trades: int = 30, test_frac: float = 0.3, top_n: int = 15,
                      grid: dict | None = None, progress: dict | None = None,
                      progress_lock: threading.Lock | None = None) -> dict:
    """Grid-search entry/exit/hold/stop on the first (1−test_frac) of the dates,
    then report each top combo's result on the untouched last ``test_frac``."""
    base = base or DiscountParams()
    if opt_metric not in METRICS:
        opt_metric = "portfolio_return_pct"
    use_index = base.entry_mode in ("index", "both")
    default_grid = GRID_INDEX if base.entry_mode == "index" else GRID_DEFAULT
    combos = _combos(base, grid or default_grid)
    funds = _universe(db, cats, symbols)
    dates = dataset_dates(db, [sid for sid, _l in funds], start, end, base)
    if len(dates) < 10 or not funds:
        return {"error": "داده برای بهینه‌سازی کافی نیست"}
    cut = dates[int(len(dates) * (1 - test_frac))] if 0 < test_frac < 1 else dates[-1]
    train_tr = [[] for _ in combos]
    test_tr = [[] for _ in combos]
    if progress is not None:
        with (progress_lock or threading.Lock()):
            progress.update(done=0, total=len(funds), combos=len(combos), phase="grid")

    def _run_fund(label, rows, day_vol, idx, mr=None, book=None):
        sel_tr = [i for i, r in enumerate(rows) if r[1] <= cut]
        sel_te = [i for i, r in enumerate(rows) if r[1] > cut]
        pick = lambda lst, sel: ([lst[i] for i in sel] if lst is not None else None)   # noqa: E731
        tr_rows, te_rows = pick(rows, sel_tr), pick(rows, sel_te)
        tr_idx, te_idx = pick(idx, sel_tr), pick(idx, sel_te)
        tr_mr, te_mr = pick(mr, sel_tr), pick(mr, sel_te)
        for ci, c in enumerate(combos):
            train_tr[ci].extend(_simulate(label, tr_rows, day_vol, c, tr_idx, None, tr_mr, book=book))
            if te_rows and test_frac > 0:
                test_tr[ci].extend(_simulate(label, te_rows, day_vol, c, te_idx, None, te_mr, book=book))

    loaded = []
    for k, (sid, label) in enumerate(funds):
        d = _load_ex(db, sid, start, end, base)
        if d["rows"]:
            d["label"] = label
            loaded.append(d)
        if progress is not None:
            with (progress_lock or threading.Lock()):
                progress["done"] = (k + 1) // 2                      # first half: loading
    _compute_mr(db, loaded, base, start, end)                         # independent of the grid
    idx_all = _bubble_index([l["rows"] for l in loaded], base)[0] if use_index else [None] * len(loaded)
    for k, (l, ix) in enumerate(zip(loaded, idx_all)):
        _run_fund(l["label"], l["rows"], l["day_vol"], ix, l.get("mr"), l.get("book"))
        if progress is not None:
            with (progress_lock or threading.Lock()):
                progress["done"] = len(funds) // 2 + (k + 1) * (len(funds) - len(funds) // 2) // max(len(loaded), 1)

    nxt = next((d for d in dates if d > cut), dates[-1])
    scored = []
    for ci, c in enumerate(combos):
        _, s_tr, _ = _portfolio_summary(train_tr[ci], c, dates[0], cut)
        if s_tr["trade_count"] < min_trades:
            continue
        _, s_te, _ = _portfolio_summary(test_tr[ci], c, nxt, dates[-1])
        sc = s_tr.get(opt_metric)
        scored.append({"params": asdict(c), "train": s_tr, "test": s_te,
                       "_score": sc if sc is not None else -1e18})
    scored.sort(key=lambda r: -r["_score"])
    for r in scored:
        r.pop("_score", None)
    return {
        "cats": cats or [], "funds": len(funds), "opt_metric": opt_metric,
        "entry_mode": base.entry_mode,
        "tested_combos": len(combos), "qualified_combos": len(scored),
        "min_trades": min_trades, "test_frac": test_frac,
        "train_range": [dates[0], cut], "test_range": [nxt, dates[-1]],
        "best": scored[0] if scored else None,
        "top": scored[:top_n],
    }
