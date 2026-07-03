from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from app.browser import hello_1688 as hello_module
from app.services.supplier_chat.negotiation_service import build_supplier_chinese_message


DEFAULT_URL = "https://detail.1688.com/offer/625516168777.html?offerId=625516168777&spm=a260k.home2025.recommendpart.193"
DEFAULT_REQUEST = "\u044f \u0445\u043e\u0447\u0443 \u043a\u0443\u043f\u0438\u0442\u044c 15 \u0448\u0442, \u0443\u0437\u043d\u0430\u0439 \u0437\u0430 \u0434\u043e\u0441\u0442\u0430\u0432\u043a\u0443 \u0431\u0435\u0437\u043e\u043f\u0430\u0441\u043d\u0430\u044f \u043b\u0438 \u043e\u043d\u0430"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the real visible 1688 first-contact browser send path.")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--chat-url", default="", help="Optional direct 1688 chat URL for send-layer validation.")
    parser.add_argument("--request", default=DEFAULT_REQUEST)
    parser.add_argument("--message-zh", default="", help="Optional already-prepared supplier message.")
    parser.add_argument(
        "--user-id",
        type=int,
        default=int(os.getenv("DIRECT_1688_USER_ID") or os.getenv("TELEGRAM_USER_ID") or "1682256862"),
        help="Telegram user id whose persistent 1688 browser profile should be reused.",
    )
    return parser.parse_args()


def result_payload(result: Any, *, prepared_message: str, user_id: int) -> dict[str, Any]:
    if is_dataclass(result):
        payload = asdict(result)
    elif isinstance(result, dict):
        payload = dict(result)
    else:
        payload = dict(getattr(result, "__dict__", {}))
    payload.update(
        {
            "user_id": user_id,
            "prepared_message_length": len(prepared_message),
            "prepared_message": prepared_message,
            "final_result": "sent" if payload.get("success") and payload.get("message_sent") else payload.get("error"),
        }
    )
    return payload


async def main() -> int:
    args = parse_args()
    os.environ.setdefault("VISIBLE_1688_AUTOMATION", "true")
    os.environ.setdefault("ALLOW_UNVERIFIED_1688_CHAT_SEND", "true")
    prepared_message = args.message_zh.strip() or build_supplier_chinese_message(args.request)
    if args.chat_url.strip():
        result = await asyncio.to_thread(
            send_existing_chat_message,
            chat_url=args.chat_url.strip(),
            user_id=args.user_id,
            prepared_message=prepared_message,
        )
    else:
        result = await hello_module.send_1688_message_with_uc(
            url=args.url,
            user_id=args.user_id,
            message_text=prepared_message,
            allow_unverified_chat_send=True,
        )
    payload = result_payload(result, prepared_message=prepared_message, user_id=args.user_id)
    print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
    return 0 if payload.get("success") and payload.get("message_sent") else 1


def send_existing_chat_message(*, chat_url: str, user_id: int, prepared_message: str) -> Any:
    hello_module._ensure_selenium_available()
    visible_debug = hello_module._visible_1688_automation_enabled()
    options = hello_module.uc.ChromeOptions()
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--start-maximized")
    hello_module._set_page_load_strategy_eager(options)
    profile_dir = str(hello_module._browser_profile_dir(user_id))
    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    profile_directory = os.getenv("SUPPLIER_1688_PROFILE_DIRECTORY", "").strip()
    if profile_directory:
        options.add_argument(f"--profile-directory={profile_directory}")
    driver = hello_module.uc.Chrome(
        options=options,
        user_data_dir=profile_dir,
        version_main=hello_module.settings.UC_CHROME_VERSION_MAIN or None,
    )
    success = False
    try:
        hello_module._set_driver_implicit_wait(driver, 0)
        hello_module._set_driver_page_load_timeout(driver, hello_module.PRODUCT_LOAD_TIMEOUT_SECONDS)
        driver.get(chat_url)
        requested_offer_id = hello_module._offer_id_from_1688_url(chat_url)
        result = hello_module.send_message_in_open_1688_chat(
            driver,
            prepared_message,
            requested_offer_id=requested_offer_id,
            visible_debug=visible_debug,
            flow_deadline=None,
        )
        success = result.success
        return {
            "success": result.success,
            "message_sent": result.success,
            "needs_auth": False,
            "error": None if result.success else result.result,
            "supplier_chat_url": result.supplier_chat_url,
            "browser_left_open": not result.success,
        }
    finally:
        try:
            if success and hello_module._close_browser_on_success():
                driver.quit()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
