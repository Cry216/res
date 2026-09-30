from __future__ import annotations

import logging

from app.db import repositories


logger = logging.getLogger(__name__)


class FeedbackService:
    async def save_bad_match(
        self,
        *,
        telegram_id: int,
        username: str | None,
        job_id: int | None,
        product_url: str,
    ) -> bool:
        try:
            await repositories.create_feedback(
                telegram_id=telegram_id,
                username=username,
                job_id=job_id,
                product_url=product_url,
                feedback_type="bad_match",
            )
            return True
        except Exception as exc:
            logger.info("feedback_save_failed job_id=%s error=%s", job_id, exc.__class__.__name__)
            return False
