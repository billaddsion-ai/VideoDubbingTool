from __future__ import annotations

import asyncio
import contextlib
import io
import sys
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from videodub.config import redact_secrets
from videodub.project import now_iso


class _LineStreamWriter(io.TextIOBase):
    """捕获后台线程内同步函数的 stdout/stderr 输出并实时推入任务日志缓冲。"""

    def __init__(self, emit: Callable[[str], None]) -> None:
        self._emit = emit
        self._buf = ""

    def write(self, s: str) -> int:
        if not s:
            return 0
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            cleaned = line.rstrip("\r")
            if cleaned:
                self._emit(cleaned)
        return len(s)

    def flush(self) -> None:
        if self._buf.strip():
            self._emit(self._buf.strip())
            self._buf = ""


class _ThreadLocalStreamProxy(io.TextIOBase):
    """基于 threading.local 的流代理：仅拦截当前任务线程的输出，绝不串扰其他线程或全局请求日志。"""

    def __init__(self, fallback_getter: Callable[[], Any]) -> None:
        self._tls = threading.local()
        self._fallback_getter = fallback_getter

    def set_writer(self, writer: _LineStreamWriter | None) -> None:
        self._tls.writer = writer

    def _target(self) -> Any:
        writer = getattr(self._tls, "writer", None)
        if writer is not None:
            return writer
        return self._fallback_getter()

    @property
    def encoding(self) -> str:  # type: ignore[override]
        fb = self._fallback_getter()
        return getattr(fb, "encoding", None) or "utf-8"

    def isatty(self) -> bool:
        if getattr(self._tls, "writer", None) is not None:
            return False
        fb = self._fallback_getter()
        return bool(getattr(fb, "isatty", lambda: False)())

    def write(self, s: str) -> int:
        target = self._target()
        if target is None:
            return len(s or "")
        return target.write(s)

    def flush(self) -> None:
        target = self._target()
        if target is not None and hasattr(target, "flush"):
            target.flush()


_STREAM_LOCK = threading.Lock()
_ACTIVE_STREAM_WORKERS = 0
_ORIG_STDOUT: Any = None
_ORIG_STDERR: Any = None
_STDOUT_PROXY = _ThreadLocalStreamProxy(lambda: _ORIG_STDOUT)
_STDERR_PROXY = _ThreadLocalStreamProxy(lambda: _ORIG_STDERR)


@contextlib.contextmanager
def _capture_thread_streams(writer: _LineStreamWriter) -> Iterator[None]:
    global _ACTIVE_STREAM_WORKERS, _ORIG_STDOUT, _ORIG_STDERR
    with _STREAM_LOCK:
        if _ACTIVE_STREAM_WORKERS == 0:
            _ORIG_STDOUT = sys.stdout
            _ORIG_STDERR = sys.stderr
            sys.stdout = _STDOUT_PROXY  # type: ignore[assignment]
            sys.stderr = _STDERR_PROXY  # type: ignore[assignment]
        _ACTIVE_STREAM_WORKERS += 1
    _STDOUT_PROXY.set_writer(writer)
    _STDERR_PROXY.set_writer(writer)
    try:
        yield
    finally:
        _STDOUT_PROXY.set_writer(None)
        _STDERR_PROXY.set_writer(None)
        with _STREAM_LOCK:
            _ACTIVE_STREAM_WORKERS = max(0, _ACTIVE_STREAM_WORKERS - 1)
            if _ACTIVE_STREAM_WORKERS == 0:
                if sys.stdout is _STDOUT_PROXY and _ORIG_STDOUT is not None:
                    sys.stdout = _ORIG_STDOUT
                if sys.stderr is _STDERR_PROXY and _ORIG_STDERR is not None:
                    sys.stderr = _ORIG_STDERR


@dataclass
class JobRecord:
    job_id: str
    kind: str
    project_id: str
    label: str
    status: str = "queued"  # queued | running | succeeded | failed
    created_at: str = field(default_factory=now_iso)
    started_at: str | None = None
    finished_at: str | None = None
    progress: float = 0.0
    stage: str = ""
    logs: list[str] = field(default_factory=list)
    result: Any = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "project_id": self.project_id,
            "label": self.label,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "progress": round(self.progress, 3),
            "stage": self.stage,
            "log_count": len(self.logs),
            "logs": self.logs[-120:],
            "result": self.result,
            "error": self.error,
        }


