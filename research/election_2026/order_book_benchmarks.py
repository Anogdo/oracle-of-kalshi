"""The order-book replay (order_book_2026.py) for all three pre-registered policies, at two sizes:

  pre-registered  10-lot, cap 5 lots, all 40 markets, the whole window (2026-10-31 00:00 .. 11-04 12:00 ET)
  as run live     the live runner's own schedule, read from its log: the markets it quoted, its lot (1, then 2 from
                  20:17 ET), the hours it was up (with its 16:06-17:00 ET kill-file gap), lone one-sided quotes
                  allowed only when they reduce inventory from 20:47 ET, and the policy fed position in its own lot
                  units, as deploy/election_mm.Runner.wanted does

Same simulator as order_book_2026.py (requote_calibration.Sim: queue position, 100 ms latency) and the live
requote rule (2c or more at once, 1c only after 5 s); decided markets settle at their result. Policies are
re-solved from frozen_policy.json and hash-checked, as score_2026.py does.

    uv run --project python python research/election_2026/order_book_benchmarks.py <filtered tape dir>
"""
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from kalshi_data.research import election_policy as ep  # noqa: E402
import requote_calibration as rc  # noqa: E402
import order_book_2026 as ob  # noqa: E402

SPEC = ob.SPEC
E0, E1 = ob.E0, ob.E1
EPS = 1e-9
RULE = "2c-now+persist-5s"

# the live run, from data_aws/election_mm_logs/election-mm-live.log (start / stop / kill events) and its order log
FIRST7 = ["CONTROLH-2026-R", "SENATETX-26-R", "KXBALANCEPOWERCOMBO-27FEB-RR", "SENATEMI-26-R", "CONTROLS-2026-R",
          "GOVPARTYTX-26-R", "GOVPARTYFL-26-R"]
SEL23 = FIRST7 + ["KXGOVCA-26-SHIL", "SENATEME-26-R", "SENATEOHS-26-D", "GOVPARTYNY-26-R", "SENATESC-26-D",
                  "GOVPARTYOH-26-R", "SENATEMN-26-R", "SENATEKS-26-D", "SENATEIA-26-R", "SENATENC-26-R",
                  "GOVPARTYMA-26-R", "SENATEFLS-26-D", "KXDSENATESEATS-27-ABOVE52", "GOVPARTYGA-26-R",
                  "SENATEGA-26-R", "GOVPARTYCA-26-R"]
TICK23 = ["CONTROLS-2026-R", "GOVPARTYFL-26-R", "GOVPARTYGA-26-R", "GOVPARTYIA-26-R", "GOVPARTYNV-26-D",
          "GOVPARTYOH-26-R", "GOVPARTYTX-26-R", "GOVPARTYWI-26-R", "KXCAWEALTHTAX-26", "KXDHOUSESEATS-27-249",
          "KXDSENATESEATS-27-ABOVE52", "KXMISENATE-26-MROG", "SENATEAK-26-R", "SENATEFLS-26-D", "SENATEIA-26-R",
          "SENATEKS-26-D", "SENATEME-26-R", "SENATEMI-26-R", "SENATEMS-26-D", "SENATENE-26-R", "SENATEOHS-26-D",
          "SENATESC-26-D", "SENATETX-26-R"]
# (from, to, lot, markets, lone quotes only if reducing)
LIVE = [(1793683522, 1793739977, 1, FIRST7, False),
        (1793743196, 1793747964, 1, FIRST7, False),
        (1793747965, 1793748671, 1, SEL23, False),
        (1793748671, 1793755031, 1, TICK23, False),
        (1793755032, 1793756834, 2, TICK23, False),
        (1793756835, E1, 2, TICK23, True)]


class Sched:
    def __init__(self, segs):
        self.segs = segs

    def at(self, t):
        for a, b, lot, _, two in self.segs:
            if a <= t < b:
                return lot, two
        return None, False


