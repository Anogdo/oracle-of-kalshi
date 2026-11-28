"""Data for the performance page's worked example: one market around one event, the event-aware policy against
Feil-Nendel on the order-book replay (frozen parameters, 10-lot, live requote rule, 100 ms). Writes, for 15 min before
the event to 90 min after it: the book mid, each policy's resting quotes, fills, position and P&L marked to the mid
(zero at the window start), and the event-aware policy's scheduled hazard.

  default        the frozen policy, SC Senate (SENATESC-26-D), its 19:00 ET poll close
  --ticker TK    another market (its scheduled closes; the window is around the first)
  --at UNIX[,UNIX]  hindsight variant: events at these times (bumps peaking there), unscheduled hazard off
  --oneshot 1    the one-shot event regime (OneShotPolicy / OneShotRun, one_shot.py) at the scheduled closes
  --lambda0 1    with the unscheduled hazard off
  --detect C     one-shot: mark the event as happened at the first 1-minute move of C cents (default 2, the fit's)
  --from UNIX --to UNIX   a fixed window instead of 15 min before / 90 min after the event

    uv run --project python python research/election_2026/example_window.py <tape dir> [--ticker TK] [--at UNIX] [--out F]
"""
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import order_book_benchmarks as obb  # noqa: E402
from order_book_benchmarks import ep, rc  # noqa: E402
import fn_advantage as fa  # noqa: E402

SPEC, E0, E1 = obb.SPEC, obb.E0, obb.E1
ARGS = dict(zip(sys.argv[2::2], sys.argv[3::2]))
TK = ARGS.get("--ticker", "SENATESC-26-D")
SCHED = next(m["schedule_unix"] for m in SPEC["markets"] if m["ticker"] == TK)
ATS = [float(x) for x in ARGS["--at"].split(",")] if "--at" in ARGS else None
AT = ATS[0] if ATS else None
ONESHOT = ARGS.get("--oneshot") == "1"
LAMBDA0 = ARGS.get("--lambda0") == "1"
DETECT = float(ARGS.get("--detect", 100 * ep.MOVE)) / 100
CLOSE = AT if AT is not None else SCHED[0]
A = float(ARGS["--from"]) if "--from" in ARGS else CLOSE - 15 * 60
B = float(ARGS["--to"]) if "--to" in ARGS else CLOSE + 90 * 60
OUT = Path(ARGS.get("--out", Path(__file__).with_name("figures_night") / "sc_example.json"))
MIDNIGHT = 1793682000                                          # 2026-11-03 00:00 ET


def et_h(t):
    return round((t - MIDNIGHT) / 3600, 5)                    # hours after midnight ET on Nov 3


