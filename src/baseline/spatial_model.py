"""RP-VTrack D02: original VTrack paper's relative charge-loss model.

Source: VTrack, HOST 2026, Sections III-A, V-C and VI.
DOI: 10.1109/HOST68814.2026.11604817.

Integer scaling is exactly representable; no physical charge in coulombs,
device vulnerability, or real DRAM row adjacency is inferred.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable, Mapping, Protocol

from src.traces.event_parser import RowKey


def positive_int(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


class Neighborhood(Protocol):
    """A simulation adapter must explicitly supply a verified neighborhood."""
    def validate_row(self, row: RowKey) -> None: ...
    def neighbors(self, row: RowKey, radius: int) -> Iterable[tuple[RowKey, int]]: ...


@dataclass(frozen=True, slots=True)
class SyntheticNeighborhood:
    """Consecutive *toy* rows inside one bank, with no wraparound.

    Not appropriate for inferring real physical neighbors from addresses.
    """
    channels: int
    ranks: int
    bank_groups: int
    banks: int
    rows: int

    def __post_init__(self) -> None:
        for name in ("channels", "ranks", "bank_groups", "banks", "rows"):
            positive_int(getattr(self, name), name)

    @classmethod
    def from_geometry(cls, geometry: Mapping[str, int]) -> SyntheticNeighborhood:
        return cls(*(positive_int(geometry[k], k) for k in (
            "channels", "ranks_per_channel", "bank_groups_per_rank",
            "banks_per_bank_group", "rows_per_bank")))

    def validate_row(self, row: RowKey) -> None:
        bounds = (self.channels, self.ranks, self.bank_groups, self.banks, self.rows)
        if not isinstance(row, tuple) or len(row) != len(bounds) or any(
            type(x) is not int or not 0 <= x < bound
            for x, bound in zip(row, bounds, strict=True)
        ):
            raise ValueError(f"row outside synthetic geometry: {row!r}")

    def neighbors(self, row: RowKey, radius: int) -> Iterable[tuple[RowKey, int]]:
        self.validate_row(row)
        positive_int(radius, "radius")
        for distance in range(1, min(radius, self.rows - 1) + 1):
            for offset in (-distance, distance):
                other = row[-1] + offset
                if 0 <= other < self.rows:
                    yield (*row[:4], other), distance


@dataclass(frozen=True, slots=True)
class Contribution:
    victim: RowKey
    distance: int
    increment_scaled: int


@dataclass(frozen=True, slots=True)
class SpatialModel:
    trh: int = 64
    blast_radius: int = 1
    decay_factor: int = 2

    def __post_init__(self) -> None:
        positive_int(self.trh, "TRH")
        positive_int(self.blast_radius, "blast_radius")
        positive_int(self.decay_factor, "decay_factor")
        if self.trigger_threshold < 1:
            raise ValueError("paper half-threshold must be at least one counter unit")

    @property
    def scale(self) -> int:
        return self.decay_factor ** (self.blast_radius - 1)

    @property
    def scaled_threshold(self) -> int:
        return self.scale * self.trh

    @property
    def trigger_threshold(self) -> int:
        # Group B's explicit conservative integer rounding convention.
        return self.scaled_threshold // 2

    @property
    def scaled_threshold_bits(self) -> int:
        """Bits to represent the full reference threshold inclusively.

        Not the cache entry width or implemented hardware metadata size.
        """
        return self.scaled_threshold.bit_length()

    def increment(self, distance: int) -> int:
        if type(distance) is not int or not 1 <= distance <= self.blast_radius:
            raise ValueError("distance must be within blast radius")
        return self.decay_factor ** (self.blast_radius - distance)

    def relative_loss(self, scaled_count: int) -> Fraction:
        if type(scaled_count) is not int or scaled_count < 0:
            raise ValueError("scaled_count must be a nonnegative integer")
        return Fraction(scaled_count, self.scale)

    def normalized_counter(self, scaled_count: int) -> Fraction:
        """Fraction of the logical paper threshold, NOT failure probability."""
        return self.relative_loss(scaled_count) / self.trh

    def contributions(self, aggressor: RowKey, neighborhood: Neighborhood
                      ) -> tuple[Contribution, ...]:
        neighborhood.validate_row(aggressor)
        seen: set[RowKey] = set()
        result = []
        for victim, distance in neighborhood.neighbors(aggressor, self.blast_radius):
            neighborhood.validate_row(victim)
            if victim == aggressor or victim in seen or victim[:4] != aggressor[:4]:
                raise ValueError("duplicate/self/cross-bank neighborhood relation")
            seen.add(victim)
            result.append(Contribution(victim, distance, self.increment(distance)))
        return tuple(sorted(result, key=lambda x: (x.distance, x.victim)))
