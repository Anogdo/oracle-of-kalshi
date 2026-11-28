# 2026 midterms: results of the pre-registered test, and a correction

Scored 2026-11-04, after the window (2026-10-31 00:00 ET .. 2026-11-04 12:00 ET) closed. Nothing was refitted. All
policies were re-solved from `frozen_policy.json` and every table matched its frozen SHA-256. 40 markets, 889,874
public trades (582M contracts) in the window.

## A flaw in the frozen scoring code

The primary rule says "flattened at the window end with the taker fee". The frozen code
(`election_policy.replay`) prices that exit at the last two-sided 1-minute quote, and falls back to **(50, 50)** when
there is none. At the window end **39 of the 40 markets had no two-sided quote**, because decided markets show 0/100
or a locked price. So every contract still held in a decided market was valued at 50c less the fee, whatever the
result.

The correct exit for a decided market is its settlement (100c if Yes, 0c if No, no fee: it settles, it does not
trade). Undecided markets keep the pre-registered rule. Both numbers are reported below. The corrected one is the
valid result; the as-frozen one is shown because it is what the pre-registered code produces.
(`score_2026.py` runs the frozen code; `score_2026_exit.py` the correction. 34 of the 40 markets were decided by the
window end.)

## The score (10-lot, cap 5, 40 markets)

| policy | primary as frozen (50c exit) | **primary, corrected** | no-improve | 2c-through | quarter | stale-2min | burst-aware (1 s) |
|---|---|---|---|---|---|---|---|
| event-aware (frozen) | +$211.25 | **−$24.51** | −$35.02 | −$69.44 | −$42.20 | −$103.12 | −$70.12 |
| event-aware, phi = 1 | +$170.54 | **−$1.81** | −$4.01 | −$57.79 | −$11.43 | −$84.13 | −$46.65 |
| Feil-Nendel | +$114.33 | **−$67.65** | −$83.99 | −$145.01 | −$93.28 | −$179.98 | −$133.72 |

All columns except "as frozen" use the corrected exit. On the 1-minute candle replay, the frozen event-aware policy
**lost money** in the scored window. It still beat Feil-Nendel under every fill rule (by $43 on the primary), but
phi = 1 did better than the frozen phi = 0.71. About 700 contracts were still held at the window end, mostly in
decided races on the losing side: the inventory the 50c fallback had hidden.

## The order-book secondary (pre-registered)

The frozen policy against the recorder's order-book tape (13.6M messages): queue position at our price, fills only
once the displayed size ahead is used up or the level is swept, 100 ms latency (`order_book_2026.py`). Decided markets
settle at their result.

| requote rule | P&L | contracts | spread capture | 5-min adverse | fills at our price / swept through |
|---|---|---|---|---|---|
| every book change | **+$56.15** | 4,759 | +$68.49 | +$15.91 | 458 / 146 |
| 2c at once, 1c after 5 s (as run live) | +$54.46 | 5,331 | +$78.90 | +$8.50 | 558 / 130 |

## Live (real money, a separate experiment)

The same frozen tables, 1-contract quotes from 01:25 ET Nov 3 (7 markets), 23 markets from 18:19 ET, 2-contract
quotes from 20:17 ET, with the runner's own rules (post-only, requote persistence, lone quotes only if they reduce
inventory from 20:47 ET). **+$5.48 by Kalshi's account** (cash $148.38 + open positions $7.10 against $150 deposited),
on 667 contracts (375 fills), all as maker. Four small positions remain open and settle later.

## The order-book replay for every policy, and at the live size

`order_book_benchmarks.py` (output `order_book_benchmarks_raw.md`) runs all three pre-registered policies through the
order-book replay with the live requote rule (2c or more at once, 1c only after 5 s). It runs them at two sizes:

- the pre-registered size: 10 contracts, all 40 markets, the whole window;
- the live run's own schedule, read from its log: its markets, its lot (1, then 2 from 20:17 ET), its up-time
  including the 16:06–17:00 ET kill-file gap, and its lone-quote rule from 20:47 ET.

