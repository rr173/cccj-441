"""Pure allocation planning for borrowed accessibility equipment.

The planner has no I/O and no thread state: the service builds a plain
snapshot and calls :func:`build_manifest`.  It implements the event spec's
lexicographic policy exactly for the small event scale this backend serves:

1. maximize the number of active (not yet closed) devices that can be back at
   their own lending station at or before the return deadline;
2. then maximize the number of open use-requests satisfied as complete sets,
   and a supported request may only use devices whose own round trip is
   on-time;
3. when satisfied counts tie, requests are ordered by ``(start_min, id)`` and
   the earlier ones are kept first (lexicographic inclusion);
4. every remaining device that cannot make its deadline still gets the earliest
   feasible late return chain using leftover bus seats; devices with no chain
   at all are reported as ``no_route``.

Bus trips are fixed directed legs with integer departure/arrival minutes and
a per-leg piece capacity (every device occupies one seat).  Transfers and
same-minute connections are allowed: ``arrive <= next_depart``.
"""
from __future__ import annotations

import copy
import itertools
from collections import Counter, defaultdict
from typing import Any, Optional

# Device lifecycle -----------------------------------------------------------
DEVICE_AT_LENDER = "at_lender"
DEVICE_IN_TRANSIT = "in_transit"
DEVICE_AT_STATION = "at_station"
DEVICE_ON_LOAN = "on_loan"
DEVICE_RETURNED = "returned"

# Request lifecycle ----------------------------------------------------------
REQ_OPEN = "open"
REQ_WITHDRAWN = "withdrawn"
REQ_PICKED_UP = "picked_up"
REQ_HANDED_BACK = "handed_back"

# Per-device return verdict --------------------------------------------------
RET_ON_TIME = "on_time"
RET_LATE = "late"
RET_NO_ROUTE = "no_route"
RET_RETURNED = "returned"

# Request outcome reasons ----------------------------------------------------
REASON_WITHDRAWN = "withdrawn"
REASON_INSUFFICIENT_DEVICES = "insufficient_devices"
REASON_NO_ON_TIME_ROUTE = "no_on_time_route"
REASON_BUS_CAPACITY = "bus_capacity"
REASON_COMMITTED_UNROUTABLE = "committed_return_unroutable"
REASON_NOT_SELECTED = "not_selected_in_optimal_manifest"

NODE_CAP = 300_000
CHAIN_OPTIONS_CAP = 60
COMBO_OPTIONS_CAP = 240
BUNDLE_OPTIONS_CAP = 600

_STEP_RANK = {"sign": 0, "pickup": 1, "handback": 1, "withdraw": 1,
              "load": 2, "close_return": 3}


# ---------------------------------------------------------------------------
# Route enumeration
# ---------------------------------------------------------------------------
def enumerate_chains(trips: list[dict], origin: str, earliest: int,
                     destination: str,
                     latest_arrival: Optional[int] = None,
                     max_options: int = CHAIN_OPTIONS_CAP) -> list[dict]:
    """All time-feasible bus chains from ``origin`` at/after ``earliest``.

    A chain is ``{"legs": [trip_id, ...], "depart": int, "arrival": int}``;
    an empty chain is the zero-leg stay when origin == destination.  Chains
    are sorted by earliest final arrival (then fewest legs, then ids) and
    capped.  Capacity is deliberately *not* considered here; the solver checks
    the shared seat ledger when placing an option.
    """
    earliest = int(earliest)
    by_origin: dict[str, list[dict]] = defaultdict(list)
    for trip in trips:
        by_origin[trip["origin_id"]].append(trip)
    for rows in by_origin.values():
        rows.sort(key=lambda t: (t["depart_min"], t["arrive_min"], t["id"]))

    found: list[dict] = []
    seen: set[tuple[str, ...]] = set()

    def record(leg_ids: list[str], first_depart: Optional[int],
               arrival: int) -> None:
        key = tuple(leg_ids)
        if key in seen:
            return
        seen.add(key)
        found.append({"legs": list(leg_ids),
                      "depart": first_depart if first_depart is not None else arrival,
                      "arrival": arrival})

    if origin == destination:
        record([], None, earliest)

    def dfs(station: str, cur_time: int, leg_ids: list[str],
            first_depart: Optional[int], depth: int) -> None:
        if depth > 14:
            return
        if latest_arrival is not None and cur_time > int(latest_arrival):
            return
        for trip in by_origin.get(station, []):
            dep = int(trip["depart_min"])
            arr = int(trip["arrive_min"])
            if dep < cur_time:
                continue
            if arr <= dep:
                continue
            if latest_arrival is not None and arr > int(latest_arrival) \
                    and trip["destination_id"] == destination:
                # Reaching the destination past the window is still a chain,
                # but callers asking for a catchable arrival filter below.
                pass
            new_ids = leg_ids + [trip["id"]]
            new_first = dep if first_depart is None else first_depart
            if trip["destination_id"] == destination:
                if latest_arrival is None or arr <= int(latest_arrival):
                    record(new_ids, new_first, arr)
                # Continuing past the destination cannot improve anything.
            else:
                dfs(trip["destination_id"], arr, new_ids, new_first, depth + 1)

    dfs(origin, earliest, [], None, 0)
    found.sort(key=lambda c: (c["arrival"], len(c["legs"]),
                              tuple(c["legs"])))
    return found[:max_options]


