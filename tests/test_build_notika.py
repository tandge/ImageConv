"""T-030 tests: build_notika.py contract (FR-18, AC-33/34, ADR-24).

Real Nuitka compilation and clean-directory smoke run only via
``ci_local.py --with-nuitka`` (or ``python build_notika.py --smoke``); the
default pytest suite uses mocks/temp dirs so the 9-matrix CI never compiles.
"""

from __future__ import annotations

import importlib.util
import re
import stat
import struct
import subprocess
import sys
import types
from pathlib import Path

import pytest

from imgconv import COPYRIGHT_NOTICE

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import build_notika  # noqa: E402


def _ok(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr=stderr)


def _make_model_dir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name in build_notika.REQUIRED_MODEL_FILES:
        (root / name).write_bytes(b"model-bytes")
    return root


# --- CLI argument parsing & pyproject dev dependency --------------------------


def test_cli_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika, "check_nuitka", lambda: None)
    monkeypatch.setattr(build_notika, "detect_c_compiler", lambda: "msvc")
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        (tmp_path / "out" / "main.dist").mkdir(parents=True, exist_ok=True)
        (tmp_path / "out" / "main.dist" / "imgconv.exe").write_bytes(b"MZ")
        return _ok()

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert (
        build_notika.main(["--target", "cli", "--output-dir", str(tmp_path / "out"), "--jobs", "3"])
        == 0
    )
    assert (tmp_path / "out" / "imgconv" / "imgconv.exe").is_file()
    cmd = captured["cmd"]
    assert cmd[:3] == [sys.executable, "-m", "nuitka"]
    assert "--standalone" in cmd and "--onefile" not in cmd
    assert "--jobs=3" in cmd
    assert captured["kwargs"]["env"]["PYTHONPATH"].split(";")[0].endswith("src")

    args = build_notika.build_parser().parse_args([])
    assert args.output_dir == build_notika.REPO_ROOT / "dist"
    assert not args.clean and not args.smoke and args.jobs is None


def test_pyproject_declares_nuitka_only_in_dev():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    project_block = text.split("[project.optional-dependencies]", 1)[0]
    dev_block = text.split("[project.optional-dependencies]", 1)[1]
    assert '"nuitka>=2.6,<3.0"' in dev_block
    for banned in ("paddlepaddle", "paddleocr"):
        assert banned not in project_block.lower() and banned not in dev_block.lower()
    assert re.search(r'^\s*"nuitka', dev_block, re.MULTILINE)


# --- preflight checks ---------------------------------------------------------


@pytest.mark.parametrize("bad_version", [(3, 9, 9), (3, 13, 0), (4, 0, 0)])
def test_preflight_rejects_unsupported_python(bad_version, capsys, monkeypatch):
    monkeypatch.setattr(build_notika, "check_nuitka", lambda: pytest.fail("nuitka checked"))
    monkeypatch.setattr(build_notika.sys, "version_info", bad_version)
    assert build_notika.main([]) != 0
    err = capsys.readouterr().err
    assert ">=3.10,<3.13" in err and "Traceback" not in err


@pytest.mark.parametrize("good_version", [(3, 10, 0), (3, 11, 18), (3, 12, 5)])
def test_preflight_accepts_python_310_to_312(good_version):
    build_notika.check_python_version(good_version)


def test_preflight_missing_nuitka_gives_install_hint(capsys, monkeypatch):
    monkeypatch.setattr(build_notika, "detect_c_compiler", lambda: pytest.fail("compiler checked"))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 1, "", "No module named nuitka"),
    )
    assert build_notika.main([]) != 0
    err = capsys.readouterr().err
    assert 'pip install -e ".[dev]"' in err and "Traceback" not in err


def test_preflight_windows_msvc_via_vswhere(monkeypatch):
    monkeypatch.setattr(build_notika.shutil, "which", lambda name: None)
    monkeypatch.delenv("VCToolsInstallDir", raising=False)
    monkeypatch.setattr(build_notika, "_find_msvc_via_vswhere", lambda: True)
    assert build_notika.detect_c_compiler("win32") == "msvc"
    monkeypatch.setattr(build_notika, "_find_msvc_via_vswhere", lambda: False)
    with pytest.raises(build_notika.BuildError, match="Visual Studio 2022 Build Tools"):
        build_notika.detect_c_compiler("win32")