class LiveSim(rc.Sim):
    """rc.Sim with the lot, cap and up-time set by a schedule (None = always on at 10-lot)."""

    def __init__(self, pol, rule, sched=None, cap=5):
        super().__init__(pol, rule)
        self.sched, self.capl = sched, cap

    def lot(self, t):
        return (10, False) if self.sched is None else self.sched.at(t)

    def wanted(self, t, top):
        L, two = self.lot(t)
        b, a = top
        if L is None or not (0 < b < a < 1):
            return None, None
        mid = (b + a) / 2
        bid, ask = self.tab(t, mid, self.pos * self.tab.lot / L)
        capc = self.capl * L
        out = [None, None]
        if bid is not None:
            bid = min(bid, math.ceil(a * 100 - 1e-9) - 1)
            n = math.floor(min(L, capc - self.pos) + EPS)
            out[0] = (bid, n) if bid >= 1 and n >= 1 else None
        if ask is not None:
            ask = max(ask, math.floor(b * 100 + 1e-9) + 1)
            n = math.floor(min(L, capc + self.pos) + EPS)
            out[1] = (ask, n) if ask <= 99 and n >= 1 else None
        if two and (out[0] is None) != (out[1] is None):
            if out[0] is not None and not self.pos < -EPS:
                out[0] = None
            if out[1] is not None and not self.pos > EPS:
                out[1] = None
        return out[0], out[1]

    def on_trade(self, t, m, mid):
        L, _ = self.lot(t)
        if L is None:
            return
        rc.LOT, rc.CAP = L, self.capl                    # rc.Sim.on_trade caps fills at CAP * LOT
        super().on_trade(t, m, mid)


def main():
    tape = sys.argv[1]
    P = SPEC["parameters"]
    tickers = [m["ticker"] for m in SPEC["markets"]]
    sched = {m["ticker"]: m["schedule_unix"] for m in SPEC["markets"]}
    solved, pols = {}, {tk: {} for tk in tickers}
    fn = ep.Policy(P, [], E0, E1, False)
    assert fn.digest() == SPEC["policy_sha256"]["Feil-Nendel"]["all"]
    for tk in tickers:
        key = ",".join(str(int(s)) for s in sched[tk])
        for name, ctl, phi in (("event-aware (frozen)", "event-aware", None), ("event-aware, phi = 1", "event-aware, phi = 1", 1.0)):
            if (name, key) not in solved:
                pol = ep.Policy(P, sched[tk], E0, E1, True, phi)
                assert pol.digest() == SPEC["policy_sha256"][ctl][key], f"{ctl} {key}: hash mismatch"
                solved[(name, key)] = pol
            pols[tk][name] = solved[(name, key)]
        pols[tk]["Feil-Nendel"] = fn
    print("all policies re-solved and match the frozen hashes", flush=True)
    msgs = rc.load(tape, set(tickers))
    print(f"{len(msgs)} markets, {sum(len(v) for v in msgs.values()):,} messages\n", flush=True)
    in_live = {tk for seg in LIVE for tk in seg[3]}
    print("| size | policy | P&L (decided markets at settlement) | contracts | fills | spread capture | 5-min adverse | "
          "fills at our price / swept through |")
    print("|---|---|---|---|---|---|---|---|")
    per = {}
    for size in ("pre-registered (10-lot, 40 markets)", "as run live (1-2 lots, live markets and hours)"):
        for name in ("event-aware (frozen)", "event-aware, phi = 1", "Feil-Nendel"):
            tot = dict(flat=0.0, fills=0, contracts=0.0, spread=0.0, adv=0.0, at=0, through=0)
            for tk, v in msgs.items():
                if size.startswith("as run") and tk not in in_live:
                    continue
                s = LiveSim(pols[tk][name], RULE, None if size.startswith("pre") else Sched(
                    [seg for seg in LIVE if tk in seg[3]])).run(v, E0, E1)
                rep = s.report(E1)
                f = ob.flatten(s, tk)
                per[(size, name, tk)] = (f, rep["contracts"])
                tot["flat"] += f
                for k in ("fills", "contracts", "spread", "adv", "at", "through"):
                    tot[k] += rep[k]
            print(f"| {size} | {name} | ${tot['flat']:+,.2f} | {tot['contracts']:,.0f} | {tot['fills']:,} | "
                  f"${tot['spread']:+,.2f} | ${tot['adv']:+,.2f} | {tot['at']:,} / {tot['through']:,} |", flush=True)
    print("\nBy market, as run live (event-aware frozen):\n\n| market | P&L | contracts |\n|---|---|---|")
    for tk in sorted(in_live):
        f, c = per.get(("as run live (1-2 lots, live markets and hours)", "event-aware (frozen)", tk), (0, 0))
        print(f"| {tk} | ${f:+.2f} | {c:.0f} |")
    json.dump({"|".join(k): v for k, v in per.items()}, open(Path(__file__).with_name("order_book_benchmarks.json"), "w"))


if __name__ == "__main__":
    main()
