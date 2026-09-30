import asyncio

from app.services.image_similarity_service import ImageSimilarityService


def test_clip_disabled_returns_none_without_heavy_dependencies() -> None:
    async def run():
        service = ImageSimilarityService(enabled=False)

        result = await service.compare_images(
            "https://example.com/source.jpg",
            "https://example.com/candidate.jpg",
        )

        assert result is None
        stats = service.snapshot_stats()
        assert stats.clip_enabled is False
        assert stats.clip_model_loaded is False

    asyncio.run(run())
