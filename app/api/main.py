from __future__ import annotations

from fastapi import FastAPI

from app.api.routes import analyses, auth_1688, health
from app.db.session import init_db


app = FastAPI(title="Kaspi China Product Finder AI")


@app.on_event("startup")
async def startup() -> None:
    await init_db()


app.include_router(health.router)
app.include_router(analyses.router)
app.include_router(auth_1688.router)
