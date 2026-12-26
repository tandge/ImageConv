"""OCR model management and ONNX inference engine (T-027, FR-16, ADR-21).

Locked to PP-OCRv4 mobile ONNX (never the server variants) executed on CPU
via ``onnxruntime>=1.17,<2.0``:

- :func:`default_ocr_cache_dir` / :func:`resolve_ocr_model_dir` -- per-user
  cache (``<cache_root>/<model_id>/``), ``.part`` streaming download +
  byte-count & SHA-256 verification + atomic ``os.replace``; an explicit
  ``model_dir`` is strictly offline (existence/non-empty check only, never
  silently falling back to the network).
- :class:`OcrEngine` -- one set of det/cls/rec ``InferenceSession``s per
  instance (``CPUExecutionProvider``, ``intra_op_num_threads`` capped at
  ``min(4, cpu_count)``) running DB detection -> 0/180 deg classification ->
  CRNN recognition + CTC greedy decoding; :meth:`OcrEngine.detect_orientation`
  reuses the same det geometry + cls flip to judge a page's coarse
  0/90/180/270 orientation for the FR-15 ``--orient auto`` step.  No text or
  low-confidence input returns ``[]`` / ``None`` without raising;
  model/inference failures raise :class:`~imgconv.core.errors.OcrError`
  (counted per-file by the caller).
- :func:`get_ocr_engine` -- process-wide singleton cache keyed by
  ``(ocr_lang, resolved_dir)`` so a batch never reloads the models per image.

``onnxruntime`` / ``numpy`` / ``cv2`` are imported lazily inside the engine
so importing this module (and running any non-OCR conversion) pays zero
native-runtime startup cost.  No model weights are embedded in the wheel.
"""

from __future__ import annotations

import hashlib
import math
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image

from imgconv.core.errors import OcrError, ParamError

if TYPE_CHECKING:
    import numpy as np

__all__ = [
    "TextBox",
    "OrientationGuess",
    "OcrModelPaths",
    "OcrEngine",
    "default_ocr_cache_dir",
    "resolve_ocr_model_dir",
    "get_ocr_engine",
    "run_ocr",
]

# --- locked model registry (ADR-21) ------------------------------------------

#: ModelScope RapidOCR release carrying every locked PP-OCRv4 mobile artifact.
_MODEL_REVISION = "v3.10.0"
#: HuggingFace SWHL/RapidOCR has no v3.10.0 tag; pin its immutable commit for
#: the artifacts it hosts (det / cls / ch rec) and verify SHA-256 on arrival.
_HF_COMMIT = "1cfba2e90fc938db55889873735088de210cc173"
_HF_BASE = f"https://huggingface.co/SWHL/RapidOCR/resolve/{_HF_COMMIT}/"
_MS_BASE = f"https://modelscope.cn/models/RapidAI/RapidOCR/resolve/{_MODEL_REVISION}/"

_USER_AGENT = "imgconv/1.4.0 (+https://github.com/tandge/ImageConv)"
_DOWNLOAD_TIMEOUT = 60.0
_CHUNK_SIZE = 64 * 1024

# --- detection / classification / recognition tuning -------------------------
_DET_LIMIT_SIDE = 960
_DET_THRESH = 0.3
_DET_BOX_THRESH = 0.5
_DET_UNCLIP_RATIO = 1.5
_DET_MIN_SIDE = 3.0
_DET_MIN_AREA = 4.0
_READING_ORDER_BUCKET = 10.0
_CLS_HEIGHT = 48
_CLS_WIDTH = 192
#: A detected box taller than this multiple of its width is a vertical text
#: line (the same aspect rule ``_perspective_crop`` rotates clockwise).
_VERTICAL_CROP_ASPECT = 1.5
#: Minimum confidence the winning 90-degree orientation must reach before
#: ``detect_orientation`` trusts it (winning vote / total box det score,
#: which folds in box agreement and the cls model's flip confidence).
ORIENTATION_MIN_CONFIDENCE = 0.6
_REC_HEIGHT = 48
_REC_MIN_WIDTH = 48
_REC_MAX_WIDTH = 1280
_MIN_REC_SCORE = 0.5