def chain_leg_refs(chain: dict, trip_by_id: dict) -> list[dict]:
    refs = []
    for tid in chain["legs"]:
        trip = trip_by_id[tid]
        refs.append({
            "trip_id": tid,
            "origin_id": trip["origin_id"],
            "destination_id": trip["destination_id"],
            "depart_min": int(trip["depart_min"]),
            "arrive_min": int(trip["arrive_min"]),
        })
    return refs


def _usage_of(chains: list[dict]) -> dict[str, int]:
    usage: dict[str, int] = defaultdict(int)
    for chain in chains:
        for tid in chain["legs"]:
            usage[tid] += 1
    return dict(usage)


def _combine_movements(out_chains: list[dict], ret_chains: list[dict],
                       outbound_request: Optional[str]) -> list[dict]:
    """Cartesian combine of one outbound and one return chain per device."""
    options = []
    for out_chain in out_chains:
        for ret_chain in ret_chains:
            movements = [
                {"phase": "outbound", "request_id": outbound_request,
                 "chain": out_chain},
                {"phase": "return", "request_id": outbound_request,
                 "chain": ret_chain},
            ]
            options.append({
                "movements": movements,
                "usage": _usage_of([out_chain, ret_chain]),
                "back_min": int(ret_chain["arrival"]),
                "out_arrival": int(out_chain["arrival"]),
            })
    options.sort(key=lambda o: (o["back_min"], o["out_arrival"],
                                sum(len(m["chain"]["legs"]) for m in o["movements"])))
    return options[:COMBO_OPTIONS_CAP]


