"""T-027 unit tests: OCR model management & ONNX engine (FR-16, ADR-21, AC-30/31).

Covers platform cache paths, offline ``--ocr-model-dir`` validation (never
touches the network), ``.part`` + SHA-256 atomic downloads, mirror fallback,
DB post-processing / coordinate mapping / bidirectional orientation
arbitration / conservative punctuation-width unification / CTC decoding /
empty filtering, det+cls coarse orientation voting (0/90/180/270), CPU thread
capping, and the process-wide engine singleton.

Every model/session/HTTP interaction is mocked at runtime; no binaries are
committed and no test touches the real network.
"""

from __future__ import annotations

import hashlib
import io
import os
import sys
import urllib.error
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from imgconv.core import ocrops
from imgconv.core.errors import OcrError, ParamError
from imgconv.core.ocrops import (
    ORIENTATION_MIN_CONFIDENCE,
    OcrEngine,
    OrientationGuess,
    TextBox,
    default_ocr_cache_dir,
    get_ocr_engine,
    resolve_ocr_model_dir,
    run_ocr,
)

_PAYLOADS = {
    "det.onnx": b"fake-det-onnx-bytes",
    "cls.onnx": b"fake-cls-onnx-bytes",
    "rec.onnx": b"fake-rec-onnx-bytes",
    "dict.txt": "H\ne\nl\no\n世\n界\n".encode(),
}


@pytest.fixture(autouse=True)
def _clear_engine_cache():
    ocrops._ENGINE_CACHE.clear()
    yield
    ocrops._ENGINE_CACHE.clear()


@pytest.fixture
def small_registry(monkeypatch):
    """Replace locked 16 MB model specs with tiny runtime payloads (same rules)."""
    group = ocrops._ModelGroup(
        model_id="test_mobile_ch",
        files={
            name: ocrops._ModelSpec(
                size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                hf_path=f"hf/{name}",
                ms_path=f"ms/{name}",
            )
            for name, data in _PAYLOADS.items()
        },
    )
    monkeypatch.setitem(ocrops._REGISTRY, "ch", group)
    monkeypatch.setitem(
        ocrops._REGISTRY,
        "en",
        ocrops._ModelGroup(
            model_id="test_mobile_en",
            files={
                name: ocrops._ModelSpec(
                    size=spec.size,
                    sha256=spec.sha256,
                    hf_path=None,
                    ms_path=f"ms/{name}",
                )
                for name, spec in group.files.items()
            },
        ),
    )
    return group


class _FakeHttpResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _http_router(routes: dict[str, bytes | Exception], calls: list[str]):
    def _open(req, timeout=None):
        url = req.full_url
        calls.append(url)
        result = routes[url]
        if isinstance(result, Exception):
            raise result
        return _FakeHttpResponse(result)

    return _open


def _offline_dir(tmp_path: Path, lang_chars: str = "H\ne\nl\no\n世\n界\n") -> Path:
    d = tmp_path / "offline_models"
    d.mkdir(parents=True, exist_ok=True)
    for name, data in _PAYLOADS.items():
        (d / name).write_bytes(lang_chars.encode() if name == "dict.txt" else data)
    return d


# --- default_ocr_cache_dir (Windows / macOS / Linux) --------------------------


def test_cache_dir_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    assert default_ocr_cache_dir() == (tmp_path / "LocalAppData" / "imgconv" / "models" / "ocr")


