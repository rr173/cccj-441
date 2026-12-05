# Multi-site challenge event backend

A dependency-free Python backend (standard library only, Python 3.11) for a
multi-venue experience event. Participants receive a challenge card on site;
each challenge slot may be served by several equivalent project variants, some
stations can close at short notice, and results recorded offline must be
reconciled without silently consuming a slot.

## Run it

```bash
python3 -m unittest discover -s tests -v      # 105 tests
python3 demo.py                                # event-flow demo -> demo_output.json
python3 demo_finance.py                        # subsidy/finance demo -> demo_finance_output.json
python3 demo_equipment.py                      # equipment manifest demo -> demo_equipment_output.json
python3 demo_roster.py                         # reception roster sync demo -> demo_roster_output.json
python3 -m app.server --port 8080 --seed samples/scenario.json
```

`python3 -m app.server --journal run.jsonl` appends every state change to a JSONL
event journal; restarting with the same file rebuilds all live state (including
reservations and authorization grants). `--reset` enables `POST /admin/reset`.

The equipment allocation feature (设备调配单) is documented in the
[Equipment allocation manifest](#equipment-allocation-manifest-设备调配单)
chapter below; its rerunnable story is `python3 demo_equipment.py` and its
regression suite is `tests/test_equipment.py` (19 tests).

The reception-desk roster sync (接待名单同步) is documented in the
[Reception roster sync](#reception-roster-sync-接待名单同步) chapter below;
its rerunnable story is `python3 demo_roster.py` and its regression suite is
`tests/test_roster.py` (29 tests).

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
| POST | `/terminals` | register a reception terminal, issue its access token (201) |
| GET | `/terminals` · `/terminals/{id}` | list / fetch terminals (token never shown) |
| PATCH | `/terminals/{id}` | adjust the station scope or disable/enable a terminal |
| GET | `/terminal/roster/snapshot` | terminal-only: paginated first sync of the roster |
| GET | `/terminal/roster/changes` | terminal-only: catch-up batches after a saved position |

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

## Equipment allocation manifest (设备调配单)

The co-hosted experience event borrows portable accessibility devices
(wheelchairs, ramps, hearing loops, …) from the venue stations that already
exist in this backend (`north`, `east`, `south`, `west` in the sample seed;
any station registered through `POST /stations` is a valid lender/use station).
Devices can serve several small stations in sequence, but every physical
device must be closed back at **its own** lending station by its own deadline.
The equipment subsystem adds a planning manifest plus a minute-accurate
handoff ledger on top of the same event journal and service lock.

### Run the story

```bash
python3 demo_equipment.py     # ~1s, in-process HTTP server + temp journal
```

The demo drives the real HTTP API through two stories and asserts 29 facts,
writing `demo_equipment_output.json`:

1. **Two same-category devices that cannot be swapped.** `SA-WC-N1`
   (轮椅, lender `north`, deadline 150) and `SA-WC-S1` (轮椅, lender `south`,
   deadline 100) both match an east-station request `[40,70)`. The South
   device's earliest legal east→south return after the window ends departs at
   75 and arrives 115 — past its deadline (the 60→75 bus departs *inside* the
   half-open use interval and is unusable). The planner therefore assigns the
   North device to the east request and the South device to the west request
   whose return chain arrives back at South at 98. Every per-trip list carries
   the exact device ids; the whole manifest is then executed and both devices
   are closed on time.
2. **Late sign-off cascading into pickup and return.** A one-seat transfer
   chain is planned for `LB-WC1` (North, deadline 420):
   north→west 310→320, west→east 325→335, then east→west 385→395 and
   west→north 400→410 (back at 410, on time). The first leg is loaded at 310
   but its destination sign only arrives at 330 (10 minutes late). A replan at
   328 sees the 320 checkpoint reached without a sign, flags the device
   `checkpoint_overdue`, drops the missed 325 connection and reroutes via
   west→east 350→360; the planned whole-set pickup moves to 360 (late vs the
   340 start). A pickup at 340 is refused `pickup_not_ready`; after the
   recovery sign, pickup happens at 360 and the station hands the set back at
   390 (late vs the 380 end). The replan at 390 finds the original 385 return
   bus gone and arranges the earliest remaining chain
   east→west 400→410 + west→north 415→425 → verdict `late` (back 425,
   slack −5); the lender closes the device at 425 with `return_on_time:false`.
   An attempt to execute the revoked connection from the old manifest is
   rejected `plan_superseded`; handoff retries are exactly-once; a journal
   restart rebuilds four plans and 25 handoffs and replays return the original
   records.

`python3 -m unittest tests.test_equipment -v` runs the 19-case regression
suite (validation, optimizer ordering/capacity/transfers, every lifecycle
guard, idempotent concurrency, stale manifests, the late cascade, journal
restart and an HTTP end-to-end).

### Domain objects

| Object | Record / endpoint | Key fields |
| --- | --- | --- |
| Shuttle trip (班车) | `shuttles` | user `id`; `origin_id`, `destination_id` (existing station ids, distinct); `depart_min < arrive_min`; `capacity` (pieces, one seat per device per leg) |
| Device (设备) | `equipment` | user `id` (设备编号); `category` (品类, any non-empty string, e.g. `轮椅`); `lender_station_id` (出借站); `deadline_min` (返还截止分钟); live `status`, `location_station_id`, `phase`, current `leg`, checkpoint timestamps |
| Use request (用具申请) | `equip_requests` | user `id`; `station_id` (使用站点); half-open `[start_min, end_min)` (`start < end`); `requirements: [{category, count}]` (no duplicate category); status `open → picked_up → handed_back`, or `withdrawn` |
| Plan / manifest (调配单) | `equip_plans` | immutable versioned snapshot produced by the planner: `vehicle_manifests` (逐车实物清单), `requests` (每申请的实物或未排上原因), `devices` (每件设备 `on_time` / `late` / `no_route` / `returned` + route + slack), ordered `steps` checklist, `summary` |
| Handoff (交接) | `equip_handoffs` | one durable record per confirmed action (`load`, `sign`, `pickup`, `handback`, `close_return`, `withdraw`) with `at_min`, plan/trip/request/device refs, optional client `request_id` and fingerprint |
| Activity clock | `equip_clocks` | one integer minute, monotonic; every plan/handoff moves it forward; `at_min < clock` is `409 clock_backwards` |

Device lifecycle enforced by the service (not just the planner):

```
at_lender (registered / returned_arrived)
   │  load (at_min >= trip.depart_min, device at trip.origin,
   │        step present in the current manifest, leg seat free)
   ▼
in_transit (loaded on one leg; seat counted as locked)
   │  sign by the destination station (at_min >= leg.arrive_min — never early)
   ├─ outbound transfer        → at_station @ transfer station (next leg loadable)
   ├─ outbound final leg       → at_station phase outbound_arrived @ request station
   └─ return final leg         → at_lender phase returned_arrived @ lender
                                    │  close-return by the lender
                                    ▼
                               returned (exits active inventory)
at_station/outbound_arrived
   │  pickup: whole set at once at at_min >= request.start_min; every device
   │        must be signed in at the request station (otherwise 409 pickup_not_ready)
   ▼
on_loan (the whole batch stays at the use station for [start,end);
         cannot be loaded, re-requisitioned, or closed)
   │  hand-back registered by the use station at at_min >= request.end_min
   ▼
at_station phase use_handed_back (actual hand-back minute anchors return routing)
   │  load return legs … sign … → at_lender returned_arrived → close-return
```

Withdrawal is allowed only while the request is `open` (before whole-set
pickup); the next plan excludes it and any later pickup is refused.

### Planning policy (`app/equip_plan.py`, pure and deterministic)

`POST /equipment/plans` builds a snapshot of the clock, stations, trips,
devices, requests and handoffs and runs a small exact search over the small
event scale:

1. **Return-first.** Maximize the number of active devices whose arranged
   journey ends back at their own lender at `planned_back_min <= deadline_min`.
   Already-loaded legs are locked facts: their seats stay reserved and their
   destination sign remains a pending step; already-`returned` devices are
   excluded.
2. **Requests second.** Maximize the number of still-catchable open requests
   satisfied as complete category sets. A bundle may only use devices with a
   feasible **on-time round trip** (outbound chain to the use station arriving
   no later than the window end — an arrival after `start` is flagged
   `late_pickup` but still executable — and a return chain whose first leg
   departs at/after `end` and whose final arrival ≤ the device deadline).
3. **Priority tie-break.** At equal satisfied counts the lexicographically
   best inclusion vector over requests sorted by `(start_min, id)` wins, so
   earlier applications are kept.
4. **Late returns.** Remaining away devices get the earliest feasible return
   chain under leftover seat capacity (verdict `late`); devices with no chain
   or no seat are `no_route`.

Routing enumerates time-feasible bus chains (`prev.arrive <= next.depart`, so
transfers and same-minute connections work), and a shared per-trip seat ledger
enforces `locked loads + planned items ≤ capacity` across outbound and return
legs. The search is exhaustive with a node cap and reports
`summary.search_complete`; all ordering is by stable ids/minutes, so identical
inputs give identical manifests. Each call stores a new immutable plan version
(`version`, `supersedes`); **nothing already executed is rewritten** — departed
legs/seats and picked-up batches are anchors in every later plan.

The manifest answers the 物资员's three questions directly:

* `vehicle_manifests[].items` — exactly which physical device ids are on each
  trip (including committed/locked items), with role `outbound|return` and
  the request they serve;
* `requests[]` — `supported: true` with `allocations` grouped by category and
  `device_ids`, or `supported: false` with `reason`
  (`withdrawn`, `insufficient_devices`, `no_on_time_route`, `bus_capacity`,
  `committed_return_unroutable`, `not_selected_in_optimal_manifest`);
* `devices[]` — per device `return_status` (`on_time|late|no_route|returned`),
  `planned_back_min`, `deadline_slack`, the ordered `route`,
  `checkpoint_overdue` and explanatory `notes`.

Planning may use planned future minutes (`arrive_min`/`end_min`). When the
clock has reached a checkpoint (planned arrival of an unsigned leg, or use end
without hand-back), the device is marked `checkpoint_overdue` and is not treated
as fresh allocatable quantity; once the real confirmation is recorded, the next
plan uses the actual minute.

### HTTP API

All routes are JSON under `/equipment`; mutation errors use the same
`{"error": {"code", "message"}}` shape and status codes as the rest of the
backend (`409` state/conflict, `422` validation, `404` missing).

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/equipment/shuttles` | register a fixed bus leg `{id, origin_id, destination_id, depart_min, arrive_min, capacity}` (201) |
| GET | `/equipment/shuttles` · `/equipment/shuttles/{trip_id}` | list / fetch trips |
| POST | `/equipment/devices` | register a device `{id, category, lender_station_id, deadline_min, registered_at_min?}` (201) |
| GET | `/equipment/devices` · `/equipment/devices/{device_id}` | list / fetch devices (live projection) |
| POST | `/equipment/requests` | submit a whole-set request `{id, station_id, start_min, end_min, requirements:[{category,count}]}` (201) |
| GET | `/equipment/requests` · `/equipment/requests/{rid}` | list / fetch requests |
| POST | `/equipment/requests/{rid}/withdraw` | withdraw an un-picked-up request; body `{at_min, request_id?}` |
| POST | `/equipment/plans` | generate and store a new manifest version; body `{at_min?}` (the planning clock minute) (201) |
| GET | `/equipment/plans` · `/equipment/plans/{plan_id}` | list versions (with `latest_plan_id`) / fetch one immutable manifest |
| GET | `/equipment/clock` | current monotonic activity minute |
| GET | `/equipment/overview` | clock, counts, device status buckets, live devices and requests |
| POST | `/equipment/trips/{trip_id}/load` | 发车确认装车: `{plan_id, device_id, at_min, request_id?}` |
| POST | `/equipment/trips/{trip_id}/sign` | 目的站签收: `{plan_id, device_id, at_min, request_id?}` (`at_min >= arrive_min`) |
| POST | `/equipment/requests/{rid}/pickup` | 开始分钟整套领用: `{plan_id, at_min, request_id?}` |
| POST | `/equipment/requests/{rid}/handback` | 结束分钟或之后交回本站: `{plan_id, at_min, request_id?}` |
| POST | `/equipment/devices/{device_id}/close-return` | 出借站办结返还、退出活动库存: `{at_min, plan_id?, request_id?}`; response includes `return_on_time` |
| GET | `/equipment/handoffs` · `/equipment/handoffs/{handoff_id}` | handoff ledger (`?action=load|sign|pickup|handback|close_return|withdraw`) |

Every handoff endpoint accepts an optional client `request_id`. An exact retry
(same `request_id` and same body fingerprint) returns the first accepted
handoff with `"replayed": true` and HTTP 200; reusing the id with a different
body is `409 request_id_reused`; a marker whose business event never became
durable answers `409 request_in_flight`.

### Concurrency, durability and old manifests

* All equipment mutations run under the same reentrant service lock as the
  challenge/finance domains, so concurrent confirmations serialize into one
  order; the concurrency test fires ten identical `request_id` loads and proves
  exactly one handoff and one state transition.
* Every registration, plan, handoff, entity projection update, clock move and
  idempotency marker is an append-only JSONL event when `--journal` is given;
  restarting rebuilds all devices, requests, plans and handoffs. A retried
  handoff after restart still returns the stored record, and operations can
  continue from the rebuilt state (`tests/test_equipment.py::JournalRestartTests`).
* A handoff must reference the manifest it executes (`plan_id`). If a newer
  plan removed or changed that exact step/request set, the call is rejected
  `409 plan_superseded` before any state change — an old 调配单 cannot drive an
  operation that conflicts with the current state. Steps that survive
  unchanged in the newest manifest (notably already-loaded locked legs carried
  forward) remain executable.
* The demo and tests are the executable operation manual:
  `demo_equipment.py` shows the full curl-equivalent call sequence including
  the late-sign cascade and restart; the test suite pins every error code.

## Reception roster sync (接待名单同步)

Reception-desk terminals of the co-hosted event keep a local call-number
roster (叫号名单). While the network is down a terminal keeps what it has;
when the link comes back it catches up on every committed change — most
importantly closures, where the old station must drop the old call numbers
and the replacement station must receive the new reception tasks. The
rerunnable story is `python3 demo_roster.py` (writes
`demo_roster_output.json`); the regression suite is
`python3 -m unittest tests.test_roster -v` (29 tests).

### What a terminal may see

The roster is exactly the set of **admitted visits that still hold a valid
reservation** (尚未完成的已接纳访问). Each entry is identified by its visit
id and carries only:

`visit_id` · `station_id` · `card_id` · `variant` · `segment` ·
`planned_start_min` / `planned_end_min` · `config` (the assist configuration
used this time) · `started` (whether the start was registered).

Scores, staff notes, participant details and relocation destinations are
never delivered. A terminal only ever sees the stations the organizer
assigned to it; removals carry only `visit_id` + `station_id`.

### Organizer side (主办方): terminal administration

The organizer keeps using the existing business interfaces for the event
itself and manages terminals through three admin endpoints:

```bash
# Register a terminal and issue its credential (token shown exactly once).
POST /terminals {"id": "desk-north", "label": "North Hall reception",
                 "station_ids": ["north"], "token": "desk-north-secret"}
# → 201 {"terminal": {..., "scope_version": 1}, "token": "desk-north-secret"}
# Omit "token" to have the server generate one. station_ids must be one or
# more existing stations; tokens are unique across terminals.

GET /terminals            # list; GET /terminals/desk-north  # fetch
# Views never include the token.

PATCH /terminals/desk-north {"station_ids": ["east"]}   # 调岗: new scope
PATCH /terminals/desk-north {"status": "disabled"}      # 停用 (or "active")
```

Changing `station_ids` bumps the terminal's `scope_version`, which
**invalidates every outstanding page and position** of that terminal: they
answer `409 scope_changed` and the terminal must clear its local roster and
rebuild it under the new scope. A disabled terminal gets
`403 terminal_disabled` on every sync call until it is re-enabled.

### Terminal side (接待台): the sync protocol

The terminal-facing entry exposes only roster sync. Both endpoints require
the terminal credential as `Authorization: Bearer <token>`; a missing or
unknown token answers `401`, and no terminal credential works anywhere else.

**1. First sync — page through one committed snapshot:**

```bash
GET /terminal/roster/snapshot?limit=50        # first page (starts a snapshot)
GET /terminal/roster/snapshot?page=<next_page>  # following pages
```

The first call freezes the roster at the current committed high-water mark
(`anchor_seq`) and journals the snapshot, so **every page reflects the same
committed point in time** and an unfinished first sync keeps paging after a
service restart. Pages come back with `entries`, `has_more` and a
`next_page` token; the **last page adds `position`**, the cursor for
catch-up reads.

**2. Catch-up — read committed batches in business-action order:**

```bash
GET /terminal/roster/changes?after=<position>&limit=100
# → {"batches": [{"id", "seq", "action",
#                 "added": [...], "updated": [...],
#                 "removed": [{"visit_id", "station_id"}]}],
#    "next_position": "...", "has_more": false}
```

Each batch is one committed business action (`admit`, `start`, `complete`,
`cancel`, `close_card`, `close_station`, `replan`, `offline_reports`)
filtered to the terminal's stations. Batches are the atomic unit: **a batch
is delivered whole or not at all**, so one closure that moves several
visits always arrives as a single batch — the old station's removals and
the replacement station's additions each land together on their own desks.
A visit that appeared and left while the terminal was offline is delivered
as both changes, in commit order. Batches have stable ids and are never
rewritten, so a terminal re-reads unprocessed batches simply by re-sending
its last saved position; it persists `next_position` only after applying
the returned batches. Batches that touch none of the terminal's stations
are skipped while the position still advances past them.

**3. Failure handling:** `409 scope_changed` → clear the local roster and
restart from a fresh snapshot; `403 terminal_disabled` → stop until the
organizer re-enables; `403 position_terminal_mismatch` → the position
belongs to another terminal (positions are never transferable).

### Consistency and durability

* All roster-relevant mutations run under the same service lock, and the
  roster diff is computed **after** the whole business action commits, so
  sync only ever sees complete actions; a failed action (e.g. a refused
  admission) emits no batch. Paging and catch-up proceed while the center
  keeps admitting, relocating, cancelling and accepting offline reports.
* Terminals, batches and snapshots are all events in the append-only
  journal: after a restart, committed changes remain catchable, an
  unfinished first sync keeps paging from its original anchor, and batch
  numbering continues without reuse. A journal that predates this feature
  loads with its current admitted visits seeded directly into the first
  sync (no phantom catch-up batch).
* `POST /admin/reset` wipes terminals, batches and snapshots together with
  everything else.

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
