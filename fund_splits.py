"""Unit splits (and reverse splits) of a fund: found in the data and taken out of it.

After an n-for-1 split the price and the NAV per unit both drop to 1/n overnight. Nothing was lost, but an unadjusted
backtest books it as a −(1 − 1/n) return. These funds have a daily price limit far below what is looked for here, so an
overnight jump to a whole multiple is a corporate action — provided the NAV makes the same jump (else it is a data
error, and is left alone).

Everything before the split is restated in today's units: price and NAV × factor, volume ÷ factor, and the same for the
order book. The NAV may be restated some days before or after the price: around the split the scale that fits the price
is used.
"""
from __future__ import annotations

import datetime as _dt
import math

NEAR_DAYS = 10            # calendar days around a split in which the NAV may still be / already be on the other scale
TOL = 0.15                # how far from a whole multiple the overnight move may be (the market moves too)


def _ord(d: int) -> int:
    return _dt.date(d // 10000, d // 100 % 100, d % 100).toordinal()


def _factor(ratio: float) -> float | None:
    """The split factor (1/n or n, n ≥ 2) an overnight price ratio corresponds to, None when it is no split."""
    if ratio <= 0:
        return None
    m = ratio if ratio > 1 else 1.0 / ratio
    n = round(m)
    if n < 2 or abs(m / n - 1.0) > TOL:
        return None
    return float(n) if ratio > 1 else 1.0 / n


def detect(raw: list[tuple]) -> list[tuple[int, float]]:
    """[(first day in the new units, factor)] from rows (date, time, nav, nav_date, price, volume, nav_time)."""
    px: dict[int, list] = {}
    nav: dict[int, float] = {}
    for r in raw:
        if r[4] and r[4] > 0:
            v = px.get(r[0])
            if v is None:
                px[r[0]] = [r[4], r[4]]
            else:
                v[1] = r[4]
        if r[2] and r[2] > 0:
            nav[r[0]] = r[2]
    days = sorted(px)
    out = []
    for a, b in zip(days, days[1:]):
        f = _factor(px[b][0] / px[a][1])
        # the day must also END on the new scale (a single wrong print is not a split)
        if f is None or _factor(px[b][1] / px[a][1]) != f or _ord(b) - _ord(a) > NEAR_DAYS:
            continue
        before = [nav[d] for d in sorted(nav) if d <= a and _ord(b) - _ord(d) <= 3 * NEAR_DAYS]
        after = [nav[d] for d in sorted(nav) if d >= b and _ord(d) - _ord(b) <= NEAR_DAYS]
        if before and after and _factor(after[-1] / before[0]) == f:
            out.append((b, f))
    return out


def cumulative(splits: list[tuple[int, float]], d: int) -> float:
    """What a price of day ``d`` is multiplied by to be in the latest units."""
    f = 1.0
    for day, k in splits:
        if d < day:
            f *= k
    return f


class AdjustedBook:
    """An order book read in the latest units (prices × factor, volumes ÷ factor); same interface as the original."""

    def __init__(self, book, splits):
        self._b, self._s, self._memo = book, splits, {}

    def __len__(self):
        return len(self._b)

    def __contains__(self, key):
        return key in self._b

    def _scale(self, key, st):
        f = cumulative(self._s, key[0])
        if st is None or f == 1.0:
            return st
        return tuple([[p * f, v / f] for p, v in side] for side in st)

    def _read(self, kind, key, get):
        k = (kind, key)
        if k not in self._memo:
            self._memo[k] = self._scale(key, get())
        return self._memo[k]

    def get(self, key, default=None):
        st = self._read("get", key, lambda: self._b.get(key))
        return default if st is None else st

    def __getitem__(self, key):
        st = self.get(key)
        if st is None:
            raise KeyError(key)
        return st

    def at(self, date: int, time: int):
        return self._read("at", (date, time), lambda: self._b.at(date, time))


def adjust(raw: list[tuple], book, splits: list[tuple[int, float]]):
    """(rows, book) in the latest units; the inputs are not modified (they may be cached)."""
    if not splits:
        return raw, book
    near = [(_ord(day), f) for day, f in splits]
    out = []
    memo: dict[int, tuple] = {}
    for d, t, nav, nav_d, last, vol, nav_t in raw:
        if d not in memo:
            o = _ord(d)
            # other scales the NAV may be on this day: not restated yet (after) or already restated (before)
            memo[d] = (cumulative(splits, d), [f if o >= day else 1.0 / f for day, f in near if abs(o - day) <= NEAR_DAYS])
        f, alts = memo[d]
        px = last * f if last else last
        nv = nav * f if nav else nav
        if alts and nv and nv > 0 and px and px > 0:
            nv = min([nv] + [nv * a for a in alts], key=lambda x: abs(math.log(x / px)))
        out.append((d, t, nv, nav_d, px, (vol / f if f != 1.0 else vol) if vol else vol, nav_t))
    return out, (AdjustedBook(book, splits) if book is not None else None)
