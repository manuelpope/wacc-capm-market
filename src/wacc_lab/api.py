"""FastAPI application."""

from __future__ import annotations

import logging
import math
import re
import time
import uuid

from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from typing import Annotated

from .config import STATIC_DIR, WIKI_DIR, Settings
from .db import Store
from .models import AnalysisResult, Overrides, SensitivityGridModel
from .providers.analyst import AnalystExtractor
from .providers.base import ProviderError, TickerNotFoundError
from .providers.llm import LLMConfig, OpenAICompatibleClient
from .providers.news import YahooNewsProvider
from .providers.yahoo import YahooProvider
from .service import AnalysisService, OverridesSavedError

# What a Yahoo Finance symbol looks like: letters, digits, a dot (BRK.B) and
# the caret of an index (^GSPC). The ticker travels to the Yahoo request, to
# the SQL query (parameterized, so it is safe there) and to the prompt of the
# analyst model, where a symbol that carries an instruction would be an
# injection. A pattern keeps the three of them honest. Lower case is allowed
# because the symbol is uppercased before it is used.
TICKER_PATTERN = r"^[A-Za-z0-9.\-^]{1,15}$"
Ticker = Annotated[
    str,
    Path(
        pattern=TICKER_PATTERN,
        description="A Yahoo Finance symbol, for example AAPL, BRK.B or ^GSPC",
    ),
]

LOGGER = logging.getLogger("wacc_lab.api")


def configure_logging(level: str = "INFO") -> None:
    """Send the log of the application to the standard output.

    Without this the lines of the application end up in the logger of the
    root, which has no handler of its own, and a request that takes four
    minutes leaves no trace.
    """
    logger = logging.getLogger("wacc_lab")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s")
        )
        logger.addHandler(handler)
    # The lines are written by the handler of this logger and not by the one
    # of the root, which would write them a second time.
    logger.propagate = False
    logger.setLevel(level.upper() if isinstance(level, str) else "INFO")