class JobManager:
    """轻量单机后台任务调度器，支持 SSE 实时流式推送日志与阶段进度，并自动淘汰过期任务防止内存累积。"""

    MAX_RETAINED_JOBS = 60
    COMPLETED_LOG_TAIL = 300

    def __init__(self, max_workers: int = 2) -> None:
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="videodub-job")
        self._lock = threading.Lock()
        self._jobs: dict[str, JobRecord] = {}
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]]] = {}

    def _prune_old_jobs_locked(self) -> None:
        """在持锁状态下裁剪已完成旧任务的日志并淘汰超出上限的最早已完成任务。"""
        finished = [
            rec
            for rec in self._jobs.values()
            if rec.status in {"succeeded", "failed"}
        ]
        for rec in finished:
            if len(rec.logs) > self.COMPLETED_LOG_TAIL:
                rec.logs = rec.logs[-self.COMPLETED_LOG_TAIL :]
        if len(self._jobs) <= self.MAX_RETAINED_JOBS:
            return
        finished.sort(key=lambda r: r.finished_at or r.created_at)
        excess = len(self._jobs) - self.MAX_RETAINED_JOBS
        for rec in finished[:excess]:
            self._jobs.pop(rec.job_id, None)
            self._subscribers.pop(rec.job_id, None)

    def list_jobs(self, project_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._jobs.values())
        if project_id:
            items = [item for item in items if item.project_id == project_id]
        items.sort(key=lambda item: item.created_at, reverse=True)
        return [item.to_dict() for item in items[:limit]]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.to_dict() if job else None

    def submit(
        self,
        *,
        kind: str,
        project_id: str,
        label: str,
        fn: Callable[[Callable[[str, float], None], Callable[[str], None]], Any],
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        record = JobRecord(
            job_id=job_id,
            kind=kind,
            project_id=project_id,
            label=label,
        )
        with self._lock:
            self._jobs[job_id] = record
            self._prune_old_jobs_locked()
        self._executor.submit(self._run_worker, record, fn)
        return record.to_dict()

    def subscribe(self, job_id: str) -> tuple[asyncio.Queue[dict[str, Any]], dict[str, Any] | None]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return queue, None
            snapshot = job.to_dict()
            if job.status in {"queued", "running"}:
                self._subscribers.setdefault(job_id, []).append((loop, queue))
        return queue, snapshot

    def unsubscribe(self, job_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            subs = self._subscribers.get(job_id)
            if not subs:
                return
            self._subscribers[job_id] = [(lp, q) for lp, q in subs if q is not queue]
            if not self._subscribers[job_id]:
                self._subscribers.pop(job_id, None)

    def _notify(self, job_id: str, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers.get(job_id) or [])
        for loop, queue in subs:
            if not loop.is_closed():
                loop.call_soon_threadsafe(queue.put_nowait, event)

    def _run_worker(
        self,
        record: JobRecord,
        fn: Callable[[Callable[[str, float], None], Callable[[str], None]], Any],
    ) -> None:
        def append_log(line: str) -> None:
            safe_line = redact_secrets(line)
            with self._lock:
                record.logs.append(safe_line)
                if len(record.logs) > 2000:
                    record.logs = record.logs[-1500:]
            self._notify(record.job_id, {"type": "log", "line": safe_line})

        def set_stage(stage: str, progress: float) -> None:
            with self._lock:
                record.stage = stage
                record.progress = max(0.0, min(1.0, float(progress)))
            self._notify(
                record.job_id,
                {"type": "progress", "stage": record.stage, "progress": record.progress},
            )

        with self._lock:
            record.status = "running"
            record.started_at = now_iso()
        self._notify(record.job_id, {"type": "status", "status": "running"})

        writer = _LineStreamWriter(append_log)
        try:
            with _capture_thread_streams(writer):
                result = fn(set_stage, append_log)
            writer.flush()
            with self._lock:
                record.status = "succeeded"
                record.progress = 1.0
                record.result = result
                record.finished_at = now_iso()
                self._prune_old_jobs_locked()
            self._notify(
                record.job_id,
                {"type": "done", "status": "succeeded", "result": result},
            )
        except Exception as exc:
            writer.flush()
            err_msg = redact_secrets(f"{type(exc).__name__}: {exc}")
            tb_tail = [redact_secrets(x) for x in traceback.format_exc().splitlines()[-6:]]
            append_log(f"[error] {err_msg}")
            for tb_line in tb_tail:
                append_log(tb_line)
            with self._lock:
                record.status = "failed"
                record.error = err_msg
                record.finished_at = now_iso()
                self._prune_old_jobs_locked()
            self._notify(
                record.job_id,
                {"type": "done", "status": "failed", "error": err_msg},
            )


job_manager = JobManager()
