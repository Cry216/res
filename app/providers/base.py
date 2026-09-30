from __future__ import annotations

from typing import Protocol

from app.domain.models import ProductCandidate


class ProductSearchProvider(Protocol):
    name: str

    async def search_by_image(self, image_url: str) -> list[ProductCandidate]:
        ...

    async def search_by_image_file(self, file_path: str) -> list[ProductCandidate]:
        ...

    async def search_by_text(self, query: str) -> list[ProductCandidate]:
        ...
