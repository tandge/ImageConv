"""T-026 / T-031 tests: NFR-01 and NFR-02 performance budgets (PRD v1.5/v1.6).

Hard assertions, matching the PRD wording:

- M5 (T-026): one 300 DPI A4 scanned page (2480x3508 px) with all six
  preprocessing stages on converts in <= 10 s; one 12MP photographed
  document (4000x3000 px) through the full chain (all six stages +
  conversion to JPEG) in <= 15 s;
- M6 (T-031): one 300 DPI A4 grayscale page with OCR enabled (engine
  already initialised) converts to a dual-layer PDF in <= 30 s, CPU
  (NFR-01 v1.6); a single-file OCR conversion keeps peak process memory
  <= 500 MB (NFR-02 v1.6), measured in an isolated child process.

The reference machine is 4 CPU cores / 8 GB (PRD NFR-01 口径); the
measured values land far inside the budgets (see the T-026/T-031 delivery
notes for the recorded numbers), so slower CI runners stay inside the
assertion too.  ``--report`` is enabled so the step statuses behind the
timing are part of the record (detect-failed graceful degradation still
counts -- the budget measures the *switches-on* pipeline, not every
stage succeeding).  Samples are synthesised at runtime (Pillow + numpy);
no binaries are committed.  The OCR budgets need the locked PP-OCRv4
mobile ONNX models (local ``IMGCONV_OCR_MODEL_DIR`` / ``build/ocr_models``
/ user cache) and skip cleanly when they are absent.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

from imgconv.cli.main import main
from imgconv.core import scanops
from imgconv.core.errors import OcrError
from imgconv.core.ocrops import (
    default_ocr_cache_dir,
    get_ocr_engine,
    resolve_ocr_model_dir,
)


@pytest.fixture(autouse=True)
def _stub_ocr_orientation(monkeypatch):
    """Synthetic bar pages carry no text: orient=auto stays an offline no-op."""

    class _NoTextEngine:
        def detect_orientation(self, _img):
            return None

    monkeypatch.setattr(scanops, "get_ocr_engine", lambda *_args, **_kwargs: _NoTextEngine())


#: PRD v1.5 NFR-01 M5 budgets, seconds.
A4_BUDGET_S = 10.0
PHOTO12MP_BUDGET_S = 15.0

#: PRD v1.6 NFR-01 M6 budget (A4 300 DPI grayscale page with OCR), seconds.
OCR_BUDGET_S = 30.0

#: PRD v1.6 NFR-02 budget: single-file peak memory including OCR, bytes.
PEAK_MEMORY_BUDGET_BYTES = 500 * 1024 * 1024

#: All six preprocessing stages on (the "六项全开" preset: the four
#: geometry/border stages, tone via both brightness+contrast auto, colour
#: via --grayscale).
_SIX_ON = (
    "--perspective",
    "--orient",
    "auto",
    "--deskew",
    "--trim",
    "--brightness",
    "--contrast",
    "--grayscale",
)


def _a4_scan_page(path: Path) -> None:
    """Synthesise a 300 DPI A4 scan (2480x3508): dim paper, text lines,
    dark edges, 2 degrees of skew (runtime, numpy deferred per T-024)."""
    import numpy as np

    width, height = 2480, 3508
    rng = np.random.default_rng(7)
    page = np.full((height, width, 3), 175, dtype=np.int16)
    page = np.clip(page + rng.integers(-6, 6, (height, width, 3)), 0, 255).astype(np.uint8)
    for row in range(200, height - 200, 42):  # text lines
        page[row : row + 14, 180 : width - 180] = 40
    border = 60  # scanner-edge darkness on all four sides
    page[:border, :] = 25
    page[-border:, :] = 25
    page[:, :border] = 25
    page[:, -border:] = 25
    img = Image.fromarray(page).rotate(2.0, expand=True, fillcolor=(25, 25, 25))
    img.save(path, format="PNG")


def _photo_12mp(path: Path) -> None:
    """Synthesise a 12MP photographed document (4000x3000): uneven
    lighting, text block, 3.5 degrees of camera skew."""
    import numpy as np

    width, height = 4000, 3000
    rng = np.random.default_rng(11)
    page = np.full((height, width, 3), 200, dtype=np.int16)
    page = np.clip(page + rng.integers(-8, 8, (height, width, 3)), 0, 255).astype(np.uint8)
    for row in range(280, height - 280, 56):
        page[row : row + 18, 320 : width - 320] = 30
    gradient = np.linspace(0.55, 1.05, width)[None, :, None]  # uneven light
    page = np.clip(page * gradient, 0, 255).astype(np.uint8)
    img = Image.fromarray(page).rotate(3.5, expand=True, fillcolor=(28, 28, 28))
    img.save(path, format="PNG")


def _run_timed(argv: list[str]) -> tuple[float, dict]:
    """Run one CLI conversion, return (elapsed seconds, report payload)."""
    started = time.perf_counter()
    code = main(argv)
    elapsed = time.perf_counter() - started
    assert code == 0, f"conversion failed: exit {code}"
    payload = json.loads(Path(argv[argv.index("--report") + 1]).read_text(encoding="utf-8"))
    return elapsed, payload


def test_nfr01_a4_300dpi_six_stages_within_10s(tmp_path):
    # NFR-01: 300 DPI A4 scan page, all six preprocessing stages on.
    src = tmp_path / "a4_scan.png"
    _a4_scan_page(src)
    out = tmp_path / "out"
    report = tmp_path / "report.json"
    elapsed, payload = _run_timed(
        ["-i", str(src), "-o", str(out), "-f", "png", "--force", "--report", str(report), *_SIX_ON]
    )
    record = payload["records"][0]
    assert record["status"] == "success"
    assert record["steps"] is not None and len(record["steps"]) == 6
    assert (out / "a4_scan.png").stat().st_size > 0
    print(f"\nNFR-01 A4@300dpi six-on -> PNG: {elapsed:.2f}s (budget {A4_BUDGET_S:.0f}s)")
    print(f"  steps: {[(s['name'], s['status']) for s in record['steps']]}")
    assert elapsed <= A4_BUDGET_S


def test_nfr01_12mp_photo_full_chain_within_15s(tmp_path):
    # NFR-01: 12MP photographed document, full chain (six stages + JPEG).
    src = tmp_path / "photo12mp.png"
    _photo_12mp(src)
    out = tmp_path / "out"
    report = tmp_path / "report.json"
    elapsed, payload = _run_timed(
        ["-i", str(src), "-o", str(out), "-f", "jpg", "--report", str(report), *_SIX_ON]
    )
    record = payload["records"][0]
    assert record["status"] == "success"
    assert record["steps"] is not None and len(record["steps"]) == 6
    with Image.open(out / "photo12mp.jpg") as result:
        assert result.size[0] * result.size[1] > 10_000_000  # still ~12MP class
    print(
        f"\nNFR-01 12MP photo full chain -> JPG: {elapsed:.2f}s (budget {PHOTO12MP_BUDGET_S:.0f}s)"
    )
    print(f"  steps: {[(s['name'], s['status']) for s in record['steps']]}")
    assert elapsed <= PHOTO12MP_BUDGET_S


# --- T-031 / M6: NFR-01 OCR budget + NFR-02 peak memory ----------------------


def _local_model_dir() -> Path:
    """Locate the locked PP-OCRv4 mobile ONNX models; skip when unavailable."""
    candidates = []
    if os.environ.get("IMGCONV_OCR_MODEL_DIR"):
        candidates.append(Path(os.environ["IMGCONV_OCR_MODEL_DIR"]))
    candidates.append(Path(__file__).resolve().parents[1] / "build" / "ocr_models" / "ch")
    candidates.append(default_ocr_cache_dir() / "ppocrv4_mobile_ch")
    for candidate in candidates:
        try:
            return resolve_ocr_model_dir("ch", candidate).det.parent
        except OcrError:
            continue
    pytest.skip("local PP-OCRv4 mobile ONNX models not available (NFR OCR test skip)")


def _a4_grayscale_ocr_page(path: Path) -> None:
    """Synthesise a 300 DPI A4 grayscale scan (2480x3508) with text lines."""
    from PIL import ImageDraw, ImageFont

    img = Image.new("L", (2480, 3508), 255)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=42)
    for line in range(36):
        draw.text(
            (160, 180 + line * 88),
            f"Invoice 2026-12-17 line {line:02d} total 1234.56",
            font=font,
            fill=0,
        )
    img.save(path, format="PNG", dpi=(300, 300))


def test_nfr01_a4_300dpi_grayscale_ocr_within_30s(tmp_path):
    # NFR-01 v1.6: A4 300 DPI grayscale page, OCR on, engine pre-initialised.
    model_dir = _local_model_dir()
    src = tmp_path / "a4_ocr.png"
    _a4_grayscale_ocr_page(src)
    out = tmp_path / "out"
    report = tmp_path / "report.json"
    get_ocr_engine("ch", model_dir)  # engine initialised outside the timed window
    argv = [
        "-i",
        str(src),
        "-o",
        str(out),
        "-f",
        "pdf",
        "--ocr",
        "--ocr-model-dir",
        str(model_dir),
        "--report",
        str(report),
    ]
    elapsed, payload = _run_timed(argv)
    record = payload["records"][0]
    assert record["status"] == "success"
    assert record["ocr_status"] == "applied" and record["ocr_chars"] > 0
    data = (out / "a4_ocr.pdf").read_bytes()
    assert data.startswith(b"%PDF-") and b"3 Tr" in data
    print(f"\nNFR-01 A4@300dpi grayscale OCR -> dual-layer PDF: {elapsed:.2f}s")
    print(f"  budget {OCR_BUDGET_S:.0f}s; ocr_chars={record['ocr_chars']}")
    assert elapsed <= OCR_BUDGET_S


_NFR02_CHILD = r"""
import ctypes
import json
import sys

