"""Regression tests for the reception-desk roster sync (接待名单同步).

Covers terminal registration and credentials, the terminal-only sync entry,
first-sync paging anchored at one committed point, batch-ordered catch-up
with per-action atomicity (notably station closure), scope-change
invalidation, disabled terminals, position isolation between terminals,
journal restarts (including journals that predate this feature) and the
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
from app.server import build_server, seed
from app.service import EventService

SCENARIO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "samples", "scenario.json")

ENTRY_KEYS = {"visit_id", "station_id", "card_id", "variant", "segment",
              "planned_start_min", "planned_end_min", "config", "started"}


def fresh(path=None):
    service = EventService(path)
    seed(service, SCENARIO)
    return service


def admit(svc, participant, station, start, challenge="speed", **extra):
    card = svc.issue_card({"participant_id": participant,
                           "challenge_id": challenge})
    body = {"station_id": station, "start_min": start}
    body.update(extra)
    return card, svc.admit(card["id"], body)


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()

    def test_register_returns_token_once_and_views_redact_it(self):
        issued = self.svc.register_terminal(
            {"id": "desk-1", "label": "North desk", "station_ids": ["north"],
             "token": "s3cret"})
        self.assertEqual(issued["token"], "s3cret")
        self.assertEqual(issued["terminal"]["station_ids"], ["north"])
        self.assertEqual(issued["terminal"]["scope_version"], 1)
        self.assertNotIn("token", issued["terminal"])
        fetched = self.svc.get_terminal("desk-1")["terminal"]
        self.assertNotIn("token", fetched)
        listed = self.svc.list_terminals()["terminals"]
        self.assertEqual([t["id"] for t in listed], ["desk-1"])
        self.assertNotIn("token", listed[0])

    def test_token_is_generated_when_not_supplied(self):
        issued = self.svc.register_terminal(
            {"id": "desk-1", "station_ids": ["north"]})
        self.assertTrue(issued["token"])
        page = self.svc.roster_snapshot(issued["token"])
        self.assertEqual(page["terminal_id"], "desk-1")

    def test_registration_validation(self):
        with self.assertRaises(EventError) as ctx:
            self.svc.register_terminal({"id": "desk-1", "station_ids": []})
        self.assertEqual(ctx.exception.code, "invalid_field")
        with self.assertRaises(EventError) as ctx:
            self.svc.register_terminal(
                {"id": "desk-1", "station_ids": ["nowhere"]})
        self.assertEqual(ctx.exception.code, "unknown_station")
        with self.assertRaises(EventError) as ctx:
            self.svc.register_terminal(
                {"id": "desk-1", "station_ids": ["north", "north"]})
        self.assertEqual(ctx.exception.code, "invalid_field")
        self.svc.register_terminal({"id": "desk-1", "station_ids": ["north"],
                                    "token": "taken"})
        with self.assertRaises(EventError) as ctx:
            self.svc.register_terminal({"id": "desk-1", "station_ids": ["east"]})
        self.assertEqual(ctx.exception.code, "terminal_exists")
        with self.assertRaises(EventError) as ctx:
            self.svc.register_terminal({"id": "desk-2", "station_ids": ["east"],
                                        "token": "taken"})
        self.assertEqual(ctx.exception.code, "token_in_use")

    def test_update_scope_bumps_version_only_on_real_change(self):
        self.svc.register_terminal({"id": "desk-1", "station_ids": ["north"]})
        same = self.svc.update_terminal("desk-1", {"station_ids": ["north"]})
        self.assertEqual(same["terminal"]["scope_version"], 1)
        changed = self.svc.update_terminal("desk-1",
                                           {"station_ids": ["north", "east"]})
        self.assertEqual(changed["terminal"]["scope_version"], 2)
        self.assertEqual(changed["terminal"]["station_ids"], ["east", "north"])
        toggled = self.svc.update_terminal("desk-1", {"status": "disabled"})
        self.assertEqual(toggled["terminal"]["status"], "disabled")
        self.assertEqual(toggled["terminal"]["scope_version"], 2)

    def test_update_validation(self):
        self.svc.register_terminal({"id": "desk-1", "station_ids": ["north"]})
        with self.assertRaises(EventError) as ctx:
            self.svc.update_terminal("desk-1", {})
        self.assertEqual(ctx.exception.code, "missing_field")
        with self.assertRaises(EventError) as ctx:
            self.svc.update_terminal("desk-1", {"status": "asleep"})
        self.assertEqual(ctx.exception.code, "invalid_field")
        with self.assertRaises(EventError) as ctx:
            self.svc.update_terminal("ghost", {"status": "disabled"})
        self.assertEqual(ctx.exception.status, 404)


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        self.svc.register_terminal({"id": "desk-1", "station_ids": ["north"],
                                    "token": "good"})

    def test_missing_and_unknown_tokens_are_rejected(self):
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_snapshot(None)
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, "terminal_token_missing")
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_snapshot("wrong")
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, "terminal_token_invalid")
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_changes(None, after="x")
        self.assertEqual(ctx.exception.code, "terminal_token_missing")

    def test_disabled_terminal_reads_nothing_until_reenabled(self):
        self.svc.update_terminal("desk-1", {"status": "disabled"})
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_snapshot("good")
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "terminal_disabled")
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_changes("good", after="x")
        self.assertEqual(ctx.exception.code, "terminal_disabled")
        self.svc.update_terminal("desk-1", {"status": "active"})
        page = self.svc.roster_snapshot("good")
        self.assertEqual(page["entries"], [])


class RosterContentTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        self.svc.register_terminal({"id": "desk-n", "station_ids": ["north"],
                                    "token": "tn"})

    def test_snapshot_entry_carries_only_roster_fields(self):
        _, visit = admit(self.svc, "alice", "north", 5, note="VIP, handle with care")
        page = self.svc.roster_snapshot("tn")
        self.assertEqual(page["total_entries"], 1)
        entry = page["entries"][0]
        self.assertEqual(set(entry), ENTRY_KEYS)
        self.assertEqual(entry["visit_id"], visit["id"])
        self.assertEqual(entry["station_id"], "north")
        self.assertEqual(entry["card_id"], visit["card_id"])
        self.assertEqual(entry["variant"], "speed-a")
        self.assertEqual(entry["segment"], "mat")
        self.assertEqual(entry["planned_start_min"], 5)
        self.assertEqual(entry["planned_end_min"], 25)
        self.assertEqual(entry["config"], ["wheelchair"])
        self.assertFalse(entry["started"])
        self.assertNotIn("note", json.dumps(entry))

    def test_start_complete_and_cancel_flow_through_batches(self):
        _, visit_a = admit(self.svc, "alice", "north", 5)
        _, visit_b = admit(self.svc, "bob", "north", 5)
        page = self.svc.roster_snapshot("tn")
        position = page["position"]
        self.svc.start(visit_a["id"], {"at_min": 6})
        feed = self.svc.roster_changes("tn", after=position)
        self.assertEqual(len(feed["batches"]), 1)
        batch = feed["batches"][0]
        self.assertEqual(batch["action"], "start")
        self.assertEqual(batch["updated"][0]["visit_id"], visit_a["id"])
        self.assertTrue(batch["updated"][0]["started"])
        self.assertEqual(batch["added"], [])
        self.assertEqual(batch["removed"], [])

        self.svc.complete(visit_a["id"], {"score": 80})
        self.svc.cancel(visit_b["id"], {"reason": "no_show"})
        feed = self.svc.roster_changes("tn", after=feed["next_position"])
        self.assertEqual([b["action"] for b in feed["batches"]],
                         ["complete", "cancel"])
        for batch, visit in zip(feed["batches"], (visit_a, visit_b)):
            self.assertEqual(batch["removed"],
                             [{"visit_id": visit["id"], "station_id": "north"}])
            self.assertEqual(batch["added"], [])
            self.assertEqual(batch["updated"], [])
        self.assertEqual(self.svc.roster_snapshot("tn")["entries"], [])

    def test_close_card_removes_its_live_admission(self):
        card, visit = admit(self.svc, "bob", "north", 5)
        position = self.svc.roster_snapshot("tn")["position"]
        self.svc.close_card(card["id"], {"reason": "withdrew"})
        feed = self.svc.roster_changes("tn", after=position)
        self.assertEqual(len(feed["batches"]), 1)
        self.assertEqual(feed["batches"][0]["action"], "close_card")
        self.assertEqual(feed["batches"][0]["removed"][0]["visit_id"],
                         visit["id"])

    def test_config_not_met_admission_never_enters_the_roster(self):
        card = self.svc.issue_card({"participant_id": "bob",
                                    "challenge_id": "speed"})
        visit = self.svc.admit(card["id"], {"station_id": "north",
                                            "start_min": 5,
                                            "config_met": False})
        self.assertEqual(visit["status"], "no_score")
        self.assertEqual(self.svc.roster_snapshot("tn")["entries"], [])
        self.assertEqual(self.svc.store.roster_batches, {})

    def test_failed_actions_emit_no_batch(self):
        admit(self.svc, "alice", "north", 5)
        admit(self.svc, "bob", "north", 5)  # fills the mat at minute 5
        card = self.svc.issue_card({"participant_id": "erin",
                                    "challenge_id": "speed"})
        before = len(self.svc.store.roster_batches)
        with self.assertRaises(EventError):
            self.svc.admit(card["id"], {"station_id": "north", "start_min": 5})
        self.assertEqual(len(self.svc.store.roster_batches), before)
        self.svc.close_station("north", {"at_min": 1})  # succeeds, relocates
        # The close itself relocates both visits, so exactly one more batch.
        self.assertEqual(len(self.svc.store.roster_batches), before + 1)
        with self.assertRaises(EventError):
            self.svc.close_station("north", {"at_min": 2})  # already closed
        self.assertEqual(len(self.svc.store.roster_batches), before + 1)

    def test_offline_report_acceptance_removes_the_live_admission(self):
        card, visit = admit(self.svc, "bob", "north", 20)
        position = self.svc.roster_snapshot("tn")["position"]
        outcome = self.svc.submit_offline_reports({"reports": [{
            "client_ref": "kiosk-1",
            "authorizing_visit_id": visit["id"],
            "station_id": "north",
            "participant_id": "bob",
            "segment": visit["segment"],
            "variant": visit["variant"],
            "config": visit["config_list"],
            "start_min": 20,
            "end_min": 40,
            "score": 55,
        }]})
        self.assertEqual(outcome["accepted"], 1)
        feed = self.svc.roster_changes("tn", after=position)
        self.assertEqual(len(feed["batches"]), 1)
        self.assertEqual(feed["batches"][0]["action"], "offline_reports")
        self.assertEqual(feed["batches"][0]["removed"],
                         [{"visit_id": visit["id"], "station_id": "north"}])
        # The completed offline visit itself is not a roster entry.
        self.assertEqual(self.svc.roster_snapshot("tn")["entries"], [])


class ClosureSyncTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        self.svc.register_terminal({"id": "desk-n", "station_ids": ["north"],
                                    "token": "tn"})
        self.svc.register_terminal({"id": "desk-w", "station_ids": ["west"],
                                    "token": "tw"})
        _, self.visit_a = admit(self.svc, "alice", "north", 5)
        _, self.visit_b = admit(self.svc, "bob", "north", 5)
        self.pos_n = self.svc.roster_snapshot("tn")["position"]
        self.pos_w = self.svc.roster_snapshot("tw")["position"]
        self.svc.start(self.visit_a["id"], {"at_min": 6})
        self.svc.start(self.visit_b["id"], {"at_min": 6})
        self.closure = self.svc.close_station("north", {"at_min": 8})

    def test_closure_lands_in_one_batch_per_side(self):
        self.assertEqual(len(self.closure["relocated"]), 2)
        feed_n = self.svc.roster_changes("tn", after=self.pos_n)
        # Two start batches, then ONE closure batch with both removals.
        self.assertEqual([b["action"] for b in feed_n["batches"]],
                         ["start", "start", "close_station"])
        closure_batch = feed_n["batches"][-1]
        self.assertEqual(closure_batch["added"], [])
        self.assertEqual(closure_batch["updated"], [])
        self.assertEqual(sorted(r["visit_id"]
                                for r in closure_batch["removed"]),
                         sorted([self.visit_a["id"], self.visit_b["id"]]))
        self.assertEqual({r["station_id"] for r in closure_batch["removed"]},
                         {"north"})
        self.assertFalse(feed_n["has_more"])

        feed_w = self.svc.roster_changes("tw", after=self.pos_w)
        self.assertEqual(len(feed_w["batches"]), 1)
        batch = feed_w["batches"][0]
        self.assertEqual(batch["action"], "close_station")
        self.assertEqual(batch["removed"], [])
        self.assertEqual(len(batch["added"]), 2)
        for entry in batch["added"]:
            self.assertEqual(entry["station_id"], "west")
            self.assertEqual(entry["variant"], "speed-a")
            self.assertFalse(entry["started"])
        # The replacement station's roster now holds exactly those two.
        page = self.svc.roster_snapshot("tw")
        self.assertEqual(page["total_entries"], 2)

    def test_a_batch_is_never_split_across_pages(self):
        feed = self.svc.roster_changes("tn", after=self.pos_n, limit=1)
        self.assertEqual(len(feed["batches"]), 1)
        self.assertTrue(feed["has_more"])
        feed = self.svc.roster_changes("tn", after=feed["next_position"],
                                       limit=1)
        self.assertEqual(len(feed["batches"]), 1)
        self.assertTrue(feed["has_more"])
        feed = self.svc.roster_changes("tn", after=feed["next_position"],
                                       limit=1)
        # The closure batch carries both removals in one indivisible batch.
        self.assertEqual(len(feed["batches"]), 1)
        self.assertEqual(len(feed["batches"][0]["removed"]), 2)
        self.assertFalse(feed["has_more"])

    def test_suspended_visit_is_a_removal_without_an_addition(self):
        svc = fresh()
        svc.register_terminal({"id": "desk-e", "station_ids": ["east"],
                               "token": "te"})
        # Carol needs wheelchair+sign, which only East can provide.
        _, visit = admit(svc, "carol", "east", 5)
        position = svc.roster_snapshot("te")["position"]
        closure = svc.close_station("east", {"at_min": 6})
        self.assertEqual(len(closure["suspended"]), 1)
        feed = svc.roster_changes("te", after=position)
        self.assertEqual(len(feed["batches"]), 1)
        batch = feed["batches"][0]
        self.assertEqual(batch["removed"],
                         [{"visit_id": visit["id"], "station_id": "east"}])
        self.assertEqual(batch["added"], [])

    def test_replan_of_a_suspended_visit_is_an_addition(self):
        svc = fresh()
        svc.register_terminal({"id": "desk-e", "station_ids": ["east"],
                               "token": "te"})
        _, visit = admit(svc, "carol", "east", 5)
        position = svc.roster_snapshot("te")["position"]
        svc.close_station("east", {"at_min": 6})
        svc.reopen_station("east", {"at_min": 30})
        plan = svc.replan(visit["id"], {"at_min": 35})
        self.assertTrue(plan["relocated"])
        feed = svc.roster_changes("te", after=position)
        self.assertEqual([b["action"] for b in feed["batches"]],
                         ["close_station", "replan"])
        self.assertEqual(feed["batches"][1]["added"][0]["station_id"], "east")
        self.assertEqual(feed["batches"][1]["removed"], [])

    def test_visit_that_came_and_left_while_offline_delivers_both(self):
        svc = fresh()
        svc.register_terminal({"id": "desk-w", "station_ids": ["west"],
                               "token": "tw"})
        position = svc.roster_snapshot("tw")["position"]
        _, visit = admit(svc, "frank", "west", 100)
        svc.cancel(visit["id"], {"reason": "no_show"})
        feed = svc.roster_changes("tw", after=position)
        self.assertEqual([b["action"] for b in feed["batches"]],
                         ["admit", "cancel"])
        self.assertEqual(feed["batches"][0]["added"][0]["visit_id"],
                         visit["id"])
        self.assertEqual(feed["batches"][1]["removed"],
                         [{"visit_id": visit["id"], "station_id": "west"}])
        # Saved positions re-read unprocessed batches.
        again = svc.roster_changes("tw", after=position)
        self.assertEqual([b["id"] for b in again["batches"]],
                         [b["id"] for b in feed["batches"]])


class ScopeAndPositionTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh()
        self.svc.register_terminal({"id": "desk-n", "station_ids": ["north"],
                                    "token": "tn"})
        self.svc.register_terminal({"id": "desk-e", "station_ids": ["east"],
                                    "token": "te"})

    def test_terminal_sees_only_its_own_stations(self):
        admit(self.svc, "alice", "north", 5)
        admit(self.svc, "bob", "east", 5)
        north_page = self.svc.roster_snapshot("tn")
        east_page = self.svc.roster_snapshot("te")
        self.assertEqual([e["station_id"] for e in north_page["entries"]],
                         ["north"])
        self.assertEqual([e["station_id"] for e in east_page["entries"]],
                         ["east"])
        # The other station's admit batch is skipped but the position moves.
        feed = self.svc.roster_changes("tn", after=north_page["position"])
        self.assertEqual(feed["batches"], [])
        self.assertFalse(feed["has_more"])

    def test_positions_are_not_transferable_between_terminals(self):
        admit(self.svc, "alice", "north", 5)
        position = self.svc.roster_snapshot("tn")["position"]
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_changes("te", after=position)
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "position_terminal_mismatch")

    def test_snapshots_are_not_transferable_between_terminals(self):
        admit(self.svc, "alice", "north", 5)
        page = self.svc.roster_snapshot("tn", limit=1)
        # Force a second page by adding another north visit.
        admit(self.svc, "bob", "north", 30)
        page = self.svc.roster_snapshot("tn", limit=1)
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_snapshot("te", page=page["next_page"])
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "snapshot_terminal_mismatch")

    def test_scope_change_invalidates_positions_and_pages(self):
        admit(self.svc, "alice", "north", 5)
        admit(self.svc, "bob", "north", 30)
        first = self.svc.roster_snapshot("tn", limit=1)
        self.assertTrue(first["has_more"])
        self.svc.update_terminal("desk-n", {"station_ids": ["east"]})
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_snapshot("tn", page=first["next_page"])
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "scope_changed")
        # A catch-up position from the old scope is equally dead.
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_changes("tn", after=first_position(self.svc))
        self.assertEqual(ctx.exception.code, "scope_changed")
        # Rebuild under the new scope.
        admit(self.svc, "erin", "east", 10)
        rebuilt = self.svc.roster_snapshot("tn")
        self.assertEqual([e["station_id"] for e in rebuilt["entries"]],
                         ["east"])
        feed = self.svc.roster_changes("tn", after=rebuilt["position"])
        self.assertEqual(feed["batches"], [])

    def test_malformed_and_foreign_positions_are_rejected(self):
        self.svc.roster_snapshot("tn")
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_changes("tn", after="not-a-token")
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "invalid_position")
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_changes("tn", after=None)
        self.assertEqual(ctx.exception.code, "missing_field")
        future = self.svc._position_token(
            {"id": "desk-n", "scope_version": 1}, 999)
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_changes("tn", after=future)
        self.assertEqual(ctx.exception.code, "invalid_position")

    def test_snapshot_paging_is_one_committed_point_in_time(self):
        admit(self.svc, "alice", "north", 5)
        admit(self.svc, "bob", "north", 30)
        first = self.svc.roster_snapshot("tn", limit=1)
        self.assertTrue(first["has_more"])
        self.assertIsNone(first.get("position"))
        # More commits during paging must not leak into this snapshot.
        admit(self.svc, "erin", "north", 60)
        second = self.svc.roster_snapshot("tn", page=first["next_page"])
        self.assertEqual(second["anchor_seq"], first["anchor_seq"])
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertFalse(second["has_more"])
        self.assertIn("position", second)
        seen = first["entries"] + second["entries"]
        self.assertEqual(len(seen), 2)
        # The position picks up exactly what the snapshot missed.
        feed = self.svc.roster_changes("tn", after=second["position"])
        self.assertEqual(len(feed["batches"]), 1)
        self.assertEqual(feed["batches"][0]["added"][0]["planned_start_min"],
                         60)

    def test_snapshot_page_validation(self):
        admit(self.svc, "alice", "north", 5)
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_snapshot("tn", page="junk")
        self.assertEqual(ctx.exception.code, "invalid_page")
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_snapshot(
                "tn", page=self.svc._position_token(  # well-formed, wrong kind
                    {"id": "desk-n", "scope_version": 1}, 0))
        self.assertEqual(ctx.exception.code, "invalid_page")
        with self.assertRaises(EventError) as ctx:
            self.svc.roster_snapshot("tn", limit=0)
        self.assertEqual(ctx.exception.code, "invalid_field")


def first_position(svc):
    """A position token for desk-north at the current high-water mark."""
    return svc._position_token({"id": "desk-n", "scope_version": 1},
                               svc._roster_seq)


class RestartTests(unittest.TestCase):
    def test_restart_keeps_batches_snapshots_and_positions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "journal.jsonl")
            svc = fresh(path)
            svc.register_terminal({"id": "desk-n", "station_ids": ["north"],
                                   "token": "tn"})
            admit(svc, "alice", "north", 5)
            admit(svc, "bob", "north", 30)
            first = svc.roster_snapshot("tn", limit=1)
            position = svc.roster_snapshot("tn")["position"]
            svc.close_station("north", {"at_min": 8})

            reopened = fresh(path)
            # The unfinished first sync keeps paging from the same anchor.
            second = reopened.roster_snapshot("tn", page=first["next_page"])
            self.assertEqual(second["anchor_seq"], first["anchor_seq"])
            self.assertEqual(len(second["entries"]), 1)
            # Committed changes are still catchable after the restart.
            feed = reopened.roster_changes("tn", after=position)
            self.assertEqual([b["action"] for b in feed["batches"]],
                             ["close_station"])
            self.assertEqual(len(feed["batches"][0]["removed"]), 2)
            # Batch numbering continues without reuse.
            admit(reopened, "erin", "east", 10)
            seqs = sorted(b["seq"]
                          for b in reopened.store.roster_batches.values())
            self.assertEqual(seqs, list(range(1, len(seqs) + 1)))

    def test_existing_journal_visits_enter_the_first_sync_directly(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "journal.jsonl")
            svc = fresh(path)
            admit(svc, "alice", "north", 5)
            admit(svc, "bob", "north", 30)
            # Simulate a journal written before roster sync existed.
            with open(path, "r", encoding="utf-8") as handle:
                kept = [line for line in handle
                        if json.loads(line)["kind"]
                        not in ("roster_batches", "roster_snapshots",
                                "terminals")]
            with open(path, "w", encoding="utf-8") as handle:
                handle.writelines(kept)

            reopened = fresh(path)
            reopened.register_terminal(
                {"id": "desk-n", "station_ids": ["north"], "token": "tn"})
            page = reopened.roster_snapshot("tn")
            self.assertEqual(page["total_entries"], 2)
            self.assertEqual(page["anchor_seq"], 0)
            # The next real change produces only its own batch, not a
            # phantom replay of the pre-existing roster.
            _, visit = admit(reopened, "erin", "north", 60)
            self.assertEqual(len(reopened.store.roster_batches), 1)
            batch = next(iter(reopened.store.roster_batches.values()))
            self.assertEqual([e["visit_id"] for e in batch["added"]],
                             [visit["id"]])
            self.assertEqual(batch["removed"], [])

    def test_concurrent_admits_serialize_into_ordered_batches(self):
        svc = fresh()
        svc.register_terminal({"id": "desk-a", "station_ids":
                               ["north", "east", "west"], "token": "ta"})
        plans = [("bob", "north", 5), ("erin", "east", 5), ("frank", "west", 5)]
        cards = [svc.issue_card({"participant_id": p, "challenge_id": "speed"})
                 for p, _, _ in plans]
        errors = []

        def work(card, station, start):
            try:
                svc.admit(card["id"], {"station_id": station,
                                       "start_min": start})
            except EventError as exc:  # pragma: no cover - debugging aid
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(card, station, start))
                   for card, (_, station, start) in zip(cards, plans)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        batches = sorted(svc.store.roster_batches.values(),
                         key=lambda b: b["seq"])
        self.assertEqual([b["seq"] for b in batches], [1, 2, 3])
        self.assertTrue(all(len(b["added"]) == 1 for b in batches))


class RosterHttpTests(unittest.TestCase):
    def test_http_end_to_end(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "journal.jsonl")
            server, service = build_server("127.0.0.1", 0, path)
            seed(service, SCENARIO)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = "http://%s:%d" % server.server_address

            def call(method, url, body=None, token=None):
                data = json.dumps(body).encode() if body is not None else None
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = "Bearer " + token
                req = urllib.request.Request(base + url, data=data,
                                             method=method, headers=headers)
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode())
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode())

            try:
                status, issued = call("POST", "/terminals", {
                    "id": "desk-n", "station_ids": ["north"],
                    "token": "desk-north-secret"})
                self.assertEqual(status, 201)
                self.assertEqual(issued["token"], "desk-north-secret")
                status, listing = call("GET", "/terminals")
                self.assertEqual(status, 200)
                self.assertNotIn("token", listing["terminals"][0])

                # The terminal entry requires the credential.
                status, denied = call("GET", "/terminal/roster/snapshot")
                self.assertEqual(status, 401)
                self.assertEqual(denied["error"]["code"],
                                 "terminal_token_missing")
                status, denied = call("GET", "/terminal/roster/changes")
                self.assertEqual(status, 401)

                card = service.issue_card({"participant_id": "alice",
                                           "challenge_id": "speed"})
                visit = service.admit(card["id"], {"station_id": "north",
                                                   "start_min": 5})
                status, page = call("GET",
                                    "/terminal/roster/snapshot?limit=1",
                                    token="desk-north-secret")
                self.assertEqual(status, 200)
                self.assertFalse(page["has_more"])
                self.assertEqual(page["entries"][0]["visit_id"], visit["id"])

                service.close_station("north", {"at_min": 8})
                status, feed = call("GET", "/terminal/roster/changes?after="
                                    + page["position"],
                                    token="desk-north-secret")
                self.assertEqual(status, 200)
                self.assertEqual(feed["batches"][0]["action"], "close_station")
                self.assertEqual(feed["batches"][0]["removed"][0]["visit_id"],
                                 visit["id"])

                # A foreign credential cannot reuse the position.
                call("POST", "/terminals", {"id": "desk-w",
                                            "station_ids": ["west"],
                                            "token": "desk-west-secret"})
                status, denied = call("GET", "/terminal/roster/changes?after="
                                      + page["position"],
                                      token="desk-west-secret")
                self.assertEqual(status, 403)
                self.assertEqual(denied["error"]["code"],
                                 "position_terminal_mismatch")

                # Disabling shuts the terminal out entirely.
                status, _ = call("PATCH", "/terminals/desk-n",
                                 {"status": "disabled"})
                self.assertEqual(status, 200)
                status, denied = call("GET", "/terminal/roster/snapshot",
                                      token="desk-north-secret")
                self.assertEqual(status, 403)
                self.assertEqual(denied["error"]["code"], "terminal_disabled")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
