#!/usr/bin/env python3
r"""ImageConv Nuitka onedir 构建与冒烟脚本(T-030, FR-18, ADR-24, AC-33/34).

仅使用 Python 标准库封装 Nuitka CLI(文件名沿用 PM 拼写 ``notika``):

- 默认 ``--standalone``(onedir, 禁止 ``--onefile``), 产物为 ``dist/imgconv/``
  (Windows 含 ``imgconv.exe``, Linux/macOS 为 ``imgconv``);
- 显式 ``--include-package=imgconv / onnxruntime / cv2`` 与
  ``--include-package-data=onnxruntime``: ocrops/scanops 对 onnxruntime 与 cv2
  采用延迟导入(v1.11 联动约束), 仅靠 Nuitka 静态依赖图会漏包;
- 附加 ``--nofollow-import-to=paddle / paddleocr``, 且构建后扫描产物目录,
  严禁内嵌任何 ``.onnx`` / ``.pdmodel`` / ``.pdiparams`` 模型文件(AC-34);
- 构建前预检 Python >=3.10,<3.13、Nuitka 可用性与平台 C 编译器
  (Windows: MSVC cl / Visual Studio Build Tools(vswhere) 或 MinGW64 gcc;
  Linux: gcc/clang; macOS: clang), 缺失时给出安装指引并非 0 退出;
- macOS 兼容: 构建前为 onnxruntime 版本化 dylib 补建 @rpath 自身别名,
  并通过 ``--user-plugin`` 启用 nuitka_macos_plugin.py, 允许 Nuitka 收集
  pycairo 链接的 Homebrew dylib(规避 Nuitka 2.8.x macOS 依赖扫描缺陷);
- ``--smoke`` 将产物拷贝至无 Python/venv 的干净目录, 实测 ``--version`` /
  ``--help`` / PNG→JPG / ``-f pdf --ocr --ocr-model-dir`` 双层 PDF。

用法:
    python build_notika.py [--clean] [--smoke] [--output-dir DIR] [--jobs N]
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
SRC_DIR = REPO_ROOT / "src"
ENTRY_POINT = SRC_DIR / "imgconv" / "cli" / "main.py"
MACOS_USER_PLUGIN = REPO_ROOT / "nuitka_macos_plugin.py"
APP_NAME = "imgconv"
MODEL_SUFFIXES = (".onnx", ".pdmodel", ".pdiparams")
REQUIRED_MODEL_FILES = ("det.onnx", "cls.onnx", "rec.onnx", "dict.txt")

# 仅导入 imgconv/__init__.py 中的单一版权常量(零第三方依赖)
sys.path.insert(0, str(SRC_DIR))
from imgconv import COPYRIGHT_NOTICE  # noqa: E402

__all__ = [
    "APP_NAME",
    "ENTRY_POINT",
    "REPO_ROOT",
    "BuildError",
    "build_nuitka_command",
    "check_nuitka",
    "check_python_version",
    "clean_artifacts",
    "detect_c_compiler",
    "detect_msvc_version",
    "ensure_macos_onnxruntime_dylib_aliases",
    "find_embedded_models",
    "find_local_model_dir",
    "main",
    "run_smoke",
    "MACOS_USER_PLUGIN",
]


class BuildError(RuntimeError):
    """可预期的构建/预检/冒烟失败(转为清晰指引与非 0 退出, 不抛裸 traceback)。"""


def _default_ocr_cache_dir() -> Path:
    """与 ``ocrops.default_ocr_cache_dir`` 一致的跨平台用户缓存根目录。"""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "imgconv" / "models" / "ocr"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "imgconv" / "models" / "ocr"
    xdg = os.environ.get("XDG_CACHE_HOME")
    root = Path(xdg) if xdg else Path.home() / ".cache"
    return root / "imgconv" / "models" / "ocr"


def check_python_version(version_info: tuple[int, ...] | None = None) -> None:
    """FR-18: Python 版本须为 >=3.10,<3.13。"""
    vi = tuple(version_info) if version_info is not None else sys.version_info[:2]
    major, minor = vi[0], vi[1]
    if not ((major, minor) >= (3, 10) and (major, minor) < (3, 13)):
        raise BuildError(
            f"当前 Python 版本为 {major}.{minor}, 不符合 >=3.10,<3.13 要求;"
            "请使用 Python 3.10 / 3.11 / 3.12 运行构建脚本。"
        )


def check_nuitka() -> None:
    """确认当前解释器可调用 ``python -m nuitka --version``。"""
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "nuitka", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise BuildError(f"无法调用 Nuitka: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise BuildError(
            "未检测到可用的 Nuitka。请先安装开发依赖:\n"
            '  pip install -e ".[dev]"\n'
            f"原始信息: {detail}"
        )


def _find_msvc_via_vswhere() -> bool:
    """通过 Visual Studio 安装器自带的 vswhere.exe 探测 MSVC C++ 工具集。"""
    candidates: list[Path] = []
    for env_name in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(Path(base) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe")
    for vswhere in candidates:
        if not vswhere.is_file():
            continue
        try:
            completed = subprocess.run(
                [
                    str(vswhere),
                    "-products",
                    "*",
                    "-requires",
                    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    "-format",
                    "value",
                    "-property",
                    "installationPath",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError:
            continue
        if completed.returncode == 0 and completed.stdout.strip():
            return True
    return False


def detect_c_compiler(platform: str | None = None) -> str:
    """按平台检测 C 编译器, 返回 ``msvc`` / ``gcc`` / ``clang``; 缺失给出安装指引。"""
    plat = platform or sys.platform
    if plat == "win32":
        if shutil.which("cl") or os.environ.get("VCToolsInstallDir") or _find_msvc_via_vswhere():
            return "msvc"
        if shutil.which("gcc") or shutil.which("clang"):
            return "gcc"
        raise BuildError(
            "未检测到可用的 Windows C 编译器。请安装以下任一工具链后重试:\n"
            "  1. Visual Studio 2022 Build Tools(勾选“使用 C++ 的桌面开发”工作负载)\n"
            "  2. MinGW-w64 / MSYS2 gcc(并确保 gcc 在 PATH 中)"
        )
    if plat == "darwin":
        if shutil.which("clang"):
            return "clang"
        raise BuildError("未检测到 clang。请执行 `xcode-select --install` 安装 Xcode 命令行工具。")
    if shutil.which("gcc"):
        return "gcc"
    if shutil.which("clang"):
        return "clang"
    raise BuildError(
        "未检测到可用的 C 编译器。Debian/Ubuntu 请执行 `sudo apt-get install build-essential`,"
        " 或安装 clang。"
    )


def detect_msvc_version() -> str | None:
    """探测 Nuitka 可用的 MSVC 工具集版本, 优先返回 ``14.3`` (VS 2022)。

    Python 3.10–3.12 官方/Anaconda 解释器均基于 MSVC v142/v143 构建; 若放任
    Nuitka 取 ``latest``(如 VS 2026 的 14.5)混编, 启动时可能触发 0xC0000409。
    """
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "nuitka", "--msvc=list", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None
    versions = re.findall(r"'(\d+\.\d+)'", (completed.stderr or "") + (completed.stdout or ""))
    if "14.3" in versions:
        return "14.3"
    return max(versions, key=lambda v: tuple(int(x) for x in v.split("."))) if versions else None


def build_nuitka_command(
    output_dir: Path,
    jobs: int,
    compiler: str,
    entry_point: Path = ENTRY_POINT,
    msvc_version: str | None = None,
) -> list[str]:
    """组装 Nuitka CLI(standalone onedir, 显式包含延迟导入包, 排除 paddle)。"""
    cmd = [
        sys.executable,
        "-m",
        "nuitka",
        "--standalone",
        f"--output-dir={output_dir}",
        f"--output-filename={APP_NAME}",
        f"--jobs={jobs}",
        "--assume-yes-for-downloads",
        "--include-package=imgconv",
        "--include-package=onnxruntime",
        "--include-package-data=onnxruntime",
        # onnxruntime 自带的 datasets/*.onnx 为测试样例, 不属于运行时库,
        # 显式排除以严守 AC-34 零内嵌模型红线(同时保留 capi/*.dll 与 .pyd)。
        "--noinclude-data-files=*.onnx",
        "--include-package=cv2",
        "--nofollow-import-to=paddle",
        "--nofollow-import-to=paddleocr",
        "--nofollow-import-to=unittest",
    ]
    if sys.platform == "win32" and compiler == "gcc":
        cmd.append("--mingw64")
    elif sys.platform == "win32" and compiler == "msvc":
        version = msvc_version or detect_msvc_version()
        if version:
            cmd.append(f"--msvc={version}")
    if sys.platform == "win32":
        # 避免陈旧的 depends.exe 缓存漏拷 conda Library/bin 下的 ffi.dll 等依赖,
        # 缺失会导致运行时 import ctypes/numpy 触发 0xC0000409 快速失败。
        cmd.append("--force-dll-dependency-cache-update")
    if sys.platform == "darwin":
        # pycairo 的 sdist 在 macOS runner 上链接 Homebrew libcairo;
        # 允许 Nuitka 收集 Python 目录之外的 dylib(详见插件文件说明)。
        cmd.append(f"--user-plugin={MACOS_USER_PLUGIN}")
    cmd.append(str(entry_point))
    return cmd


_MACHO_MAGIC_64_LE = 0xFEEDFACF
_LC_ID_DYLIB = 0x0D


def _read_macho_dylib_id(path: Path) -> str | None:
    """读取 Mach-O 64 位小端 dylib 的 LC_ID_DYLIB(即自身 install name)。"""
    try:
        with path.open("rb") as handle:
            header = handle.read(32)
            if len(header) < 32:
                return None
            magic, _cpu, _sub, _ftype, ncmds, sizeofcmds = struct.unpack_from("<IiiIII", header, 0)
            if magic != _MACHO_MAGIC_64_LE:
                return None
            payload = handle.read(min(sizeofcmds, 4 * 1024 * 1024))
    except OSError:
        return None
    offset = 0
    for _ in range(ncmds):
        if offset + 12 > len(payload):
            break
        cmd, cmdsize = struct.unpack_from("<II", payload, offset)
        if cmdsize < 12 or offset + cmdsize > len(payload):
            break
        if cmd == _LC_ID_DYLIB:
            str_off = struct.unpack_from("<I", payload, offset + 8)[0]
            if str_off < cmdsize:
                raw = payload[offset + str_off : offset + cmdsize].split(b"\0", 1)[0]
                return raw.decode("utf-8", "replace")
        offset += cmdsize
    return None


def _onnxruntime_capi_dir() -> Path | None:
    """定位当前解释器已安装 onnxruntime 的 capi 目录(不触发实际导入)。"""
    try:
        spec = importlib.util.find_spec("onnxruntime")
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    return Path(list(spec.submodule_search_locations)[0]) / "capi"


def ensure_macos_onnxruntime_dylib_aliases(capi_dir: Path) -> list[Path]:
    """为 onnxruntime 版本化 dylib 补齐 @rpath 自身别名(Nuitka 2.8 macOS 兼容)。

    onnxruntime >=1.32 的 macOS wheel 只带 ``libonnxruntime.1.32.0.dylib``,
    其 LC_ID_DYLIB 却是 ``@rpath/libonnxruntime.1.dylib`` 且未附同名链接;
    Nuitka 2.8.x 的依赖扫描按 @rpath 找不到别名会直接 FATAL 退出。补建
    符号链接(不可用时退回复制)后 Nuitka 可正常解析依赖并完成 onedir 打包。
    """
    created: list[Path] = []
    if not capi_dir.is_dir():
        return created
    for dylib in sorted(capi_dir.glob("lib*.dylib")):
        dylib_id = _read_macho_dylib_id(dylib)
        if not dylib_id or not dylib_id.startswith(("@rpath/", "@loader_path/")):
            continue
        alias_name = dylib_id.rsplit("/", 1)[-1]
        if not alias_name.endswith(".dylib"):
            continue
        alias = capi_dir / alias_name
        if alias == dylib or alias.exists():
            continue
        try:
            os.symlink(dylib.name, alias)
        except OSError:
            shutil.copy2(dylib, alias)
        created.append(alias)
    return created


# Nuitka standalone 的 .dist 目录默认按入口脚本名(main.dist)或 output-filename 命名
_DIST_DIR_NAMES = (f"{APP_NAME}.dist", f"{ENTRY_POINT.stem}.dist")


def _artifact_path(output_dir: Path, name: str) -> Path:
    """限定产物路径必须位于 output_dir 直接子级且名称匹配, 防误删。"""
    root = output_dir.resolve()
    if root == Path(root.anchor):
        raise BuildError(f"拒绝将文件系统根目录作为构建输出目录: {root}")
    target = (root / name).resolve()
    if target.parent != root or target.name not in (APP_NAME, *_DIST_DIR_NAMES):
        raise BuildError(f"非法的产物清理路径: {target}")
    return target


def _retry_os(func, *args, attempts: int = 5, delay: float = 1.0):
    """重试被短暂占用的文件操作(Windows 杀毒/索引服务偶发 WinError 32)。"""
    for attempt in range(1, attempts + 1):
        try:
            return func(*args)
        except OSError:
            if attempt == attempts:
                raise
            time.sleep(delay)


def clean_artifacts(output_dir: Path) -> None:
    """``--clean``: 构建前安全删除旧的 ``imgconv/`` 与 Nuitka 原始 ``*.dist/``。"""
    for name in (APP_NAME, *_DIST_DIR_NAMES):
        target = _artifact_path(output_dir, name)
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            _retry_os(shutil.rmtree, target)


def find_embedded_models(app_dir: Path) -> list[Path]:
    """扫描产物目录, 返回所有违规内嵌的模型文件(AC-34)。"""
    return sorted(
        path
        for path in app_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in MODEL_SUFFIXES
    )


def find_local_model_dir(explicit: Path | None = None) -> Path | None:
    """按显式参数 > 环境变量 > 仓库缓存 > 用户缓存顺序定位齐备的本地模型目录。"""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    env_dir = os.environ.get("IMGCONV_OCR_MODEL_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(REPO_ROOT / "build" / "ocr_models" / "ch")
    candidates.append(REPO_ROOT / "build" / "ocr_models" / "en")
    cache_root = _default_ocr_cache_dir()
    # resolve_ocr_model_dir() 按缓存根/<model_id>/ 落盘(ADR-21)
    candidates.append(cache_root / "ppocrv4_mobile_ch")
    candidates.append(cache_root / "ppocrv4_mobile_en")
    candidates.append(cache_root / "ch")
    candidates.append(cache_root / "en")
    for candidate in candidates:
        if candidate.is_dir() and all(
            (candidate / name).is_file() and (candidate / name).stat().st_size > 0
            for name in REQUIRED_MODEL_FILES
        ):
            return candidate.resolve()
    return None


def _clean_runtime_env() -> dict[str, str]:
    """构造剥离 Python/venv 的 PATH 与相关环境变量的干净运行环境。"""
    env = dict(os.environ)
    for key in list(env):
        upper = key.upper()
        if (
            upper.startswith(("PYTHON", "CONDA", "VIRTUAL_ENV", "PIP_"))
            or upper == "IMGCONV_OCR_MODEL_DIR"
        ):
            env.pop(key, None)
    if sys.platform == "win32":
        windir = env.get("WINDIR", r"C:\Windows")
        env["PATH"] = os.pathsep.join([str(Path(windir) / "System32"), windir])
    else:
        env["PATH"] = os.pathsep.join(["/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    return env


def _find_font(cjk: bool = False) -> str | None:
    """为冒烟样例图查找系统中文字体(找不到则回退默认字体)。"""
    candidates: list[str] = []
    if sys.platform == "win32":
        windir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        if cjk:
            candidates += [
                str(windir / "msyh.ttc"),
                str(windir / "simhei.ttf"),
                str(windir / "simsun.ttc"),
            ]
        candidates.append(str(windir / "arial.ttf"))
    elif sys.platform == "darwin":
        if cjk:
            candidates.append("/System/Library/Fonts/PingFang.ttc")
        candidates.append("/System/Library/Fonts/Supplemental/Arial.ttf")
    else:
        if cjk:
            candidates += [
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            ]
        candidates.append("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    return next((p for p in candidates if Path(p).is_file()), None)


def _create_text_sample(dst: Path, with_cjk: bool) -> None:
    """用 Pillow 现场绘制高对比度文字样例图(不提交二进制 fixture)。"""
    from PIL import Image, ImageDraw, ImageFont

    lines = (
        ["ImageConv OCR Smoke Test 2026", "冰宁科技 双层PDF文字层验证"]
        if with_cjk
        else ["ImageConv OCR Smoke Test 2026", "Bingning Technology PDF Layer"]
    )
    font_path = _find_font(cjk=with_cjk)
    font = ImageFont.truetype(font_path, 30) if font_path else ImageFont.load_default()
    image = Image.new("RGB", (900, 200), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    for idx, text in enumerate(lines):
        draw.text((40, 35 + idx * 80), text, fill=(0, 0, 0), font=font)
    image.save(dst, format="PNG")


def _run_exe(
    exe: Path, args: list[str], env: dict[str, str], cwd: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(exe), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def run_smoke(app_dir: Path, model_dir: Path | None = None) -> None:
    """AC-33/34: 将 onedir 拷贝到无 Python 干净目录, 实测四项核心能力。"""
    if not app_dir.is_dir():
        raise BuildError(f"冒烟失败: 产物目录不存在 {app_dir}")
    exe_name = f"{APP_NAME}.exe" if sys.platform == "win32" else APP_NAME
    models = find_local_model_dir(model_dir)
    if models is None:
        raise BuildError(
            "冒烟失败: 未找到本地 OCR 模型目录(需含非空 det.onnx/cls.onnx/rec.onnx/dict.txt)。"
            "请先运行一次源码版 `--ocr` 下载模型至用户缓存, 或通过 --model-dir / "
            "IMGCONV_OCR_MODEL_DIR 指定本地模型目录。"
        )

    with tempfile.TemporaryDirectory(prefix="imgconv_nuitka_smoke_") as tmp:
        work = Path(tmp)
        clean_app = work / "clean_app"
        shutil.copytree(app_dir, clean_app)
        exe = clean_app / exe_name
        if not exe.is_file():
            raise BuildError(f"冒烟失败: 未找到可执行文件 {exe}")
        env = _clean_runtime_env()
        io_dir = work / "io"
        io_dir.mkdir()
        out_dir = work / "out"

        # ① --version
        ver = _run_exe(exe, ["--version"], env, work)
        if ver.returncode != 0 or COPYRIGHT_NOTICE not in ver.stdout:
            raise BuildError(
                f"冒烟 --version 失败(exit={ver.returncode}):\n{ver.stdout}\n{ver.stderr}"
            )

        # ② --help
        hlp = _run_exe(exe, ["--help"], env, work)
        if hlp.returncode != 0 or COPYRIGHT_NOTICE not in hlp.stdout or "--ocr" not in hlp.stdout:
            raise BuildError(
                f"冒烟 --help 失败(exit={hlp.returncode}):\n{hlp.stdout}\n{hlp.stderr}"
            )

        # ③ PNG -> JPG
        from PIL import Image

        plain_png = io_dir / "sample.png"
        Image.new("RGB", (48, 32), (30, 120, 200)).save(plain_png)
        jpg = _run_exe(exe, ["-i", str(plain_png), "-o", str(out_dir), "-f", "jpg"], env, work)
        if (
            jpg.returncode != 0
            or not (out_dir / "sample.jpg").is_file()
            or COPYRIGHT_NOTICE not in jpg.stderr
        ):
            raise BuildError(
                f"冒烟 PNG→JPG 失败(exit={jpg.returncode}):\n{jpg.stdout}\n{jpg.stderr}"
            )

        # ④ 双层 OCR PDF
        doc_png = io_dir / "doc.png"
        _create_text_sample(doc_png, with_cjk=(models / "dict.txt").stat().st_size > 1000)
        ocr_out = work / "ocr_out"
        pdf = _run_exe(
            exe,
            [
                "-i",
                str(doc_png),
                "-o",
                str(ocr_out),
                "-f",
                "pdf",
                "--ocr",
                "--ocr-model-dir",
                str(models),
            ],
            env,
            work,
        )
        pdf_path = ocr_out / "doc.pdf"
        if pdf.returncode != 0 or not pdf_path.is_file() or COPYRIGHT_NOTICE not in pdf.stderr:
            raise BuildError(
                f"冒烟 --ocr PDF 失败(exit={pdf.returncode}):\n{pdf.stdout}\n{pdf.stderr}"
            )
        pdf_bytes = pdf_path.read_bytes()
        if not pdf_bytes.startswith(b"%PDF-") or b"3 Tr" not in pdf_bytes:
            raise BuildError("冒烟 --ocr 产物不是合法的双层 PDF(缺少 %PDF- 头或 3 Tr 不可见文字层)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ImageConv Nuitka onedir 构建与冒烟(T-030)")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "dist",
        help="产物输出根目录(默认: 仓库根目录 dist/, 最终产物为 <DIR>/imgconv/)",
    )
    parser.add_argument(
        "--clean", action="store_true", help="构建前清理旧的 imgconv/ 与 imgconv.dist/"
    )
    parser.add_argument("--smoke", action="store_true", help="构建完成后执行无 Python 干净目录冒烟")
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="并行编译任务数(默认取 IMGCONV_NUITKA_JOBS 或 CPU 核数)",
    )
    parser.add_argument(
        "--msvc",
        default=None,
        help="指定 Windows MSVC 工具集版本(如 14.3; 默认自动探测并优先 14.3)",
    )
    parser.add_argument(
        "--model-dir",
        type=Path,
        default=None,
        help="冒烟使用的本地 OCR 模型目录(默认自动探测 IMGCONV_OCR_MODEL_DIR / 缓存)",
    )
    return parser


def _reconfigure_stdio() -> None:
    """Force UTF-8 output so Chinese messages survive Windows code pages/CI pipes."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass  # replaced/closed streams keep their defaults


