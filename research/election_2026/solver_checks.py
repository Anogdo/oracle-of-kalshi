"""Known-answer checks for the policy solver (election_policy.Policy).

Both checks set the risk aversion to zero (gamma = gamma_T = 0) and widen the inventory cap to 30 lots, so that, away
from the cap, the value does not depend on inventory: V(q+1) − V(q) = 0. The Bellman maximisation then separates by
state, and the optimal quote has a direct answer computed here independently of the solver.

1. No jumps (the Feil-Nendel solve). Each side maximises A·e^(−kδ)·δ, so δ* = 1/k = 2.5c, on the solver's 1c action
   grid the better of 2c and 3c; and V(t0) = (number of minutes) × 2 × A·e^(−kδ*)·δ* exactly, at every interior
   price (diffusion moves p, but the rate is the same at every p where δ* is available).
2. Jumps on (the event-aware solve, frozen parameters, one poll-close bump in the window). At each minute t and price p,
   the optimal bid distance is
       argmax_δ  A·e^(−kδ)·δ + Σ_j h(t)·w_j·Σ_d P(d)·1[dest_d < p − δ]·(p′_d − (p − δ))
   over the solver's own candidate set (0..30c, the jump landing points, and withdrawing), and the ask likewise. The
   jump kernel, persistence, hazard bump and stale-fill payoff are all re-derived here from the frozen parameters, not
   read from the solver. Every solver action must attain the maximum (a tie may pick either).

    uv run --project python python research/election_2026/solver_checks.py
"""
import json
import math
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))
from kalshi_data.research import election_policy as ep  # noqa: E402

SPEC = json.loads((Path(__file__).with_name("frozen_policy.json")).read_text())
P = SPEC["parameters"]
T0 = SPEC["evaluation"]["window_unix"][0]
CAP = 30
INTERIOR = range(CAP - 10, CAP + 11)              # q index; q = −10 .. +10 lots, far from the cap


def candidates(p):
    """The solver's bid candidate distances at price p: 0..30c, the jump landing points ρ_j·p, and p (no bid)."""
    rho = [r for w, r in zip(P["weights"], ep.RHO) if w > 0]
    c = list(np.arange(0, .30 + 1e-9, .01)) + [r * p for r in rho] + [p]
    return np.minimum(np.array(c), p)


def check1():
    ep.GAMMA, ep.GAMMA_T = 0.0, 0.0
    t1 = T0 + 6 * 3600
    pol = ep.Policy(P, [], T0, t1, events=False, cap=CAP)
    A, k = P["A"], P["k"]
    grid = np.arange(0, .30 + 1e-9, .01)
    f = A * np.exp(-k * grid) * grid
    best = grid[np.argmax(f)]
    rate = 2 * f.max()                                   # $ per lot per minute, both sides
    v_exact = pol.nt * pol.dt_min * rate
    ps = range(10, 91)                                   # interior prices, where every candidate up to 30c... ≥ δ*
    v = pol.V[list(ps)][:, list(INTERIOR)]
    acts = []
    for i in (0, pol.nt // 2, pol.nt - 1):
        for pi in ps:
            for qi in INTERIOR:
                a = pol.acts[i, pi, qi]
                acts.append((pol.db[pi, a[0]], pol.da[pi, a[1]]))
    acts = np.array(acts)
    out = [f"1/k = {100 / k:.2f}c; best on the 1c grid: {best * 100:.0f}c",
           f"solver's bid / ask distance at interior states (p 0.10-0.90, q −10..+10, start / middle / end): "
           f"{sorted(set(float(x) for x in np.round(acts[:, 0] * 100, 6)))} / {sorted(set(float(x) for x in np.round(acts[:, 1] * 100, 6)))} c",
           f"V(t0) exact: {v_exact:.10f}; solver: min {v.min():.10f}, max {v.max():.10f}; "
           f"largest relative error {np.abs(v / v_exact - 1).max():.2e}"]
    ok = (np.allclose(acts, best) and np.abs(v / v_exact - 1).max() < 1e-9)
    return ok, out


def check2():
    ep.GAMMA, ep.GAMMA_T = 0.0, 0.0
    close = T0 + 90 * 60                                 # one poll close, 90 min into a 3-hour window
    t1 = T0 + 3 * 3600
    pol = ep.Policy(P, [close], T0, t1, events=True, cap=CAP)
    B = ep.BUMP
    comps = [(w, r) for w, r in zip(P["weights"], ep.RHO) if w > 0]
    phi, A, k = P["phi"], P["A"], P["k"]
    n_bad = n = 0
    worst = 0.0
    n_withdraw = n_far = 0
    for i in range(pol.nt):
        t = T0 + i * 60
        tau = (t - close) / 60
        h = P["lambda_u"] + B["mass"] * math.exp(-.5 * ((tau - B["lag_min"]) / B["sd_min"]) ** 2) / (math.sqrt(2 * math.pi) * B["sd_min"])
        for pi in range(1, ep.NP - 1):
            p = pi / (ep.NP - 1)
            for side in ("bid", "ask"):
                pp = p if side == "bid" else 1 - p             # the ask is the bid of the mirrored contract
                cand = candidates(pp)
                val = A * np.exp(-k * cand) * cand
                for w, r in comps:
                    lam = h * w
                    for dest, prob in (((1 - r) * pp, 1 - pp), (pp + r * (1 - pp), pp)):
                        fair = min(max(pp + phi * (dest - pp), 0.0), 1.0)
                        q = pp - cand
                        cross = dest < q - 1e-12
                        val = val + lam * prob * cross * (fair - q)
                best = val.max()
                for qi in INTERIOR:
                    a = pol.acts[i, pi, qi][0 if side == "bid" else 1]
                    d = (pol.db if side == "bid" else pol.da)[pi, a]
                    j = int(np.argmin(np.abs(cand - d)))
                    regret = best - val[j]
                    n += 1
                    if regret > 1e-12 * max(1.0, abs(best)) + 1e-15:
                        n_bad += 1
                        worst = max(worst, regret)
                if side == "bid":
                    a = pol.acts[i, pi, CAP][0]
                    d = pol.db[pi, a]
                    n_withdraw += abs(d - p) < 1e-9
                    n_far += d >= 0.10 - 1e-9
    out = [f"{n:,} solver actions checked (180 minutes × 99 prices × 21 inventories × 2 sides)",
           f"actions not attaining the independent maximum: {n_bad:,} (largest shortfall {worst:.2e})",
           f"at q = 0, bids 10c or more from fair value: {n_far:,} of {pol.nt * 99:,} states; withdrawn: {n_withdraw:,} "
           f"(the bump drives the policy out)"]
    return n_bad == 0, out


def main():
    lines = ["# Known-answer checks for the policy solver", "",
             "`research/election_2026/solver_checks.py`. Both with γ = γ_T = 0 and the inventory cap at 30 lots, so the value",
             "does not depend on inventory away from the cap and the maximisation has a direct answer.", ""]
    for name, fn in (("1. No jumps: δ* = 1/k and V linear in time", check1),
                     ("2. Jumps on, frozen parameters, one poll-close bump: every action is the per-state optimum", check2)):
        ok, out = fn()
        lines += [f"## {name}: {'PASS' if ok else 'FAIL'}", ""] + [f"- {x}" for x in out] + [""]
        print(lines[-len(out) - 3], *out, sep="\n", flush=True)
    Path(__file__).with_name("solver_checks.md").write_text("\n".join(lines))


if __name__ == "__main__":
    main()
