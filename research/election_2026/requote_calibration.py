"""Requote rule calibration for the live runner: the frozen policy replayed on the recorder's order-book tape with
queue position, under several rules for when to replace a resting quote.

Data: the recorder's raw WebSocket tape filtered to the 40 frozen markets (orderbook_snapshot / orderbook_delta /
trade). Policy: the frozen tables (deploy/election_mm.Table), frozen size (10-lot, cap 5 lots). Per market:

* The book is rebuilt from snapshots and deltas. The policy is consulted whenever the top of book changes, our
  position changes, or a minute boundary passes (its time grid).
* An order placed at price P becomes live LAT seconds later, behind the displayed size at P at that moment.
  A cancel takes effect LAT seconds later (the old order can still fill in between).
* Queue: a trade at our price consumes the queue ahead of us first, then us. A trade through our price (the level
  was swept) fills us in full. The size ahead only shrinks through trades at our price, or when the displayed level
  falls below it (cancellations are assumed to come from behind us first: pessimistic).
* P&L is marked to the mid at the end, with no exit fee. Spread capture = edge against the mid at the fill; adverse =
  the mid's move over the next 5 minutes, times our fill; inventory = the rest.

Rules (withdrawals, and quotes that would cross or lock the book, are always acted on at once):
  every-change  replace whenever the wanted price differs (1 s throttle per side) -- what is deployed now
  band-1c       keep the quote while |wanted - resting| <= 1c; replace at 2c or more
  persist-Ns    replace only after the wanted price has differed continuously for N s
  band+persist  2c or more: at once; a 1c difference: only if it persists 60 s
  2c-now+persist-5s  2c or more: at once; a 1c difference: only if it persists 5 s (deployed after this study)
  minute        only at minute boundaries (as the 1-minute replay does)

    python requote_calibration.py <filtered tape dir> <tables dir>
"""
from __future__ import annotations

import bisect
import glob
import gzip
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy"))
import election_mm as em  # noqa: E402

LOT, CAP = 10, 5
LAT = 0.10
EPS = 1e-9
RULES = ["every-change", "band-1c", "persist-2s", "persist-5s", "persist-10s", "persist-15s", "persist-30s", "band+persist", "2c-now+persist-5s", "minute"]


def load(tape_dir: str, tickers):
    """Messages per market, in receive order: (t, type, msg)."""
    by = defaultdict(list)
    for f in sorted(glob.glob(tape_dir + "/*.gz")):
        with gzip.open(f, "rt") as g:
            for line in g:
                x = json.loads(line)
                raw = x.get("raw") or {}
                t = raw.get("type")
                if t not in ("orderbook_snapshot", "orderbook_delta", "trade"):
                    continue
                m = raw.get("msg") or {}
                tk = m.get("market_ticker")
                if tk in tickers:
                    by[tk].append((x["rx_ns"] / 1e9, t, m))
    for v in by.values():
        v.sort(key=lambda z: z[0])
    return by


