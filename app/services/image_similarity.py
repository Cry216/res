from __future__ import annotations

import hashlib
import io

import httpx


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
MAX_IMAGE_BYTES = 8 * 1024 * 1024


async def download_image_bytes(url: str) -> bytes | None:
    if not url:
        return None

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10.0),
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
            },
        ) as client:
            response = await client.get(url)

        if response.status_code >= 400:
            return None

        content = response.content
        if not content or len(content) > MAX_IMAGE_BYTES:
            return None

        return content
    except Exception:
        return None


def calculate_image_similarity(image_a: bytes, image_b: bytes) -> int | None:
    if not image_a or not image_b:
        return None

    if hashlib.sha256(image_a).digest() == hashlib.sha256(image_b).digest():
        return 99

    try:
        import imagehash
        from PIL import Image, ImageOps

        prepared_a = _prepare_image(image_a, Image, ImageOps)
        prepared_b = _prepare_image(image_b, Image, ImageOps)
        hash_a = imagehash.phash(prepared_a, hash_size=8)
        hash_b = imagehash.phash(prepared_b, hash_size=8)
        distance = hash_a - hash_b
        similarity = max(0, round(100 - (distance / 64) * 100))

        color_similarity = _color_similarity(prepared_a, prepared_b)
        return max(0, min(99, round((similarity * 0.75) + (color_similarity * 0.25))))
    except Exception:
        return None


def _prepare_image(content: bytes, image_module, image_ops_module):
    image = image_module.open(io.BytesIO(content))
    image = image_ops_module.exif_transpose(image).convert("RGB")
    image.thumbnail((256, 256))
    return image


def _color_similarity(image_a, image_b) -> int:
    left = image_a.resize((1, 1)).getpixel((0, 0))
    right = image_b.resize((1, 1)).getpixel((0, 0))
    distance = sum(abs(left[index] - right[index]) for index in range(3))
    return max(0, round(100 - (distance / 765) * 100))