| size | policy | P&L | contracts | spread capture | 5-min adverse |
|---|---|---|---|---|---|
| 10-lot, 40 markets | event-aware (frozen) | +$54.46 | 5,331 | +$78.90 | +$8.50 |
| 10-lot, 40 markets | event-aware, phi = 1 | +$55.44 | 4,648 | +$69.95 | +$12.95 |
| 10-lot, 40 markets | **Feil-Nendel** | **+$125.78** | 9,701 | +$130.11 | −$5.14 |
| as run live | event-aware (frozen) | +$6.33 | 677 | +$10.23 | −$0.31 |
| as run live | event-aware, phi = 1 | +$6.44 | 565 | +$8.58 | +$0.64 |
| as run live | **Feil-Nendel** | **+$15.69** | 1,300 | +$18.27 | −$1.40 |
| **live, real money** | event-aware (frozen) | **+$5.48** | 667 | | |

- **The simulator matches the live run.** On the live schedule it predicts +$6.33 on 677 contracts; the real run made
  +$5.48 on 667. So the 10× gap between the 10-lot replay and live is size, markets and hours, not a simulator error.
- **Feil-Nendel wins on the realistic model**, at about 2.3× the event-aware P&L at both sizes. Its quotes stay
  tighter (it has no event terms, while the event-aware policy is built to widen or step back around poll closes;
  which hours account for the difference is not yet broken out). It trades nearly twice the contracts, and its adverse selection is only slightly worse. This is the opposite of the 1-minute candle
  replay, where its tighter quotes were stale and got picked off.
- phi = 1 and the frozen phi = 0.71 are level.

### Where Feil-Nendel's +$71 comes from

`fn_advantage.py` (output `fn_advantage_raw.md`) attributes the 10-lot order-book replay through time. Each market's
P&L is split into spread captured at its fills and inventory (position × mid change), by ET clock period, and by
whether the moment falls in a poll-close window (−10 to +20 min around one of that market's scheduled closes, where
the hazard bump sits).

- **The tables:** far from a close, the two policies quote alike: 3–4c from the mid when flat. At the bump peak the
  event-aware policy quotes 16–30c away on each side, which is effectively withdrawing. Feil-Nendel stays at 3c.
- **Inside poll-close windows: +$41 of the $71 (58%).** The event-aware policy traded 262 contracts there and lost
  $4.91. Feil-Nendel traded 2,976 and made $36.18: +$39 of spread against −$3 of inventory. The order flow at the
  poll closes was profitable to keep quoting through. The jumps the bump prepares for did not pick off a 3c quote
  often enough to cost more than the spread earned. The event-aware policy also lost $10.81 of inventory in the
  6–9 pm windows: positions it already held, with quotes too far away to unload them.
- **Outside the windows: +$30 (42%).** From 6 pm to midnight the event-aware quotes sat 3.5–4.6c from the mid,
  against Feil-Nendel's 3.3c. That is the standing jump hazard plus stronger inventory aversion. It gave
  Feil-Nendel +$17 more spread. Another ~$10 is better inventory P&L from 9 pm to midnight, which is likely path
  luck as much as policy.
- **Concentration:** the two national seat-count ladders (9 scheduled closes each, so in a window for much of the
  evening) account for $25 of the gap. 23 of the 29 markets with any difference favour Feil-Nendel.
- **Caveat:** this is one night. In 2024 the two were level at settlement. There is no 2024 order-book tape to repeat
  this on: the 2024 replays are candle-based.

### Hindsight: hazards timed at ballot releases instead of poll closes

`hazard_timing.py` (output `hazard_timing_raw.md`) uses the fit's own jump definition (a 1-minute mid move of 2c or
more) and finds 571 jumps in 27 markets. Only 25% fell inside the bump's −10 to +20 min window. 29% came before the
market's first poll close, and the median lag after the latest close was 40 min: the information came with the
counts, not the closes. The event-aware policy was re-solved with only its schedule changed and replayed on the order
book (10-lot, 40 markets):

| schedule | P&L | contracts | spread | 5-min adverse |
|---|---|---|---|---|
| poll closes (frozen) | +$54.46 | 5,331 | +$78.90 | +$8.50 |
| poll close + 40 min | +$64.64 | 5,470 | +$76.83 | +$0.86 |
| oracle: one event per jump cluster, bump peaking at its first jump | +$47.36 | 3,162 | +$50.28 | +$12.48 |
| no scheduled events (standing jump hazard only) | +$94.20 | 7,716 | +$108.54 | +$5.95 |
| Feil-Nendel (no jump terms) | +$125.78 | 9,701 | +$130.11 | −$5.14 |

