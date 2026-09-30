from app.providers.serpapi_google_lens import SerpApiGoogleLensClient


def test_serpapi_google_lens_normalizes_exact_and_visual_matches() -> None:
    payload = {
        "exact_matches": [
            {
                "title": "Exact backpack",
                "link": "https://example.com/exact",
                "thumbnail": "https://example.com/exact.jpg",
                "source": "Example Shop",
                "price": "$12.50",
            }
        ],
        "visual_matches": [
            {
                "title": "Visual backpack",
                "link": "https://example.com/visual",
                "thumbnail": "https://example.com/visual.jpg",
            }
        ],
    }

    candidates = SerpApiGoogleLensClient(api_key="test").normalize_response(payload)

    assert len(candidates) == 2
    assert candidates[0].source == "SerpAPI Google Lens"
    assert candidates[0].price == 12.5
    assert candidates[0].currency == "USD"
    assert candidates[0].raw["result_type"] == "exact_match"
    assert candidates[1].raw["result_type"] == "visual_match"
