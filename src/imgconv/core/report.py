"""Batch report data structure (ARCHITECTURE.md sections 3/4).

:class:`BatchReport` aggregates the ``FileRecord`` entries produced by
``imgconv.core.batch.run_batch`` and exposes the success/failed/skipped
counts the CLI needs.  JSON serialisation (``to_json()`` with per-record
status/duration/size/reason) is delivered with T-012 (报告) together with
the ``--report`` flag.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from imgconv.core.converter import FileRecord

__all__ = ["BatchReport"]


@dataclass
class BatchReport:
    """Aggregated outcome of one batch run.

    Note: ARCHITECTURE.md section 4 places ``FileRecord`` here as well; it
    has lived in converter.py since T-005 (delivery note) and is imported
    from there until Primary Dev reconciles the docs.
    """

    records: list[FileRecord] = field(default_factory=list)

    @property
    def total(self) -> int:
        """Number of files the batch handled (success + failed + skipped)."""
        return len(self.records)

    @property
    def success_count(self) -> int:
        return sum(1 for record in self.records if record.status == "success")

    @property
    def failed_count(self) -> int:
        return sum(1 for record in self.records if record.status == "failed")

    @property
    def skipped_count(self) -> int:
        return sum(1 for record in self.records if record.status == "skipped")
