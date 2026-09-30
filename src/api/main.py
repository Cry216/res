from __future__ import annotations

from fastapi import FastAPI, Header, HTTPException, Request

from src.core.config import settings
from src.services.okta_integration import handle_okta_cargo_webhook
from src.tasks.worker import estimate_negotiation_queue_position


app = FastAPI(title="1688 Turn-Based Negotiation Agent")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readiness")
async def readiness() -> dict[str, object]:
    queue_position = await estimate_negotiation_queue_position()
    return {
        "status": "ready",
        "broker": settings.taskiq_broker,
        "queue": settings.taskiq_queue_name,
        "queue_depth_estimate": queue_position,
        "max_playwright_contexts": settings.max_playwright_contexts,
    }


@app.post("/webhooks/okta/cargo")
async def okta_cargo_webhook(
    request: Request,
    x_okta_cargo_secret: str | None = Header(default=None),
) -> dict[str, object]:
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid_json") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload_must_be_object")

    result = await handle_okta_cargo_webhook(
        payload,
        provided_secret=x_okta_cargo_secret,
    )
    if not result["accepted"]:
        raise HTTPException(status_code=401, detail=result.get("error") or "webhook_rejected")
    return result
