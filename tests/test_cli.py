"""T-001/T-007 CLI tests (ARCHITECTURE.md section 8: main(argv) called directly).

T-001 established ``--version``/``--help``; T-007 adds the full PRD 4.2
argument surface, the single-file conversion flow and the exit-code contract
(AC-07: ``--help`` documents every parameter, invalid parameters exit 2;
ARCHITECTURE.md section 6: 0 success / 2 parameter error / 3 file failure in
this task).  T-029 adds FR-17 / AC-32 (ADR-23): one verbatim
``COPYRIGHT_NOTICE`` on stderr per convert run (including partial-failure
batches), on stdout for ``--version`` and at the bottom of ``--help``,
while ``--report`` JSON and stdout summaries stay notice-free.
All samples come from the conftest.py factories generated at runtime; no
binary fixtures are committed.
"""

from __future__ import annotations

import inspect
import json
import sys

import pytest
from PIL import Image

import imgconv
import imgconv.cli.main as cli_main
from imgconv.cli.main import _reconfigure_stdio, main
from imgconv.core.errors import FileSystemError
from imgconv.core.loader import load_image

# --- T-001: version / help basics ---------------------------------------------


def test_version_prints_package_version(capsys):
    exit_code = main(["--version"])
    captured = capsys.readouterr()
    assert exit_code == 0
    # T-029 / FR-17: stdout carries the version line + COPYRIGHT_NOTICE line.
    assert captured.out.splitlines() == [imgconv.__version__, imgconv.COPYRIGHT_NOTICE]
    assert captured.err == ""


def test_help_exits_success(capsys):
    assert main(["--help"]) == 0
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    # T-029 / FR-17: epilog sits at the bottom of --help on stdout verbatim.
    assert imgconv.COPYRIGHT_NOTICE in captured.out.splitlines()
    assert captured.out.rstrip("\n").endswith(imgconv.COPYRIGHT_NOTICE)
    assert captured.err == ""


# --- AC-07: help completeness & parameter validation (exit 2) -----------------


def test_help_documents_every_parameter(capsys):
    main(["--help"])
    out = capsys.readouterr().out
    for token in (
        "-i",
        "--input",
        "-o",
        "--output",
        "-f",
        "--format",
        "-q",
        "--quality",
        "--lossless",
        "--bg",
        "--force",
        "--overwrite",
        "--report",
        "--frames",
        "--svg-scale",
        "--pdf-merge",
        "--ocr",
        "--ocr-lang",
        "--ocr-model-dir",
        "--version",
    ):
        assert token in out, f"missing {token} in --help"


def test_help_documents_m4_parameter_constraints(capsys):
    # AC-07 / ARCHITECTURE.md section 6 (v1.6 落位): the M4 parameter
    # constraints stay visible in --help -- --pdf-merge requires -f pdf
    # (else exit 2) and --svg-scale only affects SVG input.
    main(["--help"])
    out = capsys.readouterr().out
    assert "仅对 SVG 输入生效" in out  # --svg-scale scope text
    assert "仅 -f pdf 时有效" in out  # --pdf-merge constraint text
    for spelling in ("svg", "pdf"):  # the -f enum carries both M4 outputs
        assert spelling in out


def test_help_documents_m5_parameters_and_constraints(capsys):
    # T-026 / AC-07 / ARCHITECTURE.md section 6 (v1.9 落位): --dpi/--src-dpi
    # and the six FR-15 scan switches stay documented in --help with the
    # domains that exit 2 outside them (1-2400, auto|-100..100, the
    # auto/90/180/270 orientation modes), the platform fallback values
    # (Win/Linux 96, macOS 72) and the AC-23 same-format exception.
    main(["--help"])
    out = capsys.readouterr().out
    for token in (
        "--dpi",
        "--src-dpi",
        "--perspective",
        "--orient",
        "--deskew",
        "--trim",
        "--brightness",
        "--contrast",
        "--grayscale",
        "--bw",
    ):
        assert token in out, f"missing {token} in --help"
    assert "1-2400" in out  # --dpi/--src-dpi domain (1..2400, exit 2 outside)
    assert "-100..100" in out  # --brightness/--contrast domain
    assert "90/180/270" in out  # --orient modes (argparse choices)
    assert "同格式不再默认跳过" in out  # AC-23: --dpi lifts the same-format skip
    assert "96" in out and "72" in out  # platform fallback values (ADR-18)


def test_invalid_format_exits_2_and_names_parameter(capsys):
    assert main(["-i", "x.png", "-o", "out", "-f", "xyz"]) == 2
    err = capsys.readouterr().err
    assert "-f/--format" in err  # TC-AC07-02: the message names the parameter
    assert "invalid choice" in err


