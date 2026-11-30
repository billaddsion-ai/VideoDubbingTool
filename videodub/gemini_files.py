from __future__ import annotations

import dataclasses
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx
from google import genai
from pydantic_ai import UploadedFile

from .media import format_size
from .project import atomic_write_json, load_json, now_iso, sha256_file

# Gemini Files API 默认保留 48 小时；留出 45 分钟安全余量避免审片中途过期
_DEFAULT_TTL_SEC = 48 * 3600
_EXPIRY_SAFETY_MARGIN_SEC = 45 * 60
_POLL_INTERVAL_SEC = 1.0
_MAX_POLL_SEC = 180.0

_TRANSIENT_ERR_NAMES = {
    "ReadError",
    "WriteError",
    "ConnectError",
    "RemoteProtocolError",
    "ReadTimeout",
    "ConnectTimeout",
    "PoolTimeout",
    "RunTimedOut",
    "ServerDisconnectedError",
}


def apply_https_proxy(https_proxy: str | None) -> None:
    """统一设置 Gemini 请求所需的 HTTPS 代理环境变量。"""
    if https_proxy:
        os.environ.setdefault("HTTPS_PROXY", str(https_proxy))
        os.environ.setdefault("https_proxy", str(https_proxy))


def is_transient_network_error(exc: BaseException) -> bool:
    """判断异常是否属于可重试的瞬时网络/连接波动。"""
    return (
        isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError, OSError))
        or type(exc).__name__ in _TRANSIENT_ERR_NAMES
    )


def usage_to_dict(usage_or_result: Any) -> dict[str, Any]:
    """将 pydantic-ai RunUsage 或 AgentRunResult 统一转为可序列化字典。"""
    usage = getattr(usage_or_result, "usage", usage_or_result)
    if usage is None:
        return {}
    if not dataclasses.is_dataclass(usage) and callable(usage):
        usage = usage()
    if not dataclasses.is_dataclass(usage):
        return {}
    return json.loads(json.dumps(dataclasses.asdict(usage), default=str))


class GeminiFilesError(RuntimeError):
    pass


def make_uploaded_part(
    file_uri: str,
    *,
    media_type: str,
    vendor_metadata: dict[str, Any] | None = None,
) -> UploadedFile:
    """构造传给 pydantic-ai GoogleModel 的 Files API URI 引用（零内联 Base64 重传）。"""
    return UploadedFile(
        file_id=file_uri,
        provider_name="google-gla",
        media_type=media_type,
        vendor_metadata=vendor_metadata,
    )


def _masked_file_uri(uri: str) -> str:
    tail = uri.rsplit("/", 1)[-1] if "/" in uri else uri
    if len(tail) > 6:
        return f"files/***{tail[-4:]}"
    return "files/***"


def upload_or_reuse_gemini_file(
    file_path: Path,
    *,
    api_key: str,
    mime_type: str,
    cache_path: Path | None = None,
    https_proxy: str | None = None,
    verbose: bool = True,
) -> str:
    """上传本地音视频至 Gemini Files API 并等待 ACTIVE；若本地 SHA256 命中且远端仍有效则秒级复用 URI。"""
    file_path = file_path.resolve()
    if not file_path.is_file():
        raise GeminiFilesError(f"待上传媒体文件不存在: {file_path}")
    apply_https_proxy(https_proxy)

    digest = sha256_file(file_path)
    cache_doc: dict[str, Any] = {"files": {}}
    if cache_path is not None and cache_path.is_file():
        try:
            loaded = load_json(cache_path)
            if isinstance(loaded, dict) and isinstance(loaded.get("files"), dict):
                cache_doc = loaded
        except Exception:
            cache_doc = {"files": {}}

    client = genai.Client(api_key=api_key)
    now_ts = time.time()
    cached = cache_doc["files"].get(digest)
    if isinstance(cached, dict):
        remote_name = str(cached.get("name") or "")
        remote_uri = str(cached.get("uri") or "")
        expires_at = float(cached.get("expires_at_epoch") or 0.0)
        if remote_name and remote_uri and (expires_at - now_ts) > _EXPIRY_SAFETY_MARGIN_SEC:
            try:
                info = client.files.get(name=remote_name)
                state_name = _state_str(getattr(info, "state", None))
                if state_name == "ACTIVE" and getattr(info, "uri", None):
                    if verbose:
                        print(
                            f"[files-api] 复用已上传缓存: {file_path.name} -> {_masked_file_uri(str(info.uri))}",
                            flush=True,
                        )
                    return str(info.uri)
            except Exception:
                pass

    if verbose:
        print(
            f"[files-api] 正在上传 {file_path.name} ({format_size(file_path.stat().st_size)}, {mime_type})...",
            flush=True,
        )
    uploaded = client.files.upload(
        file=str(file_path),
        config={
            "mime_type": mime_type,
            "display_name": file_path.name,
        },
    )
    remote_name = str(getattr(uploaded, "name", "") or "")
    if not remote_name:
        raise GeminiFilesError(f"Files API 上传未返回文件 name: {uploaded}")

    deadline = time.time() + _MAX_POLL_SEC
    current = uploaded
    while True:
        state_name = _state_str(getattr(current, "state", None))
        if state_name == "ACTIVE":
            break
        if state_name in {"FAILED", "ERROR"}:
            err_detail = getattr(current, "error", None)
            raise GeminiFilesError(
                f"Files API 处理媒体失败 ({file_path.name}): state={state_name}, error={err_detail}"
            )
        if time.time() >= deadline:
            raise GeminiFilesError(
                f"等待 Files API 处理超时 ({_MAX_POLL_SEC:.0f}s): {file_path.name} (state={state_name})"
            )
        time.sleep(_POLL_INTERVAL_SEC)
        current = client.files.get(name=remote_name)

    uri = str(getattr(current, "uri", "") or "")
    if not uri:
        raise GeminiFilesError(f"Files API ACTIVE 状态缺少 uri: {current}")

    # 自动清理已过期的远端文件 URI 缓存条目，防止 .gemini_files_cache.json 无限增长
    now_save = time.time()
    cache_doc["files"] = {
        k: v
        for k, v in (cache_doc.get("files") or {}).items()
        if isinstance(v, dict) and float(v.get("expires_at_epoch") or 0.0) > now_save
    }
    cache_doc["files"][digest] = {
        "file_name": file_path.name,
        "name": remote_name,
        "uri": uri,
        "mime_type": mime_type,
        "sha256": digest,
        "uploaded_at": now_iso(),
        "expires_at_epoch": round(now_save + _DEFAULT_TTL_SEC, 1),
    }
    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(cache_path, cache_doc)

    if verbose:
        print(f"[files-api] 就绪: {file_path.name} -> {_masked_file_uri(uri)}", flush=True)
    return uri


def _state_str(state_obj: Any) -> str:
    if state_obj is None:
        return "ACTIVE"
    name = getattr(state_obj, "name", None)
    if isinstance(name, str) and name:
        return name.upper()
    text = str(state_obj).upper()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    return text
