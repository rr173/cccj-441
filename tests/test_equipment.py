"""Tests for the borrowed-equipment allocation manifest (设备调配单).

Covers registration validation, the lexicographic planner (including the
two-same-category-device non-interchangeability story), the minute-clock
lifecycle guards, exactly-once handoff replay, concurrency, stale-manifest
rejection, the late-sign cascade with replanning, journal restart, and the
HTTP surface.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.domain import EventError
from app.equip_plan import enumerate_chains
from app.server import build_server, seed
from app.service import EventService

SCENARIO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "samples", "scenario.json")


def fresh(path=None):
    service = EventService(path)
    seed(service, SCENARIO)
    return service


# ---------------------------------------------------------------------------
# Scenario builders (the same two storylines shipped in demo_equipment.py)
# ---------------------------------------------------------------------------
SWAP_TRIPS = [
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


def build_swap_world(svc: EventService) -> None:
    for trip in SWAP_TRIPS:
        svc.register_shuttle(dict(trip))
    svc.register_device({"id": "SA-WC-N1", "category": "wheelchair",
                         "lender_station_id": "north", "deadline_min": 150})
    svc.register_device({"id": "SA-WC-S1", "category": "wheelchair",
                         "lender_station_id": "south", "deadline_min": 100})
    svc.create_equipment_request(
        {"id": "SA-REQ-E", "station_id": "east", "start_min": 40, "end_min": 70,
         "requirements": [{"category": "wheelchair", "count": 1}]})
    svc.create_equipment_request(
        {"id": "SA-REQ-W", "station_id": "west", "start_min": 50, "end_min": 80,
         "requirements": [{"category": "wheelchair", "count": 1}]})


def build_late_world(svc: EventService, prefix: str = "LB") -> dict:
    trips = [
        (prefix + "-NW-1", "north", "west", 310, 320, 1),
        (prefix + "-WE-1", "west", "east", 325, 335, 1),
        (prefix + "-WE-2", "west", "east", 350, 360, 1),
        (prefix + "-EW-1", "east", "west", 385, 395, 1),
        (prefix + "-WN-1", "west", "north", 400, 410, 1),
        (prefix + "-EW-2", "east", "west", 400, 410, 1),
        (prefix + "-WN-2", "west", "north", 415, 425, 1),
    ]
    for tid, o, d, dep, arr, cap in trips:
        svc.register_shuttle({"id": tid, "origin_id": o, "destination_id": d,
                              "depart_min": dep, "arrive_min": arr,
                              "capacity": cap})
    svc.register_device({"id": prefix + "-WC1", "category": "wheelchair",
                         "lender_station_id": "north", "deadline_min": 420})
    svc.create_equipment_request(
        {"id": prefix + "-REQ1", "station_id": "east", "start_min": 340,
         "end_min": 380,
         "requirements": [{"category": "wheelchair", "count": 1}]})
    return {"device": prefix + "-WC1", "request": prefix + "-REQ1",
            "trips": {row[0]: row for row in trips}}


def drive_plan(svc: EventService, plan: dict, prefix: str = "step"):
    """Execute every checklist step of a plan in order; return step records."""
    made = []
    for step in plan["steps"]:
        rid = "%s-%02d" % (prefix, step["order"])
        action = step["action"]
        if action == "load":
            body = {"device_id": step["device_id"], "at_min": step["at_min"],
                    "plan_id": plan["id"], "request_id": rid}
            result = svc.load_device(step["trip_id"], body)
        elif action == "sign":
            body = {"device_id": step["device_id"], "at_min": step["at_min"],
                    "plan_id": plan["id"], "request_id": rid}
            result = svc.sign_device(step["trip_id"], body)
        elif action == "pickup":
            body = {"at_min": step["at_min"], "plan_id": plan["id"],
                    "request_id": rid}
            result = svc.pickup_request(step["request_id"], body)
        elif action == "handback":
            body = {"at_min": step["at_min"], "plan_id": plan["id"],
                    "request_id": rid}
            result = svc.handback_request(step["request_id"], body)
        elif action == "close_return":
            body = {"at_min": step["at_min"], "plan_id": plan["id"],
                    "request_id": rid}
            result = svc.close_device_return(step["device_id"], body)
        else:  # pragma: no cover - withdraw is not a plan step
            continue
        made.append({"step": step, "body": body, "result": result})
    return made


def plan_row(plan: dict, collection: str, ident: str, key: str):
    return next(r for r in plan[collection] if r[key] == ident)


def row_by_id(rows: list[dict], ident: str, key: str):
    return next(r for r in rows if r[key] == ident)


# ---------------------------------------------------------------------------
class RegistrationValidationTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()

    def test_shuttle_requires_existing_stations_and_positive_time(self):
        with self.assertRaises(EventError) as ctx:
            self.svc.register_shuttle({"id": "t1", "origin_id": "nope",
                                       "destination_id": "east",
                                       "depart_min": 1, "arrive_min": 2,
                                       "capacity": 1})
        self.assertEqual(ctx.exception.code, "unknown_station")
        with self.assertRaises(EventError) as ctx:
            self.svc.register_shuttle({"id": "t1", "origin_id": "north",
                                       "destination_id": "east",
                                       "depart_min": 10, "arrive_min": 10,
                                       "capacity": 1})
        self.assertEqual(ctx.exception.code, "invalid_field")
        with self.assertRaises(EventError) as ctx:
            self.svc.register_shuttle({"id": "t1", "origin_id": "north",
                                       "destination_id": "east",
                                       "depart_min": 10, "arrive_min": 20,
                                       "capacity": 0})
        self.assertEqual(ctx.exception.code, "invalid_field")
        ok = self.svc.register_shuttle({"id": "t1", "origin_id": "north",
                                       "destination_id": "east",
                                       "depart_min": 10, "arrive_min": 20,
                                       "capacity": 2})
        self.assertEqual(ok["id"], "t1")
        with self.assertRaises(EventError) as ctx:
            self.svc.register_shuttle({"id": "t1", "origin_id": "north",
                                       "destination_id": "east",
                                       "depart_min": 10, "arrive_min": 20,
                                       "capacity": 2})
        self.assertEqual(ctx.exception.code, "shuttle_exists")
        self.assertEqual(self.svc.get_shuttle("t1")["shuttle"]["capacity"], 2)

    def test_device_and_request_validation(self):
        self.svc.register_device({"id": "d1", "category": "wheelchair",
                                 "lender_station_id": "north",
                                 "deadline_min": 100})
        with self.assertRaises(EventError) as ctx:
            self.svc.register_device({"id": "d2", "category": "wc",
                                     "lender_station_id": "ghost",
                                     "deadline_min": 100})
        self.assertEqual(ctx.exception.code, "unknown_station")
        with self.assertRaises(EventError) as ctx:
            self.svc.register_device({"id": "d3", "category": "wc",
                                     "lender_station_id": "north",
                                     "deadline_min": -1})
        self.assertEqual(ctx.exception.code, "invalid_field")
        with self.assertRaises(EventError) as ctx:
            self.svc.register_device({"id": "d1", "category": "wc",
                                     "lender_station_id": "north",
                                     "deadline_min": 1})
        self.assertEqual(ctx.exception.code, "device_exists")

        good = {"id": "r1", "station_id": "east", "start_min": 10,
                "end_min": 20,
                "requirements": [{"category": "wheelchair", "count": 1}]}
        self.svc.create_equipment_request(good)
        with self.assertRaises(EventError) as ctx:
            self.svc.create_equipment_request(dict(good, id="r2", end_min=10))
        self.assertEqual(ctx.exception.code, "invalid_field")
        with self.assertRaises(EventError) as ctx:
            self.svc.create_equipment_request(
                {"id": "r3", "station_id": "east", "start_min": 10,
                 "end_min": 20, "requirements": []})
        self.assertEqual(ctx.exception.code, "invalid_field")
        with self.assertRaises(EventError) as ctx:
            self.svc.create_equipment_request(
                {"id": "r4", "station_id": "east", "start_min": 10,
                 "end_min": 20,
                 "requirements": [{"category": "wc", "count": 1},
                                  {"category": "wc", "count": 2}]})
        self.assertEqual(ctx.exception.code, "duplicate_category")
        with self.assertRaises(EventError) as ctx:
            self.svc.create_equipment_request(good)
        self.assertEqual(ctx.exception.code, "equipment_request_exists")
        with self.assertRaises(EventError):
            self.svc.get_device("nope")
        with self.assertRaises(EventError):
            self.svc.get_equipment_request("nope")
        with self.assertRaises(EventError):
            self.svc.get_equipment_plan("ep-nope")


class SwapRoutingTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        build_swap_world(self.svc)
        self.plan = self.svc.create_equipment_plan({"at_min": 0})

    def test_two_same_category_devices_are_not_interchangeable(self):
        self.assertTrue(self.plan["summary"]["search_complete"])
        self.assertEqual(self.plan["summary"]["supported_requests"], 2)
        self.assertEqual(self.plan["summary"]["on_time_returns"], 2)
        req_e = plan_row(self.plan, "requests", "SA-REQ-E", "request_id")
        req_w = plan_row(self.plan, "requests", "SA-REQ-W", "request_id")
        # The east request can only use the North-lender device: the South
        # device's earliest post-window east->south chain arrives at 115,
        # after its 100 deadline.
        self.assertEqual(req_e["device_ids"], ["SA-WC-N1"])
        self.assertEqual(req_w["device_ids"], ["SA-WC-S1"])
        dev_n = plan_row(self.plan, "devices", "SA-WC-N1", "device_id")
        dev_s = plan_row(self.plan, "devices", "SA-WC-S1", "device_id")
        self.assertEqual(dev_n["return_status"], "on_time")
        self.assertEqual(dev_n["planned_back_min"], 95)
        self.assertEqual([r["trip_id"] for r in dev_n["route"]],
                         ["SA-NE-1", "SA-EN-1"])
        self.assertEqual(dev_s["return_status"], "on_time")
        self.assertEqual(dev_s["planned_back_min"], 98)
        self.assertEqual([r["trip_id"] for r in dev_s["route"]],
                         ["SA-SW-1", "SA-WS-1"])
        # Per-vehicle physical manifests carry the exact device ids.
        by_trip = {vm["trip_id"]: vm for vm in self.plan["vehicle_manifests"]}
        self.assertEqual([i["device_id"] for i in by_trip["SA-NE-1"]["items"]],
                         ["SA-WC-N1"])
        self.assertEqual([i["device_id"] for i in by_trip["SA-EN-1"]["items"]],
                         ["SA-WC-N1"])
        self.assertEqual([i["device_id"] for i in by_trip["SA-SW-1"]["items"]],
                         ["SA-WC-S1"])
        self.assertEqual([i["device_id"] for i in by_trip["SA-WS-1"]["items"]],
                         ["SA-WC-S1"])

    def test_swap_counterfactual_misses_the_south_deadline(self):
        trips = self.svc.list_shuttles()["shuttles"]
        # After the east request's half-open window ends at 70, the earliest
        # east->south chain for SA-WC-S1 arrives at 115 > deadline 100.
        south_chains = enumerate_chains(trips, "east", 70, "south")
        self.assertEqual(south_chains[0]["arrival"], 115)
        self.assertEqual(south_chains[0]["legs"], ["SA-ES-1"])
        # The apparently earlier 60->75 bus departs before hand-back at 70
        # and is therefore not a usable return chain.
        north_chains = enumerate_chains(trips, "east", 70, "north")
        self.assertEqual(north_chains[0]["arrival"], 95)

    def test_happy_path_executes_whole_manifest_and_closes_on_time(self):
        made = drive_plan(self.svc, self.plan, "happy")
        self.assertEqual(len(made), 14)
        devices = {d["id"]: d for d in self.svc.list_devices()["devices"]}
        self.assertEqual(devices["SA-WC-N1"]["status"], "returned")
        self.assertEqual(devices["SA-WC-N1"]["closed_at_min"], 95)
        self.assertEqual(devices["SA-WC-S1"]["status"], "returned")
        self.assertEqual(devices["SA-WC-S1"]["closed_at_min"], 98)
        requests = {r["id"]: r for r in self.svc.list_equipment_requests()["requests"]}
        self.assertEqual(requests["SA-REQ-E"]["status"], "handed_back")
        self.assertEqual(requests["SA-REQ-W"]["status"], "handed_back")
        self.assertEqual(self.svc.equipment_clock()["clock_min"], 98)
        handoffs = self.svc.list_handoffs()["handoffs"]
        self.assertEqual(len(handoffs), 14)
        # A retried successful handoff with the same client id is a replay.
        first = made[0]
        replay = self.svc.load_device(
            first["step"]["trip_id"], first["body"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["handoff"]["id"], first["result"]["handoff"]["id"])


class ObjectiveOrderingTests(unittest.TestCase):
    def _world(self, devices, requests, trips):
        svc = fresh()
        for t in trips:
            svc.register_shuttle(t)
        for dev in devices:
            svc.register_device(dev)
        for req in requests:
            svc.create_equipment_request(req)
        return svc

    def test_max_cardinality_beats_earlier_big_request(self):
        # Two identical devices at north; one early request needs BOTH and
        # two later requests each need one. Optimal count is 2 (the singles).
        trips = [
            {"id": "T-OUT", "origin_id": "north", "destination_id": "east",
             "depart_min": 5, "arrive_min": 10, "capacity": 5},
            {"id": "T-BACK", "origin_id": "east", "destination_id": "north",
             "depart_min": 30, "arrive_min": 40, "capacity": 5},
        ]
        devices = [{"id": "D1", "category": "c", "lender_station_id": "north",
                    "deadline_min": 100},
                   {"id": "D2", "category": "c", "lender_station_id": "north",
                    "deadline_min": 100}]
        requests = [
            {"id": "R-BIG", "station_id": "east", "start_min": 10, "end_min": 25,
             "requirements": [{"category": "c", "count": 2}]},
            {"id": "R-A", "station_id": "east", "start_min": 20, "end_min": 28,
             "requirements": [{"category": "c", "count": 1}]},
            {"id": "R-B", "station_id": "east", "start_min": 21, "end_min": 29,
             "requirements": [{"category": "c", "count": 1}]},
        ]
        svc = self._world(devices, requests, trips)
        plan = svc.create_equipment_plan({"at_min": 0})
        supported = {r["request_id"] for r in plan["requests"] if r["supported"]}
        self.assertEqual(supported, {"R-A", "R-B"})
        self.assertEqual(plan["summary"]["supported_requests"], 2)

    def test_equal_count_prefers_earlier_start_then_id(self):
        # One device can serve either of two competing requests; count ties
        # at one and the earlier (start, id) request is kept.
        trips = [
            {"id": "T-OUT", "origin_id": "north", "destination_id": "east",
             "depart_min": 5, "arrive_min": 10, "capacity": 1},
            {"id": "T-BACK", "origin_id": "east", "destination_id": "north",
             "depart_min": 40, "arrive_min": 50, "capacity": 1},
        ]
        devices = [{"id": "D1", "category": "c", "lender_station_id": "north",
                    "deadline_min": 200}]
        requests = [
            {"id": "R-LATE", "station_id": "east", "start_min": 30, "end_min": 38,
             "requirements": [{"category": "c", "count": 1}]},
            {"id": "R-EARLY", "station_id": "east", "start_min": 12, "end_min": 20,
             "requirements": [{"category": "c", "count": 1}]},
        ]
        svc = self._world(devices, requests, trips)
        plan = svc.create_equipment_plan({"at_min": 0})
        row = plan_row(plan, "requests", "R-EARLY", "request_id")
        self.assertTrue(row["supported"])
        self.assertEqual(row["device_ids"], ["D1"])
        late = plan_row(plan, "requests", "R-LATE", "request_id")
        self.assertFalse(late["supported"])
        self.assertEqual(late["reason"], "not_selected_in_optimal_manifest")

    def test_same_minute_transfer_is_allowed(self):
        # Leg1 arrives at 20, leg2 departs at 20: same-minute connection.
        trips = [
            {"id": "A", "origin_id": "north", "destination_id": "west",
             "depart_min": 5, "arrive_min": 20, "capacity": 1},
            {"id": "B", "origin_id": "west", "destination_id": "east",
             "depart_min": 20, "arrive_min": 30, "capacity": 1},
            {"id": "C", "origin_id": "east", "destination_id": "north",
             "depart_min": 60, "arrive_min": 70, "capacity": 1},
        ]
        svc = self._world(
            [{"id": "D1", "category": "c", "lender_station_id": "north",
              "deadline_min": 100}],
            [{"id": "R1", "station_id": "east", "start_min": 35, "end_min": 55,
              "requirements": [{"category": "c", "count": 1}]}],
            trips)
        plan = svc.create_equipment_plan({"at_min": 0})
        dev = plan_row(plan, "devices", "D1", "device_id")
        self.assertEqual([r["trip_id"] for r in dev["route"]],
                         ["A", "B", "C"])
        self.assertEqual(dev["return_status"], "on_time")

    def test_capacity_is_enforced_per_leg(self):
        # Two devices, one single-seat outbound leg and no alternative: the
        # second device cannot be placed on that leg in the same manifest.
        trips = [
            {"id": "OUT", "origin_id": "north", "destination_id": "east",
             "depart_min": 5, "arrive_min": 10, "capacity": 1},
            {"id": "BACK", "origin_id": "east", "destination_id": "north",
             "depart_min": 30, "arrive_min": 40, "capacity": 5},
        ]
        svc = self._world(
            [{"id": "D1", "category": "c", "lender_station_id": "north",
              "deadline_min": 100},
             {"id": "D2", "category": "c", "lender_station_id": "north",
              "deadline_min": 100}],
            [{"id": "R1", "station_id": "east", "start_min": 12, "end_min": 25,
              "requirements": [{"category": "c", "count": 2}]}],
            trips)
        plan = svc.create_equipment_plan({"at_min": 0})
        row = plan_row(plan, "requests", "R1", "request_id")
        self.assertFalse(row["supported"])
        self.assertEqual(row["reason"], "bus_capacity")
        bus = row_by_id(plan["vehicle_manifests"], "OUT", "trip_id")
        # Whole-set requests are all-or-nothing: with a single-seat outbound
        # leg the two-device bundle is not placed at all.
        self.assertEqual(bus["used_seats"], 0)
        self.assertEqual(bus["items"], [])


class LifecycleGuardTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        build_swap_world(self.svc)
        self.plan = self.svc.create_equipment_plan({"at_min": 0})
        self.pid = self.plan["id"]

    def _load(self, trip, did, at, rid="t-load"):
        return self.svc.load_device(trip, {"device_id": did, "at_min": at,
                                          "plan_id": self.pid,
                                          "request_id": rid})

    def test_clock_only_moves_forward(self):
        self.svc.create_equipment_plan({"at_min": 50})
        with self.assertRaises(EventError) as ctx:
            self._load("SA-NE-1", "SA-WC-N1", 10, "backwards")
        self.assertEqual(ctx.exception.code, "clock_backwards")

    def test_time_gates(self):
        # Load before scheduled departure.
        with self.assertRaises(EventError) as ctx:
            self._load("SA-NE-1", "SA-WC-N1", 9, "early-load")
        self.assertEqual(ctx.exception.code, "before_departure")
        # A device may only be loaded onto a leg the current manifest lists
        # for it (the cross-trip call is rejected at manifest membership).
        with self.assertRaises(EventError) as ctx:
            self.svc.load_device("SA-SW-1",
                                  {"device_id": "SA-WC-N1", "at_min": 20,
                                   "plan_id": self.pid,
                                   "request_id": "wrong-origin"})
        self.assertEqual(ctx.exception.code, "not_in_manifest")
        self._load("SA-NE-1", "SA-WC-N1", 10, "load-n1")
        # Sign before planned arrival is refused.
        with self.assertRaises(EventError) as ctx:
            self.svc.sign_device("SA-NE-1",
                                 {"device_id": "SA-WC-N1", "at_min": 20,
                                  "plan_id": self.pid,
                                  "request_id": "early-sign"})
        self.assertEqual(ctx.exception.code, "sign_before_arrival")
        # Duplicate load while in transit is refused.
        with self.assertRaises(EventError) as ctx:
            self._load("SA-NE-1", "SA-WC-N1", 11, "double-load")
        self.assertEqual(ctx.exception.code, "device_in_transit")
        self.svc.sign_device("SA-NE-1",
                             {"device_id": "SA-WC-N1", "at_min": 25,
                              "plan_id": self.pid, "request_id": "sign-n1"})
        # Pickup before use start.
        with self.assertRaises(EventError) as ctx:
            self.svc.pickup_request("SA-REQ-E",
                                   {"at_min": 30, "plan_id": self.pid,
                                    "request_id": "early-pickup"})
        self.assertEqual(ctx.exception.code, "before_use_start")
        # Whole-set pickup: the other device is for the other request, but
        # SA-REQ-E's set is just N1 which is now signed in at east.
        r = self.svc.pickup_request("SA-REQ-E",
                                   {"at_min": 40, "plan_id": self.pid,
                                    "request_id": "pickup-e"})
        self.assertEqual(r["request"]["status"], "picked_up")
        # On-loan device cannot be loaded or closed.
        with self.assertRaises(EventError) as ctx:
            self.svc.load_device("SA-EN-1",
                                 {"device_id": "SA-WC-N1", "at_min": 75,
                                  "plan_id": self.pid,
                                  "request_id": "load-onloan"})
        self.assertEqual(ctx.exception.code, "device_on_loan")
        with self.assertRaises(EventError) as ctx:
            self.svc.close_device_return("SA-WC-N1",
                                         {"at_min": 50, "plan_id": self.pid,
                                          "request_id": "close-onloan"})
        self.assertEqual(ctx.exception.code, "return_not_at_lender")
        # Hand-back before use end.
        with self.assertRaises(EventError) as ctx:
            self.svc.handback_request("SA-REQ-E",
                                      {"at_min": 60, "plan_id": self.pid,
                                       "request_id": "early-handback"})
        self.assertEqual(ctx.exception.code, "before_use_end")
        self.svc.handback_request("SA-REQ-E",
                                  {"at_min": 70, "plan_id": self.pid,
                                   "request_id": "handback-e"})
        # Now the return load/route proceeds and the lender closes on time.
        self.svc.load_device("SA-EN-1",
                             {"device_id": "SA-WC-N1", "at_min": 75,
                              "plan_id": self.pid, "request_id": "load-en"})
        self.svc.sign_device("SA-EN-1",
                             {"device_id": "SA-WC-N1", "at_min": 95,
                              "plan_id": self.pid, "request_id": "sign-en"})
        closed = self.svc.close_device_return(
            "SA-WC-N1", {"at_min": 95, "plan_id": self.pid,
                         "request_id": "close-n1"})
        self.assertTrue(closed["return_on_time"])
        self.assertEqual(closed["device"]["status"], "returned")
        # Closing again is a terminal conflict.
        with self.assertRaises(EventError) as ctx:
            self.svc.close_device_return("SA-WC-N1",
                                         {"at_min": 96,
                                          "request_id": "close-again"})
        self.assertEqual(ctx.exception.code, "device_already_closed")

    def test_withdraw_open_request_and_then_plan_excludes_it(self):
        self.svc.withdraw_equipment_request(
            "SA-REQ-W", {"at_min": 5, "request_id": "withdraw-w"})
        req = self.svc.get_equipment_request("SA-REQ-W")["request"]
        self.assertEqual(req["status"], "withdrawn")
        # Withdrawing twice / after pickup is refused.
        with self.assertRaises(EventError) as ctx:
            self.svc.withdraw_equipment_request(
                "SA-REQ-W", {"at_min": 6, "request_id": "withdraw-w-2"})
        self.assertEqual(ctx.exception.code, "request_not_open")
        # While the original manifest is still the latest one, a pickup against
        # the withdrawn request is refused by the request-state guard.
        with self.assertRaises(EventError) as ctx:
            self.svc.pickup_request("SA-REQ-W",
                                    {"at_min": 50, "plan_id": self.pid,
                                     "request_id": "pickup-withdrawn"})
        self.assertEqual(ctx.exception.code, "request_not_open")
        # A replan afterwards drops the request entirely.
        plan2 = self.svc.create_equipment_plan({"at_min": 5})
        row = row_by_id(plan2["requests"], "SA-REQ-W", "request_id")
        self.assertFalse(row["supported"])
        self.assertEqual(row["reason"], "withdrawn")
        # The old manifest can no longer drive the withdrawn pickup either.
        with self.assertRaises(EventError) as ctx:
            self.svc.pickup_request("SA-REQ-W",
                                    {"at_min": 51, "plan_id": self.pid,
                                     "request_id": "pickup-withdrawn-stale"})
        self.assertEqual(ctx.exception.code, "plan_superseded")


class OverdueCheckpointTests(unittest.TestCase):
    def test_overdue_handback_flags_device_and_unblocks_after_actual_return(self):
        svc = fresh()
        svc.register_shuttle({"id": "O-OUT", "origin_id": "north",
                               "destination_id": "east", "depart_min": 10,
                               "arrive_min": 20, "capacity": 1})
        svc.register_shuttle({"id": "O-BACK", "origin_id": "east",
                               "destination_id": "north", "depart_min": 60,
                               "arrive_min": 70, "capacity": 1})
        svc.register_device({"id": "O-D1", "category": "c",
                            "lender_station_id": "north", "deadline_min": 200})
        svc.create_equipment_request(
            {"id": "O-R1", "station_id": "east", "start_min": 30, "end_min": 50,
             "requirements": [{"category": "c", "count": 1}]})
        p1 = svc.create_equipment_plan({"at_min": 0})
        svc.load_device("O-OUT",
                        {"device_id": "O-D1", "at_min": 10, "plan_id": p1["id"],
                         "request_id": "o-load"})
        svc.sign_device("O-OUT",
                        {"device_id": "O-D1", "at_min": 20, "plan_id": p1["id"],
                         "request_id": "o-sign"})
        svc.pickup_request("O-R1",
                          {"at_min": 30, "plan_id": p1["id"],
                           "request_id": "o-pickup"})
        # Clock reaches the use end (50) and beyond without hand-back.
        p2 = svc.create_equipment_plan({"at_min": 55})
        row = row_by_id(p2["devices"], "O-D1", "device_id")
        self.assertTrue(row["checkpoint_overdue"])
        self.assertIn("use_end_reached_not_handed_back", row["notes"])
        # The device still cannot be loaded onto the return bus while on loan.
        with self.assertRaises(EventError) as ctx:
            svc.load_device("O-BACK",
                            {"device_id": "O-D1", "at_min": 55,
                             "plan_id": p2["id"], "request_id": "o-too-early"})
        self.assertEqual(ctx.exception.code, "device_on_loan")
        # Actual (late) hand-back at 55 puts the device back in the pool.
        svc.handback_request("O-R1",
                             {"at_min": 55, "plan_id": p2["id"],
                              "request_id": "o-handback"})
        p3 = svc.create_equipment_plan({"at_min": 55})
        row3 = row_by_id(p3["devices"], "O-D1", "device_id")
        self.assertFalse(row3["checkpoint_overdue"])
        self.assertEqual(row3["return_status"], "on_time")
        self.assertEqual([r["trip_id"] for r in row3["route"]], ["O-BACK"])


class IdempotencyConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        build_late_world(self.svc, "IDM")
        self.plan = self.svc.create_equipment_plan({"at_min": 300})

    def test_retry_returns_first_handoff_and_drift_is_rejected(self):
        body = {"device_id": "IDM-WC1", "at_min": 310,
                "plan_id": self.plan["id"], "request_id": "same-key"}
        first = self.svc.load_device("IDM-NW-1", body)
        self.assertFalse(first["replayed"])
        again = self.svc.load_device("IDM-NW-1", dict(body))
        self.assertTrue(again["replayed"])
        self.assertEqual(again["handoff"]["id"], first["handoff"]["id"])
        # Clock has moved? Not yet (only this call at 310); move it forward
        # with a plan, then retry the OLD body at its original minute: replay
        # is recognized before the clock check.
        self.svc.create_equipment_plan({"at_min": 320})
        later = self.svc.load_device("IDM-NW-1", dict(body))
        self.assertTrue(later["replayed"])
        self.assertEqual(later["handoff"]["id"], first["handoff"]["id"])
        drifted = dict(body, at_min=311)
        with self.assertRaises(EventError) as ctx:
            self.svc.load_device("IDM-NW-1", drifted)
        self.assertEqual(ctx.exception.code, "request_id_reused")
        handoffs = self.svc.list_handoffs(action="load")["handoffs"]
        self.assertEqual(len(handoffs), 1)

    def test_concurrent_same_request_id_exactly_once(self):
        body = {"device_id": "IDM-WC1", "at_min": 310,
                "plan_id": self.plan["id"], "request_id": "concurrent-key"}
        errors = []
        results = []

        def run():
            try:
                results.append(self.svc.load_device("IDM-NW-1", dict(body)))
            except EventError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=run) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 10)
        unique_ho = {r["handoff"]["id"] for r in results}
        self.assertEqual(len(unique_ho), 1)
        self.assertEqual(sum(1 for r in results if not r["replayed"]), 1)
        self.assertEqual(sum(1 for r in results if r["replayed"]), 9)
        ho_records = [h for h in self.svc.list_handoffs()["handoffs"]
                      if h.get("client_request_id") == "concurrent-key"]
        self.assertEqual(len(ho_records), 1)
        dev = self.svc.get_device("IDM-WC1")["device"]
        self.assertEqual(dev["status"], "in_transit")
        self.assertEqual(dev["leg"]["trip_id"], "IDM-NW-1")


class StaleManifestTests(unittest.TestCase):
    def test_old_manifest_cannot_run_revoked_step(self):
        svc = fresh()
        svc.register_shuttle({"id": "T-OUT", "origin_id": "north",
                              "destination_id": "east", "depart_min": 10,
                              "arrive_min": 20, "capacity": 1})
        svc.register_shuttle({"id": "T-BACK", "origin_id": "east",
                              "destination_id": "north", "depart_min": 60,
                              "arrive_min": 70, "capacity": 1})
        svc.register_device({"id": "D1", "category": "c",
                            "lender_station_id": "north", "deadline_min": 200})
        svc.create_equipment_request(
            {"id": "R1", "station_id": "east", "start_min": 30, "end_min": 50,
             "requirements": [{"category": "c", "count": 1}]})
        p1 = svc.create_equipment_plan({"at_min": 0})
        self.assertEqual(row_by_id(p1["requests"], "R1", "request_id")["device_ids"],
                         ["D1"])
        svc.withdraw_equipment_request("R1", {"at_min": 1, "request_id": "w1"})
        p2 = svc.create_equipment_plan({"at_min": 1})
        self.assertNotEqual(p1["id"], p2["id"])
        # The old manifest still knows the load, but the newest manifest no
        # longer schedules it -> stale conflict.
        with self.assertRaises(EventError) as ctx:
            svc.load_device("T-OUT",
                            {"device_id": "D1", "at_min": 10,
                             "plan_id": p1["id"], "request_id": "stale-load"})
        self.assertEqual(ctx.exception.code, "plan_superseded")
        # The current manifest has no such assignment either.
        self.assertIsNone(next(
            (vm for vm in p2["vehicle_manifests"] if vm["trip_id"] == "T-OUT"
             and any(i["device_id"] == "D1" for i in vm["items"])), None))


class LateSignCascadeTests(unittest.TestCase):
    def test_late_sign_holds_pickup_then_replan_routes_late_return(self):
        svc = fresh()
        world = build_late_world(svc)
        did, rid = world["device"], world["request"]
        p1 = svc.create_equipment_plan({"at_min": 300})
        self.assertEqual(row_by_id(p1["devices"], did, "device_id")["return_status"],
                         "on_time")
        self.assertEqual(row_by_id(p1["devices"], did, "device_id")["planned_back_min"],
                         410)

        svc.load_device("LB-NW-1",
                        {"device_id": did, "at_min": 310, "plan_id": p1["id"],
                         "request_id": "c-load-a"})
        # Replan at 328: the 320 arrival is reached but unsigned.
        p2 = svc.create_equipment_plan({"at_min": 328})
        dev2 = row_by_id(p2["devices"], did, "device_id")
        self.assertTrue(dev2["checkpoint_overdue"])
        self.assertEqual([r["trip_id"] for r in dev2["route"]],
                         ["LB-WE-2", "LB-EW-1", "LB-WN-1"])
        req2 = row_by_id(p2["requests"], rid, "request_id")
        self.assertTrue(req2["supported"])
        self.assertEqual(req2["planned_pickup_min"], 360)
        self.assertTrue(req2["late_pickup"])
        # Old plan's missed connection is revoked.
        with self.assertRaises(EventError) as ctx:
            svc.load_device("LB-WE-1",
                            {"device_id": did, "at_min": 329,
                             "plan_id": p1["id"]})
        self.assertEqual(ctx.exception.code, "plan_superseded")
        # Late destination sign (10 minutes after planned arrival).
        sign = svc.sign_device("LB-NW-1",
                               {"device_id": did, "at_min": 330,
                                "plan_id": p2["id"], "request_id": "c-sign-a"})
        self.assertEqual(sign["handoff"]["detail"]["late_minutes"], 10)
        # The originally scheduled pickup at 340 still cannot happen: the
        # recovery bus has not delivered the device to the request station.
        with self.assertRaises(EventError) as ctx:
            svc.pickup_request(rid, {"at_min": 340, "plan_id": p2["id"]})
        self.assertEqual(ctx.exception.code, "pickup_not_ready")
        # Drive the recovery outbound, then the late whole-set pickup.
        svc.load_device("LB-WE-2",
                        {"device_id": did, "at_min": 350, "plan_id": p2["id"],
                         "request_id": "c-load-b2"})
        svc.sign_device("LB-WE-2",
                        {"device_id": did, "at_min": 360, "plan_id": p2["id"],
                         "request_id": "c-sign-b2"})
        pickup = svc.pickup_request(rid,
                                    {"at_min": 360, "plan_id": p2["id"],
                                     "request_id": "c-pickup"})
        self.assertEqual(pickup["handoff"]["detail"]["late_minutes"], 20)
        # Hand back late at 390 (window ended 380), missing the original
        # return bus that departed 385.
        svc.handback_request(rid,
                             {"at_min": 390, "plan_id": p2["id"],
                              "request_id": "c-handback"})
        p3 = svc.create_equipment_plan({"at_min": 390})
        dev3 = row_by_id(p3["devices"], did, "device_id")
        self.assertEqual(dev3["return_status"], "late")
        self.assertEqual(dev3["planned_back_min"], 425)
        self.assertEqual(dev3["deadline_slack"], -5)
        self.assertEqual([r["trip_id"] for r in dev3["route"]],
                         ["LB-EW-2", "LB-WN-2"])
        self.assertEqual(p3["summary"]["late_returns"], 1)
        # Execute the late return and close; the lender records lateness.
        svc.load_device("LB-EW-2",
                        {"device_id": did, "at_min": 400, "plan_id": p3["id"],
                         "request_id": "c-r1"})
        svc.sign_device("LB-EW-2",
                       {"device_id": did, "at_min": 410, "plan_id": p3["id"],
                        "request_id": "c-r1s"})
        svc.load_device("LB-WN-2",
                        {"device_id": did, "at_min": 415, "plan_id": p3["id"],
                         "request_id": "c-r2"})
        svc.sign_device("LB-WN-2",
                       {"device_id": did, "at_min": 425, "plan_id": p3["id"],
                        "request_id": "c-r2s"})
        close = svc.close_device_return(
            did, {"at_min": 425, "plan_id": p3["id"], "request_id": "c-close"})
        self.assertFalse(close["return_on_time"])
        self.assertEqual(close["device"]["status"], "returned")


class JournalRestartTests(unittest.TestCase):
    def test_state_rebuilds_and_handoff_replay_continues(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "equip-journal.jsonl")
            svc = fresh(path)
            svc.register_shuttle({"id": "J-OUT", "origin_id": "north",
                                  "destination_id": "east", "depart_min": 10,
                                  "arrive_min": 20, "capacity": 1})
            svc.register_shuttle({"id": "J-BACK", "origin_id": "east",
                                  "destination_id": "north", "depart_min": 60,
                                  "arrive_min": 70, "capacity": 1})
            svc.register_device({"id": "J-D1", "category": "c",
                                 "lender_station_id": "north",
                                 "deadline_min": 100})
            svc.create_equipment_request(
                {"id": "J-R1", "station_id": "east", "start_min": 30,
                 "end_min": 50,
                 "requirements": [{"category": "c", "count": 1}]})
            plan = svc.create_equipment_plan({"at_min": 0})
            pid = plan["id"]
            svc.load_device("J-OUT",
                            {"device_id": "J-D1", "at_min": 10,
                             "plan_id": pid, "request_id": "j-load"})

            # Restart from the journal: live state and the manifest rebuild.
            reopened = EventService(path)
            self.assertEqual(reopened.equipment_clock()["clock_min"], 10)
            rebuilt_plan = reopened.get_equipment_plan(pid)["plan"]
            self.assertEqual(rebuilt_plan["id"], pid)
            dev = reopened.get_device("J-D1")["device"]
            self.assertEqual(dev["status"], "in_transit")
            self.assertEqual(dev["leg"]["trip_id"], "J-OUT")
            self.assertEqual(len(reopened.list_handoffs()["handoffs"]), 1)

            # The successful load retried after restart is a replay, not a
            # second transition.
            replay = reopened.load_device(
                "J-OUT",
                {"device_id": "J-D1", "at_min": 10, "plan_id": pid,
                 "request_id": "j-load"})
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["handoff"]["id"], "ho-0003")
            self.assertEqual(len(reopened.list_handoffs()["handoffs"]), 1)

            # Continue the remaining flow on the rebuilt service.
            reopened.sign_device("J-OUT",
                                 {"device_id": "J-D1", "at_min": 20,
                                  "plan_id": pid, "request_id": "j-sign-out"})
            reopened.pickup_request("J-R1",
                                    {"at_min": 30, "plan_id": pid,
                                     "request_id": "j-pickup"})
            reopened.handback_request("J-R1",
                                      {"at_min": 50, "plan_id": pid,
                                       "request_id": "j-handback"})
            reopened.load_device("J-BACK",
                                 {"device_id": "J-D1", "at_min": 60,
                                  "plan_id": pid, "request_id": "j-load-back"})
            reopened.sign_device("J-BACK",
                                 {"device_id": "J-D1", "at_min": 70,
                                  "plan_id": pid, "request_id": "j-sign-back"})
            closed = reopened.close_device_return(
                "J-D1", {"at_min": 70, "plan_id": pid,
                         "request_id": "j-close"})
            self.assertTrue(closed["return_on_time"])
            self.assertEqual(closed["device"]["status"], "returned")

            # A second restart still answers the original replay.
            third = EventService(path)
            again = third.close_device_return(
                "J-D1", {"at_min": 70, "plan_id": pid, "request_id": "j-close"})
            self.assertTrue(again["replayed"])
            self.assertEqual(again["handoff"]["id"], closed["handoff"]["id"])


class EquipmentHttpTests(unittest.TestCase):
    def test_http_end_to_end_with_replay(self):
        server, service = build_server("127.0.0.1", 0)
        seed(service, SCENARIO)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://%s:%d" % server.server_address

        def call(method, path, body=None):
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(
                base + path, data=data, method=method,
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode())

        try:
            status, trip = call("POST", "/equipment/shuttles", {
                "id": "H-T1", "origin_id": "north", "destination_id": "east",
                "depart_min": 10, "arrive_min": 20, "capacity": 1})
            self.assertEqual(status, 201, trip)
            status, back = call("POST", "/equipment/shuttles", {
                "id": "H-BACK", "origin_id": "east", "destination_id": "north",
                "depart_min": 60, "arrive_min": 70, "capacity": 1})
            self.assertEqual(status, 201, back)
            status, dev = call("POST", "/equipment/devices", {
                "id": "H-D1", "category": "wheelchair",
                "lender_station_id": "north", "deadline_min": 100})
            self.assertEqual(status, 201, dev)
            status, req = call("POST", "/equipment/requests", {
                "id": "H-R1", "station_id": "east", "start_min": 30,
                "end_min": 50,
                "requirements": [{"category": "wheelchair", "count": 1}]})
            self.assertEqual(status, 201, req)
            status, plan = call("POST", "/equipment/plans", {"at_min": 0})
            self.assertEqual(status, 201, plan)
            self.assertEqual(plan["summary"]["supported_requests"], 1)
            pid = plan["id"]
            status, loaded = call("POST", "/equipment/trips/H-T1/load", {
                "device_id": "H-D1", "at_min": 10, "plan_id": pid,
                "request_id": "http-load-1"})
            self.assertEqual(status, 201, loaded)
            status, replay = call("POST", "/equipment/trips/H-T1/load", {
                "device_id": "H-D1", "at_min": 10, "plan_id": pid,
                "request_id": "http-load-1"})
            self.assertEqual(status, 200, replay)
            self.assertTrue(replay["replayed"])
            status, clock = call("GET", "/equipment/clock")
            self.assertEqual(status, 200)
            self.assertEqual(clock["clock_min"], 10)
            status, overview = call("GET", "/equipment/overview")
            self.assertEqual(status, 200)
            self.assertEqual(overview["counts"]["devices"], 1)
            status, handoffs = call("GET", "/equipment/handoffs?action=load")
            self.assertEqual(status, 200)
            self.assertEqual(len(handoffs["handoffs"]), 1)
            # Sign before arrival is a 409 over HTTP.
            status, err = call("POST", "/equipment/trips/H-T1/sign", {
                "device_id": "H-D1", "at_min": 15, "plan_id": pid})
            self.assertEqual(status, 409)
            self.assertEqual(err["error"]["code"], "sign_before_arrival")
            status, missing = call("GET", "/equipment/plans/ep-9999")
            self.assertEqual(status, 404)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
