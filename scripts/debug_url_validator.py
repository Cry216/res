from __future__ import annotations

import sys
from pathlib import Path


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.services.search.url_validator import validate_candidate_url


CASES = [
    ("AliExpress search URL is rejected", "https://www.aliexpress.com/wholesale?SearchText=black+backpack", False),
    ("Alibaba search URL is rejected", "https://www.alibaba.com/trade/search?SearchText=black+backpack", False),
    (
        "1688 search URL is rejected",
        "https://s.1688.com/selloffer/offer_search.htm?keywords=%E8%83%8C%E5%8C%85",
        False,
    ),
    (
        "mock URLs are rejected",
        "https://www.alibaba.com/product-detail/mock-product_160000000001.html",
        False,
    ),
    (
        "placeholder AliExpress ID is rejected",
        "https://www.aliexpress.com/item/1005000000000001.html",
        False,
    ),
    (
        "short obvious placeholder ID is rejected",
        "https://www.aliexpress.com/item/123456.html",
        False,
    ),
    (
        "placeholder 1688 ID is rejected",
        "https://detail.1688.com/offer/700000000001.html",
        False,
    ),
    (
        "real-looking AliExpress item URL is accepted",
        "https://www.aliexpress.com/item/3256807338123456.html",
        True,
    ),
    (
        "regional AliExpress item URL is accepted",
        "https://pl.aliexpress.com/item/3256807338123456.html",
        True,
    ),
    (
        "real-looking Alibaba product-detail URL is accepted",
        "https://www.alibaba.com/product-detail/Factory-Travel-Backpack_1601234567890.html",
        True,
    ),
    (
        "real-looking 1688 offer URL is accepted",
        "https://detail.1688.com/offer/764312345678.html",
        True,
    ),
]


def main() -> None:
    failed = 0

    for label, url, expected in CASES:
        is_valid, reason = validate_candidate_url(url)
        status = "PASS" if is_valid == expected else "FAIL"
        print(f"{status}: {label}")
        print(f"  valid={is_valid}, reason={reason}, url={url}")
        if is_valid != expected:
            failed += 1

    if failed:
        raise SystemExit(1)

    print("\nAll URL validator checks passed.")


if __name__ == "__main__":
    main()
