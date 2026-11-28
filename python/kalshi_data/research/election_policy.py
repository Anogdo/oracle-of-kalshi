"""Pre-registered event-aware quoting policy for the 2026 US midterms (frozen before Nov 3, 2026).

The controller is the single-contract model of apma4903 research/event-aware with the mixture kernel and partial
persistence (section 3.6), solved numerically per market. Only poll closings are scheduled information events:
  state markets      one Gaussian hazard bump at the state's poll close
  national markets   one bump at every closing wave (House/Senate control, balance of power, seat counts)
Everything else -- vote counts, race calls, national waves -- is unscheduled news at a constant rate lambda_u.
Every parameter is fitted on the pre-election backfill; nothing comes from election night.

    uv run python -m kalshi_data.research.election_policy fit --backfill ../../data_aws/election_backfill \
        --out ../research/election_2026/frozen_policy.json
    uv run python -m kalshi_data.research.election_policy verify --spec ../research/election_2026/frozen_policy.json

`fit` writes the specification (parameters, markets, schedules, evaluation protocol) and the SHA-256 of every
solved policy. `verify` re-solves from the specification and checks the hashes.
"""

from __future__ import annotations

import argparse
import bisect
import gzip
import hashlib
import json
import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

utc = lambda *a: int(datetime(*a, tzinfo=timezone.utc).timestamp())  # noqa: E731
ts = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()  # noqa: E731

# Majority poll-closing time per state, Eastern (hours after midnight of election day; 24 = midnight). Same state
# laws as 2024; split-zone states use the time most voters' polls close. Verify against the state's 2026 notice.
CLOSE_ET = {
    "IN": 18, "KY": 18, "FL": 19, "GA": 19, "SC": 19, "VA": 19, "VT": 19, "NC": 19.5, "OH": 19.5, "WV": 19.5,
    "AL": 20, "CT": 20, "DE": 20, "DC": 20, "IL": 20, "KS": 20, "ME": 20, "MD": 20, "MA": 20, "MI": 20, "MS": 20,
    "MO": 20, "NH": 20, "NJ": 20, "OK": 20, "PA": 20, "RI": 20, "TN": 20, "TX": 20, "AR": 20.5, "AZ": 21, "CO": 21,
    "IA": 21, "LA": 21, "MN": 21, "NE": 21, "NM": 21, "NY": 21, "ND": 21, "SD": 21, "WI": 21, "WY": 21, "MT": 22,
    "NV": 22, "UT": 22, "ID": 22, "CA": 23, "OR": 23, "WA": 23, "HI": 24, "AK": 24,
}
NATIONAL = ("CONTROLH", "CONTROLS", "KXBALANCEPOWERCOMBO", "KXDSENATESEATS", "RSENATESEATS", "KXDHOUSESEATS",
            "KXRHOUSESEATS", "KXDSENATEWON", "KXRSENATEWON", "KXISENATEWON", "KXDHOUSEWON", "KXRHOUSEWON", "KXIHOUSEWON")
ELECTION_DAY_ET0 = utc(2026, 11, 3, 5, 0)          # Nov 3 2026 00:00 EST (DST ends Nov 1)

TRAIN = (utc(2026, 9, 1, 4, 0), utc(2026, 10, 28, 2, 0))
EVAL = (utc(2026, 10, 31, 4, 0), utc(2026, 11, 4, 17, 0))   # Oct 31 00:00 EDT .. Nov 4 12:00 EST
N_MARKETS = 40
LOT, CAP, TAKER = 10, 5, 0.07
GAMMA, GAMMA_T = 0.1, 0.02
DT_MIN, NP = 1.0, 101
RHO = [.02, .05, .1, .2, .35, .55, .8, 1.]
H_REV_MIN, MOVE = 60, 0.02
BUMP = dict(sd_min=5.0, mass=3.0, lag_min=2.0)
QUEUES = ["base", "no-improve", "2c-through", "quarter", "stale-2min"]