def test_missing_required_arguments_exit_2(capsys):
    assert main([]) == 2
    err = capsys.readouterr().err
    assert "required" in err.lower()
    assert "-i/--input" in err
    assert "-o/--output" in err
    assert "-f/--format" in err


def test_missing_output_argument_exits_2(capsys):
    assert main(["-i", "x.png", "-f", "png"]) == 2
    assert "-o/--output" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["0", "101", "abc"])
def test_quality_out_of_range_exits_2(capsys, value):
    assert main(["-i", "x.png", "-o", "out", "-f", "png", "--quality", value]) == 2
    assert "--quality" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["zzzz", "fff", "#12345", "12345g"])
def test_invalid_bg_colour_exits_2(capsys, value):
    assert main(["-i", "x.png", "-o", "out", "-f", "png", "--bg", value]) == 2
    assert "--bg" in capsys.readouterr().err


# --- single-file conversion (exit 0) and batch wiring (T-009) ------------------


def test_png_to_jpg_single_file_success(make_image, tmp_path, capsys):
    src = make_image("PNG")
    out_dir = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out_dir), "-f", "jpg"]) == 0
    dst = out_dir / "sample_png.jpg"
    assert dst.exists()
    with Image.open(dst) as out:
        assert out.format == "JPEG"
    assert "已转换" in capsys.readouterr().out


def test_directory_input_runs_batch_exit_0(tmp_path, capsys):
    in_dir = tmp_path / "in"
    (in_dir / "nested").mkdir(parents=True)
    Image.new("RGB", (8, 8), (1, 2, 3)).save(in_dir / "top.png")
    Image.new("RGB", (8, 8), (4, 5, 6)).save(in_dir / "nested" / "inner.gif")
    out_dir = tmp_path / "out"
    assert main(["-i", str(in_dir), "-o", str(out_dir), "-f", "jpg"]) == 0
    assert (out_dir / "top.jpg").exists()  # structure kept
    assert (out_dir / "nested" / "inner.jpg").exists()
    assert "批量完成" in capsys.readouterr().out


def test_directory_input_no_recursive_flag(tmp_path):
    in_dir = tmp_path / "in"
    (in_dir / "nested").mkdir(parents=True)
    Image.new("RGB", (8, 8), (1, 2, 3)).save(in_dir / "top.png")
    Image.new("RGB", (8, 8), (4, 5, 6)).save(in_dir / "nested" / "inner.gif")
    out_dir = tmp_path / "out"
    assert main(["-i", str(in_dir), "-o", str(out_dir), "-f", "jpg", "--no-recursive"]) == 0
    assert (out_dir / "top.jpg").exists()
    assert not (out_dir / "nested").exists()  # --no-recursive stays top level


def test_batch_existing_output_without_overwrite_gets_suffix(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(in_dir / "top.png")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "top.jpg").write_bytes(b"stale bytes that must survive")
    assert main(["-i", str(in_dir), "-o", str(out_dir), "-f", "jpg"]) == 0
    assert sorted(p.name for p in out_dir.iterdir()) == ["top.jpg", "top_1.jpg"]
    assert (out_dir / "top.jpg").read_bytes().startswith(b"stale")  # original untouched


def test_batch_overwrite_flag_replaces_existing_outputs(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(in_dir / "top.png")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "top.jpg").write_bytes(b"stale bytes")
    assert main(["-i", str(in_dir), "-o", str(out_dir), "-f", "jpg", "--overwrite"]) == 0
    assert [p.name for p in out_dir.iterdir()] == ["top.jpg"]  # no suffix, direct overwrite
    with Image.open(out_dir / "top.jpg") as img:
        assert img.size == (8, 8)  # a real image replaced the stale bytes


# --- same-format guard (--force) -----------------------------------------------


def test_same_format_without_force_exits_2_with_force_hint(make_image, tmp_path, capsys):
    src = make_image("PNG")
    out_dir = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out_dir), "-f", "png"]) == 2
    err = capsys.readouterr().err
    assert "--force" in err
    assert not (out_dir / "sample_png.png").exists()


def test_same_format_with_force_succeeds(make_image, tmp_path):
    src = make_image("PNG")
    out_dir = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out_dir), "-f", "png", "--force"]) == 0
    assert (out_dir / "sample_png.png").exists()


def test_jpeg_content_under_png_name_still_requires_force(make_image, tmp_path, capsys):
    # content detection wins over extension: JPEG bytes named .png need --force
    src = make_image("JPEG")
    renamed = src.with_suffix(".png")
    src.rename(renamed)
    out_dir = tmp_path / "out"
    assert main(["-i", str(renamed), "-o", str(out_dir), "-f", "jpg"]) == 2
    assert "--force" in capsys.readouterr().err


# --- file failure paths (exit 3) ------------------------------------------------


