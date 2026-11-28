"""Where does Feil-Nendel's order-book-replay advantage over the frozen event-aware policy come from?

1. The tables themselves: each policy's quoted distance from the mid (flat position), far from any poll close and
   at the peak of a poll-close hazard bump.
2. The order-book replay (order_book_benchmarks.LiveSim, 10-lot, 40 markets, live requote rule), with every market's
   P&L attributed through time. Each bucket gets:
   - the spread captured by its fills (edge against the mid at the fill);
   - its inventory P&L (position x mid change);
   - the time each side was quoted and how far from the mid;
   - the time spent at or inside the touch.
   The step from the last mid to settlement is a bucket of its own. Buckets are ET clock periods, and each is split
   by whether the moment is inside a poll-close window (-10 .. +20 min around one of that market's scheduled
   closes, where the hazard bump lives).

    uv run --project python python research/election_2026/fn_advantage.py <filtered tape dir>
"""
import bisect
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import order_book_benchmarks as obb  # noqa: E402
from order_book_benchmarks import ep, ob, rc  # noqa: E402

SPEC, E0, E1 = obb.SPEC, obb.E0, obb.E1
ET = timezone(timedelta(hours=-5))
NAMES = ("event-aware (frozen)", "Feil-Nendel")
CLOCK = [("Sat 10-31 .. Mon 11-02", datetime(2026, 11, 3, tzinfo=ET)),
         ("Tue 11-03, before 6 pm", datetime(2026, 11, 3, 18, tzinfo=ET)),
         ("Tue 6 pm .. 9 pm", datetime(2026, 11, 3, 21, tzinfo=ET)),
         ("Tue 9 pm .. midnight", datetime(2026, 11, 4, tzinfo=ET)),
         ("Wed midnight .. noon", datetime(2026, 11, 4, 12, 1, tzinfo=ET))]
EDGES = [d.timestamp() for _, d in CLOCK]


def clock(t):
    return CLOCK[min(bisect.bisect_right(EDGES, t), len(CLOCK) - 1)][0]


