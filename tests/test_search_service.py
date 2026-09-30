import asyncio

from app.domain.models import ProductCandidate
from app.services.search_service import SearchService
from app.services.usage_service import UsageLimitStatus


class FakeCache:
    async def get_candidates(self, key):
        return None

    async def set_candidates(self, key, candidates, ttl_seconds=3600):
        return None


class FakeUsage:
    def __init__(self):
        self.calls = []

    async def check_daily_limit(self, telegram_id):
        return UsageLimitStatus(allowed=True, limit=20, used=0)

    async def record_provider_call(self, **kwargs):
        self.calls.append(kwargs)


class FakePersistence:
    async def create_job(self, **kwargs):
        return 123

    async def mark_job_running(self, job_id):
        return None

    async def finish_job(self, job_id, *, status, error_message=None, duration_ms=None):
        self.status = status
        self.duration_ms = duration_ms

    async def save_results(self, **kwargs):
        self.saved = kwargs


class FailingProvider:
    name = "failing_provider"

    async def search_by_image(self, image_url):
        raise RuntimeError("provider down")

    async def search_by_image_file(self, file_path):
        raise RuntimeError("provider down")

    async def search_by_text(self, query):
        raise RuntimeError("provider down")


class WorkingProvider:
    name = "working_provider"

    async def search_by_image(self, image_url):
        return [
            ProductCandidate(
                source="1688 Image Search",
                title="Black backpack",
                translated_title=None,
                url="https://detail.1688.com/offer/1.html",
                image_url="https://example.com/1.jpg",
                price=5.0,
                currency="CNY",
                image_similarity=0.7,
                raw={"offer_id": "1"},
            )
        ]

    async def search_by_image_file(self, file_path):
        return await self.search_by_image(file_path)

    async def search_by_text(self, query):
        return await self.search_by_image(query)


class CatalogLinkProvider:
    name = "catalog_link_provider"

    async def search_by_image(self, image_url):
        return [
            ProductCandidate(
                source="manual fallback",
                title="Search page",
                translated_title=None,
                url="https://www.aliexpress.com/wholesale?SearchText=black+backpack",
            )
        ]

    async def search_by_image_file(self, file_path):
        return await self.search_by_image(file_path)

    async def search_by_text(self, query):
        return await self.search_by_image(query)


class WeakRealProvider:
    name = "weak_real_provider"

    async def search_by_image(self, image_url):
        return [
            ProductCandidate(
                source="unknown",
                title="Black backpack",
                translated_title=None,
                url="https://www.aliexpress.com/item/1005001234567890.html",
            )
        ]

    async def search_by_image_file(self, file_path):
        return await self.search_by_image(file_path)

    async def search_by_text(self, query):
        return await self.search_by_image(query)


class MissingDataProvider:
    name = "missing_data_provider"

    async def search_by_image(self, image_url):
        return [
            ProductCandidate(
                source="1688 Image Search",
                title="Black backpack",
                translated_title=None,
                url="https://detail.1688.com/offer/1234567890123.html",
                image_url="https://example.com/1.jpg",
                image_similarity=0.7,
                raw={"offer_id": "1234567890123"},
            )
        ]

    async def search_by_image_file(self, file_path):
        return await self.search_by_image(file_path)

    async def search_by_text(self, query):
        return await self.search_by_image(query)


class VisualRerankProvider:
    name = "visual_rerank_provider"

    async def search_by_image(self, image_url):
        return [
            ProductCandidate(
                source="1688 Image Search",
                title="Black backpack same category",
                translated_title=None,
                url="https://detail.1688.com/offer/111222333444.html",
                image_url="https://cdn.example.com/weak.jpg",
                price=5.0,
                currency="CNY",
                raw={"offer_id": "111222333444"},
            ),
            ProductCandidate(
                source="1688 Image Search",
                title="Black backpack closer visual",
                translated_title=None,
                url="https://detail.1688.com/offer/555666777888.html",
                image_url="https://cdn.example.com/strong.jpg",
                price=6.0,
                currency="CNY",
                raw={"offer_id": "555666777888"},
            ),
        ]

    async def search_by_image_file(self, file_path):
        return await self.search_by_image(file_path)

    async def search_by_text(self, query):
        return await self.search_by_image(query)


class NoopParser:
    async def parse(self, url):
        return None


class FailingParser:
    async def parse(self, url):
        raise RuntimeError("parse failed")


class FakeImageSimilarityService:
    enabled = True

    def __init__(self, values):
        self.values = values
        self.calls = []

    async def compare_images(self, source_image_url, candidate_image_url):
        self.calls.append((source_image_url, candidate_image_url))
        return self.values.get(candidate_image_url)


class NoneImageSimilarityService:
    enabled = True

    async def compare_images(self, source_image_url, candidate_image_url):
        return None


def test_search_service_continues_when_one_provider_fails() -> None:
    async def run():
        usage = FakeUsage()
        persistence = FakePersistence()
        service = SearchService(
            providers=[FailingProvider(), WorkingProvider()],
            cache=FakeCache(),
            usage_service=usage,
            persistence=persistence,
            page_parser=NoopParser(),
            image_similarity_service=NoneImageSimilarityService(),
        )

        result = await service.search(
            telegram_id=1,
            username="tester",
            input_type="photo",
            input_value="telegram_photo:file-id",
            image_url="https://example.com/photo.jpg",
        )

        assert result.job_id == 123
        assert len(result.top_candidates) == 1
        assert result.top_candidates[0].url == "https://detail.1688.com/offer/1.html"
        assert any(call["status"] == "failed" for call in usage.calls)
        assert any(call["status"] == "ok" for call in usage.calls)
        assert persistence.status == "succeeded"

    asyncio.run(run())