def state_of(ticker: str) -> str | None:
    """The state whose poll close schedules this market, or None for a national market."""
    series = ticker.split("-")[0]
    if series.startswith(NATIONAL):
        return None
    pats = [r"^SENATE([A-Z]{2})S?$", r"^GOVPARTY([A-Z]{2})$", r"^HOUSE([A-Z]{2})\d+$", r"^KXGOV([A-Z]{2})$",
            r"^KXATTYGEN([A-Z]{2})$", r"^KX([A-Z]{2})SENATE$", r"^KX([A-Z]{2})SENATEPERSON$", r"^KX([A-Z]{2})[A-Z]+TAX$"]
    for p in pats:
        m = re.match(p, series)
        if m and m.group(1) in CLOSE_ET:
            return m.group(1)
    if series == "KXHOUSERACE":
        st = ticker.split("-")[1][:2]
        return st if st in CLOSE_ET else None
    raise ValueError(f"no poll-close mapping for {ticker}")


def schedule_of(ticker: str) -> list[float]:
    """Scheduled event times (unix s): the state's close, or every closing wave for a national market."""
    st = state_of(ticker)
    hours = [CLOSE_ET[st]] if st else sorted(set(CLOSE_ET.values()))
    return [ELECTION_DAY_ET0 + h * 3600 for h in hours]


# ------------------------------------------------------------------ data
def px(x, side):
    d = x.get(side) or {}
    v = d.get("close_dollars", d.get("close"))
    return None if v is None else round(float(v) * 100)


def load_market(backfill: Path, ticker: str) -> dict:
    series = ticker.split("-")[0]
    d = backfill / series
    with gzip.open(d / f"{ticker}.candles.jsonl.gz", "rt") as g:
        c = [json.loads(line) for line in g]
    with gzip.open(d / f"{ticker}.trades.jsonl.gz", "rt") as g:
        t = [json.loads(line) for line in g]
    book = sorted((x["end_period_ts"], px(x, "yes_bid"), px(x, "yes_ask")) for x in c
                  if px(x, "yes_bid") is not None and px(x, "yes_ask") is not None)
    tr = sorted((ts(x["created_time"]), round(float(x["yes_price_dollars"]) * 100), float(x["count_fp"]), x["taker_side"]) for x in t)
    return dict(book=book, bt=[b[0] for b in book], tr=tr)


def pick_markets(backfill: Path, t0: int, t1: int, n: int) -> list[str]:
    """The n most-traded events in [t0, t1); per event, its most-traded market."""
    best: dict[str, tuple[float, str]] = {}
    for f in backfill.glob("*/*.trades.jsonl.gz"):
        tk = f.name.replace(".trades.jsonl.gz", "")
        vol = 0.0
        with gzip.open(f, "rt") as g:
            for line in g:
                x = json.loads(line)
                if t0 <= ts(x["created_time"]) < t1:
                    vol += float(x["count_fp"])
        ev = tk.rsplit("-", 1)[0]
        if vol > best.get(ev, (0.0, ""))[0]:
            best[ev] = (vol, tk)
    return [tk for _, tk in sorted(best.values(), reverse=True)[:n]]


def quote_at(r, T, lag_min=1):
    j = bisect.bisect_right(r["bt"], math.floor((T - 2) / 60) * 60 - (lag_min - 1) * 60) - 1
    if j < 0:
        return None
    _, mb, ma = r["book"][j]
    return (mb, ma) if 0 < mb < ma < 100 else None


def replay(r, t0, t1, policy, queue="base"):
    """The 2024 study's fill rules. Returns (P&L flattened at t1 with the taker fee, contracts filled)."""
    pos = cash = n = 0.0
    lag = 2 if queue == "stale-2min" else 1
    for T, P, size, side in r["tr"]:
        if T < t0 or T >= t1:
            continue
        q = quote_at(r, T, lag)
        if q is None:
            continue
        mb, ma = q
        bid, ask = policy(T, (mb + ma) / 200, pos)
        if bid is not None:
            bid = min(bid, ma - 1)
        if ask is not None:
            ask = max(ask, mb + 1)
        through = 2 if queue == "2c-through" else 1
        sc = 0.25 if queue == "quarter" else 1.0
        if side == "yes" and ask is not None and ask <= 99 and pos > -CAP * LOT and P >= ask + through:
            if P > ma:
                share = 1.0
            elif queue == "no-improve":
                continue
            else:
                share = 0.25
            got = min(LOT, size * share * sc, CAP * LOT + pos)
            pos -= got; cash += got * ask / 100; n += got
        elif side == "no" and bid is not None and bid >= 1 and pos < CAP * LOT and P <= bid - through:
            if P < mb:
                share = 1.0
            elif queue == "no-improve":
                continue
            else:
                share = 0.25
            got = min(LOT, size * share * sc, CAP * LOT - pos)
            pos += got; cash -= got * bid / 100; n += got
    q = quote_at(r, t1) or (50, 50)
    mb, ma = q
    if pos > 0:
        p = mb / 100
        return cash + pos * (p - TAKER * p * (1 - p)), n
    if pos < 0:
        p = ma / 100
        return cash + pos * (p + TAKER * p * (1 - p)), n
    return cash, n


