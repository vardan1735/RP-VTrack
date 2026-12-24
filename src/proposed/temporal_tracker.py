"""G03: causal, disjoint open-time accounting for abstract command fixtures."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from src.traces.event_parser import BankKey, Event, RowKey


@dataclass(frozen=True, slots=True)
class OpenRow:
    row: RowKey
    activation_id: int
    opened_ns: Decimal
    observed_off_ns: Decimal | None
    origin: str
    action_id: str | None


@dataclass(frozen=True, slots=True)
class OpenSlice:
    active: OpenRow
    start_ns: Decimal
    end_ns: Decimal

    @property
    def age_start_ns(self) -> Decimal:
        return self.start_ns - self.active.opened_ns

    @property
    def age_end_ns(self) -> Decimal:
        return self.end_ns - self.active.opened_ns


class TemporalTracker:
    """Advance the observation clock before applying any event at that time.

    The same interval cannot be charged twice. PRE only closes an interval;
    it does not imply restoration. Off-time becomes known at the next ACT
    to that same full row key, not at the next command in the bank.
    """
    def __init__(self) -> None:
        self.now_ns = Decimal(0)
        self.open_rows: dict[BankKey, OpenRow] = {}
        self.last_close: dict[RowKey, Decimal] = {}

    def advance(self, now_ns: Decimal) -> tuple[OpenSlice, ...]:
        if not now_ns.is_finite() or now_ns < self.now_ns:
            raise ValueError("non-monotonic temporal accounting clock")
        old = self.now_ns
        self.now_ns = now_ns
        if old == now_ns:
            return ()
        return tuple(OpenSlice(active, old, now_ns)
                     for _, active in sorted(self.open_rows.items()))

    def activate(self, event: Event) -> OpenRow:
        if event.command != "ACT" or event.timestamp_ns != self.now_ns:
            raise ValueError("ACT must be applied at the current accounting time")
        bank, row = event.bank_key, event.row_key
        if bank in self.open_rows:
            raise ValueError("ACT to an already-open bank")
        previous = self.last_close.get(row)
        active = OpenRow(row, event.event_id, self.now_ns,
                         None if previous is None else self.now_ns - previous,
                         event.origin, event.action_id)
        self.open_rows[bank] = active
        return active

    def close(self, bank: BankKey) -> OpenRow | None:
        active = self.open_rows.pop(bank, None)
        if active is not None:
            self.last_close[active.row] = self.now_ns
        return active

    def close_rank(self, rank: tuple[int, int]) -> tuple[OpenRow, ...]:
        closed = []
        for bank in sorted(self.open_rows):
            if bank[:2] == rank:
                active = self.close(bank)
                assert active is not None
                closed.append(active)
        return tuple(closed)

    def censored_open_rows(self) -> tuple[dict, ...]:
        return tuple({
            "row": active.row, "activation_id": active.activation_id,
            "observed_open_ns": str(self.now_ns - active.opened_ns),
            "right_censored": True,
        } for _, active in sorted(self.open_rows.items()))