def test_corrupt_input_exits_3(make_corrupt_image, tmp_path, capsys):
    src = make_corrupt_image()
    dst = tmp_path / "out" / "corrupt.png"
    assert main(["-i", str(src), "-o", str(tmp_path / "out"), "-f", "png"]) == 3
    err = capsys.readouterr().err
    assert str(src) in err
    assert not dst.exists()


def test_missing_input_file_exits_3(tmp_path, capsys):
    src = tmp_path / "ghost.png"
    assert main(["-i", str(src), "-o", str(tmp_path / "out"), "-f", "png"]) == 3
    assert "ghost.png" in capsys.readouterr().err


# --- option wiring (ConvertOptions reaches the pipeline) ------------------------


def test_existing_output_requires_overwrite(make_image, tmp_path, capsys):
    src = make_image("PNG")
    out_dir = tmp_path / "out"
    argv = ["-i", str(src), "-o", str(out_dir), "-f", "jpg"]
    assert main(argv) == 0
    assert main(argv) == 2  # same command again: the output file exists now
    assert "--overwrite" in capsys.readouterr().err
    assert main([*argv, "--overwrite"]) == 0


def test_quality_option_reaches_jpeg_encoder(make_noise_image, tmp_path):
    src = make_noise_image()
    dst30 = tmp_path / "q30" / "noise_png.jpg"
    dst90 = tmp_path / "q90" / "noise_png.jpg"
    assert main(["-i", str(src), "-o", str(tmp_path / "q30"), "-f", "jpg", "--quality", "30"]) == 0
    assert main(["-i", str(src), "-o", str(tmp_path / "q90"), "-f", "jpg", "--quality", "90"]) == 0
    assert dst30.stat().st_size < dst90.stat().st_size


@pytest.mark.parametrize("bg", ["FF0000", "#FF0000", "ff0000"])
def test_bg_option_reaches_flattening(make_transparent_png, tmp_path, bg):
    src = make_transparent_png()  # right half is transparent
    out_dir = tmp_path / f"out_{bg.strip('#')}"
    assert main(["-i", str(src), "-o", str(out_dir), "-f", "jpg", "--bg", bg]) == 0
    with Image.open(out_dir / "transparent.jpg") as out:
        r, g, b = out.getpixel((15, 0))  # transparent area -> background colour
        assert abs(r - 255) <= 10 and g <= 10 and b <= 10


def test_lossless_option_reaches_webp_encoder(make_noise_image, tmp_path):
    src = make_noise_image()
    out_dir = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out_dir), "-f", "webp", "--lossless"]) == 0
    with Image.open(out_dir / "noise_png.webp") as out:
        assert out.format == "WEBP"
        expected = load_image(src).convert("RGB").tobytes()
        assert out.convert("RGB").tobytes() == expected


# --- T-015: CLI branch coverage (fatal batch error / report failure / stdio) ----


def test_batch_flow_fatal_error_exits_3(tmp_path, capsys, monkeypatch):
    # T-015 branch: run_batch raising ImageConvError -> stderr + exit 3, no crash.
    in_dir = tmp_path / "in"
    in_dir.mkdir()

    def broken_run_batch(src, out_dir, fmt, opts):
        raise FileSystemError(in_dir, "no permission to scan")

    monkeypatch.setattr("imgconv.cli.main.run_batch", broken_run_batch)
    assert main(["-i", str(in_dir), "-o", str(tmp_path / "out"), "-f", "png"]) == 3
    assert "no permission to scan" in capsys.readouterr().err


def test_batch_report_write_failure_exits_3(tmp_path, capsys):
    # T-015 branch: --report to an unwritable path maps to exit 3, batch still ran.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(in_dir / "top.png")
    blocker = tmp_path / "blocker"  # an existing file, not a directory
    blocker.write_text("a file, not a directory", encoding="utf-8")
    argv = [
        "-i",
        str(in_dir),
        "-o",
        str(tmp_path / "out"),
        "-f",
        "jpg",
        "--report",
        str(blocker / "report.json"),
    ]
    assert main(argv) == 3
    assert "report.json" in capsys.readouterr().err


def test_reconfigure_stdio_tolerates_broken_streams(monkeypatch):
    # T-015 branch: streams without a working reconfigure() are skipped silently.
    class Frozen:
        def reconfigure(self, **kwargs):
            raise ValueError("stream is closed/frozen")

    monkeypatch.setattr(sys, "stdout", Frozen())
    monkeypatch.setattr(sys, "stderr", Frozen())
    _reconfigure_stdio()  # must not raise