from imgconv.cli.main import main


def peak_bytes():
    if sys.platform == "win32":
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = PMC()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PMC),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = kernel32.GetCurrentProcess()
        if not psapi.GetProcessMemoryInfo(
            handle, ctypes.byref(counters), counters.cb
        ):
            raise OSError("GetProcessMemoryInfo failed")
        return int(counters.PeakWorkingSetSize)
    import resource

    peak = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return peak if sys.platform == "darwin" else peak * 1024


code = main(sys.argv[1:])
print("NFR02_RESULT " + json.dumps({"code": code, "peak_bytes": peak_bytes()}))
"""

# On Linux/macOS, a child freshly exec'd from a large parent inherits the
# parent's mm high-water RSS into its own ``ru_maxrss``, so measuring a
# direct child of pytest would report pytest's peak (including every earlier
# test) instead of the conversion's.  A tiny intermediate Python process
# (post-exec high-water mark is just the interpreter baseline) launches the
# measured grandchild, which therefore starts from that tiny mark.
_NFR02_LAUNCHER = r"""
import subprocess
import sys

completed = subprocess.run([sys.executable, "-X", "utf8", "-c", sys.argv[1], *sys.argv[2:]])
raise SystemExit(completed.returncode)
"""


def test_nfr02_single_file_peak_memory_with_ocr_within_500mb(tmp_path):
    # NFR-02 v1.6: one OCR conversion measured in a fresh grandchild process
    # so pytest and earlier tests do not contribute to the peak (see
    # _NFR02_LAUNCHER for why the extra launcher hop is required).
    model_dir = _local_model_dir()
    src = tmp_path / "a4_ocr.png"
    _a4_grayscale_ocr_page(src)
    out = tmp_path / "out"
    report = tmp_path / "report.json"
    argv = [
        "-i",
        str(src),
        "-o",
        str(out),
        "-f",
        "pdf",
        "--ocr",
        "--ocr-model-dir",
        str(model_dir),
        "--report",
        str(report),
    ]
    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = src_dir if not existing else src_dir + os.pathsep + existing
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _NFR02_LAUNCHER, _NFR02_CHILD, *argv],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    markers = [line for line in completed.stdout.splitlines() if line.startswith("NFR02_RESULT ")]
    assert markers, completed.stdout + completed.stderr
    measured = json.loads(markers[-1].split(" ", 1)[1])
    assert measured["code"] == 0, completed.stderr
    payload = json.loads(report.read_text(encoding="utf-8"))
    record = payload["records"][0]
    assert record["status"] == "success" and record["ocr_status"] == "applied"
    assert record["ocr_chars"] > 0
    assert b"3 Tr" in (out / "a4_ocr.pdf").read_bytes()
    peak_mb = measured["peak_bytes"] / (1024 * 1024)
    print(f"\nNFR-02 single-file OCR peak memory: {peak_mb:.1f} MB (budget 500 MB)")
    assert measured["peak_bytes"] <= PEAK_MEMORY_BUDGET_BYTES