def test_preflight_linux_and_macos_compilers(monkeypatch, capsys):
    monkeypatch.setattr(build_notika.shutil, "which", lambda name: None)
    with pytest.raises(build_notika.BuildError, match="build-essential"):
        build_notika.detect_c_compiler("linux")
    with pytest.raises(build_notika.BuildError, match="xcode-select --install"):
        build_notika.detect_c_compiler("darwin")

    monkeypatch.setattr(
        build_notika.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "clang" else None
    )
    assert build_notika.detect_c_compiler("darwin") == "clang"
    assert build_notika.detect_c_compiler("linux") == "clang"
    monkeypatch.setattr(
        build_notika.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "gcc" else None
    )
    assert build_notika.detect_c_compiler("linux") == "gcc"


def test_preflight_main_catches_missing_compiler(capsys, monkeypatch):
    monkeypatch.setattr(build_notika, "check_nuitka", lambda: None)
    monkeypatch.setattr(
        build_notika,
        "detect_c_compiler",
        lambda: (_ for _ in ()).throw(build_notika.BuildError("未检测到可用的 C 编译器")),
    )
    assert build_notika.main([]) != 0
    assert "未检测到可用的 C 编译器" in capsys.readouterr().err


# --- Nuitka command assembly & clean safety -----------------------------------


def test_nuitka_command_includes_lazy_packages_and_excludes_paddle(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika, "detect_msvc_version", lambda: None)
    cmd = build_notika.build_nuitka_command(tmp_path, 8, "msvc", Path("entry.py"))
    for flag in (
        "--standalone",
        "--include-package=imgconv",
        "--include-package=onnxruntime",
        "--include-package-data=onnxruntime",
        "--include-package=cv2",
        "--nofollow-import-to=paddle",
        "--nofollow-import-to=paddleocr",
        "--noinclude-data-files=*.onnx",
        "--assume-yes-for-downloads",
        "--output-filename=imgconv",
        "--jobs=8",
    ):
        assert flag in cmd, flag
    assert "--onefile" not in cmd
    assert "--mingw64" not in cmd
    assert "--msvc=" not in " ".join(cmd)
    if sys.platform == "win32":
        assert "--force-dll-dependency-cache-update" in cmd
    else:
        assert "--force-dll-dependency-cache-update" not in cmd


def test_nuitka_env_injects_src_and_windows_dll_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika.sys, "platform", "linux")
    monkeypatch.setenv("PYTHONPATH", "existing")
    monkeypatch.delenv("PATH", raising=False)
    env = build_notika._nuitka_env()
    assert env["PYTHONPATH"].startswith(str(build_notika.SRC_DIR) + build_notika.os.pathsep)
    assert "PATH" not in env

    (tmp_path / "Library" / "bin").mkdir(parents=True)
    (tmp_path / "DLLs").mkdir()
    monkeypatch.setattr(build_notika.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(build_notika.sys, "platform", "win32")
    monkeypatch.setenv("PATH", r"C:\Windows\System32")
    env = build_notika._nuitka_env()
    assert str(tmp_path / "Library" / "bin") in env["PATH"]
    assert env["PATH"].endswith(build_notika.os.pathsep + r"C:\Windows\System32")


def test_nuitka_command_prefers_msvc_143_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika.sys, "platform", "win32")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            [], 0, "", "FATAL: Installed MSVC versions are '14.5','14.3'.\n"
        ),
    )
    assert build_notika.detect_msvc_version() == "14.3"
    cmd = build_notika.build_nuitka_command(tmp_path, 4, "msvc")
    assert "--msvc=14.3" in cmd

    # Explicit override wins over auto-detection
    assert "--msvc=14.5" in build_notika.build_nuitka_command(
        tmp_path, 4, "msvc", msvc_version="14.5"
    )


def test_detect_msvc_version_fallbacks(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            [], 0, "", "Installed MSVC versions are '14.5'."
        ),
    )
    assert build_notika.detect_msvc_version() == "14.5"
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "No MSVC")
    )
    assert build_notika.detect_msvc_version() is None
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("nuitka missing"))
    )
    assert build_notika.detect_msvc_version() is None


