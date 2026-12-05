"""End-to-end demo: run against the HTTP API and print one completed card."""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE) if os.path.basename(HERE) == "demo" else HERE
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.server import build_server, seed


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


def show(title: str, value) -> None:
    print("\n=== " + title + " ===")
    print(json.dumps(value, indent=2, ensure_ascii=False))


def run_demo(verbose: bool = True) -> dict:
    server, service = build_server("127.0.0.1", 0)
    seed(service, os.path.join(ROOT, "samples", "scenario.json"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://%s:%d" % (server.server_address[0], server.server_address[1])
    client = Client(base)
    ok = lambda status, body: status < 300
    try:
        # 1. Alice (needs a wheelchair) and Bob start the Speed Run at North Hall.
        _, alice_card = client.call("POST", "/cards", {
            "participant_id": "alice", "challenge_id": "speed", "issued_min": 0})
        _, bob_card = client.call("POST", "/cards", {
            "participant_id": "bob", "challenge_id": "speed", "issued_min": 0})
        s, alice_visit = client.call("POST", "/cards/%s/admit" % alice_card["id"],
                                     {"station_id": "north", "start_min": 5})
        assert ok(s, alice_visit), alice_visit
        s, bob_visit = client.call("POST", "/cards/%s/admit" % bob_card["id"],
                                   {"station_id": "north", "segment": "mat",
                                    "start_min": 5})
        assert ok(s, bob_visit), bob_visit
        # Bob's attempt runs without the approved assist configuration; staff
        # report that feedback and it is logged as a non-counting attempt.
        s, bob_bad = client.call("POST", "/visits/%s/complete" % bob_visit["id"],
                                 {"config_met": False})
        assert ok(s, bob_bad), bob_bad
        if verbose:
            show("missing configuration logged as a non-counting attempt",
                 bob_bad["result"])
        s, bob_visit = client.call("POST", "/cards/%s/admit" % bob_card["id"],
                                   {"station_id": "north", "segment": "mat",
                                    "start_min": 5})
        assert ok(s, bob_visit), bob_visit

        # 2. North Hall closes at minute 8 while both are still on the mat.
        for visit in (alice_visit, bob_visit):
            s, started = client.call("POST", "/visits/%s/start" % visit["id"],
                                     {"at_min": 6})
            assert ok(s, started), started
        s, closure = client.call("POST", "/stations/north/close",
                                 {"at_min": 8, "reason": "fire alarm"})
        assert ok(s, closure), closure
        if verbose:
            show("closure: in-progress participants moved with the same card",
                 {"relocated": closure["relocated"], "suspended": closure["suspended"]})

        # 3. Alice and Bob finish at their replacement stations.
        rel = {r["from_visit"]: r for r in closure["relocated"]}
        s, res = client.call("POST", "/visits/%s/complete" % rel[alice_visit["id"]]["visit"]["id"],
                             {"score": 88})
        assert ok(s, res), res
        s, res_bob = client.call("POST", "/visits/%s/complete" % rel[bob_visit["id"]]["visit"]["id"],
                                 {"score": 91})
        assert ok(s, res_bob), res_bob

        # 4. Alice takes a second attempt at West Studio; only the best counts.
        s, alice_second = client.call("POST", "/cards/%s/admit" % alice_card["id"],
                                      {"station_id": "west", "start_min": 60})
        assert ok(s, alice_second), alice_second
        s, alice_best = client.call("POST", "/visits/%s/complete" % alice_second["id"],
                                    {"score": 97})
        assert ok(s, alice_best), alice_best
        if verbose:
            show("one slot, best score (88 then 97)", alice_best)

        # 5. An offline report for Bob, whose replacement grant was real.
        bob_new_visit = rel[bob_visit["id"]]["visit"]
        s, offline = client.call("POST", "/offline/reports", {"reports": [{
            "client_ref": "kiosk-17-bob",
            "authorizing_visit_id": bob_new_visit["id"],
            "station_id": bob_new_visit["station_id"],
            "participant_id": "bob",
            "segment": bob_new_visit["segment"],
            "variant": bob_new_visit["variant"],
            "config": bob_new_visit["config_list"],
            "start_min": bob_new_visit["planned_start"],
            "end_min": bob_new_visit["planned_end"],
            "score": 93,
        }]})
        assert ok(s, offline), offline
        if verbose:
            show("offline report verified against the grant history", offline)

        # 6. The card, the next steps and the final score.
        s, card = client.call("GET", "/cards/%s" % alice_card["id"])
        s, next_steps = client.call("GET", "/participants/alice/next?at_min=120")
        s, score = client.call("GET", "/participants/alice/score")
        s, bob_score = client.call("GET", "/participants/bob/score")
        s, bob_next = client.call("GET", "/participants/bob/next?at_min=120")
        if verbose:
            show("valid completed card", card)
            show("where to go next", next_steps)
            show("scores", {"alice": score, "bob": bob_score})
        return {"card": card, "score": score, "bob_score": bob_score,
                "offline": offline, "next": next_steps, "bob_next": bob_next,
                "equivalent_variants": _copy_check(client, verbose)}
    finally:
        server.shutdown()
        server.server_close()


def _copy_check(client: Client, verbose: bool) -> dict:
    """Equivalent variants on one card yield exactly one counted result."""
    s, card = client.call("POST", "/cards", {"participant_id": "frank",
                                             "challenge_id": "speed"})
    assert s < 300, card
    s, v1 = client.call("POST", "/cards/%s/admit" % card["id"],
                        {"station_id": "east", "segment": "hall", "start_min": 20})
    assert s < 300, v1
    s, r1 = client.call("POST", "/visits/%s/complete" % v1["id"], {"score": 60})
    assert s < 300, r1
    s, v2 = client.call("POST", "/cards/%s/admit" % card["id"],
                        {"station_id": "south", "start_min": 60})
    assert s < 300, v2
    s, r2 = client.call("POST", "/visits/%s/complete" % v2["id"], {"score": 60})
    assert s < 300, r2
    s, view = client.call("GET", "/cards/%s" % card["id"])
    results = client.call("GET", "/participants/frank/status")[1]["challenges"][0]["results"]
    outcome = {"score": view["score"], "counted": len(view["counted_results"]),
               "results": [(r["variant"], r["station_id"], r["score"], r["counted"],
                            r["superseded"]) for r in results]}
    if verbose:
        show("equivalent variants share one slot", outcome)
    return outcome


if __name__ == "__main__":
    result = run_demo()
    with open(os.path.join(ROOT, "demo_output.json"), "w",
              encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, ensure_ascii=False)
    print("\ndemo output written to demo_output.json")
