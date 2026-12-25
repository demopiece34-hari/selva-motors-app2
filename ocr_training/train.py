from __future__ import annotations

import argparse
import csv
import json
import random
import shutil
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
IMAGES_DIR = ROOT / "data" / "images"
MANIFEST = ROOT / "labels" / "annotations.csv"
WORK_DIR = ROOT / "work" / "plate_crops"
OUTPUT_DIR = ROOT / "output"
MODEL_DIR = PROJECT_ROOT / "ocr_models"
MIN_UNIQUE_VEHICLES = 30
SEED = 2026


def levenshtein(a: str, b: str) -> int:
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            current.append(min(current[-1] + 1, previous[j] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def substitution_errors(expected: str, predicted: str) -> list[tuple[str, str]]:
    """Return aligned substitutions using edit-distance backtracking."""
    n, m = len(expected), len(predicted)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1): dp[i][0] = i
    for j in range(m + 1): dp[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            dp[i][j] = min(
                dp[i - 1][j] + 1,
                dp[i][j - 1] + 1,
                dp[i - 1][j - 1] + (expected[i - 1] != predicted[j - 1]),
            )
    errors = []
    i, j = n, m
    while i > 0 and j > 0:
        if expected[i - 1] == predicted[j - 1] and dp[i][j] == dp[i - 1][j - 1]:
            i -= 1; j -= 1
        elif dp[i][j] == dp[i - 1][j - 1] + 1:
            errors.append((expected[i - 1], predicted[j - 1]))
            i -= 1; j -= 1
        elif dp[i][j] == dp[i - 1][j] + 1:
            i -= 1
        else:
            j -= 1
    return errors


def split_by_vehicle(rows: list[dict], seed: int = SEED):
    groups = defaultdict(list)
    for row in rows:
        groups[row["physical_vehicle_id"].casefold()].append(row)
    keys = sorted(groups)
    random.Random(seed).shuffle(keys)
    if len(keys) < MIN_UNIQUE_VEHICLES:
        raise RuntimeError(f"Training blocked: {len(keys)} unique vehicles; at least {MIN_UNIQUE_VEHICLES} are required by this initial split gate.")
    n_test = max(6, round(len(keys) * 0.20))
    n_val = max(3, round(len(keys) * 0.10))
    if n_test + n_val >= len(keys):
        raise RuntimeError("Not enough unique vehicles for separate train/validation/test groups.")
    test_keys = set(keys[:n_test])
    val_keys = set(keys[n_test:n_test+n_val])
    train_keys = set(keys[n_test+n_val:])
    return (
        [r for r in rows if r["physical_vehicle_id"].casefold() in train_keys],
        [r for r in rows if r["physical_vehicle_id"].casefold() in val_keys],
        [r for r in rows if r["physical_vehicle_id"].casefold() in test_keys],
    )


def load_verified_rows():
    import csv
    from ocr_training.validate_dataset import validate_dataset
    report = validate_dataset(MANIFEST)
    if not report.get("ready_for_training"):
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        (OUTPUT_DIR / "dataset_validation_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        raise RuntimeError("Training blocked: dataset validation failed. See ocr_training/output/dataset_validation_report.json")
    with MANIFEST.open("r", encoding="utf-8-sig", newline="") as handle:
        return [r for r in csv.DictReader(handle) if (r.get("label_verified") or "").strip().upper() == "YES"]


def prepare_plate_crops(rows: list[dict]):
    """Use the same plate detector as live inference; original photos stay untouched."""
    from plate_ocr import _load_detector, _extract_plate_crop, _open_uploaded_image
    detector = _load_detector()
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    prepared = []
    for row in rows:
        original = (IMAGES_DIR / row["image_filename"]).read_bytes()
        image, _fmt, _size = _open_uploaded_image(original)
        crop, _score, _source = _extract_plate_crop(image, detector)
        crop_path = WORK_DIR / f"{Path(row['image_filename']).stem}.png"
        crop.save(crop_path, format="PNG")
        prepared.append({**row, "crop_path": str(crop_path)})
    return prepared


def _encode_label(label: str, char_to_index: dict[str, int]) -> list[int]:
    return [char_to_index[c] for c in label]


def _build_dataset(rows, training: bool):
    import torch
    from torch.utils.data import Dataset
    from ocr_training.model import preprocess_crop, augment_crop, normalize_label, CHAR_TO_INDEX

    class PlateDataset(Dataset):
        def __init__(self, data):
            self.data = data
            self.training = training
            self.rng = random.Random(SEED + (1 if training else 2))
        def __len__(self): return len(self.data)
        def __getitem__(self, index):
            row = self.data[index]
            image = Image.open(row["crop_path"]).convert("RGB")
            if self.training:
                image = augment_crop(image, self.rng)
            tensor = torch.from_numpy(preprocess_crop(image))
            label = normalize_label(row["registration_number"])
            target = torch.tensor(_encode_label(label, CHAR_TO_INDEX), dtype=torch.long)
            return tensor, target, label
    return PlateDataset(rows)


def _collate(batch):
    import torch
    images = torch.stack([item[0] for item in batch])
    targets = torch.cat([item[1] for item in batch])
    target_lengths = torch.tensor([len(item[1]) for item in batch], dtype=torch.long)
    labels = [item[2] for item in batch]
    return images, targets, target_lengths, labels


def _decode(logits: np.ndarray, vocab: str):
    values = np.asarray(logits, dtype=np.float32)
    shifted = values - values.max(axis=-1, keepdims=True)
    probabilities = np.exp(shifted)
    probabilities /= np.maximum(probabilities.sum(axis=-1, keepdims=True), 1e-12)
    ids = probabilities.argmax(axis=-1)
    text, conf, previous = [], [], -1
    for idx, row in zip(ids.tolist(), probabilities):
        if idx and idx != previous:
            text.append(vocab[idx - 1])
            conf.append(float(row[idx]))
        previous = idx
    return "".join(text), float(np.mean(conf)) if conf else 0.0


def compute_ctc_loss(model, loader, device, criterion):
    import torch
    model.eval()
    losses = []
    with torch.no_grad():
        for images, targets, target_lengths, _labels in loader:
            images = images.to(device)
            targets = targets.to(device)
            logits = model(images)
            log_probs = logits.log_softmax(dim=-1).transpose(0, 1)
            input_lengths = torch.full((images.size(0),), logits.size(1), dtype=torch.long)
            losses.append(float(criterion(log_probs, targets, input_lengths, target_lengths).detach().cpu()))
    return float(np.mean(losses)) if losses else float("inf")


def evaluate(model, loader, device, vocab):
    import torch
    model.eval()
    exact = 0
    chars = 0
    errors = 0
    total = 0
    confidence_rows = []
    substitutions = defaultdict(int)
    with torch.no_grad():
        for images, _targets, _lengths, labels in loader:
            logits = model(images.to(device)).cpu().numpy()
            for output, label in zip(logits, labels):
                pred, confidence = _decode(output, vocab)
                distance = levenshtein(pred, label)
                total += 1
                exact += int(pred == label)
                errors += distance
                chars += len(label)
                for expected_char, predicted_char in substitution_errors(label, pred):
                    substitutions[f"{expected_char}->{predicted_char}"] += 1
                confidence_rows.append({"expected": label, "predicted": pred, "confidence": confidence, "exact": pred == label, "cer": distance / max(1, len(label))})
    return {
        "samples": total,
        "exact_matches": exact,
        "exact_match_accuracy": exact / max(1, total),
        "character_error_rate": errors / max(1, chars),
        "character_accuracy": max(0.0, 1.0 - errors / max(1, chars)),
        "common_character_substitutions": sorted(substitutions.items(), key=lambda item: item[1], reverse=True),
        "per_sample": confidence_rows,
    }


def calibrate_confidence_threshold(validation_rows):
    """Select a threshold from validation outputs; never infer a threshold from test data."""
    if len(validation_rows) < 5:
        return 0.99, False, {"reason": "Fewer than five validation samples; confidence threshold cannot be calibrated reliably."}
    best = None
    for threshold in np.arange(0.50, 1.00, 0.01):
        accepted = [row for row in validation_rows if row["confidence"] >= float(threshold)]
        if len(accepted) < 5:
            continue
        precision = sum(bool(row["exact"]) for row in accepted) / len(accepted)
        if precision >= 0.99:
            best = (float(round(threshold, 2)), len(accepted), float(precision))
            break
    if best is None:
        return 0.99, False, {"reason": "No validation threshold reached 99% exact-match precision with at least five accepted samples."}
    return best[0], True, {"accepted_validation_samples": best[1], "accepted_exact_match_precision": best[2]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--epochs", type=int, default=80)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--learning-rate", type=float, default=0.0005)
    args = parser.parse_args()

    import torch
    from torch import nn
    from torch.utils.data import DataLoader
    from ocr_training.model import SELVACRNN, VOCAB, NUM_CLASSES

    rows = load_verified_rows()
    train_rows, val_rows, test_rows = split_by_vehicle(rows)
    prepared = prepare_plate_crops(rows)
    crop_by_name = {row["image_filename"]: row["crop_path"] for row in prepared}
    for group in (train_rows, val_rows, test_rows):
        for row in group:
            row["crop_path"] = crop_by_name[row["image_filename"]]

    train_loader = DataLoader(_build_dataset(train_rows, True), batch_size=args.batch_size, shuffle=True, collate_fn=_collate)
    val_loader = DataLoader(_build_dataset(val_rows, False), batch_size=args.batch_size, shuffle=False, collate_fn=_collate)
    test_loader = DataLoader(_build_dataset(test_rows, False), batch_size=args.batch_size, shuffle=False, collate_fn=_collate)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model = SELVACRNN(NUM_CLASSES).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.learning_rate, weight_decay=1e-4)
    criterion = nn.CTCLoss(blank=0, zero_infinity=True)
    best_val = float("inf")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    best_path = OUTPUT_DIR / "selva_crnn_best.pth"

    for epoch in range(1, args.epochs + 1):
        model.train()
        losses = []
        for images, targets, target_lengths, _labels in train_loader:
            images = images.to(device)
            targets = targets.to(device)
            optimizer.zero_grad(set_to_none=True)
            logits = model(images)
            log_probs = logits.log_softmax(dim=-1).transpose(0, 1)
            input_lengths = torch.full((images.size(0),), logits.size(1), dtype=torch.long)
            loss = criterion(log_probs, targets, input_lengths, target_lengths)
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 5.0)
            optimizer.step()
            losses.append(float(loss.detach().cpu()))
        val_loss = compute_ctc_loss(model, val_loader, device, criterion)
        val_report = evaluate(model, val_loader, device, VOCAB)
        if val_loss < best_val:
            best_val = val_loss
            torch.save(model.state_dict(), best_path)
        train_loss = float(np.mean(losses)) if losses else float("inf")
        print(f"epoch={epoch}/{args.epochs} train_ctc_loss={train_loss:.5f} val_ctc_loss={val_loss:.5f} val_exact={val_report['exact_match_accuracy']:.4f}")

    model.load_state_dict(torch.load(best_path, map_location=device, weights_only=True))
    validation_report = evaluate(model, val_loader, device, VOCAB)
    test_report = evaluate(model, test_loader, device, VOCAB)
    calibrated_threshold, threshold_calibrated, calibration_details = calibrate_confidence_threshold(validation_report["per_sample"])
    train_groups = len({r["physical_vehicle_id"] for r in train_rows})
    val_groups = len({r["physical_vehicle_id"] for r in val_rows})
    test_groups = len({r["physical_vehicle_id"] for r in test_rows})
    evaluation = {
        "train_images": len(train_rows), "validation_images": len(val_rows), "test_images": len(test_rows),
        "train_vehicles": train_groups, "validation_vehicles": val_groups, "test_vehicles": test_groups,
        "test_exact_match_accuracy": test_report["exact_match_accuracy"],
        "test_character_accuracy": test_report["character_accuracy"],
        "test_character_error_rate": test_report["character_error_rate"],
        "validation_exact_match_accuracy": validation_report["exact_match_accuracy"],
        "confidence_threshold": calibrated_threshold,
        "confidence_threshold_calibrated": threshold_calibrated,
        "confidence_calibration": calibration_details,
        "test_samples": test_report["samples"], "per_sample": test_report["per_sample"],
    }
    (OUTPUT_DIR / "evaluation_report.json").write_text(json.dumps(evaluation, indent=2), encoding="utf-8")

    # Export a candidate ONNX model; promote to production only if held-out tests pass.
    model.eval()
    onnx_path = OUTPUT_DIR / "selva_plate_crnn_candidate.onnx"
    dummy = torch.zeros(1, 3, 48, 512, dtype=torch.float32, device=device)
    torch.onnx.export(
        model, dummy, str(onnx_path), input_names=["plate_image"], output_names=["ctc_logits"],
        dynamic_axes={"plate_image": {0: "batch"}, "ctc_logits": {0: "batch"}},
        opset_version=17, dynamo=False,
    )
    import hashlib
    digest = hashlib.sha256(onnx_path.read_bytes()).hexdigest()
    approved = bool(
        test_groups >= 6
        and test_report["exact_match_accuracy"] >= 0.90
        and test_report["character_error_rate"] <= 0.03
        and threshold_calibrated
    )
    config = {
        "architecture": "SELVA-CRNN-CTC-v1", "model_version": "SELVA-CRNN-CTC-v1",
        "vocabulary": VOCAB, "input_shape": [1, 3, 48, 512], "model_sha256": digest,
        "confidence_threshold": calibrated_threshold, "evaluation": {
            "test_vehicles": test_groups, "exact_match_accuracy": test_report["exact_match_accuracy"],
            "character_error_rate": test_report["character_error_rate"],
            "confidence_threshold_calibrated": threshold_calibrated,
            "approved_for_production": approved,
        },
    }
    (OUTPUT_DIR / "selva_plate_crnn_candidate.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    if approved:
        MODEL_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(onnx_path, MODEL_DIR / "selva_plate_crnn.onnx")
        shutil.copy2(OUTPUT_DIR / "selva_plate_crnn_candidate.json", MODEL_DIR / "selva_plate_crnn.json")
        print("Production-approved custom CRNN exported to ocr_models/.")
    else:
        print("Model exported as candidate only. Held-out accuracy/vehicle-count gate did not pass; it was not installed in production.")
    print(json.dumps(evaluation, indent=2))


if __name__ == "__main__":
    main()