def test_catalog_links_are_not_mixed_into_product_candidates() -> None:
    async def run():
        persistence = FakePersistence()
        service = SearchService(
            providers=[CatalogLinkProvider()],
            cache=FakeCache(),
            usage_service=FakeUsage(),
            persistence=persistence,
            page_parser=NoopParser(),
            image_similarity_service=NoneImageSimilarityService(),
        )

        result = await service.search(
            telegram_id=1,
            username="tester",
            input_type="text",
            input_value="black backpack",
            source_title="black backpack",
        )

        assert result.real_candidate_count == 0
        assert result.candidates == []
        assert result.top_candidates == []
        assert persistence.status == "failed"

    asyncio.run(run())


def test_weak_candidates_are_possible_alternatives_not_best_matches() -> None:
    async def run():
        service = SearchService(
            providers=[WeakRealProvider()],
            cache=FakeCache(),
            usage_service=FakeUsage(),
            persistence=FakePersistence(),
            page_parser=NoopParser(),
            image_similarity_service=NoneImageSimilarityService(),
        )

        result = await service.search(
            telegram_id=1,
            username="tester",
            input_type="text",
            input_value="black backpack",
            source_title="black backpack",
        )

        assert result.real_candidate_count == 1
        assert result.best_matches == []
        assert len(result.possible_alternatives) == 1
        assert "weak_similarity" in result.possible_alternatives[0].risk_flags

    asyncio.run(run())


def test_search_service_continues_when_candidate_page_parser_fails() -> None:
    async def run():
        service = SearchService(
            providers=[MissingDataProvider()],
            cache=FakeCache(),
            usage_service=FakeUsage(),
            persistence=FakePersistence(),
            page_parser=FailingParser(),
            image_similarity_service=NoneImageSimilarityService(),
        )

        result = await service.search(
            telegram_id=1,
            username="tester",
            input_type="text",
            input_value="black backpack",
            source_title="black backpack",
        )

        assert result.real_candidate_count == 1
        assert len(result.top_candidates) == 1
        assert result.top_candidates[0].url == "https://detail.1688.com/offer/1234567890123.html"

    asyncio.run(run())


def test_search_service_stores_image_similarity_from_service() -> None:
    async def run():
        image_similarity_service = FakeImageSimilarityService(
            {"https://cdn.example.com/strong.jpg": 0.88}
        )
        service = SearchService(
            providers=[VisualRerankProvider()],
            cache=FakeCache(),
            usage_service=FakeUsage(),
            persistence=FakePersistence(),
            page_parser=NoopParser(),
            image_similarity_service=image_similarity_service,
        )

        result = await service.search(
            telegram_id=1,
            username="tester",
            input_type="photo",
            input_value="telegram_photo:file-id",
            image_url="https://kaspi.example.com/source.jpg",
            source_title="black backpack",
        )

        candidate = next(item for item in result.candidates if item.image_url == "https://cdn.example.com/strong.jpg")
        assert candidate.image_similarity == 0.88
        assert image_similarity_service.calls

    asyncio.run(run())


def test_search_service_reranks_candidates_by_image_similarity() -> None:
    async def run():
        service = SearchService(
            providers=[VisualRerankProvider()],
            cache=FakeCache(),
            usage_service=FakeUsage(),
            persistence=FakePersistence(),
            page_parser=NoopParser(),
            image_similarity_service=FakeImageSimilarityService(
                {
                    "https://cdn.example.com/weak.jpg": 0.42,
                    "https://cdn.example.com/strong.jpg": 0.90,
                }
            ),
        )

        result = await service.search(
            telegram_id=1,
            username="tester",
            input_type="photo",
            input_value="telegram_photo:file-id",
            image_url="https://kaspi.example.com/source.jpg",
            source_title="black backpack",
        )

        assert result.candidates[0].image_url == "https://cdn.example.com/strong.jpg"
        assert result.candidates[0].image_similarity == 0.90

    asyncio.run(run())


def test_search_service_continues_when_image_similarity_returns_none() -> None:
    async def run():
        service = SearchService(
            providers=[VisualRerankProvider()],
            cache=FakeCache(),
            usage_service=FakeUsage(),
            persistence=FakePersistence(),
            page_parser=NoopParser(),
            image_similarity_service=NoneImageSimilarityService(),
        )

        result = await service.search(
            telegram_id=1,
            username="tester",
            input_type="photo",
            input_value="telegram_photo:file-id",
            image_url="https://kaspi.example.com/source.jpg",
            source_title="black backpack",
        )

        assert result.real_candidate_count == 2
        assert result.top_candidates
        assert all(candidate.image_similarity is None for candidate in result.candidates)

    asyncio.run(run())


def test_weak_image_similarity_adds_weak_similarity_risk() -> None:
    async def run():
        service = SearchService(
            providers=[VisualRerankProvider()],
            cache=FakeCache(),
            usage_service=FakeUsage(),
            persistence=FakePersistence(),
            page_parser=NoopParser(),
            image_similarity_service=FakeImageSimilarityService(
                {
                    "https://cdn.example.com/weak.jpg": 0.40,
                    "https://cdn.example.com/strong.jpg": 0.40,
                }
            ),
        )

        result = await service.search(
            telegram_id=1,
            username="tester",
            input_type="photo",
            input_value="telegram_photo:file-id",
            image_url="https://kaspi.example.com/source.jpg",
            source_title="black backpack",
        )

        assert result.candidates
        assert all("weak_similarity" in candidate.risk_flags for candidate in result.candidates)

    asyncio.run(run())
