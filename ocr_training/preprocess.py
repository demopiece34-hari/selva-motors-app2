"""Shared deterministic crop normalization for training and inference."""
from __future__ import annotations
from PIL import Image, ImageOps, ImageEnhance

TARGET_SIZE = (200, 48)  # width, height

def normalize_plate_image(image: Image.Image, *, augment: bool = False) -> Image.Image:
    image = image.convert("L")
    image = ImageOps.autocontrast(image)
    if augment:
        # Mild appearance-only augmentation; never alter the label string.
        import random
        if random.random() < 0.35:
            image = ImageEnhance.Brightness(image).enhance(random.uniform(0.82, 1.18))
        if random.random() < 0.35:
            image = ImageEnhance.Contrast(image).enhance(random.uniform(0.85, 1.20))
        if random.random() < 0.25:
            angle = random.uniform(-2.0, 2.0)
            image = image.rotate(angle, resample=Image.Resampling.BILINEAR, expand=False, fillcolor=255)
    image.thumbnail(TARGET_SIZE, Image.Resampling.LANCZOS)
    canvas = Image.new("L", TARGET_SIZE, 255)
    x = max(0, (TARGET_SIZE[0] - image.width) // 2)
    y = max(0, (TARGET_SIZE[1] - image.height) // 2)
    canvas.paste(image, (x, y))
    return canvas
