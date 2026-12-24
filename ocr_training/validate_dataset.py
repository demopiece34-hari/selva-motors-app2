"""Validate labelled OCR images and report whether training is permitted."""
from __future__ import annotations
import argparse
import csv
import hashlib
import json
from pathlib import Path
from PIL import Image, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent
DEFAULT_LABELS = ROOT / "data" / "labels.csv"
DEFAULT_REPORT = ROOT / "dataset_validation_report.json"


def validate_dataset(labels_path: Path = DEFAULT_LABELS, *, min_unique_vehicles: int = 30) -> dict:
    image_dir = labels_path.parent / "images"
    try:
        labels_display = str(labels_path.resolve().relative_to(ROOT.resolve()))
    except Exception:
        labels_display = labels_path.name
    report = {
        "labels_file": labels_display, "total_rows": 0, "valid_images": 0,
        "verified_labels": 0, "unverified_labels": 0, "unique_physical_vehicles": 0,
        "duplicate_image_hashes": [], "invalid_images": [], "missing_images": [],
        "empty_labels": [], "unverified_label_files": [], "duplicate_vehicle_labels": [],
        "min_unique_vehicles_for_training": min_unique_vehicles, "training_allowed": False,
        "blocking_reasons": [],
    }
    if not labels_path.exists():
        report["blocking_reasons"].append("labels.csv is missing")
        return report
    with labels_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    report["total_rows"] = len(rows)
    hashes: dict[str, str] = {}
    physical: dict[str, str] = {}
    seen_files: set[str] = set()
    for item in rows:
        filename = (item.get("filename") or "").strip()
        label = (item.get("registration_number") or "").strip().upper().replace(" ", "").replace("-", "")
        vehicle_id = (item.get("physical_vehicle_id") or "").strip()
        verified = (item.get("label_verified") or "").strip().upper() in {"YES", "TRUE", "1"}
        if not filename or filename in seen_files:
            report["blocking_reasons"].append(f"missing or duplicate filename row: {filename or '<empty>'}")
            continue
        seen_files.add(filename)
        if not label:
            report["empty_labels"].append(filename)
        if not vehicle_id:
            report["blocking_reasons"].append(f"missing physical_vehicle_id: {filename}")
        elif vehicle_id in physical and physical[vehicle_id] != label:
            report["duplicate_vehicle_labels"].append({"physical_vehicle_id": vehicle_id, "files": [physical[vehicle_id], filename], "labels": [label]})
        else:
            physical[vehicle_id] = label
        if not verified:
            report["unverified_labels"] += 1
            report["unverified_label_files"].append(filename)
        else:
            report["verified_labels"] += 1
        path = image_dir / filename
        if not path.exists():
            report["missing_images"].append(filename)
            continue
        try:
            with Image.open(path) as image:
                image.verify()
            with Image.open(path) as image:
                if image.width < 80 or image.height < 20:
                    raise ValueError("image dimensions are too small")
            report["valid_images"] += 1
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest in hashes:
                report["duplicate_image_hashes"].append({"first": hashes[digest], "duplicate": filename})
            else:
                hashes[digest] = filename
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            report["invalid_images"].append({"filename": filename, "error": str(exc)})
    report["unique_physical_vehicles"] = len({(item.get("physical_vehicle_id") or "").strip() for item in rows if (item.get("physical_vehicle_id") or "").strip()})
    if report["unverified_labels"]:
        report["blocking_reasons"].append(f"{report['unverified_labels']} labels are not manually verified")
    if report["empty_labels"]:
        report["blocking_reasons"].append("one or more registration labels are empty")
    if report["missing_images"] or report["invalid_images"]:
        report["blocking_reasons"].append("one or more image files are missing or invalid")
    if report["duplicate_image_hashes"]:
        report["blocking_reasons"].append("duplicate image files must be resolved before splitting")
    if report["duplicate_vehicle_labels"]:
        report["blocking_reasons"].append("same physical_vehicle_id has conflicting labels")
    if report["unique_physical_vehicles"] < min_unique_vehicles:
        report["blocking_reasons"].append(
            f"only {report['unique_physical_vehicles']} unique physical vehicles; at least {min_unique_vehicles} are required"
        )
    report["training_allowed"] = not report["blocking_reasons"] and report["valid_images"] == report["total_rows"]
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    parser.add_argument("--min-vehicles", type=int, default=30)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args()
    report = validate_dataset(args.labels, min_unique_vehicles=args.min_vehicles)
    args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["training_allowed"] else 2

if __name__ == "__main__":
    raise SystemExit(main())
