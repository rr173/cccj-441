"""Rerunnable end-to-end demo for the equipment allocation manifest.

Drives the REAL HTTP API (stdlib server, journal-backed) and tells the two
stories the feature must prove:

  Story A — two same-category devices are NOT interchangeable.
  Two wheelchairs are lent by different stations with different deadlines and
  different return bus routes.  An east-station request can only use the
  North-lender device: the South-lender device's earliest post-window bus back
  to South arrives at minute 115, past its 100 deadline.  The planner assigns
  the right physical ids to every vehicle list and both requests are served;
  the whole manifest is then executed step by step and both devices are
  closed back at their lenders on time.

  Story B — a late destination sign cascades through the planned pickup and
  return.  The first outbound transfer is signed 10 minutes late; a replan at
  the reached-but-unsigned checkpoint flags the device as outside the
  allocatable pool and reroutes the missed connection; the scheduled pickup at
  minute 340 is refused until the recovery bus signs in; pickup and hand-back
  happen late; the final replan misses the original return buses and arranges
  the earliest LATE chain (back at 425 vs deadline 420); the lender records a
  late close.  An old manifest trying to run the revoked connection is
  rejected with plan_superseded; handoff retries are exactly-once; a journal
  restart rebuilds everything and replays still return the first result.

Run:  python3 demo_equipment.py
Writes demo_equipment_output.json next to this file.  Every key fact is
asserted, so a successful exit means the demo story holds.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from app.equip_plan import enumerate_chains  # noqa: E402
from app.server import build_server, seed  # noqa: E402

SCENARIO = os.path.join(HERE, "samples", "scenario.json")


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") \
            if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def show(title: str, value) -> None:
    print("\n--- " + title + " ---")
    print(json.dumps(value, indent=2, ensure_ascii=False))


def compact_plan(plan: dict) -> dict:
    return {
        "id": plan["id"],
        "version": plan["version"],
        "created_at_min": plan["created_at_min"],
        "summary": plan["summary"],
        "requests": [
            {"request_id": r["request_id"], "station_id": r["station_id"],
             "window": [r["start_min"], r["end_min"]],
             "requirements": r["requirements"],
             "status": r["status"], "supported": r["supported"],
             "reason": r["reason"], "device_ids": r["device_ids"],
             "planned_pickup_min": r["planned_pickup_min"],
             "late_pickup": r["late_pickup"], "readiness": r["readiness"]}
            for r in plan["requests"]],
        "devices": [
            {"device_id": d["device_id"], "category": d["category"],
             "lender_station_id": d["lender_station_id"],
             "deadline_min": d["deadline_min"],
             "live_status": d["live_status"],
             "return_status": d["return_status"],
             "planned_back_min": d["planned_back_min"],
             "deadline_slack": d["deadline_slack"],
             "checkpoint_overdue": d["checkpoint_overdue"],
             "route": [{"trip_id": r["trip_id"], "phase": r["phase"],
                        "from": r["origin_id"], "to": r["destination_id"],
                        "depart": r["depart_min"], "arrive": r["arrive_min"]}
                       for r in d["route"]],
             "notes": d["notes"]}
            for d in plan["devices"]],
        "vehicle_manifests": [
            {"trip_id": vm["trip_id"], "route": "%s->%s" % (
                vm["origin_id"], vm["destination_id"]),
             "schedule": [vm["depart_min"], vm["arrive_min"]],
             "capacity": vm["capacity"], "used_seats": vm["used_seats"],
             "items": [{"device_id": i["device_id"], "category": i["category"],
                        "role": i["role"], "request_id": i["request_id"],
                        "committed": i["committed"]}
                       for i in vm["items"]]}
            for vm in plan["vehicle_manifests"] if vm["items"]],
        "steps": [{"order": s["order"], "key": s["key"],
                   "action": s["action"], "at_min": s["at_min"],
                   "state": s["state"]} for s in plan["steps"]],
    }


def drive_steps(client: Client, plan: dict, prefix: str) -> list[dict]:
    """Execute a manifest's checklist over HTTP; returns the sent bodies."""
    sent = []
    for step in plan["steps"]:
        rid = "%s-%02d" % (prefix, step["order"])
        action = step["action"]
        if action == "load":
            path = "/equipment/trips/%s/load" % step["trip_id"]
            body = {"device_id": step["device_id"], "at_min": step["at_min"],
                    "plan_id": plan["id"], "request_id": rid}
        elif action == "sign":
            path = "/equipment/trips/%s/sign" % step["trip_id"]
            body = {"device_id": step["device_id"], "at_min": step["at_min"],
                    "plan_id": plan["id"], "request_id": rid}
        elif action == "pickup":
            path = "/equipment/requests/%s/pickup" % step["request_id"]
            body = {"at_min": step["at_min"], "plan_id": plan["id"],
                    "request_id": rid}
        elif action == "handback":
            path = "/equipment/requests/%s/handback" % step["request_id"]
            body = {"at_min": step["at_min"], "plan_id": plan["id"],
                    "request_id": rid}
        elif action == "close_return":
            path = "/equipment/devices/%s/close-return" % step["device_id"]
            body = {"at_min": step["at_min"], "plan_id": plan["id"],
                    "request_id": rid}
        else:  # pragma: no cover
            continue
        status, payload = client.call("POST", path, body)
        assert status < 300, (action, step["key"], status, payload)
        sent.append({"step": step, "path": path, "body": body,
                     "handoff_id": payload["handoff"]["id"],
                     "replayed": payload.get("replayed", False)})
    return sent


