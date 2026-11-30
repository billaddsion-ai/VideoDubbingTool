from __future__ import annotations

import re
import shutil
import time
from pathlib import Path
from typing import Any

import httpx

from .config import DEFAULT_STT, load_api_key, masked_key
from .media import probe, probe_duration
from .project import (
    abs_path,
    atomic_write_bytes,
    atomic_write_json,
    ensure_project,
    load_json,
    now_iso,
    rel_path,
    save_project,
    sha256_file,
)
from .text import (
    LEAD_GLUE_PUNCT,
    is_event_text,
    is_punct_only,
    normalize_for_compare,
    strip_event,
)

STT_URL = "https://api.elevenlabs.io/v1/speech-to-text"
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_DELAYS = (2, 8, 20)

_CJK_DIGIT_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff0-9０-９]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z]+")
_LEAD_PUNCT_CHARS = "".join(LEAD_GLUE_PUNCT)
_PUNCT_TAIL_SEC = 0.04
_MIN_GLUED_GAP_SEC = 0.45


class SttError(RuntimeError):
    pass


def run_stt(
    project_dir: Path,
    *,
    from_json: Path | None = None,
    force: bool = False,
    keyterms: list[str] | None = None,
    model_id: str | None = None,
    language_code: str | None = None,
    tag_audio_events: bool | None = None,
    timestamps_granularity: str | None = None,
) -> dict[str, Any]:
    project_dir = project_dir.resolve()
    project = ensure_project(project_dir)
    stt_config = dict(DEFAULT_STT)
    stt_config.update(project.get("config", {}).get("stt", {}))
    if model_id:
        stt_config["model_id"] = model_id
    if language_code:
        stt_config["language_code"] = language_code
    if tag_audio_events is not None:
        stt_config["tag_audio_events"] = tag_audio_events
    if timestamps_granularity:
        stt_config["timestamps_granularity"] = timestamps_granularity

    if keyterms is None:
        keyterms = list(project.get("config", {}).get("keyterms", []))
    keyterms = [term.strip() for term in keyterms if term and term.strip()]
    validate_keyterms(keyterms)

    stt_dir = project_dir / "stt"
    stt_dir.mkdir(parents=True, exist_ok=True)
    raw_path = stt_dir / "stt_raw.json"
    tokens_path = stt_dir / "stt_tokens.json"

    audio_path: Path | None = None
    media = project.get("media", {}).get("track1_zh")
    if media:
        candidate = abs_path(project_dir, media["path"])
        if candidate.is_file():
            audio_path = candidate

    request_id: str | None = None
    if from_json is not None:
        source_json = from_json.resolve()
        lower_name = source_json.name.lower()
        if lower_name == ".env" or lower_name.startswith(".env."):
            raise SttError("禁止导入敏感配置文件")
        if not source_json.is_file():
            raise SttError(f"导入文件不存在: {source_json}")
        try:
            raw = load_json(source_json)
        except Exception as exc:
            raise SttError(f"导入文件不是合法 UTF-8 JSON: {exc}") from exc
        detect_schema(raw)
        if source_json != raw_path:
            shutil.copyfile(source_json, raw_path)
        print(f"[stt] 导入本地 JSON: {source_json}")
        source = "example"
    elif raw_path.is_file() and not force:
        print(f"[stt] 使用缓存: {rel_path(project_dir, raw_path)}")
        raw = load_json(raw_path)
        cached_config = project.get("config", {}).get("stt", {})
        cached_terms = project.get("config", {}).get("keyterms", [])
        if cached_config != stt_config or cached_terms != keyterms:
            print("[stt] 提醒: 当前参数与缓存不一致，仍复用缓存；如需重跑请加 --force")
        if cached_config:
            stt_config = cached_config
        keyterms = cached_terms
        source = project.get("stt", {}).get("source", "cache")
        request_id = project.get("stt", {}).get("request_id")
    else:
        if audio_path is None:
            raise SttError("找不到 media/track1_zh.wav，请先运行 extract")
        api_key = load_api_key()
        print(f"[stt] 调用 Scribe：{stt_config['model_id']} / {stt_config['language_code']}")
        print(f"[stt] API Key: {masked_key(api_key)}；keyterms={keyterms or '无'}")
        print(
            f"[stt] 音频: {audio_path.name} ({audio_path.stat().st_size / 1024 / 1024:.1f} MB)"
        )
        response = request_transcription(
            audio_path,
            api_key=api_key,
            keyterms=keyterms,
            config=stt_config,
        )
        atomic_write_bytes(raw_path, response.content)
        raw = response.json()
        source = "api"
        request_id = (
            response.headers.get("request-id")
            or response.headers.get("x-request-id")
        )

    schema = detect_schema(raw)
    tokens_doc = normalize_raw(raw, schema, project)
    overlap_fixes = tokens_doc.pop("overlap_fixes", [])
    glued_split_details = tokens_doc.pop("glued_split_details", [])
    clamped_punct_tails = tokens_doc.pop("clamped_punct_tails", [])
    tokens_doc["raw_sha256"] = sha256_file(raw_path)
    atomic_write_json(tokens_path, tokens_doc)
    ledger_path = stt_dir / "stt_ledger.json"
    atomic_write_json(
        ledger_path,
        {
            "created_at": now_iso(),
            "schema": schema,
            "token_count": tokens_doc["token_count"],
            "word_count": tokens_doc["word_count"],
            "glued_splits": glued_split_details,
            "glued_split_count": len(glued_split_details),
            "clamped_punct_tails": clamped_punct_tails,
            "clamped_punct_tail_count": len(clamped_punct_tails),
            "overlap_fixes": overlap_fixes,
        },
    )
    if overlap_fixes:
        print(f"[stt] 修正 {len(overlap_fixes)} 个词时间重叠")

    project["status"] = "transcribed"
    project["config"]["stt"] = dict(stt_config)
    project["config"]["keyterms"] = list(keyterms)
    project["stt"] = {
        "source": source,
        "schema": schema,
        "raw_path": rel_path(project_dir, raw_path),
        "tokens_path": rel_path(project_dir, tokens_path),
        "ledger_path": rel_path(project_dir, ledger_path),
        "raw_sha256": tokens_doc["raw_sha256"],
        "audio_sha256": sha256_file(audio_path) if audio_path else None,
        "language_code": tokens_doc["language_code"],
        "language_probability": tokens_doc["language_probability"],
        "token_count": tokens_doc["token_count"],
        "word_count": tokens_doc["word_count"],
        "event_count": tokens_doc["event_count"],
        "glued_splits": tokens_doc["glued_splits"],
        "clamped_punct_tails": len(clamped_punct_tails),
        "overlap_fixes": len(overlap_fixes),
        "audio_duration": tokens_doc["audio_duration"],
        "text_matches": tokens_doc["text_matches"],
        "skipped_tokens": tokens_doc["skipped_tokens"],
        "request_id": request_id,
        "created_at": now_iso(),
    }
    save_project(project_dir, project)
    print_summary(tokens_doc)
    return project


