"""Trainable SELVA Motors CRNN-CTC character-sequence recognizer.

Training/inference input: RGB plate crop, 48x512, aspect-preserving letterbox.
Classes: CTC blank + 0-9 + A-Z. The full standard uploaded photo is never
modified; the existing plate detector creates an in-memory crop for this model.
"""
from __future__ import annotations

import numpy as np
from PIL import Image, ImageEnhance, ImageFilter

VOCAB = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
CHAR_TO_INDEX = {char: index + 1 for index, char in enumerate(VOCAB)}
BLANK_INDEX = 0
INPUT_HEIGHT = 48
INPUT_WIDTH = 512
NUM_CLASSES = len(VOCAB) + 1


def normalize_label(value: str) -> str:
    import re
    return re.sub(r"[\s-]+", "", str(value or "")).upper()


def preprocess_crop(image: Image.Image) -> np.ndarray:
    """Preprocess only a temporary crop; never resize or overwrite the source photo."""
    rgb = image.convert("RGB")
    width, height = rgb.size
    if width < 2 or height < 2:
        raise ValueError("Invalid plate crop dimensions")
    scale = INPUT_HEIGHT / float(height)
    new_width = max(1, min(INPUT_WIDTH, int(round(width * scale))))
    resized = rgb.resize((new_width, INPUT_HEIGHT), Image.Resampling.BILINEAR)
    canvas = Image.new("RGB", (INPUT_WIDTH, INPUT_HEIGHT), (127, 127, 127))
    canvas.paste(resized, (0, 0))
    array = np.asarray(canvas, dtype=np.float32) / 127.5 - 1.0
    return array.transpose(2, 0, 1).astype(np.float32)


def augment_crop(image: Image.Image, rng) -> Image.Image:
    """Mild augmentation for the plate crop; labels remain unchanged."""
    out = image.convert("RGB")
    if rng.random() < 0.6:
        out = ImageEnhance.Brightness(out).enhance(rng.uniform(0.88, 1.12))
    if rng.random() < 0.6:
        out = ImageEnhance.Contrast(out).enhance(rng.uniform(0.88, 1.12))
    if rng.random() < 0.18:
        out = out.filter(ImageFilter.GaussianBlur(radius=rng.uniform(0.1, 0.45)))
    if rng.random() < 0.20:
        out = out.rotate(rng.uniform(-2.0, 2.0), resample=Image.Resampling.BILINEAR, expand=False, fillcolor=(127, 127, 127))
    return out


try:
    import torch
    from torch import nn

    class SELVACRNN(nn.Module):
        """CNN + bidirectional LSTM + CTC head for complete plate strings."""
        def __init__(self, num_classes: int = NUM_CLASSES):
            super().__init__()
            self.features = nn.Sequential(
                nn.Conv2d(3, 64, 3, padding=1), nn.BatchNorm2d(64), nn.ReLU(inplace=True),
                nn.MaxPool2d(2, 2),
                nn.Conv2d(64, 128, 3, padding=1), nn.BatchNorm2d(128), nn.ReLU(inplace=True),
                nn.MaxPool2d(2, 2),
                nn.Conv2d(128, 256, 3, padding=1), nn.BatchNorm2d(256), nn.ReLU(inplace=True),
                nn.Conv2d(256, 256, 3, padding=1), nn.BatchNorm2d(256), nn.ReLU(inplace=True),
                nn.MaxPool2d((2, 1), (2, 1)),
                nn.Conv2d(256, 512, 3, padding=1), nn.BatchNorm2d(512), nn.ReLU(inplace=True),
                nn.MaxPool2d((2, 1), (2, 1)),
                nn.Conv2d(512, 512, 3, padding=1), nn.BatchNorm2d(512), nn.ReLU(inplace=True),
            )
            self.sequence = nn.LSTM(512, 256, num_layers=2, bidirectional=True, batch_first=True, dropout=0.15)
            self.classifier = nn.Linear(512, num_classes)

        def forward(self, images):
            features = self.features(images)
            sequence = features.mean(dim=2).transpose(1, 2)
            sequence, _ = self.sequence(sequence)
            return self.classifier(sequence)
except ImportError:  # Production ERP does not need PyTorch; it is a training-only dependency.
    SELVACRNN = None  # type: ignore[assignment]