# ---------------------------------------------------------------------------
# Done-step keys from the durable handoff history
# ---------------------------------------------------------------------------
def done_step_keys(handoffs: list[dict]) -> set[str]:
    keys: set[str] = set()
    for ho in handoffs or []:
        action = ho.get("action")
        for did in ho.get("device_ids", []) or []:
            if action in ("load", "sign") and ho.get("trip_id"):
                keys.add("%s:%s:%s" % (action, ho["trip_id"], did))
            elif action == "close_return":
                keys.add("close:%s" % did)
        if action in ("pickup", "handback", "withdraw") and ho.get("request_ref"):
            keys.add("%s:%s" % (action, ho["request_ref"]))
    return keys


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def build_manifest(snap: dict) -> dict:
    now = int(snap.get("now", 0))
    trips = sorted(snap.get("trips", []),
                   key=lambda t: (int(t["depart_min"]), int(t["arrive_min"]),
                                 t["id"]))
    trip_by_id = {t["id"]: t for t in trips}
    stations = {s["id"]: s for s in snap.get("stations", [])}
    station_name = {sid: s.get("name", sid) for sid, s in stations.items()}
    devices = sorted(snap.get("devices", []), key=lambda d: d["id"])
    requests = sorted(snap.get("requests", []),
                      key=lambda r: (int(r["start_min"]), r["id"]))
    req_by_id = {r["id"]: r for r in requests}
    done_keys = done_step_keys(snap.get("handoffs", []))

    locked_usage = {t["id"]: 0 for t in trips}
    locked_legs: list[tuple[dict, dict]] = []
    for dev in devices:
        leg = dev.get("leg")
        if dev["status"] == DEVICE_IN_TRANSIT and leg and leg.get("trip_id") in locked_usage:
            locked_usage[leg["trip_id"]] += 1
            locked_legs.append((dev, leg))

    free_devices = [d for d in devices
                    if d["status"] == DEVICE_AT_LENDER
                    and d.get("phase") != "returned_arrived"]
    lender_facts = [d for d in devices
                    if d["status"] == DEVICE_AT_LENDER
                    and d.get("phase") == "returned_arrived"]
    job_devices = [d for d in devices
                   if d["status"] not in (DEVICE_RETURNED, DEVICE_AT_LENDER)]

    # -------------------------------------------------- committed-device jobs
    job_nodes: list[dict] = []
    job_options_by_device: dict[str, list[dict]] = {}
    for dev in job_devices:
        options = _committed_options(dev, now, trips, trip_by_id, req_by_id)
        job_options_by_device[dev["id"]] = options
        node_options = options + [None]  # None = no route can be arranged
        job_nodes.append({"id": "job:" + dev["id"], "device_id": dev["id"],
                          "options": node_options})

    # ------------------------------------------------------ open-request nodes
    req_nodes: list[dict] = []
    bundle_by_request: dict[str, list[dict]] = {}
    for req in requests:
        if req["status"] != REQ_OPEN:
            continue
        committed = [d for d in devices
                     if d.get("request_id") == req["id"]
                     and d["status"] in (DEVICE_IN_TRANSIT, DEVICE_AT_STATION,
                                         DEVICE_ON_LOAN)]
        bundles = _request_bundles(req, committed, free_devices, now, trips,
                                   trip_by_id)
        bundle_by_request[req["id"]] = bundles
        has_committed = bool(committed)
        if has_committed:
            node_options = bundles if bundles else [None]
        else:
            node_options = [None] + bundles
        req_nodes.append({
            "id": "req:" + req["id"],
            "request_id": req["id"],
            "priority": (int(req["start_min"]), req["id"]),
            "committed_devices": [d["id"] for d in committed],
            "options": node_options,
        })

    nodes = req_nodes + job_nodes
    best = _solve(nodes, trip_by_id, locked_usage, devices, requests,
                  req_nodes, job_nodes)

    choices = best["choices"] if best["choices"] is not None else {}
    complete = best["complete"]

    # ------------------------------------------------------------- assemble
    items_by_trip: dict[str, list[dict]] = {t["id"]: [] for t in trips}
    step_specs: list[dict] = []

    def add_trip_item(trip_id: str, item: dict) -> None:
        items_by_trip.setdefault(trip_id, []).append(item)

    def add_step(action: str, at_min: int, key: str, **ref: Any) -> None:
        spec = {"action": action, "at_min": int(at_min), "key": key}
        spec.update(ref)
        step_specs.append(spec)

    # Locked (already loaded) legs are facts, never re-decidable.
    for dev, leg in locked_legs:
        tid = leg["trip_id"]
        add_trip_item(tid, {
            "device_id": dev["id"], "category": dev["category"],
            "role": leg.get("direction", "return"),
            "request_id": dev.get("request_id"),
            "committed": True, "step_state": "loaded",
            "scheduled_depart_min": int(leg["depart_min"]),
            "scheduled_arrive_min": int(leg["arrive_min"]),
        })
        add_step("load", leg["depart_min"],
                 "load:%s:%s" % (tid, dev["id"]),
                 trip_id=tid, device_id=dev["id"])
        add_step("sign", leg["arrive_min"],
                 "sign:%s:%s" % (tid, dev["id"]),
                 trip_id=tid, device_id=dev["id"])

    # Chosen committed-job routes.
    device_route_parts: dict[str, list[dict]] = defaultdict(list)
    for node in job_nodes:
        choice = choices.get(node["id"])
        if not isinstance(choice, dict):
            continue
        dev_id = node["device_id"]
        for movement in choice["movements"]:
            phase = movement["phase"]
            rid = movement.get("request_id")
            for ref in chain_leg_refs(movement["chain"], trip_by_id):
                tid = ref["trip_id"]
                add_trip_item(tid, {
                    "device_id": dev_id, "category": _device_category(devices, dev_id),
                    "role": phase, "request_id": rid,
                    "committed": False, "step_state": "planned",
                    "scheduled_depart_min": ref["depart_min"],
                    "scheduled_arrive_min": ref["arrive_min"],
                })
                device_route_parts[dev_id].append(
                    dict(ref, phase=phase, request_id=rid, committed=False))
                add_step("load", ref["depart_min"],
                         "load:%s:%s" % (tid, dev_id),
                         trip_id=tid, device_id=dev_id)
                add_step("sign", ref["arrive_min"],
                         "sign:%s:%s" % (tid, dev_id),
                         trip_id=tid, device_id=dev_id)

    # Chosen request bundles (new free devices).
    bundle_by_req_choice: dict[str, Optional[dict]] = {}
    for node in req_nodes:
        choice = choices.get(node["id"])
        if isinstance(choice, dict):
            bundle_by_req_choice[node["request_id"]] = choice
            rid = node["request_id"]
            for sel in choice["selections"]:
                did = sel["device_id"]
                for phase, chain in (("outbound", sel["outbound_chain"]),
                                    ("return", sel["return_chain"])):
                    for ref in chain_leg_refs(chain, trip_by_id):
                        tid = ref["trip_id"]
                        add_trip_item(tid, {
                            "device_id": did, "category": sel["category"],
                            "role": phase, "request_id": rid,
                            "committed": False, "step_state": "planned",
                            "scheduled_depart_min": ref["depart_min"],
                            "scheduled_arrive_min": ref["arrive_min"],
                        })
                        device_route_parts[did].append(
                            dict(ref, phase=phase, request_id=rid, committed=False))
                        add_step("load", ref["depart_min"],
                                 "load:%s:%s" % (tid, did),
                                 trip_id=tid, device_id=did)
                        add_step("sign", ref["arrive_min"],
                                 "sign:%s:%s" % (tid, did),
                                 trip_id=tid, device_id=did)
        else:
            bundle_by_req_choice[node["request_id"]] = None

    # ------------------------------------------------------- request view rows
    request_rows = []
    supported_count = 0
    for req in requests:
        row = _request_row(req, devices, station_name, now, done_keys,
                           bundle_by_req_choice.get(req["id"], _MISSING),
                           req_nodes, choices, job_nodes,
                           bundle_by_request.get(req["id"], []),
                           locked_usage, trip_by_id)
        request_rows.append(row)
        if row["supported"]:
            supported_count += 1

    # -------------------------------------------------------- device view rows
    device_rows = []
    on_time_count = late_count = no_route_count = returned_count = 0
    for dev in devices:
        row = _device_row(dev, now, done_keys, locked_legs,
                          device_route_parts, choices, job_nodes,
                          bundle_by_req_choice)
        device_rows.append(row)
        if row["return_status"] == RET_ON_TIME:
            on_time_count += 1
        elif row["return_status"] == RET_LATE:
            late_count += 1
        elif row["return_status"] == RET_NO_ROUTE:
            no_route_count += 1
        elif row["return_status"] == RET_RETURNED:
            returned_count += 1
        if row["return_status"] in (RET_ON_TIME, RET_LATE, RET_NO_ROUTE):
            back = row.get("planned_back_min")
            if back is not None:
                add_step("close_return", back, "close:%s" % dev["id"],
                         device_id=dev["id"])

    # Request-level pickup/handback steps (after timing is known).
    for row in request_rows:
        rid = row["request_id"]
        if row["status"] == REQ_WITHDRAWN:
            continue
        if row["supported"] or row["status"] in (REQ_PICKED_UP, REQ_HANDED_BACK):
            pickup_min = row.get("planned_pickup_min") or row["start_min"]
            add_step("pickup", pickup_min, "pickup:" + rid, request_id=rid)
            add_step("handback", row["end_min"], "handback:" + rid,
                     request_id=rid)

    # ------------------------------------------------------------- step list
    steps = _finalize_steps(step_specs, done_keys, now)

    # ----------------------------------------------------- vehicle manifests
    vehicle_manifests = []
    for trip in trips:
        items = items_by_trip.get(trip["id"], [])
        items.sort(key=lambda it: (it["device_id"], it["role"],
                                   0 if it["committed"] else 1))
        locked_n = sum(1 for it in items if it["committed"])
        planned_n = len(items) - locked_n
        vehicle_manifests.append({
            "trip_id": trip["id"],
            "origin_id": trip["origin_id"],
            "origin_name": station_name.get(trip["origin_id"], trip["origin_id"]),
            "destination_id": trip["destination_id"],
            "destination_name": station_name.get(trip["destination_id"],
                                                  trip["destination_id"]),
            "depart_min": int(trip["depart_min"]),
            "arrive_min": int(trip["arrive_min"]),
            "capacity": int(trip["capacity"]),
            "locked_seats": locked_n,
            "planned_seats": planned_n,
            "used_seats": len(items),
            "items": items,
        })

    active_devices = sum(1 for d in devices
                         if d["status"] != DEVICE_RETURNED)
    summary = {
        "clock_min": now,
        "search_complete": complete,
        "devices_total": len(devices),
        "active_devices": active_devices,
        "returned_devices": returned_count,
        "on_time_returns": on_time_count,
        "late_returns": late_count,
        "no_route_devices": no_route_count,
        "requests_total": len(requests),
        "open_requests": sum(1 for r in requests if r["status"] == REQ_OPEN),
        "supported_requests": supported_count,
        "withdrawn_requests": sum(1 for r in requests
                                  if r["status"] == REQ_WITHDRAWN),
        "trips_total": len(trips),
        "seat_assignments": sum(v["used_seats"] for v in vehicle_manifests),
    }
    return {
        "planner": "lexicographic-capacitated-v1",
        "summary": summary,
        "objective_policy": [
            "maximize devices back at lender by deadline",
            "maximize complete requests served with on-time-returnable devices",
            "tie-break requests by (start_min, id) keeping earlier ones",
            "route remaining devices on earliest feasible late chains",
        ],
        "vehicle_manifests": vehicle_manifests,
        "requests": request_rows,
        "devices": device_rows,
        "steps": steps,
    }


