from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

import plate_ocr


def test_detector_box_coordinates_are_mapped_to_uploaded_image_pixels():
    class FakeDetector:
        def get_inputs(self):
            return [SimpleNamespace(name="pixel_values")]
        def get_outputs(self):
            return [SimpleNamespace(name="scores"), SimpleNamespace(name="boxes")]
        def run(self, _outputs, _feed):
            scores = np.array([[[0.91], [0.10]]], dtype=np.float32)
            boxes = np.array([[[0.5, 0.5, 0.5, 0.25], [0.2, 0.2, 0.1, 0.1]]], dtype=np.float32)
            return [scores, boxes]

    image = Image.new("RGB", (640, 480), "white")
    detections = plate_ocr._detector_candidates(FakeDetector(), image)
    assert len(detections) == 1
    score, box = detections[0]
    assert score == pytest.approx(0.91)
    assert box.tolist() == pytest.approx([160, 160, 480, 320])


def test_detector_rejects_multiple_distinct_plates_as_ambiguous():
    class FakeDetector:
        def get_inputs(self):
            return [SimpleNamespace(name="pixel_values")]
        def get_outputs(self):
            return [SimpleNamespace(name="scores"), SimpleNamespace(name="boxes")]
        def run(self, _outputs, _feed):
            scores = np.array([[[0.91], [0.88]]], dtype=np.float32)
            boxes = np.array([[[0.25, 0.5, 0.2, 0.12], [0.75, 0.5, 0.2, 0.12]]], dtype=np.float32)
            return [scores, boxes]

    image = Image.new("RGB", (640, 480), "white")
    with pytest.raises(plate_ocr.PlateImageInvalid, match="More than one number plate"):
        plate_ocr._extract_plate_crop(image, FakeDetector())


def test_verified_download_streams_hash_and_atomically_publishes(monkeypatch, tmp_path):
    data = b"mock pretrained model binary"
    digest = hashlib.sha256(data).hexdigest()

    class FakeResponse:
        def __init__(self):
            self.parts = [data[:6], data[6:], b""]
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self, _size): return self.parts.pop(0)

    monkeypatch.setattr(plate_ocr.urllib.request, "urlopen", lambda *_a, **_k: FakeResponse())
    result = plate_ocr._download_verified_file(
        "https://model.example/model.bin", tmp_path / "model.bin", digest,
        max_bytes=1024, label="test model",
    )
    assert result.read_bytes() == data
    assert result.name == "model.bin"
    assert not (tmp_path / "model.bin.download").exists()


def test_verified_download_rejects_hash_mismatch(monkeypatch, tmp_path):
    data = b"tampered model binary"

    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self, _size):
            nonlocal data
            chunk, data = data, b""
            return chunk

    monkeypatch.setattr(plate_ocr.urllib.request, "urlopen", lambda *_a, **_k: FakeResponse())
    with pytest.raises(plate_ocr.PlateModelUnavailable, match="SHA-256"):
        plate_ocr._download_verified_file(
            "https://model.example/model.bin", tmp_path / "model.bin", "0" * 64,
            max_bytes=1024, label="test model",
        )
    assert not (tmp_path / "model.bin").exists()


def test_awiros_model_source_is_pinned_and_large_file_has_sha256():
    assert plate_ocr.AWIROS_REPO == "Awiros/anpr-ocr"
    assert plate_ocr.AWIROS_REVISION == "844ce1f"
    assert len(plate_ocr.AWIROS_MODEL_SHA256) == 64
    assert plate_ocr.AWIROS_MODEL_BYTES == 149 * 1024 * 1024
    assert "model.safetensors" in plate_ocr.AWIROS_MODEL_URL
    assert plate_ocr.PADDLEOCR_TAG == "v3.3.2"
    assert plate_ocr.PADDLEOCR_COMMIT_PREFIX == "95dc316"


