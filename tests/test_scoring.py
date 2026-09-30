from app.domain.models import ProductCandidate
from app.domain.scoring import score_candidate


def test_score_candidate_uses_weighted_similarity_and_risks() -> None:
    candidate = ProductCandidate(
        source="SerpAPI Google Lens",
        title="Black travel backpack",
        translated_title=None,
        url="https://example.com/item/1",
        image_url="https://example.com/item/1.jpg",
        price=8.5,
        currency="USD",
        moq=100,
        supplier_rating=3.5,
        image_similarity=0.8,
        raw={"result_type": "visual_match"},
    )

    scored = score_candidate(candidate, query_title="black backpack")

    assert scored.similarity_score is not None
    assert scored.similarity_score > 0.65
    assert scored.business_score is not None
    assert "high_moq" in scored.risk_flags
    assert "low_supplier_rating" in scored.risk_flags


def test_score_candidate_fallback_does_not_fake_high_confidence() -> None:
    candidate = ProductCandidate(
        source="unknown",
        title="Some product",
        translated_title=None,
        url="https://example.com/item/2",
    )

    scored = score_candidate(candidate, query_title="unrelated text")

    assert scored.similarity_score is not None
    assert scored.similarity_score <= 0.72
    assert "no_price" in scored.risk_flags
    assert "no_image" in scored.risk_flags
    assert "unknown_source" in scored.risk_flags
