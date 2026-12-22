"""모델 입력용 이미지 디코딩."""

from __future__ import annotations

import io

from PIL import Image, ImageOps


def open_rgb(image: bytes | Image.Image) -> Image.Image:
    """JPEG 바이트를 방향이 보정된 RGB 이미지로. 이미 디코딩한 이미지는 그대로 돌려준다."""
    if isinstance(image, Image.Image):
        return image
    with Image.open(io.BytesIO(image)) as img:
        return ImageOps.exif_transpose(img).convert("RGB")
