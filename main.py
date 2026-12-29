"""FastAPI app: JSON API under /api and the web interface at /."""
from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles

from .config import Settings
from .db import HistoryStore
from .prompts import TONES
from .providers import ProviderError, build_provider
from .refiner import Refiner
from .schemas import RefineRequest, RefineResponse, StatsResponse

logger = logging.getLogger("secondlang")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
DEFAULT_HOSTS = "127.0.0.1,localhost,testserver"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    provider = build_provider(settings)
    refiner = Refiner(provider, native_language=settings.native_language)
    store = HistoryStore(settings.db_path)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        store.init()
        yield

    app = FastAPI(title="SecondLang", version="1.0.0", lifespan=lifespan,
                  description="Refine English phrases for formal or family conversations.")

    # Reject unexpected Host headers, so another website can't reach this local
    # server through DNS rebinding. Set ALLOWED_HOSTS to deploy or use it on a LAN.
    hosts = [h.strip() for h in os.getenv("ALLOWED_HOSTS", DEFAULT_HOSTS).split(",") if h.strip()]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "provider": provider.name, "model": provider.model}

    @app.get("/api/tones")
    async def tones():
        return [{"id": k, "label": v["label"], "audience": v["audience"]} for k, v in TONES.items()]

    @app.post("/api/refine", response_model=RefineResponse)
    async def refine(req: RefineRequest):
        try:
            result = await refiner.refine(req.text, req.tone, req.context)
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            # Dropped connections and unexpected response shapes from a provider.
            logger.exception("Refine failed with provider %s", provider.label)
            raise HTTPException(
                status_code=502,
                detail="The model service gave an unexpected response. Please try again.",
            ) from exc

        if not req.save:
            return result
        try:
            return await run_in_threadpool(store.save, result)
        except sqlite3.Error:
            # Don't throw away a finished answer just because history failed.
            logger.exception("Could not save to history")
            return result

    # The routes below use plain `def`, so FastAPI runs their blocking SQLite
    # calls in a thread pool instead of on the event loop.
    @app.get("/api/history", response_model=list[RefineResponse])
    def history(limit: int = Query(50, ge=1, le=500)):
        return store.list(limit)

    @app.delete("/api/history/{item_id}")
    def delete_item(item_id: int):
        if not store.delete(item_id):
            raise HTTPException(status_code=404, detail="Not found")
        return {"deleted": item_id}

    @app.delete("/api/history")
    def clear_history():
        return {"deleted": store.clear()}

    @app.get("/api/stats", response_model=StatsResponse)
    def stats():
        return store.stats()

    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app


app = create_app()