#: Conservative OCR punctuation-width unification (post-recognition).  ASCII
#: brackets/semicolon/colon/question/exclamation are unified to the Chinese
#: full-width forms and the full-width full stop ``．`` to ASCII ``.`` (used
#: in numbering/decimals).  Chinese punctuation ``。`` / ``，`` / ``、`` is
#: deliberately left untouched: its ASCII counterparts carry different
#: meaning (decimal point, thousands separator, English prose).
_PUNCT_WIDTH_TRANSLATION = str.maketrans(
    {
        "(": "（",
        ")": "）",
        ";": "；",
        ":": "：",
        "?": "？",
        "!": "！",
        "．": ".",
    }
)


def _unify_punctuation_width(text: str) -> str:
    """Conservatively unify half-/full-width OCR punctuation to Chinese style.

    Only unambiguous width variants are mapped: ASCII ``() ; : ? !`` become
    the Chinese full-width forms and the full-width full stop ``．`` becomes
    ASCII ``.``.  ``。`` / ``，`` / ``、`` and ASCII ``.`` / ``,`` are left
    unchanged so Chinese sentence punctuation and decimal/thousands/numbering
    contexts keep their meaning.
    """
    return text.translate(_PUNCT_WIDTH_TRANSLATION)


#: Process-wide singleton cache: (ocr_lang, resolved_dir) -> OcrEngine.
_ENGINE_CACHE: dict[tuple[str, Path], OcrEngine] = {}


@dataclass(frozen=True)
class TextBox:
    """One recognised text region on the final output raster.

    ``points`` holds the 4 corners ``(x, y)`` in final raster pixel
    coordinates, ordered top-left, top-right, bottom-right, bottom-left.
    """

    points: tuple[tuple[float, float], ...]
    text: str
    score: float


@dataclass(frozen=True)
class OrientationGuess:
    """Coarse page orientation judged from OCR text boxes.

    ``angle`` is the counter-clockwise correction in ``{0, 90, 180, 270}``
    that turns the image upright; ``confidence`` is the winning angle's
    det-weighted cls-confidence share in ``[0, 1]``; ``boxes`` is the
    number of detected text regions that contributed a vote.
    """

    angle: int
    confidence: float
    boxes: int


@dataclass(frozen=True)
class OcrModelPaths:
    """Local paths to the det / cls / rec ONNX models and the character dict."""

    det: Path
    cls: Path
    rec: Path
    dict: Path
    model_id: str


@dataclass(frozen=True)
class _ModelSpec:
    size: int
    sha256: str
    hf_path: str | None  # None = not hosted on SWHL/RapidOCR (ModelScope only)
    ms_path: str


@dataclass(frozen=True)
class _ModelGroup:
    model_id: str
    files: dict[str, _ModelSpec]


def _ch_det() -> _ModelSpec:
    return _ModelSpec(
        size=4_745_517,
        sha256="d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9",
        hf_path="PP-OCRv4/ch_PP-OCRv4_det_infer.onnx",
        ms_path="onnx/PP-OCRv4/det/ch_PP-OCRv4_det_mobile.onnx",
    )


def _ch_cls() -> _ModelSpec:
    return _ModelSpec(
        size=585_532,
        sha256="e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
        hf_path="PP-OCRv1/ch_ppocr_mobile_v2.0_cls_infer.onnx",
        ms_path="onnx/PP-OCRv4/cls/ch_ppocr_mobile_v2.0_cls_mobile.onnx",
    )


