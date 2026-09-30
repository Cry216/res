from app.services.search_query_builder import SearchQueryBuilder


def test_shoes_title_does_not_generate_clothing_query() -> None:
    result = SearchQueryBuilder().build(product_title="Кроссовки Merrell черный")

    assert result.detected_category == "shoes"
    assert result.brand == "Merrell"
    assert "Merrell" in result.english_query
    assert "black" in result.english_query
    assert "clothing" not in result.english_query
    assert all("clothing" not in query for query in result.english_alternative_queries)


def test_backpack_title_generates_backpack_query() -> None:
    result = SearchQueryBuilder().build(product_title="Черный школьный рюкзак")

    assert result.detected_category == "backpack_bags"
    assert "black" in result.english_query
    assert "backpack" in result.english_query
    assert "书包" in result.chinese_alternative_queries


def test_electronics_title_generates_electronics_query() -> None:
    result = SearchQueryBuilder().build(product_title="Наушники JBL беспроводные черные")

    assert result.detected_category == "electronics"
    assert result.brand == "JBL"
    assert "JBL" in result.english_query
    assert "earbuds" in result.english_query
    assert result.chinese_query.endswith("耳机")


def test_unknown_category_does_not_become_clothing() -> None:
    result = SearchQueryBuilder().build(product_title="Набор редких аксессуаров")

    assert result.detected_category is None
    assert "unknown_category" in result.risk_flags
    assert "clothing" not in result.english_query


def test_brand_is_preserved_and_generic_alternatives_exist() -> None:
    result = SearchQueryBuilder().build(product_title="Кроссовки Nike черные")

    assert result.brand == "Nike"
    assert result.english_query.startswith("Nike black")
    assert any("Nike" not in query for query in result.english_alternative_queries)
