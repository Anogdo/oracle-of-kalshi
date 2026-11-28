"""Pre-registered secondary: the frozen policy replayed against the recorder's order-book tape, with queue position
(an order joins behind the displayed size at its price; it fills only once that is exhausted, or when the level is
swept). The simulator is requote_calibration.Sim (100 ms latency, pessimistic cancels); the tape starts at the
recorder's first snapshots on Oct 28 so books are valid when the window opens, and only fills inside the window
(2026-10-31 04:00 .. 2026-11-04 17:00 UTC) count. Each market's end position is flattened at the window end against
the touch with the taker fee, as the primary rule does.

    python order_book_2026.py <filtered tape dir> <tables dir>
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import requote_calibration as rc  # noqa: E402
from requote_calibration import em  # noqa: E402

SPEC = json.loads((Path(__file__).with_name("frozen_policy.json")).read_text())
E0, E1 = SPEC["evaluation"]["window_unix"]
TAKER = 0.07


import urllib.request
from datetime import datetime

_CACHE = Path("data_aws/election_score/markets_final.json")
if _CACHE.exists():
    _r = json.loads(_CACHE.read_text())
else:
    _r = json.load(urllib.request.urlopen("https://api.elections.kalshi.com/trade-api/v2/markets?limit=100&tickers=" +
                                          ",".join(m["ticker"] for m in SPEC["markets"]), timeout=30))
    _CACHE.write_text(json.dumps(_r))  # only markets decided by the window end are used, and those no longer change
RESULT = {}
for _m in _r["markets"]:
    ct = _m.get("close_time")
    if _m.get("result") in ("yes", "no") and ct and datetime.fromisoformat(ct.replace("Z", "+00:00")).timestamp() <= E1:
        RESULT[_m["ticker"]] = 1.0 if _m["result"] == "yes" else 0.0


def flatten(sim, tk=None):
    """A market decided by the window end settles at its result (no fee); otherwise flatten at the touch less the
    taker fee (or at the last mid when the book is empty)."""
    if tk in RESULT:
        return sim.cash + sim.pos * RESULT[tk]
    top = sim.top()
    if not sim.pos or top is None:
        last = sim.mids[-1][1] / 100 if sim.mids else 0.5
        return sim.cash + sim.pos * ((top[0] + top[1]) / 2 if top else last)
    b, a = top
    if sim.pos > 0:
        return sim.cash + sim.pos * (b - TAKER * b * (1 - b))
    return sim.cash + sim.pos * (a + TAKER * a * (1 - a))


def main():
    tape, tdir = sys.argv[1], Path(sys.argv[2])
    man, tables = em.load_tables(tdir)
    msgs = rc.load(tape, set(tables))
    print(f"{len(msgs)} markets, {sum(len(v) for v in msgs.values()):,} messages from the recorder\n")
    print("| requote rule | P&L (decided markets at settlement; others flattened, taker fee) | P&L marked at last mid (no settlement) | fills | contracts | spread capture | 5-min adverse | "
          "fills at our price / swept through |")
    print("|---|---|---|---|---|---|---|---|")
    for rule in ("every-change", "2c-now+persist-5s"):
        tot = dict(flat=0.0, pnl=0.0, fills=0, contracts=0.0, spread=0.0, adv=0.0, at=0, through=0)
        for tk, v in msgs.items():
            s = rc.Sim(tables[tk], rule).run(v, E0, E1)
            rep = s.report(E1)
            tot["flat"] += flatten(s, tk)
            for k in ("pnl", "fills", "contracts", "spread", "adv", "at", "through"):
                tot[k] += rep[k]
        print(f"| {rule} | ${tot['flat']:+,.2f} | ${tot['pnl']:+,.2f} | {tot['fills']:,} | {tot['contracts']:,.0f} | "
              f"${tot['spread']:+,.2f} | ${tot['adv']:+,.2f} | {tot['at']:,} / {tot['through']:,} |", flush=True)


if __name__ == "__main__":
    main()