#: Upstream dictionaries / rec exports (ModelScope RapidOCR v3.10.0).
#: ch dict = paddle/PP-OCRv4/rec/ch_PP-OCRv4_rec_mobile/ppocr_keys_v1.txt (26,249 B).
#: en rec  = onnx/PP-OCRv4/rec/en_PP-OCRv4_rec_mobile.onnx (7,653,044 B).
#: en dict = paddle/PP-OCRv4/rec/en_PP-OCRv4_rec_mobile/en_dict.txt (190 B).
_REGISTRY: dict[str, _ModelGroup] = {
    "ch": _ModelGroup(
        model_id="ppocrv4_mobile_ch",
        files={
            "det.onnx": _ch_det(),
            "cls.onnx": _ch_cls(),
            "rec.onnx": _ModelSpec(
                size=10_857_958,
                sha256="48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b",
                hf_path="PP-OCRv4/ch_PP-OCRv4_rec_infer.onnx",
                ms_path="onnx/PP-OCRv4/rec/ch_PP-OCRv4_rec_mobile.onnx",
            ),
            "dict.txt": _ModelSpec(
                size=26_249,
                sha256="28b2362ad4ab2dc38769aa72feb535e3a9ddb3fd2a7585a05920e6393b1dc7f7",
                hf_path=None,
                ms_path="paddle/PP-OCRv4/rec/ch_PP-OCRv4_rec_mobile/ppocr_keys_v1.txt",
            ),
        },
    ),
    "en": _ModelGroup(
        model_id="ppocrv4_mobile_en",
        files={
            "det.onnx": _ch_det(),
            "cls.onnx": _ch_cls(),
            "rec.onnx": _ModelSpec(
                size=7_653_044,
                sha256="e8770c967605983d1570cdf5352041dfb68fa0c21664f49f47b155abd3e0e318",
                hf_path=None,
                ms_path="onnx/PP-OCRv4/rec/en_PP-OCRv4_rec_mobile.onnx",
            ),
            "dict.txt": _ModelSpec(
                size=190,
                sha256="5662df9d2d03f0e8ca0d3b0649d6acbab904b6a14b3d3521463c71c37c668ce3",
                hf_path=None,
                ms_path="paddle/PP-OCRv4/rec/en_PP-OCRv4_rec_mobile/en_dict.txt",
            ),
        },
    ),
}


def _model_urls(spec: _ModelSpec) -> list[str]:
    urls = [f"{_HF_BASE}{spec.hf_path}"] if spec.hf_path else []
    urls.append(f"{_MS_BASE}{spec.ms_path}")
    return urls


# --- cache directory & model resolution ---------------------------------------


def default_ocr_cache_dir() -> Path:
    """Per-user OCR model cache root (pure stdlib, ARCHITECTURE.md section 4).

    Windows: ``%LOCALAPPDATA%\\imgconv\\models\\ocr``;
    macOS: ``~/Library/Caches/imgconv/models/ocr``;
    Linux: ``$XDG_CACHE_HOME/imgconv/models/ocr`` (fallback ``~/.cache/...``).
    """
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "imgconv" / "models" / "ocr"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "imgconv" / "models" / "ocr"
    xdg = os.environ.get("XDG_CACHE_HOME")
    root = Path(xdg) if xdg else Path.home() / ".cache"
    return root / "imgconv" / "models" / "ocr"


def _sha256_of(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            while chunk := fh.read(_CHUNK_SIZE):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _cache_valid(path: Path, spec: _ModelSpec) -> bool:
    try:
        if not path.is_file() or path.stat().st_size != spec.size:
            return False
    except OSError:
        return False
    return _sha256_of(path) == spec.sha256


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _download_verified(spec: _ModelSpec, dest: Path) -> None:
    """Stream-download *spec* to ``dest.part``, verify size+SHA-256, atomic replace.

    Every mirror failure removes the partial file before trying the next
    mirror; a failed verification never touches an existing *dest* and never
    leaves a half-written model behind in the cache.
    """
    part = dest.with_name(dest.name + ".part")
    last_error: Exception | None = None
    try:
        for url in _model_urls(spec):
            try:
                digest = hashlib.sha256()
                total = 0
                req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
                with (
                    urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT) as resp,
                    open(part, "wb") as fh,
                ):
                    while chunk := resp.read(_CHUNK_SIZE):
                        fh.write(chunk)
                        digest.update(chunk)
                        total += len(chunk)
                if total != spec.size:
                    raise OcrError(dest, f"下载字节数不符({total} != {spec.size})")
                if digest.hexdigest() != spec.sha256:
                    raise OcrError(dest, "SHA-256 校验不符")
                os.replace(part, dest)
                return
            except (OSError, urllib.error.URLError, OcrError) as exc:
                last_error = exc
                _remove_quietly(part)
    finally:
        _remove_quietly(part)
    raise OcrError(dest, f"模型下载失败({last_error})") from last_error


