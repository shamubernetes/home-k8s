"""Standard-library-only container image reference normalization helpers."""
from __future__ import annotations


def normalize_image(image: str) -> str:
    """Normalize an image reference to include an explicit docker.io registry prefix."""
    if not image or any(char.isspace() for char in image):
        raise ValueError(f"invalid image reference: {image!r}")
    first = image.split("/", 1)[0]
    if "/" not in image or not ("." in first or ":" in first or first == "localhost"):
        return f"docker.io/{image}"
    return image