def run_demo(verbose: bool = True) -> dict:
    journal_dir = tempfile.TemporaryDirectory()
    journal_path = os.path.join(journal_dir.name, "equipment-journal.jsonl")
    server, service = build_server("127.0.0.1", 0, journal_path)
    seed(service, SCENARIO)  # the four existing small stations north/east/...
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://%s:%d" % server.server_address
    client = Client(base)
    artifacts: dict = {"journal_path": journal_path, "base": base,
                       "checks": {}}
    check = lambda name, ok, detail=None: artifacts["checks"].update(
        {name: {"ok": bool(ok), "detail": detail}})

    try:
        # ============================================================== A
        section("STORY A  two same-category wheelchairs, different return routes")
        swap_trips = [
            {"id": "SA-NE-1", "origin_id": "north", "destination_id": "east",
             "depart_min": 10, "arrive_min": 25, "capacity": 2},
            {"id": "SA-SE-1", "origin_id": "south", "destination_id": "east",
             "depart_min": 15, "arrive_min": 30, "capacity": 2},
            {"id": "SA-SW-1", "origin_id": "south", "destination_id": "west",
             "depart_min": 20, "arrive_min": 40, "capacity": 2},
            {"id": "SA-EN-1", "origin_id": "east", "destination_id": "north",
             "depart_min": 75, "arrive_min": 95, "capacity": 2},
            {"id": "SA-ES-1", "origin_id": "east", "destination_id": "south",
             "depart_min": 75, "arrive_min": 115, "capacity": 2},
            {"id": "SA-ES-EARLY", "origin_id": "east", "destination_id": "south",
             "depart_min": 60, "arrive_min": 75, "capacity": 2},
            {"id": "SA-WS-1", "origin_id": "west", "destination_id": "south",
             "depart_min": 82, "arrive_min": 98, "capacity": 2},
            {"id": "SA-WN-1", "origin_id": "west", "destination_id": "north",
             "depart_min": 85, "arrive_min": 105, "capacity": 2},
        ]
        for trip in swap_trips:
            status, body = client.call("POST", "/equipment/shuttles", trip)
            assert status == 201, body
        for device in [
                {"id": "SA-WC-N1", "category": "轮椅",
                 "lender_station_id": "north", "deadline_min": 150},
                {"id": "SA-WC-S1", "category": "轮椅",
                 "lender_station_id": "south", "deadline_min": 100}]:
            status, body = client.call("POST", "/equipment/devices", device)
            assert status == 201, body
        for request in [
                {"id": "SA-REQ-E", "station_id": "east", "start_min": 40,
                 "end_min": 70,
                 "requirements": [{"category": "轮椅", "count": 1}]},
                {"id": "SA-REQ-W", "station_id": "west", "start_min": 50,
                 "end_min": 80,
                 "requirements": [{"category": "轮椅", "count": 1}]}]:
            status, body = client.call("POST", "/equipment/requests", request)
            assert status == 201, body

        status, plan_a = client.call("POST", "/equipment/plans", {"at_min": 0})
        assert status == 201, plan_a
        ca = compact_plan(plan_a)
        if verbose:
            show("manifest A: assignments and per-vehicle lists", {
                "plan_id": ca["id"], "summary": ca["summary"],
                "requests": [{"id": r["request_id"], "supported": r["supported"],
                              "devices": r["device_ids"]} for r in ca["requests"]],
                "vehicles": [{"trip": v["trip_id"], "items": v["items"]}
                             for v in ca["vehicle_manifests"]]})

        req_e = next(r for r in plan_a["requests"] if r["request_id"] == "SA-REQ-E")
        req_w = next(r for r in plan_a["requests"] if r["request_id"] == "SA-REQ-W")
        check("A_east_uses_north_device", req_e["device_ids"] == ["SA-WC-N1"],
              req_e["device_ids"])
        check("A_west_uses_south_device", req_w["device_ids"] == ["SA-WC-S1"],
              req_w["device_ids"])
        check("A_both_requests_supported",
              plan_a["summary"]["supported_requests"] == 2
              and plan_a["summary"]["on_time_returns"] == 2)

        # Counterfactual: category-only swapping would send the South device
        # on the east request; its earliest legal post-window return is late.
        trips_live = client.call("GET", "/equipment/shuttles")[1]["shuttles"]
        south_back = enumerate_chains(trips_live, "east", 70, "south")[0]
        north_back = enumerate_chains(trips_live, "east", 70, "north")[0]
        swap_cf = {
            "request": "SA-REQ-E @ east [40,70)",
            "if_assigned_SA-WC-S1_lender_south_deadline_100": {
                "earliest_return_chain": south_back["legs"],
                "back_at_min": south_back["arrival"],
                "deadline_min": 100,
                "verdict": "late" if south_back["arrival"] > 100 else "on_time"},
            "if_assigned_SA-WC-N1_lender_north_deadline_150": {
                "earliest_return_chain": north_back["legs"],
                "back_at_min": north_back["arrival"],
                "deadline_min": 150,
                "verdict": "on_time" if north_back["arrival"] <= 150 else "late"},
            "note": "the 60->75 east->south bus departs before the [40,70) "
                    "use window ends and cannot carry a device held at east"}
        check("A_swap_counterfactual_south_late",
              south_back["arrival"] == 115 and south_back["arrival"] > 100)
        check("A_swap_counterfactual_north_on_time",
              north_back["arrival"] == 95 and north_back["arrival"] <= 150)
        if verbose:
            show("why the two same-category wheelchairs cannot swap", swap_cf)

        # Execute the whole manifest in minute order over HTTP.
        executed_a = drive_steps(client, plan_a, "a")
        status, devices_view = client.call("GET", "/equipment/devices")
        final_a = {d["id"]: {"status": d["status"],
                             "closed_at_min": d["closed_at_min"]}
                   for d in devices_view["devices"]
                   if d["id"].startswith("SA-")}
        status, clock_view = client.call("GET", "/equipment/clock")
        check("A_all_steps_executed", len(executed_a) == len(plan_a["steps"]) == 14,
              {"steps": len(executed_a)})
        check("A_both_closed_on_time",
              final_a["SA-WC-N1"] == {"status": "returned", "closed_at_min": 95}
              and final_a["SA-WC-S1"] == {"status": "returned",
                                          "closed_at_min": 98}, final_a)
        check("A_clock_ends_98", clock_view["clock_min"] == 98, clock_view)
        # Exact retry of the first successful handoff (original body/minute).
        first = executed_a[0]
        status, replay_a = client.call("POST", first["path"], first["body"])
        check("A_handoff_replay_exactly_once",
              status == 200 and replay_a["replayed"] is True
              and replay_a["handoff"]["id"] == first["handoff_id"],
              {"status": status, "replayed": replay_a.get("replayed"),
               "handoff": replay_a.get("handoff", {}).get("id")})
        if verbose:
            show("story A executed: devices closed at their lenders on time",
                 {"final_devices": final_a, "clock": clock_view,
                  "handoffs": len(executed_a),
                  "replay_handoff_id": replay_a["handoff"]["id"]})
        artifacts["scenario_a"] = {
            "plan": ca, "swap_counterfactual": swap_cf,
            "executed_steps": len(executed_a), "final_devices": final_a,
            "replay": {"request_id": first["body"]["request_id"],
                       "handoff_id": replay_a["handoff"]["id"]}}

        # ============================================================== B
        section("STORY B  late sign-off -> held pickup -> replanned late return")
        b_trips = [
            ("LB-NW-1", "north", "west", 310, 320, 1),
            ("LB-WE-1", "west", "east", 325, 335, 1),
            ("LB-WE-2", "west", "east", 350, 360, 1),
            ("LB-EW-1", "east", "west", 385, 395, 1),
            ("LB-WN-1", "west", "north", 400, 410, 1),
            ("LB-EW-2", "east", "west", 400, 410, 1),
            ("LB-WN-2", "west", "north", 415, 425, 1),
        ]
        for tid, o, d, dep, arr, cap in b_trips:
            status, body = client.call("POST", "/equipment/shuttles", {
                "id": tid, "origin_id": o, "destination_id": d,
                "depart_min": dep, "arrive_min": arr, "capacity": cap})
            assert status == 201, body
        status, body = client.call("POST", "/equipment/devices", {
            "id": "LB-WC1", "category": "轮椅",
            "lender_station_id": "north", "deadline_min": 420})
        assert status == 201, body
        status, body = client.call("POST", "/equipment/requests", {
            "id": "LB-REQ1", "station_id": "east", "start_min": 340,
            "end_min": 380,
            "requirements": [{"category": "轮椅", "count": 1}]})
        assert status == 201, body

        status, p1 = client.call("POST", "/equipment/plans", {"at_min": 300})
        assert status == 201, p1
        p1_dev = next(d for d in p1["devices"] if d["device_id"] == "LB-WC1")
        check("B_p1_original_on_time_chain",
              p1_dev["return_status"] == "on_time"
              and p1_dev["planned_back_min"] == 410
              and [r["trip_id"] for r in p1_dev["route"]]
              == ["LB-NW-1", "LB-WE-1", "LB-EW-1", "LB-WN-1"],
              compact_plan(p1)["devices"][0])
        if verbose:
            show("manifest B-v1 @300: tight on-time round trip back at 410",
                 {"plan_id": p1["id"],
                  "device_route": [r["trip_id"] for r in p1_dev["route"]],
                  "back_min": p1_dev["planned_back_min"], "deadline": 420})

        # Load the first outbound leg at its departure minute 310.
        status, load_a = client.call("POST", "/equipment/trips/LB-NW-1/load", {
            "device_id": "LB-WC1", "at_min": 310, "plan_id": p1["id"],
            "request_id": "b-load-nw"})
        assert status == 201, load_a

        # Clock reaches 328: leg A was due at 320 and its destination has not
        # signed. Replan: the unsigned item exits the allocatable pool and the
        # missed 325 connection is rerouted onto LB-WE-2 (350->360).
        status, p2 = client.call("POST", "/equipment/plans", {"at_min": 328})
        assert status == 201, p2
        p2_dev = next(d for d in p2["devices"] if d["device_id"] == "LB-WC1")
        p2_req = next(r for r in p2["requests"] if r["request_id"] == "LB-REQ1")
        check("B_p2_overdue_flag", p2_dev["checkpoint_overdue"] is True,
              p2_dev["notes"])
        check("B_p2_rerouted_outbound",
              [r["trip_id"] for r in p2_dev["route"]][:2]
              == ["LB-WE-2", "LB-EW-1"],
              [r["trip_id"] for r in p2_dev["route"]])
        check("B_p2_pickup_moved_to_360_late",
              p2_req["supported"] and p2_req["planned_pickup_min"] == 360
              and p2_req["late_pickup"] is True)
        we1_items = [i["device_id"] for vm in p2["vehicle_manifests"]
                     if vm["trip_id"] == "LB-WE-1" for i in vm["items"]]
        we2_items = [i["device_id"] for vm in p2["vehicle_manifests"]
                     if vm["trip_id"] == "LB-WE-2" for i in vm["items"]]
        check("B_p2_removed_missed_connection", we1_items == []
              and we2_items == ["LB-WC1"], {"WE-1": we1_items, "WE-2": we2_items})
        if verbose:
            show("manifest B-v2 @328: unsigned arrival flagged, connection "
                 "rerouted", compact_plan(p2))

        # The OLD manifest still tries to load the revoked LB-WE-1 leg.
        status, stale = client.call(
            "POST", "/equipment/trips/LB-WE-1/load",
            {"device_id": "LB-WC1", "at_min": 329, "plan_id": p1["id"]})
        check("B_old_manifest_revoked_step_rejected",
              status == 409 and stale["error"]["code"] == "plan_superseded",
              stale.get("error"))
        if verbose:
            show("old manifest rejected for a revoked step", stale["error"])

        # Late destination sign for leg A at 330 (planned arrival 320).
        status, sign_a = client.call(
            "POST", "/equipment/trips/LB-NW-1/sign",
            {"device_id": "LB-WC1", "at_min": 330, "plan_id": p2["id"],
             "request_id": "b-sign-nw"})
        assert status == 201, sign_a
        check("B_late_sign_recorded_10",
              sign_a["handoff"]["detail"]["late_minutes"] == 10,
              sign_a["handoff"]["detail"])
        status, sign_a_replay = client.call(
            "POST", "/equipment/trips/LB-NW-1/sign",
            {"device_id": "LB-WC1", "at_min": 330, "plan_id": p2["id"],
             "request_id": "b-sign-nw"})
        check("B_sign_replay_once",
              status == 200 and sign_a_replay["replayed"] is True
              and sign_a_replay["handoff"]["id"] == sign_a["handoff"]["id"])

        # The originally scheduled pickup at the start minute 340 is refused:
        # the device is still at the transfer station, recovery leg unsigned.
        status, blocked = client.call(
            "POST", "/equipment/requests/LB-REQ1/pickup",
            {"at_min": 340, "plan_id": p2["id"]})
        check("B_scheduled_pickup_blocked",
              status == 409 and blocked["error"]["code"] == "pickup_not_ready",
              blocked.get("error"))
        if verbose:
            show("pickup at the original start minute blocked until signing",
                 blocked["error"])

        # Recovery outbound completes and the whole set is picked up late.
        status, _ = client.call("POST", "/equipment/trips/LB-WE-2/load", {
            "device_id": "LB-WC1", "at_min": 350, "plan_id": p2["id"],
            "request_id": "b-load-we2"})
        assert status == 201
        status, _ = client.call("POST", "/equipment/trips/LB-WE-2/sign", {
            "device_id": "LB-WC1", "at_min": 360, "plan_id": p2["id"],
            "request_id": "b-sign-we2"})
        assert status == 201
        status, pickup = client.call(
            "POST", "/equipment/requests/LB-REQ1/pickup",
            {"at_min": 360, "plan_id": p2["id"], "request_id": "b-pickup"})
        assert status == 201, pickup
        check("B_late_pickup_20",
              pickup["handoff"]["detail"]["late_minutes"] == 20
              and pickup["request"]["status"] == "picked_up",
              pickup["handoff"]["detail"])

        # Hand back at 390, ten minutes after the window end 380; the original
        # return bus LB-EW-1 departed 385 and is no longer reachable.
        status, handback = client.call(
            "POST", "/equipment/requests/LB-REQ1/handback",
            {"at_min": 390, "plan_id": p2["id"], "request_id": "b-handback"})
        assert status == 201, handback
        check("B_late_handback_10",
              handback["handoff"]["detail"]["late_minutes"] == 10)

        status, p3 = client.call("POST", "/equipment/plans", {"at_min": 390})
        assert status == 201, p3
        p3_dev = next(d for d in p3["devices"] if d["device_id"] == "LB-WC1")
        check("B_p3_late_chain",
              p3_dev["return_status"] == "late"
              and p3_dev["planned_back_min"] == 425
              and p3_dev["deadline_slack"] == -5
              and [r["trip_id"] for r in p3_dev["route"]]
              == ["LB-EW-2", "LB-WN-2"], compact_plan(p3)["devices"][0])
        check("B_p3_summary_late_one", p3["summary"]["late_returns"] == 1
              and p3["summary"]["on_time_returns"] == 0)
        if verbose:
            show("manifest B-v3 @390: original return missed, earliest late "
                 "chain back at 425 (deadline 420)", compact_plan(p3))

        # Execute the late return and close at the lender; lateness is recorded.
        for path, body in [
                ("/equipment/trips/LB-EW-2/load",
                 {"device_id": "LB-WC1", "at_min": 400, "plan_id": p3["id"],
                  "request_id": "b-load-r1"}),
                ("/equipment/trips/LB-EW-2/sign",
                 {"device_id": "LB-WC1", "at_min": 410, "plan_id": p3["id"],
                  "request_id": "b-sign-r1"}),
                ("/equipment/trips/LB-WN-2/load",
                 {"device_id": "LB-WC1", "at_min": 415, "plan_id": p3["id"],
                  "request_id": "b-load-r2"}),
                ("/equipment/trips/LB-WN-2/sign",
                 {"device_id": "LB-WC1", "at_min": 425, "plan_id": p3["id"],
                  "request_id": "b-sign-r2"})]:
            status, payload = client.call("POST", path, body)
            assert status == 201, (path, payload)
        status, close = client.call(
            "POST", "/equipment/devices/LB-WC1/close-return",
            {"at_min": 425, "plan_id": p3["id"], "request_id": "b-close"})
        assert status == 201, close
        check("B_closed_late", close["return_on_time"] is False
              and close["device"]["status"] == "returned"
              and close["device"]["closed_at_min"] == 425, close["device"])
        if verbose:
            show("story B finished: late return closed at north at minute 425 "
                 "(deadline 420)", {"close": close})
        artifacts["scenario_b"] = {
            "plans": {"v1": compact_plan(p1), "v2": compact_plan(p2),
                      "v3": compact_plan(p3)},
            "late_sign": sign_a["handoff"]["detail"],
            "blocked_pickup_error": blocked["error"],
            "stale_rejection": stale["error"],
            "pickup_detail": pickup["handoff"]["detail"],
            "handback_detail": handback["handoff"]["detail"],
            "close": {"on_time": close["return_on_time"],
                      "closed_at_min": close["device"]["closed_at_min"]}}
    finally:
        server.shutdown()
        server.server_close()

    # ============================================================== restart
    section("RESTART  rebuild from the journal; query and continue")
    server2, service2 = build_server("127.0.0.1", 0, journal_path)
    thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
    thread2.start()
    client2 = Client("http://%s:%d" % server2.server_address)
    restart_info: dict = {}
    try:
        status, plans_after = client2.call("GET", "/equipment/plans")
        assert status == 200
        restart_info["plan_count"] = len(plans_after["plans"])
        restart_info["latest_plan_id"] = plans_after["latest_plan_id"]
        check("restart_plans_rebuilt",
              plans_after["latest_plan_id"] == p3["id"],
              {"latest": plans_after["latest_plan_id"], "p3": p3["id"]})
        status, dev_after = client2.call("GET", "/equipment/devices/LB-WC1")
        assert status == 200
        check("restart_device_returned",
              dev_after["device"]["status"] == "returned"
              and dev_after["device"]["closed_at_min"] == 425,
              dev_after["device"])
        status, handoffs_after = client2.call("GET", "/equipment/handoffs")
        restart_info["handoff_count"] = len(handoffs_after["handoffs"])
        check("restart_handoffs_rebuilt",
              len(handoffs_after["handoffs"]) == 25,
              {"count": len(handoffs_after["handoffs"])})
        # Retries after restart still return the original accepted handoffs.
        status, replay_sign = client2.call(
            "POST", "/equipment/trips/LB-NW-1/sign",
            {"device_id": "LB-WC1", "at_min": 330, "plan_id": p2["id"],
             "request_id": "b-sign-nw"})
        check("restart_sign_replay",
              status == 200 and replay_sign["replayed"] is True
              and replay_sign["handoff"]["id"] == sign_a["handoff"]["id"],
              {"status": status, "handoff": replay_sign.get("handoff", {}).get("id")})
        status, replay_close = client2.call(
            "POST", "/equipment/devices/LB-WC1/close-return",
            {"at_min": 425, "plan_id": p3["id"], "request_id": "b-close"})
        check("restart_close_replay",
              status == 200 and replay_close["replayed"] is True
              and replay_close["handoff"]["id"] == close["handoff"]["id"])
        status, clock_after = client2.call("GET", "/equipment/clock")
        restart_info["clock_min"] = clock_after["clock_min"]
        check("restart_clock", clock_after["clock_min"] == 425, clock_after)
        if verbose:
            show("after restart", restart_info)
    finally:
        server2.shutdown()
        server2.server_close()
        journal_dir.cleanup()

    artifacts["restart"] = restart_info
    failed = [name for name, result in artifacts["checks"].items()
              if not result["ok"]]
    artifacts["all_checks_passed"] = not failed
    if verbose:
        section("CHECKS")
        for name, result in artifacts["checks"].items():
            print(("PASS " if result["ok"] else "FAIL ") + name
                  + ("" if result["ok"] else "  -> " + json.dumps(
                      result["detail"], ensure_ascii=False)))
        print("\nall checks passed: %s" % artifacts["all_checks_passed"])
    if failed:
        raise AssertionError("failed demo checks: " + ", ".join(failed))
    out_path = os.path.join(HERE, "demo_equipment_output.json")
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(artifacts, handle, indent=2, ensure_ascii=False)
    print("\ndemo output written to %s" % out_path)
    return artifacts


if __name__ == "__main__":
    run_demo()
