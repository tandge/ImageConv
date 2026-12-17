"""T-015 tests: TC-AC12-01/02 one-command local gate (AC-11/AC-12).

TEST_PLAN section 3 marks this file slow: it shells out to
``python ci_local.py`` and is skipped unless ``IMGCONV_TEST_CI_LOCAL=1`` is
exported, so the default pytest run -- and ci_local's own stage 3 -- never
recurse into the gate itself.  Run ``IMGCONV_TEST_CI_LOCAL=1 python -m pytest
tests/test_ci_local.py`` to exercise it (several minutes: stage 4 builds a
wheel and installs it into a temporary venv).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ci_local  # noqa: E402

requires_ci_local = pytest.mark.skipif(
    os.environ.get("IMGCONV_TEST_CI_LOCAL") != "1",
    reason="runs python ci_local.py (slow); export IMGCONV_TEST_CI_LOCAL=1 to include",
)


def _run_ci_local(*extra_args: str):
    env = dict(os.environ)
    env.pop("IMGCONV_TEST_CI_LOCAL", None)  # keep the nested pytest run from recursing
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "ci_local.py", *extra_args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        timeout=900,
    )


@requires_ci_local
def test_ci_local_runs_all_four_stages_green():
    # TC-AC12-01 (AC-11/AC-12): one command runs ruff/black/pytest/build green.
    result = _run_ci_local()
    out = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    assert result.returncode == 0, out
    assert "全部通过" in out
    for stage in ("① ruff check", "② black --check", "③ pytest --cov", "④ build 冒烟"):
        assert stage in out, stage


@requires_ci_local
def test_ci_local_fails_on_lint_probe():
    # TC-AC12-02 (AC-12): an ruff F401 violation anywhere in tests fails the gate.
    probe = ROOT / "tests" / "_lint_probe_t015.py"
    probe.write_text("import os\n", encoding="utf-8")
    try:
        result = _run_ci_local("--fast")  # stage 1 fails -> stop there
    finally:
        probe.unlink(missing_ok=True)
    out = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    assert result.returncode != 0, out
    assert "❌" in out
    assert "F401" in out  # the gate reports the actual rule violation


# --- T-030: optional stage ⑤ (--with-nuitka), fast unit tests (no compile) ----


def test_default_stages_exclude_nuitka(monkeypatch, capsys):
    called: list[str] = []
    monkeypatch.setattr(ci_local, "run_command", lambda cmd: (called.append(cmd[2]) or True, "ok"))
    monkeypatch.setattr(ci_local, "run_build_smoke", lambda: (called.append("wheel") or True, "ok"))
    monkeypatch.setattr(
        ci_local, "run_nuitka_smoke", lambda: pytest.fail("nuitka ran without --with-nuitka")
    )
    assert ci_local.main([]) == 0
    out = capsys.readouterr().out
    assert "④ build 冒烟" in out and "⑤ nuitka" not in out
    assert called == ["ruff", "black", "pytest", "wheel"]


def test_with_nuitka_appends_stage_five(monkeypatch, capsys):
    called: list[object] = []
    monkeypatch.setattr(ci_local, "run_command", lambda cmd: (called.append(cmd) or True, "ok"))
    monkeypatch.setattr(ci_local, "run_build_smoke", lambda: (called.append("wheel") or True, "ok"))
    monkeypatch.setattr(
        ci_local,
        "run_nuitka_smoke",
        lambda: (called.append(list(ci_local.NUITKA_COMMAND)) or True, "smoke ok"),
    )
    assert ci_local.main(["--with-nuitka"]) == 0
    out = capsys.readouterr().out
    assert "④ build 冒烟" in out and "⑤ nuitka 冒烟" in out
    assert called[-2] == "wheel" and called[-1][1:] == ["build_notika.py", "--clean", "--smoke"]


def test_with_nuitka_honours_fast_fail_stop(monkeypatch, capsys):
    calls: list[str] = []

    def failing_first(cmd):
        calls.append(cmd[2])
        return (False, "lint boom") if cmd[2] == "ruff" else (True, "ok")

    monkeypatch.setattr(ci_local, "run_command", failing_first)
    monkeypatch.setattr(ci_local, "run_build_smoke", lambda: pytest.fail("wheel should be skipped"))
    monkeypatch.setattr(
        ci_local, "run_nuitka_smoke", lambda: pytest.fail("nuitka should be skipped")
    )
    assert ci_local.main(["--fast", "--with-nuitka"]) != 0
    out = capsys.readouterr().out
    assert out.count("⏭ skipped") == 4  # stages ②③④⑤ all skipped after stage ① fails
    assert calls == ["ruff"]


def test_skip_build_with_nuitka_runs_only_lint_test_and_stage_five(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(ci_local, "run_command", lambda cmd: (called.append(cmd[2]) or True, "ok"))
    monkeypatch.setattr(
        ci_local, "run_build_smoke", lambda: pytest.fail("stage 4 should be skipped")
    )
    monkeypatch.setattr(
        ci_local, "run_nuitka_smoke", lambda: (called.append("nuitka") or True, "ok")
    )
    assert ci_local.main(["--skip-build", "--with-nuitka"]) == 0
    assert called == ["ruff", "black", "pytest", "nuitka"]