_MISSING = object()


# ---------------------------------------------------------------------------
# Option builders
# ---------------------------------------------------------------------------
def _device_category(devices: list[dict], device_id: str) -> str:
    for d in devices:
        if d["id"] == device_id:
            return d["category"]
    return ""


def _committed_options(dev: dict, now: int, trips: list[dict],
                       trip_by_id: dict, req_by_id: dict) -> list[dict]:
    status = dev["status"]
    phase = dev.get("phase")
    lender = dev["lender_station_id"]
    rid = dev.get("request_id")
    bound_req = req_by_id.get(rid) if rid else None

    if status == DEVICE_IN_TRANSIT:
        leg = dev.get("leg") or {}
        anchor_station = leg.get("to_station_id") or dev["location_station_id"]
        anchor_time = max(int(leg.get("arrive_min", now)), now)
        direction = leg.get("direction", "return")
        if direction == "outbound" and bound_req is not None:
            out_chains = enumerate_chains(
                trips, anchor_station, anchor_time, bound_req["station_id"],
                latest_arrival=int(bound_req["end_min"]))
            ret_chains = enumerate_chains(
                trips, bound_req["station_id"], int(bound_req["end_min"]), lender)
            return _combine_movements(out_chains, ret_chains, bound_req["id"])
        chains = enumerate_chains(trips, anchor_station, anchor_time, lender)
        return [{"movements": [{"phase": "return", "request_id": rid,
                                "chain": c}],
                 "usage": _usage_of([c]), "back_min": c["arrival"],
                 "out_arrival": None} for c in chains]

    if status == DEVICE_AT_STATION:
        loc = dev["location_station_id"]
        anchor_time = max(int(dev.get("arrived_at_min") or now), now)
        if phase == "use_handed_back":
            earliest = max(int(dev.get("handed_back_at_min") or anchor_time), now)
            chains = enumerate_chains(trips, loc, earliest, lender)
            return [{"movements": [{"phase": "return", "request_id": rid,
                                    "chain": c}],
                     "usage": _usage_of([c]), "back_min": c["arrival"],
                     "out_arrival": None} for c in chains]
        if phase == "outbound_transfer" and bound_req is not None:
            out_chains = enumerate_chains(
                trips, loc, anchor_time, bound_req["station_id"],
                latest_arrival=int(bound_req["end_min"]))
            ret_chains = enumerate_chains(
                trips, bound_req["station_id"], int(bound_req["end_min"]), lender)
            return _combine_movements(out_chains, ret_chains, bound_req["id"])
        if phase == "outbound_arrived" and bound_req is not None:
            ret_chains = enumerate_chains(
                trips, bound_req["station_id"], int(bound_req["end_min"]), lender)
            return [{"movements": [{"phase": "return", "request_id": bound_req["id"],
                                    "chain": c}],
                     "usage": _usage_of([c]), "back_min": c["arrival"],
                     "out_arrival": int(dev.get("arrived_at_min") or now)}
                    for c in ret_chains]
        if phase == "return_transfer":
            chains = enumerate_chains(trips, loc, anchor_time, lender)
            return [{"movements": [{"phase": "return", "request_id": rid,
                                    "chain": c}],
                     "usage": _usage_of([c]), "back_min": c["arrival"],
                     "out_arrival": None} for c in chains]
        chains = enumerate_chains(trips, loc, anchor_time, lender)
        return [{"movements": [{"phase": "return", "request_id": rid,
                                "chain": c}],
                 "usage": _usage_of([c]), "back_min": c["arrival"],
                 "out_arrival": None} for c in chains]

    if status == DEVICE_ON_LOAN and bound_req is not None:
        chains = enumerate_chains(
            trips, bound_req["station_id"], int(bound_req["end_min"]), lender)
        return [{"movements": [{"phase": "return", "request_id": bound_req["id"],
                                "chain": c}],
                 "usage": _usage_of([c]), "back_min": c["arrival"],
                 "out_arrival": None} for c in chains]

    chains = enumerate_chains(trips, dev["location_station_id"], now, lender)
    return [{"movements": [{"phase": "return", "request_id": rid, "chain": c}],
             "usage": _usage_of([c]), "back_min": c["arrival"],
             "out_arrival": None} for c in chains]


