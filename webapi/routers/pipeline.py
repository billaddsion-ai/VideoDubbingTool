from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from videodub.audit import report_project
from videodub.config import redact_secrets
from videodub.director import prep_project
from videodub.director_api import run_direct_api
from videodub.editor_agent import run_editor_agent
from videodub.extract import extract_project
from videodub.segment import segment_project
from videodub.stt import run_stt
from videodub.tts import list_english_young_male_voices, run_tts_pipeline

from ..schemas.api import (
    AutoIngestRequest,
    DirectApiRequest,
    EditorReviewRequest,
    ImportAudioIngestRequest,
    ImportDubAudioRequest,
    SegmentConfigRequest,
    TtsRunRequest,
)
from ..services.audio_import import import_dub_audio_build, import_source_audio_media
from ..services.jobs import job_manager
from ..services.protection import (
    PathValidationError,
    ProtectionError,
    ensure_writable_project,
    project_write_lock,
    validate_external_media_path,
    validate_identifier,
)

router = APIRouter(prefix="/api", tags=["pipeline"])


def _guard_writable(project_id: str) -> Path:
    try:
        return ensure_writable_project(project_id)
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _resolve_ext_path(raw: str | None, label: str) -> Path | None:
    if not raw or not raw.strip():
        return None
    try:
        return validate_external_media_path(raw, label)
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/jobs")
def list_jobs(project_id: str | None = None) -> dict[str, Any]:
    return {"jobs": job_manager.list_jobs(project_id=project_id)}


@router.get("/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    job = job_manager.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"找不到任务: {job_id}")
    return job


@router.get("/jobs/{job_id}/stream")
async def stream_job(job_id: str) -> StreamingResponse:
    queue, snapshot = job_manager.subscribe(job_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"找不到任务: {job_id}")

    async def event_gen():
        try:
            yield f"data: {json.dumps({'type': 'snapshot', 'job': snapshot}, ensure_ascii=False)}\n\n"
            if snapshot["status"] not in {"queued", "running"}:
                return
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    if event.get("type") == "done":
                        break
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            job_manager.unsubscribe(job_id, queue)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/voices")
def get_voices(all_male: bool = False) -> dict[str, Any]:
    try:
        voices = list_english_young_male_voices(include_all_male=all_male)
        return {"voices": voices}
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"获取 ElevenLabs 音色列表失败: {redact_secrets(str(exc))}",
        ) from exc


@router.post("/projects/{project_id}/pipeline/auto-ingest")
def run_auto_ingest(project_id: str, req: AutoIngestRequest) -> dict[str, Any]:
    project_dir = _guard_writable(project_id)
    src = _resolve_ext_path(req.source_mkv, "source_mkv")
    stt_json = _resolve_ext_path(req.from_stt_json, "from_stt_json")

    def _task(set_stage, _log):
        with project_write_lock(project_id):
            set_stage("1/4 无损拆轨 (extract)", 0.1)
            extract_project(project_dir, source=src, force=req.force)

            set_stage("2/4 语音转写与清洗 (stt)", 0.35)
            run_stt(
                project_dir,
                from_json=stt_json,
                force=req.force,
                keyterms=req.keyterms or None,
            )

            set_stage("3/4 自然呼吸分句与声学测算 (segment)", 0.65)
            segment_project(project_dir)
            _rep, ok = report_project(project_dir)

            set_stage("4/4 打包导演参考素材 (prep)", 0.85)
            prep_project(project_dir, with_video=req.with_video)
            return {"audit_ok": ok, "project_id": project_id}

    return job_manager.submit(
        kind="auto_ingest",
        project_id=project_id,
        label="一键导入与预处理 (extract → stt → segment → prep)",
        fn=_task,
    )


