from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
IMAGES_DIR = ROOT / "data" / "images"
MANIFEST = ROOT / "labels" / "annotations.csv"
REPORT_PATH = ROOT / "output" / "dataset_validation_report.json"
SUPPORTED = {".jpg", ".jpeg", ".png", ".heic", ".heif"}


def normalize_label(value: str) -> str:
    return re.sub(r"[\s-]+", "", str(value or "")).upper()


def validate_dataset(manifest_path: Path = MANIFEST) -> dict[str, Any]:
    from plate_ocr import _open_uploaded_image, PlateImageInvalid, PlateModelUnavailable

    report: dict[str, Any] = {
        "manifest": str(manifest_path.relative_to(PROJECT_ROOT)) if manifest_path.is_relative_to(PROJECT_ROOT) else str(manifest_path),
        "total_rows": 0, "valid_images": 0, "verified_labels": 0,
        "unverified_labels": 0, "missing_labels": [], "invalid_images": [],
        "duplicate_images": [], "conflicting_duplicate_images": [],
        "missing_files": [], "unique_vehicle_groups": 0, "ready_for_training": False,
        "errors": [],
    }
    if not manifest_path.is_file():
        report["errors"].append(f"Manifest not found: {manifest_path}")
        return report

    hashes: dict[str, tuple[str, str]] = {}
    groups: set[str] = set()
    group_labels: dict[str, str] = {}
    with manifest_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"image_filename", "registration_number", "physical_vehicle_id", "label_verified"}
        if not required.issubset(set(reader.fieldnames or [])):
            report["errors"].append("Manifest must contain image_filename, registration_number, physical_vehicle_id, label_verified.")
            return report
        for line_no, row in enumerate(reader, start=2):
            report["total_rows"] += 1
            filename = (row.get("image_filename") or "").strip()
            label = normalize_label(row.get("registration_number") or "")
            physical_id = (row.get("physical_vehicle_id") or "").strip()
            verified = (row.get("label_verified") or "").strip().upper() == "YES"
            if not filename:
                report["errors"].append(f"Line {line_no}: image_filename is blank.")
                continue
            path = IMAGES_DIR / filename
            if path.suffix.lower() not in SUPPORTED:
                report["invalid_images"].append({"file": filename, "reason": "Unsupported extension"})
                continue
            if not path.is_file():
                report["missing_files"].append(filename)
                continue
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if digest in hashes:
                old_file, old_label = hashes[digest]
                item = {"file": filename, "duplicate_of": old_file}
                if label and old_label and label != old_label:
                    report["conflicting_duplicate_images"].append(item)
                else:
                    report["duplicate_images"].append(item)
                continue
            hashes[digest] = (filename, label)
            try:
                image, _fmt, _size = _open_uploaded_image(raw)
                image.close()
                report["valid_images"] += 1
            except Exception as exc:
                report["invalid_images"].append({"file": filename, "reason": str(exc)})
                continue
            if not label:
                report["missing_labels"].append(filename)
            if not verified:
                report["unverified_labels"] += 1
            elif not re.fullmatch(r"[A-Z0-9]{6,12}", label):
                report["errors"].append(f"Line {line_no}: Registration Number label must be 6–12 A-Z/0-9 characters after normalization.")
            elif not physical_id:
                report["errors"].append(f"Line {line_no}: physical_vehicle_id is required for verified label {label}.")
            else:
                normalized_group = physical_id.casefold()
                existing_group_label = group_labels.get(normalized_group)
                if existing_group_label and existing_group_label != label:
                    report["errors"].append(
                        f"Line {line_no}: physical_vehicle_id {physical_id} has conflicting labels "
                        f"{existing_group_label} and {label}. Correct the manifest before training."
                    )
                else:
                    group_labels[normalized_group] = label
                    report["verified_labels"] += 1
                    groups.add(normalized_group)

    report["unique_vehicle_groups"] = len(groups)
    if report["total_rows"] == 0:
        report["errors"].append("No dataset rows were found.")
    if report["missing_labels"]:
        report["errors"].append("Every training image requires a manually verified Registration Number label.")
    if report["unverified_labels"]:
        report["errors"].append("Unverified labels cannot be used for training.")
    if report["duplicate_images"] or report["conflicting_duplicate_images"]:
        report["errors"].append("Duplicate image content must be resolved before training.")
    report["ready_for_training"] = (
        report["valid_images"] >= 30
        and report["verified_labels"] == report["valid_images"]
        and report["unique_vehicle_groups"] >= 30
        and not report["errors"]
        and not report["missing_files"]
        and not report["invalid_images"]
    )
    if report["valid_images"] < 30:
        report["errors"].append("At least 30 unique labelled vehicle photos are required by this project's initial training gate; more varied data is recommended for generalization.")
    if report["unique_vehicle_groups"] < 30:
        report["errors"].append("At least 30 unique physical_vehicle_id groups are required for a held-out vehicle test split.")
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--report", type=Path, default=REPORT_PATH)
    args = parser.parse_args()
    report = validate_dataset(args.manifest)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["ready_for_training"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
