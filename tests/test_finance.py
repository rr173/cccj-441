"""Tests for venue subsidy settlement, budgets and payment receipts."""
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
from app.server import build_server, seed
from app.service import EventService

SCENARIO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "samples", "scenario.json")


def fresh(path=None):
    service = EventService(path)
    seed(service, SCENARIO)
    return service


def rule():
    return {
        "id": "sub-1",
        "title": "Experience event subsidies",
        "stations": [
            {"station_id": "north", "venue_id": "venue-north",
             "venue_name": "North Venue", "subsidy_cents": 500},
            {"station_id": "west", "venue_id": "venue-west",
             "venue_name": "West Venue", "subsidy_cents": 600},
            {"station_id": "east", "venue_id": "venue-east",
             "venue_name": "East Venue", "subsidy_cents": 400},
            {"station_id": "south", "venue_id": "venue-south",
             "venue_name": "South Venue", "subsidy_cents": 300},
        ],
        "periods": [
            {"id": "p1", "start_min": 0, "end_min": 100,
             "budget_cents": 2000},
            {"id": "p2", "start_min": 100, "end_min": 200,
             "budget_cents": 900},
            {"id": "p3", "start_min": 200, "end_min": 300,
             "budget_cents": 0},
        ],
    }


def scored_visit(svc, participant, station, start, score=80,
                 challenge="speed", actual_start=None, segment=None):
    card = svc.issue_card({"participant_id": participant,
                           "challenge_id": challenge})
    admit = {"station_id": station, "start_min": start}
    if segment:
        admit["segment"] = segment
    visit = svc.admit(card["id"], admit)
    if actual_start is not None:
        svc.start(visit["id"], {"at_min": actual_start})
    svc.complete(visit["id"], {"score": score})
    return card, visit


def extra_attempt(svc, card, station, start, score, segment=None):
    """Another attempt on an existing card; only the best result ever counts."""
    admit = {"station_id": station, "start_min": start}
    if segment:
        admit["segment"] = segment
    visit = svc.admit(card["id"], admit)
    svc.complete(visit["id"], {"score": score})
    return visit


class SubsidyRuleTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()

    def test_register_and_query_rule(self):
        stored = self.svc.register_subsidy_rule(rule())
        self.assertEqual(stored["money_unit"], "cent")
        self.assertEqual(len(stored["stations"]), 4)
        self.assertEqual(self.svc.get_subsidy_rule()["id"], "sub-1")

    def test_only_one_fixed_rule_per_event(self):
        self.svc.register_subsidy_rule(rule())
        with self.assertRaises(EventError) as ctx:
            self.svc.register_subsidy_rule(rule())
        self.assertEqual(ctx.exception.code, "subsidy_rule_exists")

    def test_subsidy_must_be_positive_and_budget_non_negative(self):
        bad = rule()
        bad["stations"][0]["subsidy_cents"] = 0
        with self.assertRaises(EventError) as ctx:
            self.svc.register_subsidy_rule(bad)
        self.assertEqual(ctx.exception.code, "invalid_field")
        bad = rule()
        bad["periods"][0]["budget_cents"] = -1
        with self.assertRaises(EventError):
            self.svc.register_subsidy_rule(bad)

    def test_periods_must_not_overlap(self):
        bad = rule()
        bad["periods"][1]["start_min"] = 90
        with self.assertRaises(EventError) as ctx:
            self.svc.register_subsidy_rule(bad)
        self.assertEqual(ctx.exception.code, "period_overlap")
        # Touching half-open endpoints are fine.
        ok = rule()
        ok["periods"] = [{"id": "a", "start_min": 0, "end_min": 50,
                          "budget_cents": 100},
                         {"id": "b", "start_min": 50, "end_min": 100,
                          "budget_cents": 100}]
        self.svc.register_subsidy_rule(ok)

    def test_unknown_station_rejected(self):
        bad = rule()
        bad["stations"].append({"station_id": "ghost", "venue_id": "v",
                                "subsidy_cents": 100})
        with self.assertRaises(EventError) as ctx:
            self.svc.register_subsidy_rule(bad)
        self.assertEqual(ctx.exception.code, "unknown_station")


class SettlementBasisTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        self.svc.register_subsidy_rule(rule())

    def test_counted_result_is_assigned_by_actual_start_and_station(self):
        _, visit = scored_visit(self.svc, "alice", "north", 10,
                                actual_start=12)
        out = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        entry = out["settlement"]["entries"][0]
        self.assertEqual(entry["station_id"], "north")
        self.assertEqual(entry["venue_id"], "venue-north")
        self.assertEqual(entry["period_id"], "p1")
        self.assertEqual(entry["actual_start_min"], 12)
        self.assertEqual(entry["subsidy_cents"], 500)
        self.assertTrue(entry["paid_from_budget"])

    def test_no_counted_result_means_no_subsidy(self):
        card = self.svc.issue_card({"participant_id": "bob",
                                    "challenge_id": "speed"})
        visit = self.svc.admit(card["id"], {"station_id": "north",
                                            "start_min": 10})
        self.svc.complete(visit["id"], {"config_met": False})
        out = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        self.assertEqual(out["settlement"]["entries"], [])
        self.assertEqual(out["settlement"]["venues"], [])

    def test_station_outside_scope_is_ignored(self):
        # All four stations are in the rule here; build a narrower rule instead.
        svc = fresh()
        svc.register_subsidy_rule({
            "id": "narrow",
            "stations": [{"station_id": "north", "venue_id": "venue-north",
                          "subsidy_cents": 500}],
            "periods": [{"id": "p1", "start_min": 0, "end_min": 300,
                         "budget_cents": 10000}],
        })
        scored_visit(svc, "bob", "east", 10, segment="hall")
        out = svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 300})
        self.assertEqual(out["settlement"]["entries"], [])

    def test_periods_not_due_are_excluded_until_cutoff_covers_them(self):
        scored_visit(self.svc, "bob", "north", 150)  # lands in p2
        early = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 150})
        # p2 ends at 200, so nothing is due at cutoff 150.
        self.assertEqual(early["settlement"]["entries"], [])
        due = self.svc.settle_subsidies(
            {"request_id": "r2", "cutoff_min": 200})
        self.assertEqual(due["settlement"]["entries"][0]["period_id"], "p2")

    def test_cutoff_cannot_go_backwards(self):
        self.svc.settle_subsidies({"request_id": "r1", "cutoff_min": 200})
        with self.assertRaises(EventError) as ctx:
            self.svc.settle_subsidies(
                {"request_id": "r2", "cutoff_min": 199})
        self.assertEqual(ctx.exception.code, "cutoff_before_previous")
        # The same cutoff is allowed for corrections and late reports.
        again = self.svc.settle_subsidies(
            {"request_id": "r2", "cutoff_min": 200})
        self.assertFalse(again["replayed"])


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        self.svc.register_subsidy_rule(rule())

    def test_budget_pays_in_start_then_card_order_and_skips_shortfalls(self):
        # p2 budget is 900. Greedy order by actual start, then card id:
        # 110 east 400 (pay, 500 left), 120 west 600 (skip, does not fit),
        # 130 east 400 (pay, 100 left), 140 south 300 (skip, does not fit).
        # A skipped card never blocks later, smaller cards.
        scored_visit(self.svc, "alice", "east", 110, segment="hall")
        scored_visit(self.svc, "bob", "west", 120)
        scored_visit(self.svc, "carol", "east", 130, segment="hall")
        scored_visit(self.svc, "frank", "south", 140)
        out = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        entries = {e["card_id"]: e for e in out["settlement"]["entries"]}
        order = [e["card_id"] for e in out["settlement"]["entries"]]
        self.assertEqual(order, sorted(order, key=lambda cid: (
            entries[cid]["actual_start_min"], cid)))
        paid = {e["participant_id"] for e in out["settlement"]["entries"]
                if e["paid_from_budget"]}
        skipped = {e["participant_id"] for e in out["settlement"]["entries"]
                   if not e["paid_from_budget"]}
        self.assertEqual(paid, {"alice", "carol"})
        self.assertEqual(skipped, {"bob", "frank"})
        self.assertTrue(all(e["skipped_reason"] == "insufficient_period_budget"
                            for e in out["settlement"]["entries"]
                            if not e["paid_from_budget"]))
        block = [p for p in out["settlement"]["periods"]
                 if p["period_id"] == "p2"][0]
        self.assertEqual(block["budget_spent_cents"], 800)
        self.assertEqual(block["budget_remaining_cents"], 100)
        self.assertEqual(block["paid_cards"], 2)
        self.assertEqual(block["skipped_cards"], 2)

    def test_tie_breaks_by_card_id_at_the_same_start_minute(self):
        # Tight budget 500: at the same start minute, card id order decides.
        svc = fresh()
        svc.register_subsidy_rule({
            "id": "tight",
            "stations": [
                {"station_id": "north", "venue_id": "venue-north",
                 "subsidy_cents": 500},
                {"station_id": "west", "venue_id": "venue-west",
                 "subsidy_cents": 600}],
            "periods": [{"id": "p2", "start_min": 100, "end_min": 200,
                         "budget_cents": 500}],
        })
        card_b, _ = scored_visit(svc, "bob", "north", 110)
        card_a, _ = scored_visit(svc, "alice", "west", 110)
        out = svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        entries = out["settlement"]["entries"]
        self.assertEqual([e["card_id"] for e in entries],
                         sorted([card_b["id"], card_a["id"]]))
        self.assertTrue(entries[0]["paid_from_budget"])
        self.assertFalse(entries[1]["paid_from_budget"])

    def test_zero_budget_period_pays_nobody(self):
        scored_visit(self.svc, "erin", "north", 210)
        out = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 300})
        entry = [e for e in out["settlement"]["entries"]
                 if e["period_id"] == "p3"][0]
        self.assertFalse(entry["paid_from_budget"])
        self.assertEqual(entry["skipped_reason"],
                         "insufficient_period_budget")

    def test_budget_does_not_cross_periods(self):
        # p1 leaves plenty of budget; p3 has zero and cannot borrow it.
        scored_visit(self.svc, "alice", "north", 20)
        scored_visit(self.svc, "bob", "north", 220)
        out = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 300})
        by_card = {e["participant_id"]: e for e in out["settlement"]["entries"]}
        self.assertTrue(by_card["alice"]["paid_from_budget"])
        self.assertFalse(by_card["bob"]["paid_from_budget"])

    def test_moving_one_card_reopens_budget_for_another_in_the_same_period(self):
        # p2 budget 900. Alice's north result (500) is counted first at 110;
        # Bob's west result (600) at 120 then cannot be fully paid.
        alice_card, _ = scored_visit(self.svc, "alice", "north", 110)
        scored_visit(self.svc, "bob", "west", 120)
        first = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        bob_before = [e for e in first["settlement"]["entries"]
                      if e["participant_id"] == "bob"][0]
        self.assertFalse(bob_before["paid_from_budget"])
        # Alice's better attempt moves her counted result into p1; her p2
        # claim disappears, so Bob's 600 now fits the p2 budget on re-settle.
        extra_attempt(self.svc, alice_card, "north", 40, score=95)
        second = self.svc.settle_subsidies(
            {"request_id": "r2", "cutoff_min": 200})
        bob_after = [e for e in second["settlement"]["entries"]
                     if e["participant_id"] == "bob"][0]
        self.assertTrue(bob_after["paid_from_budget"])
        toggled = [c for c in second["settlement"]["changes"]
                   if c["change"] == "payment_toggled"]
        self.assertTrue(any(c["card_id"] == bob_after["card_id"]
                            for c in toggled))


class SettlementAccountingTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        self.svc.register_subsidy_rule(rule())

    def test_venue_totals_open_one_pending_payment_each(self):
        scored_visit(self.svc, "alice", "north", 20)   # 500
        scored_visit(self.svc, "bob", "west", 30)      # 600
        out = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        venues = {v["venue_id"]: v for v in out["settlement"]["venues"]}
        self.assertEqual(venues["venue-north"]["new_payment_cents"], 500)
        self.assertEqual(venues["venue-west"]["new_payment_cents"], 600)
        self.assertEqual(venues["venue-north"]["occupied_cents"], 0)
        statuses = {p["venue_id"]: p["status"] for p in out["payments"]}
        self.assertEqual(set(statuses.values()), {"pending_receipt"})

    def test_paid_and_pending_occupy_future_settlements(self):
        scored_visit(self.svc, "alice", "north", 20)
        first = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        payment = first["payments"][0]
        self.svc.confirm_payment(payment["id"],
                                 {"request_id": "rc-1", "action": "paid"})
        # Same money accrued again conceptually: cumulative still 500, paid 500
        # -> balance zero, no new payment.
        second = self.svc.settle_subsidies(
            {"request_id": "r2", "cutoff_min": 200})
        venue = [v for v in second["settlement"]["venues"]
                 if v["venue_id"] == "venue-north"][0]
        self.assertEqual(venue["balance_cents"], 0)
        self.assertIsNone(venue["new_payment_id"])
        self.assertEqual(venue["paid_cents"], 500)
        self.assertEqual(second["payments"], [])

    def test_negative_balance_is_a_deduction_then_recovered(self):
        card, _ = scored_visit(self.svc, "alice", "north", 20)  # 500 at north
        first = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        payment = first["payments"][0]
        self.svc.confirm_payment(payment["id"],
                                 {"request_id": "rc-1", "action": "paid"})
        # A better attempt on the same card moves the counted result to West.
        west_visit = extra_attempt(self.svc, card, "west", 40, score=99)
        # A referee then adjusts that new counted score, exercising revisions
        # on the result that now owns the subsidy.
        result = self.svc.get_card(card["id"])["counted_results"][0]
        self.assertEqual(result["station_id"], "west")
        self.svc.correct_result(result["id"], {"score": 100, "referee": "judge-1",
                                               "reason": "late score sheet"})
        second = self.svc.settle_subsidies(
            {"request_id": "r2", "cutoff_min": 200})
        venues = {v["venue_id"]: v for v in second["settlement"]["venues"]}
        self.assertEqual(venues["venue-north"]["balance_cents"], -500)
        self.assertEqual(venues["venue-north"]["deduction_cents"], 500)
        self.assertIsNone(venues["venue-north"]["new_payment_id"])
        self.assertEqual(venues["venue-west"]["new_payment_cents"], 600)
        # Later a fresh North subsidy first absorbs the carried deduction.
        scored_visit(self.svc, "bob", "north", 60)
        third = self.svc.settle_subsidies(
            {"request_id": "r3", "cutoff_min": 200})
        north = [v for v in third["settlement"]["venues"]
                 if v["venue_id"] == "venue-north"][0]
        self.assertEqual(north["accrued_subsidy_cents"], 500)
        self.assertEqual(north["occupied_cents"], 500)
        self.assertEqual(north["balance_cents"], 0)
        self.assertIsNone(north["new_payment_id"])

    def test_returned_payment_releases_occupation(self):
        scored_visit(self.svc, "alice", "north", 20)
        first = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        payment = first["payments"][0]
        self.svc.confirm_payment(payment["id"],
                                 {"request_id": "rc-1", "action": "returned"})
        second = self.svc.settle_subsidies(
            {"request_id": "r2", "cutoff_min": 200})
        north = [v for v in second["settlement"]["venues"]
                 if v["venue_id"] == "venue-north"][0]
        self.assertEqual(north["returned_cents"], 500)
        self.assertEqual(north["occupied_cents"], 0)
        self.assertEqual(north["new_payment_cents"], 500)
        self.assertEqual(len(second["payments"]), 1)


class ChangeDiffTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        self.svc.register_subsidy_rule(rule())

    def test_correction_moving_venue_is_recorded_as_change(self):
        card, north_visit = scored_visit(
            self.svc, "alice", "north", 20, score=70)
        first = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        # A better attempt on the same card at West becomes the counted result.
        extra_attempt(self.svc, card, "west", 40, score=90)
        second = self.svc.settle_subsidies(
            {"request_id": "r2", "cutoff_min": 200})
        change = [c for c in second["settlement"]["changes"]
                  if c["card_id"] == card["id"]][0]
        self.assertEqual(change["change"], "venue_changed")
        self.assertEqual(change["before"]["venue_id"], "venue-north")
        self.assertEqual(change["after"]["venue_id"], "venue-west")
        self.assertEqual(first["settlement"]["id"],
                         second["settlement"]["previous_settlement_id"])
        # The old settlement still explains exactly why it paid North.
        old = self.svc.get_settlement(first["settlement"]["id"])
        old_entry = [e for e in old["settlement"]["entries"]
                     if e["card_id"] == card["id"]][0]
        self.assertEqual(old_entry["venue_id"], "venue-north")

    def test_revision_of_counted_result_is_visible_in_basis(self):
        card, visit = scored_visit(self.svc, "bob", "north", 20, score=60)
        self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        result = self.svc.get_card(card["id"])["counted_results"][0]
        self.svc.correct_result(result["id"], {"score": 61, "referee": "judge-1",
                                               "reason": "penalty review"})
        second = self.svc.settle_subsidies(
            {"request_id": "r2", "cutoff_min": 200})
        entry = second["settlement"]["entries"][0]
        self.assertEqual(entry["result_revision"], 1)
        self.assertEqual(entry["revisions"][0]["old_score"], 60)
        self.assertEqual(entry["revisions"][0]["new_score"], 61)
        change = second["settlement"]["changes"][0]
        self.assertEqual(change["change"], "result_revised")


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        self.svc.register_subsidy_rule(rule())
        scored_visit(self.svc, "alice", "north", 20)
        self.payment = self.svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})["payments"][0]

    def test_confirm_paid_and_returned(self):
        out = self.svc.confirm_payment(
            self.payment["id"],
            {"request_id": "rc-1", "action": "paid", "note": "bank ok"})
        self.assertFalse(out["replayed"])
        self.assertEqual(out["payment"]["status"], "paid")
        self.assertEqual(out["payment"]["receipt"]["note"], "bank ok")

    def test_terminal_payment_cannot_change(self):
        self.svc.confirm_payment(
            self.payment["id"], {"request_id": "rc-1", "action": "paid"})
        with self.assertRaises(EventError) as ctx:
            self.svc.confirm_payment(
                self.payment["id"],
                {"request_id": "rc-2", "action": "returned"})
        self.assertEqual(ctx.exception.code, "payment_terminal")

    def test_invalid_action_rejected(self):
        with self.assertRaises(EventError):
            self.svc.confirm_payment(
                self.payment["id"],
                {"request_id": "rc-x", "action": "exploded"})

    def test_receipt_replays_and_cross_payment_reuse_rejected(self):
        first = self.svc.confirm_payment(
            self.payment["id"], {"request_id": "rc-1", "action": "paid"})
        again = self.svc.confirm_payment(
            self.payment["id"], {"request_id": "rc-1", "action": "paid"})
        self.assertTrue(again["replayed"])
        self.assertEqual(again["payment"]["id"], first["payment"]["id"])
        # Another payment reusing the same request id is refused.
        scored_visit(self.svc, "bob", "west", 30)
        second = self.svc.settle_subsidies(
            {"request_id": "r2", "cutoff_min": 200})
        other = second["payments"][0]
        with self.assertRaises(EventError) as ctx:
            self.svc.confirm_payment(
                other["id"], {"request_id": "rc-1", "action": "paid"})
        self.assertEqual(ctx.exception.code, "request_id_reused")