def test_nuitka_command_mingw_flag_only_for_windows_gcc(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika.sys, "platform", "win32")
    assert "--mingw64" in build_notika.build_nuitka_command(tmp_path, 4, "gcc")
    monkeypatch.setattr(build_notika.sys, "platform", "linux")
    assert "--mingw64" not in build_notika.build_nuitka_command(tmp_path, 4, "gcc")


def test_nuitka_command_adds_macos_user_plugin_only_on_darwin(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika.sys, "platform", "darwin")
    cmd = build_notika.build_nuitka_command(tmp_path, 4, "clang")
    assert f"--user-plugin={build_notika.MACOS_USER_PLUGIN}" in cmd
    assert build_notika.MACOS_USER_PLUGIN.is_file()

    monkeypatch.setattr(build_notika.sys, "platform", "linux")
    cmd = build_notika.build_nuitka_command(tmp_path, 4, "gcc")
    assert not any(flag.startswith("--user-plugin=") for flag in cmd)


def test_nuitka_command_adds_windows_user_plugin_only_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika.sys, "platform", "win32")
    cmd = build_notika.build_nuitka_command(tmp_path, 4, "msvc")
    assert f"--user-plugin={build_notika.WINDOWS_USER_PLUGIN}" in cmd
    assert f"--user-plugin={build_notika.MACOS_USER_PLUGIN}" not in cmd
    assert build_notika.WINDOWS_USER_PLUGIN.is_file()

    monkeypatch.setattr(build_notika.sys, "platform", "linux")
    cmd = build_notika.build_nuitka_command(tmp_path, 4, "gcc")
    assert f"--user-plugin={build_notika.WINDOWS_USER_PLUGIN}" not in cmd


