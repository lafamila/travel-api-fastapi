from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

try:
    from .config import TRAVEL_ALLOWED_ORIGINS, TRAVEL_ENABLE_PLAYWRIGHT_FALLBACK
    from .connectors import init_db
    from .routers.courses import router as courses_router
    from .routers.friends import router as friends_router
    from .routers.imports import router as imports_router
    from .routers.places import router as places_router
    from .routers.region_todo_memo import (
        PRIVATE_RESPONSE_HEADERS,
        is_region_todo_memo_path,
        router as region_todo_memo_router,
    )
    from .routers.session import router as session_router
    from .routers.uploads import router as uploads_router
    from .services.media import cleanup_stale_temporary_media
    from .services.storage import ensure_bucket
except ImportError:  # pragma: no cover
    from config import TRAVEL_ALLOWED_ORIGINS, TRAVEL_ENABLE_PLAYWRIGHT_FALLBACK
    from connectors import init_db
    from routers.courses import router as courses_router
    from routers.friends import router as friends_router
    from routers.imports import router as imports_router
    from routers.places import router as places_router
    from routers.region_todo_memo import (
        PRIVATE_RESPONSE_HEADERS,
        is_region_todo_memo_path,
        router as region_todo_memo_router,
    )
    from routers.session import router as session_router
    from routers.uploads import router as uploads_router
    from services.media import cleanup_stale_temporary_media
    from services.storage import ensure_bucket


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    ensure_bucket()
    cleanup_stale_temporary_media()

    browser = None
    playwright = None
    if TRAVEL_ENABLE_PLAYWRIGHT_FALLBACK:
        try:
            from playwright.async_api import async_playwright

            playwright = await async_playwright().start()
            browser = await playwright.chromium.launch(headless=True)
        except Exception:
            logging.getLogger(__name__).exception(
                "Playwright fallback is unavailable; static map parsers remain active"
            )
    app.state.browser = browser
    app.state.playwright = playwright
    print("Travel API Server started successfully")

    yield

    if browser:
        await browser.close()
    if playwright:
        await playwright.stop()


app = FastAPI(title="Travel API", lifespan=lifespan)


@app.middleware("http")
async def protect_region_todo_memo_responses(request: Request, call_next):
    response = await call_next(request)
    if is_region_todo_memo_path(request.url.path):
        response.headers.update(PRIVATE_RESPONSE_HEADERS)
    return response


@app.exception_handler(RequestValidationError)
async def safe_region_todo_memo_validation_error(
    request: Request, exc: RequestValidationError
):
    if not is_region_todo_memo_path(request.url.path):
        return await request_validation_exception_handler(request, exc)
    errors = [
        {
            key: value
            for key, value in item.items()
            if key in {"type", "loc", "msg"}
        }
        for item in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content={"detail": errors},
        headers=PRIVATE_RESPONSE_HEADERS,
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=TRAVEL_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(places_router)
app.include_router(courses_router)
app.include_router(uploads_router)
app.include_router(friends_router)
app.include_router(session_router)
app.include_router(imports_router)
app.include_router(region_todo_memo_router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8010)
