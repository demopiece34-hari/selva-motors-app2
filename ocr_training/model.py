"""Trainable CRNN + CTC recognizer for cropped Indian vehicle plates."""
from __future__ import annotations

try:
    import torch
    from torch import nn
except Exception as exc:  # pragma: no cover - optional OCR training dependency
    torch = None
    nn = None
    _TORCH_IMPORT_ERROR = exc
else:
    _TORCH_IMPORT_ERROR = None

ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
BLANK_INDEX = 0
CHAR_TO_INDEX = {character: index + 1 for index, character in enumerate(ALPHABET)}
INDEX_TO_CHAR = {index + 1: character for index, character in enumerate(ALPHABET)}
NUM_CLASSES = len(ALPHABET) + 1

if nn is not None:
    class PlateCRNN(nn.Module):
        def __init__(self, num_classes: int = NUM_CLASSES):
            super().__init__()
            self.features = nn.Sequential(
                nn.Conv2d(1, 32, 3, padding=1), nn.BatchNorm2d(32), nn.ReLU(inplace=True),
                nn.MaxPool2d(2, 2),
                nn.Conv2d(32, 64, 3, padding=1), nn.BatchNorm2d(64), nn.ReLU(inplace=True),
                nn.MaxPool2d(2, 2),
                nn.Conv2d(64, 128, 3, padding=1), nn.BatchNorm2d(128), nn.ReLU(inplace=True),
                nn.MaxPool2d((2, 1), (2, 1)),
                nn.Conv2d(128, 192, 3, padding=1), nn.BatchNorm2d(192), nn.ReLU(inplace=True),
                nn.Conv2d(192, 192, 3, padding=1), nn.BatchNorm2d(192), nn.ReLU(inplace=True),
                nn.AdaptiveAvgPool2d((1, None)),
            )
            self.sequence = nn.LSTM(192, 128, num_layers=2, bidirectional=True, batch_first=True, dropout=0.15)
            self.classifier = nn.Linear(256, num_classes)

        def forward(self, images):
            features = self.features(images).squeeze(2).transpose(1, 2)
            sequence, _ = self.sequence(features)
            return self.classifier(sequence).log_softmax(dim=2)
else:
    class PlateCRNN:  # pragma: no cover
        def __init__(self, *args, **kwargs):
            raise RuntimeError("PyTorch is required for OCR training.") from _TORCH_IMPORT_ERROR
