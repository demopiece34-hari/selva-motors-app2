"""Train/evaluate SELVA's CRNN-CTC recognizer using verified plate labels.

Splits by physical_vehicle_id to prevent photographs of one vehicle from leaking
between train/validation/test. Exports ONNX only after real training and evaluation.
"""
from __future__ import annotations
import argparse
import csv
import hashlib
import json
import random
import sys
from collections import defaultdict, Counter
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from ocr_training.model import ALPHABET, CHAR_TO_INDEX, BLANK_INDEX, PlateCRNN
from ocr_training.preprocess import normalize_plate_image
from ocr_training.ctc import decode_ctc_with_confidence
from ocr_training.validate_dataset import validate_dataset, DEFAULT_LABELS, normalize_label


def _edit_distance(a: str, b: str) -> int:
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(current[-1] + 1, previous[j] + 1, previous[j-1] + (ca != cb)))
        previous = current
    return previous[-1]


def _load_rows(labels_path: Path) -> list[dict[str, str]]:
    with labels_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        row["registration_number"] = normalize_label(row.get("registration_number") or "")
    return rows


def _group_split(rows: list[dict[str, str]], seed: int = 42):
    groups: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        groups[row["physical_vehicle_id"]].append(row)
    vehicle_ids = sorted(groups)
    rng = random.Random(seed)
    rng.shuffle(vehicle_ids)
    n = len(vehicle_ids)
    test_n = max(1, round(n * 0.2))
    val_n = max(1, round(n * 0.2))
    if n - test_n - val_n < 1:
        raise ValueError("Need at least three unique physical vehicles for group split.")
    test_ids = set(vehicle_ids[:test_n])
    val_ids = set(vehicle_ids[test_n:test_n+val_n])
    train_ids = set(vehicle_ids[test_n+val_n:])
    combine = lambda ids: [item for key in sorted(ids) for item in groups[key]]
    # Explicit guard against vehicle leakage.
    assert not (train_ids & val_ids or train_ids & test_ids or val_ids & test_ids)
    return combine(train_ids), combine(val_ids), combine(test_ids), {
        "train": sorted(train_ids), "validation": sorted(val_ids), "test": sorted(test_ids)
    }


class PlateDataset:
    def __init__(self, rows, image_dir: Path, training: bool):
        self.rows, self.image_dir, self.training = rows, image_dir, training

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, index):
        import torch
        row = self.rows[index]
        with Image.open(self.image_dir / row["filename"]) as im:
            image = normalize_plate_image(im, augment=self.training)
        arr = np.asarray(image, dtype=np.float32) / 255.0
        arr = (arr - 0.5) / 0.5
        target = [CHAR_TO_INDEX[ch] for ch in row["registration_number"]]
        return torch.from_numpy(arr[None, :, :]), target, row["registration_number"]


def _collate(batch):
    import torch
    images = torch.stack([item[0] for item in batch])
    targets = [torch.tensor(item[1], dtype=torch.long) for item in batch]
    lengths = torch.tensor([len(item) for item in targets], dtype=torch.long)
    return images, torch.cat(targets), lengths, [item[2] for item in batch]


