from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

import asyncio
from redis.asyncio import Redis

from app.bot.runner import main
from src.core.config import settings


async def check_redis_health(redis_url: str) -> None:
    try:
        client = Redis.from_url(redis_url)
        await asyncio.wait_for(client.ping(), timeout=2.0)
        await client.aclose()
    except Exception:
        print("\n" + "=" * 80, file=sys.stderr)
        print("CRITICAL ERROR: Local Redis server is down! Please start redis-server.exe first!", file=sys.stderr)
        print("=" * 80 + "\n", file=sys.stderr)
        sys.exit(1)


async def run_bot() -> None:
    await check_redis_health(settings.redis_url)
    await main()


if __name__ == "__main__":
    asyncio.run(run_bot())