def test_cache_dir_macos(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert default_ocr_cache_dir() == tmp_path / "Library" / "Caches" / "imgconv" / "models" / "ocr"


def test_cache_dir_linux_xdg_and_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert default_ocr_cache_dir() == tmp_path / "xdg" / "imgconv" / "models" / "ocr"
    monkeypatch.delenv("XDG_CACHE_HOME")
    assert default_ocr_cache_dir() == tmp_path / ".cache" / "imgconv" / "models" / "ocr"


# --- resolve_ocr_model_dir: registry, offline dir, downloads ------------------


@pytest.mark.parametrize("bad_lang", ["fr", "CH", "", "ja"])
def test_unknown_ocr_lang_raises_param_error(bad_lang, tmp_path):
    with pytest.raises(ParamError):
        resolve_ocr_model_dir(bad_lang, None)
    with pytest.raises(ParamError):
        get_ocr_engine(bad_lang, tmp_path)


def test_offline_dir_validates_files_and_never_downloads(monkeypatch, tmp_path):
    model_dir = _offline_dir(tmp_path)

    def _forbidden(*args, **kwargs):
        raise AssertionError("offline --ocr-model-dir must never access the network")

    monkeypatch.setattr("urllib.request.urlopen", _forbidden)
    paths = resolve_ocr_model_dir("ch", model_dir)
    assert (paths.det, paths.cls, paths.rec, paths.dict) == (
        model_dir / "det.onnx",
        model_dir / "cls.onnx",
        model_dir / "rec.onnx",
        model_dir / "dict.txt",
    )
    assert paths.model_id == "ppocrv4_mobile_ch"


@pytest.mark.parametrize("mode", ["missing", "empty", "no_dir"])
def test_offline_dir_missing_or_corrupt_raises_ocr_error_without_network(
    monkeypatch, tmp_path, mode
):
    model_dir = _offline_dir(tmp_path)
    if mode == "missing":
        (model_dir / "cls.onnx").unlink()
    elif mode == "empty":
        (model_dir / "rec.onnx").write_bytes(b"")
    else:
        model_dir = tmp_path / "does_not_exist"

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *a, **k: pytest.fail("offline mode must not fall back to network"),
    )
    with pytest.raises(OcrError):
        resolve_ocr_model_dir("ch", model_dir)


def test_download_verifies_hash_atomic_replace_and_cache_hit(monkeypatch, tmp_path, small_registry):
    monkeypatch.setattr(ocrops, "default_ocr_cache_dir", lambda: tmp_path / "cache")
    routes = {
        f"{ocrops._HF_BASE}{spec.hf_path}": _PAYLOADS[name]
        for name, spec in small_registry.files.items()
    }
    calls: list[str] = []
    monkeypatch.setattr("urllib.request.urlopen", _http_router(routes, calls))

    paths = resolve_ocr_model_dir("ch", None)
    assert paths.det.read_bytes() == _PAYLOADS["det.onnx"]
    assert paths.dict.read_text(encoding="utf-8") == "H\ne\nl\no\n世\n界\n"
    assert paths.det.parent == tmp_path / "cache" / "test_mobile_ch"
    assert not list(paths.det.parent.glob("*.part"))  # atomic replace, no leftovers
    assert len(calls) == 4

    calls.clear()
    again = resolve_ocr_model_dir("ch", None)
    assert again == paths
    assert calls == []  # cache hit: zero HTTP requests


def test_primary_mirror_failure_falls_back_to_modelscope(monkeypatch, tmp_path, small_registry):
    monkeypatch.setattr(ocrops, "default_ocr_cache_dir", lambda: tmp_path / "cache")
    routes: dict[str, bytes | Exception] = {}
    for name, spec in small_registry.files.items():
        routes[f"{ocrops._HF_BASE}{spec.hf_path}"] = urllib.error.URLError("hf unreachable")
        routes[f"{ocrops._MS_BASE}{spec.ms_path}"] = _PAYLOADS[name]
    calls: list[str] = []
    monkeypatch.setattr("urllib.request.urlopen", _http_router(routes, calls))

    paths = resolve_ocr_model_dir("ch", None)
    assert paths.rec.read_bytes() == _PAYLOADS["rec.onnx"]
    assert calls[:2] == [
        f"{ocrops._HF_BASE}hf/det.onnx",
        f"{ocrops._MS_BASE}ms/det.onnx",
    ]