class Sim:
    def __init__(self, tab, rule):
        self.tab, self.rule = tab, rule
        self.yes, self.no = {}, {}                    # price (dollars, 4dp) -> size
        self.valid = False
        self.pos = 0.0; self.cash = 0.0
        self.o = {"bid": None, "ask": None}            # live order: dict(px, rem, ahead, t_live, t_dead)
        self.pending = []                              # (t_effective, side, order or None)
        self.want_since = {"bid": None, "ask": None}   # (px, since) of a differing wanted price
        self.last_eval_min = None
        self.n_place = self.n_replace = 0
        self.fills = []                                # (t, signed qty, px c, mid c)
        self.kinds = defaultdict(int); self.ahead_at_fill = []
        self.off = defaultdict(float); self.on_t = 0.0  # seconds a resting quote sat 1c / 2c+ away from the wanted price
        self.last_off_t = None; self.cur_off = {"bid": 0, "ask": 0}
        self.mids = []                                 # (t, mid c) on every top change

    # ---- book
    def top(self):
        if not self.yes or not self.no:
            return None
        b = max(self.yes); a = 1 - max(self.no)
        return (b, round(a, 4)) if b < a else None

    def level(self, side, px):
        """Displayed size at our price: a yes bid at px, or our yes ask px which rests as a no bid at 100 - px."""
        return self.yes.get(round(px / 100, 4), 0.0) if side == "bid" else self.no.get(round(1 - px / 100, 4), 0.0)

    # ---- orders
    def apply_pending(self, t):
        keep = []
        for te, side, order in self.pending:
            if te <= t:
                if order is None:
                    self.o[side] = None
                else:
                    order["ahead"] = self.level(side, order["px"])
                    self.o[side] = order
            else:
                keep.append((te, side, order))
        self.pending = keep

    def fill(self, t, side, n, px, mid):
        q = n if side == "bid" else -n
        self.pos += q; self.cash -= q * px / 100
        self.fills.append((t, q, px, mid))

    def on_trade(self, t, m, mid):
        p = float(m["yes_price_dollars"]) * 100; c = float(m["count_fp"]); taker = m["taker_side"]
        side = "bid" if taker == "no" else "ask"       # a taker selling yes hits bids; a taker buying yes lifts asks
        o = self.o[side]
        if o is None or o["rem"] <= EPS:
            return
        through = p < o["px"] - EPS if side == "bid" else p > o["px"] + EPS
        at = abs(p - o["px"]) < EPS
        if through:
            n = o["rem"]; kind = "through"
        elif at:
            kind = "at"; self.ahead_at_fill.append(o["ahead"])
            n = max(0.0, min(o["rem"], c - o["ahead"])); o["ahead"] = max(0.0, o["ahead"] - c)
        else:
            return
        cap_room = CAP * LOT - self.pos if side == "bid" else CAP * LOT + self.pos
        n = min(n, max(cap_room, 0))
        if n > EPS:
            o["rem"] -= n
            self.fill(t, side, n, o["px"], mid)
            self.kinds[kind] += 1
            if o["rem"] <= EPS:
                self.o[side] = None

    # ---- the policy and the requote rule
    def wanted(self, t, top):
        b, a = top
        if not (0 < b < a < 1):
            return None, None
        mid = (b + a) / 2
        bid, ask = self.tab.quote(t, mid, self.pos)
        out = {}
        if bid is not None:
            bid = min(bid, math.ceil(a * 100 - 1e-9) - 1)
            n = math.floor(min(LOT, CAP * LOT - self.pos) + EPS)
            out["bid"] = (bid, n) if bid >= 1 and n >= 1 else None
        else:
            out["bid"] = None
        if ask is not None:
            ask = max(ask, math.floor(b * 100 + 1e-9) + 1)
            n = math.floor(min(LOT, CAP * LOT + self.pos) + EPS)
            out["ask"] = (ask, n) if ask <= 99 and n >= 1 else None
        else:
            out["ask"] = None
        return out["bid"], out["ask"]

    def cur(self, side):
        """The order as it will be once pending actions land (what a live runner believes is resting)."""
        for te, s, order in reversed(self.pending):
            if s == side:
                return order
        return self.o[side]

    def decide(self, t, top, minute_tick):
        if self.last_off_t is not None:
            dt = t - self.last_off_t
            for side in ("bid", "ask"):
                k = self.cur_off[side]
                if k is not None:
                    self.on_t += dt
                    if k:
                        self.off[min(k, 2)] += dt
        self.last_off_t = t
        if top is None:
            want = {"bid": None, "ask": None}
        else:
            want = dict(zip(("bid", "ask"), self.wanted(t, top)))
        for side in ("bid", "ask"):
            w, o = want[side], self.cur(side)
            if w is None:
                self.want_since[side] = None
                if o is not None:
                    self.pending.append((t + LAT, side, None))
                continue
            if o is None:
                self.want_since[side] = None
                self.place(t, side, w)
                continue
            if o["px"] == w[0] and o["rem"] <= w[1] + EPS:
                self.want_since[side] = None
                continue
            b, a = top
            locks = (side == "bid" and o["px"] >= a * 100 - EPS) or (side == "ask" and o["px"] <= b * 100 + EPS)
            if o["rem"] > w[1] + EPS or locks:         # over the position cap, or the book moved onto us: act now
                self.replace(t, side, w)
                continue
            d = abs(w[0] - o["px"])
            ws = self.want_since[side]
            if ws is None or ws[0] != w[0]:
                ws = self.want_since[side] = (w[0], t)
            age = t - ws[1]
            r = self.rule
            go = {"every-change": t - o.get("t_placed", 0) >= 1.0,
                  "band-1c": d >= 2,
                  "persist-2s": age >= 2,
                  "persist-5s": age >= 5,
                  "persist-10s": age >= 10,
                  "persist-15s": age >= 15,
                  "persist-30s": age >= 30,
                  "band+persist": d >= 2 or age >= 60,
                  "2c-now+persist-5s": d >= 2 or age >= 5,
                  "minute": minute_tick}[r]
            if go:
                self.replace(t, side, w)
        for side in ("bid", "ask"):                      # state until the next decision: how far the quote sits off policy
            w, o = want[side], self.cur(side)
            self.cur_off[side] = abs(w[0] - o["px"]) if (w is not None and o is not None) else None

    def place(self, t, side, w):
        self.n_place += 1
        self.pending.append((t + LAT, side, dict(px=w[0], rem=float(w[1]), ahead=0.0, t_placed=t)))

    def replace(self, t, side, w):
        self.n_replace += 1
        self.want_since[side] = None
        self.pending.append((t + LAT, side, None))
        self.place(t, side, w)

    def run(self, msgs, t_start, t_end):
        last_top = None
        for t, typ, m in msgs:
            if t >= t_end:
                break
            self.apply_pending(t)
            mid = (last_top[0] + last_top[1]) * 50 if last_top else None
            if typ == "orderbook_snapshot":
                self.yes = {round(float(p), 4): float(q) for p, q in m.get("yes_dollars_fp") or [] if float(q) > EPS}
                self.no = {round(float(p), 4): float(q) for p, q in m.get("no_dollars_fp") or [] if float(q) > EPS}
                self.valid = True
            elif typ == "orderbook_delta":
                if not self.valid:
                    continue
                book = self.yes if m["side"] == "yes" else self.no
                p = round(float(m["price_dollars"]), 4)
                q = book.get(p, 0.0) + float(m["delta_fp"])
                if q > EPS:
                    book[p] = q
                else:
                    book.pop(p, None)
                for side in ("bid", "ask"):            # displayed level below our 'ahead': the excess left from ahead
                    o = self.o[side]
                    if o is not None:
                        o["ahead"] = min(o["ahead"], self.level(side, o["px"]))
            elif typ == "trade":
                if t >= t_start and mid is not None:
                    self.on_trade(t, m, mid)
                continue
            if t < t_start:
                last_top = self.top()
                continue
            top = self.top()
            minute = int(t // 60)
            tick = minute != self.last_eval_min
            if top != last_top or tick:
                self.decide(t, top, tick)
                self.last_eval_min = minute
                if top is not None:
                    self.mids.append((t, (top[0] + top[1]) * 50))
            last_top = top
        return self

    def report(self, t_end):
        ts = [x[0] for x in self.mids]

        def mid_at(T):
            j = bisect.bisect_right(ts, T) - 1
            return self.mids[j][1] if j >= 0 else None
        end_mid = mid_at(t_end) or 50
        pnl = self.cash + self.pos * end_mid / 100
        spread = sum(-q * (px - m) / 100 for _, q, px, m in self.fills)
        adv = sum(q * ((mid_at(T + 300) or m) - m) / 100 for T, q, _, m in self.fills)
        return dict(pnl=pnl, spread=spread, adv=adv, inv=pnl - spread - adv, contracts=sum(abs(q) for _, q, _, _ in self.fills),
                    fills=len(self.fills), places=self.n_place, replaces=self.n_replace, at=self.kinds["at"],
                    through=self.kinds["through"], on_t=self.on_t, off1=self.off[1], off2=self.off[2])


def main():
    tape, tdir = sys.argv[1], Path(sys.argv[2])
    man, tables = em.load_tables(tdir)
    msgs = load(tape, set(tables))
    t_first = min(v[0][0] for v in msgs.values())
    t_last = max(v[-1][0] for v in msgs.values())
    t_start = t_first + 600                              # warm-up: books from the first snapshots
    days = (t_last - t_start) / 86400
    print(f"{len(msgs)} markets, {sum(len(v) for v in msgs.values()):,} messages, {days:.2f} days "
          f"(LAT {LAT * 1000:.0f} ms, 10-lot, cap 5)\n")
    print("| rule | P&L | spread capture | 5-min adverse | inventory | fills (at our price / swept through) | contracts | "
          "replacements | per market-day | time 1c off policy | 2c+ off |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    per = {}
    for rule in RULES:
        tot = defaultdict(float)
        per[rule] = {}
        for tk, v in msgs.items():
            r = Sim(tables[tk], rule).run(v, t_start, t_last).report(t_last)
            per[rule][tk] = r
            for k, x in r.items():
                tot[k] += x
        on = max(tot["on_t"], 1)
        print(f"| {rule} | ${tot['pnl']:+.2f} | ${tot['spread']:+.2f} | ${tot['adv']:+.2f} | ${tot['inv']:+.2f} | "
              f"{tot['fills']:.0f} ({tot['at']:.0f} / {tot['through']:.0f}) | {tot['contracts']:.0f} | {tot['replaces']:.0f} | "
              f"{tot['replaces'] / len(msgs) / days:.1f} | {tot['off1'] / on:.1%} | {tot['off2'] / on:.1%} |")
    print("\nBy market (every-change vs band+persist), markets with fills:\n")
    print("| market | every-change P&L | fills | band+persist P&L | fills |\n|---|---|---|---|---|")
    for tk in sorted(msgs, key=lambda k: -per["every-change"][k]["contracts"]):
        a, b = per["every-change"][tk], per["band+persist"][tk]
        if a["fills"] or b["fills"]:
            print(f"| {tk} | ${a['pnl']:+.2f} | {a['fills']} | ${b['pnl']:+.2f} | {b['fills']} |")


if __name__ == "__main__":
    main()