def _nuitka_env() -> dict[str, str]:
    """构建 Nuitka 子进程环境: 注入 ``src/`` 到 PYTHONPATH, Windows 补全 conda DLL 目录。"""
    env = dict(os.environ)
    src_str = str(SRC_DIR)
    env["PYTHONPATH"] = (
        src_str + os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else src_str
    )
    if sys.platform == "win32":
        extra = [Path(sys.prefix), Path(sys.prefix) / "Library" / "bin", Path(sys.prefix) / "DLLs"]
        prefix = os.pathsep.join(str(d) for d in extra if d.is_dir())
        if prefix:
            env["PATH"] = f"{prefix}{os.pathsep}{env['PATH']}" if env.get("PATH") else prefix
    return env


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdio()
    args = build_parser().parse_args(argv)
    try:
        check_python_version()
        check_nuitka()
        compiler = detect_c_compiler()
        msvc_version = args.msvc or (detect_msvc_version() if compiler == "msvc" else None)
        output_dir = args.output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        if args.clean:
            clean_artifacts(output_dir)
            print(f"[clean] 已清理旧产物: {output_dir / APP_NAME}")

        jobs = args.jobs or int(os.environ.get("IMGCONV_NUITKA_JOBS") or (os.cpu_count() or 4))
        if jobs < 1:
            raise BuildError(f"--jobs 必须为正整数, 收到 {jobs}")
        if sys.platform == "darwin":
            capi_dir = _onnxruntime_capi_dir()
            if capi_dir is not None:
                for alias in ensure_macos_onnxruntime_dylib_aliases(capi_dir):
                    print(f"[prepare] 已创建 onnxruntime dylib 别名: {alias}")
        command = build_nuitka_command(output_dir, jobs, compiler, msvc_version=msvc_version)
        env = _nuitka_env()
        compiler_label = f"{compiler} ({msvc_version})" if msvc_version else compiler
        print(f"[build] 编译器: {compiler_label} | jobs: {jobs} | 输出: {output_dir / APP_NAME}")
        started = time.perf_counter()
        completed = subprocess.run(command, cwd=REPO_ROOT, env=env)
        if completed.returncode != 0:
            raise BuildError(f"Nuitka 编译失败(退出码 {completed.returncode})")

        # Nuitka standalone 产出 <output_dir>/main.dist(或 imgconv.dist), 整理为 imgconv/
        dist_dir = next(
            (output_dir / name for name in _DIST_DIR_NAMES if (output_dir / name).is_dir()),
            None,
        )
        final_dir = output_dir / APP_NAME
        if dist_dir is not None and dist_dir.resolve() != final_dir.resolve():
            if final_dir.exists():
                _retry_os(shutil.rmtree, final_dir)
            _retry_os(shutil.move, str(dist_dir), str(final_dir))
        if not final_dir.is_dir():
            raise BuildError(f"Nuitka 未生成预期的产物目录: {final_dir}")

        leaked = find_embedded_models(final_dir)
        if leaked:
            raise BuildError(
                "禁止内嵌 OCR 模型文件(AC-34), 产物目录中发现:\n"
                + "\n".join(f"  - {p.relative_to(final_dir)}" for p in leaked)
            )
        elapsed = time.perf_counter() - started
        size_mb = sum(p.stat().st_size for p in final_dir.rglob("*") if p.is_file()) / (1024 * 1024)
        print(f"[done] 构建完成: {final_dir} | 耗时 {elapsed:.1f}s | 未压缩体积 {size_mb:.1f} MB")

        if args.smoke:
            smoke_started = time.perf_counter()
            run_smoke(final_dir, args.model_dir)
            print(f"[smoke] 干净目录冒烟全部通过(耗时 {time.perf_counter() - smoke_started:.1f}s)")
    except (BuildError, OSError, subprocess.SubprocessError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
