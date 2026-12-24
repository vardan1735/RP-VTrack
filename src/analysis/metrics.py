"""I03: evidence-aware metrics for fixture and offline model diagnostics.

Counts describe observed software bookkeeping, not physical protection.
An absent denominator is None, never a perfect rate or a zero error rate.
"""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
import csv
import hashlib
import json

FIXTURE_SCOPE = "nonphysical_software_fixture_only"


def read_json(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"expected object: {path}")
    return data


def write_json(path: Path, value: dict) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True, allow_nan=False)
        handle.write("\n")


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("x", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k) for k in fields})


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def trace_identity(events) -> str:
    """Exactly match Group D's canonical-record identity, not CSV bytes."""
    raw = json.dumps([e.to_record() for e in events], sort_keys=True,
                     separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def count(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name}: expected nonnegative integer")
    return value


def finite_decimal(value: object, name: str) -> Decimal:
    if type(value) not in (int, float, str, Decimal):
        raise ValueError(f"{name}: expected a finite numeric value")
    try:
        n = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{name}: invalid numeric value") from exc
    if not n.is_finite():
        raise ValueError(f"{name}: nonfinite value")
    return n


def nonnegative(value: object, name: str) -> Decimal:
    n = finite_decimal(value, name)
    if n < 0:
        raise ValueError(f"{name}: negative value")
    return n


def fraction(n: int, d: int) -> float | None:
    n, d = count(n, "numerator"), count(d, "denominator")
    if n > d:
        raise ValueError("numerator exceeds denominator")
    return n / d if d else None


def _objects(audit: dict, key: str) -> list[dict]:
    rows = audit[key]
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise ValueError(f"{key}: expected list of objects")
    return rows


def _row(value) -> tuple[int, ...]:
    if not isinstance(value, (list, tuple)) or len(value) != 5:
        raise ValueError("invalid full row identity")
    return tuple(count(x, "row component") for x in value)


def fixture_metrics(audit: dict, events: list) -> dict:
    """Cross-check the Group G record, treating it as fixture evidence only."""
    s = audit["summary"]
    if (s.get("scope") != FIXTURE_SCOPE or s.get("model_kind") != "nonphysical_fixture_increment_v1"
            or s.get("scientific_validation") is not False
            or s.get("actual_mitigations_simulated") is not False
            or s.get("physical_failure_or_bitflip_count") is not None):
        raise ValueError("unsupported evidence; Group G fixture scope required")
    commands = dict(Counter(e.command for e in events))
    if s["command_counts"] != commands or count(s["act_events"], "ACTs") != commands.get("ACT", 0):
        raise ValueError("audit versus trace command-count mismatch")
    acts = {e.event_id: e for e in events if e.command == "ACT"}
    activation_records = _objects(audit, "activations")
    if len(activation_records) != len(acts) or {r["event_id"] for r in activation_records} != set(acts):
        raise ValueError("activation audit mismatch")
    for row in activation_records:
        event = acts[row["event_id"]]
        if (_row(row["row"]) != event.row_key or
                nonnegative(row["timestamp_ns"], "activation time") != event.timestamp_ns):
            raise ValueError("activation identity/time mismatch")
    # Independently reconstruct effective close times from the validated
    # canonical trace; the evaluator must not trust a guard's own assertion.
    opened = {}
    effective_close = {}
    known_restores = set()
    unknown_refreshes = 0
    for event in events:
        if event.command == "ACT":
            opened[event.bank_key] = event.event_id
        elif event.command == "PRE":
            aid = opened.pop(event.bank_key, None)
            if aid is not None:
                effective_close[aid] = event.timestamp_ns
        elif event.command == "PREA":
            for bank in tuple(opened):
                if bank[:2] == event.rank_key:
                    effective_close[opened.pop(bank)] = event.timestamp_ns
        elif event.command == "RESTORE_COMPLETE":
            known_restores.add((event.event_id, event.row_key, event.timestamp_ns))
        elif event.command == "REF_COMPLETE":
            unknown_refreshes += int(not event.affected_rows)
            for row in event.affected_rows:
                known_restores.add((event.event_id, row, event.timestamp_ns))
    requests = _objects(audit, "refresh_requests")
    completions = _objects(audit, "refresh_completions")
    req_ids = {}
    end = events[-1].timestamp_ns
    for r in requests:
        ident = r["action_id"]
        if not isinstance(ident, str) or not ident or ident in req_ids:
            raise ValueError("duplicate or invalid request identity")
        at = nonnegative(r["requested_ns"], "request time")
        if r["source_activation_id"] not in acts or not acts[r["source_activation_id"]].timestamp_ns <= at <= end:
            raise ValueError("request timestamp/source mismatch")
        _row(r["victim"])
        req_ids[ident] = r
    completed_ids = set()
    for c in completions:
        ident = c["action_id"]
        if ident not in req_ids or ident in completed_ids:
            raise ValueError("unmatched/duplicate refresh completion")
        r = req_ids[ident]
        at = nonnegative(c["completed_ns"], "completion time")
        delay = nonnegative(c["observed_request_to_completion_ns"], "completion delay")
        if (_row(c["victim"]) != _row(r["victim"]) or at > end
                or at - nonnegative(r["requested_ns"], "request time") != delay):
            raise ValueError("completion provenance mismatch")
        if not any(e.command == "RESTORE_COMPLETE" and e.action_id == ident and
                   e.row_key == _row(c["victim"]) and e.timestamp_ns == at for e in events):
            raise ValueError("completion has no matching restoration event")
        completed_ids.add(ident)
    cap = nonnegative(s["fixture_cap_clock_ns"], "fixture cap")
    if cap <= 0:
        raise ValueError("fixture cap must be positive")
    guards = _objects(audit, "guard_requests")
    guard_ids = set()
    overruns = open_guard = 0
    for g in guards:
        ident = g["activation_id"]
        if ident not in acts or ident in guard_ids or _row(g["row"]) != acts[ident].row_key:
            raise ValueError("guard activation mismatch")
        guard_ids.add(ident)
        deadline = nonnegative(g["deadline_ns"], "guard deadline")
        requested = nonnegative(g["requested_ns"], "guard request time")
        closed = None if g["closed_ns"] is None else nonnegative(g["closed_ns"], "closure time")
        if deadline != acts[ident].timestamp_ns + cap or requested != deadline:
            raise ValueError("fixture guard must correspond to observed checkpoint")
        if effective_close.get(ident) != closed or not acts[ident].timestamp_ns <= deadline <= requested <= end:
            raise ValueError("guard request time mismatch")
        if closed is not None and not requested <= closed <= end:
            raise ValueError("guard closure time mismatch")
        overrun = (end if closed is None else closed) > deadline
        if g["overdue"] is not overrun:
            raise ValueError("guard overrun mismatch")
        overruns += int(overrun)
        open_guard += int(closed is None)
    expected_guards = {aid for aid, act in acts.items()
                       if effective_close.get(aid, end) - act.timestamp_ns >= cap}
    if guard_ids != expected_guards:
        raise ValueError("guard inventory differs from reconstructed observed ages")
    updates = _objects(audit, "updates")
    states = _objects(audit, "row_states")
    restorations = _objects(audit, "restorations")
    censored = s["censored_open_rows"]
    if not isinstance(censored, (list, tuple)):
        raise ValueError("invalid censored-open state")
    actual_restores = {(r["event_id"], _row(r["row"]), nonnegative(r["timestamp_ns"], "restore time"))
                       for r in restorations}
    if actual_restores != known_restores or len(actual_restores) != len(restorations):
        raise ValueError("known restorations differ from trace")
    actual_censored = {(r["activation_id"], _row(r["row"]),
                       nonnegative(r["observed_open_ns"], "open age")) for r in censored
                       if r.get("right_censored") is True}
    expected_censored = {(aid, acts[aid].row_key, end - acts[aid].timestamp_ns)
                         for aid in opened.values()}
    if actual_censored != expected_censored or len(censored) != len(actual_censored):
        raise ValueError("censored open state differs from trace")
    if count(s["unknown_refresh_completions"], "unknown refresh") != unknown_refreshes:
        raise ValueError("unknown refresh completion count differs from trace")
    checked_counts = {
        "refresh_requests": len(requests),
        "refresh_completions_observed": len(completions),
        "guard_requests": len(guards),
        "observed_guard_overruns": overruns,
        "guard_requests_open_at_end": open_guard,
        "known_row_restorations": len(restorations),
        "score_updates": len(updates),
        "tracked_rows": len(states),
    }
    for name, expected in checked_counts.items():
        if count(s[name], name) != expected:
            raise ValueError(f"audit mismatch: {name}")
    pending = count(s["queued_at_end"], "queued") + count(s["inflight_at_end"], "inflight")
    if pending != len(requests) - len(completions):
        raise ValueError("refresh request conservation mismatch")
    peaks = []
    row_keys = set()
    for row in states:
        key = _row(row["row"])
        peak = nonnegative(row["peak"], "peak")
        if key in row_keys or nonnegative(row["score"], "score") > peak:
            raise ValueError("invalid final row state")
        row_keys.add(key)
        peaks.append(peak)
    if nonnegative(s["peak_fixture_score"], "peak score") != max(peaks, default=Decimal(0)):
        raise ValueError("peak fixture score mismatch")
    return {
        **checked_counts,
        "act_events": count(s["act_events"], "ACTs"),
        "pending_refreshes": pending,
        "observed_completion_fraction": fraction(len(completions), len(requests)),
        "observed_guard_overrun_fraction": fraction(overruns, len(guards)),
        "censored_open_count": len(censored),
        "unknown_refresh_completions": count(s["unknown_refresh_completions"], "unknown refresh"),
        "mitigation_executed_by_scheduler": False,
        "actual_bitflips": None, "missed_dangerous_victims": None,
        "false_positive_rate": None, "false_negative_rate": None,
        "physical_threshold_overshoot": None, "mitigation_deadline_misses": None,
        "scientific_security_eligible": False,
    }


def classification_counts(values: dict) -> dict:
    """Summarize already-recorded, independent offline classification labels.

    Does not classify physical events or compare mitigation configurations.
    """
    counts = {k: count(values[k], k) for k in ("tp", "tn", "fp", "fn")}
    positives = counts["tp"] + counts["fn"]
    negatives = counts["tn"] + counts["fp"]
    return {
        **counts, "classified_positives": positives, "classified_negatives": negatives,
        "false_negative_fraction": fraction(counts["fn"], positives),
        "false_positive_fraction": fraction(counts["fp"], negatives),
        "precision": fraction(counts["tp"], counts["tp"] + counts["fp"]),
        "recall": fraction(counts["tp"], positives),
        "not_policy_validation": True,
    }
