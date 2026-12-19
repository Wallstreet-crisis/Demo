import asyncio
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ifrontier.app.api import router as api_router
from ifrontier.app.ws import router as ws_router
from ifrontier.app.authz import AuthzMiddleware, router as auth_router
from ifrontier.app.clock_api import router as clock_router
from ifrontier.app.bluegold_api import router as bluegold_router
from ifrontier.app.information_api import router as information_router
from ifrontier.app.information_materials_api import router as information_materials_router
from ifrontier.app.world_studio_api import router as world_studio_router
from ifrontier.app.world_delivery_api import router as world_delivery_router
from ifrontier.app.news_mutation_api import router as news_mutation_router
from ifrontier.app.market_inventory_api import router as market_inventory_router
from ifrontier.app.market_reaction_api import router as market_reaction_router
from ifrontier.app.news_economy_api import router as news_economy_router
from ifrontier.app.news_flow_api import router as news_flow_router
from ifrontier.app.history_api import router as history_router
from ifrontier.infra.sqlite.db import room_id_var
from ifrontier.app.room_engine import room_manager
from ifrontier.app.room_meta import room_exists

# 房间激活保护常量
_MAX_ACTIVE_ROOMS = 20
_ROOM_ACTIVATE_COOLDOWN_S = 2.0
_last_room_activate_at: float = 0.0
 
 
def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 启动默认房间，保持向后兼容
        await room_manager.start_room("default")
        try:
            yield
        finally:
            await room_manager.stop_all()

    app = FastAPI(title="Information Frontier", lifespan=lifespan)

    # ── 全局异常处理：将 ValueError 映射为 HTTP 400 ──
    @app.exception_handler(ValueError)
    async def value_error_handler(_request: Request, exc: ValueError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
        ],
        allow_origin_regex=r"http://(localhost|127\.0\.0\.1|\d+\.\d+\.\d+\.\d+)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def room_context_middleware(request: Request, call_next):
        global _last_room_activate_at

        if request.method == "OPTIONS":
            return await call_next(request)

        room_id = request.headers.get("X-Room-Id", "default")
        if not room_id.strip() or request.url.path.startswith("/api/global/") or request.url.path.startswith("/global/"):
            room_id = "default"

        # 确保 default 房间始终存活
        if room_id == "default":
            if not room_manager.is_room_active("default"):
                await room_manager.start_room("default")
        elif not room_manager.is_room_active(room_id):
            # 非 default 房间：仅在磁盘上存在时才激活，且受数量上限和速率保护
            if room_exists(room_id):
                active_count = room_manager.active_room_count()
                now = time.monotonic()
                if active_count >= _MAX_ACTIVE_ROOMS:
                    return JSONResponse(
                        status_code=503,
                        content={"detail": f"Too many active rooms ({active_count}/{_MAX_ACTIVE_ROOMS}). Try again later."},
                    )
                if now - _last_room_activate_at < _ROOM_ACTIVATE_COOLDOWN_S:
                    return JSONResponse(
                        status_code=429,
                        content={"detail": "Room activation rate limited. Try again shortly."},
                    )
                _last_room_activate_at = now
                await room_manager.start_room(room_id)

        token = room_id_var.set(room_id)
        try:
            response = await call_next(request)
            return response
        finally:
            room_id_var.reset(token)

    app.include_router(api_router)
    app.include_router(ws_router)
    app.include_router(auth_router)
    app.include_router(clock_router)
    app.include_router(bluegold_router)
    app.include_router(information_router)
    app.include_router(information_materials_router)
    app.include_router(world_studio_router)
    app.include_router(world_delivery_router)
    app.include_router(news_mutation_router)
    app.include_router(market_inventory_router)
    app.include_router(market_reaction_router)
    app.include_router(news_economy_router)
    app.include_router(news_flow_router)
    app.include_router(history_router)
    app.add_middleware(AuthzMiddleware)
    return app


app = create_app()
