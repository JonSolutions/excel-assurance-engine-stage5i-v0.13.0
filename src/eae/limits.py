"""Resource limits. Every limit is applied to *actual* bytes produced, never only to sizes the file declares."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Any


@dataclass(frozen=True)
class Limits:
    # Size limits guard against decompression bombs and runaway work, not against large honest workbooks: XML
    # parts above stream_parts_above_bytes are never held in memory (they are re-inflated when read), so these
    # limits can be generous. A profile's "limits" object overrides any of them.
    max_file_bytes: int = 2 * 1024**3                # input file (read into memory once: hash == analysed bytes)
    max_entries: int = 20_000
    max_name_bytes: int = 1024                       # ZIP entry name length
    max_entry_uncompressed: int = 4 * 1024**3        # actual inflated bytes per entry
    max_total_uncompressed: int = 16 * 1024**3       # actual inflated bytes, cumulative
    max_ratio: float = 500.0                         # per-entry ratio above ratio_floor_bytes. Honest sheet XML
                                                     # stays far below; deflate tops out near 1032:1, so padding
                                                     # bombs still trip it
    ratio_floor_bytes: int = 10 * 1024 * 1024
    max_xml_bytes: int = 4 * 1024**3                 # XML parts larger than this are not parsed (NOT_TESTED)
    max_xml_depth: int = 256
    max_retained_bytes: int = 512 * 1024 * 1024      # small XML parts kept in memory (also capped at 1/8 of the
                                                     # memory budget); the rest are streamed
    stream_parts_above_bytes: int = 8 * 1024 * 1024  # larger XML parts are re-inflated when read, never held
    time_budget_seconds: float = 0.0                 # 0 = automatic: 300 s plus 20 s per MiB of input, at most 2 h
    max_evidence_per_rule: int = 50
    max_formula_cells: int = 5_000_000               # above this (or above what the memory budget holds) the
                                                     # formula model is not built; formula rules say why
    max_graph_edges: int = 50_000_000                # graph construction stops here; cycle checks become INCONCLUSIVE
    second_engine_timeout_seconds: float = 180.0     # LibreOffice recalculation wall clock (process group killed)
    second_engine_memory_mb: int = 0                 # address-space limit for LibreOffice; 0 = same as the worker
    worker_memory_mb: int = 0                        # address-space limit (RLIMIT_AS) of the audit worker; 0 =
                                                     # automatic, 85% of available memory (see eae.budget);
                                                     # `eae audit --memory-mb N` overrides it for one run

    def time_budget(self, input_bytes: int) -> float:
        """Seconds the audit may take for an input of this size."""
        if self.time_budget_seconds:
            return float(self.time_budget_seconds)
        return min(300.0 + 20.0 * input_bytes / 2**20, 7200.0)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Limits":
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"unknown limit keys: {sorted(unknown)}")
        return cls(**d)