class Rec(obb.LiveSim):
    """LiveSim that also records the quote state after each decision: (t, top, bid px, ask px)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.qlog = []

    def decide(self, t, top, tick):
        super().decide(t, top, tick)
        b, a = self.cur("bid"), self.cur("ask")
        self.qlog.append((t, top, b["px"] if b else None, a["px"] if a else None))


def table_quotes(pols, sched_one):
    """Distance of each quote from the mid (cents), flat, at a few mids: far from events vs at a bump peak."""
    far = sched_one[0] - 6 * 3600
    peak = sched_one[0] + ep.BUMP["lag_min"] * 60
    print("## 1. What the tables quote (flat position, cents from the mid: bid / ask)\n")
    print("| mid | event-aware, 6 h before the close | event-aware, at the bump peak | Feil-Nendel (any time) |")
    print("|---|---|---|---|")
    for mid in (0.1, 0.3, 0.5, 0.7, 0.9):
        row = []
        for name, T in (("event-aware (frozen)", far), ("event-aware (frozen)", peak), ("Feil-Nendel", far)):
            b, a = pols[name](T, mid, 0)
            row.append(f"{'–' if b is None else round(mid * 100 - b)} / {'–' if a is None else round(a - mid * 100)}")
        print(f"| {mid:.1f} | " + " | ".join(row) + " |")
    print()


def attribute(s, tk, sched):
    """Per bucket: spread, inventory, quoted seconds per side, sum of distance x seconds, seconds at/inside touch."""
    win = [(c - 600, c + 1200) for c in sched]

    def key(t):
        inb = any(a <= t < b for a, b in win)
        return clock(t), inb
    out = defaultdict(lambda: defaultdict(float))
    for t, q, px, mid in s.fills:
        k = key(t)
        out[k]["spread"] += -q * (px - mid) / 100
        out[k]["contracts"] += abs(q)
    ev = sorted([(t, 0, m) for t, m in s.mids] + [(t, 1, q) for t, q, _, _ in s.fills], key=lambda z: (z[0], z[1]))
    pos = 0.0; last = None
    for t, kind, x in ev:
        if kind == 0:
            if last is not None and pos:
                out[key(t)]["inventory"] += pos * (x - last) / 100
            last = x
        else:
            pos += x
    flat = ob.flatten(s, tk)
    end_mid = s.mids[-1][1] if s.mids else 50
    out[("settlement / exit", False)]["inventory"] += flat - (s.cash + s.pos * end_mid / 100)
    for i, (t, top, bp, ap) in enumerate(s.qlog):
        t2 = s.qlog[i + 1][0] if i + 1 < len(s.qlog) else E1
        dt = max(0.0, min(t2, E1) - t)
        if top is None or dt <= 0:
            continue
        k = key(t); o = out[k]
        mid = (top[0] + top[1]) * 50
        o["secs"] += dt
        for side, p in (("bid", bp), ("ask", ap)):
            if p is None:
                continue
            o[side + "_secs"] += dt
            o[side + "_dist"] += dt * (mid - p if side == "bid" else p - mid)
            touch = top[0] * 100 if side == "bid" else top[1] * 100
            if (side == "bid" and p >= touch - 1e-6) or (side == "ask" and p <= touch + 1e-6):
                o[side + "_touch"] += dt
    return out


def main():
    tape = sys.argv[1]
    P = SPEC["parameters"]
    sched = {m["ticker"]: m["schedule_unix"] for m in SPEC["markets"]}
    solved = {}
    fn = ep.Policy(P, [], E0, E1, False)
    assert fn.digest() == SPEC["policy_sha256"]["Feil-Nendel"]["all"]
    pols = {}
    for tk in sched:
        key = ",".join(str(int(x)) for x in sched[tk])
        if key not in solved:
            pol = ep.Policy(P, sched[tk], E0, E1, True, None)
            assert pol.digest() == SPEC["policy_sha256"]["event-aware"][key]
            solved[key] = pol
        pols[tk] = {"event-aware (frozen)": solved[key], "Feil-Nendel": fn}
    table_quotes(pols["SENATEMI-26-R"], sched["SENATEMI-26-R"])
    msgs = rc.load(tape, set(sched))
    agg = {n: defaultdict(lambda: defaultdict(float)) for n in NAMES}
    bym = {n: {} for n in NAMES}
    for tk, v in msgs.items():
        for n in NAMES:
            s = Rec(pols[tk][n], obb.RULE).run(v, E0, E1)
            a = attribute(s, tk, sched[tk])
            bym[n][tk] = sum(o["spread"] + o["inventory"] for o in a.values())
            for k, o in a.items():
                for f, x in o.items():
                    agg[n][k][f] += x
        print(f"  {tk}: EA {bym[NAMES[0]][tk]:+.2f}  FN {bym[NAMES[1]][tk]:+.2f}", file=sys.stderr, flush=True)

    def rows(group):
        keys = sorted({k for n in NAMES for k in agg[n]},
                      key=lambda k: ([c for c, _ in CLOCK] + ["settlement / exit"]).index(k[0]) * 2 + k[1])
        for k in keys:
            if group(k) is None:
                continue
            yield k
    print("## 2. Order-book replay attribution (10-lot, 40 markets, live requote rule)\n")
    print("Distances are cents from the mid, time-weighted while quoted; 'quoted' is the share of book-valid time each "
          "side rested; 'touch' the share of quoted time at or inside the best price.\n")
    print("| period | poll-close window | policy | P&L | spread | inventory | contracts | bid / ask quoted | "
          "mean distance bid / ask | at touch bid / ask |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for k in rows(lambda k: k):
        for n in NAMES:
            o = agg[n].get(k, {})
            secs = o.get("secs", 0)
            def sh(side):
                return f"{o.get(side + '_secs', 0) / secs:.0%}" if secs else "–"
            def ds(side):
                return f"{o.get(side + '_dist', 0) / o[side + '_secs']:.1f}" if o.get(side + "_secs") else "–"
            def tc(side):
                return f"{o.get(side + '_touch', 0) / o[side + '_secs']:.0%}" if o.get(side + "_secs") else "–"
            pnl = o.get("spread", 0) + o.get("inventory", 0)
            print(f"| {k[0]} | {'in' if k[1] else 'out'} | {'EA' if n.startswith('event') else 'FN'} | ${pnl:+.2f} | "
                  f"${o.get('spread', 0):+.2f} | ${o.get('inventory', 0):+.2f} | {o.get('contracts', 0):,.0f} | "
                  f"{sh('bid')} / {sh('ask')} | {ds('bid')} / {ds('ask')} | {tc('bid')} / {tc('ask')} |")
    print("\n## 3. By market (FN minus EA, largest differences first)\n")
    print("| market | scheduled closes | EA | FN | FN − EA |\n|---|---|---|---|---|")
    for tk in sorted(bym[NAMES[0]], key=lambda tk: -abs(bym[NAMES[1]][tk] - bym[NAMES[0]][tk])):
        a, b = bym[NAMES[0]][tk], bym[NAMES[1]][tk]
        print(f"| {tk} | {len(sched[tk])} | ${a:+.2f} | ${b:+.2f} | ${b - a:+.2f} |")
    print(f"| **total** | | ${sum(bym[NAMES[0]].values()):+.2f} | ${sum(bym[NAMES[1]].values()):+.2f} | "
          f"${sum(bym[NAMES[1]].values()) - sum(bym[NAMES[0]].values()):+.2f} |")


if __name__ == "__main__":
    main()
