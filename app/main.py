from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import db, jobs, settings
from .auth import AccessMiddleware
from .config import BASE_DIR, config
from .logging_setup import setup_logging
from .web import router

log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Start – Daten in %s", config.data_dir)
    if os.environ.get("MEDIATHEK_NO_JOBS") != "1":
        jobs.start()
    yield
    await jobs.stop()
    log.info("Beendet")


def create_app() -> FastAPI:
    setup_logging()
    db.init_db()
    app = FastAPI(title="Mediathek → Plex", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(AccessMiddleware)
    # outermost: session must be available inside AccessMiddleware
    app.add_middleware(SessionMiddleware, secret_key=settings.get("session_secret"), session_cookie="mvp_session",
                       max_age=30 * 86400, same_site="lax", https_only=False)
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "app" / "static")), name="static")
    app.include_router(router)
    return app


app = create_app()