def detect_schema(raw: Any) -> str:
    if not isinstance(raw, dict):
        raise SttError("STT JSON 顶层必须是对象")
    if isinstance(raw.get("words"), list):
        return "scribe_words_v1"
    if isinstance(raw.get("segments"), list):
        return "segments_word_v1"
    raise SttError("无法识别的 STT JSON：既没有 words[] 也没有 segments[]")


def normalize_raw(
    raw: dict[str, Any],
    schema: str,
    project: dict[str, Any],
) -> dict[str, Any]:
    audio_duration = resolve_audio_duration(project, raw)
    tokens: list[dict[str, Any]] = []
    skipped = 0
    glued_splits = 0
    glued_split_details: list[dict[str, Any]] = []
    clamped_punct_tails: list[dict[str, Any]] = []
    text_matches: list[bool] = []

    if schema == "segments_word_v1":
        for seg_index, segment in enumerate(raw.get("segments") or [], start=1):
            words = segment.get("words") or []
            joined = "".join(str(word.get("text", "")) for word in words)
            text_matches.append(
                normalize_for_compare(joined)
                == normalize_for_compare(str(segment.get("text", "")))
            )
            for word in words:
                parsed = make_tokens(
                    word,
                    start_key="start_time",
                    end_key="end_time",
                    source_segment=seg_index,
                    glued_split_details=glued_split_details,
                    clamped_punct_tails=clamped_punct_tails,
                )
                if not parsed:
                    skipped += 1
                    continue
                if len(parsed) > 1:
                    glued_splits += 1
                tokens.extend(parsed)
    else:
        raw_words = raw.get("words") or []
        joined = "".join(str(word.get("text", "")) for word in raw_words)
        if raw.get("text") is not None:
            text_matches.append(
                normalize_for_compare(joined)
                == normalize_for_compare(str(raw.get("text", "")))
            )
        for word in raw_words:
            parsed = make_tokens(
                word,
                start_key="start",
                end_key="end",
                source_segment=None,
                glued_split_details=glued_split_details,
                clamped_punct_tails=clamped_punct_tails,
            )
            if not parsed:
                skipped += 1
                continue
            if len(parsed) > 1:
                glued_splits += 1
            tokens.extend(parsed)

    for index, token in enumerate(tokens):
        token["i"] = index

    for detail in clamped_punct_tails:
        token_ref = detail.pop("_token", None)
        detail["token_i"] = int(token_ref["i"]) if token_ref is not None else None

    overlap_fixes = fix_word_overlaps(tokens)

    word_count = sum(1 for token in tokens if token["type"] == "word")
    event_count = sum(1 for token in tokens if token["type"] == "audio_event")
    if skipped:
        print(f"[stt] 警告: 跳过 {skipped} 个缺失时间戳的 token")
    if text_matches and not all(text_matches):
        print(
            f"[stt] 警告: {sum(1 for ok in text_matches if not ok)}/{len(text_matches)} "
            "段文本与 words 拼接不一致"
        )

    return {
        "schema": schema,
        "language_code": raw.get("language_code"),
        "language_probability": raw.get("language_probability"),
        "audio_duration": audio_duration,
        "text_matches": text_matches,
        "skipped_tokens": skipped,
        "glued_splits": glued_splits,
        "token_count": len(tokens),
        "word_count": word_count,
        "event_count": event_count,
        "overlap_fixes": overlap_fixes,
        "glued_split_details": glued_split_details,
        "clamped_punct_tails": clamped_punct_tails,
        "raw_sha256": None,
        "created_at": now_iso(),
        "tokens": tokens,
    }


