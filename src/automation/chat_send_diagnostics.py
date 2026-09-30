from __future__ import annotations
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.async_api import Page
else:
    Page = Any

logger = logging.getLogger(__name__)

@dataclass
class ChatSendDiagnostics:
    current_url: str
    page_title: str
    iframe_urls: list[str]
    candidates_tried: list[str]
    screenshot_path: str | None
    error_message: str

    def to_dict(self) -> dict[str, Any]:
        """Convert the diagnostics to a clean dictionary representation for logging/debugging."""
        return {
            "current_url": self.current_url,
            "page_title": self.page_title,
            "iframe_urls": self.iframe_urls,
            "candidates_tried": self.candidates_tried,
            "screenshot_path": self.screenshot_path,
            "error_message": self.error_message,
        }

class ChatSendDiagnosticsCollector:
    @staticmethod
    async def collect(
        page: Page,
        candidates_tried: list[str],
        error: Exception,
        screenshot_dir: Path | str = "data/screenshots"
    ) -> ChatSendDiagnostics:
        """
        Safely collects browser status, list of frames, tried selectors,
        and saves a failure screenshot. No cookies or personal info are touched.
        """
        # 1. Fetch current URL safely
        try:
            current_url = page.url
        except Exception as e:
            logger.debug(f"Failed to fetch page URL for diagnostics: {e}")
            current_url = "unknown"

        # 2. Fetch page title safely
        try:
            page_title = await page.title()
        except Exception as e:
            logger.debug(f"Failed to fetch page title for diagnostics: {e}")
            page_title = "unknown"

        # 3. Retrieve child iframe URLs safely
        iframe_urls = []
        try:
            frames = page.frames
            for frame in frames:
                if frame != page.main_frame:
                    iframe_urls.append(frame.url)
        except Exception as e:
            logger.debug(f"Failed to retrieve frame URLs for diagnostics: {e}")

        # 4. Save screenshot safely
        screenshot_path = None
        try:
            os.makedirs(str(screenshot_dir), exist_ok=True)
            screenshot_root = Path(screenshot_dir)
            path = (
                screenshot_root / "screenshot.png"
                if screenshot_root.name == "1688_chat_composer"
                else screenshot_root / f"chat_composition_error_{int(time.time())}.png"
            )
            await page.screenshot(path=str(path))
            screenshot_path = str(path.absolute())
            logger.info(f"Diagnostics failure screenshot saved to: {screenshot_path}")
        except Exception as e:
            logger.debug(f"Failed to capture diagnostics screenshot: {e}")

        # 5. Extract safe error message
        error_message = str(error)

        return ChatSendDiagnostics(
            current_url=current_url,
            page_title=page_title,
            iframe_urls=iframe_urls,
            candidates_tried=candidates_tried,
            screenshot_path=screenshot_path,
            error_message=error_message
        )