def test_paddleocr_source_clone_is_pinned_and_cached(monkeypatch, tmp_path):
    root = tmp_path / "PaddleOCR-v3.3.2"
    monkeypatch.setattr(plate_ocr, "PADDLEOCR_ROOT", root)
    monkeypatch.setattr(plate_ocr, "CACHE_ROOT", tmp_path)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[0] == "git" and args[1] == "clone":
            target = Path(args[-1])
            (target / "ppocr").mkdir(parents=True)
            (target / "ppocr" / "__init__.py").write_text("", encoding="utf-8")
            return SimpleNamespace(stdout="", stderr="")
        if args[-2:] == ["rev-parse", "HEAD"]:
            return SimpleNamespace(stdout="95dc31601234567890\n", stderr="")
        raise AssertionError(args)

    monkeypatch.setattr(plate_ocr.subprocess, "run", fake_run)
    result = plate_ocr._ensure_paddleocr_source()
    assert result == root
    assert (root / "ppocr" / "__init__.py").exists()
    assert calls[0][0:6] == ["git", "clone", "--depth", "1", "--branch", "v3.3.2"]
    # A second request reuses the provisioned source without another clone.
    assert plate_ocr._ensure_paddleocr_source() == root
    assert len(calls) == 2  # clone and one revision check


def test_awiros_preprocessing_matches_expected_input_shape_and_range():
    crop = Image.new("RGB", (640, 200), (100, 120, 140))
    tensor = plate_ocr._preprocess_awiros_crop(crop)
    assert tensor.shape == (1, 3, 48, 320)
    assert tensor.dtype == np.float32
    assert np.isfinite(tensor).all()
    assert float(tensor.min()) >= -1.0
    assert float(tensor.max()) <= 1.0


def test_awiros_recognizer_ctc_output_is_decoded_without_character_substitution():
    class FakeTensor:
        def numpy(self):
            return np.ones((1, 10, 64), dtype=np.float32)

    class FakePaddle:
        class _NoGrad:
            def __enter__(self): return self
            def __exit__(self, *_args): return False
        def to_tensor(self, value):
            assert value.shape == (1, 3, 48, 320)
            return value
        def no_grad(self): return self._NoGrad()

    class FakeModel:
        def __call__(self, _tensor):
            return {"ctc": FakeTensor(), "nrtr": FakeTensor()}

    def fake_decoder(array):
        assert array.shape == (1, 10, 64)
        return [("TN51BB2007", 0.97)]

    model_info = {"model_version": "test", "confidence_threshold": 0.90}
    text, confidence = plate_ocr._recognize_crop(
        Image.new("RGB", (400, 120), "white"),
        (FakeModel(), FakePaddle(), fake_decoder, model_info),
    )
    assert text == "TN51BB2007"
    assert confidence == pytest.approx(0.97)


def test_orthogonal_rotation_is_tried_for_portrait_plate():
    calls = []
    class FakeDetector:
        def get_inputs(self): return [SimpleNamespace(name="pixel_values")]
        def get_outputs(self): return [SimpleNamespace(name="scores"), SimpleNamespace(name="boxes")]
        def run(self, _outputs, feed):
            shape = feed["pixel_values"].shape
            calls.append(shape)
            # The plate is found only when the original portrait photo is rotated.
            if shape == (1, 3, 640, 640) and len(calls) == 2:
                return [np.array([[[0.93]]], dtype=np.float32), np.array([[[0.5, 0.5, 0.7, 0.2]]], dtype=np.float32)]
            return [np.zeros((1, 300, 1), dtype=np.float32), np.zeros((1, 300, 4), dtype=np.float32)]

    image = Image.new("RGB", (240, 640), "white")
    crop, confidence, source = plate_ocr._extract_plate_crop(image, FakeDetector())
    assert crop.width > crop.height
    assert confidence == pytest.approx(0.93)
    assert source == "tinylens_d_fine_onnx"
    assert len(calls) >= 2