def _request_bundles(req: dict, committed: list[dict], free_devices: list[dict],
                     now: int, trips: list[dict],
                     trip_by_id: dict) -> list[dict]:
    committed_counts = Counter(d["category"] for d in committed)
    selections_by_category: list[list[tuple[dict, ...]]] = []
    for item in req["requirements"]:
        cat = item["category"]
        need = int(item["count"]) - committed_counts.get(cat, 0)
        if need <= 0:
            continue
        candidates = [d for d in free_devices if d["category"] == cat]
        combos = list(itertools.combinations(sorted(candidates, key=lambda d: d["id"]),
                                             need))
        if not combos:
            return []
        selections_by_category.append(combos)

    bundles: list[dict] = []
    for selection_group in itertools.product(*selections_by_category):
        selected = [d for combo in selection_group for d in combo]
        per_device: list[list[dict]] = []
        for dev in selected:
            earliest_out = max(int(dev.get("registered_at_min") or 0), now)
            out_chains = enumerate_chains(
                trips, dev["lender_station_id"], earliest_out,
                req["station_id"], latest_arrival=int(req["end_min"]))
            ret_chains = enumerate_chains(
                trips, req["station_id"], int(req["end_min"]),
                dev["lender_station_id"])
            combos = []
            for out_chain in out_chains:
                for ret_chain in ret_chains:
                    back = int(ret_chain["arrival"])
                    # A supported request may only use devices that can still
                    # return to their own lender by their deadline.
                    if back > int(dev["deadline_min"]):
                        continue
                    combos.append({
                        "outbound_chain": out_chain,
                        "return_chain": ret_chain,
                        "back_min": back,
                        "out_arrival": int(out_chain["arrival"]),
                    })
            combos.sort(key=lambda c: (c["back_min"], c["out_arrival"],
                                       tuple(c["return_chain"]["legs"]),
                                       tuple(c["outbound_chain"]["legs"])))
            if not combos:
                break
            per_device.append(combos[:24])
        else:
            for route_combo in itertools.product(*per_device):
                usage: dict[str, int] = defaultdict(int)
                sels = []
                for dev, route in zip(selected, route_combo):
                    for tid in route["outbound_chain"]["legs"] + \
                            route["return_chain"]["legs"]:
                        usage[tid] += 1
                    sels.append({
                        "device_id": dev["id"],
                        "category": dev["category"],
                        "lender_station_id": dev["lender_station_id"],
                        "deadline_min": int(dev["deadline_min"]),
                        "outbound_chain": route["outbound_chain"],
                        "return_chain": route["return_chain"],
                        "back_min": route["back_min"],
                        "out_arrival": route["out_arrival"],
                    })
                bundles.append({
                    "kind": "bundle",
                    "request_id": req["id"],
                    "selections": sels,
                    "device_ids": [s["device_id"] for s in sels],
                    "usage": dict(usage),
                })
                if len(bundles) >= BUNDLE_OPTIONS_CAP:
                    return bundles
    return bundles


