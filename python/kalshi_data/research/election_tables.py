"""Export the frozen 2026 election policy as flat lookup tables for the live runner (deploy/election_mm.py).

The host has Python 3.9 and no numpy, so each solved action table is written as raw bytes (uint8, C order,
shape (nt, NP, 2*cap+1, 2)) next to a manifest holding the depth grids. Every table's SHA-256 must equal the
frozen spec's `policy_sha256`, and a pure-Python lookup (the same code the runner uses) is checked against
Policy.__call__ on random states before anything is written.

    uv run python -m kalshi_data.research.election_tables \
        --spec ../research/election_2026/frozen_policy.json --out ../../data_aws/election_tables
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from pathlib import Path

from kalshi_data.research.election_policy import NP, Policy

CONTROLLER = "event-aware"
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "deploy"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--checks", type=int, default=20000)
    a = ap.parse_args()
    import election_mm  # noqa: E402  (the runner's lookup, so the check covers the code that trades)

    spec = json.loads(a.spec.read_text())
    P = spec["parameters"]; t0, t1 = spec["evaluation"]["window_unix"]
    a.out.mkdir(parents=True, exist_ok=True)
    keys = {",".join(str(int(s)) for s in m["schedule_unix"]): m["schedule_unix"] for m in spec["markets"]}
    tables = {}
    for key, sched in keys.items():
        pol = Policy(P, sched, t0, t1, True, None)
        digest = pol.digest()
        if digest != spec["policy_sha256"][CONTROLLER][key]:
            raise SystemExit(f"schedule {key}: solved table {digest} does not match the frozen spec")
        name = f"table_{digest[:16]}.bin"
        (a.out / name).write_bytes(pol.acts.tobytes())
        tables[key] = dict(file=name, sha256=digest, t0=pol.t0, nt=pol.nt, dt_min=pol.dt_min, cap=pol.cap, lot=pol.lot,
                           np=NP, p=pol.p.tolist(), db=pol.db.tolist(), da=pol.da.tolist())
        # the runner's lookup must agree with the solver's on random states, including the edges
        tab = election_mm.Table(tables[key], (a.out / name).read_bytes())
        rng = random.Random(7)
        for _ in range(a.checks):
            T = rng.uniform(t0 - 3600, t1 + 3600)
            mid = rng.choice([rng.uniform(0, 1), rng.randint(0, 100) / 100, rng.randint(0, 200) / 200])
            pos = rng.randint(-8, 8) * rng.choice([1, 5, 10])
            if pol(T, mid, pos) != tab.quote(T, mid, pos):
                raise SystemExit(f"lookup mismatch at {T, mid, pos}: {pol(T, mid, pos)} vs {tab.quote(T, mid, pos)}")
        print(f"{key or '(no events)'}: {digest[:16]} ok ({a.checks} lookups match)", flush=True)
    manifest = dict(spec_frozen_at_utc=spec["frozen_at_utc"], controller=CONTROLLER, window_unix=[t0, t1],
                    spec_sha256=hashlib.sha256(a.spec.read_bytes()).hexdigest(), tables=tables,
                    markets={m["ticker"]: ",".join(str(int(s)) for s in m["schedule_unix"]) for m in spec["markets"]})
    (a.out / "manifest.json").write_text(json.dumps(manifest))
    print(f"wrote {len(tables)} tables and manifest.json to {a.out}")


if __name__ == "__main__":
    main()
