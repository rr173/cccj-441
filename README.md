# Multi-site challenge event backend

A dependency-free Python backend (standard library only, Python 3.11) for a
multi-venue experience event. Participants receive a challenge card on site;
each challenge slot may be served by several equivalent project variants, some
stations can close at short notice, and results recorded offline must be
reconciled without silently consuming a slot.

## Run it

```bash
python3 -m unittest discover -s tests -v      # 21 tests
python3 demo.py                                # end-to-end run, writes demo_output.json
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