# ---------------------------------------------------------------------------
# Exact-ish lexicographic search
# ---------------------------------------------------------------------------
def _solve(nodes: list[dict], trip_by_id: dict, locked_usage: dict[str, int],
           devices: list[dict], requests: list[dict],
           req_nodes: list[dict], job_nodes: list[dict]) -> dict:
    ledger = dict(locked_usage)
    choices: dict[str, Any] = {}
    best: dict[str, Any] = {"score": None, "choices": None, "sig": None,
                            "complete": True}
    visited = [0]
    cap_hit = [False]
    req_node_by_id = {n["request_id"]: n for n in req_nodes}

    def signature() -> str:
        parts = []
        for node in nodes:
            opt = choices.get(node["id"])
            if opt is None:
                parts.append(node["id"] + "=skip")
            elif "selections" in opt:
                parts.append(node["id"] + "=" + ",".join(opt["device_ids"]))
            else:
                legs = []
                for m in opt["movements"]:
                    legs.extend(m["chain"]["legs"])
                parts.append(node["id"] + "=" + ",".join(legs))
        return "|".join(parts)

    def evaluate() -> tuple:
        device_out: dict[str, dict] = {}
        job_device_ids = {n["device_id"] for n in job_nodes}
        on_time = late_routed = back_sum = 0
        for dev in devices:
            did = dev["id"]
            if dev["status"] == DEVICE_RETURNED:
                continue
            if dev["status"] == DEVICE_AT_LENDER and \
                    dev.get("phase") == "returned_arrived":
                back = int(dev.get("arrived_at_min") or 0)
                ok = back <= int(dev["deadline_min"])
                on_time += int(ok)
                back_sum += back
                device_out[did] = {"back_min": back, "on_time": ok}
                continue
            if did in job_device_ids:
                # Committed/away device: its outcome is exactly the chosen
                # job option; None means no route can be arranged.
                job_choice = choices.get("job:" + did)
                if isinstance(job_choice, dict):
                    back = int(job_choice["back_min"])
                    ok = back <= int(dev["deadline_min"])
                    on_time += int(ok)
                    if not ok:
                        late_routed += 1
                    back_sum += back
                    device_out[did] = {"back_min": back, "on_time": ok}
                else:
                    device_out[did] = {"back_min": None, "on_time": False}
                continue
            # Free device sitting at its lender: either picked by a bundle or
            # idles at the lender (trivially at home).
            bundle_sel = None
            for node in req_nodes:
                opt = choices.get(node["id"])
                if isinstance(opt, dict):
                    for sel in opt["selections"]:
                        if sel["device_id"] == did:
                            bundle_sel = sel
                            break
                if bundle_sel:
                    break
            if bundle_sel is not None:
                back = int(bundle_sel["back_min"])
                on_time += 1  # bundle options are restricted to on-time trips
                back_sum += back
                device_out[did] = {"back_min": back, "on_time": True}
            else:
                back = int(dev.get("registered_at_min") or 0)
                ok = back <= int(dev["deadline_min"])
                on_time += int(ok)
                back_sum += back
                device_out[did] = {"back_min": back, "on_time": ok}

        bits = []
        supported = 0
        for req in requests:
            if req["status"] != REQ_OPEN:
                continue
            node = req_node_by_id[req["id"]]
            opt = choices.get(node["id"])
            bundle_ok = isinstance(opt, dict)
            jobs_ok = all(isinstance(choices.get("job:" + did), dict)
                          for did in node["committed_devices"])
            ok = bundle_ok and jobs_ok
            bits.append(1 if ok else 0)
            supported += int(ok)
        lex = tuple(bits)
        return (on_time, supported, lex, late_routed, -back_sum), device_out

    def dfs(i: int, used_free: set[str]) -> None:
        if cap_hit[0]:
            return
        visited[0] += 1
        if visited[0] > NODE_CAP:
            cap_hit[0] = True
            best["complete"] = False
            return
        if i == len(nodes):
            score, _device_out = evaluate()
            sig = signature()
            if best["score"] is None or score > best["score"] or \
                    (score == best["score"] and sig < best["sig"]):
                best["score"] = score
                best["choices"] = copy.deepcopy(choices)
                best["sig"] = sig
            return
        node = nodes[i]
        for opt in node["options"]:
            if opt is None:
                choices[node["id"]] = None
                dfs(i + 1, used_free)
                choices.pop(node["id"], None)
                if cap_hit[0]:
                    return
                continue
            usage = opt.get("usage", {})
            fits = True
            for tid, n in usage.items():
                cap = trip_by_id.get(tid, {}).get("capacity")
                if cap is None or ledger.get(tid, 0) + int(n) > int(cap):
                    fits = False
                    break
            if not fits:
                continue
            new_devs = opt.get("device_ids", [])
            if any(did in used_free for did in new_devs):
                continue
            for tid, n in usage.items():
                ledger[tid] = ledger.get(tid, 0) + int(n)
            for did in new_devs:
                used_free.add(did)
            choices[node["id"]] = opt
            dfs(i + 1, used_free)
            choices.pop(node["id"], None)
            for tid, n in usage.items():
                ledger[tid] -= int(n)
                if ledger[tid] == 0:
                    del ledger[tid]
            for did in new_devs:
                used_free.discard(did)
            if cap_hit[0]:
                return

    dfs(0, set())
    if best["choices"] is None:
        # Defensive: every node had only impossible options; record all-skip.
        best["choices"] = {node["id"]: None for node in nodes}
    best["complete"] = not cap_hit[0]
    return best