@router.post("/projects/{project_id}/pipeline/import-audio")
def run_import_audio(project_id: str, req: ImportAudioIngestRequest) -> dict[str, Any]:
    """直接导入音频文件，跳过前面几步（支持跳过拆轨进入 STT，或直接导入成品配音跳到 EDL/导出）。"""
    project_dir = _guard_writable(project_id)
    audio_path = _resolve_ext_path(req.audio_path, "audio_path")
    if audio_path is None or not audio_path.is_file():
        raise HTTPException(status_code=404, detail=f"音频文件不存在: {req.audio_path}")
    sfx_path = _resolve_ext_path(req.sfx_path, "sfx_path")
    video_path = _resolve_ext_path(req.video_path, "video_path")
    align_path = _resolve_ext_path(req.alignment_json, "alignment_json")
    stt_json = _resolve_ext_path(req.from_stt_json, "from_stt_json")

    if req.mode == "final_dub":
        try:
            safe_build = validate_identifier(req.build_name, "build_name")
        except PathValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        def _direct_dub_task(set_stage, _log):
            with project_write_lock(project_id):
                set_stage("直接导入配音音频并构建 EDL 成品", 0.25)
                manifest = import_dub_audio_build(
                    project_dir,
                    audio_path=audio_path,
                    build_name=safe_build,
                    alignment_json=align_path,
                    sfx_path=sfx_path,
                    video_path=video_path,
                    export_mp4=bool(video_path is not None or (project_dir / "media" / "video_only.mp4").is_file()),
                )
                return {"build": manifest["build"], "mode": manifest["mode"]}

        return job_manager.submit(
            kind="import_dub_audio",
            project_id=project_id,
            label=f"直接导入配音音频 ({audio_path.name}) → Build {safe_build}",
            fn=_direct_dub_task,
        )

    def _source_audio_task(set_stage, _log):
        with project_write_lock(project_id):
            set_stage("1/4 导入音频轨（跳过 MKV 拆轨）", 0.15)
            import_source_audio_media(
                project_dir,
                audio_path=audio_path,
                sfx_path=sfx_path,
                video_path=video_path,
            )
            if not req.run_stt_pipeline:
                return {"project_id": project_id, "skipped_stt": True}

            set_stage("2/4 语音转写与清洗 (stt)", 0.40)
            run_stt(
                project_dir,
                from_json=stt_json,
                keyterms=req.keyterms or None,
            )

            set_stage("3/4 自然呼吸分句与声学测算 (segment)", 0.70)
            segment_project(project_dir)
            _rep, ok = report_project(project_dir)

            set_stage("4/4 打包导演参考素材 (prep)", 0.88)
            has_video = (project_dir / "media" / "video_only.mp4").is_file()
            prep_project(project_dir, with_video=bool(req.with_video and has_video))
            return {"audit_ok": ok, "project_id": project_id}

    return job_manager.submit(
        kind="import_source_audio",
        project_id=project_id,
        label=f"导入音频跳过拆轨 ({audio_path.name})",
        fn=_source_audio_task,
    )


@router.post("/projects/{project_id}/pipeline/segment")
def run_resegment(project_id: str, req: SegmentConfigRequest) -> dict[str, Any]:
    project_dir = _guard_writable(project_id)

    def _task(set_stage, _log):
        with project_write_lock(project_id):
            set_stage("重新执行呼吸分句与声学测算", 0.3)
            segment_project(
                project_dir,
                overrides={
                    "silence": req.silence,
                    "soft_silence": req.soft_silence,
                    "min_duration": req.min_duration,
                    "max_duration": req.max_duration,
                    "target_duration": req.target_duration,
                },
            )
            _rep, ok = report_project(project_dir)
            if req.refresh_prep:
                set_stage("刷新导演层参考包 (prep)", 0.75)
                has_video = (project_dir / "media" / "video_only.mp4").is_file()
                prep_project(project_dir, with_video=bool(req.with_video and has_video))
            return {"audit_ok": ok}

    return job_manager.submit(
        kind="segment",
        project_id=project_id,
        label="调整参数重新分句",
        fn=_task,
    )


