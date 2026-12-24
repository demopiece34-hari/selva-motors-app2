"""Train/evaluate a CRNN-CTC plate recognizer with physical-vehicle group splits.

This command refuses to train unless all labels are manually verified and the
minimum number of distinct physical vehicles is present.
"""
from __future__ import annotations
import argparse
import csv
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
from ocr_training.validate_dataset import validate_dataset, DEFAULT_LABELS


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
        row["registration_number"] = "".join(ch for ch in (row.get("registration_number") or "").upper() if ch.isalnum())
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
    return combine(train_ids), combine(val_ids), combine(test_ids), {"train": sorted(train_ids), "validation": sorted(val_ids), "test": sorted(test_ids)}


class PlateDataset:
    def __init__(self, rows, image_dir: Path, training: bool):
        self.rows, self.image_dir, self.training = rows, image_dir, training
    def __len__(self): return len(self.rows)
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


def _evaluate(model, rows, image_dir, device):
    import torch
    loader = torch.utils.data.DataLoader(PlateDataset(rows, image_dir, False), batch_size=16, shuffle=False, collate_fn=_collate)
    exact = 0; total = 0; char_errors = 0; char_total = 0; confidence_values=[]; confusion=Counter(); per_case=[]
    model.eval()
    with torch.no_grad():
        for images, _targets, _lengths, labels in loader:
            logits = model(images.to(device))
            probabilities = logits.exp()
            max_probs, indices = probabilities.max(2)
            for seq, conf, label in zip(indices.cpu().tolist(), max_probs.cpu().tolist(), labels):
                predicted, confidence = decode_ctc_with_confidence(seq, conf, ALPHABET, BLANK_INDEX)
                distance = _edit_distance(predicted, label)
                total += 1; exact += predicted == label
                char_errors += distance; char_total += max(1, len(label))
                confidence_values.append(confidence)
                if predicted != label:
                    per_case.append({"expected": label, "predicted": predicted, "confidence": confidence, "edit_distance": distance})
                    for expected_char, predicted_char in zip(label, predicted):
                        if expected_char != predicted_char:
                            confusion[f"{expected_char}->{predicted_char}"] += 1
    return {
        "image_count": total,
        "exact_full_number_match_accuracy": (exact / total) if total else 0.0,
        "character_error_rate": (char_errors / char_total) if char_total else 1.0,
        "mean_sequence_confidence": float(np.mean(confidence_values)) if confidence_values else 0.0,
        "common_character_confusions": confusion.most_common(20),
        "errors": per_case,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    parser.add_argument("--min-vehicles", type=int, default=30)
    parser.add_argument("--epochs", type=int, default=60)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, default=ROOT / "models")
    args = parser.parse_args()
    report = validate_dataset(args.labels, min_unique_vehicles=args.min_vehicles)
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
    val_loader = torch.utils.data.DataLoader(PlateDataset(val_rows, image_dir, False), batch_size=16, shuffle=False, collate_fn=_collate)
    best_val = float("inf"); best_state = None; history=[]
    for epoch in range(1, args.epochs+1):
        model.train(); losses=[]
        for images, targets, target_lengths, _labels in train_loader:
            images = images.to(device); targets = targets.to(device); target_lengths = target_lengths.to(device)
            optimizer.zero_grad(set_to_none=True)
            logits = model(images).log_softmax(2).permute(1, 0, 2)
            input_lengths = torch.full((images.shape[0],), logits.shape[0], dtype=torch.long)
            loss = criterion(logits, targets, input_lengths, target_lengths)
            loss.backward(); torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0); optimizer.step()
            losses.append(float(loss.item()))
        val_metrics = _evaluate(model, val_rows, image_dir, device)
        val_loss = val_metrics["character_error_rate"] + (1.0 - val_metrics["exact_full_number_match_accuracy"])
        history.append({"epoch": epoch, "train_ctc_loss": float(np.mean(losses)) if losses else None, "validation": val_metrics})
        if val_loss < best_val:
            best_val = val_loss; best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
    if best_state is None:
        raise RuntimeError("No model checkpoint was produced.")
    model.load_state_dict(best_state); model.to(device)
    test_metrics = _evaluate(model, test_rows, image_dir, device)
    val_metrics = _evaluate(model, val_rows, image_dir, device)
    # Conservative criterion. Small or weak tests cannot authorize production verification.
    enough_test_vehicles = len(group_split["test"]) >= 6
    validated = bool(enough_test_vehicles and test_metrics["exact_full_number_match_accuracy"] >= 0.95 and test_metrics["character_error_rate"] <= 0.03)
    confidence_threshold = max(0.90, min(0.99, val_metrics["mean_sequence_confidence"] - 0.05))
    args.output.mkdir(parents=True, exist_ok=True)
    torch.save(model.state_dict(), args.output / "plate_crnn.pth")
    metadata = {
        "model_type": "selva-crnn-ctc", "architecture_version": 1, "alphabet": ALPHABET,
        "input_size": [200, 48], "blank_index": BLANK_INDEX, "trained": True,
        "validated_for_production": validated, "confidence_threshold": confidence_threshold,
        "dataset_images": len(rows), "physical_vehicle_groups": len(group_split["train"])+len(group_split["validation"])+len(group_split["test"]),
        "group_split": group_split, "train_images": len(train_rows), "validation_images": len(val_rows), "test_images": len(test_rows),
        "validation_metrics": val_metrics, "test_metrics": test_metrics, "epochs": args.epochs,
        "device": str(device), "seed": args.seed,
    }
    (args.output / "model_info.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    (args.output / "training_report.json").write_text(json.dumps({"metadata": metadata, "history": history}, indent=2), encoding="utf-8")
    print(json.dumps(metadata, indent=2))
    return 0 if validated else 3

if __name__ == "__main__":
    raise SystemExit(main())