@pytest.mark.parametrize("bad_kind", ["sha_mismatch", "truncated"])
def test_bad_download_rejected_and_part_cleaned_up(monkeypatch, tmp_path, small_registry, bad_kind):
    monkeypatch.setattr(ocrops, "default_ocr_cache_dir", lambda: tmp_path / "cache")
    routes = {}
    for name, spec in small_registry.files.items():
        if name == "det.onnx":
            payload = b"x" * len(_PAYLOADS[name]) if bad_kind == "sha_mismatch" else b"tiny"
            routes[f"{ocrops._HF_BASE}{spec.hf_path}"] = payload
            routes[f"{ocrops._MS_BASE}{spec.ms_path}"] = payload
        else:
            routes[f"{ocrops._HF_BASE}{spec.hf_path}"] = _PAYLOADS[name]
    monkeypatch.setattr("urllib.request.urlopen", _http_router(routes, []))

    with pytest.raises(OcrError):
        resolve_ocr_model_dir("ch", None)
    cache_dir = tmp_path / "cache" / "test_mobile_ch"
    assert not (cache_dir / "det.onnx").exists()  # corrupt artifact never cached
    assert not list(cache_dir.glob("*.part"))  # partial download cleaned up


def test_corrupt_cached_file_and_stale_part_redownload(monkeypatch, tmp_path, small_registry):
    cache_dir = tmp_path / "cache" / "test_mobile_ch"
    cache_dir.mkdir(parents=True)
    (cache_dir / "det.onnx").write_bytes(b"corrupt-stale-cache")
    (cache_dir / "det.onnx.part").write_bytes(b"interrupted-leftover")
    routes = {
        f"{ocrops._HF_BASE}{spec.hf_path}": _PAYLOADS[name]
        for name, spec in small_registry.files.items()
    }
    monkeypatch.setattr(ocrops, "default_ocr_cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr("urllib.request.urlopen", _http_router(routes, []))

    paths = resolve_ocr_model_dir("ch", None)
    assert paths.det.read_bytes() == _PAYLOADS["det.onnx"]
    assert not list(cache_dir.glob("*.part"))


def test_en_group_uses_en_rec_and_dict(tmp_path, monkeypatch, small_registry):
    calls: list[str] = []
    monkeypatch.setattr(ocrops, "default_ocr_cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _http_router(
            {f"{ocrops._MS_BASE}ms/{name}": data for name, data in _PAYLOADS.items()},
            calls,
        ),
    )
    paths = resolve_ocr_model_dir("en", None)
    assert paths.model_id == "test_mobile_en"
    assert paths.det.read_bytes() == _PAYLOADS["det.onnx"]
    assert all(url.startswith(ocrops._MS_BASE) for url in calls)


# --- OcrEngine with mocked InferenceSession ------------------------------------


def _logits_from_indices(indices: list[int], vocab: int, prob: float = 0.95) -> np.ndarray:
    out = np.full((1, len(indices), vocab), (1.0 - prob) / (vocab - 1), dtype=np.float32)
    for t, idx in enumerate(indices):
        out[0, t, idx] = prob
    return out


class _FakeSession:
    """Records constructor args + feeds and serves queued/callable outputs."""

    sessions: list[_FakeSession] = []
    handlers: dict[str, object] = {}
    fail_on_load: Exception | None = None

    def __init__(self, path: str, sess_options=None, providers=None):
        if _FakeSession.fail_on_load is not None:
            raise _FakeSession.fail_on_load
        self.path = Path(path)
        self.sess_options = sess_options
        self.providers = providers
        self.feeds: list[np.ndarray] = []
        _FakeSession.sessions.append(self)

    def run(self, _output_names, feed):
        tensor = feed["x"]
        self.feeds.append(tensor)
        handler = _FakeSession.handlers[self.path.name]
        return [handler(tensor) if callable(handler) else handler]


