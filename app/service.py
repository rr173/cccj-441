"""HTTP-independent event service: rules, admission, relocation, results."""
from __future__ import annotations

import copy
import os
import threading
from typing import Optional

from . import domain as d
from .domain import EventError
from .equipment import EquipmentMixin
from .finance import FinanceMixin
from .roster import RosterMixin
from .store import (CARDS, CHALLENGES, OFFLINE, PARTICIPANTS, RESERVATIONS,
                    RESULTS, REVISIONS, SNAPSHOTS, STATIONS, VISITS, Store)

SESSION_START = 0
SESSION_END = 1440


class EventService(FinanceMixin, EquipmentMixin, RosterMixin):
    def __init__(self, journal_path: Optional[str] = None,
                 reset_enabled: bool = False) -> None:
        self.store = Store(journal_path)
        self.lock = threading.RLock()
        self.reset_enabled = reset_enabled
        self._init_roster()

    # ------------------------------------------------------------------ helpers
    def _record(self, kind: str, record: dict) -> dict:
        return self.store.append(kind, record)

    def _stored(self, kind: str, ident: str, label: str) -> dict:
        record = self.store.collections()[kind].get(ident)
        if not record:
            raise EventError(label + "_not_found", "no " + label + " " + ident, 404)
        return copy.deepcopy(record)

    def _card(self, card_id: str) -> dict:
        return self._stored(CARDS, card_id, "card")

    def _participant(self, pid: str) -> dict:
        return self._stored(PARTICIPANTS, pid, "participant")

    def _challenge(self, cid: str) -> dict:
        return self._stored(CHALLENGES, cid, "challenge")

    def _station(self, sid: str) -> dict:
        return self._stored(STATIONS, sid, "station")

    def _visit(self, vid: str) -> dict:
        return self._stored(VISITS, vid, "visit")

    def _snapshot_for_card(self, card: dict) -> dict:
        return self._stored(SNAPSHOTS, card["challenge_snapshot_id"], "snapshot")

    # --------------------------------------------------------------- challenge
    def create_challenge(self, data: dict) -> dict:
        cid = d.as_id(d.need(data, "id"), "id")
        with self.lock:
            if cid in self.store.challenges:
                raise EventError("challenge_exists", "challenge already exists: " + cid, 409)
            self._record(CHALLENGES, self._build_challenge(cid, data))
            return self._challenge(cid)

    def patch_challenge(self, cid: str, data: dict) -> dict:
        with self.lock:
            merged = self._challenge(cid)
            for key in ("title", "equivalence", "scoring", "duration_min", "window"):
                if key in data:
                    merged[key] = data[key]
            self._record(CHALLENGES, self._build_challenge(cid, merged))
            return self._challenge(cid)

    def _build_challenge(self, cid: str, data: dict) -> dict:
        title = data.get("title", cid)
        if not isinstance(title, str):
            raise EventError("invalid_field", "title must be a string", 422)
        equiv = d.need(data, "equivalence")
        if not isinstance(equiv, dict):
            raise EventError("invalid_field", "equivalence must be an object", 422)
        variants = equiv.get("variants")
        if not isinstance(variants, list) or not variants or any(
                not isinstance(v, str) or not v for v in variants):
            raise EventError("invalid_field",
                             "equivalence.variants must be a non-empty string list", 422)
        allowed = d.as_config_list(d.need(equiv, "allowed_configs"),
                                   "equivalence.allowed_configs")
        if not allowed:
            raise EventError("invalid_field",
                             "equivalence.allowed_configs must not be empty", 422)
        rule = equiv.get("scoring_rule", "max")
        if rule != "max":
            raise EventError("invalid_field",
                             "equivalence.scoring_rule must be 'max' "
                             "(one best score per challenge slot)", 422)
        scoring = data.get("scoring") or {}
        if not isinstance(scoring, dict):
            raise EventError("invalid_field", "scoring must be an object", 422)
        limit = d.as_int(scoring.get("per_card_limit", 1000),
                         "scoring.per_card_limit", 1)
        duration = d.as_int(data.get("duration_min", 20), "duration_min", 1)
        window = data.get("window") or {}
        if not isinstance(window, dict):
            raise EventError("invalid_field", "window must be an object", 422)
        start = d.as_int(window.get("start_min", SESSION_START), "window.start_min", 0)
        end = d.as_int(window.get("end_min", SESSION_END), "window.end_min", 0, 24 * 60)
        if end <= start:
            raise EventError("invalid_field",
                             "window.end_min must exceed window.start_min", 422)
        if duration > end - start:
            raise EventError("invalid_field",
                             "duration_min does not fit in the challenge window", 422)
        return {
            "id": cid,
            "title": title,
            "equivalence": {
                "variants": sorted(set(variants)),
                "allowed_configs": [sorted(c) for c in allowed],
                "scoring_rule": rule,
            },
            "scoring": {"per_card_limit": limit},
            "duration_min": duration,
            "window": {"start_min": start, "end_min": end},
        }

    # ----------------------------------------------------------------- station
    def create_station(self, data: dict) -> dict:
        sid = d.as_id(d.need(data, "id"), "id")
        with self.lock:
            if sid in self.store.stations:
                raise EventError("station_exists", "station already exists: " + sid, 409)
            self._record(STATIONS, self._build_station(sid, data))
            return self._station(sid)

    def patch_station(self, sid: str, data: dict) -> dict:
        with self.lock:
            current = self._station(sid)
            if current.get("closed"):
                raise EventError("station_closed",
                                 "cannot patch a closed station; reopen it first", 409)
            merged = copy.deepcopy(current)
            for key in ("name", "variants", "capabilities", "segments", "travel_minutes"):
                if key in data:
                    merged[key] = data[key]
            self._record(STATIONS, self._build_station(sid, merged))
            return self._station(sid)

    def _build_station(self, sid: str, data: dict) -> dict:
        name = data.get("name", sid)
        if not isinstance(name, str) or not name:
            raise EventError("invalid_field", "name must be a non-empty string", 422)
        variants = d.need(data, "variants")
        if not isinstance(variants, list) or any(
                not isinstance(v, str) or not v for v in variants):
            raise EventError("invalid_field", "variants must be a string list", 422)
        capabilities = data.get("capabilities", [])
        if not isinstance(capabilities, list) or any(
                not isinstance(v, str) or not v for v in capabilities):
            raise EventError("invalid_field", "capabilities must be a string list", 422)
        segments = d.need(data, "segments")
        if not isinstance(segments, list) or not segments:
            raise EventError("invalid_field", "segments must be a non-empty list", 422)
        built = []
        seen = set()
        for seg in segments:
            if not isinstance(seg, dict):
                raise EventError("invalid_field", "segments entries must be objects", 422)
            sname = d.as_id(d.need(seg, "name"), "segments.name")
            if sname in seen:
                raise EventError("invalid_field", "duplicate segment name: " + sname, 422)
            seen.add(sname)
            built.append({"name": sname,
                          "capacity": d.as_int(d.need(seg, "capacity"),
                                               "segments.capacity", 1)})
        travel = data.get("travel_minutes", {})
        if not isinstance(travel, dict) or any(
                isinstance(v, bool) or not isinstance(v, int) or v < 0
                for v in travel.values()):
            raise EventError("invalid_field",
                             "travel_minutes must map zones to non-negative ints", 422)
        return {
            "id": sid,
            "name": name,
            "variants": sorted(set(variants)),
            "capabilities": sorted(set(capabilities)),
            "segments": built,
            "travel_minutes": {str(k): int(v) for k, v in travel.items()},
            "open": bool(data.get("open", True)),
            "closed": bool(data.get("closed", False)),
        }

    # ------------------------------------------------------------- participant
    def create_participant(self, data: dict) -> dict:
        pid = d.as_id(d.need(data, "id"), "id")
        with self.lock:
            if pid in self.store.participants:
                raise EventError("participant_exists",
                                 "participant already exists: " + pid, 409)
            name = data.get("name", pid)
            if not isinstance(name, str):
                raise EventError("invalid_field", "name must be a string", 422)
            zone = data.get("zone")
            if zone is not None and (not isinstance(zone, str) or not zone):
                raise EventError("invalid_field", "zone must be a non-empty string", 422)
            required = d.as_config(data.get("required_config", []), "required_config")
            self._record(PARTICIPANTS, {
                "id": pid,
                "name": name,
                "zone": zone,
                "required_config": sorted(required),
                "move_count": 0,
                "card_ids": [],
            })
            return self._participant(pid)

    # -------------------------------------------------------------------- card
    def issue_card(self, data: dict) -> dict:
        pid = d.as_id(d.need(data, "participant_id"), "participant_id")
        cid = d.as_id(d.need(data, "challenge_id"), "challenge_id")
        with self.lock:
            participant = self._participant(pid)
            challenge = self._challenge(cid)
            active = [c for c in self.store.cards.values()
                      if c["participant_id"] == pid and c["challenge_id"] == cid
                      and c["status"] == "active"]
            if active:
                raise EventError("active_card_exists",
                                 "participant already holds an active card for this challenge",
                                 409)
            allowed = [frozenset(c) for c in challenge["equivalence"]["allowed_configs"]]
            config = d.pick_config(frozenset(participant["required_config"]), allowed)
            if config is None:
                raise EventError("config_not_covered",
                                 "challenge rules allow no assist configuration "
                                 "for this participant", 409)
            issued = d.as_int(data.get("issued_min", SESSION_START), "issued_min", 0)
            card_id = self.store.next_id(CARDS)
            card_record = {
                "id": card_id,
                "participant_id": pid,
                "challenge_id": cid,
                "status": "active",
                "issued_min": issued,
                "challenge_snapshot_id": card_id,
                "slot": {"status": "free", "reservation_id": None},
                "closure_reason": None,
                "moves": 0,
            }
            snapshot_record = {
                "id": card_id,
                "card_id": card_id,
                "challenge_id": cid,
                "variants": list(challenge["equivalence"]["variants"]),
                "allowed_configs": [list(c)
                                    for c in challenge["equivalence"]["allowed_configs"]],
                "scoring_rule": challenge["equivalence"]["scoring_rule"],
                "per_card_limit": challenge["scoring"]["per_card_limit"],
                "duration_min": challenge["duration_min"],
                "window": dict(challenge["window"]),
            }
            self._record(SNAPSHOTS, snapshot_record)
            self._record(CARDS, card_record)
            participant["card_ids"] = sorted(set(participant["card_ids"]) | {card_id})
            self._record(PARTICIPANTS, participant)
            return self._card(card_id)

    def get_card(self, card_id: str) -> dict:
        with self.lock:
            card = self._card(card_id)
            return {
                "card": card,
                "snapshot": self._snapshot_for_card(card),
                "counted_results": self._counted_results(card_id),
                "score": self._card_score(card_id),
            }

    def close_card(self, card_id: str, data: dict) -> dict:
        with self.lock:
            card = self._card(card_id)
            if card["status"] == "complete":
                raise EventError("card_complete", "a scored card cannot be closed", 409)
            if card["status"] == "closed":
                raise EventError("card_closed", "card already closed", 409)
            reason = data.get("reason", "withdrawn")
            if not isinstance(reason, str) or not reason:
                raise EventError("invalid_field", "reason must be a non-empty string", 422)
            for visit in self.store.visits.values():
                if visit["card_id"] == card_id and visit["status"] == "admitted":
                    self._release_reservation(visit["reservation_id"])
                    visit["status"] = "cancelled"
                    visit["reason"] = "card_closed"
                    self._record(VISITS, visit)
            card["status"] = "closed"
            card["closure_reason"] = reason
            card["slot"] = {"status": "free", "reservation_id": None}
            self._record(CARDS, card)
            self._roster_sync("close_card")
            return self._card(card_id)

    # ------------------------------------------------------------ score helpers
    def _results_for_card(self, card_id: str) -> list:
        rows = [copy.deepcopy(r) for r in self.store.results.values()
                if r["card_id"] == card_id]
        return sorted(rows, key=lambda r: r["seq"])

    def _counted_results(self, card_id: str) -> list:
        return [r for r in self._results_for_card(card_id) if r["counted"]]

    def _card_score(self, card_id: str) -> Optional[int]:
        counted = self._counted_results(card_id)
        if not counted:
            return None
        return max(r["score"] for r in counted)

    def _recompute_card(self, card: dict) -> dict:
        """Highest score wins the one challenge slot; arrival order is irrelevant."""
        snapshot = self._snapshot_for_card(card)
        allowed = [frozenset(c) for c in snapshot["allowed_configs"]]

        rows = []
        for stored in self._results_for_card(card["id"]):
            row = dict(stored)
            row["superseded"] = False
            if row["score"] is None:
                row["counted"] = False
            elif not d.config_allowed(allowed, frozenset(row["config_list"])):
                row["counted"] = False
                row["superseded"] = True
                row["reason"] = "config_not_authorized"
            elif row["score"] > snapshot["per_card_limit"]:
                row["counted"] = False
                row["superseded"] = True
                row["reason"] = "score_above_limit"
            else:
                row["counted"] = True
                row["superseded"] = False
                row["reason"] = ""
            rows.append(row)
        scored = [r for r in rows if r["counted"]]
        best = None
        for row in scored:
            if best is None or row["score"] > best["score"] or (
                    row["score"] == best["score"] and row["seq"] < best["seq"]):
                best = row
        for row in rows:
            if row is best:
                continue
            if row["counted"]:
                row["counted"] = False
                row["superseded"] = True
                row["reason"] = "lower_score_on_same_slot"
        if best is not None:
            card["status"] = "complete"
        elif card["status"] == "complete":
            card["status"] = "active"
        live = sorted((v for v in self.store.visits.values()
                       if v["card_id"] == card["id"]
                       and v["status"] == "admitted"),
                      key=lambda v: v["id"])
        if live:
            card["slot"] = {"status": "reserved",
                            "reservation_id": live[0]["reservation_id"]}
        else:
            card["slot"] = {"status": "free", "reservation_id": None}
        self._record(CARDS, card)
        for row in rows:
            self._record(RESULTS, row)
        return card

    # ------------------------------------------------------------ admission
    def admit(self, card_id: str, data: dict) -> dict:
        station_id = d.as_id(d.need(data, "station_id"), "station_id")
        with self.lock:
            card = self._card(card_id)
            if card["status"] == "closed":
                raise EventError("card_closed", "card is closed", 409)
            if card["slot"]["status"] == "reserved":
                raise EventError("slot_reserved",
                                 "this card already holds a live admission", 409)
            snapshot = self._snapshot_for_card(card)
            participant = self._participant(card["participant_id"])
            station = self._station(station_id)
            if not station["open"] or station["closed"]:
                raise EventError("station_closed", "station is temporarily closed", 409)
            requested_variant = data.get("variant")
            if requested_variant is not None:
                requested_variant = d.as_id(requested_variant, "variant")
            variant = self._variant_for(station, snapshot, requested_variant)
            if variant is None:
                raise EventError("variant_not_equivalent",
                                 "station offers no variant in this card's "
                                 "equivalence scope", 409)
            requested_segment = data.get("segment")
            if requested_segment is not None:
                requested_segment = d.as_id(requested_segment, "segment")
            segment = self._segment_for(station, requested_segment)
            config_met = data.get("config_met", True)
            if not isinstance(config_met, bool):
                raise EventError("invalid_field", "config_met must be a boolean", 422)
            required = frozenset(participant["required_config"])
            allowed = [frozenset(c) for c in snapshot["allowed_configs"]]
            config = d.pick_config(required, allowed, station["capabilities"])
            if config is None and config_met:
                raise EventError("config_unavailable",
                                 "station cannot provide an approved assist configuration "
                                 "for this participant", 409)
            start = d.as_int(d.need(data, "start_min"), "start_min", 0)
            duration = d.as_int(snapshot["duration_min"], "duration_min")
            if start < snapshot["window"]["start_min"]:
                raise EventError("outside_window",
                                 "attempt would start before the challenge window",
                                 409)
            if start + duration > snapshot["window"]["end_min"]:
                raise EventError("outside_window",
                                 "attempt would run past the challenge window", 409)
            note = data.get("note", "")
            if not isinstance(note, str):
                raise EventError("invalid_field", "note must be a string", 422)

            visit_id = self.store.next_id(VISITS)
            visit = {
                "id": visit_id,
                "card_id": card_id,
                "participant_id": card["participant_id"],
                "challenge_id": card["challenge_id"],
                "station_id": station_id,
                "segment": segment,
                "variant": variant,
                "config_list": sorted(config) if config else [],
                "planned_start": start,
                "planned_end": start + duration,
                "start_min": None,
                "end_min": None,
                "status": "no_score",
                "counted": False,
                "reason": "",
                "reservation_id": None,
                "authorization": None,
                "relocation_of": None,
                "suspension_reasons": [],
                "source": "online",
                "note": note,
            }
            if not config_met or config is None:
                visit["config_list"] = []
                visit["reason"] = "config_not_met"
                self._record(VISITS, visit)
                self._record_result(visit, score=None, counted=False,
                                    reason="config_not_met", note=note)
                self._roster_sync("admit")
                return self._visit(visit_id)

            own_visit = self._active_visit_on_card(card_id)
            feasible = self._earliest_slot(
                station, segment, duration, start, snapshot["window"]["end_min"],
                card["participant_id"], own_visit)
            if feasible is None:
                raise EventError("no_capacity",
                                 "no seat for this participant before the window closes",
                                 409)
            if feasible != start:
                raise EventError("slot_conflict",
                                 "requested start is occupied; earliest feasible start is "
                                 + str(feasible), 409)
            reservation = {
                "id": self.store.next_id(RESERVATIONS),
                "visit_id": visit_id,
                "card_id": card_id,
                "participant_id": card["participant_id"],
                "station_id": station_id,
                "segment": segment,
                "start_min": start,
                "end_min": start + duration,
                "status": "active",
                "source": "online",
            }
            self._record(RESERVATIONS, reservation)
            visit["status"] = "admitted"
            visit["reservation_id"] = reservation["id"]
            visit["authorization"] = {
                "visit_id": visit_id,
                "station_id": station_id,
                "segment": segment,
                "variant": variant,
                "config_list": sorted(config),
                "window": [start, start + duration],
                "granted_seq": reservation["id"],
            }
            self._record(VISITS, visit)
            card["slot"] = {"status": "reserved", "reservation_id": reservation["id"]}
            self._record(CARDS, card)
            self._roster_sync("admit")
            return self._visit(visit_id)

    def _active_visit_on_card(self, card_id: str) -> Optional[str]:
        """The visit currently holding this card's slot, if any."""
        for visit in self.store.visits.values():
            if visit["card_id"] == card_id and visit["status"] == "admitted":
                return visit["id"]
        return None

    def _personal_intervals(self, participant_id: str,
                            exclude_visit: Optional[str] = None) -> list:
        """Every confirmed or live occupancy of one participant, across stations."""
        windows = []
        for res in self.store.reservations.values():
            if res["participant_id"] != participant_id:
                continue
            if res["status"] != "active":
                continue
            if exclude_visit is not None and res.get("visit_id") == exclude_visit:
                continue
            windows.append((res["start_min"], res["end_min"]))
        for other in self.store.visits.values():
            if other["participant_id"] != participant_id:
                continue
            if other["id"] == exclude_visit or other["status"] != "completed":
                continue
            windows.append((self._effective_start(other),
                            other.get("end_min") or other["planned_end"]))
        return windows

    def _earliest_slot(self, station: dict, segment: str, duration: int,
                       earliest: int, latest: int, participant_id: str,
                       exclude_visit: Optional[str] = None) -> Optional[int]:
        """First start that is free on the segment and free in the person's day."""
        t = earliest
        attempts = 0
        while t + duration <= latest and attempts < 48 * 60:
            attempts += 1
            clashes = [end for start, end in
                       self._personal_intervals(participant_id, exclude_visit)
                       if d.intervals_overlap(t, t + duration, start, end)]
            if clashes:
                t = max(t + 1, min(clashes))
                continue
            found = self.store.find_free_start(station, segment, duration, t, latest,
                                               participant_id, exclude_visit)
            return found
        return None

    def _variant_for(self, station: dict, snapshot: dict,
                     preferred: Optional[str]) -> Optional[str]:
        return d.pick_variant(station, set(snapshot["variants"]), preferred)

    def _segment_for(self, station: dict, preferred: Optional[str]) -> str:
        names = [seg["name"] for seg in station["segments"]]
        if preferred is not None:
            if preferred not in names:
                raise EventError("unknown_segment",
                                 "station has no segment " + preferred, 409)
            return preferred
        return sorted(names)[0]

    # ------------------------------------------------------------- completion
    def complete(self, visit_id: str, data: dict) -> dict:
        with self.lock:
            visit = self._visit(visit_id)
            if visit["status"] != "admitted":
                raise EventError("visit_not_admitted",
                                 "visit is not a live admission (" + visit["status"] + ")",
                                 409)
            card = self._card(visit["card_id"])
            snapshot = self._snapshot_for_card(card)
            config_met = data.get("config_met", True)
            if not isinstance(config_met, bool):
                raise EventError("invalid_field", "config_met must be a boolean", 422)
            note = data.get("note", "")
            if not isinstance(note, str):
                raise EventError("invalid_field", "note must be a string", 422)
            self._release_reservation(visit["reservation_id"])
            visit["end_min"] = d.as_int(data.get("end_min", visit["planned_end"]),
                                        "end_min", 0)
            card["slot"] = {"status": "free", "reservation_id": None}
            if not config_met:
                visit["status"] = "no_score"
                visit["reason"] = "config_not_met"
                visit["counted"] = False
                self._record(VISITS, visit)
                result = self._record_result(visit, score=None, counted=False,
                                             reason="config_not_met", note=note)
                self._record(CARDS, card)
                self._roster_sync("complete")
                return {"visit": self._visit(visit_id), "result": result, "card": card}
            score = d.as_int(d.need(data, "score"), "score", 0,
                             snapshot["per_card_limit"])
            visit["status"] = "completed"
            visit["start_min"] = d.as_int(
                data.get("start_min", visit["start_min"] if visit["start_min"]
                         is not None else visit["planned_start"]), "start_min", 0)
            visit["counted"] = True
            visit["reason"] = ""
            self._record(VISITS, visit)
            result = self._record_result(visit, score=score, counted=True, reason="",
                                         note=note)
            card = self._recompute_card(card)
            self._roster_sync("complete")
            return {"visit": self._visit(visit_id), "result": result,
                    "card": card, "score": self._card_score(card["id"])}

    def start(self, visit_id: str, data: dict) -> dict:
        """Mark that the participant actually began the attempt."""
        with self.lock:
            visit = self._visit(visit_id)
            if visit["status"] != "admitted":
                raise EventError("visit_not_admitted",
                                 "visit is not a live admission (" + visit["status"] + ")",
                                 409)
            started_at = d.as_int(data.get("at_min", visit["planned_start"]),
                                  "at_min", 0)
            visit["start_min"] = started_at
            self._record(VISITS, visit)
            self._roster_sync("start")
            return self._visit(visit_id)

    def cancel(self, visit_id: str, data: dict) -> dict:
        with self.lock:
            visit = self._visit(visit_id)
            if visit["status"] != "admitted":
                raise EventError("visit_not_admitted",
                                 "visit is not a live admission (" + visit["status"] + ")",
                                 409)
            reason = data.get("reason", "cancelled")
            if not isinstance(reason, str) or not reason:
                raise EventError("invalid_field", "reason must be a non-empty string", 422)
            self._release_reservation(visit["reservation_id"])
            visit["status"] = "cancelled"
            visit["reason"] = reason
            self._record(VISITS, visit)
            card = self._card(visit["card_id"])
            if card["slot"]["status"] == "reserved" and card["status"] != "complete":
                card["slot"] = {"status": "free", "reservation_id": None}
                self._record(CARDS, card)
            self._roster_sync("cancel")
            return self._visit(visit_id)

    def _release_reservation(self, reservation_id: Optional[str]) -> None:
        if not reservation_id:
            return
        reservation = self.store.reservations.get(reservation_id)
        if not reservation or reservation["status"] != "active":
            return
        reservation = copy.deepcopy(reservation)
        reservation["status"] = "released"
        self._record(RESERVATIONS, reservation)

    def _record_result(self, visit: dict, score: Optional[int], counted: bool,
                       reason: str, note: str = "") -> dict:
        result_id = self.store.next_id(RESULTS)
        return self._record(RESULTS, {
            "id": result_id,
            "seq": len(self.store.events) + 1,
            "card_id": visit["card_id"],
            "participant_id": visit["participant_id"],
            "challenge_id": visit["challenge_id"],
            "visit_id": visit["id"],
            "station_id": visit["station_id"],
            "segment": visit["segment"],
            "variant": visit["variant"],
            "config_list": visit["config_list"],
            "score": score,
            "counted": counted,
            "superseded": False,
            "reason": reason,
            "note": note,
            "source": visit["source"],
            "revision": 0,
        })

    # ---------------------------------------------------------------- relocate
    def close_station(self, station_id: str, data: dict) -> dict:
        at_min = d.as_int(d.need(data, "at_min"), "at_min", 0)
        reason = data.get("reason", "temporarily closed")
        if not isinstance(reason, str) or not reason:
            raise EventError("invalid_field", "reason must be a non-empty string", 422)
        with self.lock:
            station = self._station(station_id)
            if station["closed"]:
                raise EventError("station_already_closed",
                                 "station is already closed", 409)
            station["closed"] = True
            station["open"] = False
            station["closed_at"] = at_min
            station["closure_reason"] = reason
            self._record(STATIONS, station)

            affected = [self._visit(v["id"]) for v in self.store.visits.values()
                        if v["station_id"] == station_id and v["status"] == "admitted"
                        and v["card_id"] in self.store.cards
                        and self.store.cards[v["card_id"]]["status"] != "closed"]
            # Participants already on the mat are planned first, so they win
            # scarce replacement seats and keep their original card.
            affected.sort(key=lambda v: (
                0 if self._has_started(v, at_min) else 1,
                v["planned_start"], v["id"]))
            relocated, suspended = [], []
            for visit in affected:
                plan = self._relocate_visit(visit, at_min)
                if plan is None:
                    suspended.append(self._visit(visit["id"]))
                else:
                    relocated.append(plan)
            # One batch for the whole closure: every removal at the closed
            # station and every new reception task land together.
            self._roster_sync("close_station")
            return {
                "station": self._station(station_id),
                "relocated": relocated,
                "suspended": suspended,
                "completed_results_preserved": len([
                    r for r in self.store.results.values()
                    if r["station_id"] == station_id and r["counted"]]),
            }

    def reopen_station(self, station_id: str, data: Optional[dict] = None) -> dict:
        at_min = d.as_int((data or {}).get("at_min", SESSION_START), "at_min", 0)
        with self.lock:
            station = self._station(station_id)
            if not station["closed"]:
                raise EventError("station_open", "station is not closed", 409)
            station["closed"] = False
            station["open"] = True
            station["reopened_at"] = at_min
            station["closure_reason"] = None
            self._record(STATIONS, station)
            return self._station(station_id)

    def _relocate_visit(self, visit: dict, at_min: int) -> Optional[dict]:
        """Retarget a live admission without changing the card's equivalence."""
        card = self._card(visit["card_id"])
        snapshot = self._snapshot_for_card(card)
        participant = self._participant(visit["participant_id"])
        required = frozenset(participant["required_config"])
        allowed = [frozenset(c) for c in snapshot["allowed_configs"]]
        started = self._has_started(visit, at_min)
        earliest = max(visit["planned_start"], at_min)
        duration = visit["planned_end"] - visit["planned_start"]
        zone = participant.get("zone")
        candidates = []
        for station in self.store.stations.values():
            if not station["open"] or station.get("closed"):
                continue
            if station["id"] == visit["station_id"] and visit["status"] == "admitted":
                continue
            travel = d.travel_minutes(station, zone)
            if travel is None:
                continue
            variant = d.pick_variant(station, set(snapshot["variants"]),
                                     visit["variant"])
            if variant is None:
                continue
            config = d.pick_config(required, allowed, station["capabilities"])
            if config is None:
                continue
            ready = earliest + travel
            for seg in station["segments"]:
                start = self._earliest_slot(
                    station, seg["name"], duration, ready,
                    snapshot["window"]["end_min"], participant["id"], visit["id"])
                if start is None:
                    continue
                headroom = self.store.free_seats(
                    station, seg["name"], start, start + duration,
                    exclude_visit=visit["id"])
                key = (0 if variant == visit["variant"] else 1,
                       travel, start - ready, -headroom, station["id"],
                       seg["name"], sorted(config))
                candidates.append({"station": station, "segment": seg["name"],
                                   "variant": variant, "config": config,
                                   "start": start, "travel": travel, "key": key})
        if not candidates:
            self._suspend_visit(visit, at_min, "no_feasible_alternative")
            return None
        candidates.sort(key=lambda c: c["key"])
        chosen = candidates[0]
        self._release_reservation(visit["reservation_id"])
        visit["status"] = "relocated"
        visit["reason"] = "previous_station_unavailable"
        visit["relocated_to_station"] = chosen["station"]["id"]
        visit["relocated_at_min"] = at_min
        self._record(VISITS, visit)

        new_id = self.store.next_id(VISITS)
        new_visit = {
            "id": new_id,
            "card_id": visit["card_id"],
            "participant_id": visit["participant_id"],
            "challenge_id": visit["challenge_id"],
            "station_id": chosen["station"]["id"],
            "segment": chosen["segment"],
            "variant": chosen["variant"],
            "config_list": sorted(chosen["config"]),
            "planned_start": chosen["start"],
            "planned_end": chosen["start"] + duration,
            "start_min": None,
            "end_min": None,
            "status": "admitted",
            "counted": False,
            "reason": "",
            "reservation_id": None,
            "authorization": None,
            "relocation_of": visit["id"],
            "suspension_reasons": [],
            "source": "relocation",
            "note": "moved from " + visit["station_id"] + " at minute " + str(at_min),
        }
        reservation = {
            "id": self.store.next_id(RESERVATIONS),
            "visit_id": new_id,
            "card_id": visit["card_id"],
            "participant_id": visit["participant_id"],
            "station_id": chosen["station"]["id"],
            "segment": chosen["segment"],
            "start_min": chosen["start"],
            "end_min": new_visit["planned_end"],
            "status": "active",
            "source": "relocation",
        }
        self._record(RESERVATIONS, reservation)
        new_visit["reservation_id"] = reservation["id"]
        new_visit["authorization"] = {
            "visit_id": new_id,
            "station_id": chosen["station"]["id"],
            "segment": chosen["segment"],
            "variant": chosen["variant"],
            "config_list": sorted(chosen["config"]),
            "window": [chosen["start"], new_visit["planned_end"]],
            "granted_seq": reservation["id"],
        }
        new_visit["ready_at_min"] = earliest + chosen["travel"]
        self._record(VISITS, new_visit)
        card["slot"] = {"status": "reserved", "reservation_id": reservation["id"]}
        card["moves"] = card.get("moves", 0) + 1
        self._record(CARDS, card)
        participant["move_count"] = participant.get("move_count", 0) + 1
        self._record(PARTICIPANTS, participant)
        return {
            "visit": self._visit(new_id),
            "from_visit": visit["id"],
            "station_id": chosen["station"]["id"],
            "segment": chosen["segment"],
            "variant": chosen["variant"],
            "start_min": chosen["start"],
            "travel_minutes": chosen["travel"],
            "same_variant": chosen["variant"] == visit["variant"],
            "was_started": started,
            "card_unchanged": card["id"],
        }

    @staticmethod
    def _has_started(visit: dict, at_min: int) -> bool:
        """`start` was called, or the booked window already began."""
        if visit.get("start_min") is not None:
            return True
        return visit["planned_start"] <= at_min

    def _suspend_visit(self, visit: dict, at_min: int, reason: str) -> None:
        card = self._card(visit["card_id"])
        snapshot = self._snapshot_for_card(card)
        participant = self._participant(visit["participant_id"])
        required = frozenset(participant["required_config"])
        allowed = [frozenset(c) for c in snapshot["allowed_configs"]]
        explanations = []
        for station in self.store.stations.values():
            if station["id"] == visit["station_id"] and station["closed"]:
                continue
            if not station["open"] or station.get("closed"):
                explanations.append({"station_id": station["id"],
                                     "reason": "station_closed"})
                continue
            if d.pick_variant(station, set(snapshot["variants"]), None) is None:
                explanations.append({"station_id": station["id"],
                                     "reason": "no_equivalent_variant"})
                continue
            if d.travel_minutes(station, participant.get("zone")) is None:
                explanations.append({"station_id": station["id"],
                                     "reason": "unreachable"})
                continue
            if d.pick_config(required, allowed, station["capabilities"]) is None:
                explanations.append({"station_id": station["id"],
                                     "reason": "config_unavailable"})
                continue
            explanations.append({"station_id": station["id"],
                                 "reason": "no_capacity"})
        self._release_reservation(visit["reservation_id"])
        visit["reservation_id"] = None
        visit["status"] = "suspended"
        visit["reason"] = reason
        visit["suspended_at_min"] = at_min
        visit["suspension_reasons"] = explanations
        self._record(VISITS, visit)
        if card["slot"]["status"] == "reserved" and card["status"] != "complete":
            card["slot"] = {"status": "free", "reservation_id": None}
            self._record(CARDS, card)

    # --------------------------------------------------------------- replanning
    def replan(self, visit_id: str, data: dict) -> dict:
        at_min = d.as_int(d.need(data, "at_min"), "at_min", 0)
        with self.lock:
            visit = self._visit(visit_id)
            if visit["status"] != "suspended":
                raise EventError("visit_not_suspended",
                                 "only a suspended visit can be replanned", 409)
            card = self._card(visit["card_id"])
            if card["status"] == "closed":
                raise EventError("card_closed", "card is closed", 409)
            if card["slot"]["status"] == "reserved":
                raise EventError("slot_reserved",
                                 "card already holds a live admission", 409)
            plan = self._relocate_visit(visit, at_min)
            self._roster_sync("replan")
            if plan is None:
                return {"relocated": False, "visit": self._visit(visit_id)}
            return {"relocated": True, "from_visit": visit_id,
                    "visit": self._visit(plan["visit"]["id"]),
                    "station_id": plan["station_id"], "segment": plan["segment"],
                    "variant": plan["variant"], "start_min": plan["start_min"],
                    "travel_minutes": plan["travel_minutes"],
                    "same_variant": plan["same_variant"]}

    # -------------------------------------------------------------- corrections
    def correct_result(self, result_id: str, data: dict) -> dict:
        with self.lock:
            referee = d.as_id(d.need(data, "referee"), "referee")
            if referee.startswith(("participant:", "station:")):
                raise EventError("not_referee",
                                 "only a referee may correct a confirmed result", 403)
            result = self._stored(RESULTS, result_id, "result")
            if result["score"] is None:
                raise EventError("not_a_scored_result",
                                 "only a scored result can be corrected", 409)
            card = self._card(result["card_id"])
            snapshot = self._snapshot_for_card(card)
            new_score = d.as_int(d.need(data, "score"), "score", 0,
                                 snapshot["per_card_limit"])
            reason = data.get("reason")
            if not isinstance(reason, str) or not reason:
                raise EventError("invalid_field", "a correction needs a reason", 422)
            revision = self._record(REVISIONS, {
                "id": self.store.next_id(REVISIONS),
                "result_id": result_id,
                "card_id": card["id"],
                "old_score": result["score"],
                "new_score": new_score,
                "reason": reason,
                "referee": referee,
                "revision_number": result["revision"] + 1,
            })
            result["score"] = new_score
            result["revision"] = revision["revision_number"]
            result["note"] = (result["note"] + " | " if result["note"] else "") \
                + "referee correction: " + reason
            self._record(RESULTS, result)
            card = self._recompute_card(card)
            return {"result": self._stored(RESULTS, result_id, "result"),
                    "revision": revision, "card": card,
                    "score": self._card_score(card["id"])}

    # ------------------------------------------------------------ offline sync
    def submit_offline_reports(self, data: dict) -> dict:
        reports = data.get("reports")
        if not isinstance(reports, list) or not reports:
            raise EventError("invalid_field", "reports must be a non-empty list", 422)
        with self.lock:
            outcomes = [self._submit_one(report) for report in reports]
            self._roster_sync("offline_reports")
            return {
                "accepted": len([o for o in outcomes if o["status"] == "accepted"]),
                "rejected": len([o for o in outcomes if o["status"] == "rejected"]),
                "outcomes": outcomes,
            }

    def _submit_one(self, report: dict) -> dict:
        if not isinstance(report, dict):
            raise EventError("invalid_field", "each report must be an object", 422)
        client_ref = d.as_id(d.need(report, "client_ref"), "client_ref")
        previous = self.store.offline_reports.get(client_ref)
        if previous:
            return {"status": previous["status"], "client_ref": client_ref,
                    "report": copy.deepcopy(previous), "replayed": True}
        try:
            payload = self._validate_offline(report)
        except EventError as exc:
            rejected = {
                "id": client_ref,
                "client_ref": client_ref,
                "status": "rejected",
                "reason": exc.code,
                "detail": {"message": exc.message},
            }
            self._record(OFFLINE, rejected)
            return {"status": "rejected", "client_ref": client_ref,
                    "report": rejected, "replayed": False}
        accepted = self._accept_offline(payload, report)
        return {"status": "accepted", "client_ref": client_ref,
                "report": accepted, "replayed": False}

    def _validate_offline(self, report: dict) -> dict:
        visit_id = d.as_id(d.need(report, "authorizing_visit_id"),
                           "authorizing_visit_id")
        visit = self.store.visits.get(visit_id)
        if not visit:
            raise EventError("no_authorization",
                             "no admission record for visit " + visit_id, 422)
        auth = visit.get("authorization")
        if not auth or auth.get("granted_seq") is None:
            raise EventError("no_authorization",
                             "station never held a grant for this visit", 422)
        station_id = d.as_id(d.need(report, "station_id"), "station_id")
        if auth["station_id"] != station_id:
            raise EventError("authorization_station_mismatch",
                             "grant was issued at " + auth["station_id"], 422)
        participant_id = d.as_id(d.need(report, "participant_id"), "participant_id")
        if visit["participant_id"] != participant_id:
            raise EventError("authorization_participant_mismatch",
                             "grant belongs to another participant", 422)
        card = self.store.cards.get(visit["card_id"])
        if not card:
            raise EventError("no_card", "authorizing visit has no card", 422)
        if card["status"] == "closed":
            raise EventError("card_closed", "card is closed", 422)
        snapshot = self._snapshot_for_card(card)
        segment = d.as_id(d.need(report, "segment"), "segment")
        if auth["segment"] != segment:
            raise EventError("authorization_segment_mismatch",
                             "grant was issued in segment " + auth["segment"], 422)
        variant = d.as_id(d.need(report, "variant"), "variant")
        if auth["variant"] != variant:
            raise EventError("authorization_variant_mismatch",
                             "grant was issued for variant " + auth["variant"], 422)
        config = sorted(d.as_config(report.get("config", []), "config"))
        allowed = [frozenset(c) for c in snapshot["allowed_configs"]]
        required = frozenset(self._participant(participant_id)["required_config"])
        if not d.config_allowed(allowed, frozenset(config)):
            raise EventError("config_not_authorized",
                             "config is not approved by this card's rules", 422)
        if not d.covers(required, frozenset(config)):
            raise EventError("config_not_covering",
                             "config does not cover the participant's needs", 422)
        if frozenset(config) != frozenset(auth["config_list"]):
            raise EventError("authorization_config_mismatch",
                             "grant was issued for " + str(auth["config_list"]), 422)
        start = d.as_int(d.need(report, "start_min"), "start_min", 0)
        end = d.as_int(d.need(report, "end_min"), "end_min", 0)
        if end <= start:
            raise EventError("invalid_window", "end_min must exceed start_min", 422)
        if not d.intervals_overlap(start, end, auth["window"][0], auth["window"][1]):
            raise EventError("outside_authorization_window",
                             "reported window does not overlap the granted window", 422)
        score = d.as_int(d.need(report, "score"), "score", 0,
                         snapshot["per_card_limit"])
        conflict = self._confirmed_overlap(participant_id, start, end, visit_id)
        if conflict:
            raise EventError("overlaps_confirmed",
                             "overlaps confirmed occupancy " + conflict, 422)
        station = self.store.stations.get(station_id)
        closed_after_grant = bool(
            station and station.get("closed") and
            station.get("closed_at") is not None and
            station["closed_at"] > auth["window"][0])
        return {
            "client_ref": report["client_ref"],
            "card_id": card["id"],
            "participant_id": participant_id,
            "challenge_id": card["challenge_id"],
            "station_id": station_id,
            "segment": segment,
            "variant": variant,
            "config_list": config,
            "start_min": start,
            "end_min": end,
            "score": score,
            "authorization": {
                "visit_id": visit_id,
                "granted_seq": auth["granted_seq"],
                "granted_window": auth["window"],
                "granted_config": auth["config_list"],
                "granted_variant": auth["variant"],
            },
            "station_closed_after_authorization": closed_after_grant,
        }

    def _effective_start(self, visit: dict) -> int:
        """Actual start when known, else the booked start."""
        if visit.get("start_min") is not None:
            return visit["start_min"]
        return visit["planned_start"]

    def _confirmed_overlap(self, participant_id: str, start: int, end: int,
                           exclude_visit: str) -> Optional[str]:
        for res in self.store.reservations.values():
            if res["participant_id"] != participant_id:
                continue
            if res["status"] != "active" or res.get("visit_id") == exclude_visit:
                continue
            if d.intervals_overlap(start, end, res["start_min"], res["end_min"]):
                return res.get("visit_id")
        for other in self.store.visits.values():
            if other["participant_id"] != participant_id:
                continue
            if other["id"] == exclude_visit or other["status"] != "completed":
                continue
            actual_start = self._effective_start(other)
            actual_end = other.get("end_min") or other["planned_end"]
            if d.intervals_overlap(start, end, actual_start, actual_end):
                return other["id"]
        return None

    def _accept_offline(self, payload: dict, original: dict) -> dict:
        card = self._card(payload["card_id"])
        visit_id = self.store.next_id(VISITS)
        visit = {
            "id": visit_id,
            "card_id": card["id"],
            "participant_id": payload["participant_id"],
            "challenge_id": card["challenge_id"],
            "station_id": payload["station_id"],
            "segment": payload["segment"],
            "variant": payload["variant"],
            "config_list": payload["config_list"],
            "planned_start": payload["start_min"],
            "planned_end": payload["end_min"],
            "start_min": payload["start_min"],
            "end_min": payload["end_min"],
            "status": "completed",
            "counted": True,
            "reason": "",
            "reservation_id": None,
            "authorization": payload["authorization"],
            "relocation_of": payload["authorization"]["visit_id"],
            "suspension_reasons": [],
            "source": "offline",
            "note": "offline report " + payload["client_ref"],
        }
        result = self._record_result(visit, score=payload["score"], counted=True,
                                     reason="", note="offline report "
                                     + payload["client_ref"])
        visit["result_id"] = result["id"]
        self._record(VISITS, visit)
        self._record(RESERVATIONS, {
            "id": self.store.next_id(RESERVATIONS),
            "visit_id": visit_id,
            "card_id": card["id"],
            "participant_id": payload["participant_id"],
            "station_id": payload["station_id"],
            "segment": payload["segment"],
            "start_min": payload["start_min"],
            "end_min": payload["end_min"],
            "status": "completed",
            "source": "offline",
        })
        for other in self.store.visits.values():
            if other["card_id"] == card["id"] and other["status"] == "admitted":
                self._release_reservation(other["reservation_id"])
                other["status"] = "cancelled"
                other["reason"] = "offline_result_confirmed"
                self._record(VISITS, other)
        self._recompute_card(card)
        accepted = {
            "id": payload["client_ref"],
            "client_ref": payload["client_ref"],
            "status": "accepted",
            "reason": "",
            "detail": payload["authorization"],
            "card_id": card["id"],
            "participant_id": payload["participant_id"],
            "challenge_id": card["challenge_id"],
            "station_id": payload["station_id"],
            "segment": payload["segment"],
            "variant": payload["variant"],
            "config_list": payload["config_list"],
            "start_min": payload["start_min"],
            "end_min": payload["end_min"],
            "score": payload["score"],
            "result_id": result["id"],
            "visit_id": visit_id,
            "station_closed_after_authorization":
                payload["station_closed_after_authorization"],
        }
        self._record(OFFLINE, accepted)
        return accepted

    # ------------------------------------------------------------------- views
    def next_steps(self, participant_id: str, at_min: int = SESSION_START) -> dict:
        with self.lock:
            participant = self._participant(participant_id)
            cards = [self._card(c["id"]) for c in self.store.cards.values()
                     if c["participant_id"] == participant_id]
            pending = []
            for card in cards:
                snapshot = self._snapshot_for_card(card)
                challenge = self.store.challenges.get(card["challenge_id"], {})
                title = challenge.get("title", card["challenge_id"])
                live = sorted(
                    [self._visit(v["id"]) for v in self.store.visits.values()
                     if v["card_id"] == card["id"]
                     and v["status"] in ("admitted", "suspended")],
                    key=lambda v: (v["planned_start"], v["id"]))
                if card["status"] == "complete":
                    score = self._card_score(card["id"])
                    counted = self._counted_results(card["id"])
                    pending.append({
                        "card_id": card["id"], "challenge_id": card["challenge_id"],
                        "title": title, "action": "done", "score": score,
                        "counted_result_id": counted[0]["id"] if counted else None,
                    })
                    continue
                if card["status"] == "closed":
                    pending.append({
                        "card_id": card["id"], "challenge_id": card["challenge_id"],
                        "title": title, "action": "closed",
                        "closure_reason": card["closure_reason"],
                    })
                    continue
                if live:
                    for visit in live:
                        if visit["status"] == "admitted":
                            pending.append({
                                "card_id": card["id"],
                                "challenge_id": card["challenge_id"],
                                "title": title, "action": "complete",
                                "visit_id": visit["id"],
                                "station_id": visit["station_id"],
                                "segment": visit["segment"],
                                "variant": visit["variant"],
                                "config": visit["config_list"],
                                "start_min": visit["planned_start"],
                            })
                        else:
                            pending.append({
                                "card_id": card["id"],
                                "challenge_id": card["challenge_id"],
                                "title": title, "action": "replan",
                                "visit_id": visit["id"],
                                "reasons": visit.get("suspension_reasons", []),
                                "alternatives": self._suggest_for(visit, at_min),
                            })
                    continue
                alternatives = self._suggest_stations(card, snapshot, participant, at_min)
                pending.append({
                    "card_id": card["id"], "challenge_id": card["challenge_id"],
                    "title": title,
                    "action": "admit" if alternatives else "none",
                    "reason": None if alternatives else "no_feasible_station",
                    "alternatives": alternatives,
                })
            return {"participant": participant, "at_min": at_min, "pending": pending}

    def _suggest_for(self, visit: dict, at_min: int) -> list:
        card = self._card(visit["card_id"])
        snapshot = self._snapshot_for_card(card)
        participant = self._participant(visit["participant_id"])
        required = frozenset(participant["required_config"])
        allowed = [frozenset(c) for c in snapshot["allowed_configs"]]
        earliest = max(visit["planned_start"], at_min)
        duration = visit["planned_end"] - visit["planned_start"]
        results = []
        for station in self.store.stations.values():
            if not station["open"] or station.get("closed"):
                continue
            travel = d.travel_minutes(station, participant.get("zone"))
            if travel is None:
                continue
            variant = d.pick_variant(station, set(snapshot["variants"]),
                                     visit["variant"])
            config = d.pick_config(required, allowed, station["capabilities"])
            if variant is None or config is None:
                continue
            ready = earliest + travel
            options = []
            for seg in station["segments"]:
                start = self._earliest_slot(
                    station, seg["name"], duration, ready,
                    snapshot["window"]["end_min"], participant["id"], visit["id"])
                if start is not None:
                    options.append((start, seg["name"],
                                    self.store.free_seats(station, seg["name"],
                                                          start, start + duration,
                                                          exclude_visit=visit["id"])))
            if not options:
                continue
            start, seg_name, headroom = sorted(options)[0]
            results.append({
                "station_id": station["id"],
                "segment": seg_name,
                "variant": variant,
                "config": sorted(config),
                "start_min": start,
                "travel_minutes": travel,
                "same_variant": variant == visit["variant"],
                "free_seats": headroom,
            })
        results.sort(key=lambda r: (0 if r["same_variant"] else 1,
                                    r["travel_minutes"], r["start_min"],
                                    -r["free_seats"], r["station_id"],
                                    r["segment"]))
        return results

    def _suggest_stations(self, card: dict, snapshot: dict, participant: dict,
                          at_min: int) -> list:
        required = frozenset(participant["required_config"])
        allowed = [frozenset(c) for c in snapshot["allowed_configs"]]
        duration = snapshot["duration_min"]
        results = []
        for station in self.store.stations.values():
            if not station["open"] or station.get("closed"):
                continue
            variant = d.pick_variant(station, set(snapshot["variants"]))
            config = d.pick_config(required, allowed, station["capabilities"])
            if variant is None or config is None:
                continue
            travel = d.travel_minutes(station, participant.get("zone"))
            if travel is None:
                continue
            ready = max(at_min + travel, snapshot["window"]["start_min"])
            for seg in station["segments"]:
                start = self._earliest_slot(
                    station, seg["name"], duration, ready,
                    snapshot["window"]["end_min"], participant["id"])
                if start is None:
                    continue
                results.append({
                    "station_id": station["id"],
                    "segment": seg["name"],
                    "variant": variant,
                    "config": sorted(config),
                    "start_min": start,
                    "travel_minutes": travel,
                    "free_seats": self.store.free_seats(station, seg["name"],
                                                        start, start + duration),
                })
                break
        results.sort(key=lambda r: (r["travel_minutes"], r["start_min"],
                                    r["station_id"]))
        return results

    def participant_status(self, participant_id: str) -> dict:
        with self.lock:
            participant = self._participant(participant_id)
            cards = [self._card(c["id"]) for c in self.store.cards.values()
                     if c["participant_id"] == participant_id]
            challenges = []
            for card in cards:
                challenge = self.store.challenges.get(card["challenge_id"], {})
                visits = sorted(
                    [self._visit(v["id"]) for v in self.store.visits.values()
                     if v["card_id"] == card["id"]],
                    key=lambda v: (v["planned_start"], v["id"]))
                results = self._results_for_card(card["id"])
                counted = [r for r in results if r["counted"]]
                challenges.append({
                    "card_id": card["id"],
                    "challenge_id": card["challenge_id"],
                    "title": challenge.get("title", card["challenge_id"]),
                    "card": card,
                    "score": self._card_score(card["id"]),
                    "visits": visits,
                    "results": results,
                    "counted": counted,
                    "non_counting_attempts": [r for r in results if not r["counted"]],
                })
            return {"participant": participant,
                    "total_score": sum(c["score"] or 0 for c in challenges),
                    "challenges": challenges}

    def score_view(self, participant_id: str) -> dict:
        status = self.participant_status(participant_id)
        return {
            "participant_id": participant_id,
            "total_score": status["total_score"],
            "challenges": [{
                "card_id": c["card_id"],
                "challenge_id": c["challenge_id"],
                "score": c["score"],
                "card_status": c["card"]["status"],
                "counted_result_id": c["counted"][0]["id"] if c["counted"] else None,
                "counted_station_id": c["counted"][0]["station_id"]
                if c["counted"] else None,
            } for c in status["challenges"]],
        }

    def station_schedule(self, station_id: str) -> dict:
        with self.lock:
            station = self._station(station_id)
            rows = [copy.deepcopy(r) for r in self.store.reservations.values()
                    if r["station_id"] == station_id]
            rows.sort(key=lambda r: (r["start_min"], r["segment"], r["id"]))
            return {"station": station,
                    "segments": [{
                        "name": seg["name"],
                        "capacity": seg["capacity"],
                        "occupancy": [r for r in rows
                                      if r["segment"] == seg["name"]
                                      and r["status"] != "released"],
                    } for seg in station["segments"]]}

    def get_visit(self, visit_id: str) -> dict:
        with self.lock:
            return self._visit(visit_id)

    def get_result(self, result_id: str) -> dict:
        with self.lock:
            return self._stored(RESULTS, result_id, "result")

    def list_stations(self) -> list:
        with self.lock:
            return sorted((self._station(s) for s in self.store.stations),
                          key=lambda s: s["id"])

    def list_challenges(self) -> list:
        with self.lock:
            return sorted((self._challenge(c) for c in self.store.challenges),
                          key=lambda c: c["id"])

    def list_offline_reports(self) -> list:
        with self.lock:
            return sorted((copy.deepcopy(r) for r in self.store.offline_reports.values()),
                          key=lambda r: r["id"])

    def audit_events(self, limit: int = 100) -> dict:
        """Tail of the append-only journal, newest last."""
        with self.lock:
            entries = self.store.events[-max(1, limit):]
            return {"count": len(self.store.events), "events": entries}

    def reset(self) -> None:
        """Wipe live state; used by local runs of the sample scenario."""
        if not self.reset_enabled:
            raise EventError("reset_disabled", "reset is not enabled", 403)
        with self.lock:
            path = self.store.path
            if path and os.path.exists(path):
                os.remove(path)
            self.store = Store(path)
            self._init_roster()
