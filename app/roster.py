"""Reception-desk roster sync (接待名单同步).

Reception terminals of the co-hosted experience event keep a local
call-number roster and must catch up after a network outage — most notably
after a station closure relocates visits: the old station drops the call
numbers and the replacement station receives new reception tasks.

This mixin adds, on top of the same event-sourced journal and service lock
as the rest of the backend:

* a **terminal registry** (organizer side): terminals are registered with an
  access token and a scope of one or more existing stations; the scope can
  be adjusted and the terminal can be disabled;
* a **roster projection**: the live roster is the set of admitted visits
  that still hold a valid reservation.  After every committed business
  action that can touch it (admit, start, complete, cancel, card close,
  station close, replan, offline report batch) the service diffs the live
  roster against the projection and journals ONE roster batch with the
  additions, updates and removals of that action.  A failed action raises
  before the diff runs and never emits a batch;
* **terminal sync** (terminal side, the only entry a terminal credential
  can use): a paginated first-sync snapshot anchored at one committed
  high-water mark, then batch-ordered catch-up reads from a saved position.

Roster entries carry only what the desk needs: visit id, station, card id,
variant, segment, planned start/end minutes, the assist configuration used
this time, and whether the start was registered.  Scores, staff notes and
relocation destinations are never exposed.  Removals carry only the old
station and the visit id.

Positions and page tokens are bound to the issuing terminal and to its
current scope version: a scope change invalidates every earlier position
(the terminal must clear its local roster and rebuild), a disabled terminal
cannot read anything, and a token never works for another terminal.
"""
from __future__ import annotations

import base64
import copy
import json
import secrets
from typing import Optional

from . import domain as d
from .domain import EventError
from .store import ROSTER_BATCHES, ROSTER_SNAPSHOTS, TERMINALS

SNAPSHOT_PAGE_DEFAULT = 50
SNAPSHOT_PAGE_MAX = 500
CHANGES_LIMIT_DEFAULT = 100
CHANGES_LIMIT_MAX = 500
TERMINAL_STATUSES = ("active", "disabled")

SCOPE_CHANGED_MESSAGE = ("station scope changed; clear the local roster and "
                         "rebuild it with a fresh snapshot")