@pytest.fixture
def fake_ort(monkeypatch):
    _FakeSession.sessions = []
    _FakeSession.handlers = {
        "det.onnx": np.zeros((1, 1, 32, 32), dtype=np.float32),
        "cls.onnx": np.array([[0.99, 0.01]], dtype=np.float32),
        # H e l (blank) l o (space) 世 (blank) 界 -> adjacent repeats collapse,
        # blank-separated double 'l' stays two chars.
        "rec.onnx": _logits_from_indices([0, 1, 1, 0, 2, 2, 3, 0, 3, 0, 4, 4, 7, 5, 0, 6], vocab=8),
    }
    _FakeSession.fail_on_load = None
    monkeypatch.setattr("onnxruntime.InferenceSession", _FakeSession)
    yield _FakeSession
    _FakeSession.fail_on_load = None


def _session_for(fake_ort, name: str) -> _FakeSession:
    return next(s for s in fake_ort.sessions if s.path.name == name)


def test_engine_uses_cpu_provider_and_caps_threads(fake_ort, tmp_path):
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))
    assert engine._det.providers == ["CPUExecutionProvider"]
    expected_threads = min(4, os.cpu_count() or 1)
    for sess in fake_ort.sessions:
        assert sess.sess_options.intra_op_num_threads == expected_threads
        assert sess.providers == ["CPUExecutionProvider"]


def test_engine_detects_boxes_in_reading_order_and_maps_original_coords(fake_ort, tmp_path):
    # 1920x1200 image -> det input is downscaled to 960x608 (multiple of 32).
    # Two text blocks: bottom-right and top-left -> reading order is top-left first.
    def _det_output(x: np.ndarray) -> np.ndarray:
        det_h, det_w = x.shape[2], x.shape[3]
        prob = np.zeros((1, 1, det_h, det_w), dtype=np.float32)
        prob[:, :, det_h // 2 : det_h // 2 + 24, det_w // 2 : det_w // 2 + 120] = 0.95
        prob[:, :, det_h // 5 : det_h // 5 + 24, det_w // 6 : det_w // 6 + 120] = 0.90
        return prob

    _FakeSession.handlers["det.onnx"] = _det_output
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))
    img = Image.new("RGB", (1920, 1200), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((350, 250, 900, 330), fill="black")
    draw.rectangle((1000, 650, 1600, 750), fill="black")

    boxes = engine.recognize(img)
    assert len(boxes) == 2
    first, second = boxes
    assert isinstance(first, TextBox) and len(first.points) == 4
    assert first.text == "Hello 世界"  # CTC: repeats collapsed, blank=0, space=last idx
    assert first.score == pytest.approx(0.95)
    # top-left block x: 160..280 det px -> ~320..560 orig px; bottom-right >= 960 orig px
    assert first.points[0][1] < 350 and 200 <= first.points[0][0] <= 500
    assert second.points[0][1] > 550 and second.points[0][0] >= 850
    for box in boxes:
        for x, y in box.points:
            assert 0 <= x <= img.width and 0 <= y <= img.height


def _single_box_det():
    def _det_output(x: np.ndarray) -> np.ndarray:
        prob = np.zeros((1, 1, x.shape[2], x.shape[3]), dtype=np.float32)
        prob[:, :, 10:30, 10:70] = 0.95
        return prob

    return _det_output


def test_engine_arbitrates_orientation_and_keeps_upright_text_despite_cls_flip(fake_ort, tmp_path):
    # High-frequency asymmetric crop so a 180 deg flip changes the tensor.
    ramp = np.broadcast_to(np.arange(80, dtype=np.uint8) * 3, (40, 80))
    img = Image.fromarray(np.repeat(ramp[:, :, None], 3, axis=2))
    _FakeSession.handlers["det.onnx"] = _single_box_det()
    # cls reports upside-down with high confidence, but the upright transcript
    # is strong and the rotated one is empty -> arbitration keeps upright text.
    _FakeSession.handlers["cls.onnx"] = np.array([[0.01, 0.99]], dtype=np.float32)
    outputs = iter(
        [
            _logits_from_indices([1, 2, 3], vocab=8, prob=0.95),
            _logits_from_indices([0], vocab=8, prob=0.99),
        ]
    )
    _FakeSession.handlers["rec.onnx"] = lambda _tensor: next(outputs)
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))

    boxes = engine.recognize(img)

    assert len(boxes) == 1
    assert boxes[0].text == "Hel"
    assert boxes[0].score == pytest.approx(0.95)
    assert len(_session_for(fake_ort, "rec.onnx").feeds) == 2