def resolve_ocr_model_dir(ocr_lang: str, model_dir: Path | None) -> OcrModelPaths:
    """Resolve the four OCR model files for *ocr_lang* (ADR-21).

    ``model_dir`` given: strictly offline -- verify ``det.onnx`` / ``cls.onnx``
    / ``rec.onnx`` / ``dict.txt`` exist and are non-empty, otherwise raise
    ``OcrError`` (never download).  ``model_dir=None``: check the per-user
    cache ``<cache_root>/<model_id>/`` and download/verify any missing or
    mismatched artifact from HuggingFace -> ModelScope.  Unknown language ->
    ``ParamError``.
    """
    group = _REGISTRY.get(ocr_lang)
    if group is None:
        raise ParamError(reason=f"不支持的 OCR 语言: {ocr_lang!r}(支持: ch/en)")

    if model_dir is not None:
        base = Path(model_dir)
        bad = []
        for name in ("det.onnx", "cls.onnx", "rec.onnx", "dict.txt"):
            candidate = base / name
            try:
                if not candidate.is_file() or candidate.stat().st_size <= 0:
                    bad.append(name)
            except OSError:
                bad.append(name)
        if bad:
            raise OcrError(base, f"离线模型目录缺少或为空: {', '.join(bad)}")
        return OcrModelPaths(
            det=base / "det.onnx",
            cls=base / "cls.onnx",
            rec=base / "rec.onnx",
            dict=base / "dict.txt",
            model_id=group.model_id,
        )

    target_dir = default_ocr_cache_dir() / group.model_id
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OcrError(target_dir, f"无法创建 OCR 模型缓存目录: {exc}") from exc

    resolved: dict[str, Path] = {}
    for name, spec in group.files.items():
        dest = target_dir / name
        if not _cache_valid(dest, spec):
            _download_verified(spec, dest)
        resolved[name] = dest
    return OcrModelPaths(
        det=resolved["det.onnx"],
        cls=resolved["cls.onnx"],
        rec=resolved["rec.onnx"],
        dict=resolved["dict.txt"],
        model_id=group.model_id,
    )


# --- ONNX det -> cls -> rec engine --------------------------------------------


def _normalise_crop(resized: np.ndarray) -> np.ndarray:
    import numpy as np

    tensor = (resized.astype(np.float32) / 255.0 - 0.5) / 0.5
    return np.ascontiguousarray(tensor.transpose(2, 0, 1)[None], dtype=np.float32)


def _order_points(pts: np.ndarray) -> tuple[tuple[float, float], ...]:
    """Order 4 corners top-left, top-right, bottom-right, bottom-left."""
    sums = pts.sum(axis=1)
    diffs = pts[:, 0] - pts[:, 1]
    ordered = (
        pts[int(sums.argmin())],
        pts[int(diffs.argmax())],
        pts[int(sums.argmax())],
        pts[int(diffs.argmin())],
    )
    return tuple((float(p[0]), float(p[1])) for p in ordered)


def _box_dimensions(points: tuple[tuple[float, float], ...]) -> tuple[int, int]:
    """Return the ``(width, height)`` of an ordered text-box quadrilateral."""
    import numpy as np

    pts = np.asarray(points, dtype=np.float32)
    tl, tr, br, bl = pts
    width = int(round(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl))))
    height = int(round(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr))))
    return width, height


