"""In-memory state, slot accounting and durable event journal."""
from __future__ import annotations

import copy
import json
import os
import threading
from typing import Any, Optional

from .domain import EventError, intervals_overlap


STATIONS = "stations"
CHALLENGES = "challenges"
PARTICIPANTS = "participants"
CARDS = "cards"
RESERVATIONS = "reservations"
VISITS = "visits"
RESULTS = "results"
REVISIONS = "revisions"
SNAPSHOTS = "snapshots"
OFFLINE = "offline_reports"
SUBSIDY_RULES = "subsidy_rules"
SETTLEMENTS = "settlements"
PAYMENTS = "payments"
REQUESTS = "request_log"
EQUIPMENT = "equipment"
SHUTTLES = "shuttles"
EQUIP_REQUESTS = "equip_requests"
EQUIP_PLANS = "equip_plans"
EQUIP_HANDOFFS = "equip_handoffs"
EQUIP_CLOCKS = "equip_clocks"
TERMINALS = "terminals"
ROSTER_BATCHES = "roster_batches"
ROSTER_SNAPSHOTS = "roster_snapshots"

PREFIX = {
    STATIONS: "st",
    CHALLENGES: "ch",
    PARTICIPANTS: "pa",
    CARDS: "cd",
    RESERVATIONS: "rs",
    VISITS: "vi",
    RESULTS: "re",
    REVISIONS: "rv",
    SUBSIDY_RULES: "sr",
    SETTLEMENTS: "stle",
    PAYMENTS: "pm",
    REQUESTS: "rq",
    EQUIPMENT: "eq",
    SHUTTLES: "sh",
    EQUIP_REQUESTS: "er",
    EQUIP_PLANS: "ep",
    EQUIP_HANDOFFS: "ho",
    EQUIP_CLOCKS: "ecl",
    TERMINALS: "tm",
    ROSTER_BATCHES: "rb",
    ROSTER_SNAPSHOTS: "rsn",
}


class Store:
    """Single-process store; mutating methods run under the service lock."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path
        self.events: list = []
        self.challenges: dict = {}
        self.stations: dict = {}
        self.participants: dict = {}
        self.cards: dict = {}
        self.reservations: dict = {}
        self.visits: dict = {}
        self.results: dict = {}
        self.revisions: dict = {}
        self.snapshots: dict = {}
        self.offline_reports: dict = {}
        self.subsidy_rules: dict = {}
        self.settlements: dict = {}
        self.payments: dict = {}
        self.request_log: dict = {}
        self.equipment: dict = {}
        self.shuttles: dict = {}
        self.equip_requests: dict = {}
        self.equip_plans: dict = {}
        self.equip_handoffs: dict = {}
        self.equip_clocks: dict = {}
        self.terminals: dict = {}
        self.roster_batches: dict = {}
        self.roster_snapshots: dict = {}
        self.seq = 0
        self._io = threading.Lock()
        if path:
            self._load()

    # ------------------------------------------------------------------ ids
    def next_id(self, kind: str) -> str:
        self.seq += 1
        return PREFIX[kind] + "-" + format(self.seq, "04d")

    def collections(self) -> dict:
        return {
            STATIONS: self.stations,
            CHALLENGES: self.challenges,
            PARTICIPANTS: self.participants,
            CARDS: self.cards,
            RESERVATIONS: self.reservations,
            VISITS: self.visits,
            RESULTS: self.results,
            REVISIONS: self.revisions,
            SNAPSHOTS: self.snapshots,
            OFFLINE: self.offline_reports,
            SUBSIDY_RULES: self.subsidy_rules,
            SETTLEMENTS: self.settlements,
            PAYMENTS: self.payments,
            REQUESTS: self.request_log,
            EQUIPMENT: self.equipment,
            SHUTTLES: self.shuttles,
            EQUIP_REQUESTS: self.equip_requests,
            EQUIP_PLANS: self.equip_plans,
            EQUIP_HANDOFFS: self.equip_handoffs,
            EQUIP_CLOCKS: self.equip_clocks,
            TERMINALS: self.terminals,
            ROSTER_BATCHES: self.roster_batches,
            ROSTER_SNAPSHOTS: self.roster_snapshots,
        }

    # -------------------------------------------------------------- allocation
    def capacity(self, station: dict, segment_name: str) -> int:
        for seg in station.get("segments", []):
            if seg["name"] == segment_name:
                return seg["capacity"]
        raise EventError("unknown_segment", "station " + station["id"]
                         + " has no segment " + segment_name, 409)

    def occupants(self, station_id: str, segment_name: str,
                  start: Optional[int] = None, end: Optional[int] = None,
                  exclude_visit: Optional[str] = None) -> list:
        """Reservations holding capacity; touching endpoints do not conflict."""
        found = []
        for res in self.reservations.values():
            if res["station_id"] != station_id or res["segment"] != segment_name:
                continue
            if res["status"] == "released":
                continue
            if exclude_visit is not None and res.get("visit_id") == exclude_visit:
                continue
            if start is not None and end is not None:
                if not intervals_overlap(start, end, res["start_min"], res["end_min"]):
                    continue
            found.append(res)
        return found

    def free_seats(self, station: dict, segment_name: str, start: int, end: int,
                   exclude_visit: Optional[str] = None) -> int:
        return self.capacity(station, segment_name) - len(
            self.occupants(station["id"], segment_name, start, end, exclude_visit))

    def find_free_start(self, station: dict, segment_name: str, duration: int,
                        earliest: int, latest: int, participant_id: str,
                        exclude_visit: Optional[str] = None) -> Optional[int]:
        """Earliest start >= earliest with a free seat and no personal clash."""
        cap = self.capacity(station, segment_name)
        t = earliest
        while t + duration <= latest:
            live = self.occupants(station["id"], segment_name, t, t + duration,
                                  exclude_visit)
            personal = [r for r in live if r["participant_id"] == participant_id]
            if personal:
                t = max(r["end_min"] for r in personal)
                continue
            if cap - len(live) > 0:
                return t
            t += 1
        return None

    # ------------------------------------------------------------------ writes
    def append(self, kind: str, record: dict) -> dict:
        """Append an event, project it into live state, persist durably."""
        entry = {"seq": len(self.events) + 1, "kind": kind,
                 "record": copy.deepcopy(record)}
        self.events.append(entry)
        self._apply(entry)
        if self.path:
            self._append_disk(entry)
        return copy.deepcopy(record)

    def _apply(self, entry: dict) -> None:
        collection = self.collections()[entry["kind"]]
        collection[entry["record"]["id"]] = copy.deepcopy(entry["record"])

    def _append_disk(self, entry: dict) -> None:
        with self._io:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False,
                                        sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                entry = json.loads(line)
                self.events.append(entry)
                self._apply(entry)
        # Never reissue an identifier that the journal already contains.
        highest = 0
        for collection in self.collections().values():
            for ident in collection:
                tail = ident.rsplit("-", 1)[-1]
                if tail.isdigit():
                    highest = max(highest, int(tail))
        self.seq = max(highest, len(self.events))
