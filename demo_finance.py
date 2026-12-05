"""End-to-end finance demo, driven entirely through the HTTP API.

Storyline:
  1. The organizer registers one fixed subsidy rule (stations -> receiving
     venues, per-visit subsidies in integer cents, non-overlapping settlement
     periods with shared per-period budgets, one period with a zero budget).
  2. Finance settles at a cutoff minute and pays venues.
  3. A better attempt on the same card moves Alice's counted result (and her
     subsidy) from North Hall's venue to West Studio's venue; a late offline
     report adds another subsidy. Finance settles again with the SAME cutoff.
  4. The old settlement is queried back unchanged and still explains exactly
     why it paid the old venue; the new one shows the deduction at the old
     venue and the new payment at the other one.
  5. Receipts (paid / returned), idempotent retries, a zero-budget skip, and
     a journal restart are all demonstrated.

Run:  python3 demo_finance.py
Writes demo_finance_output.json next to this file.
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

RULE = {
    "id": "subsidy-experience-1",
    "title": "Experience event venue subsidies",
    "stations": [
        {"station_id": "north", "venue_id": "venue-north",
         "venue_name": "North Hall venue", "subsidy_cents": 500},
        {"station_id": "west", "venue_id": "venue-west",
         "venue_name": "West Studio venue", "subsidy_cents": 600},
        {"station_id": "east", "venue_id": "venue-east",
         "venue_name": "East Gym venue", "subsidy_cents": 400},
        {"station_id": "south", "venue_id": "venue-south",
         "venue_name": "South Court venue", "subsidy_cents": 300},
    ],
    "periods": [
        {"id": "p1", "start_min": 0, "end_min": 100, "budget_cents": 2000},
        {"id": "p2", "start_min": 100, "end_min": 200, "budget_cents": 900},
        {"id": "p3", "start_min": 200, "end_min": 300, "budget_cents": 0},
    ],
}


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


def show(title: str, value) -> None:
    print("\n=== " + title + " ===")
    print(json.dumps(value, indent=2, ensure_ascii=False))


def compact_settlement(payload: dict) -> dict:
    s = payload["settlement"]
    return {
        "id": s["id"],
        "cutoff_min": s["cutoff_min"],
        "periods": s["periods"],
        "entries": [
            {"card_id": e["card_id"], "participant_id": e["participant_id"],
             "result_id": e["result_id"], "revision": e["result_revision"],
             "visit_id": e["visit_id"], "station_id": e["station_id"],
             "venue_id": e["venue_id"], "period_id": e["period_id"],
             "actual_start_min": e["actual_start_min"],
             "subsidy_cents": e["subsidy_cents"],
             "paid_from_budget": e["paid_from_budget"],
             "skipped_reason": e["skipped_reason"]}
            for e in s["entries"]],
        "venues": s["venues"],
        "changes": s["changes"],
        "payment_ids": s["payment_ids"],
        "replayed": payload["replayed"],
        "new_payments": [
            {"id": p["id"], "venue_id": p["venue_id"],
             "amount_cents": p["amount_cents"], "status": p["status"]}
            for p in payload["payments"]],
    }


def run_demo(verbose: bool = True) -> dict:
    journal_dir = tempfile.TemporaryDirectory()
    journal_path = os.path.join(journal_dir.name, "finance-journal.jsonl")
    server, service = build_server("127.0.0.1", 0, journal_path)
    seed(service, os.path.join(HERE, "samples", "scenario.json"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://%s:%d" % server.server_address
    client = Client(base)
    ok = lambda status: status < 300
    artifacts: dict = {"journal_path": journal_path}
    try:
        # 1. Register the fixed subsidy rule for this event.
        s, rule = client.call("POST", "/finance/subsidy-rules", RULE)
        assert ok(s), rule
        if verbose:
            show("subsidy rule registered (integer cents, half-open periods)",
                 rule)
        artifacts["rule"] = rule

        # 2. Results accepted before the first finance cutoff.
        #    Alice and Bob finish period p1; Carol finishes early in p2.
        alice_card = service.issue_card(
            {"participant_id": "alice", "challenge_id": "speed"})
        alice_v1 = service.admit(alice_card["id"],
                                 {"station_id": "north", "start_min": 20})
        service.start(alice_v1["id"], {"at_min": 22})  # actual start matters
        service.complete(alice_v1["id"], {"score": 70})

        bob_card = service.issue_card(
            {"participant_id": "bob", "challenge_id": "speed"})
        bob_v = service.admit(bob_card["id"],
                              {"station_id": "west", "start_min": 30})
        service.complete(bob_v["id"], {"score": 75})

        carol_card = service.issue_card(
            {"participant_id": "carol", "challenge_id": "speed"})
        carol_v = service.admit(carol_card["id"],
                                {"station_id": "east", "segment": "hall",
                                 "start_min": 110})
        service.complete(carol_v["id"], {"score": 65})

        # 3. First settlement: cutoff 200 closes p1 and p2.
        s, first = client.call("POST", "/finance/settlements",
                               {"request_id": "settle-1", "cutoff_min": 200})
        assert ok(s), first
        artifacts["first_settlement"] = compact_settlement(first)
        if verbose:
            show("settlement 1 @ cutoff 200: per-period basis and new payments",
                 artifacts["first_settlement"])

        # 4. Finance handles the receipts: North paid, East returned (money
        #    released), West still awaiting its receipt.
        pay_by_venue = {p["venue_id"]: p for p in first["payments"]}
        s, north_receipt = client.call(
            "POST",
            "/finance/payments/%s/receipt" % pay_by_venue["venue-north"]["id"],
            {"request_id": "receipt-north-1", "action": "paid",
             "note": "bank transfer confirmed"})
        assert ok(s), north_receipt
        s, east_receipt = client.call(
            "POST",
            "/finance/payments/%s/receipt" % pay_by_venue["venue-east"]["id"],
            {"request_id": "receipt-east-1", "action": "returned",
             "note": "venue bank details were wrong"})
        assert ok(s), east_receipt
        artifacts["receipts"] = {"north_paid": north_receipt["payment"],
                                 "east_returned": east_receipt["payment"]}
        if verbose:
            show("receipts: North confirmed paid, East confirmed returned",
                 artifacts["receipts"])

        # 5. Things change AFTER finance already paid:
        #    a) Alice's better attempt on the SAME card at West Studio makes
        #       the West result the counted one; her subsidy moves venues.
        alice_v2 = service.admit(alice_card["id"],
                                 {"station_id": "west", "start_min": 40})
        service.complete(alice_v2["id"], {"score": 90})
        #    b) A late offline report for Erin is accepted against a real
        #       authorization grant and lands in p2 at East Gym's venue.
        erin_card = service.issue_card(
            {"participant_id": "erin", "challenge_id": "speed"})
        erin_grant = service.admit(erin_card["id"],
                                   {"station_id": "east", "segment": "hall",
                                    "start_min": 150})
        s, offline = client.call("POST", "/offline/reports", {"reports": [{
            "client_ref": "late-kiosk-erin",
            "authorizing_visit_id": erin_grant["id"],
            "station_id": erin_grant["station_id"],
            "participant_id": "erin",
            "segment": erin_grant["segment"],
            "variant": erin_grant["variant"],
            "config": erin_grant["config_list"],
            "start_min": erin_grant["planned_start"],
            "end_min": erin_grant["planned_end"],
            "score": 81,
        }]})
        assert ok(s) and offline["accepted"] == 1, offline
        artifacts["offline_report"] = offline

        # 6. Finance settles again with the SAME cutoff to re-adjudicate the
        #    already-closed periods against the results accepted by now.
        s, second = client.call("POST", "/finance/settlements",
                                {"request_id": "settle-2", "cutoff_min": 200})
        assert ok(s), second
        artifacts["second_settlement"] = compact_settlement(second)
        if verbose:
            show("settlement 2 @ cutoff 200: subsidy moved, deduction booked, "
                 "returned money re-payable", artifacts["second_settlement"])

        # 7. The old settlement is queried back by its stable id. It is
        #    immutable and still explains why North was paid at the time.
        s, old = client.call(
            "GET", "/finance/settlements/" + first["settlement"]["id"])
        assert ok(s), old
        old_alice = [e for e in old["settlement"]["entries"]
                     if e["card_id"] == alice_card["id"]][0]
        artifacts["old_order_lookup"] = {
            "settlement_id": old["settlement"]["id"],
            "alice_then": {"venue_id": old_alice["venue_id"],
                           "station_id": old_alice["station_id"],
                           "result_id": old_alice["result_id"],
                           "period_id": old_alice["period_id"],
                           "actual_start_min": old_alice["actual_start_min"],
                           "subsidy_cents": old_alice["subsidy_cents"]},
        }
        if verbose:
            show("the old order still answers 'why was it paid this way?'",
                 artifacts["old_order_lookup"])

        # 8. Retries return the first accepted result; changed params refused.
        s, replay = client.call("POST", "/finance/settlements",
                                {"request_id": "settle-2", "cutoff_min": 200})
        assert ok(s) and replay["replayed"] is True
        s, refused = client.call("POST", "/finance/settlements",
                                 {"request_id": "settle-2", "cutoff_min": 201})
        assert s == 409 and refused["error"]["code"] == "request_id_reused"
        # A new request id against an already-final payment is a terminal
        # error; the original request id still returns its first receipt.
        s, terminal = client.call(
            "POST",
            "/finance/payments/%s/receipt" % pay_by_venue["venue-north"]["id"],
            {"request_id": "receipt-north-1-retry", "action": "paid"})
        assert s == 409 and terminal["error"]["code"] == "payment_terminal"
        s, receipt_replay = client.call(
            "POST",
            "/finance/payments/%s/receipt" % pay_by_venue["venue-north"]["id"],
            {"request_id": "receipt-north-1", "action": "paid",
             "note": "bank transfer confirmed"})
        assert ok(s) and receipt_replay["replayed"] is True
        # Reusing that same request id with different parameters is refused.
        s, drifted = client.call(
            "POST",
            "/finance/payments/%s/receipt" % pay_by_venue["venue-north"]["id"],
            {"request_id": "receipt-north-1", "action": "paid",
             "note": "changed note"})
        assert s == 409 and drifted["error"]["code"] == "request_id_reused"
        artifacts["idempotency"] = {
            "settlement_replay_returns": replay["settlement"]["id"],
            "changed_params_rejected": refused["error"]["code"],
            "new_request_on_terminal_payment": terminal["error"]["code"],
            "receipt_param_drift_rejected": drifted["error"]["code"],
            "receipt_replay_status": receipt_replay["payment"]["status"],
        }
        if verbose:
            show("idempotency: replays return the first result, drift refused",
                 artifacts["idempotency"])

        # 9. Period p3 has a zero budget: Frank's eligible card is listed but
        #    skipped, and nothing is paid.
        frank_card = service.issue_card(
            {"participant_id": "frank", "challenge_id": "speed"})
        frank_v = service.admit(frank_card["id"],
                                {"station_id": "north", "start_min": 210})
        service.complete(frank_v["id"], {"score": 77})
        s, third = client.call("POST", "/finance/settlements",
                               {"request_id": "settle-3", "cutoff_min": 300})
        assert ok(s), third
        artifacts["third_settlement"] = compact_settlement(third)
        if verbose:
            show("settlement 3 @ cutoff 300: zero-budget period skips its card",
                 artifacts["third_settlement"])

        # 10. Payment receipts are queryable on their own.
        s, payments = client.call("GET", "/finance/payments")
        assert ok(s), payments
        artifacts["payments"] = payments["payments"]
        s, overview = client.call("GET", "/finance/overview?cutoff_min=300")
        assert ok(s), overview
        artifacts["overview"] = overview
    finally:
        server.shutdown()
        server.server_close()

    # 11. Restart from the journal: every accepted settlement and receipt is
    #     re-queryable, and a retried request opens no new payment.
    server2, service2 = build_server("127.0.0.1", 0, journal_path)
    thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
    thread2.start()
    client2 = Client("http://%s:%d" % server2.server_address)
    try:
        s, replay_after_restart = client2.call(
            "POST", "/finance/settlements",
            {"request_id": "settle-1", "cutoff_min": 200})
        assert s < 300 and replay_after_restart["replayed"] is True
        s, payments_after = client2.call("GET", "/finance/payments")
        before_ids = {p["id"] for p in artifacts["payments"]}
        after_ids = {p["id"] for p in payments_after["payments"]}
        assert before_ids == after_ids, (before_ids, after_ids)
        north_payment_id = pay_by_venue["venue-north"]["id"]
        s, receipt_after = client2.call(
            "POST", "/finance/payments/%s/receipt" % north_payment_id,
            {"request_id": "receipt-north-1", "action": "paid",
             "note": "bank transfer confirmed"})
        assert s < 300 and receipt_after["replayed"] is True
        artifacts["restart"] = {
            "replayed_settlement": replay_after_restart["settlement"]["id"],
            "payment_count_before": len(before_ids),
            "payment_count_after": len(after_ids),
            "receipt_replay_status": receipt_after["payment"]["status"],
        }
        if verbose:
            show("after restart: state rebuilt, retries open no new money",
                 artifacts["restart"])
    finally:
        server2.shutdown()
        server2.server_close()
        journal_dir.cleanup()
    return artifacts


if __name__ == "__main__":
    result = run_demo()
    out_path = os.path.join(HERE, "demo_finance_output.json")
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, ensure_ascii=False)
    print("\nfinance demo output written to " + out_path)