def _without_infinities(value: object) -> object:
    """Replace the values that JSON cannot carry.

    Python's JSON parser accepts `NaN` and `Infinity` as literals, and the
    validation error of a request that carries one quotes the offending
    value back. A response body cannot hold an infinity, so the error itself
    would fail to render and the client would get a 500 instead of the 422
    that explains what is wrong.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _without_infinities(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_without_infinities(item) for item in value]
    return value


def build_service(settings: Settings | None = None) -> AnalysisService:
    settings = settings or Settings.from_env()
    store = Store(settings.db_path)
    provider = YahooProvider()

    analyst: AnalystExtractor | None = None
    if settings.llm.enabled:
        client = OpenAICompatibleClient(
            LLMConfig(
                base_url=settings.llm.base_url,
                model=settings.llm.model,
                api_key=settings.llm.api_key,
                timeout=settings.llm.timeout,
                mode=settings.llm.mode,
                user=settings.llm.user,
                reasoning_effort=settings.llm.reasoning_effort,
            )
        )
        analyst = AnalystExtractor(
            client, model_label=f"the analyst model ({settings.llm.model})"
        )

    return AnalysisService(
        store=store,
        provider=provider,
        ttl_hours=settings.ttl_hours,
        analyst=analyst,
        news_provider=YahooNewsProvider(),
        news_ttl_hours=settings.news_ttl_hours,
        news_limit=settings.news_limit,
        growth_ceiling=settings.growth_ceiling,
        max_wacc_spread=settings.max_wacc_spread,
    )


def create_app(service: AnalysisService | None = None) -> FastAPI:
    settings = Settings.from_env()
    configure_logging(settings.log_level)
    active_service = service or build_service(settings)

    app = FastAPI(
        title="WACC Lab",
        version="1.0.0",
        description=(
            "Computes WACC, g and a simple DCF for Yahoo Finance tickers and "
            "stores the results in SQLite."
        ),
    )
    app.state.service = active_service
    app.state.settings = settings

    @app.middleware("http")
    async def log_the_request(request: Request, call_next):
        """Every request is logged with an id and how long it took.

        The id comes in the header when the caller sends one, so that the
        lines of a request can be found in the log of the model and of the
        store. Without a log, a request that takes four minutes is a
        mystery.
        """
        request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex[:12]
        request.state.request_id = request_id
        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            LOGGER.exception(
                "%s %s failed after %.0fms", request.method, request.url.path,
                (time.monotonic() - started) * 1000.0,
            )
            raise
        elapsed = (time.monotonic() - started) * 1000.0
        LOGGER.info(
            "%s %s -> %s in %.0fms",
            request.method,
            request.url.path,
            response.status_code,
            elapsed,
        )
        response.headers["X-Request-Id"] = request_id
        response.headers["X-Elapsed-Ms"] = f"{elapsed:.0f}"
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": jsonable_encoder(_without_infinities(exc.errors()))},
        )

    @app.get("/api/health")
    async def health() -> dict[str, object]:
        """The state of the service, in a route that never waits.

        The endpoint is asynchronous on purpose: a synchronous route runs in
        the threadpool, the same pool the analysis requests use, and a pool
        full of slow answers is a pool that cannot answer the health check
        either. The container then believes the app is broken and restarts
        it. An asynchronous route runs on the event loop, which is never
        blocked by the work of the pool.
        """
        analyst = active_service.analyst
        return {
            "status": "ok",
            "database": str(active_service.store.path),
            "ttl_hours": active_service.ttl_hours,
            "env_file": str(settings.env_file) if settings.env_file else None,
            "news": {
                "enabled": active_service.news_provider is not None,
                "ttl_hours": active_service.news_ttl_hours,
                "limit": active_service.news_limit,
            },
            "analyst": {
                "enabled": analyst is not None,
                "model": analyst.model_label if analyst else None,
                "model_name": settings.llm.model,
                "base_url": settings.llm.base_url,
                "mode": settings.llm.mode,
                "user": settings.llm.user,
                "api_key": "set" if settings.llm.api_key else "missing",
            },
        }

    @app.get("/api/tickers")
    def tickers() -> dict[str, object]:
        items = active_service.store.list_universe()
        return {"count": len(items), "tickers": items}

    @app.get("/api/analysis/{ticker}", response_model=AnalysisResult)
    def analysis(
        ticker: Ticker,
        refresh: bool = Query(default=False, description="Recompute from Yahoo"),
        use_llm: bool = Query(
            default=True, description="Let the analyst model fill the missing inputs"
        ),
    ) -> AnalysisResult:
        try:
            return active_service.analyze(ticker, refresh=refresh, use_llm=use_llm)
        except TickerNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get(
        "/api/analysis/{ticker}/sensitivity", response_model=SensitivityGridModel
    )
    def sensitivity(
        ticker: Ticker,
        span: float = Query(
            default=0.02,
            ge=0.001,
            le=0.25,
            description="Half width of the grid",
        ),
        step: float = Query(
            default=0.005,
            ge=0.0005,
            le=0.05,
            description="Distance between two points",
        ),
        use_llm: bool = Query(default=True),
    ) -> SensitivityGridModel:
        try:
            return active_service.sensitivity(
                ticker, use_llm=use_llm, span=span, step=step
            )
        except TickerNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except ValueError as exc:
            # The grid cannot be built with those parameters.
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/analysis/{ticker}/overrides", response_model=AnalysisResult)
    def set_overrides(
        ticker: Ticker, overrides: Overrides, use_llm: bool = Query(default=True)
    ) -> AnalysisResult:
        try:
            return active_service.set_overrides(ticker, overrides, use_llm=use_llm)
        except OverridesSavedError as exc:
            # The overrides are saved: the answer says so, so that the reader
            # does not think that nothing happened.
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except TickerNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.delete("/api/analysis/{ticker}/overrides", response_model=AnalysisResult)
    def clear_overrides(ticker: Ticker, use_llm: bool = Query(default=True)) -> AnalysisResult:
        try:
            return active_service.clear_overrides(ticker, use_llm=use_llm)
        except TickerNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html")

    if WIKI_DIR.is_dir():
        # The wiki is served next to the interface. FastAPI keeps /docs for
        # its own interactive documentation.
        app.mount("/wiki", StaticFiles(directory=str(WIKI_DIR), html=True), name="wiki")

    return app


app = create_app()
