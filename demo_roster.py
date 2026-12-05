"""Rerunnable end-to-end demo for reception-desk roster sync (接待名单同步).

Drives the REAL HTTP API (stdlib server, journal-backed) and tells the two
stories the feature must prove:

  Story A — a terminal that was offline during a station closure catches up.
  The North desk terminal pages through its first sync, starts two visits,
  then goes silent.  North Hall closes and both participants are relocated
  to West Studio.  When the North terminal reconnects it reads ONE
  close_station batch that removes both call numbers from North; the West
  terminal reads the same action as ONE batch that adds both reception
  tasks at West.

  Story B — a visit that appeared and left while the terminal was offline
  is delivered as both changes, in commit order.

  Story C — after the organizer reassigns the terminal to another station
  (调岗), every saved page and position answers 409 scope_changed; the
  terminal clears its local roster and rebuilds it under the new scope.

  Story D — a disabled terminal reads nothing; a position issued to one
  terminal is rejected by another.

  Story E — a service restart keeps committed batches catchable and lets an
  unfinished first sync keep paging from the same committed anchor.

Run:  python3 demo_roster.py
Writes demo_roster_output.json next to this file.  Every key fact is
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

from app.server import build_server, seed  # noqa: E402

SCENARIO = os.path.join(HERE, "samples", "scenario.json")

ENTRY_KEYS = {"visit_id", "station_id", "card_id", "variant", "segment",
              "planned_start_min", "planned_end_min", "config", "started"}

NORTH_TOKEN = "desk-north-secret"
WEST_TOKEN = "desk-west-secret"


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, method: str, path: str, body: dict | None = None,
             token: str | None = None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") \
            if body is not None else None
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(self.base + path, data=data,
                                     method=method, headers=headers)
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


def run_demo(verbose: bool = True) -> dict:
    out: dict = {}
    directory = tempfile.TemporaryDirectory()
    journal = os.path.join(directory.name, "roster-journal.jsonl")
    server, service = build_server("127.0.0.1", 0, journal)
    seed(service, SCENARIO)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://%s:%d" % server.server_address
    client = Client(base)

    try:
        # ---------------------------------------------------------- setup
        section("Setup: organizer registers two reception terminals")
        status, desk_north = client.call("POST", "/terminals", {
            "id": "desk-north", "label": "North Hall reception",
            "station_ids": ["north"], "token": NORTH_TOKEN})
        assert status == 201, desk_north
        status, desk_west = client.call("POST", "/terminals", {
            "id": "desk-west", "label": "West Studio reception",
            "station_ids": ["west"], "token": WEST_TOKEN})
        assert status == 201, desk_west
        status, listing = client.call("GET", "/terminals")
        assert status == 200
        assert all("token" not in t for t in listing["terminals"])
        if verbose:
            show("terminals registered (token shown only at issue time)",
                 {"desk-north": desk_north, "desk-west": desk_west,
                  "organizer_listing": listing})
        out["terminals"] = {"issued": [desk_north, desk_west],
                            "listing": listing}

        # ------------------------------------- Story A: closure catch-up
        section("Story A: offline terminal catches up after a closure")
        _, alice_card = client.call("POST", "/cards", {
            "participant_id": "alice", "challenge_id": "speed"})
        _, bob_card = client.call("POST", "/cards", {
            "participant_id": "bob", "challenge_id": "speed"})
        status, alice_visit = client.call(
            "POST", "/cards/%s/admit" % alice_card["id"],
            {"station_id": "north", "start_min": 5,
             "note": "内部备注:家属陪同,勿外发"})
        assert status < 300, alice_visit
        status, bob_visit = client.call(
            "POST", "/cards/%s/admit" % bob_card["id"],
            {"station_id": "north", "start_min": 5})
        assert status < 300, bob_visit

        # First sync, page size 1: two pages for two call numbers.
        status, page1 = client.call("GET", "/terminal/roster/snapshot?limit=1",
                                    token=NORTH_TOKEN)
        assert status == 200, page1
        assert page1["has_more"] and page1["next_page"]
        assert "position" not in page1
        status, page2 = client.call(
            "GET", "/terminal/roster/snapshot?page=" + page1["next_page"],
            token=NORTH_TOKEN)
        assert status == 200, page2
        assert not page2["has_more"] and "position" in page2
        # Both pages reflect the same committed point in time.
        assert page1["anchor_seq"] == page2["anchor_seq"]
        assert page1["snapshot_id"] == page2["snapshot_id"]
        entries = page1["entries"] + page2["entries"]
        assert len(entries) == 2
        # Exactly the roster fields — no scores, notes or relocation data.
        assert all(set(e) == ENTRY_KEYS for e in entries)
        assert "家属" not in json.dumps(entries, ensure_ascii=False)
        pos_north = page2["position"]
        if verbose:
            show("first sync, page 1", page1)
            show("first sync, page 2 (carries the catch-up position)", page2)
        out["first_sync"] = {"page1": page1, "page2": page2}

        status, west_empty = client.call("GET", "/terminal/roster/snapshot",
                                         token=WEST_TOKEN)
        assert status == 200
        assert west_empty["entries"] == []
        pos_west = west_empty["position"]

        # Both participants register their start; the desk reads two
        # update batches, then the terminal goes offline.
        for visit in (alice_visit, bob_visit):
            status, _ = client.call("POST", "/visits/%s/start" % visit["id"],
                                    {"at_min": 6})
            assert status < 300
        status, feed = client.call("GET",
                                   "/terminal/roster/changes?after="
                                   + pos_north, token=NORTH_TOKEN)
        assert status == 200
        assert [b["action"] for b in feed["batches"]] == ["start", "start"]
        assert all(b["updated"][0]["started"] for b in feed["batches"])
        pos_north = feed["next_position"]
        if verbose:
            show("start registrations arrive as update batches", feed)

        # North Hall closes while the terminal is "offline".
        status, closure = client.call("POST", "/stations/north/close",
                                      {"at_min": 8, "reason": "fire alarm"})
        assert status == 200, closure
        assert len(closure["relocated"]) == 2
        assert {r["station_id"] for r in closure["relocated"]} == {"west"}

        # The North terminal reconnects: ONE batch removes both numbers.
        status, feed_north = client.call(
            "GET", "/terminal/roster/changes?after=" + pos_north,
            token=NORTH_TOKEN)
        assert status == 200
        assert len(feed_north["batches"]) == 1
        batch = feed_north["batches"][0]
        assert batch["action"] == "close_station"
        assert batch["added"] == [] and batch["updated"] == []
        assert sorted(r["visit_id"] for r in batch["removed"]) == \
            sorted([alice_visit["id"], bob_visit["id"]])
        assert all(set(r) == {"visit_id", "station_id"}
                   for r in batch["removed"])
        assert {r["station_id"] for r in batch["removed"]} == {"north"}
        pos_north = feed_north["next_position"]
        if verbose:
            show("closure batch at the old station: removals only", feed_north)

        # The West terminal receives the new reception tasks in ONE batch.
        status, feed_west = client.call(
            "GET", "/terminal/roster/changes?after=" + pos_west,
            token=WEST_TOKEN)
        assert status == 200
        assert len(feed_west["batches"]) == 1
        batch = feed_west["batches"][0]
        assert batch["action"] == "close_station"
        assert batch["removed"] == []
        assert len(batch["added"]) == 2
        assert {e["station_id"] for e in batch["added"]} == {"west"}
        assert {e["card_id"] for e in batch["added"]} == \
            {alice_card["id"], bob_card["id"]}
        pos_west = feed_west["next_position"]
        if verbose:
            show("the same action at the replacement station: additions",
                 feed_west)
        out["closure_catchup"] = {"north": feed_north, "west": feed_west}

        # -------------------- Story B: appeared and left while offline
        section("Story B: a visit that came and left during the outage")
        _, frank_card = client.call("POST", "/cards", {
            "participant_id": "frank", "challenge_id": "speed"})
        status, frank_visit = client.call(
            "POST", "/cards/%s/admit" % frank_card["id"],
            {"station_id": "west", "start_min": 100})
        assert status < 300, frank_visit
        status, _ = client.call("POST",
                                "/visits/%s/cancel" % frank_visit["id"],
                                {"reason": "no_show"})
        assert status < 300
        status, feed = client.call("GET",
                                   "/terminal/roster/changes?after="
                                   + pos_west, token=WEST_TOKEN)
        assert status == 200
        assert [b["action"] for b in feed["batches"]] == ["admit", "cancel"]
        assert feed["batches"][0]["added"][0]["visit_id"] == frank_visit["id"]
        assert feed["batches"][1]["removed"] == [
            {"visit_id": frank_visit["id"], "station_id": "west"}]
        pos_west = feed["next_position"]
        if verbose:
            show("both changes delivered, in commit order", feed)
        out["came_and_left"] = feed

        # -------------------- Story C: reassignment forces a rebuild
        section("Story C: reassignment (调岗) invalidates every position")
        _, erin_card = client.call("POST", "/cards", {
            "participant_id": "erin", "challenge_id": "speed"})
        status, erin_visit = client.call(
            "POST", "/cards/%s/admit" % erin_card["id"],
            {"station_id": "east", "start_min": 10})
        assert status < 300, erin_visit

        # The West terminal has two numbers; it pages but does not finish.
        status, west_page1 = client.call(
            "GET", "/terminal/roster/snapshot?limit=1", token=WEST_TOKEN)
        assert status == 200 and west_page1["has_more"]
        unfinished_page = west_page1["next_page"]

        status, moved = client.call("PATCH", "/terminals/desk-west",
                                    {"station_ids": ["east"]})
        assert status == 200, moved
        assert moved["terminal"]["scope_version"] == 2
        if verbose:
            show("organizer reassigns desk-west to East Gym", moved)

        status, stale_page = client.call(
            "GET", "/terminal/roster/snapshot?page=" + unfinished_page,
            token=WEST_TOKEN)
        assert status == 409, stale_page
        assert stale_page["error"]["code"] == "scope_changed"
        status, stale_feed = client.call(
            "GET", "/terminal/roster/changes?after=" + pos_west,
            token=WEST_TOKEN)
        assert status == 409, stale_feed
        assert stale_feed["error"]["code"] == "scope_changed"
        if verbose:
            show("old page and position are dead", stale_page)

        # The terminal clears its local roster and rebuilds under the new
        # scope: East's call numbers appear, West's are gone.
        status, rebuilt = client.call("GET", "/terminal/roster/snapshot",
                                      token=WEST_TOKEN)
        assert status == 200
        assert [e["visit_id"] for e in rebuilt["entries"]] == \
            [erin_visit["id"]]
        assert rebuilt["entries"][0]["station_id"] == "east"
        pos_west = rebuilt["position"]
        status, feed = client.call("GET",
                                   "/terminal/roster/changes?after="
                                   + pos_west, token=WEST_TOKEN)
        assert status == 200 and feed["batches"] == []
        if verbose:
            show("roster rebuilt under the new scope", rebuilt)
        out["reassignment"] = {"moved": moved, "stale_page": stale_page,
                               "rebuilt": rebuilt}

        # -------------------- Story D: disable and position isolation
        section("Story D: disabled terminal, foreign positions")
        status, _ = client.call("PATCH", "/terminals/desk-north",
                                {"status": "disabled"})
        assert status == 200
        status, denied = client.call("GET", "/terminal/roster/snapshot",
                                     token=NORTH_TOKEN)
        assert status == 403 and denied["error"]["code"] == "terminal_disabled"
        status, denied = client.call(
            "GET", "/terminal/roster/changes?after=" + pos_north,
            token=NORTH_TOKEN)
        assert status == 403 and denied["error"]["code"] == "terminal_disabled"
        status, _ = client.call("PATCH", "/terminals/desk-north",
                                {"status": "active"})
        assert status == 200
        status, feed = client.call("GET",
                                   "/terminal/roster/changes?after="
                                   + pos_north, token=NORTH_TOKEN)
        assert status == 200  # re-enabled, scope untouched: position lives

        status, denied = client.call(
            "GET", "/terminal/roster/changes?after=" + pos_north,
            token=WEST_TOKEN)
        assert status == 403
        assert denied["error"]["code"] == "position_terminal_mismatch"
        foreign_position = denied
        status, forged = client.call("GET", "/terminal/roster/snapshot",
                                     token="forged-token")
        assert status == 401
        if verbose:
            show("disabled / foreign / forged credentials are refused",
                 {"foreign_position": foreign_position, "forged": forged})
        out["access_control"] = {"foreign_position": foreign_position,
                                 "forged": forged}

        # -------------------- Story E: restart keeps every promise
        section("Story E: restart with the same journal")
        status, frank_visit2 = client.call(
            "POST", "/cards/%s/admit" % frank_card["id"],
            {"station_id": "east", "start_min": 30})
        assert status < 300, frank_visit2
        status, east_page1 = client.call(
            "GET", "/terminal/roster/snapshot?limit=1", token=WEST_TOKEN)
        assert status == 200 and east_page1["has_more"]
        saved_page = east_page1["next_page"]
        saved_position = pos_west

        server.shutdown()
        server.server_close()
        server, service = build_server("127.0.0.1", 0, journal)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = Client("http://%s:%d" % server.server_address)

        # The unfinished first sync keeps paging from the same anchor.
        status, east_page2 = client.call(
            "GET", "/terminal/roster/snapshot?page=" + saved_page,
            token=WEST_TOKEN)
        assert status == 200, east_page2
        assert east_page2["anchor_seq"] == east_page1["anchor_seq"]
        assert east_page2["entries"][0]["visit_id"] == frank_visit2["id"]
        # The change committed before the restart is still catchable.
        status, feed = client.call("GET",
                                   "/terminal/roster/changes?after="
                                   + saved_position, token=WEST_TOKEN)
        assert status == 200
        assert [b["action"] for b in feed["batches"]] == ["admit"]
        assert feed["batches"][0]["added"][0]["visit_id"] == \
            frank_visit2["id"]
        frank_batch_seq = feed["batches"][0]["seq"]
        pos_west = feed["next_position"]

        # New actions after the restart continue the batch sequence.
        _, erin_acc = client.call("POST", "/cards", {
            "participant_id": "erin", "challenge_id": "accuracy"})
        status, erin_visit2 = client.call(
            "POST", "/cards/%s/admit" % erin_acc["id"],
            {"station_id": "east", "segment": "hall", "start_min": 40})
        assert status < 300, erin_visit2
        status, feed = client.call("GET",
                                   "/terminal/roster/changes?after="
                                   + pos_west, token=WEST_TOKEN)
        assert status == 200
        assert feed["batches"][0]["seq"] == frank_batch_seq + 1
        assert feed["batches"][0]["added"][0]["visit_id"] == \
            erin_visit2["id"]
        if verbose:
            show("paging and catch-up continue across the restart",
                 {"page2": east_page2, "feed_after_restart": feed})
        out["restart"] = {"page1": east_page1, "page2": east_page2,
                          "catchup": feed}

        out["assertions"] = "all demo facts asserted inline"
        return out
    finally:
        server.shutdown()
        server.server_close()
        directory.cleanup()


if __name__ == "__main__":
    result = run_demo()
    with open(os.path.join(HERE, "demo_roster_output.json"), "w",
              encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, ensure_ascii=False)
    print("\ndemo output written to demo_roster_output.json")