def test_engine_arbitrates_orientation_and_uses_rotated_text_when_better(fake_ort, tmp_path):
    ramp = np.broadcast_to(np.arange(80, dtype=np.uint8) * 3, (40, 80))
    img = Image.fromarray(np.repeat(ramp[:, :, None], 3, axis=2))
    _FakeSession.handlers["det.onnx"] = _single_box_det()
    # cls reports upright, but only the 180 deg rotated crop yields text.
    _FakeSession.handlers["cls.onnx"] = np.array([[0.99, 0.01]], dtype=np.float32)
    outputs = iter(
        [
            _logits_from_indices([0], vocab=8, prob=0.99),
            _logits_from_indices([1, 2, 3], vocab=8, prob=0.95),
        ]
    )
    _FakeSession.handlers["rec.onnx"] = lambda _tensor: next(outputs)
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))

    boxes = engine.recognize(img)

    assert len(boxes) == 1
    assert boxes[0].text == "Hel"
    assert boxes[0].score == pytest.approx(0.95)
    feeds = _session_for(fake_ort, "rec.onnx").feeds
    assert len(feeds) == 2
    assert np.allclose(feeds[1][0, :, ::-1, ::-1], feeds[0][0])


def test_punctuation_width_unification_is_conservative():
    assert ocrops._unify_punctuation_width("A(1); 2:3? 4!") == "A（1）； 2：3？ 4！"
    # Chinese sentence punctuation and ASCII comma/period (decimals, numbering,
    # thousands separators) are deliberately untouched.
    assert ocrops._unify_punctuation_width("1,000.5。中文，顿号、") == "1,000.5。中文，顿号、"
    assert ocrops._unify_punctuation_width("3．5．") == "3.5."


def test_engine_unifies_punctuation_width_after_recognition(fake_ort, tmp_path):
    lang_chars = "A\n(\n)\n;\n?\n!\n．\n。\n，\n、\n"
    ramp = np.broadcast_to(np.arange(80, dtype=np.uint8) * 3, (40, 80))
    img = Image.fromarray(np.repeat(ramp[:, :, None], 3, axis=2))
    _FakeSession.handlers["det.onnx"] = _single_box_det()
    _FakeSession.handlers["cls.onnx"] = np.array([[0.99, 0.01]], dtype=np.float32)
    outputs = iter(
        [
            _logits_from_indices(list(range(1, 11)), vocab=12, prob=0.95),
            _logits_from_indices([0], vocab=12, prob=0.99),
        ]
    )
    _FakeSession.handlers["rec.onnx"] = lambda _tensor: next(outputs)
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path, lang_chars)))

    boxes = engine.recognize(img)

    assert [box.text for box in boxes] == ["A（）；？！.。，、"]


