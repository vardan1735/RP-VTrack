"""G04: explicit request/completion bookkeeping, not a DRAM scheduler."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from decimal import Decimal

from src.traces.event_parser import RowKey
from .temporal_tracker import OpenRow


@dataclass(frozen=True, slots=True)
class RefreshRequest:
    action_id: str
    victim: RowKey
    requested_ns: Decimal
    observed_score: Decimal
    source_activation_id: int


@dataclass(slots=True)
class CloseRequest:
    activation_id: int
    row: RowKey
    deadline_ns: Decimal
    requested_ns: Decimal
    closed_ns: Decimal | None = None
    overdue: bool = False


class MitigationPolicy:
    """FIFO requests; keep queued/in-flight rows pending until matched completion.

    No artificial refresh effect, PRE, latency, or command legality is inferred.
    The fixture observer can only report deadlines/requests; Group H must
    carry out a legal scheduling action and return the actual completion event.
    """
    def __init__(self, trigger: Decimal, max_open_ns: Decimal) -> None:
        if not trigger.is_finite() or trigger <= 0 or trigger >= 1:
            raise ValueError("fixture trigger must be between zero and one")
        if not max_open_ns.is_finite() or max_open_ns <= 0:
            raise ValueError("fixture cap must be positive")
        self.trigger, self.max_open_ns = trigger, max_open_ns
        self.queued: deque[RefreshRequest] = deque()
        self.inflight: dict[str, RefreshRequest] = {}
        self.started: dict[str, int] = {}
        self.pending: dict[RowKey, str] = {}
        self.requests: list[RefreshRequest] = []
        self.completed: list[dict] = []
        self.closes: dict[int, CloseRequest] = {}
        self.deduplicated = 0

    def observe_score(self, row: RowKey, score: Decimal, now_ns: Decimal,
                      activation_id: int) -> RefreshRequest | None:
        if score < self.trigger:
            return None
        if row in self.pending:
            self.deduplicated += 1
            return None
        request = RefreshRequest(f"fixture-refresh-{len(self.requests)+1}", row,
                                 now_ns, score, activation_id)
        self.requests.append(request)
        self.queued.append(request)
        self.pending[row] = request.action_id
        return request

    def dispatch_next(self) -> RefreshRequest | None:
        if not self.queued:
            return None
        request = self.queued.popleft()
        self.inflight[request.action_id] = request
        return request

    def mark_started(self, action_id: str, row: RowKey, now_ns: Decimal,
                     activation_id: int) -> None:
        request = self.inflight.get(action_id)
        if request is None or request.victim != row or now_ns < request.requested_ns:
            raise ValueError("unmatched dispatched refresh ACT")
        if action_id in self.started:
            raise ValueError("duplicate refresh ACT")
        self.started[action_id] = activation_id

    def complete(self, action_id: str, row: RowKey, now_ns: Decimal,
                 parent_activation_id: int) -> None:
        request = self.inflight.get(action_id)
        if (request is None or request.victim != row or
            self.started.get(action_id) != parent_activation_id or
            now_ns < request.requested_ns):
            raise ValueError("unmatched or premature refresh completion")
        self.completed.append({
            "action_id": action_id, "victim": row, "completed_ns": now_ns,
            "observed_request_to_completion_ns": now_ns - request.requested_ns,
        })
        del self.inflight[action_id]
        del self.started[action_id]
        del self.pending[row]

    def observe_open(self, active: OpenRow, now_ns: Decimal) -> None:
        deadline = active.opened_ns + self.max_open_ns
        if now_ns < deadline:
            return
        request = self.closes.get(active.activation_id)
        if request is None:
            request = CloseRequest(active.activation_id, active.row, deadline, now_ns)
            self.closes[active.activation_id] = request
        if now_ns > deadline:
            request.overdue = True

    def observe_close(self, active: OpenRow, now_ns: Decimal) -> None:
        self.observe_open(active, now_ns)
        request = self.closes.get(active.activation_id)
        if request is not None:
            request.closed_ns = now_ns
