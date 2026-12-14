"""T-026 tests: NFR-01 M5 performance budgets (PRD v1.5 section 7).

Two hard assertions, matching the PRD wording:

- one 300 DPI A4 scanned page (2480x3508 px) with all six preprocessing
  stages on converts in <= 10 s;
- one 12MP photographed document (4000x3000 px) through the full chain
  (all six stages + conversion to JPEG) in <= 15 s.

The reference machine is 4 CPU cores / 8 GB (PRD NFR-01 口径); the
measured values land far inside the budgets (see the T-026 delivery
notes for the recorded numbers), so slower CI runners stay inside the
assertion too.  ``--report`` is enabled so the step statuses behind the
timing are part of the record (detect-failed graceful degradation still
counts -- the budget measures the *switches-on* pipeline, not every
stage succeeding).  Samples are synthesised at runtime (Pillow + numpy);
no binaries are committed.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from PIL import Image

from imgconv.cli.main import main

#: PRD v1.5 NFR-01 M5 budgets, seconds.
A4_BUDGET_S = 10.0
PHOTO12MP_BUDGET_S = 15.0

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
