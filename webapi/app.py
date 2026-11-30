from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from videodub.config import (
    AUDIO_SR,
    DEFAULT_EDL,
    DEFAULT_GEMINI,
    DEFAULT_SEGMENT,
    DEFAULT_TTS,
    ROOT,
    load_gemini_settings,
)

from .routers import chat, edl, examples, media, pipeline, projects, script, segments

FRONTEND_DIST = ROOT / "frontend" / "dist"


def create_app() -> FastAPI:
    app = FastAPI(
        title="VideoDubbingTool Web API",
        version="0.1.0",
        description="VideoDubbingTool 独立薄 HTTP/SSE 适配层，零侵入 videodub/ 核心流水线。",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        # 严禁返回任何 .env 明文密钥，只返回模型与布尔就绪状态
        gem = load_gemini_settings()
        return {
            "status": "ok",
            "audio_sr": AUDIO_SR,
            "defaults": {
                "segment": DEFAULT_SEGMENT,
                "tts": DEFAULT_TTS,
                "edl": DEFAULT_EDL,
                "gemini_director_model": gem.get("model") or DEFAULT_GEMINI["model"],
                "gemini_editor_model": gem.get("editor_model") or DEFAULT_GEMINI["editor_model"],
            },
            "capabilities": {
                "gemini_configured": bool(gem.get("api_key")),
                "multi_turn_agent_chat": "enabled",
            },
        }

    app.include_router(projects.router)
    app.include_router(pipeline.router)
    app.include_router(segments.router)
    app.include_router(script.router)
    app.include_router(examples.router)
    app.include_router(edl.router)
    app.include_router(chat.router)
    app.include_router(media.router)

    if FRONTEND_DIST.is_dir():
        assets_dir = FRONTEND_DIST / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        def serve_spa(full_path: str):
            candidate = (FRONTEND_DIST / full_path).resolve()
            if (
                full_path
                and candidate.is_file()
                and FRONTEND_DIST.resolve() in candidate.parents
            ):
                return FileResponse(candidate)
            return FileResponse(FRONTEND_DIST / "index.html")

    return app


app = create_app()