# ------------------------------------------------------------------ calibration
def fit(markets: dict[str, dict], t0: int, t1: int) -> dict:
    def fixed(d):
        return lambda T, mid, pos: (math.floor((mid - d / 100) * 100 + 1e-9), math.ceil((mid + d / 100) * 100 - 1e-9))

    qm = sum(quote_at(r, T + 3) is not None for r in markets.values() for T in range(t0, t1, 60))
    pts = [(d / 100, sum(replay(r, t0, t1, fixed(d))[1] for r in markets.values()) / (qm * 2 * LOT)) for d in (1, 2, 3, 5, 8)]
    x = np.array([p[0] for p in pts]); y = np.array([max(p[1], 1e-12) for p in pts])
    kf, af = np.polyfit(x, np.log(y), 1)
    num = den = 0.0; jumps = minutes = 0; rhos = []; zx, zy = [], []
    for r in markets.values():
        mids = {}
        for T in range(t0, t1 + H_REV_MIN * 60, 60):
            q = quote_at(r, T + 3)
            if q is not None:
                mids[T] = (q[0] + q[1]) / 200
        for T in range(t0 + 60, t1, 60):
            a, b = mids.get(T - 60), mids.get(T)
            if a is None or b is None or not .02 < a < .98:
                continue
            minutes += 1
            if abs(b - a) >= MOVE:
                jumps += 1
                rhos.append((b - a) / (1 - a) if b > a else (a - b) / a)
                c = mids.get(T + H_REV_MIN * 60)
                if c is not None:
                    zx.append(b - a); zy.append(c - a)
            elif .03 < a < .97:
                num += (b - a) ** 2; den += (a * (1 - a)) ** 2
    rho = np.array(RHO)
    w = np.bincount(np.abs(np.array(rhos)[:, None] - rho[None, :]).argmin(1), minlength=len(RHO)) / max(len(rhos), 1)
    return dict(A=float(np.exp(af)), k=float(-kf), fill_points=[[round(a, 4), b] for a, b in pts], sbar=math.sqrt(num / den),
                lambda_u=jumps / max(minutes, 1), jumps=jumps, market_minutes=minutes, weights=w.tolist(),
                phi=float(np.dot(zx, zy) / np.dot(zx, zx)), phi_n=len(zx))


# ------------------------------------------------------------------ Bellman solve
def _shift_p(V: np.ndarray, p: np.ndarray, d: float) -> np.ndarray:
    """V evaluated at p + d by linear interpolation along the probability grid (clamped at 0 and 1)."""
    x = np.clip(p + d, 0.0, 1.0) * (len(p) - 1)
    lo = np.minimum(np.floor(x).astype(int), len(p) - 2); w = (x - lo)[:, None]
    return (1 - w) * V[lo] + w * V[lo + 1]


