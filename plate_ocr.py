"""Standard-photo Indian number-plate ANPR for SELVA MOTORS.

Pipeline:
  1) Preserve uploaded source bytes; decode JPG/PNG/HEIC/HEIF to an in-memory copy.
  2) TinyLens D-FINE Nano ONNX local detector with aspect-preserving letterbox/rotation.
  3) Prefer a validated SELVA CRNN-CTC model when trained/exported; otherwise use
     the pinned Awiros PP-OCRv5 Indian recognizer.
  4) Exact complete Registration Number comparison against the selected RTO row.

Models are cached. Development-time CRNN training is separate under ocr_training/;
normal staff usage performs inference only and never trains or uploads reference labels.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

LOGGER = logging.getLogger(__name__)
MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_IMAGE_PIXELS = 24_000_000
SUPPORTED_IMAGE_FORMATS = {"JPEG", "PNG", "HEIC", "HEIF"}
_HEIF_REGISTERED = False
_HEIF_LOCK = threading.Lock()

CACHE_ROOT = Path(os.environ.get(
    "SELVA_OCR_CACHE_DIR",
    str(Path.home() / ".cache" / "selva_motors" / "anpr"),
))
MODEL_CACHE_DIR = CACHE_ROOT / "models"
AWIROS_WEIGHTS_PATH = MODEL_CACHE_DIR / "awiross_anpr_ocr_model.safetensors"
PADDLEOCR_ROOT = CACHE_ROOT / "PaddleOCR-v3.3.2"

# Awiros-ANPR-OCR: immutable source revision and model SHA-256 published by HF.
AWIROS_REPO = "Awiros/anpr-ocr"
AWIROS_REVISION = "844ce1f"
AWIROS_MODEL_URL = (
    "https://huggingface.co/Awiros/anpr-ocr/resolve/"
    f"{AWIROS_REVISION}/model.safetensors"
)
AWIROS_MODEL_SHA256 = "f9f1264e0c115a239ca6d6700a74ceffab17168b75dafc6c169c232012c68e47"
AWIROS_MODEL_BYTES = 149 * 1024 * 1024
AWIROS_MODEL_VERSION = "Awiros-ANPR-OCR-PP-OCRv5@844ce1f"

# Official PaddleOCR source tag contemporaneous with the Awiros model release.
PADDLEOCR_GIT_URL = "https://github.com/PaddlePaddle/PaddleOCR.git"
PADDLEOCR_TAG = "v3.3.2"
PADDLEOCR_COMMIT_PREFIX = "95dc316"

# TinyLens D-FINE Nano detector: local plate localization only, not OCR.
DETECTOR_REPO = "tinylens/license-plate-detector-small"
DETECTOR_REVISION = "1b6f82f"
DETECTOR_URL = (
    "https://huggingface.co/tinylens/license-plate-detector-small/resolve/"
    f"{DETECTOR_REVISION}/onnx/model_quantized.onnx"
)
DETECTOR_SHA256 = "ff35cd3fc3373a4e93f02e7b352830befceaa20629c1718dca0bf3fb3039b9a2"
DETECTOR_PATH = MODEL_CACHE_DIR / "tinylens_plate_detector_int8.onnx"
DETECTOR_SCORE_THRESHOLD = 0.40

# The recognizer's CTC confidence is not calibrated on SELVA's camera distribution.
# Use a conservative default; deployments can raise it after validating local samples.
MIN_RECOGNITION_CONFIDENCE = float(os.environ.get("SELVA_OCR_MIN_CONFIDENCE", "0.90"))
DOWNLOAD_TIMEOUT_SECONDS = 240
_download_lock = threading.Lock()


class PlateModelUnavailable(RuntimeError):
    """The pretrained detector/recognizer could not be initialized safely."""


class PlateImageInvalid(ValueError):
    """The uploaded photo cannot be safely processed as a plate image."""


def _register_heif_support() -> None:
    """Register Pillow's maintained HEIC/HEIF decoder lazily and only once."""
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return
    with _HEIF_LOCK:
        if _HEIF_REGISTERED:
            return
        try:
            from pillow_heif import register_heif_opener
        except ImportError as exc:
            raise PlateModelUnavailable(
                "HEIC/HEIF support is not installed. Add pillow-heif to requirements.txt and redeploy."
            ) from exc
        try:
            register_heif_opener()
        except Exception as exc:
            LOGGER.exception("Could not register HEIF image decoder")
            raise PlateModelUnavailable("HEIC/HEIF decoder could not initialize. Contact Admin.") from exc
        _HEIF_REGISTERED = True