def test_engine_empty_and_low_confidence_return_empty_list(fake_ort, tmp_path):
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))
    img = Image.new("RGB", (300, 200), (240, 240, 240))

    # 1. Solid-color / blank det map -> no boxes, cls/rec never invoked.
    assert engine.recognize(img) == []
    assert _session_for(fake_ort, "cls.onnx").feeds == []
    assert _session_for(fake_ort, "rec.onnx").feeds == []

    # 2. Tiny degenerate image -> immediate empty result.
    assert engine.recognize(Image.new("RGB", (1, 1))) == []

    def _det_output(x: np.ndarray) -> np.ndarray:
        prob = np.zeros((1, 1, x.shape[2], x.shape[3]), dtype=np.float32)
        prob[:, :, 10:30, 10:70] = 0.95
        return prob

    _FakeSession.handlers["det.onnx"] = _det_output
    # 3. Low rec confidence (< 0.5) -> filtered out.
    _FakeSession.handlers["rec.onnx"] = _logits_from_indices([1, 1, 2, 3, 4], vocab=8, prob=0.3)
    assert engine.recognize(img) == []

    # 4. Low det confidence (< box_thresh 0.5) -> filtered before cls/rec.
    def _weak_det(x: np.ndarray) -> np.ndarray:
        prob = np.zeros((1, 1, x.shape[2], x.shape[3]), dtype=np.float32)
        prob[:, :, 10:30, 10:70] = 0.35
        return prob

    _FakeSession.handlers["det.onnx"] = _weak_det
    _FakeSession.handlers["rec.onnx"] = _logits_from_indices([1, 2, 3, 4], vocab=8)
    assert engine.recognize(img) == []


def test_engine_wraps_load_and_runtime_errors_as_ocr_error(fake_ort, tmp_path):
    _FakeSession.fail_on_load = RuntimeError("invalid ONNX protobuf")
    with pytest.raises(OcrError, match="模型加载失败"):
        OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))

    _FakeSession.fail_on_load = None
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))

    def _boom(_x):
        raise RuntimeError("CUDA/CPU kernel exploded")

    _FakeSession.handlers["det.onnx"] = _boom
    with pytest.raises(OcrError, match="推理异常"):
        engine.recognize(Image.new("RGB", (100, 80), "white"))


# --- get_ocr_engine singleton + run_ocr ---------------------------------------


def test_get_ocr_engine_caches_singleton_per_lang_and_dir(fake_ort, tmp_path):
    dir_a = _offline_dir(tmp_path / "a")
    dir_b = _offline_dir(tmp_path / "b")
    engine1 = get_ocr_engine("ch", dir_a)
    engine2 = get_ocr_engine("ch", dir_a / ".." / dir_a.name)  # equivalent resolved path
    engine3 = get_ocr_engine("ch", dir_b)
    assert engine1 is engine2
    assert engine3 is not engine1
    assert len(fake_ort.sessions) == 6  # 3 sessions per engine, no per-image reload

    _FakeSession.handlers["det.onnx"] = np.zeros((1, 1, 32, 32), dtype=np.float32)
    assert run_ocr(Image.new("RGB", (64, 48), "white"), "ch", dir_a) == []
    assert len(fake_ort.sessions) == 6  # run_ocr reuses the cached singleton


# --- edge branches -------------------------------------------------------------


def test_cache_dir_windows_without_localappdata(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert default_ocr_cache_dir() == tmp_path / "AppData" / "Local" / "imgconv" / "models" / "ocr"


def test_unwritable_cache_root_raises_ocr_error(monkeypatch, tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    monkeypatch.setattr(ocrops, "default_ocr_cache_dir", lambda: blocker / "cache")
    with pytest.raises(OcrError, match="缓存目录"):
        resolve_ocr_model_dir("ch", None)


def test_vertical_strip_and_3d_det_output(fake_ort, tmp_path):
    # Tall narrow strip (h > 1.5*w) triggers the vertical-to-horizontal rotation.
    def _det_output(x: np.ndarray) -> np.ndarray:
        prob = np.zeros((1, x.shape[2], x.shape[3]), dtype=np.float32)  # 3-D output
        prob[:, 5:65, 10:18] = 0.95
        return prob

    _FakeSession.handlers["det.onnx"] = _det_output
    img = Image.new("RGB", (80, 120), "white")
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))
    boxes = engine.recognize(img)
    assert len(boxes) == 1
    assert boxes[0].text == "Hello 世界"


# --- PaddlePaddle ONNX coarse orientation (det geometry + cls flip) ----------


