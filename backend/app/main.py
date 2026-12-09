"""FastAPI app entrypoint."""
from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api.contracts import router as contracts_router
from .config import get_settings
from .db import init_db
from .services import bundle_jobs


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Hotel Contract Extraction API",
        version="1.0.0",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.on_event("startup")
    def _startup() -> None:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        init_db()
        # Restart background jobs a previous process (deploy, crash) left
        # unfinished, and delete expired ZIPs.
        bundle_jobs.recover()

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(contracts_router)
    return app


app = create_app()
