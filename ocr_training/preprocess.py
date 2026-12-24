"""Shared plate-crop normalization and label-preserving augmentation."""
from __future__ import annotations

import io
import random
from PIL import Image, ImageEnhance, ImageFilter, ImageOps

TARGET_SIZE = (200, 48)  # width, height


def _augment_appearance(image: Image.Image) -> Image.Image:
    """Photometric/geometric variations; the complete text label is unchanged."""
    import numpy as np

    if random.random() < 0.45:
        image = ImageEnhance.Brightness(image).enhance(random.uniform(0.72, 1.28))
    if random.random() < 0.45:
        image = ImageEnhance.Contrast(image).enhance(random.uniform(0.72, 1.35))
    if random.random() < 0.18:
        image = ImageEnhance.Sharpness(image).enhance(random.uniform(0.65, 1.6))
    if random.random() < 0.22:
        image = image.filter(ImageFilter.GaussianBlur(radius=random.uniform(0.25, 0.9)))
    if random.random() < 0.35:
        image = image.rotate(
            random.uniform(-3.5, 3.5),
            resample=Image.Resampling.BILINEAR,
            expand=False,
            fillcolor=255,
        )
    # Mild perspective/affine warp (OpenCV optional during training).
    if random.random() < 0.25:
        try:
            import cv2
            arr = np.asarray(image.convert("L"))
            h, w = arr.shape
            src = np.float32([[0, 0], [w-1, 0], [w-1, h-1], [0, h-1]])
            jitter_x, jitter_y = w * 0.025, h * 0.08
            dst = src + np.float32([
                [random.uniform(-jitter_x, jitter_x), random.uniform(-jitter_y, jitter_y)],
                [random.uniform(-jitter_x, jitter_x), random.uniform(-jitter_y, jitter_y)],
                [random.uniform(-jitter_x, jitter_x), random.uniform(-jitter_y, jitter_y)],
                [random.uniform(-jitter_x, jitter_x), random.uniform(-jitter_y, jitter_y)],
            ])
            matrix = cv2.getPerspectiveTransform(src, dst)
            arr = cv2.warpPerspective(arr, matrix, (w, h), borderValue=255)
            image = Image.fromarray(arr)
        except Exception:
            pass
    if random.random() < 0.18:
        # Mild sensor noise; clipping preserves a valid grayscale image.
        arr = np.asarray(image.convert("L"), dtype=np.float32)
        noise = np.random.normal(0, random.uniform(1.5, 5.0), size=arr.shape)
        image = Image.fromarray(np.clip(arr + noise, 0, 255).astype("uint8"))
    if random.random() < 0.12:
        # JPEG compression artifacts, as often seen in phone-shared photographs.
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=random.randint(45, 78))
        buffer.seek(0)
        image = Image.open(buffer).convert("L")
    return image


def normalize_plate_image(image: Image.Image, *, augment: bool = False) -> Image.Image:
    image = ImageOps.exif_transpose(image).convert("L")
    image = ImageOps.autocontrast(image)
    if augment:
        image = _augment_appearance(image)
    # Preserve aspect ratio and keep all characters visible; pad to fixed width.
    image.thumbnail(TARGET_SIZE, Image.Resampling.LANCZOS)
    canvas = Image.new("L", TARGET_SIZE, 255)
    x = max(0, (TARGET_SIZE[0] - image.width) // 2)
    y = max(0, (TARGET_SIZE[1] - image.height) // 2)
    canvas.paste(image, (x, y))
    return canvas
