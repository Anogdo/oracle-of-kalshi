# Oracle of Kalshi: code and data for the slides

The solver, the two live demos and the data they read, from the APMA4903 talk *Oracle of Kalshi: Event-aware Market Making in Prediction Markets*. Everything here runs top to bottom on a fresh clone.

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/). Run every command from the repository root.

## 1. The solver

[`python/kalshi_data/research/election_policy.py`](python/kalshi_data/research/election_policy.py) is the model and its backward-induction solver (`Policy`), which is steps 1–9 on the slides. It reads only the frozen parameters in [`research/election_2026/frozen_policy.json`](research/election_2026/frozen_policy.json), the spec used on election night.

Known-answer checks (slide "Checking the solver against known answers", about 5 s):

```
uv run --project python python research/election_2026/solver_checks.py
```

## 2. Demo: solving the policy tables

Slide "Live demo: running the solver". This re-solves all 8 action tables (one per poll-close schedule, 40 markets), which takes about 2 minutes. It writes them only if each table's SHA-256 matches the hash frozen on Oct 29 in `frozen_policy.json`, and it checks 20,000 random lookups per table against the live runner's own lookup code, [`deploy/election_mm.py`](deploy/election_mm.py):

```
cd python
uv run python -m kalshi_data.research.election_tables --spec ../research/election_2026/frozen_policy.json --out ../tables
cd ..
```

The tables (111 MB) are therefore rebuilt, not downloaded. The hash check proves they are byte-identical to the ones traded.

## 3. Demo: replaying election night

Slide "Live demo: replaying election night". This replays the House seats ladder around the 8:00 pm ET poll close against the recorded order book, running the event-aware policy and Feil–Nendel side by side (10-lot, the live requote rule, 100 ms latency):

```
uv run --project python python research/election_2026/example_window.py data/tape_house_seats \
    --ticker KXDHOUSESEATS-27-249 --from 1793753400 --to 1793754480 --out house8.json
```

It reads two data files:
- [`data/tape_house_seats/`](data/tape_house_seats/): every order-book snapshot, delta and trade for `KXDHOUSESEATS-27-249` from Kalshi's public WebSocket feed, Oct 28 – Nov 4, 2026. It is the one market of the recorded 40-market tape this demo uses, from the first snapshot on, so the book is valid when the window opens.
- [`data_aws/election_score/markets_final.json`](data_aws/election_score/markets_final.json): the markets' final results from Kalshi's public API, used to settle positions at the window end.

## 4. Election-night results

[`research/election_2026/RESULTS.md`](research/election_2026/RESULTS.md) holds the scored live run and the order-book replay results quoted on the slides.

## Also linked from the slides

Haonan Gong's numerical check for nugget 3, a standalone script with no inputs: [Haonan_Nugget3_Numeric_Check.py](https://github.com/Anogdo/apma4903/blob/34899058f8ac85501571a42ae871c9a2b237da48/research/event-aware/simulation/Haonan_Nugget3_Numeric_Check.py).