Better timing does not help. Perfect foresight of the jumps does worse than the poll-close schedule. Every
withdrawal costs more spread than it saves: the jumps cluster in the busiest, most profitable minutes, and a quote
3c from the mid was rarely hurt by them (Feil-Nendel's adverse selection over the whole window is −$5). The ranking
follows how much each policy quotes. The standing jump hazard alone costs $31 against Feil-Nendel. Caveat: the
replay's 100 ms latency is kinder at release moments than a slower live quoter would see.

### Why the candle replay and the order-book replay disagree: latency

`latency_sweep.py` (output `latency_sweep_raw.md`) runs the order-book replay (10-lot, 40 markets, settlement) with
the order latency swept, plus a run where quotes change only at minute boundaries, as in the candle replay:

| order latency | event-aware | Feil-Nendel | FN − EA | FN 5-min adverse |
|---|---|---|---|---|
| 100 ms | +$54.46 | +$125.78 | +$71.32 | −$5.14 |
| 500 ms | +$56.59 | +$112.71 | +$56.12 | −$9.01 |
| 2 s | +$44.10 | +$84.92 | +$40.82 | −$16.27 |
| 10 s | −$5.63 | −$2.10 | +$3.53 | −$64.01 |
| 60 s | −$124.80 | −$184.52 | **−$59.72** | −$107.89 |
| 100 ms, requote at minute boundaries only | +$39.81 | +$47.79 | +$7.98 | −$58.24 |

Feil-Nendel's lead shrinks steadily as quotes get staler. The two are level at about 10 s, and the ranking flips by
60 s. The event-aware policy's widening is protection for a slow quoter. The 1-minute candle replay is a slow quoter
twice over:
- its quotes come from the previous minute's book;
- every trade through a stale quote fills a fresh lot, since the order is never used up.

So it lands on the side of the crossover where event-aware wins. A quoter that reacts within a second or two, as the
live runner did (its order-book-replay twin matched it), is on the other side. **At 500 ms the result stands:**
Feil-Nendel still makes twice as much.

### In-sample refit to the election window

`refit_2026.py` (output `refit_2026_raw.md`, parameters `refit_2026_params.json`) refits the model on the scoring
window itself. This is hindsight, and not an upper bound: the fit matches the data, it does not maximise P&L. In election week:
- the fill rate A was about 120× the Sep–Oct fit, while 1/k stayed at 2.5c;
- diffusion was 2.9×;
- unscheduled jumps were 24×;
- phi was 1.20 (moves continued rather than reverting);
- the fitted bump has mass 3.9, peaking 46 min after the close with sd 45 min (frozen: 3, 2 min, 5 min).

| policy (10-lot, 40 markets, settlement) | order-book replay | contracts | 1-min candle replay |
|---|---|---|---|
| event-aware (frozen) | +$54.46 | 5,331 | −$24.51 |
| Feil-Nendel (frozen parameters) | +$125.78 | 9,701 | −$67.65 |
| event-aware, refit | +$33.90 | 3,798 | **+$15.08** |
| event-aware, refit with frozen bump | +$88.30 | 6,940 | −$60.33 |
| Feil-Nendel, refit | **+$115.01** | 10,518 | −$143.46 |

Refitting makes the event-aware policy the best slow quoter: it is the only positive score on the candle replay. It
also makes it the worst fast quoter: it withdraws more, and on the order book it does worse than the frozen version.
The gap is structural, not a calibration problem. In the solver, a jump that crosses a resting quote always fills it
at the old price: the `ib` / `ia` terms in `election_policy.Policy`, applied with probability 1. That assumes the
quoter cannot cancel before the jump trades, which is true of the candle replay and false of a quoter that reacts in
under a second. The better the jump risk is estimated, the more the policy overpays to avoid it.

### Scheduled hazards only (unscheduled jump rate set to 0)

`scheduled_only.py` (output `scheduled_only_raw.md`) prices jump risk only inside the poll-close bumps. With
lambda_u = 0 and no schedule, the event-aware solve is exactly Feil-Nendel. So the two event terms split Feil-Nendel's
lead over the frozen policy:

| frozen parameters (10-lot, 40 markets, settlement) | order-book replay | contracts | 1-min candle replay |
|---|---|---|---|
| both terms (the frozen policy) | +$54.46 | 5,331 | −$24.51 |
| unscheduled hazard only (no bumps; `hazard_timing.py`) | +$94.20 | 7,716 | |
| poll-close bumps only (lambda_u = 0) | +$84.84 | 6,612 | −$34.89 |
| neither (= Feil-Nendel) | +$125.78 | 9,701 | −$67.65 |

Dropping the unscheduled hazard is worth +$30. Dropping the bumps is worth +$40. Together they make up the $71 gap, so
each term costs money on its own on the order-book replay. With refit parameters and lambda_u = 0, the result is
+$36.59 with the fitted (wide) bump and +$89.48 with the frozen one. Feil-Nendel still leads every variant.

### Probabilistic jump fill

`jump_fill.py` (output `jump_fill_raw.md`) adds `P["pi_jump"]` to the solver: the probability that a jump crossing a
resting quote fills it. The default of 1 reproduces every frozen table exactly (`election_policy verify`).

**Estimating pi.** On Feil-Nendel's order-book replay, take the 1-minute book-mid moves of 2c or more that crossed the
quote resting at the minute's start. That side was filled during the minute in 54% of them at 100 ms (134 of 248)
and in 53% at 500 ms. This is an upper estimate, since any fill on that side in the minute counts. It barely changes
with latency: the trade that moves the price is often the one that fills us, and no cancel beats that.

| pi (frozen parameters, 10-lot, 40 markets) | order-book replay | contracts | 1-min candle replay |
|---|---|---|---|
| 0 | +$126.94 | 9,464 | −$66.26 |
| 0.05 | +$88.84 | 7,044 | −$14.43 |
| 0.1 | +$91.59 | 6,881 | −$16.24 |
| 0.2 | +$84.52 | 6,710 | −$20.99 |
| 0.3 | +$85.95 | 6,641 | −$22.56 |
| 0.5 | +$76.42 | 6,554 | −$36.62 |
| 0.75 | +$81.43 | 6,197 | −$27.10 |
| 1 (frozen) | +$54.46 | 5,331 | −$24.51 |
| Feil-Nendel | +$125.78 | 9,701 | −$67.65 |

At the estimated pi of about 0.5, the policy makes about $22–27 more than the frozen one but still trails
Feil-Nendel by about $45. The response is a step, not a slope. Any pi above 0 costs $35–40 and contracts fall by a
quarter, and pi between 0.05 and 0.75 changes little. The likely reason is the frozen fill rate. A was fitted on the
quiet pre-election backfill and is about 120× below election week (`refit_2026.py`). With spread income that small,
even a 5% chance of a jump fill outweighs it, so the policy withdraws whenever a jump is priced. So the binding
misspecification looks like the fill rate rather than the jump fill. This is not yet tested separately.

### Flow that rises with the events

`flow_term.py` (outputs `flow_term_raw.md` and `flow_term_params.json`) adds `P["flow_c"]` to the solver. Ordinary
fill intensity becomes A(t) = A0 (1 + c · shape(t)), with shape the market's bump profile peaking at 1 per close. At
c = 0 the frozen tables reproduce exactly. Regressing per-minute traded volume (relative to each market's mean) on
the profile gives c = 15.6 for the frozen bump (flow ×16.6 at its peak) and 8.5 for the fitted bump (×9.5). Refit A
is rescaled to the between-events baseline.

| policy (10-lot, 40 markets, settlement) | order-book replay | contracts | 1-min candle replay |
|---|---|---|---|
| event-aware (frozen) | +$54.46 | 5,331 | −$24.51 |
| frozen parameters + flow | +$55.53 | 5,321 | −$25.20 |
| refit, fitted bump, no flow | +$33.90 | 3,798 | +$15.08 |
| refit, fitted bump + flow | +$107.92 | 8,060 | −$92.92 |
| refit, fitted bump + flow, pi = 0.54 | **+$117.46** | 9,401 | −$107.58 |
| refit, frozen bump + flow | +$94.28 | 7,302 | −$61.02 |
| Feil-Nendel, refit (same parameters) | +$115.01 | 10,518 | −$143.46 |
| Feil-Nendel, frozen parameters | +$125.78 | 9,701 | −$67.65 |

- **The flow term was the main missing piece.** With refit parameters it is worth +$74 (from +$34 to +$108). The
  policy now sees the bump as income as well as risk, and quotes through it.
- **With the measured pi as well, the event-aware policy edges Feil-Nendel on the same parameters** (+$117 against
  +$115). It still trails Feil-Nendel on the frozen parameters by $8. One night with no confidence intervals: call it
  a tie.
- **With the frozen parameters the flow term changes nothing.** The pre-election A is so small that even ×16 at the
  peak is negligible income.
- **The best the corrected model can do on this night is behave like Feil-Nendel around the events.** For a fast
  quoter the night's information arrived as small trending moves that rarely picked it off, so there was nothing for
  the event terms to protect against. They pay where a predictable event brings large discrete pickoff risk.

### The existing model with one known event per market (its largest move), no unscheduled hazard

`worst_move.py` (output `worst_move_raw.md`) keeps the frozen parameters and bump shape, sets lambda_u = 0, and gives
each market one scheduled event, peaking at its largest move: perfect foresight of one event. Away from it, the
policy equals Feil-Nendel.

| event at | policy | order-book replay | contracts | P&L in the event windows (−15 / +30 min) | contracts there | 1-min candle replay |
|---|---|---|---|---|---|---|
| largest 1-min move | event-aware | +$92.91 | 5,950 | +$18.82 | 629 | **+$51.05** |
| largest 1-min move | Feil-Nendel | +$125.78 | 9,701 | +$46.14 | 4,223 | −$67.65 |
| largest 5-min move | event-aware | +$102.69 | 5,829 | +$24.60 | 637 | **+$54.93** |
| largest 5-min move | Feil-Nendel | +$125.78 | 9,701 | +$45.13 | 4,339 | −$67.65 |

- **On the candle replay, this is the use case.** Knowing one event per market turns −$68 into +$51–55, a gain of
  $119–123. This is the strongest event-aware result in the study.
- **On the order book, even the largest moves did not hurt Feil-Nendel.** It earned +$46 in those windows on 4,223
  contracts. Stepping back saved real pickoffs in only a few markets (SC Senate +$4.45, MS Senate +$1.26) and gave up
  more elsewhere (ME Senate −$9.18).

**Why: at book resolution the big moves were not jumps.** `move_granularity.py` (output `move_granularity_raw.md`)
rebuilds the book across each market's largest 1-minute move. The MS Senate +30c minute came as 541 mid changes, none
larger than 3c. The largest single mid change is a poor gap measure, though: a large taker order can sweep one side of
the book and have it refill within milliseconds. TX governor's "19.5c step" at 20:02:51 was one: the bids were swept
from 43c to 22.5c and refilled to 42c within about 40 ms. So was SC Senate's "11c step" at 19:55:29 (52.5c to 38c
and back to 52c within 0.1 s). Measured instead on the mid sampled once a second, the largest step was a median of
33% of the move across the 17 moves of 5c or more. No move arrived in one step; the most gap-like was the House seats
ladder (9.5c of 13.5c within a second), then TX governor (7c of 15c) and TX Senate (3.9c of 8c). A jump is defined
at 1-minute resolution in
the fit, and to a 1-minute quoter these moves are jumps. A quoter that requotes every 100 ms walks down the staircase
with the price: for it, the move is fast diffusion. Event-awareness pays when information arrives faster than the
quoter can reprice, which is true of the candle replay and, partly, of the few fast moves.

### Where Feil-Nendel lost

`fn_losses.py` (output `fn_losses_raw.md`) marks both policies' order-book replays to the mid every minute.
Feil-Nendel's worst market lost $4.20 (SC Senate). Only four markets lost money, −$11 in all, against +$126 total.
Its 15 worst 15-minute stretches sum to −$23.52; the event-aware policy lost −$16.05 in the same stretches. Its 15
worst 60-minute stretches sum to −$30.32, against −$23.64.

**Almost none of it is pickoff.** In nearly every stretch the fills made money: spread at the fill was positive in 14
of the 15 worst 15-minute stretches. The loss is from holding: inventory built earlier, then carried through a
sustained move as results came in. The moves are staircases (largest single step 1–5c). Many stretches have no fills
at all:
- TX Senate held +50 (the cap) through a −5c drift;
- ME Senate held +30 through −6.5c;
- the House seats ladder held −8 through +31.5c.

The quote on the reducing side was never hit, because nobody wanted the losing side. Feil-Nendel's risk on election
night was inventory carried through information-driven trends, not stale fills at jumps. The event-aware model's
protection (widen or withdraw so a jump cannot fill a stale quote) works on the other channel, which is why it saved
only about $7 of these losses and cost far more in spread.

### The inventory channel

`inventory_channel.py` (output `inventory_channel_raw.md`) tests whether event-awareness pays by arriving small at
the events rather than by quoting wider in them.

| policy (10-lot, 40 markets, settlement) | order-book P&L | from fills | from holding | contracts | mean abs position 30 min before a close / at it | 1-min candle |
|---|---|---|---|---|---|---|
| Feil-Nendel | +$125.78 | +$130.11 | −$4.33 | 9,701 | 3.9 / 3.5 | −$67.65 |
| event-aware (frozen) | +$54.46 | +$78.90 | **−$24.44** | 5,331 | 7.6 / 8.7 | −$24.51 |
| event-aware, lambda_u = 0, phi = 1 | +$85.78 | +$92.68 | −$6.90 | 6,439 | 4.8 / 5.2 | −$37.54 |
| event-aware, lambda_u = 0, phi = 1.2 | +$87.86 | +$90.92 | −$3.06 | 6,361 | 4.8 / 5.3 | −$36.90 |
| Feil-Nendel + reduce-only −30 / +60 min | +$72.23 | +$74.22 | −$1.99 | 5,641 | 2.0 / 1.3 | −$14.98 |
| Feil-Nendel + reduce-only −30 / +120 min | +$69.44 | +$64.57 | +$4.87 | 4,920 | 2.0 / 1.3 | −$9.73 |

- **Feil-Nendel's whole holding cost was −$4.33.** Its worst stretches (`fn_losses.py`) were offset by holding gains
  elsewhere.
- **Arriving flat works but has little to save.** The reduce-only rule halves the position at the closes and turns
  holding to +$4.87, a $9 improvement, but gives up $56–66 of spread.
- **The frozen event-aware policy is worse on inventory than Feil-Nendel**: −$24.44 of holding, about twice the
  position at the closes. Without the unscheduled hazard and with phi of 1 or more, it carries less, but still not
  less than Feil-Nendel.
- **The ceiling.** For a 100 ms quoter on this night, Feil-Nendel's total risk cost was about $9–10: −$5 of 5-minute
  adverse selection and −$4 of holding, against +$130 of spread. Nothing that protects against pickoffs or inventory
  could have saved more than that.

### The one-shot event regime, restored

The paper's model treats an anticipated event as one-shot: a pending / completed state, with the scheduled hazard
switched off once the event has happened. The weather application replaced that with a deterministic hazard that
recurs (a Gaussian bump of integrated hazard 3 after every report). The election policy inherited that version, so
each poll close's bump ran its full course whatever the market did. `election_policy.OneShotPolicy` restores the
two regimes. Inside each event's window (bump peak ± 4 sd, cut at the midpoint where two would overlap), that
event's jump moves pending to completed; other events' bump tails stay priced. With no events it reproduces `Policy`
exactly, and the frozen tables still verify. (A first version shared one completed state across overlapping
windows, which switched off every scheduled hazard in the national ladders, whose waves are 30 min apart. It
overstated the one-shot results by $5–6. The figures below are from the corrected version.) `OneShotRun` marks an event as happened at
the first 1-minute mid move of 2c or more after its close. `one_shot.py` (output `one_shot_raw.md`):

| frozen parameters, poll-close schedule (10-lot, 40 markets, settlement) | order-book replay | contracts | 1-min candle replay |
|---|---|---|---|
| deterministic hazard (frozen) | +$54.46 | 5,331 | −$24.51 |
| deterministic hazard, lambda_u = 0 | +$84.84 | 6,612 | −$34.89 |
| **one-shot** | **+$82.28** | 6,950 | −$29.77 |
| **one-shot, lambda_u = 0** | **+$98.95** | 8,572 | −$69.68 |
| Feil-Nendel | +$125.78 | 9,701 | −$67.65 |

- **Restoring the one-shot regime is worth +$28 as frozen** (+$54 to +$82), about 40% of the gap to Feil-Nendel.
  With the unscheduled hazard off it is worth +$14 more (+$85 to +$99).
- **Detection.** 40 of the 88 market-closes were detected as having happened, a median 1.8 min after the close. The
  other 48 saw no 2c move in their window, and the policy stayed pending, and wide, through all of them.
- **Still $27 short of Feil-Nendel** with lambda_u = 0. What remains is the pending time: the 18 minutes before each
  close, where the bump is already rising, and the 48 windows where nothing happened.

### One-shot combined with the other refinements

`one_shot_combined.py` (output `one_shot_combined_raw.md`). All rows: lambda_u = 0, poll-close schedule, one-shot
regime.

| variant (10-lot, 40 markets, settlement) | order-book replay | contracts | 1-min candle replay |
|---|---|---|---|
| one-shot | +$98.95 | 8,572 | −$69.68 |
| + pi 0.54 | +$98.97 | 8,614 | −$64.36 |
| + pi + flow | +$102.82 | 8,627 | −$65.04 |
| + pi + flow, refit parameters | **+$114.50** | 10,207 | −$127.33 |
| + pi + flow, refit, fitted bump | +$108.20 | 10,324 | −$136.08 |
| Feil-Nendel, refit (same parameters) | +$115.01 | 10,518 | −$143.46 |
| Feil-Nendel, frozen parameters | +$125.78 | 9,701 | −$67.65 |

Once the one-shot regime is in, pi and the flow term add little on the frozen parameters (+$4 together): the policy
is already back to normal quoting a couple of minutes after each close. With refit parameters it comes within $0.51
of Feil-Nendel on the same parameters. Every correction brings the event-aware policy to parity, none past it.

**SC Senate at its real close, no hindsight** (`example_window.py --oneshot 1`). The one-shot policy quoted wide for
the 15 min before the 19:00 close (17 / 68 around a 37c mid), detected the close at 19:01 on a 3c move, and quoted
like Feil-Nendel from 19:02. The moves that cost Feil-Nendel came at 19:33–19:56, with nothing scheduled. With
lambda_u = 0 the two policies end within $0.10. With lambda_u as frozen, the event-aware policy is $3.10 ahead, but
only because a quote 1c wider was not hit at the 19:40 spike: luck, not the event logic.

### Price shocks at the poll closes

`close_shocks.py` (output `close_shocks_raw.md`) scores every one of the 88 market-closes, from 15 min before to 30
min after, on the frozen policies' order-book replays (`fn_losses.py`). 17 closes saw a 1-minute move of 5c or more.
At those, the event-aware policy was ahead of Feil-Nendel by more than $0.25 once and behind 16 times (−$43 in all).
At the five closes with a 10c+ move it was behind every time (−$22). Over all 88 closes it was ahead 6 times and
behind 27 (−$51).

The one win was the House seats ladder at 19:00 (+$2.30: event-aware +$0.43, Feil-Nendel −$1.87). Both policies
went into the close short 8 as the price rallied from 43c to 58.5c. After the close it reversed to 40.5c over 30
minutes. Feil-Nendel bought 10 at about 57c at 19:03 and 10 more at about 49.5c at 19:12, and was filled on the way
down. The event-aware policy had pulled its quotes back for the bump, took no fills, and kept the short as the price
fell. That is the intended mechanism: no fills during a directional move right after an event. It is one case, worth
$2.30, and part of it is the short position both policies happened to hold. The largest shocks (NE Senate 21.5c,
TX governor 15c, the House seats ladder at 20:00 and 20:30) were where Feil-Nendel made the most by quoting through.

## Reading the three together

- The 1-minute candle replay is the harshest model on election night. It quotes off the previous minute's candle,
  and prices were moving several cents a minute, so its quotes were often stale and its fills were picked off: more
  contracts (11,844) and a loss.
- The order-book replay quotes off the real book, as the live runner did. It traded less (4,759 contracts), its fills
  were on average followed by *favourable* moves, and it made money.
- The live run, the only one with real fills, agrees with the order-book replay in sign.
- The frozen policy's edge over Feil-Nendel holds only on the candle replay, the model that was least like the live
  run. On the order-book replay, which matches the live run, Feil-Nendel made more than twice as much. Its edge over
  phi = 1 holds on neither.

## The 2024 study, re-checked for the same flaw

The 2024 replays used the same exit code. 17 of their 40 races had no two-sided quote at that window's end
(`research/election_2024/exit_check_2024.py`):

| 2024, whole test | as published | valued at settlement |
|---|---|---|
| event-aware (poll closes only), base | +$631 | **+$590** |
| Feil-Nendel, base | +$498 | **+$592** |
| event-aware, burst-aware | +$421 | **+$407** |
| Feil-Nendel, burst-aware | +$355 | **+$463** |

Both policies still made money in 2024, but **the event-aware policy's advantage over Feil-Nendel disappears**: level
on the base rule, behind on the burst-aware rule. Every 2024 comparison derived from the published figures needs this
correction (`poll_close_only.md`, `burst_2024.py`, the capacity and touch-clamp studies, and §13 of the apma4903 PR).

## Size-weighted mid as the policy centre (2026-11-14, `microprice_replay.py`)

Order-book replay, pre-registered 10-lot, 40 markets. The policy is centred on (1−w)·mid + w·(b·Qa + a·Qb)/(Qb + Qa),
where Qb and Qa are the displayed sizes at the best bid and ask.

| policy | centre | P&L at settlement | contracts | spread capture | 5-min adverse |
|---|---|---|---|---|---|
| Feil-Nendel | mid | $+125.78 | 9,701 | $+130.11 | $−5.14 |
| Feil-Nendel | half-weighted | $+118.48 | 8,537 | $+113.88 | $−2.27 |
| Feil-Nendel | weighted | $+119.75 | 9,739 | $+112.65 | $+2.60 |
| event-aware (frozen) | mid | $+54.46 | 5,331 | $+78.90 | $+8.50 |
| event-aware (frozen) | half-weighted | $+59.43 | 4,900 | $+75.26 | $+11.21 |
| event-aware (frozen) | weighted | $+73.97 | 5,690 | $+80.41 | $+16.90 |

For Feil-Nendel, the weighted centre turns adverse selection from −$5 into +$3, but costs $17 of spread: net −$6.
It helps the event-aware policy by $19.5. Neither change closes Feil-Nendel's lead.

Predictive check on the 09-19/20 exchange-wide tape. Regressing the mid's move over tau on (weighted − mid) gives beta
far below 1. Across all markets at 60 s it is 0.00–0.01, and the fully weighted mid forecasts worse than the plain mid
(MSE ratio 1.1–4.7). The size imbalance is informative only when shrunk, and most so in the temperature markets: beta
at 300 s on 1c spreads is KXHIGHNY 0.67, KXHIGHLAX 0.55, KXHIGHCHI 0.23.

### With depth beyond the touch

The touch-only version above used only the sizes at the best prices, so two depth-based centres were added:
- **imbalance within k ticks:** sizes summed within k ticks of each best price;
- **VWAP midpoint:** the midpoint of the VWAPs of the first D contracts on each side.

Predictive test (a depth extract of an exchange-wide tape and a regression script, neither included here):
- beta is fitted on 09-19 and scored on 09-20 (out of sample);
- the score is R² of the mid's move, ×1000, on spreads of 3c or less.

| family, tau 300 s | touch | within 2 | within 3 | within 5 | within 10 | VWAP 100 | VWAP 1,000 |
|---|---|---|---|---|---|---|---|
| temperature (KXHIGH*) | 13.5 | 18.3 | **19.5** | 14.1 | 3.7 | 10.9 | −0.3 |
| weekly gas | 37.0 | 33.5 | 55.0 | 37.6 | 3.5 | **61.5** | 34.3 |
| all ten families | 0.8 | 0.4 | 0.1 | 0.1 | 0.1 | 0.5 | −0.1 |

- **Depth of 2–3 ticks beats the touch.** In temperature it explains about 45% more at 5 minutes, and about 20% more at 60 s (8.1 against 6.6).
- **Deeper depth adds nothing.** 10 ticks, or VWAP over 1,000 contracts or more, falls back toward zero.
- **The signal stays small.** The best cell explains about 2% of the 5-minute move in temperature and about 6% in weekly gas.
- **In the sports winner markets nothing helps.**

Order-book replay with the same centres (10-lot, 40 markets):

| policy | mid | touch, w=1 | within 3, w=1 | within 10, w=1 | VWAP 100, w=1 | VWAP 1,000, w=1 |
|---|---|---|---|---|---|---|
| Feil-Nendel | **$+125.78** | $+119.75 | $+124.69 | $+118.35 | $+123.42 | $+123.17 |
| event-aware (frozen) | $+54.46 | **$+73.97** | $+73.94 | $+72.88 | $+53.55 | $+57.72 |

- **For Feil-Nendel, depth turns adverse selection positive but costs the same in spread.** Within 3 ticks takes adverse from −$5 to +$16, spread from $130 to $109, and P&L ends level with the plain mid.
- **No centre beats the plain mid for Feil-Nendel.**
