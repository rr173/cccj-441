"""Regression tests for the challenge event backend (stdlib unittest)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.domain import EventError
from app.server import seed
from app.service import EventService

SCENARIO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "samples", "scenario.json")


def fresh(path=None):
    service = EventService(path)
    seed(service, SCENARIO)
    return service


class CardScoringTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()

    def _run(self, participant, station, segment, start, score):
        card = self.svc.issue_card({"participant_id": participant,
                                    "challenge_id": "speed"})
        return card

    def test_equivalent_variants_share_one_slot_and_best_wins(self):
        card = self.svc.issue_card({"participant_id": "alice", "challenge_id": "speed"})
        for station, segment, start, score in [("north", "mat", 10, 40),
                                               ("west", "mat", 40, 97),
                                               ("north", "mat", 70, 60)]:
            visit = self.svc.admit(card["id"], {"station_id": station, "segment":
                                                segment, "start_min": start})
            self.svc.complete(visit["id"], {"score": score})
        view = self.svc.get_card(card["id"])
        self.assertEqual(view["score"], 97)
        self.assertEqual(len(view["counted_results"]), 1)
        self.assertEqual(view["card"]["status"], "complete")

    def test_order_of_attempts_does_not_change_the_result(self):
        scores = [88, 55, 61]
        orders = [scores, list(reversed(scores)), [scores[1], scores[0], scores[2]]]
        outcomes = []
        for order in orders:
            svc = fresh()
            card = svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
            for index, score in enumerate(order):
                visit = svc.admit(card["id"], {"station_id": "east",
                                               "segment": "hall",
                                               "start_min": 10 + index * 30})
                svc.complete(visit["id"], {"score": score})
            outcomes.append(svc.get_card(card["id"])["score"])
        self.assertEqual(outcomes, [88, 88, 88])

    def test_below_capable_config_is_not_counted(self):
        card = self.svc.issue_card({"participant_id": "carol", "challenge_id": "speed"})
        visit = self.svc.admit(card["id"], {"station_id": "east", "segment": "hall",
                                            "start_min": 5})
        self.svc.complete(visit["id"], {"config_met": False})
        status = self.svc.participant_status("carol")["challenges"][0]
        self.assertIsNone(status["score"])
        self.assertEqual(status["card"]["slot"]["status"], "free")
        attempt = status["results"][0]
        self.assertEqual(attempt["reason"], "config_not_met")
        self.assertFalse(attempt["counted"])

    def test_closed_card_cannot_receive_results(self):
        card = self.svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
        self.svc.close_card(card["id"], {"reason": "withdrew"})
        with self.assertRaises(EventError) as ctx:
            self.svc.admit(card["id"], {"station_id": "north", "segment": "mat",
                                        "start_min": 0})
        self.assertEqual(ctx.exception.code, "card_closed")


class RelocationTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()

    def test_started_participants_keep_card_and_move_first(self):
        alice = self.svc.issue_card({"participant_id": "alice", "challenge_id": "speed"})
        bob = self.svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
        va = self.svc.admit(alice["id"], {"station_id": "north", "segment": "mat",
                                          "start_min": 5})
        vb = self.svc.admit(bob["id"], {"station_id": "north", "segment": "mat",
                                        "start_min": 5})
        self.svc.start(va["id"], {"at_min": 6})
        self.svc.start(vb["id"], {"at_min": 6})
        closure = self.svc.close_station("north", {"at_min": 8})
        self.assertEqual(len(closure["relocated"]), 2)
        moved_ids = {r["from_visit"] for r in closure["relocated"]}
        self.assertEqual(moved_ids, {va["id"], vb["id"]})
        for plan in closure["relocated"]:
            self.assertEqual(plan["visit"]["card_id"], alice["id"] if
                             plan["from_visit"] == va["id"] else bob["id"])
            self.assertGreaterEqual(plan["start_min"], 6 + plan["travel_minutes"])

    def test_unstarted_participant_relocates_too(self):
        bob = self.svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
        visit = self.svc.admit(bob["id"], {"station_id": "north", "segment": "mat",
                                           "start_min": 30})
        closure = self.svc.close_station("north", {"at_min": 10})
        self.assertEqual(closure["relocated"][0]["from_visit"], visit["id"])
        self.assertFalse(closure["relocated"][0]["was_started"])

    def test_station_that_cannot_serve_the_config_lets_scope_hold(self):
        carol = self.svc.issue_card({"participant_id": "carol", "challenge_id": "speed"})
        visit = self.svc.admit(carol["id"], {"station_id": "east", "segment": "hall",
                                             "start_min": 5})
        closure = self.svc.close_station("east", {"at_min": 6})
        self.assertEqual(len(closure["relocated"]), 0)
        suspended = closure["suspended"][0]
        self.assertEqual(suspended["status"], "suspended")
        reasons = {r["station_id"]: r["reason"] for r in suspended["suspension_reasons"]}
        self.assertEqual(reasons["north"], "config_unavailable")
        self.assertEqual(reasons["west"], "config_unavailable")

    def test_suspended_visit_can_be_replanned_after_reopen(self):
        carol = self.svc.issue_card({"participant_id": "carol", "challenge_id": "speed"})
        visit = self.svc.admit(carol["id"], {"station_id": "east", "segment": "hall",
                                             "start_min": 5})
        closure = self.svc.close_station("east", {"at_min": 6})
        suspended = closure["suspended"][0]
        self.svc.reopen_station("east", {"at_min": 40})
        plan = self.svc.replan(suspended["id"], {"at_min": 45})
        self.assertTrue(plan["relocated"])
        completed = self.svc.complete(plan["visit"]["id"], {"score": 64})
        self.assertEqual(completed["score"], 64)

    def test_completed_scores_survive_station_closure(self):
        card = self.svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
        visit = self.svc.admit(card["id"], {"station_id": "north", "segment": "mat",
                                            "start_min": 10})
        self.svc.complete(visit["id"], {"score": 70})
        closure = self.svc.close_station("north", {"at_min": 40})
        self.assertEqual(closure["completed_results_preserved"], 1)
        self.assertEqual(self.svc.get_card(card["id"])["score"], 70)

    def test_capacity_is_not_double_booked(self):
        card_a = self.svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
        card_b = self.svc.issue_card({"participant_id": "erin", "challenge_id": "speed"})
        v1 = self.svc.admit(card_a["id"], {"station_id": "west", "segment": "mat",
                                           "start_min": 10})
        with self.assertRaises(EventError) as ctx:
            self.svc.admit(card_b["id"], {"station_id": "west", "segment": "mat",
                                          "start_min": 10})
        self.assertEqual(ctx.exception.code, "slot_conflict")
        v2 = self.svc.admit(card_b["id"], {"station_id": "west", "segment": "mat",
                                           "start_min": 31})
        self.assertTrue(v2["status"] == "admitted")


    def test_one_participant_cannot_be_in_two_places_at_once(self):
        first = self.svc.issue_card({"participant_id": "bob",
                                     "challenge_id": "speed"})
        visit = self.svc.admit(first["id"], {"station_id": "north",
                                             "segment": "mat", "start_min": 10})
        self.svc.complete(visit["id"], {"score": 30})
        second = self.svc.issue_card({"participant_id": "bob",
                                      "challenge_id": "speed"})
        with self.assertRaises(EventError) as ctx:
            self.svc.admit(second["id"], {"station_id": "east", "segment": "hall",
                                          "start_min": 10})
        self.assertEqual(ctx.exception.code, "slot_conflict")
        self.assertIn("30", ctx.exception.message)
        later = self.svc.admit(second["id"], {"station_id": "east",
                                              "segment": "hall", "start_min": 30})
        self.assertEqual(later["planned_start"], 30)


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()

    def test_referee_may_raise_and_lower_a_confirmed_score(self):
        card = self.svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
        visit = self.svc.admit(card["id"], {"station_id": "north", "segment": "mat",
                                            "start_min": 10})
        result = self.svc.complete(visit["id"], {"score": 60})["result"]
        out = self.svc.correct_result(result["id"], {"score": 99, "referee": "judge-1",
                                                     "reason": "missed lap"})
        self.assertEqual(out["score"], 99)
        out2 = self.svc.correct_result(result["id"], {"score": 42, "referee": "judge-2",
                                                      "reason": "device fault"})
        self.assertEqual(out2["score"], 42)
        self.assertEqual(out2["revision"]["old_score"], 99)

    def test_participant_cannot_correct(self):
        card = self.svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
        visit = self.svc.admit(card["id"], {"station_id": "north", "segment": "mat",
                                            "start_min": 10})
        result = self.svc.complete(visit["id"], {"score": 60})["result"]
        with self.assertRaises(EventError) as ctx:
            self.svc.correct_result(result["id"], {"score": 90,
                                                   "referee": "participant:bob",
                                                   "reason": "self service"})
        self.assertEqual(ctx.exception.status, 403)

    def test_lowering_restores_the_next_best_result(self):
        card = self.svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
        for start, score in [(10, 80), (40, 60)]:
            visit = self.svc.admit(card["id"], {"station_id": "north",
                                                "segment": "mat",
                                                "start_min": start})
            self.svc.complete(visit["id"], {"score": score})
        results = self.svc.get_card(card["id"])["counted_results"]
        self.assertEqual(results[0]["score"], 80)
        other = [r for r in self.svc.participant_status("bob")["challenges"][0]
                 ["results"] if r["score"] == 80][0]
        out = self.svc.correct_result(other["id"], {"score": 20,
                                                    "referee": "judge-1",
                                                    "reason": "penalty"})
        self.assertEqual(out["score"], 60)


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()

    def _visit(self, participant="bob"):
        card = self.svc.issue_card({"participant_id": participant,
                                    "challenge_id": "speed"})
        return card, self.svc.admit(card["id"], {"station_id": "north",
                                                 "segment": "mat", "start_min": 10})

    def _report(self, card, visit, **overrides):
        report = {
            "client_ref": overrides.pop("client_ref", "kiosk-1"),
            "authorizing_visit_id": visit["id"],
            "station_id": visit["station_id"],
            "participant_id": card["participant_id"],
            "segment": visit["segment"],
            "variant": visit["variant"],
            "config": visit["config_list"],
            "start_min": visit["planned_start"],
            "end_min": visit["planned_end"],
            "score": 75,
        }
        report.update(overrides)
        return report

    def test_report_with_real_grant_is_accepted(self):
        card, visit = self._visit()
        result = self.svc.submit_offline_reports({"reports": [self._report(card, visit)]})
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["outcomes"][0]["report"]["reason"], "")
        self.assertEqual(self.svc.get_card(card["id"])["score"], 75)

    def test_report_without_a_grant_is_rejected_and_consumes_nothing(self):
        card = self.svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
        report = {
            "client_ref": "forged-1", "authorizing_visit_id": "vi-9999",
            "station_id": "north", "participant_id": "bob", "segment": "mat",
            "variant": "speed-a", "config": [], "start_min": 10, "end_min": 30,
            "score": 90,
        }
        out = self.svc.submit_offline_reports({"reports": [report]})
        self.assertEqual(out["rejected"], 1)
        self.assertEqual(out["outcomes"][0]["report"]["reason"], "no_authorization")
        status = self.svc.participant_status("bob")["challenges"][0]
        self.assertIsNone(status["score"])
        self.assertEqual(status["card"]["slot"]["status"], "free")
        self.assertEqual(status["card"]["status"], "active")

    def test_overlap_with_confirmed_occupancy_is_rejected(self):
        # Bob completes a Speed result 10-30 at North, then a second Speed card
        # gets a real grant at East 40-60. An offline report for that grant
        # claiming minutes 20-45 would overlap his confirmed result.
        first = self.svc.issue_card({"participant_id": "bob",
                                     "challenge_id": "speed"})
        first_visit = self.svc.admit(first["id"], {"station_id": "north",
                                                   "segment": "mat",
                                                   "start_min": 10})
        self.svc.complete(first_visit["id"], {"score": 20})
        second = self.svc.issue_card({"participant_id": "bob",
                                      "challenge_id": "speed"})
        second_visit = self.svc.admit(second["id"], {"station_id": "east",
                                                     "segment": "hall",
                                                     "start_min": 40})
        forged = {
            "client_ref": "dup-1",
            "authorizing_visit_id": second_visit["id"],
            "station_id": "east",
            "participant_id": "bob",
            "segment": "hall",
            "variant": second_visit["variant"],
            "config": second_visit["config_list"],
            "start_min": 20,
            "end_min": 45,
            "score": 99,
        }
        out = self.svc.submit_offline_reports({"reports": [forged]})
        self.assertEqual(out["outcomes"][0]["report"]["reason"], "overlaps_confirmed")
        self.assertIsNone(self.svc.get_card(second["id"])["score"])
        self.assertEqual(self.svc.get_card(first["id"])["score"], 20)

    def test_replays_are_idempotent(self):
        card, visit = self._visit()
        report = self._report(card, visit)
        first = self.svc.submit_offline_reports({"reports": [report]})
        second = self.svc.submit_offline_reports({"reports": [report]})
        self.assertEqual(first["accepted"], 1)
        self.assertEqual(second["outcomes"][0]["replayed"], True)
        self.assertEqual(self.svc.get_card(card["id"])["score"], 75)

    def test_wrong_station_or_config_mismatch_is_rejected(self):
        card, visit = self._visit()
        out = self.svc.submit_offline_reports({"reports": [
            self._report(card, visit, station_id="west",
                         client_ref="wrong-station")]})
        self.assertEqual(out["outcomes"][0]["report"]["reason"],
                         "authorization_station_mismatch")


class NextStepsTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()

    def test_next_steps_explain_suspension_and_offer_alternatives(self):
        carol = self.svc.issue_card({"participant_id": "carol", "challenge_id": "speed"})
        visit = self.svc.admit(carol["id"], {"station_id": "east", "segment": "hall",
                                             "start_min": 5})
        self.svc.close_station("east", {"at_min": 6})
        steps = self.svc.next_steps("carol", 30)["pending"][0]
        self.assertEqual(steps["action"], "replan")
        self.assertEqual(steps["alternatives"], [])
        self.assertTrue(any(r["reason"] == "config_unavailable"
                            for r in steps["reasons"]))

    def test_next_steps_offer_stations_for_new_card(self):
        self.svc.issue_card({"participant_id": "dave", "challenge_id": "accuracy"})
        steps = self.svc.next_steps("dave", 20)["pending"][0]
        self.assertEqual(steps["action"], "admit")
        self.assertEqual(steps["alternatives"][0]["station_id"], "south")


class JournalTests(unittest.TestCase):
    def test_state_is_rebuilt_from_the_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "journal.jsonl")
            svc = EventService(path, reset_enabled=True)
            seed(svc, SCENARIO)
            card = svc.issue_card({"participant_id": "bob", "challenge_id": "speed"})
            visit = svc.admit(card["id"], {"station_id": "north", "segment": "mat",
                                           "start_min": 10})
            svc.complete(visit["id"], {"score": 66})
            reopened = EventService(path)
            self.assertEqual(reopened.get_card(card["id"])["score"], 66)
            self.assertEqual(reopened.get_visit(visit["id"])["status"], "completed")
            with self.assertRaises(EventError):
                EventService(path).reset()


if __name__ == "__main__":
    unittest.main(verbosity=2)