def _aligned_substitutions(expected: str, predicted: str, confusion: Counter) -> None:
    """Count substitution pairs along one Levenshtein alignment."""
    n, m = len(expected), len(predicted)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1): dp[i][0] = i
    for j in range(m + 1): dp[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            dp[i][j] = min(
                dp[i-1][j] + 1,
                dp[i][j-1] + 1,
                dp[i-1][j-1] + (expected[i-1] != predicted[j-1]),
            )
    i, j = n, m
    while i or j:
        if i and j and dp[i][j] == dp[i-1][j-1] + (expected[i-1] != predicted[j-1]):
            if expected[i-1] != predicted[j-1]:
                confusion[f"{expected[i-1]}->{predicted[j-1]}"] += 1
            i -= 1; j -= 1
        elif i and dp[i][j] == dp[i-1][j] + 1:
            confusion[f"{expected[i-1]}-><DELETE>"] += 1
            i -= 1
        elif j:
            confusion[f"<INSERT>->{predicted[j-1]}"] += 1
            j -= 1
        else:
            break


def _evaluate(model, rows, image_dir, device):
    import torch
    loader = torch.utils.data.DataLoader(
        PlateDataset(rows, image_dir, False), batch_size=16, shuffle=False, collate_fn=_collate
    )
    exact = 0
    total = 0
    char_errors = 0
    char_total = 0
    confidence_values = []
    confusion = Counter()
    per_case = []
    by_condition: dict[str, list[dict[str, Any]]] = defaultdict(list)
    row_iter = iter(rows)
    model.eval()
    with torch.no_grad():
        for images, _targets, _lengths, labels in loader:
            logits = model(images.to(device))
            probabilities = logits.exp()
            max_probs, indices = probabilities.max(2)
            for seq, conf, label in zip(indices.cpu().tolist(), max_probs.cpu().tolist(), labels):
                predicted, confidence = decode_ctc_with_confidence(seq, conf, ALPHABET, BLANK_INDEX)
                distance = _edit_distance(predicted, label)
                total += 1
                exact += predicted == label
                char_errors += distance
                char_total += max(1, len(label))
                confidence_values.append(confidence)
                current_row = next(row_iter)
                condition = (current_row.get("condition") or current_row.get("lighting_condition") or current_row.get("orientation") or "Unspecified").strip()
                by_condition[condition].append({"correct": predicted == label, "distance": distance, "chars": max(1, len(label))})
                if predicted != label:
                    per_case.append({
                        "filename": current_row["filename"], "vehicle_id": current_row["physical_vehicle_id"],
                        "expected": label, "predicted": predicted, "confidence": confidence, "edit_distance": distance,
                    })
                    _aligned_substitutions(label, predicted, confusion)
    return {
        "image_count": total,
        "vehicle_count": len({row["physical_vehicle_id"] for row in rows}),
        "exact_full_number_match_accuracy": (exact / total) if total else 0.0,
        "character_error_rate": (char_errors / char_total) if char_total else 1.0,
        "character_level_accuracy_estimate": max(0.0, 1.0 - (char_errors / char_total)) if char_total else 0.0,
        "mean_sequence_confidence": float(np.mean(confidence_values)) if confidence_values else 0.0,
        "common_character_confusions": confusion.most_common(20),
        "per_condition": {
            condition: {
                "image_count": len(cases),
                "exact_accuracy": sum(x["correct"] for x in cases) / len(cases),
                "character_error_rate": sum(x["distance"] for x in cases) / max(1, sum(x["chars"] for x in cases)),
            }
            for condition, cases in sorted(by_condition.items())
        },
        "errors": per_case,
    }


def _export_onnx(model, destination: Path) -> str:
    """Export the actual trained network and check runtime equivalence."""
    import torch
    try:
        import onnx
        import onnxruntime as ort
    except Exception as exc:
        raise RuntimeError("Install requirements-ocr.txt (onnx and onnxruntime are required for export).") from exc
    model = model.cpu().eval()
    dummy = torch.zeros((1, 1, 48, 200), dtype=torch.float32)
    torch.onnx.export(
        model,
        dummy,
        str(destination),
        input_names=["images"],
        output_names=["log_probs"],
        dynamic_axes={"images": {0: "batch"}, "log_probs": {0: "batch"}},
        opset_version=17,
        do_constant_folding=True,
    )
    onnx_model = onnx.load(str(destination))
    onnx.checker.check_model(onnx_model)
    session = ort.InferenceSession(str(destination), providers=["CPUExecutionProvider"])
    with torch.no_grad():
        torch_output = model(dummy).cpu().numpy()
    onnx_output = session.run(["log_probs"], {"images": dummy.numpy()})[0]
    if torch_output.shape != onnx_output.shape or not np.allclose(torch_output, onnx_output, atol=2e-3, rtol=2e-3):
        raise RuntimeError("ONNX export self-test did not match the trained PyTorch model.")
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    return digest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    parser.add_argument("--min-vehicles", type=int, default=30)
    parser.add_argument("--epochs", type=int, default=60)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, default=ROOT / "models")
    args = parser.parse_args()
    report = validate_dataset(args.labels, min_unique_vehicles=args.min_vehicles)
    report_path = args.output / "dataset_validation_report.json"
    args.output.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if not report["training_allowed"]:
        print("TRAINING BLOCKED: dataset validation requirements are not met.")
        print(json.dumps(report, indent=2))
        return 2

    import torch
    random.seed(args.seed); np.random.seed(args.seed); torch.manual_seed(args.seed)
    rows = _load_rows(args.labels)
    train_rows, val_rows, test_rows, group_split = _group_split(rows, args.seed)
    image_dir = args.labels.parent / "images"
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model = PlateCRNN().to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.0005, weight_decay=1e-4)
    criterion = torch.nn.CTCLoss(blank=BLANK_INDEX, zero_infinity=True)
    train_loader = torch.utils.data.DataLoader(PlateDataset(train_rows, image_dir, True), batch_size=16, shuffle=True, collate_fn=_collate)
    best_val = float("inf")
    best_state = None
    history = []
    for epoch in range(1, args.epochs+1):
        model.train(); losses=[]
        for images, targets, target_lengths, _labels in train_loader:
            images = images.to(device); targets = targets.to(device); target_lengths = target_lengths.to(device)
            optimizer.zero_grad(set_to_none=True)
            logits = model(images).log_softmax(2).permute(1, 0, 2)
            input_lengths = torch.full((images.shape[0],), logits.shape[0], dtype=torch.long)
            loss = criterion(logits, targets, input_lengths, target_lengths)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
            optimizer.step()
            losses.append(float(loss.item()))
        val_metrics = _evaluate(model, val_rows, image_dir, device)
        val_loss = val_metrics["character_error_rate"] + (1.0 - val_metrics["exact_full_number_match_accuracy"])
        history.append({"epoch": epoch, "train_ctc_loss": float(np.mean(losses)) if losses else None, "validation": val_metrics})
        if val_loss < best_val:
            best_val = val_loss
            best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
    if best_state is None:
        raise RuntimeError("No model checkpoint was produced.")
    model.load_state_dict(best_state)
    model.to(device)
    test_metrics = _evaluate(model, test_rows, image_dir, device)
    val_metrics = _evaluate(model, val_rows, image_dir, device)
    # Production approval requires a held-out set with enough unseen vehicle groups.
    enough_test_vehicles = len(group_split["test"]) >= 6
    validated = bool(
        enough_test_vehicles
        and test_metrics["exact_full_number_match_accuracy"] >= 0.95
        and test_metrics["character_error_rate"] <= 0.03
    )
    confidence_threshold = max(0.95, min(0.995, val_metrics["mean_sequence_confidence"] - 0.03))
    args.output.mkdir(parents=True, exist_ok=True)
    pth_path = args.output / "plate_crnn.pth"
    onnx_path = args.output / "plate_crnn.onnx"
    torch.save(model.state_dict(), pth_path)
    onnx_sha256 = _export_onnx(model, onnx_path)
    metadata = {
        "model_type": "selva-crnn-ctc",
        "model_version": "selva-crnn-ctc-v2",
        "architecture_version": 2,
        "alphabet": ALPHABET,
        "input_size": [200, 48],
        "blank_index": BLANK_INDEX,
        "trained": True,
        "validated_for_production": validated,
        "confidence_threshold": confidence_threshold,
        "dataset_images": len(rows),
        "physical_vehicle_groups": len(group_split["train"])+len(group_split["validation"])+len(group_split["test"]),
        "group_split": group_split,
        "train_images": len(train_rows),
        "validation_images": len(val_rows),
        "test_images": len(test_rows),
        "validation_metrics": val_metrics,
        "test_metrics": test_metrics,
        "epochs": args.epochs,
        "device": str(device),
        "seed": args.seed,
        "onnx_file": onnx_path.name,
        "onnx_sha256": onnx_sha256,
        "inference_runtime": "onnxruntime-cpu",
    }
    (args.output / "model_info.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    evaluation = {
        "status": "PASSED" if validated else "NOT_APPROVED_FOR_PRODUCTION",
        "dataset_validation": report,
        "metadata": metadata,
        "history": history,
    }
    (args.output / "training_report.json").write_text(json.dumps(evaluation, indent=2), encoding="utf-8")
    (args.output / "evaluation_report.json").write_text(json.dumps({"validation": val_metrics, "unseen_vehicle_test": test_metrics, "group_split": group_split, "validated_for_production": validated}, indent=2), encoding="utf-8")
    print(json.dumps(metadata, indent=2))
    return 0 if validated else 3

if __name__ == "__main__":
    raise SystemExit(main())