def test_help_documents_every_parser_action_from_single_source(capsys):
    # T-031 / AC-07: introspect the live parser so a newly added option
    # cannot silently skip --help documentation (including -h/--help and
    # the -r/--recursive/--no-recursive group).
    parser = cli_main.build_parser()
    main(["--help"])
    out = capsys.readouterr().out
    for action in parser._actions:
        assert action.help, action.option_strings
        for token in action.option_strings:
            assert token in out, f"missing {token} in --help"
    assert parser.epilog == imgconv.COPYRIGHT_NOTICE
    assert out.rstrip("\n").endswith(imgconv.COPYRIGHT_NOTICE)


def test_help_documents_m6_ocr_parameters_and_constraints(capsys):
    # T-028 / FR-16 (ARCHITECTURE v1.10 section 6): --ocr requires -f pdf
    # (else exit 2); --ocr-lang is restricted to ch/en; without --ocr the
    # language/model-dir flags are accepted and ignored.
    main(["--help"])
    out = capsys.readouterr().out
    assert "仅 -f pdf 时有效" in out and "ch" in out and "en" in out
    assert main(["-i", "x.png", "-o", "o", "-f", "png", "--ocr"]) == 2
    assert main(["-i", "x.png", "-o", "o", "-f", "pdf", "--ocr-lang", "de"]) == 2


# --- AC-32 / FR-17 (T-029, ADR-23): unified CLI copyright notice ---------------


def test_copyright_notice_is_verbatim_single_source():
    expected = (
        "Copyright (c) 2026 冰宁科技（北京）有限责任公司, "
        "Bingning Technology (Beijing) Co., Ltd. All Rights Reserved."
    )
    assert imgconv.COPYRIGHT_NOTICE == expected
    assert len(imgconv.COPYRIGHT_NOTICE.encode("utf-8")) > len(expected)
    # cli/main.py must reference the constant, never a hardcoded copy
    assert expected not in inspect.getsource(cli_main)


def test_convert_success_prints_copyright_once_to_stderr(make_image, tmp_path, capsys):
    src = make_image("PNG")
    assert main(["-i", str(src), "-o", str(tmp_path / "out"), "-f", "jpg"]) == 0
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [imgconv.COPYRIGHT_NOTICE]
    assert imgconv.COPYRIGHT_NOTICE not in captured.out
    assert "已转换" in captured.out


def test_batch_all_success_prints_copyright_once_to_stderr(tmp_path, capsys):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(in_dir / "a.png")
    Image.new("RGB", (8, 8), (4, 5, 6)).save(in_dir / "b.png")
    assert main(["-i", str(in_dir), "-o", str(tmp_path / "out"), "-f", "jpg"]) == 0
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [imgconv.COPYRIGHT_NOTICE]
    assert imgconv.COPYRIGHT_NOTICE not in captured.out
    assert "成功 2 / 失败 0 / 跳过 0" in captured.out


def test_convert_partial_failure_prints_copyright_once_to_stderr(make_mixed_tree, tmp_path, capsys):
    tree = make_mixed_tree()
    assert main(["-i", str(tree), "-o", str(tmp_path / "out"), "-f", "webp"]) == 1
    captured = capsys.readouterr()
    assert captured.err.count(imgconv.COPYRIGHT_NOTICE) == 1
    assert imgconv.COPYRIGHT_NOTICE not in captured.out
    assert "成功 3 / 失败 1" in captured.out


def test_convert_single_failure_prints_copyright_once_to_stderr(
    make_corrupt_image, tmp_path, capsys
):
    src = make_corrupt_image()
    assert main(["-i", str(src), "-o", str(tmp_path / "out"), "-f", "png"]) == 3
    captured = capsys.readouterr()
    assert captured.err.count(imgconv.COPYRIGHT_NOTICE) == 1
    assert imgconv.COPYRIGHT_NOTICE not in captured.out


def test_report_json_and_stdout_exclude_copyright_notice(make_mixed_tree, tmp_path, capsys):
    tree = make_mixed_tree()
    report_path = tmp_path / "report.json"
    assert (
        main(
            [
                "-i",
                str(tree),
                "-o",
                str(tmp_path / "out"),
                "-f",
                "webp",
                "--report",
                str(report_path),
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert captured.err.count(imgconv.COPYRIGHT_NOTICE) == 1
    raw_json = report_path.read_text(encoding="utf-8")
    assert imgconv.COPYRIGHT_NOTICE not in raw_json
    assert "冰宁科技" not in raw_json
    json.loads(raw_json)  # still pure machine-readable JSON
    assert imgconv.COPYRIGHT_NOTICE not in captured.out


@pytest.mark.parametrize(
    "argv",
    [
        ["-i", "x.png", "-o", "out", "-f", "xyz"],
        ["-i", "x.png", "-f", "png"],
        ["-i", "x.png", "-o", "out", "-f", "png", "--ocr"],
    ],
)
def test_param_error_exit_2_does_not_pollute_stdout(argv, capsys):
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""  # no summary / copyright leaked onto stdout
    assert "error:" in captured.err.lower()
