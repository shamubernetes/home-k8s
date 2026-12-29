"""Standard-library-only container image reference normalization helpers."""
from __future__ import annotations


def normalize_image(image: str) -> str:
    """Normalize an image reference to include an explicit docker.io registry prefix."""
    if not image or any(char.isspace() for char in image):
        raise ValueError(f"invalid image reference: {image!r}")
    if "/" not in image:
        return f"docker.io/library/{image}"
    first, remainder = image.split("/", 1)
    if not ("." in first or ":" in first or first == "localhost"):
        return f"docker.io/{image}"
    if first == "docker.io" and "/" not in remainder:
        return f"docker.io/library/{remainder}"
    return image
