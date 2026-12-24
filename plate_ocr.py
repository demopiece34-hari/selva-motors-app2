"""Fail-closed Indian registration plate OCR integration.

Only a genuinely trained and independently validated SELVA CRNN-CTC model may
produce Plate Received=Verified. There is deliberately no untrained Tesseract,
regex-only, or fuzzy-match fallback.
"""
from __future__ import annotations

import json
import re
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

MODEL_DIR = Path(__file__).resolve().parent / "ocr_training" / "models"
MODEL_PATH = MODEL_DIR / "plate_crnn.pth"
MODEL_INFO_PATH = MODEL_DIR / "model_info.json"
MAX_IMAGE_BYTES = 8 * 1024 * 1024


class PlateModelUnavailable(RuntimeError):
    pass


class PlateImageInvalid(ValueError):
    pass


def normalize_registration_number(value: Any) -> str:
    """Normalize only harmless spaces/hyphens/case; never substitute O/0 etc."""
    return re.sub(r"[\s-]+", "", str(value or "")).upper()


def _load_model():
    if not MODEL_PATH.is_file() or not MODEL_INFO_PATH.is_file():
        raise PlateModelUnavailable(
            "No trained plate OCR model is installed. Plate Received remains Pending; provide verified labelled vehicle images and train/evaluate the model first."
        )
    try:
        import torch
        from ocr_training.model import PlateCRNN, ALPHABET, BLANK_INDEX
    except Exception as exc:
        raise PlateModelUnavailable(f"OCR runtime dependencies are unavailable: {type(exc).__name__}") from exc
    try:
        info = json.loads(MODEL_INFO_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        raise PlateModelUnavailable("Trained OCR model metadata is invalid.") from exc
    if info.get("model_type") != "selva-crnn-ctc" or info.get("trained") is not True or info.get("validated_for_production") is not True:
        raise PlateModelUnavailable("OCR model has not passed the required held-out vehicle evaluation. Plate Received remains Pending.")
    if info.get("alphabet") != ALPHABET:
        raise PlateModelUnavailable("OCR model character mapping does not match this application.")
    model = PlateCRNN()
    try:
        weights = torch.load(MODEL_PATH, map_location="cpu", weights_only=True)
        model.load_state_dict(weights, strict=True)
        model.eval()
    except Exception as exc:
        raise PlateModelUnavailable(f"Trained OCR weights could not be loaded: {type(exc).__name__}") from exc
    return model, info, torch, ALPHABET, BLANK_INDEX


def _candidate_plate_crop(image: Image.Image) -> Image.Image:
    """Find one plausible plate rectangle; reject if a clear candidate is absent."""
    try:
        import cv2
        import numpy as np
    except Exception as exc:
        raise PlateModelUnavailable("OpenCV runtime is not installed. OCR verification is unavailable.") from exc
    rgb = np.array(image.convert("RGB"))
    best: tuple[float, Any] | None = None
    # Evaluate four orientations, since customer photos may be portrait or rotated.
    for rotation in (0, 1, 2, 3):
        rotated = np.rot90(rgb, rotation).copy()
        gray = cv2.cvtColor(rotated, cv2.COLOR_RGB2GRAY)
        gray = cv2.bilateralFilter(gray, 9, 70, 70)
        edges = cv2.Canny(gray, 45, 150)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (17, 5))
        joined = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(joined, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        image_area = max(1, rotated.shape[0] * rotated.shape[1])
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            if h <= 0 or w <= 0:
                continue
            ratio = w / h
            area_fraction = (w * h) / image_area
            if not (2.0 <= ratio <= 7.0 and area_fraction >= 0.015):
                continue
            # Plate aspect near 4.3 and larger clear crops are preferred.
            score = (1.0 - min(1.0, abs(ratio - 4.2) / 4.2)) * 0.55 + min(1.0, area_fraction * 5) * 0.45
            if best is None or score > best[0]:
                pad_x = max(3, int(w * 0.025)); pad_y = max(3, int(h * 0.12))
                xa, ya = max(0, x-pad_x), max(0, y-pad_y)
                xb, yb = min(rotated.shape[1], x+w+pad_x), min(rotated.shape[0], y+h+pad_y)
                best = (score, rotated[ya:yb, xa:xb])
    if best is None or best[0] < 0.20:
        raise PlateImageInvalid("Number plate region could not be identified clearly. Upload a clearer photo showing the full plate.")
    crop = Image.fromarray(best[1])
    if crop.width < crop.height * 1.8:
        raise PlateImageInvalid("Detected plate orientation is unclear. Upload the full plate photo upright or sideways.")
    return crop


def verify_plate_image(uploaded_bytes: bytes, expected_registration_number: str) -> dict[str, Any]:
    """Verify one uploaded plate photo against the selected customer's saved number."""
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
        image = Image.open(BytesIO(uploaded_bytes)).convert("RGB")
    except PlateImageInvalid:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise PlateImageInvalid("Invalid image. Upload JPG, JPEG or PNG.") from exc
    expected = normalize_registration_number(expected_registration_number)
    if not expected:
        raise PlateImageInvalid("Selected customer has no saved Registration Number.")
    model, info, torch, alphabet, blank_index = _load_model()
    from ocr_training.preprocess import normalize_plate_image
    from ocr_training.ctc import decode_ctc_with_confidence
    crop = _candidate_plate_crop(image)
    normalized = normalize_plate_image(crop)
    import numpy as np
    array = np.asarray(normalized, dtype=np.float32) / 255.0
    array = (array - 0.5) / 0.5
    tensor = torch.from_numpy(array[None, None, :, :])
    with torch.no_grad():
        logits = model(tensor)
        probabilities = logits.exp()[0]
        confidence, indices = probabilities.max(dim=1)
        prediction, sequence_confidence = decode_ctc_with_confidence(
            indices.tolist(), confidence.tolist(), alphabet, blank_index
        )
    predicted = normalize_registration_number(prediction)
    threshold = float(info.get("confidence_threshold", 0.95))
    if not predicted or sequence_confidence < threshold:
        return {
            "status": "Pending", "prediction": prediction, "confidence": sequence_confidence,
            "reason": "OCR is uncertain. Upload a clearer photo; do not mark the plate verified.",
        }
    if predicted == expected:
        return {"status": "Verified", "prediction": prediction, "confidence": sequence_confidence,
                "reason": "Exact full Registration Number match.", "model_version": info.get("model_version", "selva-crnn-ctc")}
    return {"status": "Mismatch", "prediction": prediction, "confidence": sequence_confidence,
            "reason": "Extracted Registration Number does not exactly match the selected customer's saved value.",
            "model_version": info.get("model_version", "selva-crnn-ctc")}
