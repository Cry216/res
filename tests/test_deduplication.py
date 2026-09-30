from app.domain.deduplication import deduplicate_candidates
from app.domain.models import ProductCandidate


def test_deduplicate_candidates_keeps_better_duplicate_by_url() -> None:
    weak = ProductCandidate(
        source="SerpAPI Google Lens",
        title="Backpack",
        translated_title=None,
        url="https://example.com/item/1",
        similarity_score=0.5,
    )
    strong = ProductCandidate(
        source="1688 Image Search",
        title="Backpack",
        translated_title=None,
        url="https://example.com/item/1/",
        image_url="https://example.com/item/1.jpg",
        price=5,
        currency="CNY",
        similarity_score=0.8,
    )

    result = deduplicate_candidates([weak, strong])

    assert len(result) == 1
    assert result[0].source == "1688 Image Search"


def test_deduplicate_candidates_by_similar_title_and_price() -> None:
    first = ProductCandidate(
        source="1688 Image Search",
        title="Black waterproof laptop backpack",
        translated_title=None,
        url="https://detail.1688.com/offer/1.html",
        price=10.0,
        similarity_score=0.75,
    )
    second = ProductCandidate(
        source="SerpAPI Google Lens",
        title="black waterproof laptop backpack",
        translated_title=None,
        url="https://example.com/product/2",
        price=10.2,
        similarity_score=0.70,
    )

    result = deduplicate_candidates([first, second])

    assert len(result) == 1
    assert result[0].url == first.url
