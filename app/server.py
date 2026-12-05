"""Minimal HTTP API on the standard library (no third-party dependencies)."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from .domain import EventError
from .service import EventService

ROUTES = [
    ("POST", re.compile(r"^/challenges$"), "create_challenge"),
    ("GET", re.compile(r"^/challenges$"), "list_challenges"),
    ("PATCH", re.compile(r"^/challenges/(?P<cid>[^/]+)$"), "patch_challenge"),
    ("POST", re.compile(r"^/stations$"), "create_station"),
    ("GET", re.compile(r"^/stations$"), "list_stations"),
    ("PATCH", re.compile(r"^/stations/(?P<sid>[^/]+)$"), "patch_station"),
    ("POST", re.compile(r"^/stations/(?P<sid>[^/]+)/close$"), "close_station"),
    ("POST", re.compile(r"^/stations/(?P<sid>[^/]+)/reopen$"), "reopen_station"),
    ("GET", re.compile(r"^/stations/(?P<sid>[^/]+)/schedule$"), "station_schedule"),
    ("POST", re.compile(r"^/participants$"), "create_participant"),
    ("GET", re.compile(r"^/participants/(?P<pid>[^/]+)/status$"),
     "participant_status"),
    ("GET", re.compile(r"^/participants/(?P<pid>[^/]+)/score$"), "score_view"),
    ("GET", re.compile(r"^/participants/(?P<pid>[^/]+)/next$"), "next_steps"),
    ("POST", re.compile(r"^/cards$"), "issue_card"),
    ("GET", re.compile(r"^/cards/(?P<card_id>[^/]+)$"), "get_card"),
    ("POST", re.compile(r"^/cards/(?P<card_id>[^/]+)/close$"), "close_card"),
    ("POST", re.compile(r"^/cards/(?P<card_id>[^/]+)/admit$"), "admit"),
    ("POST", re.compile(r"^/visits/(?P<visit_id>[^/]+)/complete$"), "complete"),
    ("POST", re.compile(r"^/visits/(?P<visit_id>[^/]+)/start$"), "start"),
    ("POST", re.compile(r"^/visits/(?P<visit_id>[^/]+)/cancel$"), "cancel"),
    ("GET", re.compile(r"^/visits/(?P<visit_id>[^/]+)$"), "get_visit"),
    ("POST", re.compile(r"^/visits/(?P<visit_id>[^/]+)/replan$"), "replan"),
    ("POST", re.compile(r"^/results/(?P<result_id>[^/]+)/correct$"),
     "correct_result"),
    ("GET", re.compile(r"^/results/(?P<result_id>[^/]+)$"), "get_result"),
    ("POST", re.compile(r"^/offline/reports$"), "submit_offline_reports"),
    ("GET", re.compile(r"^/offline/reports$"), "list_offline_reports"),
    ("POST", re.compile(r"^/finance/subsidy-rules$"), "register_subsidy_rule"),
    ("GET", re.compile(r"^/finance/subsidy-rules/current$"), "get_subsidy_rule"),
    ("POST", re.compile(r"^/finance/settlements$"), "settle_subsidies"),
    ("GET", re.compile(r"^/finance/settlements$"), "list_settlements"),
    ("GET", re.compile(r"^/finance/settlements/(?P<settlement_id>[^/]+)$"),
     "get_settlement"),
    ("GET", re.compile(r"^/finance/payments$"), "list_payments"),
    ("GET", re.compile(r"^/finance/payments/(?P<payment_id>[^/]+)$"),
     "get_payment"),
    ("POST", re.compile(r"^/finance/payments/(?P<payment_id>[^/]+)/receipt$"),
     "confirm_payment"),
    ("GET", re.compile(r"^/finance/overview$"), "finance_overview"),
    ("POST", re.compile(r"^/equipment/shuttles$"), "register_shuttle"),
    ("GET", re.compile(r"^/equipment/shuttles$"), "list_shuttles"),
    ("GET", re.compile(r"^/equipment/shuttles/(?P<trip_id>[^/]+)$"),
     "get_shuttle"),
    ("POST", re.compile(r"^/equipment/devices$"), "register_device"),
    ("GET", re.compile(r"^/equipment/devices$"), "list_devices"),
    ("GET", re.compile(r"^/equipment/devices/(?P<device_id>[^/]+)$"),
     "get_device"),
    ("POST", re.compile(r"^/equipment/requests$"), "create_equip_request"),
    ("GET", re.compile(r"^/equipment/requests$"), "list_equip_requests"),
    ("GET", re.compile(r"^/equipment/requests/(?P<rid>[^/]+)$"),
     "get_equip_request"),
    ("POST", re.compile(r"^/equipment/requests/(?P<rid>[^/]+)/withdraw$"),
     "withdraw_equip_request"),
    ("POST", re.compile(r"^/equipment/requests/(?P<rid>[^/]+)/pickup$"),
     "pickup_equip_request"),
    ("POST", re.compile(r"^/equipment/requests/(?P<rid>[^/]+)/handback$"),
     "handback_equip_request"),
    ("POST", re.compile(r"^/equipment/devices/(?P<device_id>[^/]+)/close-return$"),
     "close_device_return"),
    ("POST", re.compile(r"^/equipment/trips/(?P<trip_id>[^/]+)/load$"),
     "load_device"),
    ("POST", re.compile(r"^/equipment/trips/(?P<trip_id>[^/]+)/sign$"),
     "sign_device"),
    ("POST", re.compile(r"^/equipment/plans$"), "create_equip_plan"),
    ("GET", re.compile(r"^/equipment/plans$"), "list_equip_plans"),
    ("GET", re.compile(r"^/equipment/plans/(?P<plan_id>[^/]+)$"),
     "get_equip_plan"),
    ("GET", re.compile(r"^/equipment/handoffs$"), "list_handoffs"),
    ("GET", re.compile(r"^/equipment/handoffs/(?P<handoff_id>[^/]+)$"),
     "get_handoff"),
    ("GET", re.compile(r"^/equipment/clock$"), "equipment_clock"),
    ("GET", re.compile(r"^/equipment/overview$"), "equipment_overview"),
    ("POST", re.compile(r"^/terminals$"), "register_terminal"),
    ("GET", re.compile(r"^/terminals$"), "list_terminals"),
    ("GET", re.compile(r"^/terminals/(?P<tid>[^/]+)$"), "get_terminal"),
    ("PATCH", re.compile(r"^/terminals/(?P<tid>[^/]+)$"), "update_terminal"),
    ("GET", re.compile(r"^/terminal/roster/snapshot$"), "roster_snapshot"),
    ("GET", re.compile(r"^/terminal/roster/changes$"), "roster_changes"),
    ("POST", re.compile(r"^/admin/reset$"), "reset"),
    ("GET", re.compile(r"^/audit/events$"), "audit_events"),
    ("GET", re.compile(r"^/health$"), "health"),
]


class Api:
    def __init__(self, service: EventService,
                 terminal_token: Optional[str] = None) -> None:
        self.service = service
        self.terminal_token = terminal_token

    def handle(self, method: str, path: str,
               query: dict, body: Optional[dict]) -> tuple[int, Any]:
        for route_method, pattern, name in ROUTES:
            match = pattern.match(path)
            if not match or route_method != method:
                continue
            kwargs = {k: v for k, v in match.groupdict().items()}
            return getattr(self, "_" + name)(kwargs, query, body or {})
        raise EventError("not_found", "no route for " + method + " " + path, 404)

    # -------------------------------------------------------------- handlers
    def _create_challenge(self, kw, query, body):
        return 201, self.service.create_challenge(body)

    def _list_challenges(self, kw, query, body):
        return 200, self.service.list_challenges()

    def _patch_challenge(self, kw, query, body):
        return 200, self.service.patch_challenge(kw["cid"], body)

    def _create_station(self, kw, query, body):
        return 201, self.service.create_station(body)

    def _list_stations(self, kw, query, body):
        return 200, self.service.list_stations()

    def _patch_station(self, kw, query, body):
        return 200, self.service.patch_station(kw["sid"], body)

    def _close_station(self, kw, query, body):
        return 200, self.service.close_station(kw["sid"], body)

    def _reopen_station(self, kw, query, body):
        return 200, self.service.reopen_station(kw["sid"], body)

    def _station_schedule(self, kw, query, body):
        return 200, self.service.station_schedule(kw["sid"])

    def _create_participant(self, kw, query, body):
        return 201, self.service.create_participant(body)

    def _participant_status(self, kw, query, body):
        return 200, self.service.participant_status(kw["pid"])

    def _score_view(self, kw, query, body):
        return 200, self.service.score_view(kw["pid"])

    def _next_steps(self, kw, query, body):
        at_min = query.get("at_min", ["0"])[0]
        try:
            at = int(at_min)
        except ValueError:
            raise EventError("invalid_field", "at_min must be an integer", 422)
        return 200, self.service.next_steps(kw["pid"], at)

    def _issue_card(self, kw, query, body):
        return 201, self.service.issue_card(body)

    def _get_card(self, kw, query, body):
        return 200, self.service.get_card(kw["card_id"])

    def _close_card(self, kw, query, body):
        return 200, self.service.close_card(kw["card_id"], body)

    def _admit(self, kw, query, body):
        return 201, self.service.admit(kw["card_id"], body)

    def _complete(self, kw, query, body):
        return 200, self.service.complete(kw["visit_id"], body)

    def _start(self, kw, query, body):
        return 200, self.service.start(kw["visit_id"], body)

    def _cancel(self, kw, query, body):
        return 200, self.service.cancel(kw["visit_id"], body)

    def _get_visit(self, kw, query, body):
        return 200, self.service.get_visit(kw["visit_id"])

    def _replan(self, kw, query, body):
        return 200, self.service.replan(kw["visit_id"], body)

    def _correct_result(self, kw, query, body):
        return 200, self.service.correct_result(kw["result_id"], body)

    def _get_result(self, kw, query, body):
        return 200, self.service.get_result(kw["result_id"])

    def _submit_offline_reports(self, kw, query, body):
        return 200, self.service.submit_offline_reports(body)

    def _list_offline_reports(self, kw, query, body):
        return 200, self.service.list_offline_reports()

    def _register_subsidy_rule(self, kw, query, body):
        return 201, self.service.register_subsidy_rule(body)

    def _get_subsidy_rule(self, kw, query, body):
        return 200, self.service.get_subsidy_rule()

    def _settle_subsidies(self, kw, query, body):
        result = self.service.settle_subsidies(body)
        return (200 if result["replayed"] else 201), result

    def _list_settlements(self, kw, query, body):
        return 200, self.service.list_settlements()

    def _get_settlement(self, kw, query, body):
        return 200, self.service.get_settlement(kw["settlement_id"])

    def _list_payments(self, kw, query, body):
        venue = query.get("venue_id", [None])[0]
        return 200, self.service.list_payments(venue)

    def _get_payment(self, kw, query, body):
        return 200, self.service.get_payment(kw["payment_id"])

    def _confirm_payment(self, kw, query, body):
        result = self.service.confirm_payment(kw["payment_id"], body)
        return (200 if result["replayed"] else 201), result

    def _finance_overview(self, kw, query, body):
        cutoff = query.get("cutoff_min", [None])[0]
        if cutoff is not None:
            try:
                cutoff = int(cutoff)
            except ValueError:
                raise EventError("invalid_field",
                                 "cutoff_min must be an integer", 422)
        return 200, self.service.finance_overview(cutoff)

    # ----------------------------------------------------------- equipment
    def _register_shuttle(self, kw, query, body):
        return 201, self.service.register_shuttle(body)

    def _list_shuttles(self, kw, query, body):
        return 200, self.service.list_shuttles()

    def _get_shuttle(self, kw, query, body):
        return 200, self.service.get_shuttle(kw["trip_id"])

    def _register_device(self, kw, query, body):
        return 201, self.service.register_device(body)

    def _list_devices(self, kw, query, body):
        return 200, self.service.list_devices()

    def _get_device(self, kw, query, body):
        return 200, self.service.get_device(kw["device_id"])

    def _create_equip_request(self, kw, query, body):
        return 201, self.service.create_equipment_request(body)

    def _list_equip_requests(self, kw, query, body):
        return 200, self.service.list_equipment_requests()

    def _get_equip_request(self, kw, query, body):
        return 200, self.service.get_equipment_request(kw["rid"])

    def _withdraw_equip_request(self, kw, query, body):
        result = self.service.withdraw_equipment_request(kw["rid"], body)
        return (200 if result["replayed"] else 201), result

    def _pickup_equip_request(self, kw, query, body):
        result = self.service.pickup_request(kw["rid"], body)
        return (200 if result["replayed"] else 201), result

    def _handback_equip_request(self, kw, query, body):
        result = self.service.handback_request(kw["rid"], body)
        return (200 if result["replayed"] else 201), result

    def _close_device_return(self, kw, query, body):
        result = self.service.close_device_return(kw["device_id"], body)
        return (200 if result["replayed"] else 201), result

    def _load_device(self, kw, query, body):
        result = self.service.load_device(kw["trip_id"], body)
        return (200 if result["replayed"] else 201), result

    def _sign_device(self, kw, query, body):
        result = self.service.sign_device(kw["trip_id"], body)
        return (200 if result["replayed"] else 201), result

    def _create_equip_plan(self, kw, query, body):
        return 201, self.service.create_equipment_plan(body)

    def _list_equip_plans(self, kw, query, body):
        return 200, self.service.list_equipment_plans()

    def _get_equip_plan(self, kw, query, body):
        return 200, self.service.get_equipment_plan(kw["plan_id"])

    def _list_handoffs(self, kw, query, body):
        action = query.get("action", [None])[0]
        return 200, self.service.list_handoffs(action)

    def _get_handoff(self, kw, query, body):
        return 200, self.service.get_handoff(kw["handoff_id"])

    def _equipment_clock(self, kw, query, body):
        return 200, self.service.equipment_clock()

    def _equipment_overview(self, kw, query, body):
        return 200, self.service.equipment_overview()

    # --------------------------------------------------------------- roster
    def _register_terminal(self, kw, query, body):
        return 201, self.service.register_terminal(body)

    def _list_terminals(self, kw, query, body):
        return 200, self.service.list_terminals()

    def _get_terminal(self, kw, query, body):
        return 200, self.service.get_terminal(kw["tid"])

    def _update_terminal(self, kw, query, body):
        return 200, self.service.update_terminal(kw["tid"], body)

    def _roster_snapshot(self, kw, query, body):
        page = query.get("page", [None])[0]
        return 200, self.service.roster_snapshot(
            self.terminal_token, page=page, limit=_query_limit(query, 50))

    def _roster_changes(self, kw, query, body):
        after = query.get("after", [None])[0]
        return 200, self.service.roster_changes(
            self.terminal_token, after=after, limit=_query_limit(query, 100))

    def _reset(self, kw, query, body):
        self.service.reset()
        return 200, {"reset": True}

    def _audit_events(self, kw, query, body):
        limit = query.get("limit", ["100"])[0]
        try:
            limit = int(limit)
        except ValueError:
            raise EventError("invalid_field", "limit must be an integer", 422)
        return 200, self.service.audit_events(limit)

    def _health(self, kw, query, body):
        return 200, {"ok": True}


def _query_limit(query: dict, default: int) -> int:
    raw = query.get("limit", [None])[0]
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise EventError("invalid_field", "limit must be an integer", 422)


def _bearer_token(headers) -> Optional[str]:
    auth = headers.get("Authorization") or ""
    if auth.startswith("Bearer "):
        return auth[len("Bearer "):].strip() or None
    return None


class Handler(BaseHTTPRequestHandler):
    service: EventService
    server_version = "ChallengeEvent/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("EVENT_LOG", "").lower() in ("1", "true", "debug"):
            super().log_message(fmt, *args)

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        body: Optional[dict] = None
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send(400, {"error": {"code": "invalid_json",
                                           "message": "body must be valid JSON"}})
                return
            if not isinstance(body, dict):
                self._send(400, {"error": {"code": "invalid_json",
                                           "message": "body must be an object"}})
                return
        api = Api(self.service, _bearer_token(self.headers))
        try:
            status, payload = api.handle(method, path, query, body)
        except EventError as exc:
            status, payload = exc.status, exc.as_dict()
        except Exception as exc:  # defensive: report, never leak a traceback
            status, payload = 500, {"error": {"code": "internal_error",
                                              "message": str(exc)}}
        self._send(status, payload)

    def _send(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")


def build_server(host: str = "127.0.0.1", port: int = 0,
                 journal_path: Optional[str] = None,
                 reset_enabled: bool = False) -> tuple[ThreadingHTTPServer,
                                                      EventService]:
    service = EventService(journal_path, reset_enabled)
    handler = type("BoundHandler", (Handler,), {"service": service})
    server = ThreadingHTTPServer((host, port), handler)
    return server, service


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Challenge event backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--journal", default=None,
                        help="append-only JSONL journal path")
    parser.add_argument("--seed", default=None,
                        help="seed JSON file loaded on start (if empty state)")
    parser.add_argument("--reset", action="store_true",
                        help="enable POST /admin/reset")
    args = parser.parse_args(argv)
    server, service = build_server(args.host, args.port, args.journal, args.reset)
    if args.seed:
        seed(service, args.seed)
    host, port = server.server_address[0], server.server_address[1]
    print("listening on http://%s:%d" % (host, port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def seed(service: EventService, path: str) -> None:
    """Load stations/challenges/participants from a JSON seed (idempotent)."""
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    for challenge in data.get("challenges", []):
        if challenge["id"] not in service.store.challenges:
            service.create_challenge(challenge)
    for station in data.get("stations", []):
        if station["id"] not in service.store.stations:
            service.create_station(station)
    for participant in data.get("participants", []):
        if participant["id"] not in service.store.participants:
            service.create_participant(participant)


if __name__ == "__main__":
    sys.exit(main())