def _perspective_crop(
    rgb: np.ndarray, points: tuple[tuple[float, float], ...]
) -> np.ndarray | None:
    """Warp a detected quadrilateral into an upright horizontal text strip."""
    import cv2
    import numpy as np

    pts = np.asarray(points, dtype=np.float32)
    crop_w, crop_h = _box_dimensions(points)
    if crop_w < 2 or crop_h < 2:
        return None
    dst = np.array(
        [[0, 0], [crop_w - 1, 0], [crop_w - 1, crop_h - 1], [0, crop_h - 1]],
        dtype=np.float32,
    )
    matrix = cv2.getPerspectiveTransform(pts, dst)
    crop = cv2.warpPerspective(
        rgb, matrix, (crop_w, crop_h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE
    )
    if crop_h > crop_w * _VERTICAL_CROP_ASPECT:  # vertical strip -> horizontal text line
        crop = cv2.rotate(crop, cv2.ROTATE_90_CLOCKWISE)
    return crop


class OcrEngine:
    """One reusable set of PP-OCRv4 mobile ONNX sessions (CPU, ADR-21)."""

    def __init__(self, models: OcrModelPaths) -> None:
        self.models = models
        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = min(4, os.cpu_count() or 1)
            opts.inter_op_num_threads = 1
            providers = ["CPUExecutionProvider"]
            self._det = ort.InferenceSession(
                str(models.det), sess_options=opts, providers=providers
            )
            self._cls = ort.InferenceSession(
                str(models.cls), sess_options=opts, providers=providers
            )
            self._rec = ort.InferenceSession(
                str(models.rec), sess_options=opts, providers=providers
            )
            lines = models.dict.read_text(encoding="utf-8-sig").splitlines()
        except Exception as exc:
            raise OcrError(models.det.parent, f"OCR 模型加载失败: {exc}") from exc
        # PP-OCRv4 CTC layout: index 0 = blank, 1..N = dict chars, N+1 = space.
        self._chars = ["blank", *[line for line in lines if line], " "]

    def _detect_prob(self, rgb: np.ndarray) -> np.ndarray:
        import cv2

        height, width = rgb.shape[:2]
        scale = min(1.0, _DET_LIMIT_SIDE / max(height, width))
        det_h = max(32, math.ceil(height * scale / 32) * 32)
        det_w = max(32, math.ceil(width * scale / 32) * 32)
        resized = cv2.resize(rgb, (det_w, det_h))
        tensor = _normalise_crop(resized)
        output = self._det.run(None, {"x": tensor})[0]
        return output[0, 0] if output.ndim == 4 else output[0]

    def _detect_boxes(
        self, prob: np.ndarray, orig_w: int, orig_h: int
    ) -> list[tuple[tuple[tuple[float, float], ...], float]]:
        import cv2
        import numpy as np

        det_h, det_w = prob.shape[:2]
        mask = (prob >= _DET_THRESH).astype(np.uint8)
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        scale_x, scale_y = orig_w / det_w, orig_h / det_h
        found: list[tuple[tuple[tuple[float, float], ...], float]] = []
        for contour in contours:
            if cv2.contourArea(contour) < _DET_MIN_AREA:
                continue
            rect = cv2.minAreaRect(contour)
            (cx, cy), (box_w, box_h), angle = rect
            if min(box_w, box_h) < _DET_MIN_SIDE:
                continue
            bx, by, bw_roi, bh_roi = cv2.boundingRect(contour)
            roi_mask = np.zeros((bh_roi, bw_roi), dtype=np.uint8)
            cv2.drawContours(roi_mask, [contour - [bx, by]], -1, 1, thickness=-1)
            roi_prob = prob[by : by + bh_roi, bx : bx + bw_roi]
            score = float(roi_prob[roi_mask == 1].mean())
            if score < _DET_BOX_THRESH:
                continue
            # Constant-distance unclip (PaddleOCR DB offset = area * ratio / perimeter)
            # on the min-area rectangle -- no pyclipper/shapely dependency, and a
            # long thin line gets a small uniform margin instead of a huge 1.5x jump.
            perimeter = 2.0 * (box_w + box_h)
            offset = (box_w * box_h * _DET_UNCLIP_RATIO) / perimeter if perimeter > 0 else 0.0
            corners = cv2.boxPoints(((cx, cy), (box_w + 2.0 * offset, box_h + 2.0 * offset), angle))
            corners[:, 0] = np.clip(corners[:, 0], 0, det_w - 1) * scale_x
            corners[:, 1] = np.clip(corners[:, 1], 0, det_h - 1) * scale_y
            found.append((_order_points(corners), score))
        found.sort(
            key=lambda item: (
                round(item[0][0][1] / _READING_ORDER_BUCKET),
                item[0][0][0],
            )
        )
        return found

    def _classify_crop(self, crop: np.ndarray) -> tuple[bool, float]:
        """Return ``(upside_down, confidence)`` for one horizontal text crop."""
        import cv2
        import numpy as np

        resized = cv2.resize(crop, (_CLS_WIDTH, _CLS_HEIGHT))
        output = self._cls.run(None, {"x": _normalise_crop(resized)})[0]
        scores = np.asarray(output, dtype=np.float64).reshape(-1)
        if scores.size < 2 or not np.isfinite(scores).all():
            return False, 0.0
        if scores.min() < 0.0 or abs(float(scores.sum()) - 1.0) > 1e-3:
            # Some cls exports expose logits; both forms share the argmax.
            scores = np.exp(scores - scores.max())
            scores = scores / scores.sum()
        total = float(scores.sum())
        if total <= 0.0:
            return False, 0.0
        winner = int(scores.argmax())
        return winner == 1, float(scores[winner] / total)

    @staticmethod
    def _recognition_quality(text: str, score: float) -> tuple[int, float, float]:
        """Rank one orientation's recognition result (non-empty, support, score)."""
        stripped = text.strip()
        return (0 if not stripped else 1, len(stripped) * score, score)

    def _recognize_best_orientation(self, crop: np.ndarray) -> tuple[str, float]:
        """Bidirectional arbitration: recognise *crop* upright and rotated 180
        degrees, keep the higher-quality result.

        The per-crop ``cls`` classifier is only a weak hint -- long/faint lines
        can be misclassified as upside-down with moderate or high confidence,
        and rotating a correct crop yields an empty/low-score transcript.  The
        recognition output itself therefore decides the orientation.
        """
        import cv2

        upright_text, upright_score = self._recognize_crop(crop)
        rotated_text, rotated_score = self._recognize_crop(cv2.rotate(crop, cv2.ROTATE_180))
        if self._recognition_quality(rotated_text, rotated_score) > self._recognition_quality(
            upright_text, upright_score
        ):
            return rotated_text, rotated_score
        return upright_text, upright_score

    def detect_orientation(self, img: Image.Image) -> OrientationGuess | None:
        """Judge the page's coarse 0/90/180/270 orientation with det + cls.

        Text-box geometry supplies the axis: horizontal boxes mean 0/180,
        vertical boxes mean 90/270 (``_perspective_crop`` rotates vertical
        strips clockwise, so its cls result swaps the 90/270 correction).
        The cls model supplies the flip (upright vs. 180 deg upside down)
        for every box; each box votes with ``det_score * cls_confidence``
        and confidence is the winning vote over the total box det score
        (so both box disagreement and low cls confidence lower it); it
        must reach :data:`ORIENTATION_MIN_CONFIDENCE`.

        Returns ``None`` when no text boxes are found or the vote is too
        uncertain (never raises for empty pages).  Model / ONNX runtime
        failures raise :class:`OcrError` like :meth:`recognize`.
        """
        import numpy as np

        if img.width < 2 or img.height < 2:
            return None
        try:
            rgb = np.asarray(img.convert("RGB"), dtype=np.uint8)
            prob = self._detect_prob(rgb)
            boxes = self._detect_boxes(prob, img.width, img.height)
            votes = {0: 0.0, 90: 0.0, 180: 0.0, 270: 0.0}
            vote_total = 0.0
            counted = 0
            for points, det_score in boxes:
                crop_w, crop_h = _box_dimensions(points)
                crop = _perspective_crop(rgb, points)
                if crop is None or crop.size == 0:
                    continue
                upside_down, cls_conf = self._classify_crop(crop)
                if cls_conf <= 0.0:
                    continue
                vertical = crop_h > crop_w * _VERTICAL_CROP_ASPECT
                if vertical:
                    angle = 90 if upside_down else 270
                else:
                    angle = 180 if upside_down else 0
                votes[angle] += float(det_score) * cls_conf
                vote_total += float(det_score)
                counted += 1
            if counted == 0 or vote_total <= 0.0:
                return None
            angle = max(votes, key=lambda key: votes[key])
            confidence = votes[angle] / vote_total
            if confidence < ORIENTATION_MIN_CONFIDENCE:
                return None
            return OrientationGuess(angle=angle, confidence=confidence, boxes=counted)
        except OcrError:
            raise
        except Exception as exc:
            raise OcrError(self.models.det.parent, f"OCR 方向检测异常: {exc}") from exc

    def _ctc_decode(self, logits: np.ndarray) -> tuple[str, float]:
        indices = logits.argmax(axis=-1)
        probs = logits.max(axis=-1)
        chars: list[str] = []
        scores: list[float] = []
        prev = -1
        for idx, prob in zip(indices.tolist(), probs.tolist()):
            if idx != 0 and idx != prev and 0 <= idx < len(self._chars):
                chars.append(self._chars[idx])
                scores.append(float(prob))
            prev = idx
        return "".join(chars), (sum(scores) / len(scores) if scores else 0.0)

    def _recognize_crop(self, crop: np.ndarray) -> tuple[str, float]:
        import cv2

        crop_h, crop_w = crop.shape[:2]
        # Dynamic width (32-px steps, capped at 1280) keeps long lines sharp.
        target_w = min(
            _REC_MAX_WIDTH,
            max(_REC_MIN_WIDTH, math.ceil(crop_w * _REC_HEIGHT / crop_h / 32) * 32),
        )
        resized = cv2.resize(crop, (target_w, _REC_HEIGHT))
        tensor = _normalise_crop(resized)
        output = self._rec.run(None, {"x": tensor})[0]
        if output.ndim == 3:
            output = output[0]
        return self._ctc_decode(output)

    def recognize(self, img: Image.Image) -> list[TextBox]:
        """Run det -> rec (bidirectional orientation arbitration) on *img*.

        Recognised text gets one conservative punctuation-width pass before
        being returned.  Empty pages or boxes below the confidence threshold
        return ``[]`` (never raise).  Model / ONNX runtime failures raise
        ``OcrError``.
        """
        import numpy as np

        if img.width < 2 or img.height < 2:
            return []
        try:
            rgb = np.asarray(img.convert("RGB"), dtype=np.uint8)
            prob = self._detect_prob(rgb)
            boxes = self._detect_boxes(prob, img.width, img.height)
            crops: list[tuple[tuple[tuple[float, float], ...], np.ndarray]] = []
            for points, _det_score in boxes:
                crop = _perspective_crop(rgb, points)
                if crop is not None and crop.size:
                    crops.append((points, crop))
            if not crops:
                return []
            results: list[TextBox] = []
            for points, crop in crops:
                text, score = self._recognize_best_orientation(crop)
                text = _unify_punctuation_width(text.strip())
                if text and score >= _MIN_REC_SCORE:
                    results.append(TextBox(points=points, text=text, score=score))
            return results
        except OcrError:
            raise
        except Exception as exc:
            raise OcrError(self.models.det.parent, f"OCR 推理异常: {exc}") from exc


def get_ocr_engine(ocr_lang: str, model_dir: Path | None = None) -> OcrEngine:
    """Return the process-wide cached :class:`OcrEngine` for *(ocr_lang, dir)*."""
    paths = resolve_ocr_model_dir(ocr_lang, model_dir)
    key = (ocr_lang, paths.det.parent.resolve())
    engine = _ENGINE_CACHE.get(key)
    if engine is None:
        engine = OcrEngine(paths)
        _ENGINE_CACHE[key] = engine
    return engine


def run_ocr(img: Image.Image, ocr_lang: str = "ch", model_dir: Path | None = None) -> list[TextBox]:
    """One-shot convenience wrapper: cached engine + :meth:`OcrEngine.recognize`."""
    return get_ocr_engine(ocr_lang, model_dir).recognize(img)
