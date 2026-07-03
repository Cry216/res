from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.services.candidate_detail_parser import parse_candidate_product_url


EXAMPLE_URLS = [
    "https://www.aliexpress.com/item/1005007346741320.html",
    "https://www.alibaba.com/product-detail/Custom-Logo-Backpack-School-Bag_1601229926035.html",
    "https://detail.1688.com/offer/700000000001.html",
]


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    for url in EXAMPLE_URLS:
        candidate = await parse_candidate_product_url(url)
        print(f"\n{candidate.marketplace}")
        print(f"url: {candidate.product_url}")
        print(f"status: {candidate.parse_status}")
        print(f"title: {candidate.title}")
        print(f"price: {candidate.price or '-'}")
        print(f"image: {'yes' if candidate.image_url else 'no'}")
        if candidate.reason:
            print(f"reason: {candidate.reason}")


if __name__ == "__main__":
    asyncio.run(main())