def _open_uploaded_image(uploaded_bytes: bytes) -> tuple[Image.Image, str, tuple[int, int]]:
    """Decode an uploaded image into a private RGB copy; never mutate uploaded bytes."""
    if not isinstance(uploaded_bytes, (bytes, bytearray)) or not uploaded_bytes:
        raise PlateImageInvalid("Upload a number plate photo.")
    if len(uploaded_bytes) > MAX_IMAGE_BYTES:
        raise PlateImageInvalid("Image exceeds the 12 MB upload limit.")

    stream = BytesIO(uploaded_bytes)
    try:
        # PIL only discovers HEIF formats after pillow-heif registers its opener.
        header = bytes(uploaded_bytes[:64]).lower()
        heif_brands = (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1")
        if b"ftyp" in header and any(brand in header for brand in heif_brands):
            _register_heif_support()
        with Image.open(stream) as original:
            original_format = (original.format or "").upper()
            if original_format not in SUPPORTED_IMAGE_FORMATS:
                raise PlateImageInvalid("Invalid image format. Upload JPG, JPEG, PNG, HEIC or HEIF.")
            original.verify()
        stream.seek(0)
        with Image.open(stream) as original:
            original_format = (original.format or "").upper()
            original_size = tuple(original.size)
            # EXIF transpose acts only on this in-memory processing/preview copy.
            oriented = ImageOps.exif_transpose(original)
            image = oriented.convert("RGB").copy()
    except PlateImageInvalid:
        raise
    except PlateModelUnavailable:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise PlateImageInvalid("Invalid or corrupted image. Upload a valid JPG, JPEG, PNG, HEIC or HEIF photo.") from exc

    if image.width < 120 or image.height < 30 or image.width * image.height > MAX_IMAGE_PIXELS:
        raise PlateImageInvalid("Image dimensions are unsupported. Upload a clear plate photo.")
    return image, original_format, original_size


def decode_original_photo_for_preview(uploaded_bytes: bytes) -> Image.Image:
    """Return a visual preview copy at the decoded source resolution and aspect ratio."""
    image, _image_format, _source_size = _open_uploaded_image(uploaded_bytes)
    return image.copy()


def normalize_registration_number(value: Any) -> str:
    """Normalize only spaces, hyphens and case; never replace similar characters."""
    import re
    return re.sub(r"[\s-]+", "", str(value or "")).upper()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download_verified_file(url: str, destination: Path, expected_sha256: str,
                            *, max_bytes: int, label: str) -> Path:
    """Stream to a temporary file, verify exact digest, then atomically publish."""
    if destination.is_file():
        try:
            if _sha256_file(destination) == expected_sha256:
                return destination
        except OSError:
            pass
    with _download_lock:
        if destination.is_file():
            try:
                if _sha256_file(destination) == expected_sha256:
                    return destination
            except OSError:
                pass
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path = destination.with_suffix(destination.suffix + ".download")
        digest = hashlib.sha256()
        total = 0
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "SELVA-MOTORS-RTO-ANPR/1.0"},
            )
            with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response, temp_path.open("wb") as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise PlateModelUnavailable(f"{label} download exceeded its size limit.")
                    output.write(chunk)
                    digest.update(chunk)
            actual = digest.hexdigest()
            if actual != expected_sha256:
                raise PlateModelUnavailable(f"{label} download failed SHA-256 integrity verification.")
            os.replace(temp_path, destination)
            return destination
        except PlateModelUnavailable:
            temp_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            temp_path.unlink(missing_ok=True)
            LOGGER.exception("Could not provision %s", label)
            raise PlateModelUnavailable(
                f"{label} is unavailable. Check the app's outbound HTTPS access and contact Admin."
            ) from exc


def _ensure_detector_file() -> Path:
    return _download_verified_file(
        DETECTOR_URL, DETECTOR_PATH, DETECTOR_SHA256,
        max_bytes=32 * 1024 * 1024, label="Indian number-plate detector",
    )


