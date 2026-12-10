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

pytestmark = pytest.mark.skipif(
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


def test_ci_local_runs_all_four_stages_green():
    # TC-AC12-01 (AC-11/AC-12): one command runs ruff/black/pytest/build green.
    result = _run_ci_local()
    out = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    assert result.returncode == 0, out
    assert "全部通过" in out
    for stage in ("① ruff check", "② black --check", "③ pytest --cov", "④ build 冒烟"):
        assert stage in out, stage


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
