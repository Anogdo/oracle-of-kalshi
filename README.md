# Oracle of Kalshi: code and data for the slides

The solver, the two live demos and the data they read, plus the nugget 1 experiments, from the APMA4903 talk *Oracle of Kalshi: Event-aware Market Making in Prediction Markets*. Everything here runs top to bottom on a fresh clone.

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

## 5. Nugget 1: the cost of using the wrong k (Sarah Kamdem)

[`nugget_1/`](nugget_1/) holds the numerical validation and robust calibration from Sarah's slides. It reads no data: every input is a fixed parameter in the code, and the simulations use seed 20261014. [`monte_carlo.py`](nugget_1/monte_carlo.py) is the shared grid solver, fixed-policy evaluator and path simulator; the two experiments import it.

The loss identity (slides "Do the two loss estimates agree?" and "Are the results stable?", about 1 minute): with the true k = 20, it compares the backward-evaluated loss of quoting with k̂ = 10, 15, 20, 25 or 30 against the Hamiltonian gaps summed over simulated paths, then refines the time step and the path count:

```
uv run --project python --with matplotlib python nugget_1/fn_loss_validation.py
```

The robust choice of k̂ (slides "Choosing k̂ when the true k is unknown" and "A robust choice is not necessarily the midpoint", about 1½ minutes): it computes the loss for every true k and assumed k̂ from 15 to 25 in steps of 0.5, then picks the k̂ with the smallest worst-case loss (k̂ = 19, worst-case loss 0.01556):

```
uv run --project python --with matplotlib python nugget_1/fn_robust_k.py
```

Each writes its JSON and figures to [`nugget_1/results/`](nugget_1/results/), which already holds the outputs shown on the slides. Re-running reproduces both JSON files exactly.

## 6. Nugget 3: quote widening under unscheduled news (Haonan Gong)

[`Haonan_Nugget3_Numeric_Check.py`](nugget_3/Haonan_Nugget3_Numeric_Check.py) reproduces the 31-quote comparison in Nugget 3. It uses Python 3.9+ and the standard library. All synthetic inputs are defined in the script.

```sh
python nugget_3/Haonan_Nugget3_Numeric_Check.py
```

The script checks the 55¢/56¢ tie at approximately 0.515711 news arrivals per model time unit. With a news arrival rate of 0.52, the best posted ask is 56¢ under full persistence and 55¢ under 71% persistence.