def _ensure_awiros_weights() -> Path:
    return _download_verified_file(
        AWIROS_MODEL_URL, AWIROS_WEIGHTS_PATH, AWIROS_MODEL_SHA256,
        max_bytes=200 * 1024 * 1024, label="Awiros Indian ANPR recognizer (149 MB)",
    )


def _ensure_paddleocr_source() -> Path:
    """Get the pinned PaddleOCR source tree required to construct Awiros PP-OCRv5."""
    if (PADDLEOCR_ROOT / "ppocr" / "__init__.py").is_file():
        root = PADDLEOCR_ROOT
    else:
        temp_root = PADDLEOCR_ROOT.with_name(PADDLEOCR_ROOT.name + ".download")
        if temp_root.exists():
            shutil.rmtree(temp_root, ignore_errors=True)
        try:
            CACHE_ROOT.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["git", "clone", "--depth", "1", "--branch", PADDLEOCR_TAG,
                 PADDLEOCR_GIT_URL, str(temp_root)],
                check=True, capture_output=True, text=True,
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
            )
            commit = subprocess.run(
                ["git", "-C", str(temp_root), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True, timeout=30,
            ).stdout.strip().lower()
            if not commit.startswith(PADDLEOCR_COMMIT_PREFIX):
                raise PlateModelUnavailable("PaddleOCR source revision failed its pinned-version check.")
            if not (temp_root / "ppocr" / "__init__.py").is_file():
                raise PlateModelUnavailable("PaddleOCR source download is incomplete.")
            if PADDLEOCR_ROOT.exists():
                shutil.rmtree(PADDLEOCR_ROOT, ignore_errors=True)
            os.replace(temp_root, PADDLEOCR_ROOT)
            root = PADDLEOCR_ROOT
        except PlateModelUnavailable:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise
        except Exception as exc:
            shutil.rmtree(temp_root, ignore_errors=True)
            LOGGER.exception("Could not provision pinned PaddleOCR source")
            raise PlateModelUnavailable(
                "Indian OCR engine source could not be installed. Check deployment Git/HTTPS access and contact Admin."
            ) from exc
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    return root


def _onnxruntime():
    try:
        import onnxruntime as ort
        return ort
    except Exception as exc:  # pragma: no cover - host dependency
        LOGGER.exception("ONNX Runtime is unavailable")
        raise PlateModelUnavailable("Plate detector runtime dependency is unavailable. Contact Admin.") from exc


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


# This is the published Awiros PP-OCRv5 server recognition architecture.
# The CTC head is used for text decoding; the model also contains an NRTR head.
_AWIROS_MODEL_CONFIG = {
    "Architecture": {
        "model_type": "rec",
        "algorithm": "SVTR_HGNet",
        "Transform": None,
        "Backbone": {"name": "PPHGNetV2_B4", "text_rec": True},
        "Head": {
            "name": "MultiHead",
            "out_channels_list": {"CTCLabelDecode": 64, "NRTRLabelDecode": 67},
            "head_list": [
                {"CTCHead": {
                    "Neck": {
                        "name": "svtr", "dims": 120, "depth": 2,
                        "hidden_dims": 120, "kernel_size": [1, 3], "use_guide": True,
                    },
                    "Head": {"fc_decay": 1e-5},
                }},
                {"NRTRHead": {"nrtr_dim": 384, "max_text_length": 25}},
            ],
        },
    }
}


@lru_cache(maxsize=1)
def _load_model():
    """Download and cache the real Awiros Indian PP-OCRv5 pretrained weights."""
    weights_path = _ensure_awiros_weights()
    _ensure_paddleocr_source()
    try:
        # Python 3.12+ venvs do not bundle setuptools. PaddlePaddle imports it
        # while initializing cpp_extension, so fail with a precise dependency
        # message before the lower-level import traceback is obscured.
        try:
            import setuptools  # noqa: F401
        except ModuleNotFoundError as dependency_exc:
            raise PlateModelUnavailable(
                "Missing OCR runtime dependency 'setuptools'. Add 'setuptools>=68' "
                "to requirements.txt and redeploy the app."
            ) from dependency_exc

        import paddle
        from safetensors.numpy import load_file
        from ppocr.modeling.architectures import build_model as ppocr_build_model
        from ppocr.postprocess import build_post_process

        # CPU inference is the supported default on Streamlit Community Cloud.
        paddle.set_device("cpu")
        if hasattr(paddle, "set_num_threads"):
            paddle.set_num_threads(2)
        model = ppocr_build_model(copy.deepcopy(_AWIROS_MODEL_CONFIG["Architecture"]))
        model.eval()
        state_dict = load_file(str(weights_path))
        model.set_state_dict({key: paddle.to_tensor(value) for key, value in state_dict.items()})
        del state_dict

        dict_path = Path(__file__).resolve().parent / "ocr_models" / "awi_en_dict.txt"
        if not dict_path.is_file():
            raise FileNotFoundError("Awiros English character dictionary is missing.")
        post_process = build_post_process({
            "name": "CTCLabelDecode",
            "character_dict_path": str(dict_path),
            "use_space_char": True,
        })
        info = {
            "model_version": AWIROS_MODEL_VERSION,
            "license": "Apache-2.0",
            "source": f"https://huggingface.co/{AWIROS_REPO}",
            "weights_sha256": AWIROS_MODEL_SHA256,
            "confidence_threshold": MIN_RECOGNITION_CONFIDENCE,
            "framework": "PaddlePaddle / PP-OCRv5",
            "backend": "awi_ppocrv5",
        }
        return model, paddle, post_process, info
    except PlateModelUnavailable:
        raise
    except Exception as exc:
        LOGGER.exception("Awiros pretrained Indian recognizer failed to load")
        raise PlateModelUnavailable(
            "Indian number-plate recognition model could not initialize. Check PaddlePaddle dependencies and contact Admin."
        ) from exc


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
    # Preserve the original aspect ratio in the detector's private 640x640 canvas.
    # The uploaded photo itself is never resized, rewritten or stored in this form.
    source = image.convert("RGB")
    source_width, source_height = source.size
    scale = min(640.0 / max(1, source_width), 640.0 / max(1, source_height))
    resized_width = max(1, min(640, int(round(source_width * scale))))
    resized_height = max(1, min(640, int(round(source_height * scale))))
    resized = source.resize((resized_width, resized_height), Image.Resampling.BILINEAR)
    pad_x = (640 - resized_width) // 2
    pad_y = (640 - resized_height) // 2
    canvas = Image.new("RGB", (640, 640), (114, 114, 114))
    canvas.paste(resized, (pad_x, pad_y))
    array = np.asarray(canvas, dtype=np.float32) / 255.0
    tensor = array.transpose(2, 0, 1)[None, ...].astype(np.float32)
    input_name = session.get_inputs()[0].name
    output_names = [item.name for item in session.get_outputs()]
    outputs = session.run(None, {input_name: tensor})
    named = {name.lower(): value for name, value in zip(output_names, outputs)}
    scores_arr = next((value for name, value in named.items() if "score" in name), None)
    boxes_arr = next((value for name, value in named.items() if "box" in name), None)
    if scores_arr is None or boxes_arr is None:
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
        # D-FINE outputs normalized cx/cy/w/h relative to the letterboxed canvas.
        x1_canvas = (cx - bw / 2.0) * 640.0
        y1_canvas = (cy - bh / 2.0) * 640.0
        x2_canvas = (cx + bw / 2.0) * 640.0
        y2_canvas = (cy + bh / 2.0) * 640.0
        x1 = max(0.0, min(float(width), (x1_canvas - pad_x) / scale))
        y1 = max(0.0, min(float(height), (y1_canvas - pad_y) / scale))
        x2 = max(0.0, min(float(width), (x2_canvas - pad_x) / scale))
        y2 = max(0.0, min(float(height), (y2_canvas - pad_y) / scale))
        if x2 - x1 < 40 or y2 - y1 < 15:
            continue
        candidates.append((float(score), np.asarray([x1, y1, x2, y2], dtype=np.float32)))
    candidates.sort(key=lambda item: item[0], reverse=True)
    kept: list[tuple[float, np.ndarray]] = []
    for item in candidates:
        if not any(_iou_xyxy(item[1], previous[1]) >= 0.50 for previous in kept):
            kept.append(item)
    return kept


def _extract_plate_crop(image: Image.Image, detector_session) -> tuple[Image.Image, float | None, str]:
    """Try all orthogonal rotations; never select arbitrarily from multiple plates."""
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
        return crop, score, "tinylens_d_fine_onnx"

    # A close-up photo of just the plate may be processed directly.
    direct = sorted(orientations, key=lambda item: item.width / max(1, item.height), reverse=True)[0]
    ratio = direct.width / max(1, direct.height)
    if ratio >= 2.2 and direct.width >= 180 and direct.height >= 35:
        return direct, None, "direct_plate_crop"
    raise PlateImageInvalid("Number plate region was not detected clearly. Upload a closer photo showing the full plate.")


def _preprocess_awiros_crop(crop: Image.Image) -> np.ndarray:
    """Match the official Awiros inference preprocessing (BGR, 3x48x320)."""
    rgb = np.asarray(crop.convert("RGB"), dtype=np.uint8)
    bgr = rgb[:, :, ::-1].copy()
    img_h, img_w = bgr.shape[:2]
    target_h, target_w = 48, 320
    ratio = target_h / float(img_h)
    new_w = min(int(img_w * ratio), target_w)
    if new_w < 1:
        raise PlateImageInvalid("Detected number plate crop is too small.")
    # Convert back to RGB for PIL resize and then back to BGR, as cv2.imread does.
    resized_rgb = Image.fromarray(bgr[:, :, ::-1]).resize((new_w, target_h), Image.Resampling.BILINEAR)
    resized_bgr = np.asarray(resized_rgb, dtype=np.uint8)[:, :, ::-1].copy()
    canvas = np.zeros((target_h, target_w, 3), dtype=np.uint8)
    canvas[:, :new_w, :] = resized_bgr
    normalized = (canvas.astype(np.float32) / 255.0 - 0.5) / 0.5
    return normalized.transpose((2, 0, 1))[None, ...].astype(np.float32)


CUSTOM_CRNN_PATH = Path(__file__).resolve().parent / "ocr_models" / "selva_plate_crnn.onnx"
CUSTOM_CRNN_CONFIG_PATH = Path(__file__).resolve().parent / "ocr_models" / "selva_plate_crnn.json"
CUSTOM_CRNN_VOCAB = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


@lru_cache(maxsize=1)
def _load_custom_crnn():
    """Load a genuinely trained SELVA CRNN ONNX model only after export/evaluation metadata exists."""
    if not CUSTOM_CRNN_PATH.is_file() or not CUSTOM_CRNN_CONFIG_PATH.is_file():
        return None
    try:
        config = json.loads(CUSTOM_CRNN_CONFIG_PATH.read_text(encoding="utf-8"))
        expected_hash = str(config.get("model_sha256") or "").lower()
        if len(expected_hash) != 64 or _sha256_file(CUSTOM_CRNN_PATH) != expected_hash:
            raise PlateModelUnavailable("SELVA custom OCR model failed its SHA-256 integrity check.")
        if config.get("architecture") != "SELVA-CRNN-CTC-v1":
            raise PlateModelUnavailable("SELVA custom OCR model configuration is unsupported.")
        if config.get("vocabulary") != CUSTOM_CRNN_VOCAB:
            raise PlateModelUnavailable("SELVA custom OCR model character vocabulary does not match the runtime.")
        evaluation = config.get("evaluation") or {}
        if (int(evaluation.get("test_vehicles") or 0) < 6
                or evaluation.get("exact_match_accuracy") is None
                or evaluation.get("approved_for_production") is not True
                or evaluation.get("confidence_threshold_calibrated") is not True):
            raise PlateModelUnavailable("SELVA custom OCR model has not passed its held-out vehicle and confidence-calibration release gates.")
        ort = _onnxruntime()
        session = ort.InferenceSession(str(CUSTOM_CRNN_PATH), providers=["CPUExecutionProvider"])
        inputs = session.get_inputs()
        if len(inputs) != 1:
            raise PlateModelUnavailable("SELVA custom OCR model input contract is invalid.")
        input_shape = inputs[0].shape
        if len(input_shape) != 4 or input_shape[1:] != [3, 48, 512]:
            raise PlateModelUnavailable("SELVA custom OCR model must use input [N,3,48,512].")
        probe = np.zeros((1, 3, 48, 512), dtype=np.float32)
        output = session.run(None, {inputs[0].name: probe})[0]
        if output.ndim != 3 or output.shape[-1] != len(CUSTOM_CRNN_VOCAB) + 1:
            raise PlateModelUnavailable("SELVA custom OCR model output vocabulary is invalid.")
        info = {
            "backend": "selva_custom_crnn_onnx",
            "model_version": str(config.get("model_version") or "SELVA-CRNN-CTC-v1"),
            "confidence_threshold": float(config.get("confidence_threshold", 0.90)),
            "evaluation": evaluation,
            "license": "SELVA MOTORS custom model; training data ownership remains with SELVA MOTORS",
        }
        return session, info
    except PlateModelUnavailable:
        raise
    except Exception as exc:
        LOGGER.exception("SELVA custom CRNN model failed to load")
        raise PlateModelUnavailable("SELVA custom OCR model could not be loaded or self-tested. Contact Admin.") from exc


def _load_recognizer():
    """Prefer a validated SELVA-trained model; otherwise use the installed Awiros pretrained recognizer."""
    custom = _load_custom_crnn()
    if custom is not None:
        return custom
    return _load_model()


def _preprocess_custom_crnn_crop(crop: Image.Image) -> np.ndarray:
    """Aspect-preserving in-memory preprocessing for the SELVA CRNN input."""
    rgb = crop.convert("RGB")
    width, height = rgb.size
    if width < 2 or height < 2:
        raise PlateImageInvalid("Detected number plate crop is invalid.")
    target_h, target_w = 48, 512
    scale = target_h / float(height)
    new_w = max(1, min(target_w, int(round(width * scale))))
    resized = rgb.resize((new_w, target_h), Image.Resampling.BILINEAR)
    canvas = Image.new("RGB", (target_w, target_h), (127, 127, 127))
    canvas.paste(resized, (0, 0))
    array = np.asarray(canvas, dtype=np.float32) / 127.5 - 1.0
    return array.transpose(2, 0, 1)[None, ...].astype(np.float32)


def _ctc_decode_logits(logits: np.ndarray) -> tuple[str, float]:
    """Greedy CTC decoding with confidence from emitted nonblank characters only."""
    values = np.asarray(logits, dtype=np.float32)
    if values.ndim == 3:
        values = values[0]
    if values.ndim != 2 or values.shape[-1] != len(CUSTOM_CRNN_VOCAB) + 1:
        return "", 0.0
    shifted = values - values.max(axis=-1, keepdims=True)
    probs = np.exp(shifted)
    probs /= np.maximum(probs.sum(axis=-1, keepdims=True), 1e-12)
    ids = probs.argmax(axis=-1)
    emitted: list[str] = []
    confidences: list[float] = []
    previous = -1
    for index, (token, row) in enumerate(zip(ids.tolist(), probs)):
        if token != 0 and token != previous:
            emitted.append(CUSTOM_CRNN_VOCAB[token - 1])
            confidences.append(float(row[token]))
        previous = token
    if not emitted:
        return "", 0.0
    confidence = float(np.mean(confidences)) if confidences else 0.0
    return "".join(emitted), max(0.0, min(1.0, confidence))


def _recognize_custom_crnn(crop: Image.Image, loaded_model) -> tuple[str, float]:
    session, info = loaded_model
    tensor = _preprocess_custom_crnn_crop(crop)
    try:
        input_name = session.get_inputs()[0].name
        logits = session.run(None, {input_name: tensor})[0]
        return _ctc_decode_logits(logits)
    except Exception as exc:
        LOGGER.exception("SELVA custom CRNN inference failed")
        raise PlateModelUnavailable("SELVA custom OCR inference failed. Customer data was not changed; contact Admin.") from exc


def _recognize_crop(crop: Image.Image, loaded_model) -> tuple[str, float]:
    """Run the selected validated OCR recognizer on one internal plate crop."""
    if isinstance(loaded_model, tuple) and len(loaded_model) == 2 and isinstance(loaded_model[1], dict) and loaded_model[1].get("backend") == "selva_custom_crnn_onnx":
        return _recognize_custom_crnn(crop, loaded_model)
    model, paddle, post_process, _info = loaded_model
    tensor_array = _preprocess_awiros_crop(crop)
    try:
        tensor = paddle.to_tensor(tensor_array)
        with paddle.no_grad():
            predictions = model(tensor)
        if isinstance(predictions, dict):
            prediction_tensor = predictions.get("ctc")
            if prediction_tensor is None:
                prediction_tensor = next(iter(predictions.values()))
        elif isinstance(predictions, (list, tuple)):
            prediction_tensor = predictions[0]
        else:
            prediction_tensor = predictions
        post_result = post_process(prediction_tensor.numpy())
        if not post_result:
            return "", 0.0
        text, confidence = post_result[0]
        text = str(text or "").strip().upper()
        confidence = float(confidence)
        if not np.isfinite(confidence):
            confidence = 0.0
        return text, max(0.0, min(1.0, confidence))
    except PlateImageInvalid:
        raise
    except Exception as exc:
        LOGGER.exception("Awiros PP-OCRv5 inference failed")
        raise PlateModelUnavailable("Indian number-plate recognition failed. Customer data was not changed; contact Admin.") from exc


def check_ocr_readiness() -> dict[str, Any]:
    """Load detector and recognizer, then run one shape-level inference self-test."""
    detector = _load_detector()
    recognizer = _load_recognizer()
    try:
        _detector_candidates(detector, Image.new("RGB", (640, 640), "white"))
        dummy = Image.new("RGB", (320, 48), "white")
        _recognize_crop(dummy, recognizer)
    except PlateModelUnavailable:
        raise
    except Exception as exc:
        LOGGER.exception("Pretrained ANPR readiness self-test failed")
        raise PlateModelUnavailable("Indian number-plate OCR readiness test failed. Contact Admin.") from exc
    if isinstance(recognizer, tuple) and len(recognizer) == 2 and isinstance(recognizer[1], dict):
        recognizer_info = recognizer[1]
    else:
        recognizer_info = recognizer[3]
    return {
        "ready": True,
        "detector": f"{DETECTOR_REPO}@{DETECTOR_REVISION}",
        "recognizer": recognizer_info.get("model_version", AWIROS_MODEL_VERSION),
        "recognizer_license": recognizer_info.get("license", "Apache-2.0"),
        "weights_sha256": recognizer_info.get("weights_sha256", recognizer_info.get("model_sha256", AWIROS_MODEL_SHA256)),
        "confidence_threshold": float(recognizer_info.get("confidence_threshold", MIN_RECOGNITION_CONFIDENCE)),
        "recognizer_backend": recognizer_info.get("backend", "awi_ppocrv5"),
    }


def _crop_png_bytes(crop: Image.Image) -> bytes:
    output = BytesIO()
    crop.save(output, format="PNG", optimize=True)
    return output.getvalue()


def verify_plate_image(uploaded_bytes: bytes, expected_registration_number: str) -> dict[str, Any]:
    """Detect, read and compare one uploaded plate photo to the selected RTO record."""
    image, original_format, original_size = _open_uploaded_image(uploaded_bytes)
    expected = normalize_registration_number(expected_registration_number)
    if not expected:
        raise PlateImageInvalid("Selected customer has no saved Registration Number.")

    detector = _load_detector()
    model = _load_recognizer()
    crop, detection_confidence, detection_source = _extract_plate_crop(image, detector)
    prediction, sequence_confidence = _recognize_crop(crop, model)
    predicted = normalize_registration_number(prediction)
    model_info = model[1] if isinstance(model, tuple) and len(model) == 2 and isinstance(model[1], dict) else model[3]
    threshold = float(model_info.get("confidence_threshold", MIN_RECOGNITION_CONFIDENCE))
    common = {
        "prediction": predicted,
        "confidence": float(sequence_confidence),
        "detection_confidence": detection_confidence,
        "detection_source": detection_source,
        "plate_crop_png": _crop_png_bytes(crop),
        "model_version": model_info.get("model_version", AWIROS_MODEL_VERSION),
        "original_format": original_format,
        "original_size": list(original_size),
        "processing_size": list(image.size),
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