class Policy:
    """Numerical solution of the paper's single-contract problem; `schedule` = scheduled event times (unix s),
    `events` False gives the diffusion (Feil-Nendel) benchmark."""

    def __init__(self, P: dict, schedule: list[float], t0: int, t1: int, events=True, phi=None, cap=None,
                 dt_min=None, lot=None):
        self.dt_min = DT_MIN if dt_min is None else float(dt_min)
        self.lot = LOT if lot is None else lot
        self.t0 = t0; nt = int(math.ceil((t1 - t0) / 60 / self.dt_min)); self.nt = nt
        self.cap = CAP if cap is None else int(cap)
        p = np.linspace(0, 1, NP); self.p = p; q = np.arange(-self.cap, self.cap + 1)
        var = (P["sbar"] * p * (1 - p)) ** 2; rate = var / (p[1] - p[0]) ** 2
        tt = t0 + np.arange(nt) * self.dt_min * 60
        hz = np.full(nt, P["lambda_u"])
        shape = np.zeros(nt)
        for s in schedule:
            tau = (tt - s) / 60
            g = np.exp(-.5 * ((tau - BUMP["lag_min"]) / BUMP["sd_min"]) ** 2)
            hz += BUMP["mass"] * g / (math.sqrt(2 * math.pi) * BUMP["sd_min"])
            shape += g
        # ordinary flow that rises with the scheduled events: A(t) = A (1 + c * shape(t)), shape peaking at 1 per event
        # (c = 0: constant flow, as in the paper; research/election_2026/flow_term.py)
        fm = 1.0 + float(P.get("flow_c", 0.0)) * shape
        phi = P["phi"] if phi is None else phi
        rho = np.array(RHO)
        comps = [(wj, rj) for wj, rj in zip(P["weights"], rho) if wj > 0] if events else []
        base = np.arange(0, .30 + 1e-9, .01)
        eb = [rj * p for _, rj in comps] + [p]; ea = [rj * (1 - p) for _, rj in comps] + [1 - p]
        db = np.minimum(np.column_stack([np.broadcast_to(base, (NP, len(base)))] + eb), p[:, None])
        da = np.minimum(np.column_stack([np.broadcast_to(base, (NP, len(base)))] + ea), (1 - p)[:, None])
        lb = P["A"] * np.exp(-P["k"] * db); la = P["A"] * np.exp(-P["k"] * da)
        kern = []
        for _, rj in comps:
            dest = np.array([(1 - rj) * p, p + rj * (1 - p)]); fair = np.clip(p + phi * (dest - p), 0, 1)
            z = fair * (NP - 1); lo = np.minimum(np.floor(z).astype(int), NP - 2)
            kern.append((dest, fair, lo, z - lo, np.array([1 - p, p])))
        V = -GAMMA_T * (p * (1 - p))[:, None] * q[None, :] ** 2
        acts = np.empty((nt, NP, len(q), 2), np.uint8)
        # explicit Euler is stable only while dt x (diffusion + event + fill rates) stays below 1: take substeps
        # when the rates are high, and store one action per DT_MIN. With small rates sub = 1, the original scheme.
        bound = rate.max() + hz.max() + 2 * max(lb.max(), la.max()) * fm.max()
        sub = max(1, math.ceil(self.dt_min * bound / 0.5))
        dt = self.dt_min / sub
        self.substeps = sub
        eps = float(P.get("eps", 0.0))
        # probability that a jump crossing a resting quote fills it (1: the quote cannot be cancelled first, as in
        # the paper; below 1, a quoter that sometimes cancels in time -- research/election_2026/jump_fill.py)
        pij = float(P.get("pi_jump", 1.0))
        qv = q.astype(float)
        lb0, la0 = lb, la
        for i in range(nt - 1, -1, -1):
            lb, la = (lb0, la0) if fm[i] == 1.0 else (lb0 * fm[i], la0 * fm[i])
            for _ in range(sub):
                gen = np.zeros_like(V); gen[1:-1] = .5 * rate[1:-1, None] * (V[2:] - 2 * V[1:-1] + V[:-2])
                vv = var.copy()
                if eps == 0.0:
                    buy = np.concatenate([V[:, 1:] - V[:, :-1], np.zeros_like(V[:, :1])], 1)
                    sell = np.concatenate([np.zeros_like(V[:, :1]), V[:, :-1] - V[:, 1:]], 1)
                    hb = lb[:, None, :] * (db[:, None, :] + buy[:, :, None]); ha = la[:, None, :] * (da[:, None, :] + sell[:, :, None])
                else:
                    # informed ordinary flow: a buy fill moves fair value down by eps (a sell fill up by eps); the
                    # new contract earns delta - eps and the existing position is revalued by -/+ q eps
                    Vdn, Vup = _shift_p(V, p, -eps), _shift_p(V, p, eps)
                    buy = np.concatenate([Vdn[:, 1:] - V[:, :-1], np.zeros_like(V[:, :1])], 1) - eps * (1 + qv)[None, :]
                    sell = np.concatenate([np.zeros_like(V[:, :1]), Vup[:, :-1] - V[:, 1:]], 1) - eps * (1 - qv)[None, :]
                    hb = lb[:, None, :] * (db[:, None, :] + buy[:, :, None]); ha = la[:, None, :] * (da[:, None, :] + sell[:, :, None])
                for (wj, rj), (dest, fairv, lo, wt, prob) in zip(comps, kern):
                    lam = hz[i] * wj
                    Wc = (1 - wt[..., None]) * V[lo] + wt[..., None] * V[lo + 1]
                    gen += lam * ((prob[..., None] * Wc).sum(0) - V); vv += lam * (phi * rj) ** 2 * p * (1 - p)
                    wb = np.concatenate([Wc[:, :, 1:] - Wc[:, :, :-1], np.zeros_like(Wc[:, :, :1])], 2)
                    wa = np.concatenate([np.zeros_like(Wc[:, :, :1]), Wc[:, :, :-1] - Wc[:, :, 1:]], 2)
                    bq = p[:, None] - db; aq = p[:, None] + da
                    for d in (0, 1):
                        ib = dest[d, :, None] < bq - 1e-12; ia = dest[d, :, None] > aq + 1e-12
                        hb += pij * lam * prob[d, :, None, None] * ib[:, None, :] * (wb[d, :, :, None] + (fairv[d, :, None] - bq)[:, None, :])
                        ha += pij * lam * prob[d, :, None, None] * ia[:, None, :] * (wa[d, :, :, None] + (aq - fairv[d, :, None])[:, None, :])
                hb[:, -1, :] = 0; ha[:, 0, :] = 0
                gen -= GAMMA * vv[:, None] * q[None, :] ** 2
                ab = hb.argmax(-1); aa = ha.argmax(-1)
                V = V + dt * (gen + np.take_along_axis(hb, ab[..., None], -1)[..., 0] + np.take_along_axis(ha, aa[..., None], -1)[..., 0])
            acts[i, ..., 0] = ab; acts[i, ..., 1] = aa
        self.acts, self.db, self.da = acts, db, da
        self.V = V                                  # the value at t0 (research/election_2026/solver_checks.py)

    def digest(self) -> str:
        return hashlib.sha256(self.acts.tobytes()).hexdigest()

    def __call__(self, T, mid, pos):
        i = min(max(int((T - self.t0) / 60 / self.dt_min), 0), self.nt - 1)
        C = self.cap
        pi = int(round(min(max(mid, 0), 1) * (NP - 1))); qi = int(min(max(round(pos / self.lot), -C), C)) + C
        a = self.acts[i, pi, qi]
        dbv, dav = self.db[pi, a[0]], self.da[pi, a[1]]
        bid = None if (qi == 2 * C or abs(dbv - self.p[pi]) < 1e-9) else math.floor((mid - dbv) * 100 + 1e-9)
        ask = None if (qi == 0 or abs(dav - (1 - self.p[pi])) < 1e-9) else math.ceil((mid + dav) * 100 - 1e-9)
        return bid, ask


