from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

import plate_ocr
from plate_ocr import PlateImageInvalid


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
    assert box.tolist() == pytest.approx([160, 180, 480, 300])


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
    with pytest.raises(PlateImageInvalid, match="More than one number plate"):
        plate_ocr._extract_plate_crop(image, FakeDetector())


def test_detector_auto_provision_checks_sha_before_atomic_publish(monkeypatch, tmp_path):
    data = b"mock detector binary"
    digest = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(plate_ocr, "DETECTOR_PATH", tmp_path / "detector.onnx")
    monkeypatch.setattr(plate_ocr, "DETECTOR_SHA256", digest)

    class FakeResponse:
        def __init__(self):
            self._parts = [data[:5], data[5:], b""]
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self, _size): return self._parts.pop(0)

    monkeypatch.setattr(plate_ocr.urllib.request, "urlopen", lambda *_a, **_k: FakeResponse())
    result = plate_ocr._ensure_detector_file()
    assert result.read_bytes() == data
    assert result.name == "detector.onnx"


def test_detector_auto_provision_rejects_bad_hash(monkeypatch, tmp_path):
    data = b"tampered detector binary"
    monkeypatch.setattr(plate_ocr, "DETECTOR_PATH", tmp_path / "detector.onnx")
    monkeypatch.setattr(plate_ocr, "DETECTOR_SHA256", "0" * 64)

    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self, _size):
            nonlocal data
            chunk, data = data, b""
            return chunk

    monkeypatch.setattr(plate_ocr.urllib.request, "urlopen", lambda *_a, **_k: FakeResponse())
    with pytest.raises(plate_ocr.PlateModelUnavailable, match="integrity"):
        plate_ocr._ensure_detector_file()
    assert not (tmp_path / "detector.onnx").exists()


def test_custom_training_vehicle_split_keeps_all_photos_of_one_vehicle_together():
    from ocr_training.train_crnn import _group_split
    rows = []
    for vehicle in range(30):
        rows.append({"filename": f"{vehicle}_a.jpg", "registration_number": f"TN51AB{vehicle:04d}", "physical_vehicle_id": f"v{vehicle}"})
        rows.append({"filename": f"{vehicle}_b.jpg", "registration_number": f"TN51AB{vehicle:04d}", "physical_vehicle_id": f"v{vehicle}"})
    train, validation, test, groups = _group_split(rows, seed=9)
    group_sets = [set(groups["train"]), set(groups["validation"]), set(groups["test"])]
    assert not (group_sets[0] & group_sets[1] or group_sets[0] & group_sets[2] or group_sets[1] & group_sets[2])
    for collection, ids in ((train, group_sets[0]), (validation, group_sets[1]), (test, group_sets[2])):
        assert {row["physical_vehicle_id"] for row in collection} == ids


def test_training_report_still_blocks_unverified_uploaded_dataset():
    from ocr_training.validate_dataset import validate_dataset
    labels = Path(__file__).resolve().parents[1] / "ocr_training" / "data" / "labels.csv"
    report = validate_dataset(labels, min_unique_vehicles=30)
    assert report["total_rows"] == 10
    assert report["valid_images"] == 10
    assert report["verified_labels"] == 0
    assert report["unverified_labels"] == 10
    assert report["unique_physical_vehicles"] == 10
    assert report["training_allowed"] is False


def test_new_staff_message_does_not_request_training_photos():
    message = plate_ocr.PlateModelUnavailable.__doc__ or ""
    source = Path(plate_ocr.__file__).read_text(encoding="utf-8")
    assert "provide verified labelled vehicle images and train/evaluate the model first" not in source
    assert "contact Admin" in source
