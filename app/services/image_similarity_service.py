from __future__ import annotations

import asyncio
import ipaddress
import io
import logging
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError

from app.core.config import settings


logger = logging.getLogger(__name__)


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
MAX_REDIRECTS = 3


@dataclass(slots=True)
class ImageSimilarityStats:
    clip_enabled: bool
    clip_dependencies_available: bool = False
    clip_model_loaded: bool = False
    images_downloaded_count: int = 0
    image_similarity_calculated_count: int = 0
    clip_failed_fallback_used: bool = False


@dataclass(frozen=True, slots=True)
class _ClipModelBundle:
    torch: Any
    model: Any
    preprocess: Any
    device: str


class ImageSimilarityService:
    _model_bundle: _ClipModelBundle | None = None
    _dependencies_available: bool | None = None
    _dependency_warning_logged = False
    _load_lock = asyncio.Lock()

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        model_name: str | None = None,
        pretrained: str | None = None,
        timeout_seconds: float | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self.enabled = settings.enable_clip_reranking if enabled is None else enabled
        self.model_name = model_name or settings.clip_model_name
        self.pretrained = pretrained or settings.clip_pretrained
        self.timeout_seconds = timeout_seconds or settings.image_download_timeout_seconds
        self.max_bytes = max_bytes or settings.image_download_max_bytes
        self._stats = ImageSimilarityStats(clip_enabled=self.enabled)

    async def compare_images(
        self,
        source_image_url: str,
        candidate_image_url: str,
    ) -> float | None:
        if not self.enabled:
            self._stats.clip_enabled = False
            return None

        self._stats.clip_enabled = True

        if not source_image_url or not candidate_image_url:
            self._stats.clip_failed_fallback_used = True
            return None

        bundle = await self._get_model_bundle()
        if bundle is None:
            self._stats.clip_failed_fallback_used = True
            return None

        source_content, candidate_content = await asyncio.gather(
            self._download_image(source_image_url),
            self._download_image(candidate_image_url),
        )
        if not source_content or not candidate_content:
            self._stats.clip_failed_fallback_used = True
            return None

        try:
            source_image = _load_pillow_image(source_content)
            candidate_image = _load_pillow_image(candidate_content)
            similarity = await asyncio.to_thread(
                self._calculate_clip_similarity,
                bundle,
                source_image,
                candidate_image,
            )
        except Exception as exc:
            logger.warning("clip_image_similarity_failed error=%s", exc.__class__.__name__)
            self._stats.clip_failed_fallback_used = True
            return None

        if similarity is None:
            self._stats.clip_failed_fallback_used = True
            return None

        self._stats.image_similarity_calculated_count += 1
        return similarity

    def reset_stats(self) -> None:
        self._stats = ImageSimilarityStats(clip_enabled=self.enabled)

    def snapshot_stats(self) -> ImageSimilarityStats:
        self._stats.clip_model_loaded = self._model_bundle is not None
        if self._model_bundle is not None:
            self._stats.clip_dependencies_available = True
        return ImageSimilarityStats(
            clip_enabled=self._stats.clip_enabled,
            clip_dependencies_available=self._stats.clip_dependencies_available,
            clip_model_loaded=self._stats.clip_model_loaded,
            images_downloaded_count=self._stats.images_downloaded_count,
            image_similarity_calculated_count=self._stats.image_similarity_calculated_count,
            clip_failed_fallback_used=self._stats.clip_failed_fallback_used,
        )

    async def _get_model_bundle(self) -> _ClipModelBundle | None:
        if self._model_bundle is not None:
            self._stats.clip_dependencies_available = True
            self._stats.clip_model_loaded = True
            return self._model_bundle

        if self.__class__._dependencies_available is False:
            self._stats.clip_dependencies_available = False
            self._stats.clip_model_loaded = False
            return None

        async with self._load_lock:
            if self._model_bundle is not None:
                self._stats.clip_dependencies_available = True
                self._stats.clip_model_loaded = True
                return self._model_bundle

            if self.__class__._dependencies_available is False:
                self._stats.clip_dependencies_available = False
                self._stats.clip_model_loaded = False
                return None

            bundle = await asyncio.to_thread(
                self._load_model_bundle,
                self.model_name,
                self.pretrained,
            )
            if bundle is None:
                self._stats.clip_dependencies_available = False
                self._stats.clip_model_loaded = False
                return None

            self.__class__._model_bundle = bundle
            self._stats.clip_dependencies_available = True
            self._stats.clip_model_loaded = True
            logger.info("clip_model_loaded model=%s pretrained=%s device=%s", self.model_name, self.pretrained, bundle.device)
            return bundle

    @classmethod
    def _load_model_bundle(cls, model_name: str, pretrained: str) -> _ClipModelBundle | None:
        try:
            import open_clip
            import torch
        except Exception as exc:
            if not cls._dependency_warning_logged:
                logger.warning("clip_dependencies_unavailable error=%s", exc.__class__.__name__)
                cls._dependency_warning_logged = True
            cls._dependencies_available = False
            return None

        try:
            cls._dependencies_available = True
            device = "cuda" if torch.cuda.is_available() else "cpu"
            model, _, preprocess = open_clip.create_model_and_transforms(
                model_name,
                pretrained=pretrained,
                device=device,
            )
            model.eval()
            return _ClipModelBundle(torch=torch, model=model, preprocess=preprocess, device=device)
        except Exception as exc:
            logger.warning("clip_model_load_failed error=%s", exc.__class__.__name__)
            return None

    async def _download_image(self, url: str) -> bytes | None:
        current_url = (url or "").strip()
        if not await _is_public_http_url(current_url):
            return None

        try:
            timeout = httpx.Timeout(self.timeout_seconds, connect=min(self.timeout_seconds, 3.0))
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                },
            ) as client:
                for _ in range(MAX_REDIRECTS + 1):
                    async with client.stream("GET", current_url) as response:
                        if response.is_redirect:
                            redirect_url = response.headers.get("Location")
                            if not redirect_url:
                                return None
                            next_url = urljoin(current_url, redirect_url)
                            if not await _is_public_http_url(next_url):
                                return None
                            current_url = next_url
                            continue

                        if response.status_code >= 400:
                            return None

                        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                        if not content_type.startswith("image/"):
                            return None

                        content_length = _safe_int(response.headers.get("Content-Length"))
                        if content_length is not None and content_length > self.max_bytes:
                            return None

                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > self.max_bytes:
                                return None
                            chunks.append(chunk)

                        content = b"".join(chunks)
                        if not _is_valid_image(content):
                            return None

                        self._stats.images_downloaded_count += 1
                        return content

                return None
        except Exception as exc:
            logger.warning("safe_image_download_failed error=%s", exc.__class__.__name__)
            return None

    @staticmethod
    def _calculate_clip_similarity(
        bundle: _ClipModelBundle,
        source_image: Image.Image,
        candidate_image: Image.Image,
    ) -> float | None:
        torch = bundle.torch
        with torch.no_grad():
            source_tensor = bundle.preprocess(source_image).unsqueeze(0).to(bundle.device)
            candidate_tensor = bundle.preprocess(candidate_image).unsqueeze(0).to(bundle.device)
            source_features = bundle.model.encode_image(source_tensor)
            candidate_features = bundle.model.encode_image(candidate_tensor)
            source_features = source_features / source_features.norm(dim=-1, keepdim=True)
            candidate_features = candidate_features / candidate_features.norm(dim=-1, keepdim=True)
            cosine = float((source_features @ candidate_features.T).item())

        return _clamp01((cosine + 1.0) / 2.0)


async def _is_public_http_url(url: str) -> bool:
    if not url:
        return False

    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False

    if host in {"localhost"} or host.endswith(".localhost") or host.endswith(".local"):
        return False

    if _host_is_private_or_local(host):
        return False

    return not await _hostname_resolves_private_or_local(host)


def _host_is_private_or_local(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False

    return _address_is_private_or_local(address)


async def _hostname_resolves_private_or_local(host: str) -> bool:
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except Exception:
        return True

    for info in infos:
        address_text = info[4][0]
        try:
            address = ipaddress.ip_address(address_text)
        except ValueError:
            return True
        if _address_is_private_or_local(address):
            return True

    return False


def _address_is_private_or_local(address: ipaddress._BaseAddress) -> bool:
    return bool(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def _is_valid_image(content: bytes) -> bool:
    if not content:
        return False

    try:
        image = Image.open(io.BytesIO(content))
        image.verify()
        return bool(image.format)
    except (UnidentifiedImageError, OSError, ValueError):
        return False


def _load_pillow_image(content: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(content))
    return ImageOps.exif_transpose(image).convert("RGB")


def _safe_int(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))
