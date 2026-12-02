"""Reproduce the Nugget 3 quote comparison with Python 3.9 or later.

Run: python Haonan_Nugget3_Numeric_Check.py
The synthetic inputs are defined below. The script reads no external files.
Jump sizes and quote distances are in cents. Profit rates are in dollars per
model time unit.
"""

from math import exp, fsum, isclose
from typing import NamedTuple


FAIR_VALUE_CENTS = 50
ARRIVAL_SCALE = 8
FILL_DECAY = 20
NEWS_RATE = 0.52
JUMP_LAW = ((-6, 0.5), (6, 0.5))
MAX_DISTANCE_CENTS = 30
BASELINE_DISTANCE_CENTS = 5
HIGHER_DISTANCE_CENTS = 6


class QuoteScore(NamedTuple):
    ask_cents: int
    ordinary_rate: float
    news_profit_rate: float
    profit_rate: float


def ordinary_rate(distance_cents: int) -> float:
    distance = distance_cents / 100
    return ARRIVAL_SCALE * distance * exp(-FILL_DECAY * distance)


def mean_news_markout(distance_cents: int, persistence: float) -> float:
    """Expected dollar markout per arrival under strict crossing.

    The full jump triggers a stale sale when it exceeds the ask distance.
    The sale is marked at the fair value after the persistent share of the jump.
    """
    return fsum(
        probability * (distance_cents - persistence * jump_cents) / 100
        for jump_cents, probability in JUMP_LAW
        if jump_cents > distance_cents
    )


def enumerate_quotes(news_rate: float, persistence: float) -> list[QuoteScore]:
    rows = []
    for distance_cents in range(MAX_DISTANCE_CENTS + 1):
        ordinary = ordinary_rate(distance_cents)
        news_profit = news_rate * mean_news_markout(distance_cents, persistence)
        rows.append(
            QuoteScore(FAIR_VALUE_CENTS + distance_cents, ordinary, news_profit, ordinary + news_profit)
        )
    return rows


def continuous_ask(news_rate: float) -> float:
    """Return the continuous optimum in cents for the displayed news rates.

    For these rates the derivative inside (5c, 6c) strictly decreases through
    zero. The news term has slope news_rate / 2 in that interval under either
    persistence assumption. Ordinary revenue decreases above 6c, where the
    stale sale is no longer triggered.
    """
    left, right = 0.05, 0.06
    for _ in range(60):
        distance = (left + right) / 2
        slope = ARRIVAL_SCALE * exp(-FILL_DECAY * distance) * (1 - FILL_DECAY * distance)
        if slope + news_rate / 2 > 0:
            left = distance
        else:
            right = distance
    return FAIR_VALUE_CENTS + 100 * ((left + right) / 2)


def main() -> None:
    print(f"Fair value = {FAIR_VALUE_CENTS}c, A = {ARRIVAL_SCALE}, k = {FILL_DECAY}, lambda_u = {NEWS_RATE}")
    print("Jumps are -6c or +6c with equal probability. Dollar rates are per model time unit.")

    for persistence, expected_best in ((1.0, 56), (0.71, 55)):
        rows = enumerate_quotes(NEWS_RATE, persistence)
        best, runner_up = sorted(rows, key=lambda row: row.profit_rate, reverse=True)[:2]
        assert len(rows) == 31
        assert best.ask_cents == expected_best and best.profit_rate > runner_up.profit_rate
        print(f"\nPersistence = {persistence:.2f}")
        print(f"{'ask (c)':>9} {'ordinary':>12} {'news markout':>14} {'net rate':>12}")
        for row in rows:
            print(f"{row.ask_cents:9d} {row.ordinary_rate:12.6f} {row.news_profit_rate:14.6f} {row.profit_rate:12.6f}")
        print(f"Best of 31 quotes: {best.ask_cents}c.")

    ordinary_cost = ordinary_rate(BASELINE_DISTANCE_CENTS) - ordinary_rate(HIGHER_DISTANCE_CENTS)
    markout_improvement = mean_news_markout(HIGHER_DISTANCE_CENTS, 1.0) - mean_news_markout(
        BASELINE_DISTANCE_CENTS, 1.0
    )
    full_persistence_cutoff = ordinary_cost / markout_improvement
    tie = enumerate_quotes(full_persistence_cutoff, 1.0)
    assert isclose(
        tie[BASELINE_DISTANCE_CENTS].profit_rate, tie[HIGHER_DISTANCE_CENTS].profit_rate, abs_tol=1e-12
    )
    print(f"\nFull-persistence tie rate: {full_persistence_cutoff:.12f} news arrivals per model time unit.")
    for news_rate in (0.30, 0.52):
        ask = continuous_ask(news_rate)
        grid_best = max(enumerate_quotes(news_rate, 1.0), key=lambda row: row.profit_rate)
        print(f"Full persistence, lambda_u = {news_rate:.2f}: continuous {ask:.6f}c, grid {grid_best.ask_cents}c.")


if __name__ == "__main__":
    main()