class OneShotPolicy(Policy):
    """The paper's one-shot anticipated event (pending / completed regimes), which the deterministic-hazard Policy
    above dropped when the weather application made events recur.

    Each scheduled event is one-shot. Inside its window (the bump peak +/- 4 sd, cut at the midpoint between peaks
    where two windows would overlap), the pending regime's jump from that event moves the state to the completed
    regime, where that event's hazard is zero; other events' bump tails and unscheduled jumps keep the regime. Outside
    every window the two regimes coincide, and entering an event's window starts it pending, so each event gets its
    own switch without a regime per combination of events. Ordinary fills, diffusion, the jump-fill probability (pi_jump) and event-linked
    flow (flow_c) are as in Policy; informed ordinary flow (eps) is not supported. research/election_2026/one_shot.py.
    """

    def __init__(self, P: dict, schedule: list[float], t0: int, t1: int, phi=None, cap=None, dt_min=None, lot=None):
        if float(P.get("eps", 0.0)) != 0.0:
            raise ValueError("OneShotPolicy does not support eps")
        self.dt_min = DT_MIN if dt_min is None else float(dt_min)
        self.lot = LOT if lot is None else lot
        self.t0 = t0; nt = int(math.ceil((t1 - t0) / 60 / self.dt_min)); self.nt = nt
        self.cap = CAP if cap is None else int(cap)
        p = np.linspace(0, 1, NP); self.p = p; q = np.arange(-self.cap, self.cap + 1)
        var = (P["sbar"] * p * (1 - p)) ** 2; rate = var / (p[1] - p[0]) ** 2
        tt = t0 + np.arange(nt) * self.dt_min * 60
        hu = float(P["lambda_u"])
        hs = np.zeros(nt); shape = np.zeros(nt)
        sched = sorted(schedule)
        hs_ev = []
        for s in sched:
            tau = (tt - s) / 60
            g = np.exp(-.5 * ((tau - BUMP["lag_min"]) / BUMP["sd_min"]) ** 2)
            h = BUMP["mass"] * g / (math.sqrt(2 * math.pi) * BUMP["sd_min"])
            hs_ev.append(h); hs += h; shape += g
        half = 4 * BUMP["sd_min"] * 60
        peaks = [s + BUMP["lag_min"] * 60 for s in sched]
        self.windows = []
        for j, (s, pk) in enumerate(zip(sched, peaks)):
            a = max(pk - half, (peaks[j - 1] + pk) / 2 if j > 0 else -math.inf)
            b = min(pk + half, (pk + peaks[j + 1]) / 2 if j + 1 < len(peaks) else math.inf)
            self.windows.append((s, a, b))
        wid = np.full(nt, -1)
        for j, (_, a, b) in enumerate(self.windows):
            wid[(tt >= a) & (tt < b)] = j
        fm = 1.0 + float(P.get("flow_c", 0.0)) * shape
        pij = float(P.get("pi_jump", 1.0))
        phi = P["phi"] if phi is None else phi
        rho = np.array(RHO)
        comps = [(wj, rj) for wj, rj in zip(P["weights"], rho) if wj > 0]
        base = np.arange(0, .30 + 1e-9, .01)
        eb = [rj * p for _, rj in comps] + [p]; ea = [rj * (1 - p) for _, rj in comps] + [1 - p]
        db = np.minimum(np.column_stack([np.broadcast_to(base, (NP, len(base)))] + eb), p[:, None])
        da = np.minimum(np.column_stack([np.broadcast_to(base, (NP, len(base)))] + ea), (1 - p)[:, None])
        lb0 = P["A"] * np.exp(-P["k"] * db); la0 = P["A"] * np.exp(-P["k"] * da)
        kern = []
        for _, rj in comps:
            dest = np.array([(1 - rj) * p, p + rj * (1 - p)]); fair = np.clip(p + phi * (dest - p), 0, 1)
            z = fair * (NP - 1); lo = np.minimum(np.floor(z).astype(int), NP - 2)
            kern.append((dest, fair, lo, z - lo, np.array([1 - p, p])))
        bound = rate.max() + hu + hs.max() + 2 * max(lb0.max(), la0.max()) * fm.max()
        sub = max(1, math.ceil(self.dt_min * bound / 0.5))
        dt = self.dt_min / sub
        self.substeps = sub

        def step(V, targets, lb, la):
            """One Euler step of the regime whose value is V; targets = [(jump rate, value function after the jump)]."""
            gen = np.zeros_like(V); gen[1:-1] = .5 * rate[1:-1, None] * (V[2:] - 2 * V[1:-1] + V[:-2])
            vv = var.copy()
            buy = np.concatenate([V[:, 1:] - V[:, :-1], np.zeros_like(V[:, :1])], 1)
            sell = np.concatenate([np.zeros_like(V[:, :1]), V[:, :-1] - V[:, 1:]], 1)
            hb = lb[:, None, :] * (db[:, None, :] + buy[:, :, None]); ha = la[:, None, :] * (da[:, None, :] + sell[:, :, None])
            for (wj, rj), (dest, fairv, lo, wt, prob) in zip(comps, kern):
                for h, VT in targets:
                    lam = h * wj
                    if lam == 0:
                        continue
                    Wc = (1 - wt[..., None]) * VT[lo] + wt[..., None] * VT[lo + 1]
                    gen += lam * ((prob[..., None] * Wc).sum(0) - V); vv += lam * (phi * rj) ** 2 * p * (1 - p)
                    wb = np.concatenate([Wc[:, :, 1:] - Wc[:, :, :-1], np.zeros_like(Wc[:, :, :1])], 2)
                    wa = np.concatenate([np.zeros_like(Wc[:, :, :1]), Wc[:, :, :-1] - Wc[:, :, 1:]], 2)
                    bq = p[:, None] - db; aq = p[:, None] + da
                    for d in (0, 1):
                        ib = dest[d, :, None] < bq - 1e-12; ia = dest[d, :, None] > aq + 1e-12
                        hb += pij * lam * prob[d, :, None, None] * ib[:, None, :] * (wb[d, :, :, None] + (fairv[d, :, None] - bq)[:, None, :])
                        ha += pij * lam * prob[d, :, None, None] * ia[:, None, :] * (wa[d, :, :, None] + (aq - fairv[d, :, None])[:, None, :])
            hb[:, -1, :] = 0; ha[:, 0, :] = 0
            gen -= GAMMA * vv[:, None] * q[None, :] ** 2
            ab = hb.argmax(-1); aa = ha.argmax(-1)
            Vn = V + dt * (gen + np.take_along_axis(hb, ab[..., None], -1)[..., 0] + np.take_along_axis(ha, aa[..., None], -1)[..., 0])
            return Vn, ab, aa

        V0 = V1 = -GAMMA_T * (p * (1 - p))[:, None] * q[None, :] ** 2
        acts0 = np.empty((nt, NP, len(q), 2), np.uint8); acts1 = np.empty_like(acts0)
        for i in range(nt - 1, -1, -1):
            lb, la = (lb0, la0) if fm[i] == 1.0 else (lb0 * fm[i], la0 * fm[i])
            j = wid[i]
            if j >= 0 and (i == nt - 1 or wid[i + 1] != j):
                V1 = V0                                  # after this window the event no longer matters: start pending
            for _ in range(sub):
                if j >= 0:
                    hj = hs_ev[j][i]; ho = hs[i] - hj
                    # completed: this event's hazard is gone; pending: this event's jump completes it
                    V1n, ab1, aa1 = step(V1, [(hu, V1), (ho, V1)], lb, la)
                    V0, ab0, aa0 = step(V0, [(hu, V0), (ho, V0), (hj, V1)], lb, la)
                    V1 = V1n
                else:
                    V0, ab0, aa0 = step(V0, [(hu, V0), (hs[i], V0)], lb, la)
                    V1, ab1, aa1 = V0, ab0, aa0
            acts0[i, ..., 0] = ab0; acts0[i, ..., 1] = aa0
            acts1[i, ..., 0] = ab1; acts1[i, ..., 1] = aa1
        self.acts, self.acts1, self.db, self.da = acts0, acts1, db, da

    def digest(self) -> str:
        return hashlib.sha256(self.acts.tobytes() + self.acts1.tobytes()).hexdigest()

    def quote(self, T, mid, pos, completed: bool):
        if not completed:
            return Policy.__call__(self, T, mid, pos)
        acts, self.acts = self.acts, self.acts1
        try:
            return Policy.__call__(self, T, mid, pos)
        finally:
            self.acts = acts

    def __call__(self, T, mid, pos):
        return self.quote(T, mid, pos, False)