def _encode_sync_token(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_sync_token(token, code: str) -> dict:
    if not isinstance(token, str) or not token:
        raise EventError(code, "sync token must be a non-empty string", 422)
    try:
        payload = json.loads(
            base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise EventError(code, "sync token is malformed", 422)
    if not isinstance(payload, dict):
        raise EventError(code, "sync token is malformed", 422)
    return payload


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class RosterMixin:
    """Terminal registry and roster sync; mixed into EventService."""

    # ------------------------------------------------------- projection
    def _init_roster(self) -> None:
        """(Re)build the in-memory roster projection after (re)loading state."""
        self._roster_seq = 0
        for batch in self.store.roster_batches.values():
            self._roster_seq = max(self._roster_seq, int(batch["seq"]))
        # Committed batches already reflect every roster change made by this
        # version; seeding from the live visits additionally adopts visits
        # that predate this feature, so they enter the first sync directly
        # instead of surfacing as one phantom catch-up batch later.
        self._roster_projection = self._live_roster()

    @staticmethod
    def _roster_entry(visit: dict) -> dict:
        """The terminal-facing view of one roster visit (nothing else leaks)."""
        return {
            "visit_id": visit["id"],
            "station_id": visit["station_id"],
            "card_id": visit["card_id"],
            "variant": visit["variant"],
            "segment": visit["segment"],
            "planned_start_min": visit["planned_start"],
            "planned_end_min": visit["planned_end"],
            "config": sorted(visit.get("config_list") or []),
            "started": visit.get("start_min") is not None,
        }

    def _live_roster(self) -> dict:
        """Admitted visits still holding a valid reservation, by visit id."""
        roster = {}
        for visit in self.store.visits.values():
            if visit["status"] != "admitted":
                continue
            reservation = self.store.reservations.get(
                visit.get("reservation_id") or "")
            if not reservation or reservation["status"] != "active":
                continue
            roster[visit["id"]] = self._roster_entry(visit)
        return roster

    def _roster_sync(self, action: str) -> Optional[dict]:
        """Diff the live roster against the projection and journal one batch.

        Called inside the service lock after one business action committed,
        so a batch always reflects a complete action and closure relocations
        land in a single batch.  Failed actions raise before this point and
        never emit a batch; an action that left the roster untouched emits
        nothing either.
        """
        live = self._live_roster()
        previous = self._roster_projection
        added = [entry for vid, entry in sorted(live.items())
                 if vid not in previous]
        updated = [entry for vid, entry in sorted(live.items())
                   if vid in previous and previous[vid] != entry]
        removed = [{"visit_id": vid, "station_id": previous[vid]["station_id"]}
                   for vid in sorted(previous) if vid not in live]
        if not (added or updated or removed):
            return None
        self._roster_seq += 1
        batch = {
            "id": self.store.next_id(ROSTER_BATCHES),
            "seq": self._roster_seq,
            "action": action,
            "added": added,
            "updated": updated,
            "removed": removed,
        }
        self._record(ROSTER_BATCHES, batch)
        self._roster_projection = live
        return batch

    # --------------------------------------------------- terminal registry
    def register_terminal(self, data: dict) -> dict:
        tid = d.as_id(d.need(data, "id"), "id")
        with self.lock:
            if tid in self.store.terminals:
                raise EventError("terminal_exists",
                                 "terminal already exists: " + tid, 409)
            label = data.get("label", tid)
            if not isinstance(label, str) or not label:
                raise EventError("invalid_field",
                                 "label must be a non-empty string", 422)
            station_ids = self._terminal_stations(data.get("station_ids"))
            token = data.get("token")
            if token is None:
                token = secrets.token_hex(16)
            else:
                token = d.as_id(token, "token")
            self._check_token_free(token)
            record = {
                "id": tid,
                "label": label,
                "token": token,
                "station_ids": station_ids,
                "status": "active",
                "scope_version": 1,
            }
            self._record(TERMINALS, record)
            # The access token is shown to the organizer exactly once, here.
            return {"terminal": self._terminal_view(record), "token": token}

    def _terminal_stations(self, value) -> list:
        if not isinstance(value, list) or not value:
            raise EventError("invalid_field",
                             "station_ids must be a non-empty list of "
                             "existing stations", 422)
        seen = set()
        result = []
        for item in value:
            sid = d.as_id(item, "station_ids")
            if sid in seen:
                raise EventError("invalid_field",
                                 "duplicate station in scope: " + sid, 422)
            seen.add(sid)
            if sid not in self.store.stations:
                raise EventError("unknown_station",
                                 "station does not exist: " + sid, 422)
            result.append(sid)
        return sorted(result)

    def _check_token_free(self, token: str) -> None:
        for other in self.store.terminals.values():
            if other["token"] == token:
                raise EventError("token_in_use",
                                 "token is already issued to terminal "
                                 + other["id"], 409)

    def list_terminals(self) -> dict:
        with self.lock:
            rows = sorted((self._terminal_view(t)
                           for t in self.store.terminals.values()),
                          key=lambda t: t["id"])
            return {"terminals": rows}

    def get_terminal(self, terminal_id: str) -> dict:
        with self.lock:
            return {"terminal": self._terminal_view(self._terminal(terminal_id))}

    def _terminal(self, terminal_id: str) -> dict:
        record = self.store.terminals.get(terminal_id)
        if not record:
            raise EventError("terminal_not_found",
                             "no terminal " + terminal_id, 404)
        return copy.deepcopy(record)

    @staticmethod
    def _terminal_view(record: dict) -> dict:
        """Organizer-facing view; the token itself is only shown at issue."""
        return {
            "id": record["id"],
            "label": record["label"],
            "station_ids": list(record["station_ids"]),
            "status": record["status"],
            "scope_version": record["scope_version"],
        }

    def update_terminal(self, terminal_id: str, data: dict) -> dict:
        with self.lock:
            record = self._terminal(terminal_id)
            if "station_ids" not in data and "status" not in data:
                raise EventError("missing_field",
                                 "nothing to update: pass station_ids "
                                 "and/or status", 422)
            if "station_ids" in data:
                station_ids = self._terminal_stations(data["station_ids"])
                if station_ids != record["station_ids"]:
                    record["station_ids"] = station_ids
                    # Every earlier page/position of this terminal dies here.
                    record["scope_version"] += 1
            if "status" in data:
                status = d.as_id(data["status"], "status")
                if status not in TERMINAL_STATUSES:
                    raise EventError("invalid_field",
                                     "status must be one of "
                                     + "/".join(TERMINAL_STATUSES), 422)
                record["status"] = status
            self._record(TERMINALS, record)
            return {"terminal": self._terminal_view(record)}

    # -------------------------------------------------------- terminal auth
    def _terminal_for_token(self, token) -> dict:
        if not token:
            raise EventError("terminal_token_missing",
                             "terminal credential required "
                             "(Authorization: Bearer <token>)", 401)
        for record in self.store.terminals.values():
            if record["token"] == token:
                if record["status"] != "active":
                    raise EventError("terminal_disabled",
                                     "terminal " + record["id"]
                                     + " is disabled", 403)
                return copy.deepcopy(record)
        raise EventError("terminal_token_invalid",
                         "unknown terminal credential", 401)

    # ------------------------------------------------------ position tokens
    def _position_token(self, terminal: dict, after_seq: int) -> str:
        return _encode_sync_token({"t": terminal["id"],
                                   "v": terminal["scope_version"],
                                   "s": after_seq})

    def _read_position(self, terminal: dict, token) -> int:
        payload = _decode_sync_token(token, "invalid_position")
        tid, version, seq = payload.get("t"), payload.get("v"), payload.get("s")
        if (not isinstance(tid, str) or not _is_int(version)
                or not _is_int(seq) or version < 1 or seq < 0):
            raise EventError("invalid_position",
                             "position token is malformed", 422)
        if tid != terminal["id"]:
            raise EventError("position_terminal_mismatch",
                             "position was issued to terminal " + tid
                             + " and cannot be used here", 403)
        if version != terminal["scope_version"]:
            raise EventError("scope_changed", SCOPE_CHANGED_MESSAGE, 409)
        if seq > self._roster_seq:
            raise EventError("invalid_position",
                             "position is ahead of the committed roster feed",
                             409)
        return seq

    # --------------------------------------------------------- first sync
    def roster_snapshot(self, token, page=None,
                        limit: int = SNAPSHOT_PAGE_DEFAULT) -> dict:
        """One page of the first-sync snapshot for the calling terminal.

        Without ``page`` a new snapshot is frozen at the current committed
        high-water mark and journaled (so paging survives a restart); every
        page of one snapshot therefore reflects the same committed point in
        time.  The last page carries the catch-up ``position``.
        """
        limit = d.as_int(limit, "limit", 1, SNAPSHOT_PAGE_MAX)
        with self.lock:
            terminal = self._terminal_for_token(token)
            if page is None:
                entries = sorted(
                    (entry for entry in self._live_roster().values()
                     if entry["station_id"] in terminal["station_ids"]),
                    key=lambda e: (e["planned_start_min"], e["visit_id"]))
                snapshot = {
                    "id": self.store.next_id(ROSTER_SNAPSHOTS),
                    "terminal_id": terminal["id"],
                    "scope_version": terminal["scope_version"],
                    "anchor_seq": self._roster_seq,
                    "entries": entries,
                }
                self._record(ROSTER_SNAPSHOTS, snapshot)
                offset = 0
            else:
                payload = _decode_sync_token(page, "invalid_page")
                snap_id, offset = payload.get("s"), payload.get("o")
                if (not isinstance(snap_id, str) or not _is_int(offset)
                        or offset < 0):
                    raise EventError("invalid_page",
                                     "page token is malformed", 422)
                snapshot = self.store.roster_snapshots.get(snap_id)
                if not snapshot:
                    raise EventError("snapshot_not_found",
                                     "no roster snapshot " + str(snap_id), 404)
                if snapshot["terminal_id"] != terminal["id"]:
                    raise EventError(
                        "snapshot_terminal_mismatch",
                        "snapshot belongs to terminal "
                        + snapshot["terminal_id"], 403)
                if snapshot["scope_version"] != terminal["scope_version"]:
                    raise EventError("scope_changed", SCOPE_CHANGED_MESSAGE, 409)
                if offset > len(snapshot["entries"]):
                    raise EventError("invalid_page",
                                     "page offset is beyond the snapshot", 422)
            entries = snapshot["entries"]
            next_offset = offset + limit
            has_more = next_offset < len(entries)
            response = {
                "terminal_id": terminal["id"],
                "scope_version": terminal["scope_version"],
                "snapshot_id": snapshot["id"],
                "anchor_seq": snapshot["anchor_seq"],
                "offset": offset,
                "total_entries": len(entries),
                "entries": copy.deepcopy(entries[offset:next_offset]),
                "has_more": has_more,
                "next_page": (_encode_sync_token({"s": snapshot["id"],
                                                  "o": next_offset})
                              if has_more else None),
            }
            if not has_more:
                response["position"] = self._position_token(
                    terminal, snapshot["anchor_seq"])
            return response

    # ----------------------------------------------------------- catch-up
    def roster_changes(self, token, after=None,
                       limit: int = CHANGES_LIMIT_DEFAULT) -> dict:
        """Committed roster batches after ``after``, in commit order.

        Batches are the unit: a batch is delivered whole or not at all, so
        one closure's moves never straddle a page.  Only changes on the
        terminal's own stations are returned; batches that touch none of
        them are skipped while the position still advances past them.
        """
        limit = d.as_int(limit, "limit", 1, CHANGES_LIMIT_MAX)
        with self.lock:
            terminal = self._terminal_for_token(token)
            if after is None:
                raise EventError("missing_field",
                                 "missing required query parameter: after", 422)
            since = self._read_position(terminal, after)
            scope = set(terminal["station_ids"])
            ordered = sorted(self.store.roster_batches.values(),
                             key=lambda b: b["seq"])
            batches = []
            examined = since
            for batch in ordered:
                if batch["seq"] <= since:
                    continue
                if len(batches) >= limit:
                    break
                examined = batch["seq"]
                filtered = self._filter_batch(batch, scope)
                if filtered is not None:
                    batches.append(filtered)
            has_more = any(b["seq"] > examined for b in ordered)
            return {
                "terminal_id": terminal["id"],
                "scope_version": terminal["scope_version"],
                "batches": batches,
                "next_position": self._position_token(terminal, examined),
                "has_more": has_more,
            }

    @staticmethod
    def _filter_batch(batch: dict, scope: set) -> Optional[dict]:
        added = [e for e in batch["added"] if e["station_id"] in scope]
        updated = [e for e in batch["updated"] if e["station_id"] in scope]
        removed = [r for r in batch["removed"] if r["station_id"] in scope]
        if not (added or updated or removed):
            return None
        return {
            "id": batch["id"],
            "seq": batch["seq"],
            "action": batch["action"],
            "added": copy.deepcopy(added),
            "updated": copy.deepcopy(updated),
            "removed": copy.deepcopy(removed),
        }
