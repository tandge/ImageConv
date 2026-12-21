#!/usr/bin/env python3
"""Local one-command CI gate (T-008).

ADR-07: the command table below (:data:`COMMANDS`) is the *single source of
truth* for CI commands -- ``.github/workflows/ci.yml`` only invokes
``python ci_local.py`` and never inlines different commands, so local and
cloud gates stay identical (AC-11 / AC-12 同源).

Standard library only (``subprocess`` + ``sys.executable``); runs on
Windows/macOS/Linux without make/bash.  Four stages:

  ① ruff check src tests
  ② black --check src tests
  ③ pytest --cov=imgconv --cov-fail-under=85
  ④ build smoke: ``python -m build --wheel``, install the produced wheel
     into a temporary venv, then run ``imgconv --version`` from it

By default every stage runs to completion; afterwards a ✅/❌ summary table
and the failure details are printed.  The exit code is non-zero when any
executed stage failed.  ``--fast`` stops after the first failing stage;
``--skip-build`` skips stage ④ (used by the ci.yml matrix jobs -- the
dedicated build-smoke job runs the full script instead).

T-030 (FR-18, ARCHITECTURE.md section 7 stage 5): ``--with-nuitka`` appends
an optional stage ⑤ (``python build_notika.py --clean --smoke`` -- Nuitka
standalone onedir build + Python-free clean-directory smoke).  The default
four-stage behaviour, timing and :data:`COMMANDS` stay unchanged.

T-GUI-10 (FR-27/AC-43): stage ⑤ now builds the default ``--target all``
(CLI + GUI onedir), runs the CLI smoke and then the clean-directory
``QT_QPA_PLATFORM=offscreen`` GUI smoke (``imgconv-gui --smoke-test``), and
finally asserts the GUI bundle has no embedded models, all six PNG icon
resources and the runtime dependency manifest (PySide6 present, no paddle).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
import venv
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "BUILD_SMOKE_TITLE",
    "COMMANDS",
    "GUI_BUNDLE_ASSERT_COMMAND",
    "NUITKA_COMMAND",
    "NUITKA_SMOKE_TITLE",
    "StageResult",
    "main",
    "run_build_smoke",
    "run_nuitka_smoke",
]

REPO_ROOT = Path(__file__).resolve().parent

#: ADR-07 命令表(唯一来源):键即汇总表中的阶段名,ci.yml 禁止内联这些命令。
COMMANDS: dict[str, list[str]] = {
    "① ruff check src tests": [sys.executable, "-m", "ruff", "check", "src", "tests"],
    "② black --check src tests": [sys.executable, "-m", "black", "--check", "src", "tests"],
    "③ pytest --cov=imgconv --cov-fail-under=85": [
        sys.executable,
        "-m",
        "pytest",
        "--cov=imgconv",
        "--cov-fail-under=85",
    ],
}

#: 阶段④的第 1 步命令(后续 venv 安装与冒烟由 :func:`run_build_smoke` 编排)。
BUILD_COMMAND: list[str] = [sys.executable, "-m", "build", "--wheel"]

#: 阶段④汇总表标题:它是多步脚本(build → 临时 venv 安装 → imgconv --version),
#: 不是单条命令,因此独立于 :data:`COMMANDS`。
BUILD_SMOKE_TITLE = "④ build 冒烟(python -m build --wheel + 临时 venv 安装 + imgconv --version)"

#: 阶段⑤(T-030, 可选 ``--with-nuitka``): Nuitka onedir 构建 + 无 Python 干净目录冒烟。
#: T-GUI-10 起 build_notika.py 默认 ``--target all``: 先 CLI 构建/冒烟, 再 GUI
#: 构建 + 无 Python 干净目录 ``QT_QPA_PLATFORM=offscreen`` 冒烟。
NUITKA_COMMAND: list[str] = [sys.executable, "build_notika.py", "--clean", "--smoke"]
NUITKA_SMOKE_TITLE = "⑤ nuitka 冒烟(build_notika.py --clean --smoke)"
#: 阶段⑤ 尾部断言(T-GUI-10/AC-43): GUI 产物无内嵌模型、六档 PNG、运行时依赖清单与体积。
GUI_BUNDLE_ASSERT_COMMAND: list[str] = [
    sys.executable,
    "-c",
    "from pathlib import Path; import build_notika as b; "
    "app = Path('dist') / 'imgconv-gui'; "
    "b.validate_gui_bundle(app); "
    "b.check_gui_size_limits(app); "
    "print('GUI bundle assertions passed: no embedded models, 6 PNG icons, PySide6 runtime deps')",
]


@dataclass
class StageResult:
    """Outcome of one CI stage, rendered by the summary table."""

    title: str
    ok: bool
    seconds: float
    output: str = ""
    ran: bool = True  # False = not executed (e.g. stopped early via --fast)


def _reconfigure_stdio() -> None:
    """Force UTF-8 output so ✅/❌/①-④ survive Windows code pages."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass  # replaced/closed streams keep their defaults


def run_command(command: list[str]) -> tuple[bool, str]:
    """Run *command* from the repo root; return ``(ok, combined output)``.

    Output is decoded as UTF-8 with replacement characters, so non-ASCII
    bytes from any tool never crash the gate itself.
    """
    env = os.environ.copy()
    if command[1:3] == ["-m", "pytest"]:
        # T-GUI-01: headless Qt for the pytest stage only; the environment is
        # passed to the child process without mutating os.environ.
        env["QT_QPA_PLATFORM"] = "offscreen"
    completed = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode == 0, output


