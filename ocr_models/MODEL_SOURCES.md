# Third-party ANPR model sources and notices

## Awiros-ANPR-OCR (recognition)

- Repository: https://huggingface.co/Awiros/anpr-ocr
- Revision: `844ce1f`
- Weight file: `model.safetensors` (149 MB)
- SHA-256: `f9f1264e0c115a239ca6d6700a74ceffab17168b75dafc6c169c232012c68e47`
- Architecture: PP-OCRv5 / SVTR-HGNet, PPHGNetV2_B4, MultiHead CTC + NRTR.
- Licence: Apache-2.0 (see the repository's `LICENSE`).
- This is a third-party pretrained recognizer for Indian registration plates. The application uses its CTC output and the supplied 63-character dictionary plus CTC blank.

## TinyLens D-FINE Nano (plate localization only)

- Repository: https://huggingface.co/tinylens/license-plate-detector-small
- Revision: `1b6f82f`
- File: `onnx/model_quantized.onnx`
- SHA-256: `ff35cd3fc3373a4e93f02e7b352830befceaa20629c1718dca0bf3fb3039b9a2`
- Licence shown on model card: Apache-2.0.
- This detector returns license-plate boxes only; it does not recognize characters. It is trained on Open Images plate boxes and is not a SELVA-specific benchmark.

## Runtime source

- PaddleOCR source: https://github.com/PaddlePaddle/PaddleOCR
- Tag: `v3.3.2`
- Expected commit prefix: `95dc316`
- Licence: Apache-2.0 (PaddleOCR repository).

Model files are automatically downloaded on first OCR use, verified against the hashes above, and cached locally. No staff-provided training dataset is required. The model binaries are not bundled in this source ZIP because the build environment could not reach the binary host; model provisioning must succeed in the deployed environment before production OCR can be considered ready.