def _det_rects(rects: list[tuple[float, float, float, float]]):
    """Fake det handler marking fractional ``(top, left, bottom, right)`` rects."""

    def _handler(x: np.ndarray) -> np.ndarray:
        prob = np.zeros((1, 1, x.shape[2], x.shape[3]), dtype=np.float32)
        height, width = x.shape[2], x.shape[3]
        for top, left, bottom, right in rects:
            prob[
                :,
                :,
                int(top * height) : int(bottom * height),
                int(left * width) : int(right * width),
            ] = 0.95
        return prob

    return _handler


@pytest.mark.parametrize(
    ("rect", "cls_output", "expected_angle"),
    [
        ((0.1, 0.1, 0.2, 0.8), [[0.99, 0.01]], 0),
        ((0.1, 0.1, 0.2, 0.8), [[0.01, 0.99]], 180),
        ((0.1, 0.2, 0.8, 0.28), [[0.99, 0.01]], 270),
        ((0.1, 0.2, 0.8, 0.28), [[0.01, 0.99]], 90),
    ],
)
def test_engine_detect_orientation_maps_box_axis_and_cls_flip(
    fake_ort, tmp_path, rect, cls_output, expected_angle
):
    _FakeSession.handlers["det.onnx"] = _det_rects([rect])
    _FakeSession.handlers["cls.onnx"] = np.array(cls_output, dtype=np.float32)
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))
    guess = engine.detect_orientation(Image.new("RGB", (200, 200), "white"))
    assert isinstance(guess, OrientationGuess)
    assert guess.angle == expected_angle
    assert guess.boxes == 1
    assert guess.confidence == pytest.approx(0.99)


def test_engine_detect_orientation_returns_none_without_text_or_valid_boxes(fake_ort, tmp_path):
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))
    blank = Image.new("RGB", (300, 200), (240, 240, 240))
    assert engine.detect_orientation(blank) is None
    assert _session_for(fake_ort, "cls.onnx").feeds == []
    assert engine.detect_orientation(Image.new("RGB", (1, 1))) is None


def test_engine_detect_orientation_weights_boxes_and_rejects_low_confidence(fake_ort, tmp_path):
    rects = [(0.1, 0.1, 0.2, 0.6), (0.5, 0.1, 0.6, 0.6)]
    _FakeSession.handlers["det.onnx"] = _det_rects(rects)
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))
    img = Image.new("RGB", (200, 200), "white")

    # Two agreeing boxes -> both contribute to the count/confidence.
    _FakeSession.handlers["cls.onnx"] = np.array([[0.8, 0.2]], dtype=np.float32)
    guess = engine.detect_orientation(img)
    assert guess is not None
    assert (guess.angle, guess.boxes) == (0, 2)
    assert guess.confidence == pytest.approx(0.8)

    # Conflicting boxes split the vote 50/50 -> below the confidence floor.
    outputs = iter(
        [np.array([[0.8, 0.2]], dtype=np.float32), np.array([[0.2, 0.8]], dtype=np.float32)]
    )
    _FakeSession.handlers["cls.onnx"] = lambda _tensor: next(outputs)
    assert engine.detect_orientation(img) is None

    # One barely-confident box is still filtered by the minimum share.
    _FakeSession.handlers["det.onnx"] = _det_rects([rects[0]])
    _FakeSession.handlers["cls.onnx"] = np.array(
        [[ORIENTATION_MIN_CONFIDENCE - 0.05, 1.0 - ORIENTATION_MIN_CONFIDENCE + 0.05]],
        dtype=np.float32,
    )
    assert engine.detect_orientation(img) is None


def test_engine_detect_orientation_wraps_runtime_errors_as_ocr_error(fake_ort, tmp_path):
    engine = OcrEngine(resolve_ocr_model_dir("ch", _offline_dir(tmp_path)))

    def _boom(_x):
        raise RuntimeError("orientation det exploded")

    _FakeSession.handlers["det.onnx"] = _boom
    with pytest.raises(OcrError, match="方向检测异常"):
        engine.detect_orientation(Image.new("RGB", (100, 80), "white"))