def test_macos_user_plugin_allows_cairo_outside_dependencies(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "nuitka_macos_plugin", build_notika.MACOS_USER_PLUGIN
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.ImgconvMacOSDylibPlugin.plugin_name == "imgconv-macos-dylibs"

    from nuitka.plugins import Plugins as plugins_module

    class FakeDllFilesPlugin:
        plugin_name = "dll-files"

        def decideAllowOutsideDependencies(self, module_name):
            return None

    fake = FakeDllFilesPlugin()
    monkeypatch.setattr(plugins_module, "getActivePlugins", lambda: [fake])
    module.patch_dll_files_plugin()
    module.patch_dll_files_plugin()  # idempotent

    class FakeName:
        def __init__(self, value):
            self.value = value

        def asString(self):
            return self.value

    for name in ("cairo", "cairo._cairo", "rlpycairo", "rlpycairo.foo"):
        assert FakeDllFilesPlugin.decideAllowOutsideDependencies(fake, FakeName(name)) is True
    assert FakeDllFilesPlugin.decideAllowOutsideDependencies(fake, FakeName("numpy")) is None


def test_macos_user_plugin_patches_registered_dll_files_class(monkeypatch):
    # Nuitka loads standard plugins under bare module names (``DllFilesPlugin``),
    # so importing ``nuitka.plugins.standard.DllFilesPlugin`` would patch a
    # different class object; the plugin must patch the registered class.
    spec = importlib.util.spec_from_file_location(
        "nuitka_macos_plugin", build_notika.MACOS_USER_PLUGIN
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    from nuitka.plugins import Plugins as plugins_module

    plugins_module.loadPlugins()
    registered_class = plugins_module.plugin_name2plugin_classes["dll-files"][0]
    original = registered_class.decideAllowOutsideDependencies
    monkeypatch.setattr(registered_class, "decideAllowOutsideDependencies", original)
    monkeypatch.setattr(plugins_module, "getActivePlugins", lambda: [])

    module.patch_dll_files_plugin()
    assert registered_class.decideAllowOutsideDependencies is not original

    class FakeName:
        def __init__(self, value):
            self.value = value

        def asString(self):
            return self.value

    assert (
        registered_class.decideAllowOutsideDependencies(object(), FakeName("cairo._cairo")) is True
    )


def _load_windows_user_plugin():
    spec = importlib.util.spec_from_file_location(
        "nuitka_windows_plugin", build_notika.WINDOWS_USER_PLUGIN
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakePostProcessingLogger:
    def __init__(self):
        self.warnings = []
        self.exits = []

    def warning(self, message):
        self.warnings.append(message)

    def sysexit(self, message):
        self.exits.append(message)
        raise SystemExit(message)


def test_windows_user_plugin_patches_bound_add_resource_references(monkeypatch):
    module = _load_windows_user_plugin()
    assert module.ImgconvWindowsResourcePlugin.plugin_name == "imgconv-windows-resource-retry"

    from nuitka.utils import WindowsResources

    original = WindowsResources.addResourceToFile
    bound_modules = [
        mod
        for mod in list(sys.modules.values())
        if mod is not None and getattr(mod, "addResourceToFile", None) is original
    ]
    for mod in bound_modules:
        monkeypatch.setattr(mod, "addResourceToFile", original)
    fake_module = types.ModuleType("fake_postprocessing")
    fake_module.addResourceToFile = original
    monkeypatch.setitem(sys.modules, "fake_postprocessing", fake_module)
    monkeypatch.setattr(WindowsResources, "addResourceToFile", original)

    module.patch_add_resource_to_file()
    module.patch_add_resource_to_file()  # idempotent
    assert WindowsResources.addResourceToFile is module.add_resource_to_file
    assert fake_module.addResourceToFile is module.add_resource_to_file
    for mod in bound_modules:
        assert mod.addResourceToFile is module.add_resource_to_file


def test_windows_plugin_retries_resource_update_until_success(monkeypatch):
    module = _load_windows_user_plugin()
    from nuitka.utils import WindowsResources

    calls = {"open": 0, "update": 0, "close": 0, "discard": 0}

    def fake_open(filename):
        calls["open"] += 1
        if calls["open"] < 3:
            raise OSError(22, "device not ready")
        return "handle"

    def fake_update(handle, kind, name, lang_id, data):
        calls["update"] += 1
        assert (handle, kind, name, lang_id, data) == ("handle", 24, 1, 0, b"manifest")

    def fake_close(handle):
        calls["close"] += 1

    def fake_discard(handle):
        calls["discard"] += 1

    monkeypatch.setattr(WindowsResources, "_openFileWindowsResources", fake_open)
    monkeypatch.setattr(WindowsResources, "_updateWindowsResource", fake_update)
    monkeypatch.setattr(WindowsResources, "_closeFileWindowsResources", fake_close)
    monkeypatch.setattr(module, "_discard_update_resource", fake_discard)

    logger = _FakePostProcessingLogger()
    module.add_resource_to_file(
        "imgconv-gui.exe", b"manifest", 24, 0, 1, logger, attempts=4, delay=0
    )
    assert calls == {"open": 3, "update": 1, "close": 1, "discard": 0}
    assert logger.exits == []
    assert any("attempt 2/4" in warning and "errno 22" in warning for warning in logger.warnings)
    assert any("Succeeded" in warning and "attempt 3" in warning for warning in logger.warnings)


def test_windows_plugin_retries_update_errors_and_sysexits(monkeypatch):
    module = _load_windows_user_plugin()
    from nuitka.utils import WindowsResources

    calls = {"open": 0, "update": 0, "discard": 0}

    def fake_open(filename):
        calls["open"] += 1
        return "handle"

    def fail_update(handle, kind, name, lang_id, data):
        calls["update"] += 1
        raise OSError(5, "access denied")

    def fake_discard(handle):
        calls["discard"] += 1

    monkeypatch.setattr(WindowsResources, "_openFileWindowsResources", fake_open)
    monkeypatch.setattr(WindowsResources, "_updateWindowsResource", fail_update)
    monkeypatch.setattr(
        WindowsResources,
        "_closeFileWindowsResources",
        lambda handle: pytest.fail("failed update must not be committed"),
    )
    monkeypatch.setattr(module, "_discard_update_resource", fake_discard)

    logger = _FakePostProcessingLogger()
    with pytest.raises(SystemExit):
        module.add_resource_to_file("x.exe", b"data", 3, 0, 1, logger, attempts=2, delay=0)
    assert calls == {"open": 2, "update": 2, "discard": 2}
    assert logger.exits == ["Failed to add resources to file 'x.exe', the result is unusable."]
    assert any("attempt 2/2" in warning for warning in logger.warnings)


def test_windows_user_plugin_retry_budget_is_configurable(monkeypatch):
    module = _load_windows_user_plugin()
    monkeypatch.delenv(module.RETRIES_ENV, raising=False)
    monkeypatch.delenv(module.DELAY_ENV, raising=False)
    assert module._configured_attempts(None) == 60
    assert module._configured_delay(None) == 1.0
    monkeypatch.setenv(module.RETRIES_ENV, "7")
    monkeypatch.setenv(module.DELAY_ENV, "0.25")
    assert module._configured_attempts(None) == 7
    assert module._configured_delay(None) == 0.25


def _fake_macho_dylib(dylib_id: str) -> bytes:
    raw = dylib_id.encode("utf-8") + b"\0"
    cmdsize = (24 + len(raw) + 7) & ~7
    command = struct.pack("<IIIIII", build_notika._LC_ID_DYLIB, cmdsize, 24, 0, 0x10000, 0x10000)
    payload = command + raw + b"\0" * (cmdsize - len(command) - len(raw))
    header = struct.pack(
        "<IiiIIIII", build_notika._MACHO_MAGIC_64_LE, 0x0100000C, 0, 6, 1, len(payload), 0, 0
    )
    return header + payload


def test_macos_onnxruntime_dylib_alias_created(tmp_path):
    capi = tmp_path / "onnxruntime" / "capi"
    capi.mkdir(parents=True)
    dylib = capi / "libonnxruntime.1.32.0.dylib"
    dylib.write_bytes(_fake_macho_dylib("@rpath/libonnxruntime.1.dylib"))

    created = build_notika.ensure_macos_onnxruntime_dylib_aliases(capi)
    alias = capi / "libonnxruntime.1.dylib"
    assert created == [alias]
    assert alias.exists() and alias.read_bytes() == dylib.read_bytes()
    # Idempotent: a second pass sees the alias and leaves it alone.
    assert build_notika.ensure_macos_onnxruntime_dylib_aliases(capi) == []

    # Non-Mach-O files and self-matching IDs create no aliases.
    other = tmp_path / "other"
    other.mkdir()
    (other / "libbroken.dylib").write_bytes(b"not macho")
    (other / "libsame.dylib").write_bytes(_fake_macho_dylib("@rpath/libsame.dylib"))
    (other / "libloader.dylib").write_bytes(_fake_macho_dylib("@loader_path/libloader.dylib"))
    assert build_notika.ensure_macos_onnxruntime_dylib_aliases(other) == []
    assert build_notika.ensure_macos_onnxruntime_dylib_aliases(tmp_path / "missing") == []


def test_main_prepares_macos_dylib_alias_before_nuitka(tmp_path, monkeypatch):
    capi = tmp_path / "onnxruntime" / "capi"
    capi.mkdir(parents=True)
    (capi / "libonnxruntime.1.32.0.dylib").write_bytes(
        _fake_macho_dylib("@rpath/libonnxruntime.1.dylib")
    )
    monkeypatch.setattr(build_notika, "check_nuitka", lambda: None)
    monkeypatch.setattr(build_notika, "detect_c_compiler", lambda: "clang")
    monkeypatch.setattr(build_notika.sys, "platform", "darwin")
    monkeypatch.setattr(build_notika, "_onnxruntime_capi_dir", lambda: capi)
    alias_state: dict[str, bool] = {}

    def fake_run(cmd, **kwargs):
        alias_state["exists"] = (capi / "libonnxruntime.1.dylib").exists()
        (tmp_path / "out" / "main.dist").mkdir(parents=True, exist_ok=True)
        (tmp_path / "out" / "main.dist" / "imgconv").write_bytes(b"bin")
        return _ok()

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert (
        build_notika.main(["--target", "cli", "--output-dir", str(tmp_path / "out"), "--jobs", "2"])
        == 0
    )
    assert alias_state == {"exists": True}


def test_clean_artifacts_only_removes_product_dirs(tmp_path):
    out = tmp_path / "out"
    for name in ("imgconv", "main.dist"):
        (out / name).mkdir(parents=True)
        (out / name / "old.bin").write_bytes(b"old")
    (out / "keep.txt").write_text("keep me", encoding="utf-8")
    build_notika.clean_artifacts(out)
    assert not (out / "imgconv").exists() and not (out / "main.dist").exists()
    assert (out / "keep.txt").read_text(encoding="utf-8") == "keep me"
    with pytest.raises(build_notika.BuildError, match="根目录"):
        build_notika.clean_artifacts(Path(Path.cwd().anchor))


def test_retry_os_retries_transient_permission_error(monkeypatch):
    monkeypatch.setattr(build_notika.time, "sleep", lambda _s: None)
    calls: list[str] = []

    def flaky(_src, _dst):
        calls.append("try")
        if len(calls) < 3:
            raise PermissionError(32, "file in use")
        return "moved"

    assert build_notika._retry_os(flaky, "a", "b") == "moved"
    assert len(calls) == 3

    def always_fails(*_args):
        raise OSError(32, "still locked")

    with pytest.raises(OSError, match="still locked"):
        build_notika._retry_os(always_fails, "a", "b", attempts=2, delay=0)


def test_clean_artifacts_removes_readonly_artifact_files(tmp_path):
    out = tmp_path / "out"
    pyd = out / "imgconv-gui" / "cv2" / "cv2.pyd"
    pyd.parent.mkdir(parents=True)
    pyd.write_bytes(b"old")
    pyd.chmod(stat.S_IREAD)
    build_notika.clean_artifacts(out)
    assert not (out / "imgconv-gui").exists()


def test_rmtree_error_handler_clears_readonly_and_retries(tmp_path, monkeypatch):
    target = tmp_path / "cv2.pyd"
    target.write_bytes(b"old")
    target.chmod(stat.S_IREAD)
    chmods: list[tuple[Path, int]] = []
    original_chmod = build_notika.os.chmod

    def spy_chmod(path, mode):
        chmods.append((Path(path), mode))
        original_chmod(path, mode)

    monkeypatch.setattr(build_notika.os, "chmod", spy_chmod)

    def flaky_unlink(path):
        if not (Path(path).stat().st_mode & stat.S_IWRITE):
            raise PermissionError(5, "access denied")
        Path(path).unlink()

    build_notika._handle_rmtree_error(
        flaky_unlink,
        str(target),
        (PermissionError, PermissionError(5, "access denied"), None),
    )

    assert not target.exists()
    assert chmods == [(target, stat.S_IWRITE | stat.S_IREAD)]


# --- model leak detection & smoke flow ----------------------------------------


def test_embedded_model_fails_build(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(build_notika, "check_nuitka", lambda: None)
    monkeypatch.setattr(build_notika, "detect_c_compiler", lambda: "msvc")

    def fake_run(cmd, **kwargs):
        dist = tmp_path / "main.dist"
        (dist / "onnxruntime" / "models").mkdir(parents=True, exist_ok=True)
        (dist / "onnxruntime" / "models" / "det.onnx").write_bytes(b"weights")
        return _ok()

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert build_notika.main(["--output-dir", str(tmp_path)]) != 0
    err = capsys.readouterr().err
    assert "禁止内嵌" in err and "det.onnx" in err


def test_run_smoke_requires_local_models(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.setattr(build_notika, "find_local_model_dir", lambda explicit=None: None)
    with pytest.raises(build_notika.BuildError, match="未找到本地 OCR 模型目录"):
        build_notika.run_smoke(app)


def test_run_smoke_requires_copyright_notice_on_convert_stderr(tmp_path, monkeypatch):
    exe_name = "imgconv.exe" if sys.platform == "win32" else "imgconv"
    app = tmp_path / "app"
    app.mkdir()
    (app / exe_name).write_bytes(b"MZ")
    models = _make_model_dir(tmp_path / "models")

    def make_exe(omit_jpg: bool, omit_pdf: bool):
        def fake_run_exe(exe, args, env, cwd):
            if args == ["--version"]:
                return _ok(stdout=f"1.4.0\n{COPYRIGHT_NOTICE}\n")
            if args == ["--help"]:
                return _ok(stdout=f"usage: imgconv [--ocr]\n{COPYRIGHT_NOTICE}\n")
            out = Path(args[args.index("-o") + 1])
            if "-f" in args and args[args.index("-f") + 1] == "jpg":
                (out / "sample.jpg").parent.mkdir(parents=True, exist_ok=True)
                (out / "sample.jpg").write_bytes(b"\xff\xd8\xff")
                stderr = "" if omit_jpg else f"{COPYRIGHT_NOTICE}\n"
                return _ok(stdout="已转换", stderr=stderr)
            (out / "doc.pdf").parent.mkdir(parents=True, exist_ok=True)
            (out / "doc.pdf").write_bytes(b"%PDF-1.4\nBT 3 Tr ET\n%%EOF")
            stderr = "" if omit_pdf else f"{COPYRIGHT_NOTICE}\n"
            return _ok(stdout="已转换", stderr=stderr)

        return fake_run_exe

    monkeypatch.setattr(build_notika, "_run_exe", make_exe(omit_jpg=True, omit_pdf=False))
    with pytest.raises(build_notika.BuildError, match="PNG→JPG 失败"):
        build_notika.run_smoke(app, models)
    monkeypatch.setattr(build_notika, "_run_exe", make_exe(omit_jpg=False, omit_pdf=True))
    with pytest.raises(build_notika.BuildError, match="--ocr PDF 失败"):
        build_notika.run_smoke(app, models)


def test_find_local_model_dir_checks_cache_model_id_layout(tmp_path, monkeypatch):
    monkeypatch.delenv("IMGCONV_OCR_MODEL_DIR", raising=False)
    monkeypatch.setattr(build_notika, "REPO_ROOT", tmp_path / "repo")
    cache_root = tmp_path / "cache"
    monkeypatch.setattr(build_notika, "_default_ocr_cache_dir", lambda: cache_root)
    assert build_notika.find_local_model_dir() is None

    cached = _make_model_dir(cache_root / "ppocrv4_mobile_ch")
    assert build_notika.find_local_model_dir() == cached.resolve()

    # Explicit directory wins over the cache lookup.
    explicit = _make_model_dir(tmp_path / "explicit")
    assert build_notika.find_local_model_dir(explicit) == explicit.resolve()


# --- release.yml contract (T-031, FR-18 / AC-33 / AC-34) ----------------------


def _workflow_text() -> str:
    return (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")


def _job_block(text: str, job: str) -> str:
    marker = f"\n  {job}:\n"
    start = text.index(marker)
    rest = text[start + 1 :]
    match = re.search(r"\n  [a-z][a-z0-9_-]*:\n", rest)
    return rest if match is None else rest[: match.start() + 1]


def test_release_workflow_builds_nuitka_onedir_matrix():
    block = _job_block(_workflow_text(), "nuitka")
    assert "runs-on: ${{ matrix.os }}" in block
    assert "os: [ubuntu-latest, windows-latest, macos-latest]" in block
    assert 'python-version: "3.11"' in block
    assert "libcairo2-dev" in block and "pkg-config" in block
    assert 'pip install -e ".[dev]"' in block
    assert "actions/cache@v4" in block
    assert "_REGISTRY" in block and "sha256" in block
    assert "default_ocr_cache_dir" in block
    assert "ocr-models-ppocrv4-mobile-${{ runner.os }}-${{ steps.ocr-key.outputs.digest }}" in block
    assert "python build_notika.py --clean --smoke --model-dir" in block
    assert "find_embedded_models" in block
    assert "imgconv-${version}-${os}-${arch}" in block
    assert "shutil.make_archive" in block
    assert "dist/imgconv-*.zip" in block
    assert "if-no-files-found: error" in block


def test_release_workflow_publishes_wheel_sdist_and_onedir_once():
    text = _workflow_text()
    release_block = _job_block(text, "release")
    nuitka_block = _job_block(text, "nuitka")
    publish_block = _job_block(text, "publish")
    assert "python ci_local.py" in release_block
    assert "python -m build" in release_block
    assert "name: python-dist" in release_block
    assert "dist/*.whl" in release_block and "dist/*.tar.gz" in release_block
    assert "gh release create" not in release_block and "gh release create" not in nuitka_block
    assert "needs: [release, nuitka]" in publish_block
    assert "actions/download-artifact@v4" in publish_block
    assert "merge-multiple: true" in publish_block
    assert publish_block.count("gh release create") == 1
    for glob in ("dist/*.whl", "dist/*.tar.gz", "dist/imgconv-*.zip"):
        assert glob in publish_block
    assert text.count("gh release create") == 1


def test_clean_runtime_env_strips_python_and_venv(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "D:/repo/src")
    monkeypatch.setenv("PYTHONHOME", "C:/python")
    monkeypatch.setenv("VIRTUAL_ENV", "C:/venv")
    monkeypatch.setenv("CONDA_PREFIX", "C:/conda")
    monkeypatch.setenv("IMGCONV_OCR_MODEL_DIR", "D:/models")
    env = build_notika._clean_runtime_env()
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "CONDA_PREFIX", "IMGCONV_OCR_MODEL_DIR"):
        assert key not in env
    assert "python" not in env["PATH"].lower() and "conda" not in env["PATH"].lower()


def test_run_smoke_happy_path_and_failure_detection(tmp_path, monkeypatch):
    exe_name = "imgconv.exe" if sys.platform == "win32" else "imgconv"
    app = tmp_path / "app"
    app.mkdir()
    (app / exe_name).write_bytes(b"MZ")
    models = _make_model_dir(tmp_path / "models")
    calls: list[list[str]] = []

    def fake_run_exe(exe, args, env, cwd):
        calls.append(args)
        if args == ["--version"]:
            return _ok(stdout=f"1.4.0\n{COPYRIGHT_NOTICE}\n")
        if args == ["--help"]:
            return _ok(stdout=f"usage: imgconv [--ocr]\n{COPYRIGHT_NOTICE}\n")
        out = Path(args[args.index("-o") + 1])
        if "-f" in args and args[args.index("-f") + 1] == "jpg":
            (out / "sample.jpg").parent.mkdir(parents=True, exist_ok=True)
            (out / "sample.jpg").write_bytes(b"\xff\xd8\xff")
            return _ok(stdout="已转换", stderr=f"{COPYRIGHT_NOTICE}\n")
        (out / "doc.pdf").parent.mkdir(parents=True, exist_ok=True)
        (out / "doc.pdf").write_bytes(b"%PDF-1.4\nBT 3 Tr ET\n%%EOF")
        return _ok(stdout="已转换", stderr=f"{COPYRIGHT_NOTICE}\n")

    monkeypatch.setattr(build_notika, "_run_exe", fake_run_exe)
    build_notika.run_smoke(app, models)
    assert len(calls) == 4
    assert "--ocr" in calls[-1] and str(models) in calls[-1]

    # --version missing copyright notice -> smoke fails
    def bad_version_exe(exe, args, env, cwd):
        return _ok(stdout="1.4.0\n") if args == ["--version"] else _ok()

    monkeypatch.setattr(build_notika, "_run_exe", bad_version_exe)
    with pytest.raises(build_notika.BuildError, match="--version 失败"):
        build_notika.run_smoke(app, models)


def test_main_with_smoke_runs_build_then_smoke(tmp_path, monkeypatch):
    monkeypatch.setattr(build_notika, "check_nuitka", lambda: None)
    monkeypatch.setattr(build_notika, "detect_c_compiler", lambda: "msvc")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: (
            (tmp_path / "main.dist").mkdir(parents=True, exist_ok=True),
            (tmp_path / "main.dist" / "imgconv.exe").write_bytes(b"MZ"),
            _ok(),
        )[-1],
    )
    smoked: list[Path] = []
    monkeypatch.setattr(build_notika, "run_smoke", lambda app, model_dir=None: smoked.append(app))
    assert (
        build_notika.main(["--target", "cli", "--output-dir", str(tmp_path), "--clean", "--smoke"])
        == 0
    )
    assert smoked == [tmp_path / "imgconv"]
