# SELVA MOTORS standard-photo OCR training

This is a **development-time** training pipeline. Normal ERP staff do not train or upload reference photos.

## Original photo handling

- Put original JPG/JPEG/PNG/HEIC/HEIF photos in `ocr_training/data/images/`.
- Do not crop, resize, stretch, add borders or re-encode those source files.
- Add one row per photo to `labels/annotations.csv`.
- `registration_number` must be manually checked against the vehicle's reliable record.
- `physical_vehicle_id` must be the same for all photos of the same physical vehicle.
- Set `label_verified=YES` only after manual verification. OCR guesses are never labels.

Manifest columns:

`image_filename,registration_number,physical_vehicle_id,label_verified`

The supplied HEIC sample has a visual candidate `TN51BB2089`, but it is deliberately marked `NO` and has no vehicle group until the owner verifies it. It cannot enter training yet.

## Validate

From the project root:

```bash
python -m ocr_training.validate_dataset
```

The current training gate requires at least 30 unique verified physical vehicles to create separate vehicle-level train/validation/test groups. More diverse samples are recommended; 30 is not a guarantee of generalization.

## Train and evaluate

Install the development-only packages:

```bash
pip install -r ocr_training/requirements-training.txt
```

Then:

```bash
python -m ocr_training.train --epochs 80 --batch-size 8
```

Training uses the same detector used by live verification to create temporary plate crops; original images are left unchanged. It trains a CRNN + BiLSTM + CTC recognizer, evaluates on vehicle groups not seen in training, reports exact full-number accuracy, character accuracy and CER, then exports an ONNX candidate. It is copied to `ocr_models/` only if the held-out test gate passes (at least 6 test vehicles, >=90% exact full-number accuracy and <=3% CER). Those are conservative project release gates, not a claim about current accuracy.

## One supplied image status

Current supplied files: one HEIC photo, no owner-confirmed ground-truth label. Therefore this dataset is intentionally **not trainable yet**. Do not mark the candidate label verified without checking the vehicle's RC/VAHAN record.
