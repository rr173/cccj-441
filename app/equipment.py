"""Equipment allocation manifest (设备调配单) service.

This mixin adds the borrowed-accessibility-device domain to the existing
event-sourced backend:

* material officers register lending stations (existing station ids),
  portable devices (category + lender + return deadline) and fixed shuttle
  legs (origin/destination/depart/arrive/capacity);
* small stations submit whole-set use-requests with half-open windows;
* ``POST /equipment/plans`` runs the pure lexicographic planner in
  :mod:`app.equip_plan` and stores an immutable manifest version;
* operational confirmations (load at departure, destination sign at/after
  planned arrival, whole-set pickup at start, station hand-back at/after end,
  lender close-out) are serialized by the service lock, journaled, and support
  client ``request_id`` exactly-once replays;
* every activity moves one monotonic integer clock forward only.

Already departed legs/seats and already picked-up devices are locked facts;
later plans rebuild around them and never reassign them.  A stale manifest
cannot execute a step that the newest manifest removed or changed.
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Optional

from . import domain as d
from .domain import EventError
from .equip_plan import (DEVICE_AT_LENDER, DEVICE_AT_STATION, DEVICE_IN_TRANSIT,
                         DEVICE_ON_LOAN, DEVICE_RETURNED, REQ_HANDED_BACK,
                         REQ_OPEN, REQ_PICKED_UP, REQ_WITHDRAWN,
                         build_manifest)
from .store import (EQUIP_CLOCKS, EQUIP_HANDOFFS, EQUIP_PLANS, EQUIP_REQUESTS,
                    EQUIPMENT, SHUTTLES)

CLOCK_ID = "equipment-clock"
HANDOFF_KIND = "equip_handoff"

# Device phases used on the current projection record.
PHASE_REGISTERED = "registered"
PHASE_OUTBOUND = "outbound"
PHASE_OUTBOUND_TRANSFER = "outbound_transfer"
PHASE_OUTBOUND_ARRIVED = "outbound_arrived"
PHASE_IN_USE = "in_use"
PHASE_HANDED_BACK = "use_handed_back"
PHASE_RETURN = "return"
PHASE_RETURN_TRANSFER = "return_transfer"
PHASE_RETURNED_ARRIVED = "returned_arrived"
PHASE_CLOSED = "closed"


def fingerprint(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class EquipmentMixin:
    """Equipment registration, planning and handoff operations."""

    # ------------------------------------------------------------- clock
    def equipment_clock(self) -> dict:
        with self.lock:
            return {"clock_min": self._clock_min()}

    def _clock_min(self) -> int:
        record = self.store.equip_clocks.get(CLOCK_ID)
        return int(record["clock_min"]) if record else 0

    def _check_clock(self, at_min: int) -> None:
        current = self._clock_min()
        if at_min < current:
            raise EventError(
                "clock_backwards",
                "the activity clock only moves forward: current minute %d, "
                "received %d" % (current, at_min), 409)

    def _commit_clock(self, at_min: int) -> None:
        if at_min > self._clock_min():
            self._record(EQUIP_CLOCKS, {"id": CLOCK_ID, "clock_min": at_min})

    # ------------------------------------------------------- registration
    def register_shuttle(self, data: dict) -> dict:
        trip_id = d.as_id(d.need(data, "id"), "id")
        with self.lock:
            if trip_id in self.store.shuttles:
                raise EventError("shuttle_exists",
                                 "shuttle already exists: " + trip_id, 409)
            trip = self._build_shuttle(trip_id, data)
            self._record(SHUTTLES, trip)
            return copy.deepcopy(trip)

    def _build_shuttle(self, trip_id: str, data: dict) -> dict:
        origin = d.as_id(d.need(data, "origin_id"), "origin_id")
        destination = d.as_id(d.need(data, "destination_id"),
                               "destination_id")
        self._station_ref(origin)
        self._station_ref(destination)
        if origin == destination:
            raise EventError("invalid_field",
                             "shuttle origin and destination must differ", 422)
        depart = d.as_int(d.need(data, "depart_min"), "depart_min", 0)
        arrive = d.as_int(d.need(data, "arrive_min"), "arrive_min", 0)
        if arrive <= depart:
            raise EventError("invalid_field",
                             "arrive_min must be greater than depart_min", 422)
        capacity = d.as_int(d.need(data, "capacity"), "capacity", 1)
        note = data.get("note", "")
        if not isinstance(note, str):
            raise EventError("invalid_field", "note must be a string", 422)
        return {
            "id": trip_id,
            "origin_id": origin,
            "destination_id": destination,
            "depart_min": depart,
            "arrive_min": arrive,
            "capacity": capacity,
            "note": note,
        }

    def list_shuttles(self) -> dict:
        with self.lock:
            rows = sorted((copy.deepcopy(t) for t in self.store.shuttles.values()),
                          key=lambda t: (t["depart_min"], t["arrive_min"],
                                         t["id"]))
            return {"shuttles": rows}

    def get_shuttle(self, trip_id: str) -> dict:
        with self.lock:
            return {"shuttle": self._shuttle(trip_id)}

    def _shuttle(self, trip_id: str) -> dict:
        record = self.store.shuttles.get(trip_id)
        if not record:
            raise EventError("shuttle_not_found",
                             "no shuttle " + trip_id, 404)
        return copy.deepcopy(record)

    def register_device(self, data: dict) -> dict:
        device_id = d.as_id(d.need(data, "id"), "id")
        with self.lock:
            if device_id in self.store.equipment:
                raise EventError("device_exists",
                                 "device already registered: " + device_id, 409)
            device = self._build_device(device_id, data)
            self._record(EQUIPMENT, device)
            return copy.deepcopy(device)

    def _build_device(self, device_id: str, data: dict) -> dict:
        category = d.as_id(d.need(data, "category"), "category")
        lender = d.as_id(d.need(data, "lender_station_id"),
                         "lender_station_id")
        self._station_ref(lender)
        deadline = d.as_int(d.need(data, "deadline_min"), "deadline_min", 0)
        registered = data.get("registered_at_min")
        if registered is None:
            registered = self._clock_min()
        registered = d.as_int(registered, "registered_at_min", 0)
        return {
            "id": device_id,
            "category": category,
            "lender_station_id": lender,
            "deadline_min": deadline,
            "registered_at_min": registered,
            "status": DEVICE_AT_LENDER,
            "location_station_id": lender,
            "phase": PHASE_REGISTERED,
            "request_id": None,
            "leg": None,
            "arrived_at_min": None,
            "handed_back_at_min": None,
            "loaded_at_min": None,
            "closed_at_min": None,
            "use_start_min": None,
            "use_end_min": None,
        }

    def list_devices(self) -> dict:
        with self.lock:
            rows = sorted((copy.deepcopy(x) for x in self.store.equipment.values()),
                          key=lambda x: x["id"])
            return {"devices": rows}

    def get_device(self, device_id: str) -> dict:
        with self.lock:
            return {"device": self._device(device_id)}

    def _device(self, device_id: str) -> dict:
        record = self.store.equipment.get(device_id)
        if not record:
            raise EventError("device_not_found",
                             "no device " + device_id, 404)
        return copy.deepcopy(record)

    # ------------------------------------------------------------- requests
    def create_equipment_request(self, data: dict) -> dict:
        rid = d.as_id(d.need(data, "id"), "id")
        with self.lock:
            if rid in self.store.equip_requests:
                raise EventError("equipment_request_exists",
                                 "equipment request already exists: " + rid, 409)
            request = self._build_equipment_request(rid, data)
            self._record(EQUIP_REQUESTS, request)
            return copy.deepcopy(request)

    def _build_equipment_request(self, rid: str, data: dict) -> dict:
        station = d.as_id(d.need(data, "station_id"), "station_id")
        self._station_ref(station)
        start = d.as_int(d.need(data, "start_min"), "start_min", 0)
        end = d.as_int(d.need(data, "end_min"), "end_min", 0)
        if end <= start:
            raise EventError("invalid_field",
                             "end_min must be greater than start_min "
                             "(half-open [start, end))", 422)
        raw_items = d.need(data, "requirements")
        if not isinstance(raw_items, list) or not raw_items:
            raise EventError("invalid_field",
                             "requirements must be a non-empty list of "
                             "{category, count}", 422)
        requirements = []
        seen_categories = set()
        for item in raw_items:
            if not isinstance(item, dict):
                raise EventError("invalid_field",
                                 "requirements entries must be objects", 422)
            category = d.as_id(d.need(item, "category"),
                               "requirements.category")
            count = d.as_int(d.need(item, "count"),
                             "requirements.count", 1)
            if category in seen_categories:
                raise EventError("duplicate_category",
                                 "duplicate category in request: " + category,
                                 422)
            seen_categories.add(category)
            requirements.append({"category": category, "count": count})
        requirements.sort(key=lambda x: x["category"])
        return {
            "id": rid,
            "station_id": station,
            "start_min": start,
            "end_min": end,
            "requirements": requirements,
            "status": REQ_OPEN,
            "created_at_min": self._clock_min(),
            "withdrawn_at_min": None,
            "picked_up_at_min": None,
            "handed_back_at_min": None,
            "plan_id": None,
        }

    def list_equipment_requests(self) -> dict:
        with self.lock:
            rows = sorted((copy.deepcopy(r)
                           for r in self.store.equip_requests.values()),
                          key=lambda r: (r["start_min"], r["id"]))
            return {"requests": rows}

    def get_equipment_request(self, rid: str) -> dict:
        with self.lock:
            return {"request": self._equip_request(rid)}

    def _equip_request(self, rid: str) -> dict:
        record = self.store.equip_requests.get(rid)
        if not record:
            raise EventError("equipment_request_not_found",
                             "no equipment request " + rid, 404)
        return copy.deepcopy(record)

    def withdraw_equipment_request(self, rid: str, data: dict) -> dict:
        return self._handoff("withdraw", data,
                             lambda at_min: self._do_withdraw(rid, at_min))

    def _do_withdraw(self, rid: str, at_min: int) -> tuple[dict, dict]:
        req = self._equip_request(rid)
        if req["status"] != REQ_OPEN:
            raise EventError(
                "request_not_open",
                "request %s is %s; only an un-picked-up open request can be "
                "withdrawn" % (rid, req["status"]), 409)
        self._check_clock(at_min)
        req["status"] = REQ_WITHDRAWN
        req["withdrawn_at_min"] = at_min
        self._record(EQUIP_REQUESTS, req)
        payload = {"request_ref": rid, "trip_id": None, "device_ids": [],
                   "detail": {"at_min": at_min}}
        views = {"request": copy.deepcopy(req)}
        return payload, views

    # ------------------------------------------------------------- plans
    def create_equipment_plan(self, data: Optional[dict] = None) -> dict:
        data = data or {}
        with self.lock:
            at_min = data.get("at_min")
            if at_min is not None:
                at_min = d.as_int(at_min, "at_min", 0)
                self._check_clock(at_min)
                self._commit_clock(at_min)
            now = self._clock_min()
            snapshot = self._planning_snapshot(now)
            manifest = build_manifest(snapshot)
            plan_id = self.store.next_id(EQUIP_PLANS)
            prior = self._latest_plan_record()
            plan = {
                "id": plan_id,
                "version": len(self.store.equip_plans) + 1,
                "created_at_min": now,
                "clock_min": now,
                "supersedes": prior["id"] if prior else None,
                **manifest,
            }
            self._record(EQUIP_PLANS, plan)
            return copy.deepcopy(plan)

    def list_equipment_plans(self) -> dict:
        with self.lock:
            rows = sorted((copy.deepcopy(p) for p in self.store.equip_plans.values()),
                          key=lambda p: (p["version"], p["id"]))
            return {"plans": rows, "latest_plan_id":
                    self._latest_plan_id()}

    def get_equipment_plan(self, plan_id: str) -> dict:
        with self.lock:
            return {"plan": self._plan(plan_id)}

    def _plan(self, plan_id: str) -> dict:
        record = self.store.equip_plans.get(plan_id)
        if not record:
            raise EventError("plan_not_found",
                             "no equipment plan " + plan_id, 404)
        return copy.deepcopy(record)

    def _latest_plan_id(self) -> Optional[str]:
        latest = self._latest_plan_record()
        return latest["id"] if latest else None

    def _latest_plan_record(self) -> Optional[dict]:
        if not self.store.equip_plans:
            return None
        return max(self.store.equip_plans.values(),
                   key=lambda p: (int(p.get("version", 0)), p["id"]))

    def _planning_snapshot(self, now: int) -> dict:
        return {
            "now": now,
            "trips": [copy.deepcopy(t) for t in self.store.shuttles.values()],
            "stations": [copy.deepcopy(s) for s in self.store.stations.values()],
            "devices": [copy.deepcopy(x) for x in self.store.equipment.values()],
            "requests": [copy.deepcopy(r)
                         for r in self.store.equip_requests.values()],
            "handoffs": [copy.deepcopy(h)
                         for h in self.store.equip_handoffs.values()],
        }

    # ----------------------------------------------------------- handoffs
    def list_handoffs(self, action: Optional[str] = None) -> dict:
        with self.lock:
            rows = [copy.deepcopy(h)
                    for h in self.store.equip_handoffs.values()]
            if action:
                rows = [h for h in rows if h["action"] == action]
            rows.sort(key=lambda h: (int(h.get("seq", 0)), h["id"]))
            return {"handoffs": rows}

    def get_handoff(self, handoff_id: str) -> dict:
        with self.lock:
            record = self.store.equip_handoffs.get(handoff_id)
            if not record:
                raise EventError("handoff_not_found",
                                 "no handoff " + handoff_id, 404)
            return {"handoff": copy.deepcopy(record)}

    def load_device(self, trip_id: str, data: dict) -> dict:
        return self._handoff("load", data,
                             lambda at_min: self._do_load(trip_id, data, at_min))

    def sign_device(self, trip_id: str, data: dict) -> dict:
        return self._handoff("sign", data,
                             lambda at_min: self._do_sign(trip_id, data, at_min))

    def pickup_request(self, rid: str, data: dict) -> dict:
        return self._handoff("pickup", data,
                             lambda at_min: self._do_pickup(rid, data, at_min))

    def handback_request(self, rid: str, data: dict) -> dict:
        return self._handoff("handback", data,
                             lambda at_min: self._do_handback(rid, data, at_min))

    def close_device_return(self, device_id: str, data: dict) -> dict:
        return self._handoff("close_return", data,
                             lambda at_min: self._do_close(device_id, data, at_min))

    # ---- idempotent handoff wrapper -------------------------------------
    def _handoff(self, action: str, data: dict, transition) -> dict:
        request_id = data.get("request_id")
        if request_id is not None:
            request_id = d.as_id(request_id, "request_id")
        at_min = d.as_int(d.need(data, "at_min"), "at_min", 0)
        with self.lock:
            fp = fingerprint(data)
            # An exact retry of a completed handoff returns the first result
            # before any clock/state validation: the retried body carries the
            # original (possibly now-past) activity minute.
            if request_id is not None:
                prior = self._handoff_by_client_request(request_id)
                if prior is not None:
                    if prior.get("fingerprint") != fp:
                        raise EventError(
                            "request_id_reused",
                            "request id " + request_id + " was already used "
                            "with different parameters", 409)
                    return self._replay_response(prior)
                marker = self._find_marker(HANDOFF_KIND, request_id)
                if marker is not None and marker.get("record_kind") != EQUIP_HANDOFFS:
                    raise EventError(
                        "request_in_flight",
                        "request " + request_id + " was accepted before the "
                        "service stopped; retry once it completes", 409)
            self._check_clock(at_min)
            if request_id is not None:
                self._begin_request(HANDOFF_KIND, request_id, data)
            payload, views = transition(at_min)
            ho_id = self.store.next_id(EQUIP_HANDOFFS)
            handoff = {
                "id": ho_id,
                "action": action,
                "client_request_id": request_id,
                "fingerprint": fp if request_id is not None else None,
                "at_min": at_min,
                "seq": len(self.store.events) + 1,
                **payload,
            }
            self._record(EQUIP_HANDOFFS, handoff)
            if request_id is not None:
                self._finish_request(HANDOFF_KIND, request_id,
                                    EQUIP_HANDOFFS, ho_id)
            self._commit_clock(at_min)
            response = {"handoff": copy.deepcopy(handoff), "replayed": False}
            response.update(views)
            return response

    def _handoff_by_client_request(self, request_id: str) -> Optional[dict]:
        for ho in self.store.equip_handoffs.values():
            if ho.get("client_request_id") == request_id:
                return copy.deepcopy(ho)
        return None

    def _replay_response(self, ho: dict) -> dict:
        response = {"handoff": copy.deepcopy(ho), "replayed": True}
        response.update(self._views_for_handoff(ho))
        return response

    def _views_for_handoff(self, ho: dict) -> dict:
        views: dict[str, Any] = {}
        if ho.get("request_ref"):
            req = self.store.equip_requests.get(ho["request_ref"])
            if req:
                views["request"] = copy.deepcopy(req)
        device_ids = ho.get("device_ids") or []
        if len(device_ids) == 1:
            dev = self.store.equipment.get(device_ids[0])
            if dev:
                views["device"] = copy.deepcopy(dev)
        elif device_ids:
            views["devices"] = [copy.deepcopy(self.store.equipment[did])
                                for did in device_ids
                                if did in self.store.equipment]
        return views

    # ---- manifest cross-checks ------------------------------------------
    def _require_plan(self, data: dict) -> dict:
        plan_id = d.as_id(d.need(data, "plan_id"), "plan_id")
        return self._plan(plan_id)

    def _leg_item(self, plan: dict, trip_id: str,
                  device_id: str) -> Optional[dict]:
        for manifest in plan.get("vehicle_manifests", []):
            if manifest["trip_id"] != trip_id:
                continue
            for item in manifest["items"]:
                if item["device_id"] == device_id:
                    return item
        return None

    def _assert_step_still_current(self, plan: dict, action: str,
                                   trip_id: Optional[str],
                                   device_id: Optional[str],
                                   request_id: Optional[str] = None) -> None:
        """Reject a stale manifest step that the newest plan revoked/changed."""
        latest = self._latest_plan_record()
        if latest is None or plan["id"] == latest["id"]:
            return
        if action in ("load", "sign") and trip_id and device_id:
            current = self._leg_item(latest, trip_id, device_id)
            if current is None:
                raise EventError(
                    "plan_superseded",
                    "manifest %s was superseded by %s and no longer schedules "
                    "%s for device %s on shuttle %s; fetch the current manifest"
                    % (plan["id"], latest["id"], action, device_id, trip_id),
                    409)
        elif action in ("pickup", "handback") and request_id:
            row = next((r for r in latest.get("requests", [])
                         if r["request_id"] == request_id), None)
            old_row = next((r for r in plan.get("requests", [])
                            if r["request_id"] == request_id), None)
            old_devices = set(old_row.get("device_ids", [])) if old_row else set()
            new_devices = set(row.get("device_ids", [])) if row else set()
            if row is None or not row.get("supported") or old_devices != new_devices:
                raise EventError(
                    "plan_superseded",
                    "manifest %s was superseded by %s and the %s of request %s "
                    "changed; fetch the current manifest"
                    % (plan["id"], latest["id"], action, request_id), 409)

    # ---- load -----------------------------------------------------------
    def _do_load(self, trip_id: str, data: dict, at_min: int) -> tuple[dict, dict]:
        trip = self._shuttle(trip_id)
        device_id = d.as_id(d.need(data, "device_id"), "device_id")
        plan = self._require_plan(data)
        # Manifest membership and freshness are checked before physical state
        # so an old manifest driving a revoked step is reported as stale.
        item = self._leg_item(plan, trip_id, device_id)
        if item is None:
            raise EventError(
                "not_in_manifest",
                "manifest %s does not list device %s on shuttle %s"
                % (plan["id"], device_id, trip_id), 409)
        self._assert_step_still_current(plan, "load", trip_id, device_id)
        dev = self._device(device_id)
        if dev["status"] == DEVICE_RETURNED:
            raise EventError("device_returned",
                             "device %s has already completed return and left "
                             "active inventory" % device_id, 409)
        if dev["status"] == DEVICE_IN_TRANSIT:
            current = dev.get("leg") or {}
            raise EventError(
                "device_in_transit",
                "device %s is already loaded on shuttle %s; sign it at the "
                "destination before loading another leg"
                % (device_id, current.get("trip_id")), 409)
        if dev["status"] == DEVICE_ON_LOAN:
            raise EventError("device_on_loan",
                             "device %s is picked up under request %s and cannot "
                             "be loaded until the station hands it back"
                             % (device_id, dev.get("request_id")), 409)
        if dev.get("location_station_id") != trip["origin_id"]:
            raise EventError(
                "wrong_station",
                "device %s is at %s but shuttle %s departs from %s"
                % (device_id, dev.get("location_station_id"), trip_id,
                   trip["origin_id"]), 409)
        if at_min < trip["depart_min"]:
            raise EventError("before_departure",
                             "loading %s at minute %d is before the planned "
                             "departure %d" % (device_id, at_min,
                                               trip["depart_min"]), 409)
        onboard = [x for x in self.store.equipment.values()
                   if x["status"] == DEVICE_IN_TRANSIT
                   and (x.get("leg") or {}).get("trip_id") == trip_id]
        if len(onboard) >= int(trip["capacity"]):
            raise EventError("shuttle_capacity_full",
                             "shuttle %s capacity %d already occupied by loaded "
                             "devices" % (trip_id, trip["capacity"]), 409)

        direction = item.get("role", "return")
        if direction not in ("outbound", "return"):
            direction = "outbound"
        dev["status"] = DEVICE_IN_TRANSIT
        dev["location_station_id"] = trip["destination_id"]
        dev["phase"] = PHASE_OUTBOUND if direction == "outbound" else PHASE_RETURN
        dev["leg"] = {
            "trip_id": trip_id,
            "direction": direction,
            "from_station_id": trip["origin_id"],
            "to_station_id": trip["destination_id"],
            "depart_min": trip["depart_min"],
            "arrive_min": trip["arrive_min"],
            "loaded_at_min": at_min,
        }
        dev["loaded_at_min"] = at_min
        if item.get("request_id"):
            dev["request_id"] = item["request_id"]
        self._record(EQUIPMENT, dev)
        payload = {"trip_id": trip_id, "request_ref": dev.get("request_id"),
                   "device_ids": [device_id],
                   "detail": {"at_min": at_min,
                              "leg": copy.deepcopy(dev["leg"])}}
        return payload, {"device": copy.deepcopy(dev)}

    # ---- sign (destination receipt) ------------------------------------
    def _do_sign(self, trip_id: str, data: dict, at_min: int) -> tuple[dict, dict]:
        trip = self._shuttle(trip_id)
        device_id = d.as_id(d.need(data, "device_id"), "device_id")
        plan = self._require_plan(data)
        item = self._leg_item(plan, trip_id, device_id)
        if item is None:
            raise EventError(
                "not_in_manifest",
                "manifest %s does not list device %s on shuttle %s"
                % (plan["id"], device_id, trip_id), 409)
        self._assert_step_still_current(plan, "sign", trip_id, device_id)
        dev = self._device(device_id)
        leg = dev.get("leg")
        if dev["status"] != DEVICE_IN_TRANSIT or not leg \
                or leg.get("trip_id") != trip_id:
            raise EventError(
                "device_not_on_trip",
                "device %s is not currently in transit on shuttle %s"
                % (device_id, trip_id), 409)
        if at_min < int(leg["arrive_min"]):
            raise EventError(
                "sign_before_arrival",
                "destination receipt for %s at minute %d precedes the planned "
                "arrival %d of shuttle %s"
                % (device_id, at_min, leg["arrive_min"], trip_id), 409)

        direction = leg.get("direction", "return")
        rid = dev.get("request_id")
        dev["status"] = DEVICE_AT_STATION
        dev["location_station_id"] = leg["to_station_id"]
        dev["arrived_at_min"] = at_min
        dev["leg"] = None
        if direction == "outbound":
            req = self.store.equip_requests.get(rid) if rid else None
            if req and leg["to_station_id"] == req["station_id"]:
                dev["phase"] = PHASE_OUTBOUND_ARRIVED
            else:
                dev["phase"] = PHASE_OUTBOUND_TRANSFER
        else:
            if leg["to_station_id"] == dev["lender_station_id"]:
                dev["status"] = DEVICE_AT_LENDER
                dev["phase"] = PHASE_RETURNED_ARRIVED
            else:
                dev["phase"] = PHASE_RETURN_TRANSFER
        self._record(EQUIPMENT, dev)
        payload = {"trip_id": trip_id, "request_ref": rid,
                   "device_ids": [device_id],
                   "detail": {"at_min": at_min,
                              "planned_arrive_min": leg["arrive_min"],
                              "late_minutes": max(0, at_min - int(leg["arrive_min"])),
                              "station_id": dev["location_station_id"]}}
        return payload, {"device": copy.deepcopy(dev)}

    # ---- whole-set pickup ------------------------------------------------
    def _do_pickup(self, rid: str, data: dict, at_min: int) -> tuple[dict, dict]:
        req = self._equip_request(rid)
        plan = self._require_plan(data)
        row = next((r for r in plan.get("requests", [])
                    if r["request_id"] == rid), None)
        if row is None or not row.get("supported"):
            raise EventError("request_not_supported_in_plan",
                             "manifest %s does not support request %s"
                             % (plan["id"], rid), 409)
        self._assert_step_still_current(plan, "pickup", None, None, rid)
        if req["status"] != REQ_OPEN:
            raise EventError("request_not_open",
                             "request %s is %s; pickup only applies to an open "
                             "request" % (rid, req["status"]), 409)
        if at_min < int(req["start_min"]):
            raise EventError("before_use_start",
                             "pickup of request %s at minute %d is before its "
                             "use start %d"
                             % (rid, at_min, req["start_min"]), 409)
        expected_ids = list(row.get("device_ids", []))
        if not expected_ids:
            raise EventError("manifest_has_no_devices",
                             "manifest %s assigned no devices to request %s"
                             % (plan["id"], rid), 409)
        ready, blockers = self._pickup_readiness(req, expected_ids)
        if not ready:
            raise EventError(
                "pickup_not_ready",
                "the whole set for request %s cannot be picked up at minute "
                "%d: %s" % (rid, at_min, "; ".join(blockers)), 409)

        updated_devices = []
        for did in expected_ids:
            dev = self._device(did)
            dev["status"] = DEVICE_ON_LOAN
            dev["phase"] = PHASE_IN_USE
            dev["location_station_id"] = req["station_id"]
            dev["request_id"] = rid
            dev["use_start_min"] = int(req["start_min"])
            dev["use_end_min"] = int(req["end_min"])
            self._record(EQUIPMENT, dev)
            updated_devices = updated_devices or []
            updated_devices.append(copy.deepcopy(dev))
        req["status"] = REQ_PICKED_UP
        req["picked_up_at_min"] = at_min
        req["plan_id"] = plan["id"]
        self._record(EQUIP_REQUESTS, req)
        payload = {"request_ref": rid, "trip_id": None,
                   "device_ids": sorted(expected_ids),
                   "detail": {"at_min": at_min,
                              "planned_start_min": req["start_min"],
                              "late_minutes": max(0, at_min - int(req["start_min"]))}}
        views = {"request": copy.deepcopy(req), "devices": updated_devices}
        return payload, views

    def _pickup_readiness(self, req: dict,
                          expected_ids: list[str]) -> tuple[bool, list[str]]:
        blockers = []
        for did in sorted(expected_ids):
            dev = self.store.equipment.get(did)
            if dev is None:
                blockers.append("device %s missing" % did)
                continue
            if dev["status"] == DEVICE_RETURNED:
                blockers.append("%s already returned" % did)
            elif dev["status"] == DEVICE_IN_TRANSIT:
                leg = dev.get("leg") or {}
                blockers.append("%s still in transit on %s (unsigned)"
                                % (did, leg.get("trip_id")))
            elif dev["status"] == DEVICE_ON_LOAN:
                blockers.append("%s already on loan to %s"
                                % (did, dev.get("request_id")))
            elif dev["status"] != DEVICE_AT_STATION \
                    or dev.get("location_station_id") != req["station_id"] \
                    or dev.get("phase") != PHASE_OUTBOUND_ARRIVED:
                blockers.append("%s not signed in at %s (now %s/%s)"
                                % (did, req["station_id"],
                                   dev.get("location_station_id"),
                                   dev.get("phase")))
        return not blockers, blockers

    # ---- station hand-back (交回本站) ------------------------------------
    def _do_handback(self, rid: str, data: dict, at_min: int) -> tuple[dict, dict]:
        req = self._equip_request(rid)
        plan = self._require_plan(data)
        self._assert_step_still_current(plan, "handback", None, None, rid)
        if req["status"] != REQ_PICKED_UP:
            raise EventError("request_not_picked_up",
                             "request %s is %s; hand-back is only allowed after "
                             "whole-set pickup" % (rid, req["status"]), 409)
        if at_min < int(req["end_min"]):
            raise EventError("before_use_end",
                             "hand-back of request %s at minute %d is before the "
                             "use end %d (interval is half-open)"
                             % (rid, at_min, req["end_min"]), 409)
        bound = sorted(did for did, dev in self.store.equipment.items()
                       if dev.get("request_id") == rid
                       and dev["status"] == DEVICE_ON_LOAN)
        if not bound:
            raise EventError("no_loaned_devices",
                             "request %s has no devices currently on loan" % rid,
                             409)
        updated = []
        for did in bound:
            dev = self._device(did)
            dev["status"] = DEVICE_AT_STATION
            dev["phase"] = PHASE_HANDED_BACK
            dev["location_station_id"] = req["station_id"]
            dev["handed_back_at_min"] = at_min
            self._record(EQUIPMENT, dev)
            updated.append(copy.deepcopy(dev))
        req["status"] = REQ_HANDED_BACK
        req["handed_back_at_min"] = at_min
        self._record(EQUIP_REQUESTS, req)
        payload = {"request_ref": rid, "trip_id": None,
                   "device_ids": bound,
                   "detail": {"at_min": at_min, "planned_end_min": req["end_min"],
                              "late_minutes": max(0, at_min - int(req["end_min"]))}}
        views = {"request": copy.deepcopy(req), "devices": updated}
        return payload, views

    # ---- lender close-out (办结返还) -------------------------------------
    def _do_close(self, device_id: str, data: dict,
                  at_min: int) -> tuple[dict, dict]:
        dev = self._device(device_id)
        if dev["status"] == DEVICE_RETURNED:
            raise EventError("device_already_closed",
                             "device %s return was already closed" % device_id,
                             409)
        if dev["status"] != DEVICE_AT_LENDER:
            raise EventError("return_not_at_lender",
                             "device %s is %s at %s; the lender %s can only "
                             "close the return after the device is back and "
                             "handable at %s"
                             % (device_id, dev["status"],
                                dev.get("location_station_id"),
                                dev["lender_station_id"],
                                dev["lender_station_id"]), 409)
        if data.get("plan_id") is not None:
            self._require_plan(data)
        on_time = at_min <= int(dev["deadline_min"])
        dev["status"] = DEVICE_RETURNED
        dev["phase"] = PHASE_CLOSED
        dev["closed_at_min"] = at_min
        dev["location_station_id"] = dev["lender_station_id"]
        self._record(EQUIPMENT, dev)
        payload = {"request_ref": dev.get("request_id"), "trip_id": None,
                   "device_ids": [device_id],
                   "detail": {"at_min": at_min,
                              "deadline_min": int(dev["deadline_min"]),
                              "on_time": on_time,
                              "late_minutes": max(0, at_min
                                                  - int(dev["deadline_min"]))}}
        return payload, {"device": copy.deepcopy(dev),
                         "return_on_time": on_time}

    # ------------------------------------------------------------- overview
    def equipment_overview(self) -> dict:
        with self.lock:
            devices = [copy.deepcopy(d) for d in self.store.equipment.values()]
            requests = [copy.deepcopy(r)
                        for r in self.store.equip_requests.values()]
            status_counts: dict[str, int] = {}
            for dev in devices:
                status_counts[dev["status"]] = status_counts.get(dev["status"], 0) + 1
            latest = self._latest_plan_record()
            return {
                "clock_min": self._clock_min(),
                "counts": {
                    "shuttles": len(self.store.shuttles),
                    "devices": len(devices),
                    "requests": len(requests),
                    "plans": len(self.store.equip_plans),
                    "handoffs": len(self.store.equip_handoffs),
                },
                "device_status_counts": status_counts,
                "latest_plan_id": latest["id"] if latest else None,
                "devices": sorted(devices, key=lambda d: d["id"]),
                "requests": sorted(requests,
                                   key=lambda r: (r["start_min"], r["id"])),
            }

    def _station_ref(self, station_id: str) -> dict:
        station = self.store.stations.get(station_id)
        if not station:
            raise EventError("unknown_station",
                             "station does not exist (use an existing small-station "
                             "id): " + station_id, 422)
        return copy.deepcopy(station)