# ---------------------------------------------------------------------------
# Row assembly helpers
# ---------------------------------------------------------------------------
def _request_row(req: dict, devices: list[dict], station_name: dict, now: int,
                 done_keys: set[str], bundle_choice: Any, req_nodes: list[dict],
                 choices: dict, job_nodes: list[dict],
                 bundle_options: list[dict], locked_usage: dict[str, int],
                 trip_by_id: dict) -> dict:
    rid = req["id"]
    row = {
        "request_id": rid,
        "station_id": req["station_id"],
        "station_name": station_name.get(req["station_id"], req["station_id"]),
        "start_min": int(req["start_min"]),
        "end_min": int(req["end_min"]),
        "requirements": copy.deepcopy(req["requirements"]),
        "status": req["status"],
        "created_at_min": req.get("created_at_min"),
        "picked_up_at_min": req.get("picked_up_at_min"),
        "handed_back_at_min": req.get("handed_back_at_min"),
        "supported": False,
        "reason": None,
        "allocations": [],
        "device_ids": [],
        "planned_pickup_min": int(req["start_min"]),
        "late_pickup": False,
        "readiness": "not_open",
    }
    node = next((n for n in req_nodes if n["request_id"] == rid), None)

    if req["status"] == REQ_WITHDRAWN:
        row["reason"] = REASON_WITHDRAWN
        row["readiness"] = "withdrawn"
        return row

    if req["status"] in (REQ_PICKED_UP, REQ_HANDED_BACK):
        bound = sorted((d for d in devices if d.get("request_id") == rid),
                        key=lambda d: d["id"])
        row["device_ids"] = [d["id"] for d in bound]
        row["allocations"] = _group_allocations(bound)
        row["supported"] = True
        row["planned_pickup_min"] = int(req.get("picked_up_at_min")
                                        or req["start_min"])
        row["late_pickup"] = row["planned_pickup_min"] > int(req["start_min"])
        row["readiness"] = ("handed_back" if req["status"] == REQ_HANDED_BACK
                            else "in_use")
        return row

    # Open request.
    committed_ids = node["committed_devices"] if node else []
    committed_devs = [d for d in devices if d["id"] in committed_ids]
    jobs_ok = all(isinstance(choices.get("job:" + did), dict)
                  for did in committed_ids)
    bundle = bundle_choice if isinstance(bundle_choice, dict) else None

    if bundle is not None and jobs_ok:
        new_dev_ids = set(bundle["device_ids"])
        all_devs = committed_devs + [d for d in devices if d["id"] in new_dev_ids]
        row["device_ids"] = sorted(d["id"] for d in all_devs)
        row["allocations"] = _group_allocations(all_devs)
        row["supported"] = True

        out_ready = []
        for dev in committed_devs:
            job_choice = choices.get("job:" + dev["id"])
            if isinstance(job_choice, dict):
                out_mov = next((m for m in job_choice["movements"]
                               if m["phase"] == "outbound"), None)
                if out_mov is not None:
                    out_ready.append(int(out_mov["chain"]["arrival"]))
                elif dev.get("arrived_at_min"):
                    out_ready.append(int(dev["arrived_at_min"]))
            elif dev.get("arrived_at_min"):
                out_ready.append(int(dev["arrived_at_min"]))
            elif dev.get("leg"):
                out_ready.append(int(dev["leg"]["arrive_min"]))
        for sel in bundle["selections"]:
            out_ready.append(int(sel["out_arrival"]))
        ready_min = max(out_ready) if out_ready else int(req["start_min"])
        pickup_min = max(int(req["start_min"]), ready_min)
        row["planned_pickup_min"] = pickup_min
        row["late_pickup"] = pickup_min > int(req["start_min"])

        locs = [(d["status"], d.get("location_station_id")) for d in all_devs]
        if all(st == DEVICE_AT_STATION and loc == req["station_id"]
               for st, loc in locs):
            row["readiness"] = "ready_to_pickup"
        elif any(st == DEVICE_IN_TRANSIT for st, _ in locs):
            row["readiness"] = "inbound"
        elif any(st == DEVICE_AT_STATION for st, _ in locs):
            row["readiness"] = "at_transfer"
        else:
            row["readiness"] = "planned"
        return row

    # Not supported in this manifest: explain why.
    row["reason"] = _diagnose(req, committed_devs, bundle_options, devices,
                              jobs_ok, locked_usage, trip_by_id)
    live_ready = [d for d in committed_devs
                  if d["status"] == DEVICE_AT_STATION
                  and d.get("location_station_id") == req["station_id"]]
    if committed_devs and len(live_ready) == len(committed_devs):
        row["readiness"] = "ready_to_pickup_but_unarranged"
    elif committed_devs:
        row["readiness"] = "committed_in_motion"
    else:
        row["readiness"] = "unplanned"
    return row


def _group_allocations(devs: list[dict]) -> list[dict]:
    counts: dict[str, list[str]] = defaultdict(list)
    for dev in sorted(devs, key=lambda d: d["id"]):
        counts[dev["category"]].append(dev["id"])
    return [{"category": cat, "count": len(ids), "device_ids": ids}
            for cat, ids in sorted(counts.items())]


def _diagnose(req: dict, committed_devs: list[dict], bundle_options: list[dict],
              devices: list[dict], jobs_ok: bool,
              locked_usage: dict[str, int], trip_by_id: dict) -> str:
    if committed_devs and not jobs_ok:
        return REASON_COMMITTED_UNROUTABLE
    population = [d for d in devices if d["status"] != DEVICE_RETURNED]
    committed_cats = Counter(d["category"] for d in committed_devs)
    for item in req["requirements"]:
        cat = item["category"]
        needed = int(item["count"]) - committed_cats.get(cat, 0)
        available = sum(1 for d in population if d["category"] == cat)
        if needed > 0 and available < int(item["count"]):
            return REASON_INSUFFICIENT_DEVICES
    if not bundle_options:
        return REASON_NO_ON_TIME_ROUTE
    # Does any concrete bundle fit the seats already locked by loaded legs?
    for bundle in bundle_options:
        fits = True
        for tid, n in bundle.get("usage", {}).items():
            cap = trip_by_id.get(tid, {}).get("capacity")
            if cap is None or locked_usage.get(tid, 0) + int(n) > int(cap):
                fits = False
                break
        if fits:
            return REASON_NOT_SELECTED
    return REASON_BUS_CAPACITY


