# Multi-site challenge event backend

A dependency-free Python backend (standard library only, Python 3.11) for a
multi-venue experience event. Participants receive a challenge card on site;
each challenge slot may be served by several equivalent project variants, some
stations can close at short notice, and results recorded offline must be
reconciled without silently consuming a slot.

## Run it

```bash
python3 -m unittest discover -s tests -v      # 56 tests
python3 demo.py                                # event-flow demo -> demo_output.json
python3 demo_finance.py                        # subsidy/finance demo -> demo_finance_output.json
python3 -m app.server --port 8080 --seed samples/scenario.json
```

`python3 -m app.server --journal run.jsonl` appends every state change to a JSONL
event journal; restarting with the same file rebuilds all live state (including
reservations and authorization grants). `--reset` enables `POST /admin/reset`.

## Rules encoded

* **Equivalence and scoring.** A challenge defines its variant scope, the
  approved assist configurations, and `scoring_rule: max`. A card snapshots
  these at issue time, so later rule edits never change an issued card. One
  challenge slot is consumed per card; every result for it competes, and the
  highest score counts regardless of attempt order. Lower or duplicate results
  stay visible with `counted: false` and their reason.
* **One person, one place.** Bookings are checked both against the segment's
  capacity and against the same participant's other confirmed or live windows
  in any station, so a second card cannot double-book them; the error reports
  the earliest feasible start.
* **Assist configuration.** Admission picks the smallest approved configuration
  covering the participant's stated needs that the station can also provide. If
  none exists the admission is refused. If the station reports that the
  configuration was not actually met, the attempt is recorded as a non-counting
  `config_not_met` result and the card's slot stays free; scoring configs are
  re-validated against the card's snapshot on every recompute.
* **Temporary closure.** `POST /stations/{id}/close` atomically:
  1. plans participants who are already under way first, so they keep their
     original card and get complete scores;
  2. then plans participants who have not started yet;
  3. then prefers stations that need no variant switch and little extra travel
     (by fewest moves, travel minutes, wait, and most free seats), and never
     widens or narrows the card's frozen equivalence scope.
  Each relocation is a new visit with a fresh authorization grant and the same
  card; the old visit becomes `relocated`. Anyone who cannot be placed is
  `suspended` with per-station reasons (`station_closed`,
  `no_equivalent_variant`, `unreachable`, `config_unavailable`, `no_capacity`)
  and can be `replanned` later (for example after a station reopens).
  Completed results are never touched by closure.
* **Corrections.** Only a referee may change a confirmed score; every change is
  journaled as a revision with old/new value and a mandatory reason. The best
  remaining result is restored automatically when a score is lowered.
* **Offline reports.** A report is accepted only if it cites an authorization
  grant that really existed for that visit, station, segment, variant, and
  configuration; overlaps the granted window; does not overlap the same
  participant's already-confirmed occupancy; and passes the card's rules. A
  rejected report records its reason and consumes nothing. Replays by
  `client_ref` are idempotent.

