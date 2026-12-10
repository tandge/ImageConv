"""T-011 tests: CLI exit-code aggregation for batch runs (AC-06, ARCHITECTURE §6).

Pure-function tests for :func:`aggregate_batch_exit_code` plus end-to-end
``main(argv)`` scenarios: 0 all-success or all-skipped, 1 partial failure
(with the failure reason accessible on stderr, TC-AC06-02), 3 all-failed
(TC-AC06-03) or input path missing.  Parameter errors (exit 2) are
regression-covered by tests/test_cli.py; the ``--report`` JSON half of
TC-AC06-02 belongs to T-012.  All samples come from conftest factories.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from imgconv.cli.main import aggregate_batch_exit_code, main
from imgconv.core.converter import FileRecord
from imgconv.core.report import BatchReport


def _record(status: str) -> FileRecord:
    return FileRecord(src=Path("a.png"), dst=Path("out/a.png"), status=status)


def _report(statuses: list[str]) -> BatchReport:
    return BatchReport(records=[_record(status) for status in statuses])


# --- aggregate_batch_exit_code (pure function, ARCHITECTURE §6) ----------------


def test_aggregate_no_failures_returns_0():
    for statuses in ([], ["success"], ["success", "success"], ["skipped"], ["skipped", "skipped"]):
        assert aggregate_batch_exit_code(_report(statuses)) == 0, statuses


def test_aggregate_partial_failure_returns_1():
    cases = (["success", "failed"], ["failed", "skipped"], ["success", "failed", "skipped"])
    for statuses in cases:
        assert aggregate_batch_exit_code(_report(statuses)) == 1, statuses


def test_aggregate_every_file_failed_returns_3():
    assert aggregate_batch_exit_code(_report(["failed"])) == 3
    assert aggregate_batch_exit_code(_report(["failed", "failed", "failed"])) == 3


# --- end-to-end exit codes via main(argv) ---------------------------------------


def _make_input_dir(tmp_path: Path) -> Path:
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    return in_dir


def test_batch_with_corrupt_file_exits_1_and_reason_is_available(
    tmp_path, make_corrupt_image, capsys
):
    in_dir = _make_input_dir(tmp_path)
    Image.new("RGB", (8, 8), (1, 2, 3)).save(in_dir / "ok.png")
    make_corrupt_image(name="in/corrupt.jpg")
    out = tmp_path / "out"
    assert main(["-i", str(in_dir), "-o", str(out), "-f", "jpg"]) == 1
    assert (out / "ok.jpg").exists()  # batch continued past the failure
    assert not (out / "corrupt.jpg").exists()
    out_text = capsys.readouterr().out
    assert "corrupt.jpg" in out_text  # TC-AC06-02: failed file + reason in the summary


def test_batch_all_corrupt_exits_3(tmp_path, make_corrupt_image):
    in_dir = _make_input_dir(tmp_path)
    make_corrupt_image(name="in/corrupt1.jpg")
    make_corrupt_image(name="in/corrupt2.jpg")
    assert main(["-i", str(in_dir), "-o", str(tmp_path / "out"), "-f", "png"]) == 3


def test_batch_missing_input_path_exits_3(tmp_path, capsys):
    ghost = tmp_path / "ghost_dir"
    assert main(["-i", str(ghost), "-o", str(tmp_path / "out"), "-f", "png"]) == 3
    assert "ghost_dir" in capsys.readouterr().err


def test_batch_all_non_image_exits_0(tmp_path, capsys):
    in_dir = _make_input_dir(tmp_path)
    (in_dir / "readme.txt").write_text("not an image", encoding="utf-8")
    (in_dir / "data.ppm").write_text("P3\n1 1\n255\n1 2 3\n", encoding="utf-8")
    out = tmp_path / "out"
    assert main(["-i", str(in_dir), "-o", str(out), "-f", "png"]) == 0
    captured = capsys.readouterr()
    assert "跳过" in captured.out  # skips are reported, not treated as failures
    assert not (out / "readme.png").exists()


def test_batch_empty_input_directory_exits_0(tmp_path, capsys):
    # TEST_PLAN RB-08: an empty directory batch has nothing failed -> exit 0.
    in_dir = _make_input_dir(tmp_path)
    assert main(["-i", str(in_dir), "-o", str(tmp_path / "out"), "-f", "png"]) == 0
    assert "批量完成" in capsys.readouterr().out