class OneShotRun:
    """Run-time state for one market under a OneShotPolicy. An event counts as having happened at the first 1-minute
    mid move of `move` or more (default MOVE, the fit's jump definition) after its scheduled time, inside its window;
    until then the pending regime's quotes are used. Make one per market replay: it remembers the mids it has seen."""

    def __init__(self, pol: OneShotPolicy, move: float = MOVE):
        self.pol, self.lot, self.move = pol, pol.lot, move
        self.ts, self.mids = [], []
        self.done = {}                                       # event index -> time it was detected

    def __call__(self, T, mid, pos):
        self.ts.append(T); self.mids.append(mid)
        completed = False
        for j, (s, a, b) in enumerate(self.pol.windows):
            if not a <= T < b:
                continue
            if j not in self.done and T >= s:
                k = bisect.bisect_right(self.ts, T - 60) - 1
                if k >= 0 and abs(mid - self.mids[k]) >= self.move:
                    self.done[j] = T
            completed = j in self.done
            break
        return self.pol.quote(T, mid, pos, completed)


def solve_all(spec: dict) -> dict[str, dict[str, str]]:
    """Solve every distinct schedule for each controller; returns controller -> schedule key -> SHA-256."""
    P = spec["parameters"]; t0, t1 = spec["evaluation"]["window_unix"]
    out: dict[str, dict[str, str]] = defaultdict(dict)
    keys = {",".join(str(int(s)) for s in m["schedule_unix"]): m["schedule_unix"] for m in spec["markets"]}
    for name, ev, phi in (("event-aware", True, None), ("event-aware, phi = 1", True, 1.0)):
        for key, sched in keys.items():
            out[name][key] = Policy(P, sched, t0, t1, ev, phi).digest()
    out["Feil-Nendel"]["all"] = Policy(P, [], t0, t1, False).digest()
    return dict(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fit"); f.add_argument("--backfill", type=Path, required=True); f.add_argument("--out", type=Path, required=True)
    v = sub.add_parser("verify"); v.add_argument("--spec", type=Path, required=True)
    a = ap.parse_args()
    if a.cmd == "fit":
        tickers = pick_markets(a.backfill, *TRAIN, N_MARKETS)
        markets = {tk: load_market(a.backfill, tk) for tk in tickers}
        P = fit(markets, *TRAIN)
        spec = {
            "frozen_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "model": "apma4903 research/event-aware: single-contract Bellman solve, mixture kernel, partial persistence "
                     "(sec. 3.6), withdrawal allowed; only poll closings are scheduled events",
            "train_window_unix": list(TRAIN), "evaluation": {
                "window_unix": list(EVAL), "window": "2026-10-31 00:00 ET .. 2026-11-04 12:00 ET",
                "primary": "1-minute-candle replay of the public trade tape, fill rule 'base', flattened at the window end "
                           "with the taker fee, summed over the markets below",
                "secondary": QUEUES[1:] + ["order-book replay against the recorder's tape (queue at our price = displayed "
                                           "depth ahead; fills only once that is exhausted)"],
                "benchmarks": ["Feil-Nendel (same solve, no event terms)", "event-aware with phi = 1"],
                "also_reported": ["contracts", "peak collateral", "P&L before / after each market's scheduled close"]},
            "constants": dict(lot=LOT, cap_lots=CAP, taker_fee=TAKER, gamma=GAMMA, gamma_T=GAMMA_T, dt_min=DT_MIN,
                              p_nodes=NP, rho=RHO, persistence_horizon_min=H_REV_MIN, jump_threshold=MOVE,
                              poll_close_bump=BUMP, n_markets=N_MARKETS),
            "poll_close_et": CLOSE_ET,
            "parameters": P,
            "markets": [dict(ticker=tk, state=state_of(tk), schedule_unix=schedule_of(tk)) for tk in tickers],
        }
        spec["policy_sha256"] = solve_all(spec)
        body = json.dumps(spec, indent=1, sort_keys=True)
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(body + "\n")
        print(f"wrote {a.out}; spec sha256 {hashlib.sha256(body.encode()).hexdigest()}")
        print(json.dumps({k: (round(v, 6) if isinstance(v, float) else v) for k, v in P.items() if k != "fill_points"}))
    else:
        spec = json.loads(a.spec.read_text())
        got = solve_all(spec)
        ok = got == spec["policy_sha256"]
        print("policies reproduce exactly" if ok else "MISMATCH: " + json.dumps(got))
        raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