class IdempotencyAndJournalTests(unittest.TestCase):
    def test_settlement_replay_returns_first_result_without_new_payment(self):
        svc = fresh()
        svc.register_subsidy_rule(rule())
        scored_visit(svc, "alice", "north", 20)
        first = svc.settle_subsidies(
            {"request_id": "dup", "cutoff_min": 200})
        second = svc.settle_subsidies(
            {"request_id": "dup", "cutoff_min": 200})
        self.assertTrue(second["replayed"])
        self.assertEqual(second["settlement"]["id"],
                         first["settlement"]["id"])
        self.assertEqual(len(svc.list_payments()["payments"]), 1)

    def test_same_request_id_with_other_params_rejected(self):
        svc = fresh()
        svc.register_subsidy_rule(rule())
        svc.settle_subsidies({"request_id": "dup", "cutoff_min": 200})
        with self.assertRaises(EventError) as ctx:
            svc.settle_subsidies({"request_id": "dup", "cutoff_min": 250})
        self.assertEqual(ctx.exception.code, "request_id_reused")

    def test_state_rebuilds_after_restart_and_retry_opens_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "journal.jsonl")
            svc = EventService(path)
            seed(svc, SCENARIO)
            svc.register_subsidy_rule(rule())
            scored_visit(svc, "alice", "north", 20)
            settled = svc.settle_subsidies(
                {"request_id": "r1", "cutoff_min": 200})
            payment = settled["payments"][0]
            svc.confirm_payment(payment["id"],
                                {"request_id": "rc-1", "action": "paid"})

            reopened = EventService(path)
            again = reopened.settle_subsidies(
                {"request_id": "r1", "cutoff_min": 200})
            self.assertTrue(again["replayed"])
            self.assertEqual(again["settlement"]["id"],
                             settled["settlement"]["id"])
            self.assertEqual(len(reopened.list_payments()["payments"]), 1)
            receipt = reopened.confirm_payment(
                payment["id"], {"request_id": "rc-1", "action": "paid"})
            self.assertTrue(receipt["replayed"])
            old = reopened.get_settlement(settled["settlement"]["id"])
            self.assertEqual(old["settlement"]["entries"][0]["venue_id"],
                             "venue-north")
            overview = reopened.finance_overview(200)
            self.assertEqual(overview["venues"][0]["paid_cents"], 500)

    def test_concurrent_settlements_serialize_to_consistent_snapshots(self):
        svc = fresh()
        svc.register_subsidy_rule(rule())
        scored_visit(svc, "alice", "north", 20)
        errors = []

        def run(req_id):
            try:
                svc.settle_subsidies(
                    {"request_id": req_id, "cutoff_min": 200})
            except EventError as exc:
                errors.append(exc.code)
        threads = [threading.Thread(target=run, args=("r-%d" % i,))
                   for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        # Each request got its own settlement, but every payment is fully
        # backed by one complete accepted state: only the first pays out.
        settlements = svc.list_settlements()["settlements"]
        self.assertEqual(len(settlements), 8)
        payment_counts = [len(s["payment_ids"]) for s in settlements]
        self.assertEqual(payment_counts[0], 1)
        self.assertEqual(sum(payment_counts[1:]), 0)
        self.assertEqual(len(svc.list_payments()["payments"]), 1)


class FinanceHttpTests(unittest.TestCase):
    def test_http_end_to_end(self):
        server, service = build_server("127.0.0.1", 0)
        seed(service, SCENARIO)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://%s:%d" % server.server_address
        try:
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

            status, stored = call("POST", "/finance/subsidy-rules", rule())
            self.assertEqual(status, 201)
            status, _ = call("POST", "/finance/subsidy-rules", rule())
            self.assertEqual(status, 409)
            status, got = call("GET", "/finance/subsidy-rules/current")
            self.assertEqual(status, 200)
            self.assertEqual(got["id"], "sub-1")

            card = service.issue_card({"participant_id": "alice",
                                       "challenge_id": "speed"})
            visit = service.admit(card["id"],
                                  {"station_id": "north", "start_min": 20})
            service.complete(visit["id"], {"score": 80})

            status, settled = call("POST", "/finance/settlements",
                                   {"request_id": "web-1", "cutoff_min": 200})
            self.assertEqual(status, 201)
            status, replay = call("POST", "/finance/settlements",
                                  {"request_id": "web-1", "cutoff_min": 200})
            self.assertEqual(status, 200)
            self.assertTrue(replay["replayed"])
            sid = settled["settlement"]["id"]
            status, fetched = call("GET", "/finance/settlements/" + sid)
            self.assertEqual(status, 200)
            self.assertEqual(fetched["settlement"]["entries"][0]["subsidy_cents"],
                             500)
            payment = settled["payments"][0]
            status, done = call(
                "POST", "/finance/payments/%s/receipt" % payment["id"],
                {"request_id": "web-rc-1", "action": "paid"})
            self.assertEqual(status, 201)
            status, one = call("GET",
                               "/finance/payments/" + payment["id"])
            self.assertEqual(status, 200)
            self.assertEqual(one["status"], "paid")
            status, overview = call("GET", "/finance/overview?cutoff_min=200")
            self.assertEqual(status, 200)
            self.assertEqual(overview["view"],
                             "live_recomputed_not_a_settlement")
        finally:
            server.shutdown()
            server.server_close()


class MissingRuleAndEntityTests(unittest.TestCase):
    def test_finance_operations_without_a_rule_are_refused(self):
        svc = fresh()
        with self.assertRaises(EventError) as ctx:
            svc.settle_subsidies({"request_id": "r1", "cutoff_min": 100})
        self.assertEqual(ctx.exception.code, "subsidy_rule_missing")
        with self.assertRaises(EventError):
            svc.finance_overview()

    def test_unknown_settlement_and_payment_404(self):
        svc = fresh()
        svc.register_subsidy_rule(rule())
        with self.assertRaises(EventError) as ctx:
            svc.get_settlement("stle-nope")
        self.assertEqual(ctx.exception.status, 404)
        with self.assertRaises(EventError) as ctx:
            svc.confirm_payment("pm-nope",
                                {"request_id": "r", "action": "paid"})
        self.assertEqual(ctx.exception.status, 404)

    def test_offline_report_becomes_a_subsidy_basis_entry(self):
        svc = fresh()
        svc.register_subsidy_rule(rule())
        card = svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
        grant = svc.admit(card["id"], {"station_id": "north",
                                       "start_min": 150})
        outcome = svc.submit_offline_reports({"reports": [{
            "client_ref": "late-1",
            "authorizing_visit_id": grant["id"],
            "station_id": grant["station_id"],
            "participant_id": "bob",
            "segment": grant["segment"],
            "variant": grant["variant"],
            "config": grant["config_list"],
            "start_min": grant["planned_start"],
            "end_min": grant["planned_end"],
            "score": 77,
        }]})
        self.assertEqual(outcome["accepted"], 1)
        out = svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        entry = out["settlement"]["entries"][0]
        self.assertEqual(entry["visit_source"], "offline")
        self.assertEqual(entry["period_id"], "p2")
        self.assertEqual(entry["station_id"], "north")
        self.assertTrue(entry["paid_from_budget"])

    def test_result_outside_all_periods_pays_nothing(self):
        svc = fresh()
        svc.register_subsidy_rule({
            "id": "gappy",
            "stations": [{"station_id": "north", "venue_id": "vn",
                          "subsidy_cents": 500}],
            "periods": [{"id": "p1", "start_min": 0, "end_min": 10,
                         "budget_cents": 1000}],
        })
        scored_visit(svc, "bob", "north", 50)
        out = svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 300})
        self.assertEqual(out["settlement"]["entries"], [])
        self.assertEqual(out["settlement"]["venues"], [])

    def test_same_cutoff_settlement_with_no_changes_creates_no_payments(self):
        svc = fresh()
        svc.register_subsidy_rule(rule())
        scored_visit(svc, "alice", "north", 20)
        first = svc.settle_subsidies(
            {"request_id": "r1", "cutoff_min": 200})
        self.assertEqual(len(first["payments"]), 1)
        second = svc.settle_subsidies(
            {"request_id": "r2", "cutoff_min": 200})
        self.assertEqual(second["settlement"]["changes"], [])
        self.assertEqual(second["payments"], [])
        north = second["settlement"]["venues"][0]
        self.assertEqual(north["balance_cents"], 0)
        self.assertEqual(north["pending_receipt_cents"], 500)


if __name__ == "__main__":
    unittest.main(verbosity=2)
