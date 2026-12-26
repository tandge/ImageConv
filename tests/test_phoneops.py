"""T-GUI-19 tests: phone-photo optimisation sub-pipeline (FR-31, ADR-41, AC-47).

This module deliberately imports no Qt (the phone pipeline is pure core).  All
samples are synthesised at runtime by the conftest fixtures; numpy / OpenCV are
imported lazily inside tests to keep collection overhead low.  Coverage maps
onto ARCHITECTURE.md section 11.13:

* fixed seven sub-steps and the merged ScanStep(name="phone") outcome;
* denoise strategy selection (median / NLM / bilateral) and gentle parameters;
* page locate crop, full-frame and detection-failure degradation;
* background / illumination per-pixel division (never a global stretch);
* bleed-through global threshold + connected-component ink-depth filter;
* blur-score sharpening with Unsharp Mask (GaussianBlur + addWeighted);
* line-height normalisation bands, interpolation choice and scale clamps;
* grayscale-domain L output, alpha flattening, metadata / DPI preservation
  and the FR-14 resample order (two independent rounding stages);
* FR-15 scan pipeline position (after trim, before tone/color) and graceful
  degradation (GUI "degraded", never a conversion failure);
* CLI zero-regression guards live in tests/test_gui_isolation.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from imgconv.core import phoneops
from imgconv.core.batch import run_batch
from imgconv.core.converter import ConvertOptions, convert_one, prepare_page, resolve_src_dpi
from imgconv.core.scanops import apply_scan_pipeline, scan_enabled

STEP_NAMES = [
    "denoise",
    "page_locate",
    "background",
    "illumination",
    "bleed_through",
    "sharpen",
    "line_height",
]
SCAN_STEP_ORDER = [
    "perspective",
    "orientation",
    "deskew",
    "trim",
    "phone",
    "tone",
    "color",
]
SUBSTEP_FUNCS = {
    "denoise": "_denoise",
    "page_locate": "_page_locate",
    "background": "_remove_background",
    "illumination": "_flatten_illumination",
    "bleed_through": "_remove_bleed_through",
    "sharpen": "_sharpen",
    "line_height": "_normalize_line_height",
}


def _load(path: Path) -> Image.Image:
    """Load a fixture image into an independent in-memory copy."""
    with Image.open(path) as img:
        img.load()
        return img.copy()


def _step(steps: list[phoneops.PhoneStep], name: str) -> phoneops.PhoneStep:
    matches = [step for step in steps if step.name == name]
    assert len(matches) == 1, steps
    return matches[0]


# --- constants, record shape and contract surface ----------------------------


def test_contract_constants_and_labels_are_exact():
    assert phoneops.PHONE_CHAR_HEIGHT_MIN_PX == 24.0
    assert phoneops.PHONE_CHAR_HEIGHT_MAX_PX == 40.0
    assert phoneops.PHONE_CHAR_HEIGHT_TARGET_PX == 32.0
    assert phoneops.PHONE_CHAR_HEIGHT_SCALE_MAX == 3.0
    assert phoneops.PHONE_ESTIMATE_MAX_SIDE == 1600
    assert phoneops.PHONE_BLUR_ANALYSIS_MAX_SIDE == 1024
    assert phoneops.PHONE_BLUR_SHARP_THRESHOLD == 200.0
    assert phoneops.PHONE_BLUR_DEFOCUS_THRESHOLD == 30.0
    assert phoneops.PHONE_SHARPEN_MAX_AMOUNT == 1.2
    assert phoneops.PHONE_SHARPEN_SIGMA == 1.5
    assert phoneops.PHONE_NLM_MIN_CHAR_HEIGHT_PX == 40.0
    assert phoneops.PHONE_SALT_PEPPER_RATIO == 0.01
    assert list(phoneops.PHONE_STEP_LABELS) == STEP_NAMES
    assert phoneops.PHONE_STEP_LABELS == {
        "denoise": "去噪",
        "page_locate": "页面定位",
        "background": "背景剔除",
        "illumination": "光照平坦化",
        "bleed_through": "透字清除",
        "sharpen": "锐化",
        "line_height": "行高归一化",
    }
    step = phoneops.PhoneStep("sharpen", "skipped", "图像清晰")
    assert (step.name, step.status, step.detail) == ("sharpen", "skipped", "图像清晰")
    assert phoneops.PhoneStep("denoise", "applied").detail == ""

    for name in (
        "apply_phone_pipeline",
        "estimate_char_height",
        "blur_score",
        "sharpen_amount",
        "unsharp_mask",
        "phone_step_detail",
        "PhoneStep",
    ):
        assert name in phoneops.__all__


# --- pipeline basics: L output, alpha, metadata, determinism -----------------


def test_pipeline_returns_L_output_with_seven_steps_and_preserves_metadata(
    make_phone_document_photo, tmp_path
):
    src = make_phone_document_photo()
    with Image.open(src) as opened:
        opened.load()
        img = opened.copy()
        img.info["dpi"] = (100, 100)
        img.filename = str(tmp_path / "phone.png")
        before_bytes = img.tobytes()
        before_mode = img.mode
        before_info = dict(img.info)
        out, steps = phoneops.apply_phone_pipeline(img)

    assert out.mode == "L"
    assert out.size == (240, 360)
    assert [step.name for step in steps] == STEP_NAMES
    assert all(step.status in ("applied", "skipped", "detect-failed", "no-op") for step in steps)
    # The input image is never modified.
    assert img.mode == before_mode
    assert img.tobytes() == before_bytes
    assert img.info == before_info
    # Metadata (dpi / filename) travels with the derived raster.
    assert out.info == before_info
    assert out.filename == str(tmp_path / "phone.png")


def test_pipeline_output_is_deterministic(make_phone_document_photo, make_phone_small_text):
    for fixture in (make_phone_document_photo, make_phone_small_text):
        img = _load(fixture())
        out_a, steps_a = phoneops.apply_phone_pipeline(img)
        out_b, steps_b = phoneops.apply_phone_pipeline(img)
        assert out_a.tobytes() == out_b.tobytes()
        assert steps_a == steps_b
        assert out_a.mode == out_b.mode == "L"
        assert out_a.size == out_b.size


def test_alpha_is_composited_onto_white_before_grayscale():
    # Fully transparent RGBA must become paper white, never black.
    rgba = Image.new("RGBA", (48, 40), (0, 0, 0, 0))
    out, steps = phoneops.apply_phone_pipeline(rgba)
    assert out.mode == "L"
    assert out.size == (48, 40)
    assert out.getextrema() == (255, 255)
    assert _step(steps, "denoise").detail == "采用双边滤波(未检测到文字)"

    # Palette transparency takes the same flatten path.
    palette = Image.new("P", (48, 40), 0)
    palette.putpalette([0, 0, 0, 255, 255, 255] + [0, 0, 0] * 254)
    palette.info["transparency"] = 0
    out_p, _steps = phoneops.apply_phone_pipeline(palette)
    assert out_p.mode == "L"
    assert out_p.getextrema() == (255, 255)

    # Opaque colour pixels are converted to luminance.
    rgb = Image.new("RGB", (48, 40), (255, 255, 255))
    rgb.putpixel((10, 10), (255, 0, 0))
    out_rgb, _steps = phoneops.apply_phone_pipeline(rgb)
    assert out_rgb.mode == "L"
    assert isinstance(out_rgb.getpixel((10, 10)), int)


def test_pipeline_runs_the_seven_substeps_in_fixed_order(monkeypatch, make_phone_crisp_page):
    calls: list[str] = []
    for name in STEP_NAMES:
        attr = SUBSTEP_FUNCS[name]
        original = getattr(phoneops, attr)

        def wrapper(gray, _name=name, _orig=original):
            calls.append(_name)
            return _orig(gray)

        monkeypatch.setattr(phoneops, attr, wrapper)
    out, steps = phoneops.apply_phone_pipeline(_load(make_phone_crisp_page()))
    assert calls == STEP_NAMES
    assert [step.name for step in steps] == STEP_NAMES
    assert out.mode == "L"


def test_apply_phone_pipeline_degrades_substep_exceptions(monkeypatch, make_phone_crisp_page):
    def broken_denoise(gray):
        raise phoneops._StepFailure("模拟检测失败")

    def broken_page_locate(gray):
        raise RuntimeError("boom")

    monkeypatch.setattr(phoneops, "_denoise", broken_denoise)
    monkeypatch.setattr(phoneops, "_page_locate", broken_page_locate)
    img = _load(make_phone_crisp_page())
    out, steps = phoneops.apply_phone_pipeline(img)
    assert [step.name for step in steps] == STEP_NAMES
    denoise = _step(steps, "denoise")
    page_locate = _step(steps, "page_locate")
    assert (denoise.status, denoise.detail) == ("detect-failed", "模拟检测失败")
    assert (page_locate.status, page_locate.detail) == ("detect-failed", "处理异常: boom")
    # The remaining sub-steps still ran on the previous raster.
    assert _step(steps, "background").status == "applied"
    assert _step(steps, "illumination").status == "no-op"
    assert out.mode == "L" and out.size == img.size


def test_apply_phone_pipeline_never_raises_when_every_substep_fails(
    monkeypatch, make_phone_crisp_page
):
    for name in STEP_NAMES:

        def boom(gray, _name=name):
            raise RuntimeError(f"{_name} broken")

        monkeypatch.setattr(phoneops, SUBSTEP_FUNCS[name], boom)
    img = _load(make_phone_crisp_page())
    out, steps = phoneops.apply_phone_pipeline(img)
    assert [step.name for step in steps] == STEP_NAMES
    assert all(step.status == "detect-failed" for step in steps)
    assert all(step.detail.startswith("处理异常: ") for step in steps)
    assert out.mode == "L" and out.size == img.size


def test_run_substep_degrades_step_failure_and_preserves_raster():
    import numpy as np

    arr = np.full((12, 16), 210, dtype=np.uint8)

    def fail_step(gray):
        raise phoneops._StepFailure("背景估计失败(测试)")

    def raise_generic(gray):
        raise ValueError("bad")

    steps: list[phoneops.PhoneStep] = []
    out = phoneops._run_substep(steps, "illumination", fail_step, arr)
    assert out is arr
    assert steps == [phoneops.PhoneStep("illumination", "detect-failed", "背景估计失败(测试)")]

    steps = []
    out = phoneops._run_substep(steps, "bleed_through", raise_generic, arr)
    assert out is arr
    assert steps == [phoneops.PhoneStep("bleed_through", "detect-failed", "处理异常: bad")]


# --- (1) denoise: adaptive strategy and gentle parameters --------------------


def _spy_denoise(monkeypatch):
    import cv2

    calls = {"median": [], "nlm": [], "bilateral": []}
    orig_median = cv2.medianBlur
    orig_nlm = cv2.fastNlMeansDenoising
    orig_bilateral = cv2.bilateralFilter

    def median(src, ksize):
        calls["median"].append(ksize)
        return orig_median(src, ksize)

    def nlm(src, dst=None, *args, **kwargs):
        calls["nlm"].append((src.shape, kwargs))
        return orig_nlm(src, dst, *args, **kwargs)

    def bilateral(src, d, sigma_color, sigma_space):
        calls["bilateral"].append((src.shape, d, sigma_color, sigma_space))
        return orig_bilateral(src, d, sigma_color, sigma_space)

    monkeypatch.setattr(cv2, "medianBlur", median)
    monkeypatch.setattr(cv2, "fastNlMeansDenoising", nlm)
    monkeypatch.setattr(cv2, "bilateralFilter", bilateral)
    return calls


def test_denoise_salt_pepper_selects_3x3_median(monkeypatch, make_phone_salt_pepper):
    calls = _spy_denoise(monkeypatch)
    out, steps = phoneops.apply_phone_pipeline(_load(make_phone_salt_pepper()))
    step = _step(steps, "denoise")
    assert step.status == "applied"
    assert "椒盐噪声" in step.detail and "3x3 中值滤波" in step.detail
    assert len(calls["median"]) >= 1
    assert all(ksize == 3 for ksize in calls["median"])
    assert calls["nlm"] == []
    assert calls["bilateral"] == []
    assert out.mode == "L"


def test_denoise_large_text_selects_nlm_with_locked_parameters(monkeypatch, make_phone_large_text):
    calls = _spy_denoise(monkeypatch)
    out, steps = phoneops.apply_phone_pipeline(_load(make_phone_large_text()))
    step = _step(steps, "denoise")
    assert step.status == "applied"
    assert "非局部均值去噪(NLM)" in step.detail
    assert "字符高度 52.0px" in step.detail
    assert len(calls["nlm"]) == 1
    assert calls["nlm"][0][1] == {
        "h": 5,
        "templateWindowSize": 7,
        "searchWindowSize": 21,
    }
    assert calls["bilateral"] == []
    assert out.mode == "L"


def test_denoise_large_text_falls_back_to_bilateral_over_pixel_budget(
    monkeypatch, make_phone_large_text
):
    monkeypatch.setattr(phoneops, "_NLM_MAX_PIXELS", 100_000)
    calls = _spy_denoise(monkeypatch)
    _out, steps = phoneops.apply_phone_pipeline(_load(make_phone_large_text()))
    step = _step(steps, "denoise")
    assert step.status == "applied"
    assert "双边滤波" in step.detail
    assert calls["nlm"] == []
    assert len(calls["bilateral"]) == 1
    assert calls["bilateral"][0][1:] == (5, 25, 25)


def test_denoise_small_text_and_unknown_use_gentle_bilateral(
    monkeypatch, make_phone_small_text, make_phone_blank
):
    for fixture, expected in (
        (make_phone_small_text, "双边滤波(字符高度 12.0px"),
        (make_phone_blank, "双边滤波(未检测到文字)"),
    ):
        calls = _spy_denoise(monkeypatch)
        _out, steps = phoneops.apply_phone_pipeline(_load(fixture()))
        step = _step(steps, "denoise")
        assert step.status == "applied"
        assert expected in step.detail
        assert calls["nlm"] == []
        assert len(calls["bilateral"]) == 1
        assert calls["bilateral"][0][1:] == (5, 25, 25)


def test_denoise_preserves_strokes_on_clean_and_large_pages(
    make_phone_crisp_page, make_phone_large_text
):
    import numpy as np

    crisp = np.asarray(_load(make_phone_crisp_page()))
    denoised, step = phoneops._denoise(crisp)
    assert step.status == "applied"
    # Body block interior stays dark and paper stays light: strokes are neither
    # erased nor glued together by the bilateral filter.
    assert denoised[30:48, 25:32].mean() < 80
    assert denoised[0:10, 100:140].mean() > 235

    large = np.asarray(_load(make_phone_large_text()))
    denoised_large, step_large = phoneops._denoise(large)
    assert "NLM" in step_large.detail
    assert denoised_large[55:85, 55:70].mean() < 80
    assert denoised_large[0:20, 200:300].mean() > 235


# --- (2) page locate: crop, full-frame no-op and graceful misses ------------


def test_page_locate_crops_page_from_phone_photo(make_phone_document_photo):
    import numpy as np

    arr = np.asarray(_load(make_phone_document_photo()))
    cropped, step = phoneops._page_locate(arr)
    assert step.status == "applied"
    assert "定位页面" in step.detail
    assert "裁剪框 (60,50)-(300,410)" in step.detail
    assert "输出 240x360" in step.detail
    assert cropped.shape == (360, 240)
    assert int(cropped[0, 0]) == int(arr[50, 60])

    out, steps = phoneops.apply_phone_pipeline(Image.fromarray(arr))
    page_step = _step(steps, "page_locate")
    assert page_step.status == "applied"
    assert out.size == (240, 360)


def test_page_locate_full_frame_page_is_a_no_op(make_phone_crisp_page):
    import numpy as np

    arr = np.asarray(_load(make_phone_crisp_page()))
    cropped, step = phoneops._page_locate(arr)
    assert step.status == "no-op"
    assert step.detail == "页面占满画面,无需裁剪"
    assert cropped is arr


@pytest.mark.parametrize(
    ("fixture_name", "detail_part"),
    [
        ("make_phone_blank", "图像无明暗对比"),
        ("make_phone_no_boundary", "对比度 30 不足"),
    ],
)
def test_page_locate_degrades_when_no_page_is_found(request, fixture_name, detail_part):
    import numpy as np

    arr = np.asarray(_load(request.getfixturevalue(fixture_name)()))
    out, step = phoneops._page_locate(arr)
    assert step.status == "detect-failed"
    assert step.detail.startswith("未检出文档边界")
    assert detail_part in step.detail
    assert np.array_equal(out, arr)


def test_page_locate_rejects_tiny_images_and_bad_brightness_fraction():
    import numpy as np

    tiny = np.full((20, 30), 128, dtype=np.uint8)
    out, step = phoneops._page_locate(tiny)
    assert step.status == "detect-failed"
    assert step.detail == "未检出文档边界(图像过小)"
    assert out is tiny

    # A dark photo has essentially no bright page pixels.
    dark = np.full((80, 80), 5, dtype=np.uint8)
    dark[40:45, 40:45] = 20
    _out, step_dark = phoneops._page_locate(dark)
    assert step_dark.status == "detect-failed"
    assert "亮区占比" in step_dark.detail


# --- (3) background: paper estimate normalised to white ---------------------


def test_background_estimates_paper_and_normalises_to_white():
    import numpy as np

    arr = np.full((40, 50), 230, dtype=np.uint8)
    arr[10:20, 10:20] = 30
    out, step = phoneops._remove_background(arr)
    assert step.status == "applied"
    assert "纸面背景估计 230" in step.detail
    assert "归一至白底(x1.11)" in step.detail
    assert int(out[0, 0]) == 255
    assert abs(int(out[15, 15]) - round(30 * 255 / 230)) <= 1


def test_background_no_op_for_white_and_near_white_paper():
    import numpy as np

    white = np.full((30, 30), 255, dtype=np.uint8)
    out, step = phoneops._remove_background(white)
    assert out is white
    assert (step.status, step.detail) == ("no-op", "纸面底色已为白底")

    near = np.full((40, 40), 253, dtype=np.uint8)
    near[10:20, 10:20] = 30
    out_near, step_near = phoneops._remove_background(near)
    assert out_near is near
    assert step_near.status == "no-op"
    assert "接近白底(估计 253)" in step_near.detail


def test_background_degrades_for_flat_or_too_dark_images():
    import numpy as np

    with pytest.raises(phoneops._StepFailure, match="方差为零"):
        phoneops._remove_background(np.full((20, 20), 128, dtype=np.uint8))

    # Paper level < 10 cannot be estimated safely.
    dark = np.full((120, 120), 5, dtype=np.uint8)
    dark[50:55, 50:55] = 20
    _out, steps = phoneops.apply_phone_pipeline(Image.fromarray(dark))
    assert _step(steps, "background").status == "detect-failed"
    assert _step(steps, "background").detail == "背景估计异常(纸面过暗:5)"

    # Flat non-white input: every sub-step still reports and nothing raises.
    flat = Image.new("L", (120, 120), 128)
    out, steps = phoneops.apply_phone_pipeline(flat)
    assert out.size == (120, 120)
    assert _step(steps, "background").status == "detect-failed"
    assert _step(steps, "background").detail == "背景估计异常(图像亮度一致,方差为零)"
    assert _step(steps, "illumination").status == "no-op"


# --- (4) illumination: background estimate + per-pixel division -------------


def test_illumination_flattens_shadow_gradient_without_global_stretch(
    make_phone_document_photo,
):
    import numpy as np

    src = _load(make_phone_document_photo())
    out, steps = phoneops.apply_phone_pipeline(src)
    arr = np.asarray(out)
    assert out.size == (240, 360)
    assert _step(steps, "background").status == "applied"
    illumination = _step(steps, "illumination")
    assert illumination.status == "applied"
    assert "逐像素除法" in illumination.detail
    assert "闭运算核 25x25" in illumination.detail

    top_ink = float(arr[30:48, 25:32].mean())
    top_paper = float(arr[20:24, 100:120].mean())
    bottom_ink = float(arr[306:324, 25:32].mean())
    bottom_paper = float(arr[336:341, 100:120].mean())
    top_contrast = top_paper - top_ink
    bottom_contrast = bottom_paper - bottom_ink
    # Both highlight and shadow regions end up with white paper and the same
    # ink/paper contrast -- a multiplicative division, not a global stretch.
    assert top_paper >= 245 and bottom_paper >= 245
    assert abs(top_paper - bottom_paper) <= 5
    assert top_contrast > 150 and bottom_contrast > 150
    assert abs(top_contrast - bottom_contrast) <= 10


def test_illumination_uses_close_plus_gaussian_and_no_global_stretch(
    monkeypatch, make_phone_document_photo
):
    import cv2

    calls = {
        "morphology": [],
        "structuring": [],
        "gaussian": [],
        "convertScaleAbs": [],
        "equalizeHist": [],
        "adaptiveThreshold": [],
    }
    orig_morphology = cv2.morphologyEx
    orig_structuring = cv2.getStructuringElement
    orig_gaussian = cv2.GaussianBlur
    orig_convert = cv2.convertScaleAbs
    orig_equalize = cv2.equalizeHist
    orig_adaptive = cv2.adaptiveThreshold

    def morphology(src, op, kernel, *args, **kwargs):
        calls["morphology"].append((op, kernel.shape))
        return orig_morphology(src, op, kernel, *args, **kwargs)

    def structuring(shape, ksize):
        calls["structuring"].append((shape, ksize))
        return orig_structuring(shape, ksize)

    def gaussian(src, ksize, sigma, *args, **kwargs):
        calls["gaussian"].append((ksize, sigma))
        return orig_gaussian(src, ksize, sigma, *args, **kwargs)

    def convert(src, alpha, beta=0):
        calls["convertScaleAbs"].append((alpha, beta))
        return orig_convert(src, alpha, beta)

    def equalize(src, *args, **kwargs):
        calls["equalizeHist"].append(True)
        return orig_equalize(src, *args, **kwargs)

    def adaptive(src, *args, **kwargs):
        calls["adaptiveThreshold"].append(True)
        return orig_adaptive(src, *args, **kwargs)

    monkeypatch.setattr(cv2, "morphologyEx", morphology)
    monkeypatch.setattr(cv2, "getStructuringElement", structuring)
    monkeypatch.setattr(cv2, "GaussianBlur", gaussian)
    monkeypatch.setattr(cv2, "convertScaleAbs", convert)
    monkeypatch.setattr(cv2, "equalizeHist", equalize)
    monkeypatch.setattr(cv2, "adaptiveThreshold", adaptive)

    phoneops.apply_phone_pipeline(_load(make_phone_document_photo()))
    assert (cv2.MORPH_ELLIPSE, (25, 25)) in calls["structuring"]
    assert any(op == cv2.MORPH_CLOSE and shape == (25, 25) for op, shape in calls["morphology"])
    assert any(ksize == (0, 0) and float(sigma) > 0 for ksize, sigma in calls["gaussian"])
    assert calls["convertScaleAbs"] == []
    assert calls["equalizeHist"] == []
    assert calls["adaptiveThreshold"] == []


def test_illumination_no_op_on_uniform_image():
    import numpy as np

    arr = np.full((40, 40), 200, dtype=np.uint8)
    out, step = phoneops._flatten_illumination(arr)
    assert out is arr
    assert (step.status, step.detail) == ("no-op", "图像亮度一致,无需光照平坦化")


# --- (5) bleed-through: global threshold + component ink-depth filter -------


def test_bleed_through_removes_shallow_components_and_keeps_body(monkeypatch):
    import cv2
    import numpy as np

    arr = np.full((120, 120), 255, dtype=np.uint8)
    arr[20:50, 20:30] = 30  # body text: strong ink depth
    arr[70:90, 70:80] = 190  # faint reverse-side bleed-through

    threshold_calls: list[int] = []
    ccs_calls: list[object] = []
    orig_threshold = cv2.threshold
    orig_ccs = cv2.connectedComponentsWithStats

    def threshold(src, thresh, maxval, type_):
        threshold_calls.append(type_)
        return orig_threshold(src, thresh, maxval, type_)

    def ccs(src, *args, **kwargs):
        ccs_calls.append(kwargs.get("connectivity"))
        return orig_ccs(src, *args, **kwargs)

    monkeypatch.setattr(cv2, "threshold", threshold)
    monkeypatch.setattr(cv2, "connectedComponentsWithStats", ccs)

    out, step = phoneops._remove_bleed_through(arr)
    assert step.status == "applied"
    assert "全局归一化" in step.detail
    assert "Otsu 全局阈值" in step.detail
    assert "候选阈值 235" in step.detail
    assert "清除 1 个浅色连通域" in step.detail
    # Only a global Otsu threshold is used -- never a local adaptive threshold.
    assert len(threshold_calls) == 1
    assert threshold_calls[0] & cv2.THRESH_OTSU
    assert ccs_calls == [8]
    # Faint component whitened as a whole; body component kept untouched.
    assert np.all(out[70:90, 70:80] == 255)
    assert np.all(out[20:50, 20:30] == 30)
    assert np.all(out[0:10, 0:10] == 255)


def test_bleed_through_keeps_component_mixing_faint_pixels_with_body_ink():
    import numpy as np

    arr = np.full((120, 120), 255, dtype=np.uint8)
    # A small dark stroke directly attached to a large faint halo: at the 235
    # candidate cut they form one component whose mean depth is < 100.  The
    # old filter whitened the whole blob (including the stroke); the depth
    # filter must only touch uniformly shallow components now.
    arr[50:55, 50:55] = 30  # body ink
    arr[55:75, 30:70] = 190  # faint halo connected to the ink

    out, step = phoneops._remove_bleed_through(arr)

    assert np.all(out[50:55, 50:55] == 30)
    assert np.all(out[55:75, 30:70] == 190)
    assert step.status == "no-op"
    assert step.detail == "未检出浅色透字"


def test_bleed_through_ignores_tiny_shallow_specks():
    import numpy as np

    arr = np.full((120, 120), 255, dtype=np.uint8)
    arr[20:50, 20:30] = 30  # body ink keeps an ink reference in the image
    arr[80:89, 80:89] = 190  # shallow speck, 81 px < minimum component area

    out, step = phoneops._remove_bleed_through(arr)

    assert np.all(out[80:89, 80:89] == 190)
    assert step.status == "no-op"
    assert step.detail == "未检出浅色透字"


def test_bleed_through_no_op_on_clean_and_inkless_images(make_phone_crisp_page, make_phone_blank):
    import numpy as np

    _out, steps = phoneops.apply_phone_pipeline(_load(make_phone_crisp_page()))
    clean = _step(steps, "bleed_through")
    assert (clean.status, clean.detail) == ("no-op", "未检出浅色透字")

    _out, steps = phoneops.apply_phone_pipeline(_load(make_phone_blank()))
    inkless = _step(steps, "bleed_through")
    assert (inkless.status, inkless.detail) == ("no-op", "未检出浅色透字(图像无墨迹)")

    arr = np.full((40, 40), 180, dtype=np.uint8)
    out, step = phoneops._remove_bleed_through(arr)
    assert out is arr
    assert step.detail == "未检出浅色透字(图像无墨迹)"


def test_document_photo_bleed_patches_are_whitened_while_body_remains(
    make_phone_document_photo,
):
    import numpy as np

    out, steps = phoneops.apply_phone_pipeline(_load(make_phone_document_photo()))
    arr = np.asarray(out)
    bleed = _step(steps, "bleed_through")
    assert bleed.status == "applied"
    assert "清除 5 个浅色连通域" in bleed.detail
    for row in range(5):
        by = 40 + row * 62
        patch = arr[by + 2 : by + 20, 180 + 2 : 180 + 16]
        assert np.all(patch == 255), row
    # Body blocks survive the depth filter.
    assert arr[30:48, 25:32].mean() < 80
    assert arr[306:324, 25:32].mean() < 80


# --- (6) sharpen: blur score, adaptive amount and Unsharp Mask --------------


@pytest.mark.parametrize("score", [-5.0, 0.0, 12.5, 29.999])
def test_sharpen_amount_returns_none_for_severe_defocus(score):
    assert phoneops.sharpen_amount(score) is None


@pytest.mark.parametrize("score", [200.0, 200.5, 500.0, 3485.0])
def test_sharpen_amount_returns_zero_for_already_sharp(score):
    assert phoneops.sharpen_amount(score) == 0.0


@pytest.mark.parametrize("score", [30.0, 60.0, 115.0, 170.0, 199.0, 199.999])
def test_sharpen_amount_maps_linearly_between_thresholds(score):
    expected = 1.2 * (200.0 - score) / (200.0 - 30.0)
    amount = phoneops.sharpen_amount(score)
    assert amount == pytest.approx(expected)
    assert 0.0 <= amount <= phoneops.PHONE_SHARPEN_MAX_AMOUNT


def test_sharpen_amount_is_monotonic_and_clamped():
    scores = [30.0, 45.0, 60.0, 90.0, 120.0, 150.0, 180.0, 199.0]
    amounts = [phoneops.sharpen_amount(score) for score in scores]
    assert all(amount is not None for amount in amounts)
    assert amounts[0] == pytest.approx(phoneops.PHONE_SHARPEN_MAX_AMOUNT)
    assert all(0.0 <= amount <= 1.2 for amount in amounts)
    assert all(later <= earlier for earlier, later in zip(amounts, amounts[1:]))
    assert amounts[0] > amounts[-1] > 0.0


def test_blur_score_downscales_to_1024_with_area_and_uses_cv64f(monkeypatch):
    import cv2
    import numpy as np

    arr = np.full((300, 1200), 240, dtype=np.uint8)
    for x in range(40, 1160, 100):
        arr[40:180, x : x + 40] = 20
    resize_calls: list[tuple[tuple[int, int], int]] = []
    laplacian_calls: list[int] = []
    orig_resize = cv2.resize
    orig_laplacian = cv2.Laplacian

    def resize(src, dsize, interpolation=None):
        resize_calls.append((tuple(dsize), interpolation))
        return orig_resize(src, dsize, interpolation=interpolation)

    def laplacian(src, ddepth, *args, **kwargs):
        laplacian_calls.append(ddepth)
        return orig_laplacian(src, ddepth, *args, **kwargs)

    monkeypatch.setattr(cv2, "resize", resize)
    monkeypatch.setattr(cv2, "Laplacian", laplacian)
    score = phoneops.blur_score(Image.fromarray(arr))
    assert resize_calls == [((1024, 256), cv2.INTER_AREA)]
    assert laplacian_calls == [cv2.CV_64F]
    assert isinstance(score, float) and score > 100.0


def test_blur_score_thresholds_on_crisp_and_defocused_pages(
    monkeypatch, make_phone_crisp_page, make_phone_defocused
):
    import cv2

    resize_calls: list[object] = []
    orig_resize = cv2.resize

    def resize(*args, **kwargs):
        resize_calls.append(args[1] if len(args) > 1 else kwargs.get("dsize"))
        return orig_resize(*args, **kwargs)

    monkeypatch.setattr(cv2, "resize", resize)
    crisp_score = phoneops.blur_score(_load(make_phone_crisp_page()))
    defocus_score = phoneops.blur_score(_load(make_phone_defocused()))
    # Small images are analysed directly (no downscale copy).
    assert resize_calls == []
    assert crisp_score >= phoneops.PHONE_BLUR_SHARP_THRESHOLD
    assert defocus_score < phoneops.PHONE_BLUR_DEFOCUS_THRESHOLD


def test_unsharp_mask_uses_gaussian_blur_plus_add_weighted(monkeypatch):
    import cv2
    import numpy as np

    arr = np.zeros((40, 60), dtype=np.uint8)
    arr[:, :30] = 30
    arr[:, 30:] = 220
    gaussian_calls: list[tuple[object, object]] = []
    add_calls: list[tuple[float, float, float]] = []
    orig_gaussian = cv2.GaussianBlur
    orig_add = cv2.addWeighted

    def gaussian(src, ksize, sigma, *args, **kwargs):
        gaussian_calls.append((ksize, sigma))
        return orig_gaussian(src, ksize, sigma, *args, **kwargs)

    def add(src1, alpha, src2, beta, gamma):
        add_calls.append((alpha, beta, gamma))
        return orig_add(src1, alpha, src2, beta, gamma)

    monkeypatch.setattr(cv2, "GaussianBlur", gaussian)
    monkeypatch.setattr(cv2, "addWeighted", add)
    out = phoneops.unsharp_mask(arr, 0.8, 1.5)
    assert gaussian_calls == [((0, 0), 1.5)]
    assert len(add_calls) == 1
    assert add_calls[0][0] == pytest.approx(1.8)
    assert add_calls[0][1] == pytest.approx(-0.8)
    assert add_calls[0][2] == 0.0
    assert out.dtype == np.uint8 and out.shape == arr.shape
    # Edge contrast increases; flat regions stay unchanged (no ringing).
    assert int(out[20, 30]) - int(out[20, 29]) >= 190
    assert abs(int(out[20, 0]) - 30) <= 2
    assert abs(int(out[20, -1]) - 220) <= 2
    assert out.min() >= 0 and out.max() <= 255


def test_unsharp_mask_amount_zero_is_identity(monkeypatch):
    import cv2
    import numpy as np

    arr = np.full((24, 24), 128, dtype=np.uint8)
    calls: list[str] = []
    orig_gaussian = cv2.GaussianBlur
    orig_add = cv2.addWeighted

    def gaussian(*args, **kwargs):
        calls.append("gaussian")
        return orig_gaussian(*args, **kwargs)

    def add(*args, **kwargs):
        calls.append("addWeighted")
        return orig_add(*args, **kwargs)

    monkeypatch.setattr(cv2, "GaussianBlur", gaussian)
    monkeypatch.setattr(cv2, "addWeighted", add)
    assert phoneops.unsharp_mask(arr, 0.0) is arr
    assert phoneops.unsharp_mask(arr, -0.5) is arr
    assert calls == []


def test_sharpen_skips_crisp_page_and_degrades_severe_defocus(
    make_phone_crisp_page, make_phone_defocused
):
    _out, steps = phoneops.apply_phone_pipeline(_load(make_phone_crisp_page()))
    crisp = _step(steps, "sharpen")
    assert crisp.status == "skipped"
    assert "无需锐化" in crisp.detail

    out, steps = phoneops.apply_phone_pipeline(_load(make_phone_defocused()))
    defocus = _step(steps, "sharpen")
    assert defocus.status == "detect-failed"
    assert "严重失焦已跳过" in defocus.detail
    assert "blur_score" in defocus.detail
    assert out.mode == "L"
    detail = phoneops.phone_step_detail(steps)
    assert "锐化:严重失焦已跳过" in detail
    assert "去噪:applied" in detail


def test_sharpen_applies_unsharp_mask_for_mid_range_blur(monkeypatch, make_phone_crisp_page):
    monkeypatch.setattr(phoneops, "_blur_score_from_gray", lambda gray: 115.0)
    called: list[tuple[float, float]] = []
    original = phoneops.unsharp_mask

    def spy(gray, amount, sigma=phoneops.PHONE_SHARPEN_SIGMA):
        called.append((amount, sigma))
        return original(gray, amount, sigma)

    monkeypatch.setattr(phoneops, "unsharp_mask", spy)
    _out, steps = phoneops.apply_phone_pipeline(_load(make_phone_crisp_page()))
    step = _step(steps, "sharpen")
    assert step.status == "applied"
    assert "blur_score 115.0" in step.detail
    assert "amount 0.60" in step.detail
    assert "sigma 1.5" in step.detail
    assert len(called) == 1
    assert called[0][0] == pytest.approx(0.6)
    assert called[0][1] == 1.5


# --- character height estimation and (7) line-height normalisation ----------


def test_estimate_char_height_on_known_fixtures(
    make_phone_crisp_page, make_phone_small_text, make_phone_large_text
):
    assert phoneops.estimate_char_height(_load(make_phone_crisp_page())) == pytest.approx(
        28.0, abs=0.5
    )
    assert phoneops.estimate_char_height(_load(make_phone_small_text())) == pytest.approx(
        12.0, abs=0.5
    )
    assert phoneops.estimate_char_height(_load(make_phone_large_text())) == pytest.approx(
        52.0, abs=0.5
    )


def test_estimate_char_height_returns_none_without_valid_text(make_phone_blank):
    assert phoneops.estimate_char_height(_load(make_phone_blank())) is None
    assert phoneops.estimate_char_height(Image.new("L", (40, 40), 255)) is None
    assert phoneops.estimate_char_height(Image.new("L", (40, 40), 0)) is None
    # Constant dark/gray image: Otsu threshold is zero, no text detected.
    assert phoneops.estimate_char_height(Image.new("L", (40, 40), 128)) is None


def test_estimate_char_height_filters_invalid_components():
    import numpy as np

    arr = np.full((200, 200), 255, dtype=np.uint8)
    arr[40:60, 40:50] = 30  # valid: 10x20 component
    arr[0:18, 100:110] = 30  # touches the top border -> ignored
    arr[40:140, 120:140] = 30  # taller than 40% of the page -> ignored
    arr[10:12, 10:12] = 30  # 2px tall (and area 4) -> ignored
    assert phoneops.estimate_char_height(Image.fromarray(arr)) == pytest.approx(20.0, abs=0.1)

    arr[40:70, 70:80] = 30  # second valid component: height 30
    assert phoneops.estimate_char_height(Image.fromarray(arr)) == pytest.approx(25.0, abs=0.1)


def test_estimate_char_height_downscales_large_images_and_maps_back(monkeypatch):
    import cv2
    import numpy as np

    arr = np.full((900, 1800), 255, dtype=np.uint8)
    for y in (100, 300, 500):
        for x in (100, 300, 500, 700):
            arr[y : y + 60, x : x + 40] = 30
    resize_calls: list[tuple[tuple[int, int], int]] = []
    orig_resize = cv2.resize

    def resize(src, dsize, interpolation=None):
        resize_calls.append((tuple(dsize), interpolation))
        return orig_resize(src, dsize, interpolation=interpolation)

    monkeypatch.setattr(cv2, "resize", resize)
    height = phoneops.estimate_char_height(Image.fromarray(arr))
    assert resize_calls == [((1600, 800), cv2.INTER_AREA)]
    assert height == pytest.approx(60.0, abs=2.0)


def test_line_height_upscales_small_text_and_is_idempotent(make_phone_small_text):
    img = _load(make_phone_small_text())
    out, steps = phoneops.apply_phone_pipeline(img)
    step = _step(steps, "line_height")
    assert out.size == (640, 800)
    assert step.status == "applied"
    assert "字符高度 12.0px" in step.detail
    assert "缩放 x2.667(INTER_CUBIC)" in step.detail
    assert "输出 640x800" in step.detail
    normalised = phoneops.estimate_char_height(out)
    assert normalised is not None and 24.0 <= normalised <= 40.0

    # Re-running does not accumulate: height is recomputed and now in range.
    out2, steps2 = phoneops.apply_phone_pipeline(out)
    again = _step(steps2, "line_height")
    assert again.status == "no-op"
    assert "无需缩放" in again.detail
    assert "字符高度 32.0px" in again.detail
    assert out2.size == out.size


def test_line_height_shrinks_large_text_with_inter_area(make_phone_large_text):
    img = _load(make_phone_large_text())
    out, steps = phoneops.apply_phone_pipeline(img)
    step = _step(steps, "line_height")
    assert out.size == (492, 369)
    assert step.status == "applied"
    assert "字符高度 52.0px" in step.detail
    assert "缩放 x0.615(INTER_AREA)" in step.detail
    assert "输出 492x369" in step.detail


def test_line_height_no_op_inside_band_and_without_text(make_phone_crisp_page, make_phone_blank):
    _out, steps = phoneops.apply_phone_pipeline(_load(make_phone_crisp_page()))
    crisp = _step(steps, "line_height")
    assert crisp.status == "no-op"
    assert "字符高度 28.0px 已在 24~40px 范围内,无需缩放" == crisp.detail

    _out, steps = phoneops.apply_phone_pipeline(_load(make_phone_blank()))
    blank = _step(steps, "line_height")
    assert blank.status == "no-op"
    assert blank.detail == "未检测到文字,跳过行高归一化"


@pytest.mark.parametrize("char_height", [24.0, 40.0])
def test_line_height_no_op_at_band_boundaries(monkeypatch, char_height):
    import numpy as np

    arr = np.full((100, 100), 200, dtype=np.uint8)
    monkeypatch.setattr(phoneops, "_estimate_char_height_from_gray", lambda gray: char_height)
    out, step = phoneops._normalize_line_height(arr)
    assert out is arr
    assert step.status == "no-op"
    assert "范围内,无需缩放" in step.detail


@pytest.mark.parametrize(
    ("char_height", "expected_shape", "interp"),
    [
        (23.9, (134, 134), "INTER_CUBIC"),
        (40.1, (80, 80), "INTER_AREA"),
    ],
)
def test_line_height_applies_outside_band(monkeypatch, char_height, expected_shape, interp):
    import numpy as np

    arr = np.full((100, 100), 200, dtype=np.uint8)
    monkeypatch.setattr(phoneops, "_estimate_char_height_from_gray", lambda gray: char_height)
    out, step = phoneops._normalize_line_height(arr)
    assert step.status == "applied"
    assert out.shape == expected_shape
    assert interp in step.detail


@pytest.mark.parametrize(
    ("char_height", "shape", "expected_shape", "scale_text", "interp"),
    [
        (6.0, (10, 20), (30, 60), "x3.000", "INTER_CUBIC"),
        (200.0, (90, 120), (30, 40), "x0.333", "INTER_AREA"),
        (200.0, (2, 2), (1, 1), "x0.333", "INTER_AREA"),
    ],
)
def test_line_height_clamps_scale_and_never_produces_zero_dimensions(
    monkeypatch, char_height, shape, expected_shape, scale_text, interp
):
    import numpy as np

    arr = np.full(shape, 200, dtype=np.uint8)
    monkeypatch.setattr(phoneops, "_estimate_char_height_from_gray", lambda gray: char_height)
    out, step = phoneops._normalize_line_height(arr)
    assert step.status == "applied"
    assert out.shape == expected_shape
    assert scale_text in step.detail
    assert interp in step.detail
    height, width = expected_shape
    assert f"输出 {width}x{height}" in step.detail


def test_line_height_no_op_when_estimate_returns_none(monkeypatch):
    import numpy as np

    arr = np.full((50, 50), 180, dtype=np.uint8)
    monkeypatch.setattr(phoneops, "_estimate_char_height_from_gray", lambda gray: None)
    out, step = phoneops._normalize_line_height(arr)
    assert out is arr
    assert step.status == "no-op"
    assert step.detail == "未检测到文字,跳过行高归一化"


# --- merged detail and DPI / FR-14 ordering ---------------------------------


def test_phone_step_detail_merges_labels_reasons_and_statuses():
    steps = [
        phoneops.PhoneStep("denoise", "applied"),
        phoneops.PhoneStep("page_locate", "detect-failed", "未检出文档边界(图像无明暗对比)"),
        phoneops.PhoneStep("background", "no-op", "纸面底色已为白底"),
        phoneops.PhoneStep("sharpen", "skipped", "图像清晰"),
        phoneops.PhoneStep("line_height", "no-op", "未检测到文字,跳过行高归一化"),
    ]
    assert phoneops.phone_step_detail(steps) == (
        "去噪:applied; 页面定位:未检出文档边界(图像无明暗对比); "
        "背景剔除:纸面底色已为白底; 锐化:skipped; 行高归一化:未检测到文字,跳过行高归一化"
    )


def test_phone_output_keeps_dpi_metadata_and_resample_runs_last(make_phone_small_text, tmp_path):
    import numpy as np

    fixture = make_phone_small_text()
    with Image.open(fixture) as im:
        arr = np.asarray(im.copy())
    src = tmp_path / "small_130dpi.png"
    Image.fromarray(arr).save(src, dpi=(130, 130))

    with Image.open(src) as opened:
        opened.load()
        source_dpi_info = opened.info["dpi"]
        assert resolve_src_dpi(opened, None) == (130, False)
        phone_out, phone_steps = phoneops.apply_phone_pipeline(opened)
    # Line-height normalisation changed the pixels, not the DPI metadata.
    assert phone_out.size == (640, 800)
    assert phone_out.info["dpi"] == source_dpi_info
    assert resolve_src_dpi(phone_out, None) == (130, False)
    assert _step(phone_steps, "line_height").status == "applied"

    page, steps = prepare_page(src, ConvertOptions(phone_optimize=True))
    try:
        assert page.size == (640, 800)
        assert page.mode == "L"
        assert page.info["dpi"] == source_dpi_info
        assert resolve_src_dpi(page, None) == (130, False)
        assert _step(steps, "phone").status == "applied"
    finally:
        page.close()

    # FR-14 resampling is the last interpolation: its pixel dimensions are
    # computed from the phone-normalised raster (two independent roundings).
    for target_dpi in (200, 77):
        page, steps = prepare_page(src, ConvertOptions(phone_optimize=True, dpi=target_dpi))
        try:
            scale = float(target_dpi) / 130.0
            expected = (max(1, round(640 * scale)), max(1, round(800 * scale)))
            assert page.size == expected
            assert page.info["dpi"] == source_dpi_info
            assert _step(steps, "phone").status == "applied"
        finally:
            page.close()
    page, steps = prepare_page(src, ConvertOptions(phone_optimize=True, dpi=200))
    try:
        assert page.size == (985, 1231)
    finally:
        page.close()


# --- FR-15 scan pipeline position and graceful degradation ------------------


def test_scan_enabled_includes_phone_optimize():
    assert ConvertOptions().phone_optimize is False
    assert scan_enabled(ConvertOptions(phone_optimize=True))
    assert not scan_enabled(ConvertOptions())


def test_scan_pipeline_runs_phone_between_trim_and_tone(monkeypatch, make_phone_crisp_page):
    from imgconv.core import scanops

    calls: list[str] = []
    original_trim = scanops.trim_borders
    original_phone = phoneops.apply_phone_pipeline
    original_tone = scanops.adjust_tone
    original_grayscale = scanops.to_grayscale

    def spy_trim(*args, **kwargs):
        calls.append("trim")
        return original_trim(*args, **kwargs)

    def spy_phone(*args, **kwargs):
        calls.append("phone")
        return original_phone(*args, **kwargs)

    def spy_tone(*args, **kwargs):
        calls.append("tone")
        return original_tone(*args, **kwargs)

    def spy_grayscale(*args, **kwargs):
        calls.append("color")
        return original_grayscale(*args, **kwargs)

    monkeypatch.setattr(scanops, "trim_borders", spy_trim)
    monkeypatch.setattr(phoneops, "apply_phone_pipeline", spy_phone)
    monkeypatch.setattr(scanops, "adjust_tone", spy_tone)
    monkeypatch.setattr(scanops, "to_grayscale", spy_grayscale)

    out, steps = apply_scan_pipeline(
        _load(make_phone_crisp_page()),
        ConvertOptions(trim=True, phone_optimize=True, brightness=10, grayscale=True),
    )
    assert calls == ["trim", "phone", "tone", "color"]
    assert [step.name for step in steps] == SCAN_STEP_ORDER
    assert _step(steps, "phone").status == "applied"
    assert _step(steps, "tone").status != "skipped"
    assert _step(steps, "color").status == "applied"
    assert out.mode == "L"


def test_scan_pipeline_skips_phone_without_switch(monkeypatch, make_phone_crisp_page):
    called: list[object] = []
    original_phone = phoneops.apply_phone_pipeline

    def spy_phone(*args, **kwargs):
        called.append(True)
        return original_phone(*args, **kwargs)

    monkeypatch.setattr(phoneops, "apply_phone_pipeline", spy_phone)
    out, steps = apply_scan_pipeline(_load(make_phone_crisp_page()), ConvertOptions(grayscale=True))
    assert called == []
    # Without phone_optimize the FR-15 report keeps the original six steps so
    # CLI output/JSON reports stay byte-for-byte unchanged (AC-47/§11.13 #12).
    assert [step.name for step in steps] == [
        "perspective",
        "orientation",
        "deskew",
        "trim",
        "tone",
        "color",
    ]
    assert "phone" not in [step.name for step in steps]
    assert out.mode == "L"


def test_scan_pipeline_merges_detect_failed_substeps_into_phone_step(make_phone_blank):
    out, steps = apply_scan_pipeline(_load(make_phone_blank()), ConvertOptions(phone_optimize=True))
    assert out.mode == "L"
    assert [step.name for step in steps] == SCAN_STEP_ORDER
    phone = _step(steps, "phone")
    assert phone.status == "detect-failed"
    assert "去噪:applied" in phone.detail
    assert "页面定位:未检出文档边界(图像无明暗对比)" in phone.detail
    assert "背景剔除:纸面底色已为白底" in phone.detail
    assert "锐化:严重失焦已跳过" in phone.detail
    assert "行高归一化:未检测到文字,跳过行高归一化" in phone.detail
    # Every other switch is off: only the phone step carries a result.
    assert all(step.status == "skipped" for step in steps if step.name != "phone")


def test_scan_pipeline_phone_applied_detail_names_all_substeps(make_phone_document_photo):
    out, steps = apply_scan_pipeline(
        _load(make_phone_document_photo()), ConvertOptions(phone_optimize=True)
    )
    assert out.mode == "L" and out.size == (240, 360)
    phone = _step(steps, "phone")
    assert phone.status == "applied"
    assert "去噪:applied" in phone.detail
    assert "页面定位:applied" in phone.detail
    assert "背景剔除:applied" in phone.detail
    assert "光照平坦化:applied" in phone.detail
    assert "透字清除:applied" in phone.detail
    assert "锐化:skipped" in phone.detail
    assert "行高归一化:字符高度 28.0px 已在 24~40px 范围内,无需缩放" in phone.detail


@pytest.mark.parametrize(
    ("kwargs", "expected_mode"),
    [
        ({}, "L"),
        ({"grayscale": True}, "L"),
        ({"bw": True}, "1"),
    ],
)
def test_scan_phone_combines_with_grayscale_and_bw_deterministically(
    make_phone_document_photo, kwargs, expected_mode
):
    src = _load(make_phone_document_photo())
    opts = ConvertOptions(phone_optimize=True, **kwargs)
    out_a, steps_a = apply_scan_pipeline(src, opts)
    out_b, steps_b = apply_scan_pipeline(src, opts)
    assert out_a.mode == expected_mode
    assert out_a.size == (240, 360)
    assert out_a.tobytes() == out_b.tobytes()
    assert steps_a == steps_b
    assert _step(steps_a, "phone").status == "applied"


def test_convert_one_phone_success_and_degraded_are_not_failures(
    make_phone_document_photo, make_phone_blank, tmp_path
):
    doc = make_phone_document_photo()
    dst = tmp_path / "phone_doc.jpg"
    record = convert_one(doc, dst, "JPG", ConvertOptions(phone_optimize=True))
    assert record.status == "success", record.reason
    assert dst.is_file()
    assert record.steps is not None
    assert [step.name for step in record.steps] == SCAN_STEP_ORDER
    assert _step(record.steps, "phone").status == "applied"
    with Image.open(dst) as saved:
        assert saved.size == (240, 360)

    blank = make_phone_blank()
    dst_blank = tmp_path / "phone_blank_out.png"
    record_blank = convert_one(blank, dst_blank, "PNG", ConvertOptions(phone_optimize=True))
    assert record_blank.status == "success", record_blank.reason
    assert dst_blank.is_file()
    assert record_blank.steps is not None
    phone = _step(record_blank.steps, "phone")
    # A degraded phone step still counts as a successful conversion.
    assert phone.status == "detect-failed"
    assert "未检出文档边界" in phone.detail


def test_batch_isolates_failures_while_phone_optimize_runs(
    tmp_path, make_phone_document_photo, make_corrupt_image
):
    import shutil

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    doc_src = make_phone_document_photo()
    shutil.copyfile(doc_src, src_dir / "doc.png")
    corrupt = make_corrupt_image("bad.png")
    shutil.copyfile(corrupt, src_dir / "bad.png")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    report = run_batch(src_dir, out_dir, "PNG", ConvertOptions(phone_optimize=True, force=True))
    by_name = {record.src.name: record for record in report.records}
    assert set(by_name) == {"doc.png", "bad.png"}
    assert by_name["bad.png"].status == "failed"
    assert by_name["doc.png"].status == "success"
    assert by_name["doc.png"].steps is not None
    assert _step(by_name["doc.png"].steps, "phone").status == "applied"
    assert (out_dir / "doc.png").is_file()