@router.post("/projects/{project_id}/pipeline/direct-api")
def trigger_direct_api(project_id: str, req: DirectApiRequest) -> dict[str, Any]:
    project_dir = _guard_writable(project_id)
    try:
        safe_run = validate_identifier(req.run_name, "run_name")
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _task(set_stage, _log):
        with project_write_lock(project_id):
            set_stage(f"调用 AI 导演生成英文初稿 ({safe_run})", 0.2)
            has_video = (project_dir / "director" / "input_video.mp4").is_file()
            meta = run_direct_api(
                project_dir,
                run_name=safe_run,
                with_video=bool(req.with_video and has_video),
                force=req.force,
            )
            script_md = project_dir / "director" / "script.md"
            report_md = project_dir / "director" / "runs" / safe_run / "report.md"
            if report_md.is_file() and (req.adopt_to_script or not script_md.is_file()):
                shutil.copyfile(report_md, script_md)
            return meta

    return job_manager.submit(
        kind="direct_api",
        project_id=project_id,
        label=f"AI 导演生成英文台本 ({safe_run})",
        fn=_task,
    )


@router.post("/projects/{project_id}/pipeline/tts")
def trigger_tts(project_id: str, req: TtsRunRequest) -> dict[str, Any]:
    project_dir = _guard_writable(project_id)
    if req.build_name:
        try:
            validate_identifier(req.build_name, "build_name")
        except PathValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _task(set_stage, _log):
        with project_write_lock(project_id):
            set_stage("执行 TTS 合成、无损切片与初剪混音", 0.2)
            manifest = run_tts_pipeline(
                project_dir,
                run_name=req.run_name,
                voice_id=req.voice_id,
                model_id_override=req.model_id,
                build_name=req.build_name,
                seed=req.seed,
                stability_override=req.stability,
                tts_speed=req.tts_speed,
                base_tempo=req.base_tempo,
                export_mp4=req.export_mp4,
                force=req.force,
                agent_edit=req.agent_edit,
            )
            return manifest

    return job_manager.submit(
        kind="tts",
        project_id=project_id,
        label=f"TTS 配音合成 ({req.build_name or 'auto'})",
        fn=_task,
    )


@router.post("/projects/{project_id}/pipeline/import-dub-audio")
def trigger_import_dub_audio(
    project_id: str, req: ImportDubAudioRequest
) -> dict[str, Any]:
    """在配音阶段直接导入外部配音音频，跳过 ElevenLabs TTS API 合成。"""
    project_dir = _guard_writable(project_id)
    audio_path = _resolve_ext_path(req.audio_path, "audio_path")
    if audio_path is None or not audio_path.is_file():
        raise HTTPException(status_code=404, detail=f"配音音频文件不存在: {req.audio_path}")
    align_path = _resolve_ext_path(req.alignment_json, "alignment_json")
    try:
        safe_build = validate_identifier(req.build_name, "build_name")
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _task(set_stage, _log):
        with project_write_lock(project_id):
            set_stage(f"导入外部配音音频并构建 Build ({safe_build})", 0.3)
            return import_dub_audio_build(
                project_dir,
                audio_path=audio_path,
                build_name=safe_build,
                alignment_json=align_path,
                export_mp4=req.export_mp4,
            )

    return job_manager.submit(
        kind="import_dub_audio",
        project_id=project_id,
        label=f"导入外部配音跳过 TTS ({audio_path.name})",
        fn=_task,
    )


@router.post("/projects/{project_id}/pipeline/edit-review")
def trigger_edit_review(
    project_id: str, req: EditorReviewRequest
) -> dict[str, Any]:
    project_dir = _guard_writable(project_id)
    try:
        safe_build = validate_identifier(req.build_name, "build_name")
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _task(set_stage, _log):
        with project_write_lock(project_id):
            set_stage(f"启动两阶段 AI 剪辑 Agent ({safe_build})", 0.15)
            return run_editor_agent(
                project_dir,
                build_name=safe_build,
                dry_run=req.dry_run,
                force=req.force,
            )

    return job_manager.submit(
        kind="edit_review",
        project_id=project_id,
        label=f"AI 两阶段精剪 ({safe_build}, {'dry-run' if req.dry_run else 'live'})",
        fn=_task,
    )
