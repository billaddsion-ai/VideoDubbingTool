from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from videodub.config import redact_secrets

from ..schemas.api import DirectorChatRequest, EditorChatRequest
from ..services.agent_chat import (
    AgentChatError,
    load_director_chat_session,
    load_editor_chat_session,
    reset_director_chat_session,
    reset_editor_chat_session,
    run_director_chat_turn,
    run_editor_chat_turn,
)
from ..services.protection import (
    PathValidationError,
    ProtectionError,
    ensure_writable_project,
    project_write_lock,
    resolve_project_dir,
    validate_identifier,
)
from .edl import _enrich_edl, _resolve_edl_path

router = APIRouter(prefix="/api/projects/{project_id}", tags=["agent-chat"])


@router.get("/chat/director")
def get_director_chat(project_id: str) -> dict[str, Any]:
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return load_director_chat_session(project_dir)


@router.post("/chat/director")
def post_director_chat(project_id: str, req: DirectorChatRequest) -> dict[str, Any]:
    try:
        project_dir = ensure_writable_project(project_id)
        if not project_dir.is_dir():
            raise FileNotFoundError(f"工程不存在: {project_id}")
        with project_write_lock(project_id):
            return run_director_chat_turn(
                project_dir,
                user_message=req.message,
                active_line_id=req.active_line_id,
                apply_changes=req.apply_changes,
            )
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PathValidationError, AgentChatError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"文案 Agent 调用失败: {redact_secrets(str(exc))}"
        ) from exc


@router.post("/chat/director/reset")
def reset_director_chat(project_id: str) -> dict[str, Any]:
    try:
        project_dir = ensure_writable_project(project_id)
        if not project_dir.is_dir():
            raise FileNotFoundError(f"工程不存在: {project_id}")
        with project_write_lock(project_id):
            return reset_director_chat_session(project_dir)
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/builds/{build_name}/chat/editor")
def get_editor_chat(project_id: str, build_name: str) -> dict[str, Any]:
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
        safe_build = validate_identifier(build_name, "build_name")
        build_dir = project_dir / "output" / safe_build
        if not build_dir.is_dir():
            raise FileNotFoundError(f"找不到 build: {safe_build}")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return load_editor_chat_session(build_dir)


@router.post("/builds/{build_name}/chat/editor")
def post_editor_chat(
    project_id: str, build_name: str, req: EditorChatRequest
) -> dict[str, Any]:
    try:
        project_dir = ensure_writable_project(project_id)
        safe_build = validate_identifier(build_name, "build_name")
        build_dir = project_dir / "output" / safe_build
        if not build_dir.is_dir():
            raise FileNotFoundError(f"找不到 build: {safe_build}")
        with project_write_lock(project_id):
            _actual, edl_path = _resolve_edl_path(build_dir, req.source_variant)
            res = run_editor_chat_turn(
                project_dir,
                build_name=safe_build,
                user_message=req.message,
                base_edl_path=edl_path,
                active_clip_id=req.active_clip_id,
                playhead_sec=req.playhead_sec,
            )
            return {
                "message": res["message"],
                "messages": res["messages"],
                "edit_count": res["edit_count"],
                "saved_manual": res["saved_manual"],
                "edl": _enrich_edl(res["edl"], project_dir=project_dir, build_dir=build_dir),
            }
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PathValidationError, AgentChatError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"剪辑 Agent 调用失败: {redact_secrets(str(exc))}"
        ) from exc


@router.post("/builds/{build_name}/chat/editor/reset")
def reset_editor_chat(project_id: str, build_name: str) -> dict[str, Any]:
    try:
        project_dir = ensure_writable_project(project_id)
        safe_build = validate_identifier(build_name, "build_name")
        build_dir = project_dir / "output" / safe_build
        if not build_dir.is_dir():
            raise FileNotFoundError(f"找不到 build: {safe_build}")
        with project_write_lock(project_id):
            return reset_editor_chat_session(build_dir)
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