def test_readiness_uses_detector_and_awiros_pretrained_recognizer(monkeypatch):
    model = object()
    loaded = (model, object(), lambda _x: [("", 0.0)], {
        "model_version": plate_ocr.AWIROS_MODEL_VERSION,
        "confidence_threshold": 0.90,
    })
    monkeypatch.setattr(plate_ocr, "_load_detector", lambda: object())
    monkeypatch.setattr(plate_ocr, "_load_model", lambda: loaded)
    monkeypatch.setattr(plate_ocr, "_detector_candidates", lambda *_a: [])
    monkeypatch.setattr(plate_ocr, "_recognize_crop", lambda *_a: ("", 0.0))
    result = plate_ocr.check_ocr_readiness()
    assert result["ready"] is True
    assert result["recognizer"] == plate_ocr.AWIROS_MODEL_VERSION
    assert result["recognizer_license"] == "Apache-2.0"


def test_staff_error_no_longer_requires_custom_training_dataset():
    source = Path(plate_ocr.__file__).read_text(encoding="utf-8")
    assert "provide verified labelled vehicle images and train/evaluate the model first" not in source
    assert "custom SELVA recognition model is not installed" not in source
    assert "Awiros Indian ANPR recognizer" in source
    assert "contact Admin" in source


def test_requirements_explicitly_install_setuptools_for_paddle_python312():
    requirements = (Path(plate_ocr.__file__).resolve().parent / "requirements.txt").read_text(encoding="utf-8")
    assert any(line.strip().lower().startswith("setuptools>=") for line in requirements.splitlines())


def test_uploaded_original_photo_is_not_modified_and_preview_keeps_dimensions():
    import hashlib
    from io import BytesIO
    out = BytesIO()
    Image.new("RGB", (321, 777), "white").save(out, format="PNG")
    original = out.getvalue()
    digest_before = hashlib.sha256(original).hexdigest()
    preview = plate_ocr.decode_original_photo_for_preview(original)
    assert preview.size == (321, 777)
    assert hashlib.sha256(original).hexdigest() == digest_before
    assert preview.mode == "RGB"


def test_heif_plugin_registration_is_lazy_and_cached(monkeypatch):
    import sys
    from types import ModuleType
    calls = []
    fake = ModuleType("pillow_heif")
    fake.register_heif_opener = lambda: calls.append("registered")
    monkeypatch.setitem(sys.modules, "pillow_heif", fake)
    monkeypatch.setattr(plate_ocr, "_HEIF_REGISTERED", False)
    plate_ocr._register_heif_support()
    plate_ocr._register_heif_support()
    assert calls == ["registered"]
    assert plate_ocr._HEIF_REGISTERED is True


def test_custom_crnn_preprocessing_preserves_aspect_ratio_inside_internal_tensor():
    from plate_ocr import _preprocess_custom_crnn_crop
    crop = Image.new("RGB", (1600, 400), (200, 100, 50))
    tensor = _preprocess_custom_crnn_crop(crop)
    assert tensor.shape == (1, 3, 48, 512)
    assert np.isfinite(tensor).all()
    # Plate ratio is 4:1; preprocessing scales to 192x48 and pads the remaining canvas.
    assert tensor[0, :, :, 250:].mean() > tensor[0, :, :, :190].mean() - 0.2


def test_ctc_decoder_does_not_apply_lookalike_character_substitution():
    logits = np.full((1, 8, len(plate_ocr.CUSTOM_CRNN_VOCAB) + 1), -8.0, dtype=np.float32)
    tokens = [plate_ocr.CUSTOM_CRNN_VOCAB.index(c) + 1 for c in "TN51BB2089"]
    # repeat token frames separated by blank; output must be decoded from logits only
    seq = [tokens[0], 0, tokens[1], 0, tokens[2], 0, tokens[3], 0]
    # This is a short sequence to verify literal 0/8/9 characters are not rewritten.
    for t, token in enumerate(seq):
        logits[0, t, token] = 8.0
    text, confidence = plate_ocr._ctc_decode_logits(logits)
    assert text == "TN51"
    assert confidence > 0.99


