"""T-001 minimal CLI tests: --version output matches the package version (AC-07)."""

import pytest

import imgconv
from imgconv.cli.main import main


def test_version_prints_package_version(capsys):
    exit_code = main(["--version"])
    assert exit_code == 0
    assert capsys.readouterr().out.strip() == imgconv.__version__


def test_help_exits_success(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    assert "usage:" in capsys.readouterr().out.lower()
