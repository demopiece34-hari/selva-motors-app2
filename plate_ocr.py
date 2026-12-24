"""Local Indian plate detection + custom-trained CRNN-CTC recognition.

The detector is a pinned Apache-2.0 ONNX plate-localization model. The recognizer
is SELVA's own CRNN-CTC model trained from manually verified registration-number
labels. OCR never uses image similarity, fuzzy matching, or guessed character
substitutions to authorize a plate.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import urllib.request
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

LOGGER = logging.getLogger(__name__)
MODEL_DIR = Path(__file__).resolve().parent / "ocr_training" / "models"
RECOGNIZER_PATH = MODEL_DIR / "plate_crnn.onnx"
RECOGNIZER_INFO_PATH = MODEL_DIR / "model_info.json"
MAX_IMAGE_BYTES = 8 * 1024 * 1024

# TinyLens detector, immutable Hugging Face revision and SHA-256 from its model file.
# The model weights/code are Apache-2.0; the card reports limitations on very small
# and distant plates. It localizes plates only; it does not recognize characters.
DETECTOR_REPO = "tinylens/license-plate-detector-small"
DETECTOR_REVISION = "1b6f82f"
DETECTOR_URL = (
    "https://huggingface.co/tinylens/license-plate-detector-small/resolve/"
    f"{DETECTOR_REVISION}/onnx/model_quantized.onnx"
)
DETECTOR_SHA256 = "ff35cd3fc3373a4e93f02e7b352830befceaa20629c1718dca0bf3fb3039b9a2"
DETECTOR_PATH = Path(os.environ.get(
    "SELVA_PLATE_DETECTOR_PATH",
    str(Path.home() / ".cache" / "selva_motors" / "plate_detector_tinylens_int8.onnx"),
))
DETECTOR_SCORE_THRESHOLD = 0.40

_download_lock = threading.Lock()


class PlateModelUnavailable(RuntimeError):
    """Required detector or production-validated recognizer is unavailable."""


class PlateImageInvalid(ValueError):
    """The uploaded photo cannot be safely processed as a plate image."""


def normalize_registration_number(value: Any) -> str:
    """Normalize harmless formatting only; never substitute similar characters."""
    import re
    return re.sub(r"[\s-]+", "", str(value or "")).upper()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ensure_detector_file() -> Path:
    """Download the pinned detector once, verify SHA-256, then atomically publish."""
    if DETECTOR_PATH.is_file() and _sha256_file(DETECTOR_PATH) == DETECTOR_SHA256:
        return DETECTOR_PATH
    with _download_lock:
        if DETECTOR_PATH.is_file() and _sha256_file(DETECTOR_PATH) == DETECTOR_SHA256:
            return DETECTOR_PATH
        DETECTOR_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp_path = DETECTOR_PATH.with_suffix(DETECTOR_PATH.suffix + ".download")
        digest = hashlib.sha256()
        try:
            request = urllib.request.Request(
                DETECTOR_URL,
                headers={"User-Agent": "SELVA-MOTORS-RTO-OCR/1.0"},
            )
            with urllib.request.urlopen(request, timeout=45) as response, temp_path.open("wb") as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    digest.update(chunk)
            actual = digest.hexdigest()
            if actual != DETECTOR_SHA256:
                raise PlateModelUnavailable("Plate detector download failed integrity verification.")
            os.replace(temp_path, DETECTOR_PATH)
        except PlateModelUnavailable:
            temp_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            temp_path.unlink(missing_ok=True)
            LOGGER.exception("Could not provision the plate detector")
            raise PlateModelUnavailable(
                "Plate detection service is unavailable. Check deployment internet access and contact Admin."
            ) from exc
    return DETECTOR_PATH


def _onnxruntime():
    try:
        import onnxruntime as ort
        return ort
    except Exception as exc:  # pragma: no cover - host dependency
        LOGGER.exception("ONNX Runtime is unavailable")
        raise PlateModelUnavailable("OCR runtime dependency ONNX Runtime is unavailable. Contact Admin.") from exc


@lru_cache(maxsize=1)
def _load_detector():
    path = _ensure_detector_file()
    ort = _onnxruntime()
    try:
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
        inputs = session.get_inputs()
        outputs = session.get_outputs()
        if len(inputs) != 1 or len(outputs) < 2:
            raise ValueError("unexpected detector input/output contract")
        return session
    except Exception as exc:
        LOGGER.exception("Plate detector could not be loaded")
        raise PlateModelUnavailable("Plate detection model failed its load check. Contact Admin.") from exc


@lru_cache(maxsize=1)
def _load_model():
    """Load only a trained, held-out-validated SELVA CRNN exported to ONNX."""
    if not RECOGNIZER_PATH.is_file() or not RECOGNIZER_INFO_PATH.is_file():
        raise PlateModelUnavailable(
            "OCR service is not ready: the custom SELVA recognition model is not installed and validated. "
            "Plate Received remains Pending. Contact Admin."
        )
    try:
        info = json.loads(RECOGNIZER_INFO_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        LOGGER.exception("Recognition model metadata could not be read")
        raise PlateModelUnavailable("OCR recognition model metadata is invalid. Contact Admin.") from exc
    if (
        info.get("model_type") != "selva-crnn-ctc"
        or info.get("trained") is not True
        or info.get("validated_for_production") is not True
        or info.get("onnx_file") != RECOGNIZER_PATH.name
    ):
        raise PlateModelUnavailable(
            "OCR service is not ready: the custom recognition model has not passed unseen-vehicle validation. "
            "Plate Received remains Pending. Contact Admin."
        )
    expected_hash = str(info.get("onnx_sha256") or "")
    if not expected_hash or _sha256_file(RECOGNIZER_PATH) != expected_hash:
        raise PlateModelUnavailable("OCR recognition model integrity check failed. Contact Admin.")
    ort = _onnxruntime()
    try:
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(str(RECOGNIZER_PATH), sess_options=options, providers=["CPUExecutionProvider"])
        input_meta = session.get_inputs()[0]
        if len(input_meta.shape) != 4 or input_meta.shape[-2:] != [48, 200]:
            raise ValueError("recognizer input must be N×1×48×200")
        output_meta = session.get_outputs()[0]
        if len(output_meta.shape) != 3:
            raise ValueError("recognizer output must be N×T×C")
        alphabet = str(info.get("alphabet") or "")
        if alphabet != "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            raise ValueError("unexpected character vocabulary")
        blank_index = int(info.get("blank_index", 0))
        class_dim = output_meta.shape[-1]
        if class_dim is not None and int(class_dim) != len(alphabet) + 1:
            raise ValueError("recognizer class count does not match vocabulary")
        return session, info, input_meta.name, output_meta.name, alphabet, blank_index
    except PlateModelUnavailable:
        raise
    except Exception as exc:
        LOGGER.exception("Custom recognition model failed to load")
        raise PlateModelUnavailable("OCR recognition model failed its load check. Contact Admin.") from exc


def _iou_xyxy(a: np.ndarray, b: np.ndarray) -> float:
    x1, y1 = max(float(a[0]), float(b[0])), max(float(a[1]), float(b[1]))
    x2, y2 = min(float(a[2]), float(b[2])), min(float(a[3]), float(b[3]))
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    area_a = max(0.0, float(a[2]-a[0])) * max(0.0, float(a[3]-a[1]))
    area_b = max(0.0, float(b[2]-b[0])) * max(0.0, float(b[3]-b[1]))
    denom = area_a + area_b - inter
    return inter / denom if denom > 0 else 0.0


def _detector_candidates(session, image: Image.Image) -> list[tuple[float, np.ndarray]]:
    """Return detections as (score, xyxy pixels) in the supplied image frame."""
    resized = image.convert("RGB").resize((640, 640), Image.Resampling.BILINEAR)
    array = np.asarray(resized, dtype=np.float32) / 255.0
    tensor = array.transpose(2, 0, 1)[None, ...].astype(np.float32)
    input_name = session.get_inputs()[0].name
    output_names = [item.name for item in session.get_outputs()]
    outputs = session.run(None, {input_name: tensor})
    named = {name.lower(): value for name, value in zip(output_names, outputs)}
    scores_arr = next((value for name, value in named.items() if "score" in name), None)
    boxes_arr = next((value for name, value in named.items() if "box" in name), None)
    if scores_arr is None or boxes_arr is None:
        # Model card's contract is scores (N,300,1), boxes (N,300,4).
        for value in outputs:
            shape = np.asarray(value).shape
            if len(shape) >= 2 and shape[-1] == 4:
                boxes_arr = value
            elif len(shape) >= 2 and shape[-1] == 1:
                scores_arr = value
    if scores_arr is None or boxes_arr is None:
        raise PlateModelUnavailable("Plate detector returned an unsupported output format.")
    scores = np.asarray(scores_arr, dtype=np.float32).reshape(-1)
    boxes = np.asarray(boxes_arr, dtype=np.float32).reshape(-1, 4)
    if len(scores) != len(boxes):
        raise PlateModelUnavailable("Plate detector output dimensions do not match.")
    candidates: list[tuple[float, np.ndarray]] = []
    width, height = image.size
    for score, box in zip(scores, boxes):
        if not np.isfinite(score) or float(score) < DETECTOR_SCORE_THRESHOLD or not np.isfinite(box).all():
            continue
        cx, cy, bw, bh = [float(v) for v in box]
        x1 = max(0.0, min(float(width), (cx - bw / 2.0) * width))
        y1 = max(0.0, min(float(height), (cy - bh / 2.0) * height))
        x2 = max(0.0, min(float(width), (cx + bw / 2.0) * width))
        y2 = max(0.0, min(float(height), (cy + bh / 2.0) * height))
        if x2 - x1 < 40 or y2 - y1 < 15:
            continue
        candidates.append((float(score), np.asarray([x1, y1, x2, y2], dtype=np.float32)))
    candidates.sort(key=lambda item: item[0], reverse=True)
    # Collapse overlapping boxes for the same physical plate. Distinct high-score
    # plates are ambiguous and must never be selected arbitrarily.
    kept: list[tuple[float, np.ndarray]] = []
    for item in candidates:
        if not any(_iou_xyxy(item[1], previous[1]) >= 0.50 for previous in kept):
            kept.append(item)
    return kept


def _extract_plate_crop(image: Image.Image, detector_session) -> tuple[Image.Image, float | None, str]:
    orientations = [image, image.rotate(90, expand=True), image.rotate(270, expand=True), image.rotate(180, expand=True)]
    found: list[tuple[float, Image.Image, np.ndarray]] = []
    for oriented in orientations:
        detections = _detector_candidates(detector_session, oriented)
        if len(detections) > 1:
            raise PlateImageInvalid("More than one number plate was detected. Upload a photo showing only the selected customer's plate.")
        if detections:
            score, box = detections[0]
            found.append((score, oriented, box))
    if found:
        found.sort(key=lambda item: item[0], reverse=True)
        score, oriented, box = found[0]
        x1, y1, x2, y2 = [int(round(v)) for v in box]
        pad_x = max(3, int((x2-x1) * 0.04))
        pad_y = max(3, int((y2-y1) * 0.16))
        x1, y1 = max(0, x1-pad_x), max(0, y1-pad_y)
        x2, y2 = min(oriented.width, x2+pad_x), min(oriented.height, y2+pad_y)
        crop = oriented.crop((x1, y1, x2, y2))
        if crop.width < crop.height * 1.5:
            crop = crop.rotate(90, expand=True)
        if crop.width < 80 or crop.height < 20:
            raise PlateImageInvalid("Detected number plate is too small. Upload a closer photo.")
        return crop, score, "onnx_detector"

    # Close-up photos supplied directly as a plate crop may not need object
    # localization. Only a wide plate-like frame is accepted; vehicle photos do
    # not pass this fallback.
    direct = sorted(orientations, key=lambda item: item.width / max(1, item.height), reverse=True)[0]
    ratio = direct.width / max(1, direct.height)
    if ratio >= 2.2 and direct.width >= 180 and direct.height >= 35:
        return direct, None, "direct_plate_crop"
    raise PlateImageInvalid("Number plate region was not detected clearly. Upload a closer photo showing the full plate.")


def check_ocr_readiness() -> dict[str, Any]:
    """Load both models and run a shape-level self-test without customer data."""
    detector = _load_detector()
    recognizer, info, input_name, output_name, alphabet, blank_index = _load_model()
    try:
        blank_detector = Image.new("RGB", (640, 640), "white")
        _detector_candidates(detector, blank_detector)
        dummy = np.zeros((1, 1, 48, 200), dtype=np.float32)
        output = recognizer.run([output_name], {input_name: dummy})[0]
        if len(output.shape) != 3 or output.shape[0] != 1 or output.shape[-1] != len(alphabet)+1:
            raise ValueError("unexpected recognizer self-test output")
    except Exception as exc:
        LOGGER.exception("OCR readiness self-test failed")
        raise PlateModelUnavailable("OCR model readiness self-test failed. Contact Admin.") from exc
    return {
        "ready": True,
        "detector": DETECTOR_REPO + "@" + DETECTOR_REVISION,
        "recognizer": info.get("model_version", "selva-crnn-ctc"),
        "validated_for_production": True,
    }


def _crop_png_bytes(crop: Image.Image) -> bytes:
    output = BytesIO()
    crop.save(output, format="PNG", optimize=True)
    return output.getvalue()


def verify_plate_image(uploaded_bytes: bytes, expected_registration_number: str) -> dict[str, Any]:
    """Detect one plate, recognize it, and compare with the selected customer's value."""
    if not isinstance(uploaded_bytes, (bytes, bytearray)) or not uploaded_bytes:
        raise PlateImageInvalid("Upload a number plate photo.")
    if len(uploaded_bytes) > MAX_IMAGE_BYTES:
        raise PlateImageInvalid("Image exceeds the 8 MB upload limit.")
    try:
        with Image.open(BytesIO(uploaded_bytes)) as original:
            original_format = (original.format or "").upper()
            if original_format not in {"JPEG", "PNG"}:
                raise PlateImageInvalid("Invalid image format. Upload JPG, JPEG or PNG only.")
            original.verify()
        with Image.open(BytesIO(uploaded_bytes)) as original:
            image = ImageOps.exif_transpose(original).convert("RGB")
    except PlateImageInvalid:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise PlateImageInvalid("Invalid image. Upload JPG, JPEG or PNG.") from exc
    if image.width < 120 or image.height < 30 or image.width * image.height > 24_000_000:
        raise PlateImageInvalid("Image dimensions are unsupported. Upload a clear plate photo.")
    expected = normalize_registration_number(expected_registration_number)
    if not expected:
        raise PlateImageInvalid("Selected customer has no saved Registration Number.")

    model, info, input_name, output_name, alphabet, blank_index = _load_model()
    detector = _load_detector()
    crop, detection_confidence, detection_source = _extract_plate_crop(image, detector)

    from ocr_training.preprocess import normalize_plate_image
    from ocr_training.ctc import decode_ctc_with_confidence
    normalized = normalize_plate_image(crop, augment=False)
    array = np.asarray(normalized, dtype=np.float32) / 255.0
    array = ((array - 0.5) / 0.5)[None, None, :, :].astype(np.float32)
    try:
        log_probabilities = model.run([output_name], {input_name: array})[0]
    except Exception as exc:
        LOGGER.exception("OCR recognizer inference failed")
        raise PlateModelUnavailable("OCR recognition failed. Customer data was not changed; contact Admin.") from exc
    probabilities = np.exp(np.asarray(log_probabilities[0], dtype=np.float32))
    indices = probabilities.argmax(axis=1).tolist()
    token_confidences = probabilities.max(axis=1).tolist()
    prediction, sequence_confidence = decode_ctc_with_confidence(indices, token_confidences, alphabet, blank_index)
    predicted = normalize_registration_number(prediction)
    threshold = float(info.get("confidence_threshold", 0.95))
    common = {
        "prediction": predicted,
        "confidence": float(sequence_confidence),
        "detection_confidence": detection_confidence,
        "detection_source": detection_source,
        "plate_crop_png": _crop_png_bytes(crop),
        "model_version": info.get("model_version", "selva-crnn-ctc"),
    }
    if not predicted or sequence_confidence < threshold:
        return {
            **common,
            "status": "Pending",
            "reason": "Number Plate Not Clear – Please Upload a Clear Photo. Recognition confidence is insufficient.",
        }
    if predicted == expected:
        return {**common, "status": "Verified", "reason": "Exact full Registration Number match."}
    return {
        **common,
        "status": "Mismatch",
        "reason": "Extracted Registration Number does not exactly match the selected customer's saved value.",
    }
