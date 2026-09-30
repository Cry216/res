from __future__ import annotations

from fastapi import FastAPI

from app.api.access_log_privacy import install_auth_1688_access_log_filter
from app.api.routes import analyses, auth_1688, health
from app.db.session import init_db
from app.services.user_1688_auth_browser_service import user_1688_auth_browser_broker


install_auth_1688_access_log_filter()

app = FastAPI(title="Kaspi China Product Finder AI")


@app.on_event("startup")
async def startup() -> None:
    await init_db()


@app.on_event("shutdown")
async def shutdown() -> None:
    await user_1688_auth_browser_broker.shutdown()


app.include_router(health.router)
app.include_router(analyses.router)
app.include_router(auth_1688.router)