def _device_row(dev: dict, now: int, done_keys: set[str],
                locked_legs: list[tuple[dict, dict]],
                route_parts: dict[str, list[dict]], choices: dict,
                job_nodes: list[dict],
                bundle_by_req_choice: dict[str, Optional[dict]]) -> dict:
    did = dev["id"]
    row = {
        "device_id": did,
        "category": dev["category"],
        "lender_station_id": dev["lender_station_id"],
        "deadline_min": int(dev["deadline_min"]),
        "registered_at_min": dev.get("registered_at_min"),
        "live_status": dev["status"],
        "location_station_id": dev.get("location_station_id"),
        "phase": dev.get("phase"),
        "assigned_request_id": dev.get("request_id"),
        "return_status": None,
        "planned_back_min": None,
        "deadline_slack": None,
        "route": route_parts.get(did, []),
        "checkpoint_overdue": False,
        "notes": [],
    }

    if dev["status"] == DEVICE_RETURNED:
        row["return_status"] = RET_RETURNED
        row["planned_back_min"] = dev.get("closed_at_min")
        row["deadline_slack"] = (int(dev["deadline_min"])
                                 - int(dev.get("closed_at_min") or 0))
        if int(dev.get("closed_at_min") or 0) > int(dev["deadline_min"]):
            row["notes"].append("closed_after_deadline")
        return row

    if dev["status"] == DEVICE_AT_LENDER and dev.get("phase") == "returned_arrived":
        back = int(dev.get("arrived_at_min") or now)
        row["planned_back_min"] = back
        row["deadline_slack"] = int(dev["deadline_min"]) - back
        row["return_status"] = RET_ON_TIME if back <= int(dev["deadline_min"]) \
            else RET_LATE
        if row["return_status"] == RET_LATE:
            row["notes"].append("actually_back_after_deadline")
        return row

    job_choice = choices.get("job:" + did) if any(
        n["device_id"] == did for n in job_nodes) else None
    if isinstance(job_choice, dict):
        back = int(job_choice["back_min"])
        row["planned_back_min"] = back
        row["deadline_slack"] = int(dev["deadline_min"]) - back
        row["return_status"] = RET_ON_TIME if back <= int(dev["deadline_min"]) \
            else RET_LATE
        if row["return_status"] == RET_LATE:
            row["notes"].append("only_late_chain_available")
    elif dev["status"] == DEVICE_AT_LENDER:
        # Free device; either picked by a bundle or idles at its lender.
        sel = None
        for bundle in bundle_by_req_choice.values():
            if isinstance(bundle, dict):
                for s in bundle["selections"]:
                    if s["device_id"] == did:
                        sel = s
                        break
            if sel:
                break
        if sel is not None:
            back = int(sel["back_min"])
            row["planned_back_min"] = back
            row["deadline_slack"] = int(dev["deadline_min"]) - back
            row["return_status"] = RET_ON_TIME  # bundles are on-time only
            row["assigned_request_id"] = sel and _bundle_request(
                bundle_by_req_choice, did)
        else:
            back = int(dev.get("registered_at_min") or 0)
            row["planned_back_min"] = back
            row["deadline_slack"] = int(dev["deadline_min"]) - back
            row["return_status"] = RET_ON_TIME if back <= int(dev["deadline_min"]) \
                else RET_LATE
            row["notes"].append("stays_at_lender")
    else:
        row["return_status"] = RET_NO_ROUTE
        row["notes"].append("no_feasible_return_chain_or_capacity")

    # Checkpoint-overdue flags: the clock reached a planned checkpoint and the
    # required confirmation has not been recorded.
    if dev["status"] == DEVICE_IN_TRANSIT and dev.get("leg"):
        leg = dev["leg"]
        sign_key = "sign:%s:%s" % (leg["trip_id"], did)
        if now >= int(leg["arrive_min"]) and sign_key not in done_keys:
            row["checkpoint_overdue"] = True
            row["notes"].append("arrival_reached_unsigned_exits_allocatable_pool")
    if dev["status"] == DEVICE_ON_LOAN and dev.get("request_id"):
        rid = dev["request_id"]
        req_end = None
        # The request end is not on the device; caller-independent fallback:
        # the service snapshot request is reachable via route context not here,
        # so flag from handed-back absence only when a late marker exists.
        if "handback:" + rid not in done_keys and dev.get("use_end_min"):
            if now >= int(dev["use_end_min"]):
                row["checkpoint_overdue"] = True
                row["notes"].append("use_end_reached_not_handed_back")
    return row


def _bundle_request(bundle_by_req_choice: dict, device_id: str) -> Optional[str]:
    for rid, bundle in bundle_by_req_choice.items():
        if isinstance(bundle, dict) and any(
                s["device_id"] == device_id for s in bundle["selections"]):
            return rid
    return None


def _finalize_steps(specs: list[dict], done_keys: set[str],
                     now: int) -> list[dict]:
    # Deduplicate by key, keeping the first specification.
    unique: dict[str, dict] = {}
    for spec in specs:
        unique.setdefault(spec["key"], spec)
    ordered = sorted(unique.values(),
                     key=lambda s: (s["at_min"], _STEP_RANK.get(s["action"], 9)))
    steps = []
    for order, spec in enumerate(ordered, start=1):
        key = spec["key"]
        if key in done_keys:
            state = "done"
        elif spec["action"] == "sign" and spec["at_min"] <= now:
            state = "overdue"
        elif spec["action"] == "load" and spec["at_min"] <= now:
            state = "missed"
        else:
            state = "pending"
        step = {"order": order, "key": key, "state": state}
        for field in ("action", "at_min", "trip_id", "device_id", "request_id"):
            if field in spec:
                step[field] = spec[field]
        steps.append(step)
    return steps