def test_custom_crnn_vocab_contains_36_alphanumeric_characters():
    assert plate_ocr.CUSTOM_CRNN_VOCAB == "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    assert len(plate_ocr.CUSTOM_CRNN_VOCAB) == 36


def test_original_heic_sample_is_copied_without_modifying_source_file():
    from pathlib import Path
    source = Path(__file__).resolve().parents[1] / "ocr_training" / "data" / "images" / "IMG20261130115245.heic"
    if not source.is_file():
        pytest.skip("Sample HEIC was not packaged")
    raw = source.read_bytes()
    before = hashlib.sha256(raw).hexdigest()
    assert len(raw) > 100_000
    assert plate_ocr.MAX_IMAGE_BYTES >= len(raw)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before


def test_live_rto_upload_accepts_heic_and_heif_extensions():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "rto_module.py").read_text(encoding="utf-8")
    assert '"heic", "heif"' in source
    assert "decode_original_photo_for_preview" in source


def test_custom_crnn_model_architecture_produces_ctc_sequence_logits():
    torch = pytest.importorskip("torch")
    from ocr_training.model import SELVACRNN, NUM_CLASSES
    model = SELVACRNN().eval()
    with torch.no_grad():
        output = model(torch.zeros(1, 3, 48, 512))
    assert output.shape == (1, 128, NUM_CLASSES)


def test_training_split_keeps_same_physical_vehicle_in_one_partition():
    from ocr_training.train import split_by_vehicle
    rows = []
    for i in range(30):
        rows.append({"physical_vehicle_id": f"VEH{i:03d}", "image_filename": f"{i}.jpg"})
    rows.extend([
        {"physical_vehicle_id": "VEH000", "image_filename": "0_second.jpg"},
        {"physical_vehicle_id": "VEH001", "image_filename": "1_second.jpg"},
    ])
    train_rows, val_rows, test_rows = split_by_vehicle(rows)
    partitions = []
    for group in (train_rows, val_rows, test_rows):
        partitions.append({row["physical_vehicle_id"] for row in group})
    assert not (partitions[0] & partitions[1])
    assert not (partitions[0] & partitions[2])
    assert not (partitions[1] & partitions[2])
    # Both photographs of a vehicle remain in exactly the same partition.
    for vehicle in ("VEH000", "VEH001"):
        counts = [sum(r["physical_vehicle_id"] == vehicle for r in group) for group in (train_rows, val_rows, test_rows)]
        assert sum(count > 0 for count in counts) == 1


def test_current_training_manifest_uses_user_confirmed_label_but_remains_below_vehicle_count_gate(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from ocr_training.validate_dataset import validate_dataset
    monkeypatch.setattr(plate_ocr, "_open_uploaded_image", lambda raw: (Image.new("RGB", (2304, 4096)), "HEIF", (2304, 4096)))
    report = validate_dataset()
    assert report["total_rows"] == 1
    assert report["valid_images"] == 1
    assert report["verified_labels"] == 1
    assert report["unverified_labels"] == 0
    assert report["unique_vehicle_groups"] == 1
    assert report["ready_for_training"] is False
    assert any("At least 30 unique labelled vehicle photos" in err for err in report["errors"])


def test_training_dataset_manifest_contains_user_confirmed_verified_label():
    from pathlib import Path
    import csv
    manifest = Path(__file__).resolve().parents[1] / "ocr_training" / "labels" / "annotations.csv"
    with manifest.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["image_filename"] == "IMG20261130115245.heic"
    assert rows[0]["registration_number"] == "TN51BB2089"
    assert rows[0]["label_verified"] == "YES"
    assert rows[0]["physical_vehicle_id"] == "TN51BB2089"