def _stage_runner(title: str) -> Callable[[], tuple[bool, str]]:
    """Bind a :data:`COMMANDS` entry into a zero-argument stage runner."""
    return lambda: run_command(COMMANDS[title])


def _section(title: str, output: str) -> str:
    body = output.strip()
    return f"$ {title}\n{body if body else '(无输出)'}"


def run_build_smoke() -> tuple[bool, str]:
    """Stage ④: build a wheel, install it into a temp venv, smoke ``imgconv --version``.

    Fails when the wheel build fails, no wheel is produced, the wheel cannot
    be installed, or the installed ``imgconv`` script does not answer
    ``--version`` with a non-empty line and exit code 0.
    """
    pieces: list[str] = []
    ok, output = run_command(BUILD_COMMAND)
    pieces.append(_section("python -m build --wheel", output))
    if not ok:
        return False, "\n".join(pieces)
    wheels = sorted((REPO_ROOT / "dist").glob("*.whl"), key=lambda p: p.stat().st_mtime)
    if not wheels:
        pieces.append("build 未产出任何 wheel(dist/ 为空)")
        return False, "\n".join(pieces)
    wheel = wheels[-1]  # newest wheel, in case dist/ holds older artefacts
    with tempfile.TemporaryDirectory(prefix="imgconv_ci_") as tmp:
        venv_dir = Path(tmp) / "venv"
        venv.create(str(venv_dir), with_pip=True)
        bin_dir = "Scripts" if os.name == "nt" else "bin"
        exe = ".exe" if os.name == "nt" else ""
        venv_python = venv_dir / bin_dir / f"python{exe}"
        imgconv_exe = venv_dir / bin_dir / f"imgconv{exe}"
        ok, output = run_command([str(venv_python), "-m", "pip", "install", str(wheel)])
        pieces.append(_section(f"pip install {wheel.name}(临时 venv)", output))
        if not ok:
            return False, "\n".join(pieces)
        ok, output = run_command([str(imgconv_exe), "--version"])
        pieces.append(_section("imgconv --version(临时 venv)", output))
        if not ok or not output.strip():
            pieces.append("imgconv --version 未产生有效输出,冒烟失败")
            return False, "\n".join(pieces)
    return True, "\n".join(pieces)


def run_nuitka_smoke() -> tuple[bool, str]:
    """Stage ⑤ (T-030/T-GUI-10, FR-18/FR-27): build CLI+GUI, smoke both, assert bundle."""
    pieces: list[str] = []
    ok, output = run_command(NUITKA_COMMAND)
    pieces.append(_section(" ".join(NUITKA_COMMAND[1:]) + " (CLI+GUI 构建与干净目录冒烟)", output))
    if not ok:
        return False, "\n".join(pieces)
    ok, output = run_command(GUI_BUNDLE_ASSERT_COMMAND)
    pieces.append(_section("GUI 产物断言(无 .onnx/六档 PNG/依赖清单/体积)", output))
    return ok, "\n".join(pieces)


def _print_report(results: list[StageResult]) -> None:
    """Print the ✅/❌ summary table followed by failure details."""
    line = "=" * 72
    print(line)
    print("ci_local 阶段汇总")
    print("-" * 72)
    for result in results:
        if not result.ran:
            mark, seconds = "⏭ skipped", "   --  "
        else:
            mark = "✅" if result.ok else "❌"
            seconds = f"{result.seconds:6.1f}s"
        print(f"  {result.title:<66} {mark}  {seconds}")
    ran = [r for r in results if r.ran]
    passed = sum(1 for r in ran if r.ok)
    print("-" * 72)
    verdict = "全部通过" if passed == len(ran) else f"{passed}/{len(ran)} 阶段通过,存在失败"
    print(f"结果:{verdict}")
    for result in (r for r in ran if not r.ok):
        print("-" * 72)
        print(f"失败详情:{result.title}")
        print(result.output.rstrip() or "(无输出)")
    print(line)


def main(argv: list[str] | None = None) -> int:
    """Run the CI stages; return 0 only when every executed stage passed."""
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(
        prog="ci_local",
        description="ImageConv 本地一键 CI 门禁(四阶段,与 .github/workflows/ci.yml 同源,ADR-07)",
    )
    parser.add_argument(
        "--fast", action="store_true", help="首个失败阶段后立即停止,后续阶段不再执行"
    )
    parser.add_argument(
        "--skip-build", action="store_true", help="跳过阶段④ build 冒烟(ci.yml 矩阵 job 使用)"
    )
    parser.add_argument(
        "--with-nuitka",
        action="store_true",
        help="追加阶段⑤ Nuitka onedir 构建与无 Python 干净目录冒烟(默认不启用)",
    )
    args = parser.parse_args(argv)

    stages: list[tuple[str, Callable[[], tuple[bool, str]]]] = [
        (title, _stage_runner(title)) for title in COMMANDS
    ]
    if not args.skip_build:
        stages.append((BUILD_SMOKE_TITLE, run_build_smoke))
    if args.with_nuitka:
        stages.append((NUITKA_SMOKE_TITLE, run_nuitka_smoke))

    results: list[StageResult] = []
    any_failed = False
    for title, runner in stages:
        if args.fast and any_failed:
            results.append(StageResult(title=title, ok=False, seconds=0.0, ran=False))
            continue
        started = time.perf_counter()
        ok, output = runner()
        results.append(
            StageResult(title=title, ok=ok, seconds=time.perf_counter() - started, output=output)
        )
        any_failed = any_failed or not ok
    _print_report(results)
    ran = [r for r in results if r.ran]
    return 0 if ran and all(r.ok for r in ran) else 1


if __name__ == "__main__":
    raise SystemExit(main())