## HTTP API

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/challenges`, PATCH `/challenges/{id}` | define rules |
| POST | `/stations`, PATCH `/stations/{id}` | define stations, segments, capacity |
| POST | `/stations/{id}/close`, `/reopen` | closure with relocation |
| GET | `/stations/{id}/schedule` | per-segment occupancy |
| POST | `/participants` | needs, home zone |
| POST | `/cards` | issue a card (freezes rules) |
| GET | `/cards/{id}` | card, snapshot, counted results, score |
| POST | `/cards/{id}/admit` | reserve a seat and mint an authorization grant |
| POST | `/visits/{id}/start`, `/complete`, `/cancel` | run an attempt |
| POST | `/visits/{id}/replan` | retry a suspended visit |
| POST | `/results/{id}/correct` | referee-only correction |
| POST | `/offline/reports`, GET `/offline/reports` | submit/inspect offline results |
| GET | `/participants/{id}/next?at_min=N` | where to go and what remains |
| GET | `/audit/events?limit=N` | tail of the append-only journal |
| GET | `/participants/{id}/status`, `/score` | attempts, reasons, scores |
| POST | `/finance/subsidy-rules` | register the event's one fixed subsidy rule |
| GET | `/finance/subsidy-rules/current` | read the registered rule |
| POST | `/finance/settlements` | settle subsidies at a cutoff minute (idempotent by `request_id`) |
| GET | `/finance/settlements`, `/finance/settlements/{id}` | list / fetch immutable settlements |
| POST | `/finance/payments/{id}/receipt` | confirm a payment `paid` or `returned` |
| GET | `/finance/payments`, `/finance/payments/{id}` | list / fetch payment receipts |
| GET | `/finance/overview?cutoff_min=N` | live recomputed finance view (not a settlement) |

## Venue subsidy settlement and payment receipts

All money is integer cents (`"money_unit": "cent"`); payment is simulated
locally, no external transfer is made.

### Subsidy rule

One fixed rule is registered per event (`POST /finance/subsidy-rules`, a
second registration is rejected). It names:

* the participating **stations**, each mapped to its receiving **venue** with
  a positive per-visit `subsidy_cents`;
* non-overlapping, half-open integer-minute **periods**
  (`start_min <= t < end_min`), each with a `budget_cents` shared by every
  competing card in that period. A budget may be zero.

### How a card earns a subsidy

At settlement time, each card takes only the result its **current scoring
rule counts** (the single best counted result on the card, including any
referee revisions). Cards with no counted result, or whose counted station is
outside the rule, earn nothing. The counted result is attributed through its
visit's **actual start minute** (the recorded start, else the booked start)
to a period, and through its station to a venue. Periods whose end minute is
after the settlement cutoff are not yet due.

Within each due period, eligible cards are ordered by
`(actual_start_min, card_id)` and paid in turn from that period's budget. If
the remaining budget cannot cover a card's full per-visit subsidy, that card
is **skipped** (`skipped_reason: insufficient_period_budget`) and later cards
are still considered. Budgets never carry across periods.

### Settlements

`POST /finance/settlements` with `{request_id, cutoff_min}` includes every
period ending at or before the cutoff and re-adjudicates them against the
results accepted at that moment. The cutoff must be >= the previous
settlement's cutoff; the same cutoff can be reused to absorb late reports and
corrections. Per venue, the settlement reports cumulative accrued subsidy,
already-paid and pending-receipt amounts, and:

* `balance_cents > 0`: a new `pending_receipt` payment order is opened for
  exactly that amount;
* `balance_cents < 0`: nothing is paid and `deduction_cents` is shown; later
  new subsidies for that venue absorb the carried deduction first.

Both paid and pending-receipt payments occupy the venue's available money. A
settlement stores its full basis (card, result with its revisions, actual
visit window, station, attributed period, amount, budget-paid/skipped flag),
per-period budget blocks, per-venue accounting, and a per-card diff against
the previous settlement (`added`, `removed`, `venue_changed`,
`period_changed`, `result_revised`, `payment_toggled`, `rate_changed`).
Settlements are immutable and fetched by id, so an old order always explains
why it paid the way it did.

### Payment receipts

New payments start as `pending_receipt`. Finance confirms the whole order as
`paid` or `returned`. A returned payment releases its occupation, so the next
settlement can pay the money out again. Terminal states cannot be changed;
receipts are queryable separately.

### Idempotency, concurrency and durability

Settlements and receipts carry a client `request_id`. An identical retry
returns the first accepted response (with `"replayed": true`); reusing the
same `request_id` with different parameters, or for another payment, is
rejected (`409 request_id_reused`). All mutation runs under the service lock,
so concurrent settlements and receipts serialize and every stored order
reflects one complete accepted state. Every finance record is an event in the
append-only journal: after a restart all settlements, payments and receipts
are rebuilt and re-queryable, and a retried request never opens a second
payment. A marker whose business event was not yet durable answers
`409 request_in_flight` rather than double-writing.

### Finance demo

`python3 demo_finance.py` drives the HTTP API through the full story: a
subsidy already paid to North Hall's venue moves to West Studio's venue after
a better attempt (plus a late offline report) changes the counted results;
finance re-settles at the same cutoff, books a deduction at the old venue,
pays the new venue, queries the unchanged old order, handles a returned
payment, a zero-budget skip, idempotent retries, and a journal restart —
writing `demo_finance_output.json`.

## Sample run

`python3 demo.py` drives the API through the sample scenario: a non-counting
attempt, North Hall closing with two started participants who are moved to
West Studio on the same cards, a best-of-two finish, an offline report, a
referee-free variant check, and prints the resulting valid completed card
(`demo_output.json`).

Design notes: the event journal is the source of truth; live dictionaries are
a projection rebuilt on load. All mutation is serialized by a service lock, and
capacity is enforced through half-open reservation windows so relocation can
never double-book a seat.
