"""RP-VTrack D03: deterministic targeted-refresh request lifecycle.

Logical immediate completion and a separately dispatched timed request use
one bookkeeping queue. Request issuance is NOT physical restoration.
A timed controller adapter must explicitly dispatch and confirm completion.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from decimal import Decimal

from src.traces.event_parser import RowKey


@dataclass(frozen=True, slots=True)
class MitigationRequest:
    action_id: str
    victim: RowKey
    source_event_id: int
    requested_at_ns: Decimal
    requested_epoch: int
    trigger_counter_scaled: int
    parent_action_id: str | None = None


@dataclass(frozen=True, slots=True)
class MitigationTransition:
    action_id: str
    victim: RowKey
    status: str
    timestamp_ns: Decimal
    source_event_id: int
    observed_by_event_id: int
    delay_from_request_ns: Decimal
    parent_action_id: str | None


class MitigationQueue:
    """FIFO requests with per-victim deduplication and explicit completion.

    No capacity/refresh latency or scheduling guarantee is fabricated.
    Pending requests survive tracking epoch resets and demand restoration.
    """
    def __init__(self) -> None:
        self._next_id = 1
        self._queued: deque[MitigationRequest] = deque()
        self._pending_by_row: dict[RowKey, MitigationRequest] = {}
        self._inflight: dict[str, tuple[MitigationRequest, Decimal]] = {}
        self.transitions: list[MitigationTransition] = []
        self.deduplicated = 0

    def _record(self, request: MitigationRequest, status: str,
                now: Decimal, event_id: int) -> None:
        self.transitions.append(MitigationTransition(
            request.action_id, request.victim, status, now, request.source_event_id,
            event_id, now - request.requested_at_ns, request.parent_action_id,
        ))

    @property
    def pending_count(self) -> int:
        return len(self._pending_by_row)

    @property
    def queued_count(self) -> int:
        return len(self._queued)

    @property
    def inflight_count(self) -> int:
        return len(self._inflight)

    def pending(self, victim: RowKey) -> MitigationRequest | None:
        return self._pending_by_row.get(victim)

    def request(self, victim: RowKey, source_event_id: int, timestamp_ns: Decimal,
                epoch: int, counter_scaled: int, parent_action_id: str | None = None
                ) -> MitigationRequest | None:
        if not timestamp_ns.is_finite() or timestamp_ns < 0:
            raise ValueError("invalid mitigation request time")
        if counter_scaled <= 0:
            raise ValueError("nonpositive counter cannot request mitigation")
        if victim in self._pending_by_row:
            self.deduplicated += 1
            return None
        request = MitigationRequest(
            f"vtm-{self._next_id:08d}", victim, source_event_id, timestamp_ns,
            epoch, counter_scaled, parent_action_id,
        )
        self._next_id += 1
        self._queued.append(request)
        self._pending_by_row[victim] = request
        self._record(request, "requested", timestamp_ns, source_event_id)
        return request

    def dispatch_next(self, now: Decimal, event_id: int) -> MitigationRequest | None:
        if not self._queued:
            return None
        request = self._queued[0]
        if not now.is_finite() or now < request.requested_at_ns:
            raise ValueError("mitigation dispatch before issuance")
        self._queued.popleft()
        self._inflight[request.action_id] = (request, now)
        self._record(request, "dispatched", now, event_id)
        return request

    def require_inflight(self, action_id: str | None, victim: RowKey,
                         now: Decimal) -> MitigationRequest:
        if action_id is None or action_id not in self._inflight:
            raise ValueError("unknown or undispatched mitigation action")
        request, dispatched = self._inflight[action_id]
        if request.victim != victim:
            raise ValueError("mitigation action addresses wrong victim")
        if not now.is_finite() or now < dispatched:
            raise ValueError("mitigation event before dispatch")
        return request

    def complete(self, action_id: str | None, victim: RowKey, now: Decimal,
                 event_id: int) -> MitigationRequest:
        request = self.require_inflight(action_id, victim, now)
        del self._inflight[request.action_id]
        del self._pending_by_row[victim]
        self._record(request, "completed", now, event_id)
        return request
