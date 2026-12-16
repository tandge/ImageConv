"""Batch report data structure (ARCHITECTURE.md sections 3/4, FR-07).

:class:`BatchReport` aggregates the ``FileRecord`` entries produced by
``imgconv.core.batch.run_batch`` and renders every consumer-facing view of
the batch outcome from that one record list (T-012):

- :meth:`BatchReport.summary` -- console summary: success/failed/skipped
  counts plus one line per failed file (AC-06 "失败文件路径与原因");
- :meth:`BatchReport.to_json` -- the ``--report`` JSON document: per-file
  src/dst/status/duration_ms/out_size/reason plus the FR-15 step records
  and the T-025 source-DPI fallback marker (``src_dpi_default``).

Both views derive their numbers from the same count properties, so the
console output and the JSON report can never disagree (T-012 同源 rule).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from imgconv.core.converter import FileRecord

__all__ = ["BatchReport"]


@dataclass
class BatchReport:
    """Aggregated outcome of one batch run.

    Note: ARCHITECTURE.md section 4 places ``FileRecord`` here as well; it
    has lived in converter.py since T-005 (delivery note) and is imported
    from there until Primary Dev reconciles the docs.

    ``pdf_merge`` (T-021) carries the ``--pdf-merge`` outcome --
    ``(merged output path, total pages)`` -- so both consumer-facing views
    can state the merged document's path and page count (PRD FR-12:
    "报告与控制台汇总注明合并 PDF 的输出路径与总页数"); it is ``None``
    for every non-merge run.
    """

    records: list[FileRecord] = field(default_factory=list)
    pdf_merge: tuple[Path, int] | None = None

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

    def summary(self) -> str:
        """Build the console summary (FR-07): counts line + failed details.

        One line per failed record lists file and reason; the conversion
        pipeline embeds the offending path in every failed reason
        (``"<path>: <reason>"``, see ``convert_one``), so AC-06's
        "失败文件路径与原因" holds by construction.  A ``--pdf-merge`` run
        adds one line stating the merged document's path and page count
        (PRD FR-12 / ADR-17).  When any record carries an OCR outcome
        (``--ocr``, T-028/FR-16), one same-source line tallies
        ``applied`` / ``ocr-empty`` / ``failed`` and total recognised
        characters; without ``--ocr`` the output is unchanged.
        """
        lines = [
            f"批量完成:成功 {self.success_count} / 失败 {self.failed_count}"
            f" / 跳过 {self.skipped_count}(共 {self.total} 个文件)"
        ]
        if self.pdf_merge is not None:
            merged_dst, pages = self.pdf_merge
            lines.append(f"合并输出:{merged_dst}({pages} 页)")
        ocr_records = [record for record in self.records if record.ocr_status is not None]
        if ocr_records:
            applied = sum(1 for record in ocr_records if record.ocr_status == "applied")
            empty = sum(1 for record in ocr_records if record.ocr_status == "ocr-empty")
            failed = sum(1 for record in ocr_records if record.ocr_status == "failed")
            chars = sum(record.ocr_chars for record in ocr_records)
            lines.append(
                f"OCR 文字层:applied {applied} / ocr-empty {empty}"
                f" / failed {failed}(共 {chars} 字符)"
            )
        for record in self.records:
            if record.status == "failed":
                lines.append(f"失败:{record.reason}")
        return "\n".join(lines)

    def to_json(self) -> str:
        """Serialise the batch outcome to a JSON document (FR-07, ``--report``).

        Per record: src, dst, status, duration_ms, out_size, reason and --
        when any FR-15 switch was enabled (T-024) -- ``steps``, the scan
        pipeline's per-file step records (``name`` / ``status`` / ``detail``
        with the detected rotation angle, skew angle, cropped pixel counts
        and tone adjustment amounts, PRD FR-15).  ``steps`` is ``null`` for
        plain conversions.  ``src_dpi_default`` (T-025, FR-14) carries the
        platform fallback DPI when ``--dpi`` ran on a metadata-less source
        (AC-21: the assumption is reported, not silent; ``null`` otherwise).
        ``ensure_ascii=False`` keeps non-ASCII filenames readable --
        callers must write the text with ``encoding="utf-8"``.
        The counts reuse the same properties as :meth:`summary`, so both
        views stay 同源 (T-012).  ``pdf_merge`` states the merged document
        (path + page count) for a ``--pdf-merge`` run, ``null`` otherwise
        (PRD FR-12).  ``ocr_status`` (``"applied"`` / ``"ocr-empty"`` /
        ``"failed"`` or ``null`` without ``--ocr``) and ``ocr_chars``
        (``0`` when nothing was recognised) record the per-file FR-16 OCR
        outcome (T-028).
        """
        payload = {
            "total": self.total,
            "success_count": self.success_count,
            "failed_count": self.failed_count,
            "skipped_count": self.skipped_count,
            "pdf_merge": (
                {"path": str(self.pdf_merge[0]), "pages": self.pdf_merge[1]}
                if self.pdf_merge is not None
                else None
            ),
            "records": [
                {
                    "src": str(record.src),
                    "dst": str(record.dst),
                    "status": record.status,
                    "duration_ms": record.duration_ms,
                    "out_size": record.out_size,
                    "reason": record.reason,
                    "steps": (
                        [
                            {
                                "name": step.name,
                                "status": step.status,
                                "detail": step.detail,
                            }
                            for step in record.steps
                        ]
                        if record.steps
                        else None
                    ),
                    "src_dpi_default": record.src_dpi_default,
                    "ocr_status": record.ocr_status,
                    "ocr_chars": record.ocr_chars,
                }
                for record in self.records
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)
