# SELVA MOTORS Indian Registration Plate OCR Training

## Important status of the uploaded PDF

`data/images/plate_001.jpg` through `plate_010.jpg` are plate crops extracted from the user's 10-page `training no plate.pdf`.
`data/labels.csv` contains **candidate visual transcriptions only**. Every row has `label_verified=NO` because the user did not supply an independent manually confirmed ground-truth label list.

Candidate strings must be checked against the physical/official registration record and then the `label_verified` cell changed to `YES` only after manual confirmation. OCR predictions must never be copied back as ground truth automatically.

The supplied PDF has only 10 images and 10 candidate vehicle IDs (some may be duplicate physical vehicles after user confirmation). This is insufficient for the training script's default minimum of 30 distinct verified physical vehicles. Training is intentionally blocked until labels are verified and more varied, uniquely identified vehicles are provided.

## Dataset format

CSV columns:

- `filename`: file under `data/images/`
- `registration_number`: manually verified full registration number
- `physical_vehicle_id`: stable ID for one real vehicle; multiple photos of the same physical vehicle must share this ID
- `label_verified`: YES only after manual verification
- `source_page`: original PDF page for traceability

## Validate

```bash
python -m ocr_training.validate_dataset
```

## Train and evaluate

After adding at least 30 unique physical vehicles and confirming every label:

```bash
python -m ocr_training.train_crnn --epochs 60 --min-vehicles 30
```

Training/validation/test split is by `physical_vehicle_id`, not image, to prevent photos of one vehicle leaking across splits. The report records full-string exact match accuracy and character error rate. The exported model is marked `validated_for_production=true` only when the test split is sufficiently large and the conservative test accuracy/CER criteria pass. Otherwise inference remains fail-closed.

## Runtime

The ERP uses only a trained, exported CRNN model. It does not silently fall back to an untrained OCR engine or a regex-only guess. If model weights are absent, unvalidated, or dependencies are missing, the Plate Received stage stays Pending and RC remains locked.

OCR runtime dependencies are listed in the repository root `requirements-ocr.txt`; these are intentionally separate from core ERP requirements to avoid forcing a large ML framework installation before a verified model is ready.