def main():
    tape = sys.argv[1]
    P = SPEC["parameters"]
    msgs = rc.load(tape, {TK})[TK]
    lag = SPEC["constants"]["poll_close_bump"]["lag_min"] * 60
    PE = dict(P, lambda_u=0.0) if (LAMBDA0 or AT is not None) else P
    run = None
    sched = SCHED if AT is None else [a - lag for a in ATS]
    if ONESHOT:
        run = ep.OneShotRun(ep.OneShotPolicy(PE, sched, E0, E1), DETECT)
        ea = run
    else:
        ea = ep.Policy(PE, SCHED, E0, E1, True) if AT is None else ep.Policy(PE, [AT - lag], E0, E1, True)
    pols = {"EA": ea, "FN": ep.Policy(P, [], E0, E1, False)}
    assert pols["FN"].digest() == SPEC["policy_sha256"]["Feil-Nendel"]["all"]
    variant = (f"{len(ATS)} known event{'s' if len(ATS) > 1 else ''}, unscheduled hazard off" if AT is not None else
               "frozen" + (", unscheduled hazard off" if LAMBDA0 else "")) + (f", one-shot (detects {DETECT * 100:g}c)" if ONESHOT else "")
    out = {"ticker": TK, "variant": variant, "detect_c": DETECT * 100 if ONESHOT else None,
           "close_h": [et_h(c) for c in SCHED], "event_h": et_h(CLOSE), "window": [et_h(A), et_h(B)]}
    mid_done = False
    for name, pol in pols.items():
        s = fa.Rec(pol, obb.RULE).run(msgs, E0, E1)
        if not mid_done:
            mids, last, gap = [], None, (0.0, None)
            for t, m in s.mids:
                if A <= t <= B:
                    if last is not None and abs(m - last) > gap[0]:
                        gap = (abs(m - last), t, last, m)
                    mids.append([et_h(t), round(m, 2)])
                last = m
            out["mid"] = mids
            out["gap"] = {"size": gap[0], "h": et_h(gap[1]), "from": gap[2], "to": gap[3]}
            mid_done = True
        q, prev = [], None
        for t, top, bp, ap in s.qlog:
            if A <= t <= B and (bp, ap) != prev:
                q.append([et_h(t), bp, ap]); prev = (bp, ap)
        pos = cash = 0.0
        for t, qq, px, m in s.fills:
            if t < A:
                pos += qq; cash -= qq * px / 100
        mt = [m for m in s.mids if m[0] <= A]
        v0 = cash + pos * (mt[-1][1] if mt else 50) / 100
        pnl, fills, posline = [], [], [[et_h(A), pos]]
        ev = sorted([(t, 0, m) for t, m in s.mids if A <= t <= B] + [(t, 1, (qq, px)) for t, qq, px, _ in s.fills if A <= t <= B],
                    key=lambda z: (z[0], z[1]))
        mid = mt[-1][1] if mt else 50
        for t, k, x in ev:
            if k == 0:
                mid = x
            else:
                qq, px = x
                pos += qq; cash -= qq * px / 100
                fills.append([et_h(t), qq, px]); posline.append([et_h(t), pos])
            pnl.append([et_h(t), round(cash + pos * mid / 100 - v0, 3)])
        thin, lastv = [], None                   # keep the series small: one point per change of a cent or more
        for h, v in pnl:
            if lastv is None or abs(v - lastv) >= 0.01:
                thin.append([h, v]); lastv = v
        thin.append(pnl[-1])
        out[name] = {"quotes": q, "fills": fills, "pos": posline, "pnl": thin, "pnl_end": pnl[-1][1]}
    out["events_h"] = [et_h(a) for a in ATS] if ATS else [et_h(c) for c in SCHED if A <= c <= B] or [et_h(CLOSE)]
    if run is not None:
        det = []
        for x in sched:
            j = next((j for j, w in enumerate(run.pol.windows) if w[0] == x), None)
            det.append(et_h(run.done[j]) if j in run.done else None)
        out["detected_hs"] = det
        out["detected_h"] = det[0]
    bump = SPEC["constants"]["poll_close_bump"]
    peaks = [x + bump["lag_min"] * 60 for x in sched]
    dets = out.get("detected_hs") or [None] * len(peaks)
    hz = []
    for t in range(int(A), int(B) + 1, 60):
        v = 0.0
        for pk, dh in zip(peaks, dets):
            if dh is not None and et_h(t) >= dh:
                continue
            v += bump["mass"] * math.exp(-.5 * ((t - pk) / 60 / bump["sd_min"]) ** 2) / (math.sqrt(2 * math.pi) * bump["sd_min"])
        hz.append([et_h(t), round(v, 4)])
    out["hazard"] = hz
    OUT.write_text(json.dumps(out, separators=(",", ":")))
    print(f"wrote {OUT}: {len(out['mid'])} mids; gap {out['gap']}; EA {out['EA']['pnl_end']:+.2f}, FN {out['FN']['pnl_end']:+.2f}; "
          f"fills EA {len(out['EA']['fills'])}, FN {len(out['FN']['fills'])}")


if __name__ == "__main__":
    main()