def fix_word_overlaps(tokens: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按时间顺序推平 word token 重叠，保持 token 原顺序与 i 不变。"""
    words = sorted(
        (token for token in tokens if token.get("type") == "word"),
        key=lambda token: (
            float(token["start"]),
            float(token["end"]),
            int(token["i"]),
        ),
    )
    fixes: list[dict[str, Any]] = []
    previous: dict[str, Any] | None = None
    for current in words:
        if previous is None:
            previous = current
            continue
        if float(current["start"]) < float(previous["end"]) - 1e-6:
            old_start = float(current["start"])
            old_end = float(current["end"])
            new_start = round(float(previous["end"]), 3)
            new_end = round(max(new_start, old_end), 3)
            current["start"] = new_start
            current["end"] = new_end
            fixes.append(
                {
                    "i": int(current["i"]),
                    "text": current["text"],
                    "old_start": old_start,
                    "new_start": new_start,
                    "old_end": old_end,
                    "new_end": new_end,
                    "prev_i": int(previous["i"]),
                    "prev_end": round(float(previous["end"]), 3),
                }
            )
        previous = current
    return fixes


def make_tokens(
    word: dict[str, Any],
    *,
    start_key: str,
    end_key: str,
    source_segment: int | None,
    glued_split_details: list[dict[str, Any]] | None = None,
    clamped_punct_tails: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    text = str(word.get("text", ""))
    try:
        start_value = float(word.get(start_key))
        end_value = float(word.get(end_key))
    except (TypeError, ValueError):
        return []
    if start_value < 0 or end_value < start_value:
        return []

    token_type = word.get("type")
    if token_type not in {"word", "spacing", "audio_event"}:
        token_type = "audio_event" if is_event_text(text) else "word"

    clamped_old_end: float | None = None
    if token_type == "word":
        split_pair = _split_glued_punct_token(
            text, start_value, end_value, source_segment
        )
        if split_pair is not None:
            if glued_split_details is not None:
                glued_split_details.append(
                    {
                        "source_segment": source_segment,
                        "raw_text": text,
                        "raw_start": round(start_value, 3),
                        "raw_end": round(end_value, 3),
                        "punct_token": {
                            key: split_pair[0][key]
                            for key in ("text", "start", "end")
                        },
                        "rest_token": {
                            key: split_pair[1][key]
                            for key in ("text", "start", "end")
                        },
                        "released_gap_sec": round(
                            float(split_pair[1]["start"])
                            - float(split_pair[0]["end"]),
                            3,
                        ),
                    }
                )
            return split_pair
        if (
            is_punct_only(text)
            and (end_value - start_value) > _PUNCT_TAIL_SEC + 1e-6
        ):
            clamped_old_end = end_value
            end_value = start_value + _PUNCT_TAIL_SEC

    token: dict[str, Any] = {
        "text": text,
        "start": round(start_value, 3),
        "end": round(end_value, 3),
        "type": token_type,
        "source_segment": source_segment,
    }
    if token_type == "audio_event":
        token["label"] = strip_event(text) or text
    if clamped_old_end is not None and clamped_punct_tails is not None:
        clamped_punct_tails.append(
            {
                "text": text,
                "start": round(start_value, 3),
                "old_end": round(clamped_old_end, 3),
                "new_end": round(end_value, 3),
                "released_silence_sec": round(clamped_old_end - end_value, 3),
                "_token": token,
            }
        )
    return [token]


def _split_glued_punct_token(
    text: str,
    start: float,
    end: float,
    source_segment: int | None,
) -> list[dict[str, Any]] | None:
    """拆分 Scribe 将前句句末标点与数秒后的下句首词粘连而成的超长 token（如 '。1'、'？4538，'），
    将中间真实的静音空隙释放为两 token 之间的 gap，并保持 100% 字符守恒与时序单调。
    """
    idx = 0
    while idx < len(text) and text[idx] in LEAD_GLUE_PUNCT:
        idx += 1
    if idx == 0 or idx >= len(text):
        return None

    punct_text = text[:idx]
    rest_text = text[idx:]
    if not rest_text.strip() or is_punct_only(rest_text):
        return None

    rest_core = rest_text.rstrip(_LEAD_PUNCT_CHARS)
    trailing_puncts = len(rest_text) - len(rest_core)
    cjk_digits = len(_CJK_DIGIT_RE.findall(rest_core))
    ascii_words = _ASCII_WORD_RE.findall(rest_core)
    inner_puncts = sum(1 for ch in rest_core if ch in LEAD_GLUE_PUNCT)

    est_rest_dur = max(
        0.18,
        cjk_digits * 0.22
        + sum(max(0.34, len(w) * 0.14) for w in ascii_words)
        + inner_puncts * 0.35
        + min(trailing_puncts * 0.04, 0.12),
    )
    punct_end = round(start + _PUNCT_TAIL_SEC, 3)
    rest_start = round(end - est_rest_dur, 3)
    if rest_start - punct_end < _MIN_GLUED_GAP_SEC or rest_start >= round(end, 3):
        return None

    return [
        {
            "text": punct_text,
            "start": round(start, 3),
            "end": punct_end,
            "type": "word",
            "source_segment": source_segment,
        },
        {
            "text": rest_text,
            "start": rest_start,
            "end": round(end, 3),
            "type": "word",
            "source_segment": source_segment,
        },
    ]


def resolve_audio_duration(project: dict[str, Any], raw: dict[str, Any]) -> float:
    media = project.get("media", {}).get("track1_zh")
    if media and media.get("duration"):
        return float(media["duration"])
    source = project.get("source", {}).get("mkv")
    if source:
        try:
            return probe_duration(probe(Path(source)))
        except Exception:
            pass
    ends: list[float] = []
    for segment in raw.get("segments") or []:
        try:
            ends.append(float(segment.get("end_time")))
        except (TypeError, ValueError):
            pass
    for word in raw.get("words") or []:
        try:
            ends.append(float(word.get("end", word.get("end_time"))))
        except (TypeError, ValueError):
            pass
    return (max(ends) + 1.0) if ends else 0.0


def print_summary(tokens_doc: dict[str, Any]) -> None:
    matches = tokens_doc["text_matches"]
    print(
        f"[stt] schema={tokens_doc['schema']} tokens={tokens_doc['token_count']} "
        f"(words={tokens_doc['word_count']}, events={tokens_doc['event_count']}, "
        f"glued_splits={tokens_doc['glued_splits']}) "
        f"text_match={sum(1 for ok in matches if ok)}/{len(matches)}"
    )


def validate_keyterms(terms: list[str]) -> None:
    if len(terms) > 1000:
        raise SttError("keyterms 不能超过 1000 个")
    for term in terms:
        if len(term) > 50:
            raise SttError(f"keyterm 超过 50 字符: {term!r}")
        if len(term.split()) > 5:
            raise SttError(f"keyterm 超过 5 个词: {term!r}")
        if any(char in term for char in "<>{}[]\\"):
            raise SttError(f"keyterm 含不支持字符: {term!r}")


def request_transcription(
    audio_path: Path,
    *,
    api_key: str,
    keyterms: list[str],
    config: dict[str, Any],
) -> httpx.Response:
    data: dict[str, Any] = {
        "model_id": config["model_id"],
        "language_code": config["language_code"],
        "tag_audio_events": "true" if config.get("tag_audio_events", True) else "false",
        "timestamps_granularity": config.get("timestamps_granularity", "word"),
        "diarize": "true" if config.get("diarize", False) else "false",
        "no_verbatim": "true" if config.get("no_verbatim", False) else "false",
    }
    if keyterms:
        data["keyterms"] = keyterms

    last_error: str | None = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        if attempt:
            print(f"[stt] 第 {attempt + 1} 次尝试...")
        try:
            with httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0)) as client:
                with audio_path.open("rb") as handle:
                    response = client.post(
                        STT_URL,
                        headers={"xi-api-key": api_key, "accept": "application/json"},
                        data=data,
                        files={"file": (audio_path.name, handle, "audio/wav")},
                    )
        except httpx.RequestError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < len(RETRY_DELAYS):
                delay = RETRY_DELAYS[attempt]
                print(f"[stt] 网络错误，{delay}s 后重试: {last_error}")
                time.sleep(delay)
                continue
            raise SttError(f"STT 请求失败: {last_error}") from exc

        if response.status_code == 200:
            return response
        if response.status_code == 401:
            raise SttError("STT 鉴权失败：API Key 无效或没有权限")
        if response.status_code in RETRY_STATUS and attempt < len(RETRY_DELAYS):
            delay = retry_delay(response, RETRY_DELAYS[attempt])
            print(
                f"[stt] HTTP {response.status_code}，{delay:.0f}s 后重试: "
                f"{response.text[:300]}"
            )
            time.sleep(delay)
            continue
        raise SttError(
            f"STT 请求失败 HTTP {response.status_code}: {response.text[:2000]}"
        )
    raise SttError(f"STT 请求失败: {last_error}")


def retry_delay(response: httpx.Response, fallback: float) -> float:
    value = response.headers.get("retry-after")
    if value:
        try:
            return max(float(value), 1.0)
        except ValueError:
            pass
    return float(fallback)
