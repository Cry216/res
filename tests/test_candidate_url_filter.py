from app.domain.candidate_url_filter import CandidateUrlFilter


def test_catalog_and_search_urls_are_rejected() -> None:
    url_filter = CandidateUrlFilter()
    urls = [
        "https://www.aliexpress.com/wholesale?SearchText=black+backpack",
        "https://www.alibaba.com/trade/search?SearchText=black+backpack",
        "https://s.1688.com/selloffer/offer_search.htm?keywords=black+backpack",
        "https://www.alibaba.com/showroom/backpack.html",
    ]

    for url in urls:
        result = url_filter.classify(url)
        assert not result.accepted
        assert result.reason == "search_or_catalog_url"


def test_real_product_urls_are_accepted() -> None:
    url_filter = CandidateUrlFilter()
    urls = [
        "https://www.aliexpress.com/item/1005001234567890.html",
        "https://m.aliexpress.com/i/1005001234567890.html",
        "https://www.alibaba.com/product-detail/Black-Backpack_1600123456789.html",
        "https://detail.1688.com/offer/1234567890123.html",
    ]

    for url in urls:
        result = url_filter.classify(url)
        assert result.accepted
        assert result.reason == "ok"


def test_empty_and_unsupported_urls_are_rejected() -> None:
    url_filter = CandidateUrlFilter()

    assert url_filter.classify("").reason == "empty_url"
    assert url_filter.classify("https://example.com/item/123.html").reason == "unsupported_marketplace"
