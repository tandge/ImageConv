"""T-GUI-10 tests: Nuitka GUI packaging, smoke and Release attachment (FR-27/AC-43).

Real Nuitka compilation and the Python-free GUI offscreen smoke run only via
``ci_local.py --with-nuitka`` (or ``python build_notika.py``); the default
pytest suite uses mocks/temp dirs so the 9-matrix CI never compiles.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import build_notika  # noqa: E402
import ci_local  # noqa: E402


def _is_gui_command(cmd: list[str]) -> bool:
    return any(Path(str(arg)).as_posix().endswith("imgconv/gui/app.py") for arg in cmd)


def _ok(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr=stderr)


def _make_icon_dir(root: Path, *, shorthand: bool = False, sizes=None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for size in sizes or build_notika.GUI_ICON_SIZES:
        name = f"icon_{size}.png" if shorthand else f"icon_{size}x{size}.png"
        (root / name).write_bytes(f"png-{size}".encode())
    return root


def _make_gui_app(root: Path, *, icons: bool = True, qt_conf: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / build_notika._gui_exe_name()).write_bytes(b"MZ")
    if icons:
        dest = root / build_notika.GUI_RESOURCE_PNG_RELPATH
        dest.mkdir(parents=True, exist_ok=True)
        for size in build_notika.GUI_ICON_SIZES:
            (dest / f"icon_{size}x{size}.png").write_bytes(f"png-{size}".encode())
    if qt_conf:
        (root / build_notika.QT_CONF_FILENAME).write_text(
            build_notika.QT_CONF_CONTENT, encoding="utf-8", newline="\n"
        )
    return root


def _pyproject_with_deps(tmp_path: Path, deps: list[str]) -> Path:
    quoted = ",\n".join(f'    "{dep}"' for dep in deps)
    path = tmp_path / "pyproject.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[project]\nname = "imgconv"\nversion = "0.0.0"\n'
        f"dependencies = [\n{quoted},\n]\n\n[project.optional-dependencies]\n"
        'dev = ["pytest"]\n',
        encoding="utf-8",
    )
    return path


# --- parser & default target ---------------------------------------------------


def test_parser_defaults_to_all_target_and_accepts_cli_gui():
    parser = build_notika.build_parser()
    args = parser.parse_args([])
    assert args.target == "all"
    assert build_notika.BUILD_TARGETS == ("all", "cli", "gui")
    assert parser.parse_args(["--target", "cli"]).target == "cli"
    assert parser.parse_args(["--target", "gui"]).target == "gui"
    with pytest.raises(SystemExit):
        parser.parse_args(["--target", "bogus"])


# --- GUI Nuitka command assembly ----------------------------------------------


def test_gui_command_flags_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika.sys, "platform", "win32")
    cmd = build_notika.build_gui_nuitka_command(tmp_path, 6, "msvc", msvc_version="14.3")
    for flag in (
        "--standalone",
        "--output-filename=imgconv-gui",
        "--jobs=6",
        "--enable-plugin=pyside6",
        "--include-qt-plugins=platforms,imageformats",
        "--include-package=imgconv",
        "--include-package=onnxruntime",
        "--include-package-data=onnxruntime",
        "--noinclude-data-files=*.onnx",
        "--include-package=cv2",
        "--nofollow-import-to=paddle",
        "--nofollow-import-to=paddleocr",
        "--windows-icon-from-ico=resources/ico/icon.ico",
        "--windows-console-mode=disable",
        "--msvc=14.3",
        "--force-dll-dependency-cache-update",
    ):
        assert flag in cmd, flag
    assert "--onefile" not in cmd
    assert "--macos-app-icon=resources/icns/icon.icns" not in cmd
    assert f"--user-plugin={build_notika.WINDOWS_USER_PLUGIN}" in cmd
    assert f"--user-plugin={build_notika.MACOS_USER_PLUGIN}" not in cmd
    assert cmd[-1] == str(build_notika.GUI_ENTRY_POINT)
    assert _is_gui_command([cmd[-1]])


def test_gui_command_darwin_icon_plugin_and_linux_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika.sys, "platform", "darwin")
    mac_cmd = build_notika.build_gui_nuitka_command(tmp_path, 2, "clang")
    assert "--macos-app-icon=resources/icns/icon.icns" in mac_cmd
    assert f"--user-plugin={build_notika.MACOS_USER_PLUGIN}" in mac_cmd
    assert f"--user-plugin={build_notika.WINDOWS_USER_PLUGIN}" not in mac_cmd
    assert not any(flag.startswith("--windows-icon-from-ico=") for flag in mac_cmd)
    assert not any(flag.startswith("--msvc=") for flag in mac_cmd)
    assert "--force-dll-dependency-cache-update" not in mac_cmd

    monkeypatch.setattr(build_notika.sys, "platform", "linux")
    linux_cmd = build_notika.build_gui_nuitka_command(tmp_path, 4, "gcc")
    for flag in (
        "--standalone",
        "--enable-plugin=pyside6",
        "--include-qt-plugins=platforms,imageformats",
        "--jobs=4",
    ):
        assert flag in linux_cmd, flag
    assert not any(
        flag.startswith(("--windows-icon-from-ico=", "--macos-app-icon=")) for flag in linux_cmd
    )
    assert not any(
        flag.startswith(("--user-plugin=", "--msvc=", "--mingw64")) for flag in linux_cmd
    )
    assert "--force-dll-dependency-cache-update" not in linux_cmd
    assert linux_cmd[-1] == str(build_notika.GUI_ENTRY_POINT)


def test_gui_command_windows_mingw_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika.sys, "platform", "win32")
    assert "--mingw64" in build_notika.build_gui_nuitka_command(tmp_path, 2, "gcc")


def test_gui_sources_import_only_core_gui_widgets_and_smoke_contract():
    gui_dir = ROOT / "src" / "imgconv" / "gui"
    allowed = {"PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets"}
    found = set()
    for path in sorted(gui_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("PySide6")
            ):
                found.add(node.module)
                assert node.module in allowed, f"{path.name} imports {node.module}"
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("PySide6"):
                        found.add(alias.name)
                        assert alias.name in allowed, f"{path.name} imports {alias.name}"
    assert found == allowed
    app_source = (gui_dir / "app.py").read_text(encoding="utf-8")
    assert "--smoke-test" in app_source
    assert "window.close" in app_source


# --- artifact cleanup & GUI product dirs --------------------------------------


def test_clean_artifacts_covers_gui_products_and_rejects_other_paths(tmp_path):
    out = tmp_path / "out"
    for name in ("imgconv", "imgconv-gui", "main.dist", "app.dist"):
        (out / name).mkdir(parents=True)
        (out / name / "old.bin").write_bytes(b"old")
    (out / "keep.txt").write_text("keep", encoding="utf-8")
    build_notika.clean_artifacts(out)
    for name in ("imgconv", "imgconv-gui", "main.dist", "app.dist"):
        assert not (out / name).exists(), name
    assert (out / "keep.txt").read_text(encoding="utf-8") == "keep"
    with pytest.raises(build_notika.BuildError, match="非法的产物清理路径"):
        build_notika._artifact_path(out, "other")


# --- icon resource copy/assertions --------------------------------------------


def test_copy_gui_icon_resources_copies_only_six_tiers(tmp_path):
    png_dir = _make_icon_dir(tmp_path / "src_png")
    for extra in ("icon_512x512.png", "icon_1024x1024.png"):
        (png_dir / extra).write_bytes(b"large")
    app = tmp_path / "app"
    app.mkdir()
    copied = build_notika.copy_gui_icon_resources(app, png_dir)
    assert len(copied) == 6
    dest = app / build_notika.GUI_RESOURCE_PNG_RELPATH
    assert sorted(p.name for p in dest.iterdir()) == sorted(
        f"icon_{size}x{size}.png" for size in build_notika.GUI_ICON_SIZES
    )
    assert not (dest / "icon_512x512.png").exists()
    assert not (dest / "icon_1024x1024.png").exists()
    assert build_notika.missing_gui_icon_resources(app) == []


def test_copy_gui_icon_resources_supports_shorthand_names(tmp_path):
    png_dir = _make_icon_dir(tmp_path / "shorthand", shorthand=True)
    app = tmp_path / "app"
    app.mkdir()
    build_notika.copy_gui_icon_resources(app, png_dir)
    assert build_notika.missing_gui_icon_resources(app) == []
    dest = app / build_notika.GUI_RESOURCE_PNG_RELPATH
    assert sorted(p.name for p in dest.iterdir()) == sorted(
        f"icon_{size}.png" for size in build_notika.GUI_ICON_SIZES
    )


def test_gui_icon_source_paths_rejects_missing_or_empty_tier(tmp_path):
    png_dir = _make_icon_dir(tmp_path / "png", sizes=(16, 32, 48, 64, 128))
    (png_dir / "icon_64x64.png").write_bytes(b"")  # empty file does not count
    with pytest.raises(build_notika.BuildError, match="缺少 GUI 图标资源"):
        build_notika.gui_icon_source_paths(png_dir)

    missing = build_notika.missing_gui_icon_resources(tmp_path / "empty_app")
    assert len(missing) == 6
    assert "icon_256x256.png" in missing


def test_repository_icon_resources_contain_six_required_tiers():
    png_dir = ROOT / "resources" / "png"
    if not png_dir.is_dir():
        pytest.skip("resources/ 图标资产尚未纳入版本库(由图标相关任务提交)")
    assert build_notika.missing_gui_icon_resources(ROOT / "unused", png_dir) == []
    sources = build_notika.gui_icon_source_paths(png_dir)
    assert [p.name for p in sources] == [
        f"icon_{size}x{size}.png" for size in build_notika.GUI_ICON_SIZES
    ]
    assert (ROOT / build_notika.WINDOWS_ICON_RELPATH).is_file()
    assert (ROOT / build_notika.MACOS_ICON_RELPATH).is_file()


# --- no embedded models & dependency manifest --------------------------------


@pytest.mark.parametrize("suffix", [".onnx", ".pdmodel", ".pdiparams", ".ONNX"])
def test_validate_gui_bundle_rejects_embedded_models(tmp_path, suffix):
    app = _make_gui_app(tmp_path / "app")
    leaked = app / "nested" / f"model{suffix}"
    leaked.parent.mkdir(parents=True)
    leaked.write_bytes(b"weights")
    with pytest.raises(build_notika.BuildError, match="禁止内嵌 OCR 模型文件"):
        build_notika.validate_gui_bundle(app)
    assert leaked in build_notika.find_embedded_models(app)


def test_write_gui_qt_conf_points_qt_to_bundled_plugins(tmp_path):
    app = tmp_path / "imgconv-gui"
    path = build_notika.write_gui_qt_conf(app)
    assert path == app / build_notika.QT_CONF_FILENAME
    text = path.read_text(encoding="utf-8")
    assert text == "[Paths]\nPlugins = PySide6/qt-plugins\n"
    # re-writing is idempotent
    assert build_notika.write_gui_qt_conf(app) == path
    assert path.read_text(encoding="utf-8") == text


def test_validate_gui_bundle_requires_icons_and_good_dependencies(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    with pytest.raises(build_notika.BuildError, match="缺少运行时图标资源"):
        build_notika.validate_gui_bundle(app)

    _make_gui_app(app)
    build_notika.validate_gui_bundle(app)  # real repo pyproject is compliant

    missing_pyside = _pyproject_with_deps(tmp_path / "no_pyside", ["Pillow>=10"])
    with pytest.raises(build_notika.BuildError, match="缺少 PySide6"):
        build_notika.validate_gui_bundle(app, missing_pyside)
    with pytest.raises(build_notika.BuildError, match="GUI 产物目录不存在"):
        build_notika.validate_gui_bundle(tmp_path / "absent")


def test_runtime_dependency_manifest_parsing_and_paddle_rejection(tmp_path):
    deps = build_notika.runtime_dependencies()
    assert any(build_notika._dependency_name(d) == "pyside6" for d in deps)
    assert build_notika.validate_runtime_dependencies() == deps

    good = _pyproject_with_deps(tmp_path / "good", ["Pillow>=10", "PySide6>=6.8,<6.13"])
    assert build_notika.runtime_dependencies(good) == ["Pillow>=10", "PySide6>=6.8,<6.13"]

    bad_specs = (
        "paddlepaddle>=2.6",
        "PaddleOCR>=2.0",
        "paddlepaddle_gpu>=2.6",
        "paddleocr[all]>=2.0",
    )
    for index, forbidden in enumerate(bad_specs):
        path = _pyproject_with_deps(tmp_path / f"bad_{index}", ["PySide6", forbidden])
        with pytest.raises(build_notika.BuildError, match="paddlepaddle/paddleocr"):
            build_notika.validate_runtime_dependencies(path)


def test_runtime_dependency_manifest_error_branches(tmp_path):
    with pytest.raises(build_notika.BuildError, match="无法读取"):
        build_notika.runtime_dependencies(tmp_path / "missing.toml")

    no_project = tmp_path / "no_project.toml"
    no_project.write_text("[tool.x]\na = 1\n", encoding="utf-8")
    with pytest.raises(build_notika.BuildError, match=r"\[project\]"):
        build_notika.runtime_dependencies(no_project)

    no_deps = tmp_path / "no_deps.toml"
    no_deps.write_text('[project]\nname = "x"\n', encoding="utf-8")
    with pytest.raises(build_notika.BuildError, match="dependencies"):
        build_notika.runtime_dependencies(no_deps)


# --- size budgets -------------------------------------------------------------


def test_gui_size_limits_enforced_for_extracted_dir_and_zip(tmp_path, monkeypatch):
    app = tmp_path / "imgconv-gui"
    app.mkdir()
    (app / "data.bin").write_bytes(b"x" * 2048)
    archive = tmp_path / "gui.zip"
    archive.write_bytes(b"z" * 512)

    extracted, zip_size = build_notika.check_gui_size_limits(app, archive)
    assert extracted == 2048 and zip_size == 512
    assert build_notika.check_gui_size_limits(app) == (2048, None)

    monkeypatch.setattr(build_notika, "GUI_EXTRACTED_LIMIT_BYTES", 1024)
    with pytest.raises(build_notika.BuildError, match="超过预算"):
        build_notika.check_gui_size_limits(app)
    monkeypatch.setattr(build_notika, "GUI_EXTRACTED_LIMIT_BYTES", 1024 * 1024 * 1024)

    monkeypatch.setattr(build_notika, "GUI_ZIP_LIMIT_BYTES", 100)
    with pytest.raises(build_notika.BuildError, match="压缩包体积"):
        build_notika.check_gui_size_limits(app, archive)
    with pytest.raises(build_notika.BuildError, match="压缩包不存在"):
        build_notika.check_gui_size_limits(app, tmp_path / "missing.zip")
    with pytest.raises(build_notika.BuildError, match="GUI 产物目录不存在"):
        build_notika.check_gui_size_limits(tmp_path / "absent")
    assert build_notika.GUI_ZIP_LIMIT_MB == 350
    assert build_notika.GUI_EXTRACTED_LIMIT_MB == 650


# --- build orchestration ------------------------------------------------------


def _patch_preflight(monkeypatch):
    monkeypatch.setattr(build_notika, "check_python_version", lambda *a, **k: None)
    monkeypatch.setattr(build_notika, "check_nuitka", lambda: None)
    monkeypatch.setattr(build_notika, "detect_c_compiler", lambda: "msvc")
    monkeypatch.setattr(build_notika, "detect_msvc_version", lambda: None)


def _patch_icon_sources(monkeypatch, tmp_path: Path) -> None:
    """Point GUI icon copying at temp fixtures so tests do not need resources/ in git."""
    png_dir = _make_icon_dir(tmp_path / "icon_sources")
    sources = [png_dir / f"icon_{size}x{size}.png" for size in build_notika.GUI_ICON_SIZES]
    monkeypatch.setattr(build_notika, "gui_icon_source_paths", lambda png_dir=None: list(sources))


def _fake_build_run(tmp_path: Path, calls: list[list[str]], *, leaked_suffix: str | None = None):
    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        is_gui = _is_gui_command(cmd)
        dist_name = "app.dist" if is_gui else "main.dist"
        exe_name = (
            build_notika._gui_exe_name()
            if is_gui
            else ("imgconv.exe" if sys.platform == "win32" else "imgconv")
        )
        dist = tmp_path / "out" / dist_name
        dist.mkdir(parents=True, exist_ok=True)
        (dist / exe_name).write_bytes(b"MZ")
        if leaked_suffix and is_gui:
            (dist / f"leaked{leaked_suffix}").write_bytes(b"weights")
        return _ok()

    return fake_run


def test_main_default_all_builds_cli_then_gui_with_resources(tmp_path, monkeypatch):
    _patch_preflight(monkeypatch)
    _patch_icon_sources(monkeypatch, tmp_path)
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", _fake_build_run(tmp_path, calls))

    assert build_notika.main(["--output-dir", str(tmp_path / "out"), "--jobs", "2"]) == 0
    assert len(calls) == 2
    assert any(Path(str(arg)).as_posix().endswith("imgconv/cli/main.py") for arg in calls[0])
    assert _is_gui_command(calls[1])
    assert "--enable-plugin=pyside6" not in calls[0]
    assert "--enable-plugin=pyside6" in calls[1]

    cli_dir = tmp_path / "out" / "imgconv"
    gui_dir = tmp_path / "out" / "imgconv-gui"
    assert cli_dir.is_dir() and gui_dir.is_dir()
    assert build_notika.missing_gui_icon_resources(gui_dir) == []
    assert len(list((gui_dir / "resources" / "png").iterdir())) == 6
    qt_conf = gui_dir / build_notika.QT_CONF_FILENAME
    assert qt_conf.is_file()
    assert qt_conf.read_text(encoding="utf-8") == build_notika.QT_CONF_CONTENT
    assert not (cli_dir / build_notika.QT_CONF_FILENAME).exists()
    assert build_notika.find_embedded_models(cli_dir) == []
    assert build_notika.find_embedded_models(gui_dir) == []


def test_main_target_cli_and_gui_only_build_selected_target(tmp_path, monkeypatch):
    _patch_preflight(monkeypatch)
    _patch_icon_sources(monkeypatch, tmp_path)
    cli_calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", _fake_build_run(tmp_path, cli_calls))
    out = tmp_path / "out"
    assert build_notika.main(["--target", "cli", "--output-dir", str(out)]) == 0
    assert len(cli_calls) == 1
    assert (out / "imgconv").is_dir() and not (out / "imgconv-gui").exists()

    gui_calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", _fake_build_run(tmp_path, gui_calls))
    assert build_notika.main(["--target", "gui", "--output-dir", str(out)]) == 0
    assert len(gui_calls) == 1
    assert _is_gui_command(gui_calls[0])
    assert (out / "imgconv-gui").is_dir()
    assert (out / "imgconv-gui" / build_notika.QT_CONF_FILENAME).is_file()


def test_main_all_with_smoke_runs_cli_smoke_before_gui_build_and_smoke(tmp_path, monkeypatch):
    _patch_preflight(monkeypatch)
    _patch_icon_sources(monkeypatch, tmp_path)
    events: list[str] = []

    def fake_run(cmd, **kwargs):
        is_gui = _is_gui_command(cmd)
        events.append("build:gui" if is_gui else "build:cli")
        dist = tmp_path / "out" / ("app.dist" if is_gui else "main.dist")
        dist.mkdir(parents=True, exist_ok=True)
        exe_name = (
            build_notika._gui_exe_name()
            if is_gui
            else ("imgconv.exe" if sys.platform == "win32" else "imgconv")
        )
        (dist / exe_name).write_bytes(b"MZ")
        return _ok()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        build_notika, "run_smoke", lambda app, model_dir=None: events.append(f"smoke:{app.name}")
    )
    monkeypatch.setattr(
        build_notika, "run_gui_smoke", lambda app: events.append(f"smoke:{app.name}")
    )
    assert build_notika.main(["--output-dir", str(tmp_path / "out"), "--smoke"]) == 0
    assert events == ["build:cli", "smoke:imgconv", "build:gui", "smoke:imgconv-gui"]


def test_main_gui_failure_branches_return_nonzero(tmp_path, capsys, monkeypatch):
    _patch_preflight(monkeypatch)
    _patch_icon_sources(monkeypatch, tmp_path)

    def failing_compile(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 2, "", "compile boom")

    monkeypatch.setattr(subprocess, "run", failing_compile)
    assert build_notika.main(["--target", "gui", "--output-dir", str(tmp_path / "out")]) != 0
    assert "Nuitka 编译失败(target=gui" in capsys.readouterr().err

    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", _fake_build_run(tmp_path, calls, leaked_suffix=".onnx"))
    assert build_notika.main(["--target", "gui", "--output-dir", str(tmp_path / "out")]) != 0
    err = capsys.readouterr().err
    assert "禁止内嵌 OCR 模型文件" in err and "leaked.onnx" in err

    calls = []
    monkeypatch.setattr(subprocess, "run", _fake_build_run(tmp_path, calls))
    monkeypatch.setattr(build_notika, "GUI_EXTRACTED_LIMIT_BYTES", 1)
    assert build_notika.main(["--target", "gui", "--output-dir", str(tmp_path / "out")]) != 0
    assert "超过预算" in capsys.readouterr().err


def test_main_gui_missing_icon_resources_fails(tmp_path, capsys, monkeypatch):
    _patch_preflight(monkeypatch)
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", _fake_build_run(tmp_path, calls))

    def missing_sources(png_dir=None):
        raise build_notika.BuildError("缺少 GUI 图标资源(16~256 六档 PNG): icon_16x16.png")

    monkeypatch.setattr(build_notika, "gui_icon_source_paths", missing_sources)
    assert build_notika.main(["--target", "gui", "--output-dir", str(tmp_path / "out")]) != 0
    assert "缺少 GUI 图标资源" in capsys.readouterr().err


# --- GUI clean-directory smoke -------------------------------------------------


def test_gui_exe_name_per_platform(monkeypatch):
    monkeypatch.setattr(build_notika.sys, "platform", "win32")
    assert build_notika._gui_exe_name() == "imgconv-gui.exe"
    monkeypatch.setattr(build_notika.sys, "platform", "linux")
    assert build_notika._gui_exe_name() == "imgconv-gui"
    monkeypatch.setattr(build_notika.sys, "platform", "darwin")
    assert build_notika._gui_exe_name() == "imgconv-gui"


def test_run_gui_smoke_copies_to_clean_dir_offscreen_and_runs_smoke_test(tmp_path, monkeypatch):
    app = _make_gui_app(tmp_path / "imgconv-gui")
    monkeypatch.setenv("PYTHONPATH", "D:/repo/src")
    monkeypatch.setenv("CONDA_PREFIX", "D:/conda")
    seen: dict = {}

    def fake_run_exe(exe, args, env, cwd):
        seen.update(exe=exe, args=args, env=env, cwd=cwd)
        assert exe.is_file()  # executable exists inside the clean copy
        return _ok(stdout="smoke ok")

    monkeypatch.setattr(build_notika, "_run_exe", fake_run_exe)
    build_notika.run_gui_smoke(app)
    assert seen["args"] == ["--smoke-test"]
    assert seen["env"]["QT_QPA_PLATFORM"] == "offscreen"
    assert "PYTHONPATH" not in seen["env"] and "CONDA_PREFIX" not in seen["env"]
    assert seen["exe"].name == build_notika._gui_exe_name()
    assert seen["exe"].parent.name == "clean_app"
    assert seen["exe"].parent != app
    assert not str(seen["exe"]).startswith(str(app))


def test_run_gui_smoke_failure_branches(tmp_path):
    with pytest.raises(build_notika.BuildError, match="产物目录不存在"):
        build_notika.run_gui_smoke(tmp_path / "missing")

    app = _make_gui_app(tmp_path / "app")
    (app / build_notika._gui_exe_name()).unlink()
    with pytest.raises(build_notika.BuildError, match="未找到可执行文件"):
        build_notika.run_gui_smoke(app)

    app_no_icons = _make_gui_app(tmp_path / "no_icons", icons=False)
    with pytest.raises(build_notika.BuildError, match="缺少运行时图标资源"):
        build_notika.run_gui_smoke(app_no_icons)

    app_no_qt_conf = _make_gui_app(tmp_path / "no_qt_conf", qt_conf=False)
    with pytest.raises(build_notika.BuildError, match=r"缺少 Qt 插件配置 qt\.conf"):
        build_notika.run_gui_smoke(app_no_qt_conf)

    leaked_app = _make_gui_app(tmp_path / "leaked")
    (leaked_app / "det.onnx").write_bytes(b"weights")
    with pytest.raises(build_notika.BuildError, match="禁止内嵌 OCR 模型文件"):
        build_notika.run_gui_smoke(leaked_app)


def test_run_gui_smoke_nonzero_exit_and_timeout(tmp_path, monkeypatch):
    app = _make_gui_app(tmp_path / "app")
    monkeypatch.setattr(
        build_notika,
        "_run_exe",
        lambda exe, args, env, cwd: subprocess.CompletedProcess(
            [str(exe), *args], 3, "stdout detail", "stderr detail"
        ),
    )
    with pytest.raises(build_notika.BuildError, match=r"GUI 冒烟失败\(exit=3\)"):
        build_notika.run_gui_smoke(app)

    def raise_timeout(exe, args, env, cwd):
        raise subprocess.TimeoutExpired([str(exe), *args], 180)

    monkeypatch.setattr(build_notika, "_run_exe", raise_timeout)
    with pytest.raises(build_notika.BuildError, match="GUI 冒烟超时"):
        build_notika.run_gui_smoke(app)


def test_run_gui_smoke_rejects_bad_runtime_dependencies(tmp_path, monkeypatch):
    app = _make_gui_app(tmp_path / "app")

    def reject_deps(pyproject=None):
        raise build_notika.BuildError("运行时依赖清单不得包含 paddlepaddle/paddleocr(AC-43)")

    monkeypatch.setattr(build_notika, "validate_runtime_dependencies", reject_deps)
    with pytest.raises(build_notika.BuildError, match="paddlepaddle/paddleocr"):
        build_notika.run_gui_smoke(app)


# --- ci_local stage ⑤ contracts ------------------------------------------------


def test_ci_local_nuitka_command_default_target_and_gui_assert():
    assert ci_local.NUITKA_COMMAND[1:] == ["build_notika.py", "--clean", "--smoke"]
    assert "--target" not in ci_local.NUITKA_COMMAND
    assert ci_local.GUI_BUNDLE_ASSERT_COMMAND[:2] == [sys.executable, "-c"]
    script = ci_local.GUI_BUNDLE_ASSERT_COMMAND[2]
    assert "imgconv-gui" in script
    assert "validate_gui_bundle" in script
    assert "check_gui_size_limits" in script


def test_ci_local_run_nuitka_smoke_runs_build_then_gui_assertions(monkeypatch):
    ran: list[list[str]] = []

    def fake_run_command(command):
        ran.append(list(command))
        return True, f"output-{len(ran)}"

    monkeypatch.setattr(ci_local, "run_command", fake_run_command)
    ok, output = ci_local.run_nuitka_smoke()
    assert ok is True
    assert ran == [ci_local.NUITKA_COMMAND, ci_local.GUI_BUNDLE_ASSERT_COMMAND]
    assert "output-1" in output and "output-2" in output
    assert "GUI 产物断言" in output


def test_ci_local_run_nuitka_smoke_short_circuits_on_failure(monkeypatch):
    ran: list[list[str]] = []

    def failing_build(command):
        ran.append(list(command))
        return False, "build boom"

    monkeypatch.setattr(ci_local, "run_command", failing_build)
    ok, output = ci_local.run_nuitka_smoke()
    assert ok is False
    assert ran == [ci_local.NUITKA_COMMAND]
    assert "build boom" in output

    calls: list[list[str]] = []

    def failing_assert(command):
        calls.append(list(command))
        if len(calls) == 1:
            return True, "build ok"
        return False, "gui assert boom"

    monkeypatch.setattr(ci_local, "run_command", failing_assert)
    ok, output = ci_local.run_nuitka_smoke()
    assert ok is False and len(calls) == 2
    assert "gui assert boom" in output
    assert "GUI 产物断言" in output


def test_ci_local_default_four_stages_do_not_run_gui_assert(monkeypatch, capsys):
    called: list[object] = []
    monkeypatch.setattr(ci_local, "run_command", lambda cmd: (called.append(cmd[2]) or True, "ok"))
    monkeypatch.setattr(ci_local, "run_build_smoke", lambda: (called.append("wheel") or True, "ok"))
    monkeypatch.setattr(
        ci_local, "run_nuitka_smoke", lambda: pytest.fail("stage 5 must stay opt-in")
    )
    assert ci_local.main([]) == 0
    out = capsys.readouterr().out
    assert called == ["ruff", "black", "pytest", "wheel"]
    assert "⑤ nuitka" not in out
    assert "GUI 产物断言" not in out


# --- release.yml contracts ----------------------------------------------------


def _workflow_text() -> str:
    return (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")


def _job_block(text: str, job: str) -> str:
    marker = f"\n  {job}:\n"
    start = text.index(marker)
    rest = text[start + 1 :]
    match = re.search(r"\n  [a-z][a-z0-9_-]*:\n", rest)
    return rest if match is None else rest[: match.start() + 1]


def test_release_nuitka_job_keeps_cli_flow_and_adds_gui_smoke_assertions():
    block = _job_block(_workflow_text(), "nuitka")
    assert "os: [ubuntu-latest, windows-latest, macos-latest]" in block
    assert "libcairo2-dev" in block and "pkg-config" in block
    assert "libegl1 libgl1 libxkbcommon0 libfontconfig1 libdbus-1-3" in block
    assert block.count("python build_notika.py --clean --smoke --model-dir") == 1
    assert block.count("actions/cache@v4") == 1
    assert "ocr-models-ppocrv4-mobile-${{ runner.os }}-${{ steps.ocr-key.outputs.digest }}" in block
    assert "find_embedded_models" in block
    assert "missing_gui_icon_resources" in block
    assert "QT_CONF_FILENAME" in block
    assert "validate_runtime_dependencies" in block
    assert "b.run_gui_smoke(b.REPO_ROOT / 'dist' / 'imgconv-gui')" in block
    assert "QT_QPA_PLATFORM: offscreen" in block
    assert "check_gui_size_limits" in block
    assert "imgconv-gui-${version}-${os}-${arch}" in block
    assert "base_dir='imgconv-gui'" in block
    assert "dist/imgconv-gui-*.zip" in block
    assert "if-no-files-found: error" in block


def test_release_publish_attaches_cli_and_gui_zips_with_single_create():
    text = _workflow_text()
    publish_block = _job_block(text, "publish")
    assert "needs: [release, nuitka]" in publish_block
    assert publish_block.count("gh release create") == 1
    assert text.count("gh release create") == 1
    assert "gh release create" not in _job_block(text, "release")
    assert "gh release create" not in _job_block(text, "nuitka")
    for glob in (
        "dist/*.whl",
        "dist/*.tar.gz",
        "dist/imgconv-*.zip",
        "dist/imgconv-gui-*.zip",
    ):
        assert glob in publish_block, glob
    # dist/imgconv-*.zip also matches imgconv-gui-*.zip; the asset list must be
    # deduplicated (v1.4.0 publish hit HTTP 422 "ReleaseAsset.name already exists").
    assert "assets=$(printf '%s\\n'" in publish_block
    assert "sort -u" in publish_block
    assert "$flags $assets" in publish_block


def test_ci_workflow_provides_qt_offscreen_runtime_libs_for_linux():
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for lib in ("libegl1", "libgl1", "libxkbcommon0", "libfontconfig1", "libdbus-1-3"):
        assert lib in text, lib
    release_text = _workflow_text()
    for lib in ("libegl1", "libgl1", "libxkbcommon0", "libfontconfig1", "libdbus-1-3"):
        assert lib in _job_block(release_text, "nuitka"), lib


def test_release_job_provides_qt_offscreen_runtime_libs_for_linux_gates():
    """v1.4.0 tag exposed: release job's ci_local stage ③ imports pytest-qt."""
    block = _job_block(_workflow_text(), "release")
    assert "python ci_local.py" in block
    assert "libcairo2-dev" in block and "pkg-config" in block
    for lib in ("libegl1", "libgl1", "libxkbcommon0", "libfontconfig1", "libdbus-1-3"):
        assert lib in block, lib
