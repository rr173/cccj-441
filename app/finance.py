"""Venue subsidy settlement and payment receipts.

Money is always handled as integer cents. The finance domain reuses the same
event-sourced journal and service lock as the rest of the backend: every
settlement, payment and idempotency marker is an append-only event, so a
restart rebuilds every record and a retried request can never open a second
payment.
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Optional

from . import domain as d
from .domain import EventError
from .store import PAYMENTS, REQUESTS, SETTLEMENTS, SUBSIDY_RULES

MONEY_UNIT = "cent"
PAYMENT_PENDING = "pending_receipt"
PAYMENT_PAID = "paid"
PAYMENT_RETURNED = "returned"
PAYMENT_TERMINAL = {PAYMENT_PAID, PAYMENT_RETURNED}
RECEIPT_ACTIONS = {PAYMENT_PAID, PAYMENT_RETURNED}


def _fingerprint(payload: dict) -> str:
    """Stable hash of a request body, so a reused id with other args is rejected."""
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class FinanceMixin:
    """Finance operations; mixed into EventService and run under its lock."""

    # ------------------------------------------------------------- rule setup
    def register_subsidy_rule(self, data: dict) -> dict:
        rule_id = d.as_id(d.need(data, "id"), "id")
        with self.lock:
            if self.store.subsidy_rules:
                raise EventError(
                    "subsidy_rule_exists",
                    "the fixed subsidy rule for this event is already registered",
                    409)
            if rule_id in self.store.subsidy_rules:
                raise EventError("subsidy_rule_exists",
                                 "subsidy rule already exists: " + rule_id, 409)
            rule = self._build_subsidy_rule(rule_id, data)
            self._record(SUBSIDY_RULES, rule)
            return self._subsidy_rule(rule_id)

    def get_subsidy_rule(self) -> dict:
        with self.lock:
            rule = self._only_rule()
            return self._subsidy_rule(rule["id"])

    def _subsidy_rule(self, rule_id: str) -> dict:
        return self._stored(SUBSIDY_RULES, rule_id, "subsidy_rule")

    def _only_rule(self) -> dict:
        if not self.store.subsidy_rules:
            raise EventError("subsidy_rule_missing",
                             "no subsidy rule has been registered", 409)
        return next(iter(self.store.subsidy_rules.values()))

    def _build_subsidy_rule(self, rule_id: str, data: dict) -> dict:
        title = data.get("title", rule_id)
        if not isinstance(title, str) or not title:
            raise EventError("invalid_field", "title must be a non-empty string", 422)
        stations = d.need(data, "stations")
        if not isinstance(stations, list) or not stations:
            raise EventError("invalid_field",
                             "stations must be a non-empty list", 422)
        built_stations = []
        seen_stations = set()
        for item in stations:
            if not isinstance(item, dict):
                raise EventError("invalid_field",
                                 "stations entries must be objects", 422)
            station_id = d.as_id(d.need(item, "station_id"), "station_id")
            if station_id not in self.store.stations:
                raise EventError("unknown_station",
                                 "station does not exist: " + station_id, 422)
            if station_id in seen_stations:
                raise EventError("invalid_field",
                                 "duplicate station in rule: " + station_id, 422)
            seen_stations.add(station_id)
            subsidy = d.as_int(d.need(item, "subsidy_cents"),
                               "subsidy_cents", 1)
            venue_id = d.as_id(d.need(item, "venue_id"), "venue_id")
            venue_name = item.get("venue_name", venue_id)
            if not isinstance(venue_name, str) or not venue_name:
                raise EventError("invalid_field",
                                 "venue_name must be a non-empty string", 422)
            built_stations.append({
                "station_id": station_id,
                "venue_id": venue_id,
                "venue_name": venue_name,
                "subsidy_cents": subsidy,
            })
        periods = d.need(data, "periods")
        if not isinstance(periods, list) or not periods:
            raise EventError("invalid_field",
                             "periods must be a non-empty list", 422)
        built_periods = []
        seen_periods = set()
        for item in periods:
            if not isinstance(item, dict):
                raise EventError("invalid_field",
                                 "periods entries must be objects", 422)
            period_id = d.as_id(d.need(item, "id"), "periods.id")
            if period_id in seen_periods:
                raise EventError("invalid_field",
                                 "duplicate period id: " + period_id, 422)
            seen_periods.add(period_id)
            start = d.as_int(d.need(item, "start_min"), "start_min", 0)
            end = d.as_int(d.need(item, "end_min"), "end_min", 0)
            if end <= start:
                raise EventError("invalid_field",
                                 "period %s end_min must exceed start_min" % period_id,
                                 422)
            budget = d.as_int(d.need(item, "budget_cents"),
                              "budget_cents", 0)
            built_periods.append({"id": period_id, "start_min": start,
                                  "end_min": end, "budget_cents": budget})
        # Periods are half-open integer-minute windows and must not overlap.
        ordered = sorted(built_periods, key=lambda p: (p["start_min"], p["id"]))
        for earlier, later in zip(ordered, ordered[1:]):
            if earlier["end_min"] > later["start_min"]:
                raise EventError(
                    "period_overlap",
                    "settlement periods must not overlap: %s and %s"
                    % (earlier["id"], later["id"]), 422)
        return {
            "id": rule_id,
            "title": title,
            "money_unit": MONEY_UNIT,
            "stations": sorted(built_stations, key=lambda s: s["station_id"]),
            "periods": built_periods,
        }

    def _station_rule(self, rule: dict, station_id: str) -> Optional[dict]:
        for item in rule["stations"]:
            if item["station_id"] == station_id:
                return item
        return None

    def _period_for_minute(self, rule: dict, minute: int) -> Optional[dict]:
        for period in rule["periods"]:
            if period["start_min"] <= minute < period["end_min"]:
                return period
        return None

    # ------------------------------------------------------- request registry
    def _request_key(self, kind: str, request_id: str) -> str:
        return kind + ":" + request_id

    def _find_marker(self, kind: str, request_id: str) -> Optional[dict]:
        key = self._request_key(kind, request_id)
        return next((m for m in self.store.request_log.values()
                     if m["request_key"] == key), None)

    def _begin_request(self, kind: str, request_id: str,
                       fingerprint_payload: dict) -> None:
        key = self._request_key(kind, request_id)
        self._record(REQUESTS, {
            "id": self.store.next_id(REQUESTS),
            "request_key": key,
            "kind": kind,
            "request_id": request_id,
            "fingerprint": _fingerprint(fingerprint_payload),
            "record_kind": None,
            "record_id": None,
        })

    def _replay_or_begin(self, kind: str, request_id: str,
                         fingerprint_payload: dict) -> Optional[dict]:
        """Return the stored response for a replay, None for a first request."""
        marker = self._find_marker(kind, request_id)
        fingerprint = _fingerprint(fingerprint_payload)
        if marker is not None:
            if marker["fingerprint"] != fingerprint:
                raise EventError(
                    "request_id_reused",
                    "request id " + request_id + " was already used with "
                    "different parameters", 409)
            record = self.store.collections()[marker["record_kind"]].get(
                marker["record_id"])
            if record is None:  # marker written, business event not yet durable
                raise EventError("request_in_flight",
                                 "request " + request_id
                                 + " was accepted before the service stopped; "
                                 "retry once it completes", 409)
            return {"replayed": True, "record_kind": marker["record_kind"],
                    "record": copy.deepcopy(record)}
        self._begin_request(kind, request_id, fingerprint_payload)
        return None

    def _finish_request(self, kind: str, request_id: str,
                        record_kind: str, record_id: str) -> None:
        key = self._request_key(kind, request_id)
        marker = next(m for m in self.store.request_log.values()
                      if m["request_key"] == key)
        marker = copy.deepcopy(marker)
        marker["record_kind"] = record_kind
        marker["record_id"] = record_id
        self._record(REQUESTS, marker)

    # ------------------------------------------------------------- settlement
    def settle_subsidies(self, data: dict) -> dict:
        request_id = d.as_id(d.need(data, "request_id"), "request_id")
        cutoff = d.as_int(d.need(data, "cutoff_min"), "cutoff_min", 0)
        with self.lock:
            rule = self._only_rule()
            # An exact replay is recognized before any new-state validation
            # (including the monotonic cutoff rule), so a retried business
            # request always returns its first accepted result.
            replay = self._recognize_settlement_replay(request_id, data)
            if replay is not None:
                return replay
            prior = sorted(self.store.settlements.values(),
                           key=lambda s: (s["cutoff_min"], s["seq"]))
            if prior and cutoff < prior[-1]["cutoff_min"]:
                raise EventError(
                    "cutoff_before_previous",
                    "cutoff_min %d must be >= the previous settlement cutoff %d"
                    % (cutoff, prior[-1]["cutoff_min"]), 409)
            self._begin_request("settlement", request_id, data)
            basis = self._compute_basis(rule, cutoff)
            previous = prior[-1] if prior else None
            venue_rows, planned_payments = self._settle_venues(
                rule, basis, previous, cutoff, request_id)
            settlement_id = self.store.next_id(SETTLEMENTS)
            for payment in planned_payments:
                payment["settlement_id"] = settlement_id
                self._record(PAYMENTS, payment)
            settlement = {
                "id": settlement_id,
                "request_id": request_id,
                "cutoff_min": cutoff,
                "money_unit": MONEY_UNIT,
                "seq": len(self.store.events) + 1,
                "rule_id": rule["id"],
                "periods": self._period_blocks(rule, basis, cutoff),
                "entries": basis,
                "venues": venue_rows,
                "changes": self._diff_entries(
                    previous["entries"] if previous else [], basis),
                "previous_settlement_id": previous["id"] if previous else None,
                "payment_ids": [p["id"] for p in planned_payments],
            }
            stored = self._record(SETTLEMENTS, settlement)
            self._finish_request("settlement", request_id, SETTLEMENTS,
                                 settlement_id)
            return {"settlement": copy.deepcopy(stored), "replayed": False,
                    "payments": self._settlement_payments(stored)}

    def _recognize_settlement_replay(self, request_id: str,
                                     data: dict) -> Optional[dict]:
        marker = self._find_marker("settlement", request_id)
        if marker is not None:
            hit = self._replay_or_begin("settlement", request_id, data)
            if hit is None:
                return None
            return {"settlement": hit["record"], "replayed": True,
                    "payments": self._settlement_payments(hit["record"])}
        # Defensive: even without a marker, a request id must never open a
        # second settlement (e.g. a journal rebuilt from partial events).
        existing = self._settlement_by_request(request_id)
        if existing is not None:
            return {"settlement": existing, "replayed": True,
                    "payments": self._settlement_payments(existing)}
        return None

    def get_settlement(self, settlement_id: str) -> dict:
        with self.lock:
            settlement = self._stored(SETTLEMENTS, settlement_id, "settlement")
            return {"settlement": settlement,
                    "payments": self._settlement_payments(settlement)}

    def list_settlements(self) -> dict:
        with self.lock:
            rows = sorted((copy.deepcopy(s)
                           for s in self.store.settlements.values()),
                          key=lambda s: (s["cutoff_min"], s["seq"], s["id"]))
            return {"settlements": rows}

    def _settlement_by_request(self, request_id: str) -> Optional[dict]:
        for settlement in self.store.settlements.values():
            if settlement.get("request_id") == request_id:
                return copy.deepcopy(settlement)
        return None

    def _settlement_payment_records(self, settlement: dict) -> list:
        rows = [copy.deepcopy(p) for p in self.store.payments.values()
                if p.get("settlement_id") == settlement["id"]]
        return sorted(rows, key=lambda p: (p["venue_id"], p["id"]))

    def _settlement_payments(self, settlement: dict) -> list:
        return self._settlement_payment_records(settlement)

    # ------------------------------------------------------------ basis logic
    def _compute_basis(self, rule: dict, cutoff: int) -> list:
        """Recompute every eligible subsidy entry from the results accepted now."""
        entries = []
        for card in sorted(self.store.cards.values(), key=lambda c: c["id"]):
            counted = [r for r in self.store.results.values()
                       if r["card_id"] == card["id"] and r["counted"]]
            if not counted:
                continue  # no result the current scoring rule counts -> no subsidy
            result = sorted(counted, key=lambda r: r["seq"])[-1]
            visit = self.store.visits.get(result["visit_id"])
            if visit is None:
                continue
            station_rule = self._station_rule(rule, result["station_id"])
            if station_rule is None:
                continue  # station outside the subsidized scope
            actual_start = self._effective_start(visit)
            period = self._period_for_minute(rule, actual_start)
            if period is None or period["end_min"] > cutoff:
                continue  # outside any period, or its period is not yet due
            actual_end = visit.get("end_min")
            if actual_end is None:
                actual_end = visit["planned_end"]
            entries.append({
                "card_id": card["id"],
                "participant_id": card["participant_id"],
                "result_id": result["id"],
                "result_seq": result["seq"],
                "score": result["score"],
                "result_revision": result.get("revision", 0),
                "revisions": self._result_revisions(result["id"]),
                "visit_id": visit["id"],
                "visit_source": visit.get("source", "online"),
                "station_id": result["station_id"],
                "venue_id": station_rule["venue_id"],
                "venue_name": station_rule["venue_name"],
                "period_id": period["id"],
                "actual_start_min": actual_start,
                "actual_end_min": actual_end,
                "subsidy_cents": station_rule["subsidy_cents"],
                "paid_from_budget": False,
                "skipped_reason": None,
            })
        return self._allocate_budgets(rule, entries)

    def _allocate_budgets(self, rule: dict, entries: list) -> list:
        """Greedy per-period budget; budgets never cross period boundaries."""
        by_period: dict = {}
        for entry in entries:
            by_period.setdefault(entry["period_id"], []).append(entry)
        for period in rule["periods"]:
            rows = by_period.get(period["id"], [])
            rows.sort(key=lambda e: (e["actual_start_min"], e["card_id"]))
            remaining = period["budget_cents"]
            for entry in rows:
                if remaining < entry["subsidy_cents"]:
                    entry["paid_from_budget"] = False
                    entry["skipped_reason"] = "insufficient_period_budget"
                    continue
                entry["paid_from_budget"] = True
                entry["skipped_reason"] = None
                remaining -= entry["subsidy_cents"]
        ordered = []
        for period in rule["periods"]:
            ordered.extend(by_period.get(period["id"], []))
        return ordered

    def _result_revisions(self, result_id: str) -> list:
        rows = [copy.deepcopy(r) for r in self.store.revisions.values()
                if r["result_id"] == result_id]
        return sorted(rows, key=lambda r: r["revision_number"])

    def _period_blocks(self, rule: dict, entries: list, cutoff: int) -> list:
        blocks = []
        for period in rule["periods"]:
            if period["end_min"] > cutoff:
                continue
            rows = [e for e in entries if e["period_id"] == period["id"]]
            spent = sum(e["subsidy_cents"] for e in rows if e["paid_from_budget"])
            blocks.append({
                "period_id": period["id"],
                "start_min": period["start_min"],
                "end_min": period["end_min"],
                "budget_cents": period["budget_cents"],
                "budget_spent_cents": spent,
                "budget_remaining_cents": period["budget_cents"] - spent,
                "eligible_cards": len(rows),
                "paid_cards": len([e for e in rows if e["paid_from_budget"]]),
                "skipped_cards": len([e for e in rows if not e["paid_from_budget"]]),
            })
        return blocks

    # --------------------------------------------------------- venue accounting
    def _venue_position(self, venue_id: str) -> dict:
        """Occupied money for a venue across all payments on record."""
        rows = [p for p in self.store.payments.values()
                if p["venue_id"] == venue_id]
        pending = sum(p["amount_cents"] for p in rows
                      if p["status"] == PAYMENT_PENDING)
        paid = sum(p["amount_cents"] for p in rows
                   if p["status"] == PAYMENT_PAID)
        returned = sum(p["amount_cents"] for p in rows
                       if p["status"] == PAYMENT_RETURNED)
        return {"paid_cents": paid, "pending_receipt_cents": pending,
                "returned_cents": returned,
                "occupied_cents": paid + pending}

    def _settle_venues(self, rule: dict, entries: list,
                       previous: Optional[dict], cutoff: int,
                       request_id: str) -> tuple[list, list]:
        cumulative: dict = {}
        names: dict = {}
        for entry in entries:
            cumulative[entry["venue_id"]] = cumulative.get(
                entry["venue_id"], 0) + (
                entry["subsidy_cents"] if entry["paid_from_budget"] else 0)
            names[entry["venue_id"]] = entry["venue_name"]
        venue_ids = set(cumulative)
        for payment in self.store.payments.values():
            venue_ids.add(payment["venue_id"])
            names.setdefault(payment["venue_id"], payment.get("venue_name",
                                                              payment["venue_id"]))
        if previous:
            for row in previous["venues"]:
                venue_ids.add(row["venue_id"])
                names.setdefault(row["venue_id"], row.get("venue_name",
                                                           row["venue_id"]))
        rows = []
        new_payments = []
        for venue_id in sorted(venue_ids):
            position = self._venue_position(venue_id)
            accrued = cumulative.get(venue_id, 0)
            prior_accrued = 0
            if previous:
                for row in previous["venues"]:
                    if row["venue_id"] == venue_id:
                        prior_accrued = row["accrued_subsidy_cents"]
                        break
            balance = accrued - position["occupied_cents"]
            row = {
                "venue_id": venue_id,
                "venue_name": names.get(venue_id, venue_id),
                "accrued_subsidy_cents": accrued,
                "previous_accrued_cents": prior_accrued,
                "delta_cents": accrued - prior_accrued,
                "paid_cents": position["paid_cents"],
                "pending_receipt_cents": position["pending_receipt_cents"],
                "returned_cents": position["returned_cents"],
                "occupied_cents": position["occupied_cents"],
                "balance_cents": balance,
                "new_payment_cents": 0,
                "new_payment_id": None,
                "deduction_cents": 0,
            }
            if balance > 0:
                payment = {
                    "id": self.store.next_id(PAYMENTS),
                    "venue_id": venue_id,
                    "venue_name": names.get(venue_id, venue_id),
                    "amount_cents": balance,
                    "money_unit": MONEY_UNIT,
                    "status": PAYMENT_PENDING,
                    "request_id": request_id,
                    "settlement_id": None,
                    "created_cutoff_min": cutoff,
                    "receipt": None,
                }
                new_payments.append(payment)
                row["new_payment_cents"] = balance
                row["new_payment_id"] = payment["id"]
            elif balance < 0:
                row["deduction_cents"] = -balance
            rows.append(row)
        return rows, new_payments

    # ------------------------------------------------------------- comparison
    def _diff_entries(self, old: list, new: list) -> list:
        """Per-card changes against the previous settlement's basis."""
        def key(entry):
            return entry["card_id"]

        old_map = {key(e): e for e in old}
        new_map = {key(e): e for e in new}
        changes = []
        for card_id in sorted(set(old_map) | set(new_map)):
            before = old_map.get(card_id)
            after = new_map.get(card_id)
            if before is None and after is not None:
                kind = "added"
            elif before is not None and after is None:
                kind = "removed"
            elif before["period_id"] != after["period_id"]:
                kind = "period_changed"
            elif before["venue_id"] != after["venue_id"]:
                kind = "venue_changed"
            elif before["result_id"] != after["result_id"] \
                    or before["result_revision"] != after["result_revision"]:
                kind = "result_revised"
            elif before["paid_from_budget"] != after["paid_from_budget"]:
                kind = "payment_toggled"
            elif before["subsidy_cents"] != after["subsidy_cents"]:
                kind = "rate_changed"
            else:
                continue
            changes.append({
                "change": kind,
                "card_id": card_id,
                "before": copy.deepcopy(before),
                "after": copy.deepcopy(after),
            })
        return changes

    # --------------------------------------------------------------- receipts
    def confirm_payment(self, payment_id: str, data: dict) -> dict:
        request_id = d.as_id(d.need(data, "request_id"), "request_id")
        action = d.as_id(d.need(data, "action"), "action")
        if action not in RECEIPT_ACTIONS:
            raise EventError("invalid_field",
                             "action must be 'paid' or 'returned'", 422)
        note = data.get("note", "")
        if not isinstance(note, str):
            raise EventError("invalid_field", "note must be a string", 422)
        with self.lock:
            payment = self._stored(PAYMENTS, payment_id, "payment")
            # A replay of an accepted receipt always returns the first result,
            # even though the payment is now in a terminal state.
            marker = self._find_marker("receipt", request_id)
            if marker is not None:
                return self._replay_receipt(marker, data, payment_id)
            existing_receipt = self._receipt_by_request(request_id)
            if existing_receipt is not None:
                if existing_receipt["id"] != payment_id:
                    raise EventError(
                        "request_id_reused",
                        "request id " + request_id + " belongs to payment "
                        + existing_receipt["id"], 409)
                return {"payment": existing_receipt, "replayed": True}
            # A brand-new receipt request cannot touch a finished payment.
            if payment["status"] in PAYMENT_TERMINAL:
                raise EventError(
                    "payment_terminal",
                    "payment " + payment_id + " is already " + payment["status"],
                    409)
            self._begin_request("receipt", request_id, data)
            payment = copy.deepcopy(payment)
            payment["status"] = action
            payment["receipt"] = {
                "action": action,
                "request_id": request_id,
                "note": note,
            }
            stored = self._record(PAYMENTS, payment)
            self._finish_request("receipt", request_id, PAYMENTS, payment_id)
            return {"payment": copy.deepcopy(stored), "replayed": False}

    def _replay_receipt(self, marker: dict, data: dict,
                        payment_id: str) -> dict:
        if marker["fingerprint"] != _fingerprint(data):
            raise EventError(
                "request_id_reused",
                "request id " + marker["request_id"]
                + " was already used with different parameters", 409)
        if marker["record_kind"] is None:
            raise EventError(
                "request_in_flight",
                "request " + marker["request_id"]
                + " was accepted before the service stopped; retry later", 409)
        record = self.store.collections()[marker["record_kind"]].get(
            marker["record_id"])
        if record is None:
            raise EventError("request_in_flight",
                             "request " + marker["request_id"]
                             + " has no durable receipt yet", 409)
        if record["id"] != payment_id:
            raise EventError(
                "request_id_reused",
                "request id " + marker["request_id"] + " belongs to payment "
                + record["id"], 409)
        return {"payment": copy.deepcopy(record), "replayed": True}

    def _receipt_by_request(self, request_id: str) -> Optional[dict]:
        for payment in self.store.payments.values():
            receipt = payment.get("receipt")
            if receipt and receipt.get("request_id") == request_id:
                return copy.deepcopy(payment)
        return None

    def get_payment(self, payment_id: str) -> dict:
        with self.lock:
            return self._stored(PAYMENTS, payment_id, "payment")

    def list_payments(self, venue_id: Optional[str] = None) -> dict:
        with self.lock:
            rows = [copy.deepcopy(p) for p in self.store.payments.values()
                    if venue_id is None or p["venue_id"] == venue_id]
            rows.sort(key=lambda p: (p["created_cutoff_min"], p["id"]))
            return {"payments": rows}

    # ------------------------------------------------------------ live summary
    def finance_overview(self, cutoff_min: Optional[int] = None) -> dict:
        """Live, un-settled view: recompute the basis against current results."""
        with self.lock:
            rule = self._only_rule()
            if cutoff_min is None:
                cutoff_min = max((p["end_min"] for p in rule["periods"]),
                                 default=0)
            cutoff_min = d.as_int(cutoff_min, "cutoff_min", 0)
            entries = self._compute_basis(rule, cutoff_min)
            accrued: dict = {}
            names: dict = {}
            for entry in entries:
                if entry["paid_from_budget"]:
                    accrued[entry["venue_id"]] = accrued.get(
                        entry["venue_id"], 0) + entry["subsidy_cents"]
                names[entry["venue_id"]] = entry["venue_name"]
            venue_ids = set(accrued) | {p["venue_id"]
                                        for p in self.store.payments.values()}
            venues = []
            for venue_id in sorted(venue_ids):
                position = self._venue_position(venue_id)
                amount = accrued.get(venue_id, 0)
                venues.append({
                    "venue_id": venue_id,
                    "venue_name": names.get(venue_id, venue_id),
                    "accrued_subsidy_cents": amount,
                    "paid_cents": position["paid_cents"],
                    "pending_receipt_cents": position["pending_receipt_cents"],
                    "returned_cents": position["returned_cents"],
                    "available_balance_cents":
                        amount - position["occupied_cents"],
                })
            return {
                "rule_id": rule["id"],
                "cutoff_min": cutoff_min,
                "money_unit": MONEY_UNIT,
                "view": "live_recomputed_not_a_settlement",
                "venues": venues,
                "entries": entries,
                "settlements": [
                    {"id": s["id"], "cutoff_min": s["cutoff_min"],
                     "request_id": s["request_id"]}
                    for s in sorted(self.store.settlements.values(),
                                    key=lambda s: (s["cutoff_min"], s["seq"]))],
            }
