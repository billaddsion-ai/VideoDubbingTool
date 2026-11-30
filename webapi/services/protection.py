from __future__ import annotations

import re
import shutil
import threading
import weakref
from pathlib import Path
from typing import Any

from videodub.config import ENV_PATH, ROOT
from videodub.project import atomic_write_json, load_json, now_iso

PROJECTS_ROOT = ROOT / "projects"

# 严格遵守 AGENTS.md 只读保护红线：既有历史工程仅允许浏览、播放与克隆，禁止任何写入或删除。
PROTECTED_PROJECTS: frozenset[str] = frozenset(
    {
        "20261124_gem_exp01",
        "20261126_dialogue_v1",
        "20261126_full_v2",
        "20261127_perturb_eval",
    }
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,79}$")


class _ProjectLock:
    __slots__ = ("_lock", "__weakref__")

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def __enter__(self) -> _ProjectLock:
        self._lock.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lock.release()


_PROJECT_LOCKS_GUARD = threading.Lock()
_PROJECT_LOCKS: weakref.WeakValueDictionary[str, _ProjectLock] = weakref.WeakValueDictionary()


def project_write_lock(project_id: str) -> _ProjectLock:
    """按 project_id 获取可重入工程级写锁，串行化同一工程的并发写盘请求并在空闲后自动回收。"""
    key = (project_id or "").strip()
    with _PROJECT_LOCKS_GUARD:
        lock = _PROJECT_LOCKS.get(key)
        if lock is None:
            lock = _ProjectLock()
            _PROJECT_LOCKS[key] = lock
        return lock


class ProtectionError(PermissionError):
    pass


class PathValidationError(ValueError):
    pass


def validate_identifier(value: str, label: str = "名称") -> str:
    cleaned = (value or "").strip()
    if not _SAFE_ID_RE.fullmatch(cleaned) or ".." in cleaned:
        raise PathValidationError(
            f"{label} 只能包含字母、数字、点、下划线和短横线，且以字母或数字开头: {value!r}"
        )
    return cleaned


def is_protected_project(project_id: str) -> bool:
    return project_id in PROTECTED_PROJECTS


def resolve_project_dir(project_id: str, *, must_exist: bool = True) -> Path:
    pid = validate_identifier(project_id, "project_id")
    target = (PROJECTS_ROOT / pid).resolve()
    if target.parent != PROJECTS_ROOT.resolve():
        raise PathValidationError("非法的项目路径")
    if must_exist and not target.is_dir():
        raise FileNotFoundError(f"工程不存在: {pid}")
    return target


def ensure_writable_project(project_id: str) -> Path:
    pid = validate_identifier(project_id, "project_id")
    if is_protected_project(pid):
        raise ProtectionError(
            f"工程 '{pid}' 属于受保护的历史基准资产（只读），禁止修改。"
            "请先点击「克隆为新工程」生成独立副本后再编辑。"
        )
    return resolve_project_dir(pid, must_exist=False)


def safe_resolve_under(base_dir: Path, rel_path_str: str) -> Path:
    """安全解析子路径，彻底防止目录穿越与越权访问 .env / misc。"""
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / rel_path_str).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError as exc:
        raise PathValidationError(f"拒绝访问项目目录外路径: {rel_path_str}") from exc
    lower_name = candidate.name.lower()
    if (
        lower_name == ".env"
        or lower_name.startswith(".env.")
        or lower_name == ".gemini_files_cache.json"
        or lower_name.endswith(".bytes.json")
    ):
        raise PathValidationError("禁止访问敏感配置或内部会话缓存文件")
    return candidate


def validate_external_media_path(raw_path: str, label: str = "文件路径") -> Path:
    """校验用户提交的本地媒体/JSON路径，阻断 .env 等敏感配置文件访问。"""
    cleaned = (raw_path or "").strip()
    if not cleaned:
        raise PathValidationError(f"{label}不能为空")
    target = Path(cleaned).expanduser().resolve()
    lower_name = target.name.lower()
    if (
        lower_name == ".env"
        or lower_name.startswith(".env.")
        or target == ENV_PATH.resolve()
    ):
        raise ProtectionError("禁止访问敏感配置文件")
    return target


def clone_project_workspace(source_id: str, new_id: str) -> dict[str, Any]:
    """将已有工程（含只读历史工程）安全克隆为独立可写新工程。"""
    src_dir = resolve_project_dir(source_id, must_exist=True)
    dst_dir = ensure_writable_project(new_id)
    if dst_dir.exists():
        raise FileExistsError(f"目标工程已存在: {new_id}")

    PROJECTS_ROOT.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        src_dir,
        dst_dir,
        ignore=shutil.ignore_patterns("*.tmp", "__pycache__", ".gemini_files_cache.json"),
    )

    project_json = dst_dir / "project.json"
    if project_json.is_file():
        doc = load_json(project_json)
        doc["project_id"] = new_id
        doc["cloned_from"] = source_id
        doc["updated_at"] = now_iso()
        atomic_write_json(project_json, doc)
    cue_json = dst_dir / "director" / "cue_sheet.json"
    if cue_json.is_file():
        cue = load_json(cue_json)
        cue["project_id"] = new_id
        atomic_write_json(cue_json, cue)

    return {
        "project_id": new_id,
        "cloned_from": source_id,
        "path": str(dst_dir),
    }
