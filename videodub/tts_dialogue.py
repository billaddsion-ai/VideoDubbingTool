from __future__ import annotations

import base64
import hashlib
import io
import shutil
import time
from pathlib import Path
from typing import Any

import httpx
import librosa
import numpy as np
import soundfile as sf

from .config import AUDIO_SR, load_api_key
from .media import encode_wav_to_mp3
from .project import (
    atomic_write_bytes,
    atomic_write_json,
    load_json,
    now_iso,
)
from .text import strip_bracket_tags

DIALOGUE_URL = "https://api.elevenlabs.io/v1/text-to-dialogue/with-timestamps"
STANDARD_TTS_URL_TMPL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/with-timestamps"
VOICES_URL = "https://api.elevenlabs.io/v1/voices"
DIALOGUE_MODELS = {"eleven_v4", "eleven_v4_turbo", "eleven_v3", "eleven_v3_conversational"}
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_DELAYS = (3.0, 8.0, 18.0)


class DialogueError(RuntimeError):
    pass


def plan_dialogue_batches(
    turns: list[dict[str, Any]],
    max_chars: int,
) -> list[list[dict[str, Any]]]:
    """在总字符数不超上限时保持单次请求；超长时在窗口后段最大 gap 处切批。"""
    total_chars = sum(len(turn["en"]) for turn in turns)
    if total_chars <= max_chars or len(turns) <= 1:
        return [turns]

    batches: list[list[dict[str, Any]]] = []
    start = 0
    n = len(turns)
    while start < n:
        acc = 0
        end = start
        while end < n and (acc + len(turns[end]["en"]) <= max_chars or end == start):
            acc += len(turns[end]["en"])
            end += 1
        if end < n and end - start >= 4:
            search_lo = start + max(2, int((end - start) * 0.65))
            best_cut = max(
                range(search_lo, end + 1),
                key=lambda cut: float(turns[cut - 1]["gap_after"]),
            )
            end = best_cut
        batches.append(turns[start:end])
        start = end
    return batches


def compute_dialogue_hash(payload: dict[str, Any], output_format: str) -> str:
    """按请求体内容生成缓存键，台词/seed/stability 不变时直接复用音频。"""
    canonical = (
        f"{output_format}|{payload['model_id']}|"
        f"{payload['settings']['stability']:.3f}|{payload.get('seed', '')}|"
        + "||".join(f"{item['voice_id']}:{item['text']}" for item in payload["inputs"])
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def synthesize_dialogue_batch(
    client: httpx.Client,
    *,
    api_key: str,
    output_format: str,
    payload: dict[str, Any],
) -> tuple[bytes, dict[str, Any]]:
    """调用 text-to-dialogue/with-timestamps，返回 MP3 字节和 alignment 元数据。"""
    last_error: str | None = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            response = client.post(
                DIALOGUE_URL,
                params={"output_format": output_format},
                headers={
                    "xi-api-key": api_key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json=payload,
            )
        except httpx.RequestError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
                continue
            raise DialogueError(f"text-to-dialogue 网络请求失败: {last_error}") from exc

        if response.status_code == 200:
            data = response.json()
            audio_b64 = data.get("audio_base64")
            if not audio_b64:
                raise DialogueError("text-to-dialogue 响应缺少 audio_base64")
            meta = {
                "request_id": (
                    response.headers.get("request-id")
                    or response.headers.get("x-request-id")
                ),
                "voice_segments": data.get("voice_segments") or [],
                "alignment": data.get("alignment"),
                "normalized_alignment": data.get("normalized_alignment"),
            }
            return base64.b64decode(audio_b64), meta

        if response.status_code == 401:
            raise DialogueError("ElevenLabs 鉴权失败：API Key 无效")
        if response.status_code in RETRY_STATUS and attempt < len(RETRY_DELAYS):
            time.sleep(RETRY_DELAYS[attempt])
            continue
        raise DialogueError(
            f"text-to-dialogue HTTP {response.status_code}: {response.text[:1000]}"
        )
    raise DialogueError(f"text-to-dialogue 请求失败: {last_error}")


def strip_inline_tags(text: str) -> str:
    """为不支持方括号舞台指令的标准 TTS 模型（如 eleven_multilingual_v2）剥离 [tags] 并规整空白。"""
    return strip_bracket_tags(text)


def synthesize_standard_stitched(
    project_dir: Path,
    out_dir: Path,
    turns: list[dict[str, Any]],
    *,
    voice_id: str,
    session_stability: float,
    model_id: str,
    output_format: str,
    seed: int | None,
    force: bool,
    similarity_boost: float = 0.88,
    style: float = 0.0,
    speed: float = 1.05,
) -> dict[str, Any]:
    """使用标准 /v1/text-to-speech/{voice_id}/with-timestamps + Request Stitching 逐句合成，
    锁定 style=0 与高 similarity_boost 贴合克隆原干音的省力平直语调，并拼成兼容下游切片器的统一结构。
    """
    sr_out = AUDIO_SR
    pad_sec = 0.25
    pad_samples = np.zeros(int(round(pad_sec * sr_out)), dtype=np.float32)

    step1_dir = out_dir / "01_dialogue_input"
    step2_dir = out_dir / "02_dialogue_raw"
    step1_dir.mkdir(parents=True, exist_ok=True)
    step2_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = project_dir / "cache" / "tts_standard"
    cache_dir.mkdir(parents=True, exist_ok=True)

    clean_texts = [strip_inline_tags(t["en"]) for t in turns]
    url = STANDARD_TTS_URL_TMPL.format(voice_id=voice_id)
    api_key: str | None = None

    recent_req_ids: list[str] = []
    audio_chunks: list[np.ndarray] = []
    all_chars: list[str] = []
    all_starts: list[float] = []
    all_ends: list[float] = []
    voice_segments: list[dict[str, Any]] = []
    turn_requests_doc: list[dict[str, Any]] = []

    cursor_sec = 0.0
    api_calls = 0
    cache_hits = 0

    with httpx.Client(timeout=httpx.Timeout(120.0, connect=30.0)) as client:
        for idx, (turn, clean_text) in enumerate(zip(turns, clean_texts)):
            line_stab = float(turn.get("line_stability") or session_stability)
            # 普通句使用高 stability + style=0 锁死省力平调；高潮/惊呼句（line_stability <= 0.40）释放适度弹性
            if line_stab <= 0.40:
                eff_stab = round(max(0.28, line_stab), 2)
                eff_style = 0.20 if line_stab <= 0.32 else 0.08
            else:
                eff_stab = round(session_stability, 2)
                eff_style = round(float(style), 2)

            prev_txt = clean_texts[idx - 1] if idx > 0 else None
            next_txt = clean_texts[idx + 1] if idx + 1 < len(clean_texts) else None

            voice_settings: dict[str, Any] = {
                "stability": eff_stab,
                "similarity_boost": round(float(similarity_boost), 2),
                "speed": round(float(speed), 3),
            }
            if model_id == "eleven_multilingual_v2":
                voice_settings["style"] = eff_style
                voice_settings["use_speaker_boost"] = False

            payload: dict[str, Any] = {
                "text": clean_text,
                "model_id": model_id,
                "voice_settings": voice_settings,
            }
            if prev_txt:
                payload["previous_text"] = prev_txt
            if next_txt:
                payload["next_text"] = next_txt
            if seed is not None:
                payload["seed"] = int(seed)

            cache_key = hashlib.sha256(
                (
                    f"{output_format}|{voice_id}|{model_id}|"
                    f"{voice_settings}|{prev_txt}|{clean_text}|{next_txt}|{seed}"
                ).encode("utf-8")
            ).hexdigest()[:16]
            mp3_cache = cache_dir / f"{cache_key}.mp3"
            json_cache = cache_dir / f"{cache_key}.json"

            if not force and mp3_cache.is_file() and json_cache.is_file():
                cached_meta = load_json(json_cache)
                mp3_bytes = mp3_cache.read_bytes()
                alignment = cached_meta.get("alignment") or cached_meta.get("normalized_alignment")
                req_id = cached_meta.get("request_id")
                cache_hits += 1
            else:
                if api_key is None:
                    api_key = load_api_key()
                req_payload = dict(payload)
                if recent_req_ids:
                    req_payload["previous_request_ids"] = list(recent_req_ids[-3:])
                last_err = None
                resp_data = None
                req_id = None
                for attempt in range(len(RETRY_DELAYS) + 1):
                    try:
                        resp = client.post(
                            url,
                            params={"output_format": output_format},
                            headers={
                                "xi-api-key": api_key,
                                "Content-Type": "application/json",
                            },
                            json=req_payload,
                        )
                    except httpx.RequestError as exc:
                        last_err = str(exc)
                        if attempt < len(RETRY_DELAYS):
                            time.sleep(RETRY_DELAYS[attempt])
                            continue
                        raise DialogueError(f"TTS 请求网络错误 (seg={turn['id']}): {exc}") from exc

                    if resp.status_code == 200:
                        resp_data = resp.json()
                        req_id = (
                            resp.headers.get("request-id")
                            or resp.headers.get("x-request-id")
                        )
                        break
                    if resp.status_code in RETRY_STATUS and attempt < len(RETRY_DELAYS):
                        time.sleep(RETRY_DELAYS[attempt])
                        continue
                    raise DialogueError(
                        f"标准 TTS HTTP {resp.status_code} (seg={turn['id']}): {resp.text[:600]}"
                    )
                if resp_data is None:
                    raise DialogueError(f"标准 TTS 重试失败: {last_err}")

                mp3_bytes = base64.b64decode(resp_data["audio_base64"])
                alignment = resp_data.get("alignment") or resp_data.get("normalized_alignment")
                atomic_write_bytes(mp3_cache, mp3_bytes)
                atomic_write_json(
                    json_cache,
                    {
                        "created_at": now_iso(),
                        "cache_hash": cache_key,
                        "request_id": req_id,
                        "payload": req_payload,
                        "alignment": alignment,
                    },
                )
                api_calls += 1

            if req_id:
                recent_req_ids.append(str(req_id))

            turn_requests_doc.append(
                {
                    "dialogue_input_index": idx,
                    "seg_id": turn["id"],
                    "cache_hash": cache_key,
                    "request_id": req_id,
                    "orig_en": turn["en"],
                    "clean_text": clean_text,
                    "voice_settings": voice_settings,
                }
            )

            y_turn, _ = librosa.load(io.BytesIO(mp3_bytes), sr=sr_out, mono=True)
            turn_dur = len(y_turn) / float(sr_out)
            vs_start = round(cursor_sec, 4)
            vs_end = round(cursor_sec + turn_dur, 4)

            if not alignment or not alignment.get("characters"):
                raise DialogueError(f"seg={turn['id']} 缺少字符级 alignment")
            chars = list(alignment["characters"])
            c_starts = [round(cursor_sec + float(x), 4) for x in alignment["character_start_times_seconds"]]
            c_ends = [round(cursor_sec + float(x), 4) for x in alignment["character_end_times_seconds"]]
            if idx > 0:
                # 在两句拼接边界插入 1 个空格字符对应静音间隔，保证字符索引连续干净
                all_chars.append(" ")
                all_starts.append(round(cursor_sec - pad_sec, 4))
                all_ends.append(round(cursor_sec, 4))

            char_start_idx = len(all_chars)
            all_chars.extend(chars)
            all_starts.extend(c_starts)
            all_ends.extend(c_ends)
            char_end_idx = len(all_chars)

            voice_segments.append(
                {
                    "dialogue_input_index": idx,
                    "start_time_seconds": vs_start,
                    "end_time_seconds": vs_end,
                    "character_start_index": char_start_idx,
                    "character_end_index": char_end_idx,
                }
            )
            audio_chunks.append(y_turn.astype(np.float32, copy=False))
            audio_chunks.append(pad_samples)
            cursor_sec += turn_dur + pad_sec

    full_pcm = np.concatenate(audio_chunks) if audio_chunks else np.zeros(sr_out, dtype=np.float32)
    raw_wav = step2_dir / "raw_dialogue.wav"
    raw_mp3 = step2_dir / "raw_dialogue.mp3"
    sf.write(str(raw_wav), full_pcm, sr_out, subtype="PCM_16")
    encode_wav_to_mp3(raw_wav, raw_mp3, bitrate="192k", timeout=180)
    raw_wav.unlink(missing_ok=True)

    combined_meta = {
        "mode": "standard_stitched",
        "model_id": model_id,
        "voice_segments": voice_segments,
        "alignment": {
            "characters": all_chars,
            "character_start_times_seconds": all_starts,
            "character_end_times_seconds": all_ends,
        },
    }
    atomic_write_json(step2_dir / "raw_dialogue_response.json", combined_meta)
    total_chars = sum(len(x) for x in clean_texts)
    atomic_write_json(
        step1_dir / "dialogue_request.json",
        {
            "created_at": now_iso(),
            "mode": "standard_stitched",
            "endpoint": url,
            "model_id": model_id,
            "output_format": output_format,
            "total_turns": len(turns),
            "total_chars": total_chars,
            "session_stability": session_stability,
            "similarity_boost": similarity_boost,
            "style": style,
            "speed": speed,
            "turns": turn_requests_doc,
        },
    )
    print(
        f"[tts:standard] 完成 {len(turns)} 句拼接合成 (api_calls={api_calls}, cache_hits={cache_hits})"
    )
    return {
        "batches": [
            {
                "index": 1,
                "turns": turns,
                "mp3_path": raw_mp3,
                "meta": combined_meta,
            }
        ],
        "batch_count": 1,
        "total_chars": total_chars,
        "api_calls": api_calls,
        "cache_hits": cache_hits,
        "session_stability": session_stability,
    }


def synthesize_dialogue(
    project_dir: Path,
    out_dir: Path,
    turns: list[dict[str, Any]],
    *,
    voice_id: str,
    session_stability: float,
    model_id: str,
    output_format: str,
    max_dialogue_chars: int,
    seed: int | None,
    force: bool,
    similarity_boost: float = 0.88,
    style: float = 0.0,
    speed: float = 1.05,
) -> dict[str, Any]:
    """按 cue 句序发一镜到底请求（非 dialogue 模型自动走标准拼接模式），并把请求体/原始音频逐批留档。

    返回结构供 tts_slice 使用：
    batches[*].turns 是该批的全局 turn 列表；mp3_path 是 step2 留档；
    meta 里带 voice_segments / alignment，切片不再重新请求 API。
    """
    if model_id not in DIALOGUE_MODELS:
        return synthesize_standard_stitched(
            project_dir,
            out_dir,
            turns,
            voice_id=voice_id,
            session_stability=session_stability,
            model_id=model_id,
            output_format=output_format,
            seed=seed,
            force=force,
            similarity_boost=similarity_boost,
            style=style,
            speed=speed,
        )
    step1_dir = out_dir / "01_dialogue_input"
    step2_dir = out_dir / "02_dialogue_raw"
    step1_dir.mkdir(parents=True, exist_ok=True)
    step2_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = project_dir / "cache" / "tts_dialogue"
    cache_dir.mkdir(parents=True, exist_ok=True)

    batches = plan_dialogue_batches(turns, max_dialogue_chars)
    total_chars = sum(len(turn["en"]) for turn in turns)
    request_doc: list[dict[str, Any]] = []
    batch_results: list[dict[str, Any]] = []
    api_calls = 0
    cache_hits = 0

    with httpx.Client(timeout=httpx.Timeout(300.0, connect=30.0)) as client:
        for batch_index, batch_turns in enumerate(batches, start=1):
            payload: dict[str, Any] = {
                "model_id": model_id,
                "settings": {"stability": session_stability},
                "inputs": [
                    {"text": turn["en"], "voice_id": voice_id}
                    for turn in batch_turns
                ],
            }
            if seed is not None:
                payload["seed"] = int(seed)

            batch_hash = compute_dialogue_hash(payload, output_format)
            request_doc.append(
                {
                    "batch_index": batch_index,
                    "cache_hash": batch_hash,
                    "char_count": sum(len(turn["en"]) for turn in batch_turns),
                    "request_body": payload,
                    "turn_mapping": [
                        {
                            "dialogue_input_index": local_i,
                            "global_turn_index": turn["turn_index"],
                            "seg_id": turn["id"],
                            "orig_start": turn["start"],
                            "orig_end": turn["end"],
                            "gap_after": turn["gap_after"],
                            "zh": turn["zh"],
                            "note": turn["note"],
                            "en": turn["en"],
                        }
                        for local_i, turn in enumerate(batch_turns)
                    ],
                }
            )

            mp3_cache = cache_dir / f"{batch_hash}.mp3"
            json_cache = cache_dir / f"{batch_hash}.json"
            if not force and mp3_cache.is_file() and json_cache.is_file():
                meta = load_json(json_cache)
                cache_hits += 1
                print(
                    f"[tts:dialogue] Batch #{batch_index}/{len(batches)} "
                    f"命中缓存 ({batch_hash[:8]})"
                )
            else:
                print(
                    f"[tts:dialogue] Batch #{batch_index}/{len(batches)} 调用 "
                    f"text-to-dialogue ({len(batch_turns)} 句 / "
                    f"{sum(len(turn['en']) for turn in batch_turns)} chars)..."
                )
                audio_bytes, meta = synthesize_dialogue_batch(
                    client,
                    api_key=load_api_key(),
                    output_format=output_format,
                    payload=payload,
                )
                atomic_write_bytes(mp3_cache, audio_bytes)
                atomic_write_json(
                    json_cache,
                    {
                        "created_at": now_iso(),
                        "cache_hash": batch_hash,
                        "model_id": model_id,
                        "voice_id": voice_id,
                        "stability": session_stability,
                        "seed": seed,
                        **meta,
                    },
                )
                api_calls += 1
                print(
                    f"[tts:dialogue] Batch #{batch_index}/{len(batches)} 完成 "
                    f"(req_id={meta.get('request_id')}, "
                    f"voice_segments={len(meta.get('voice_segments') or [])})"
                )

            raw_name = (
                "raw_dialogue.mp3"
                if len(batches) == 1
                else f"batch_{batch_index:02d}_raw_dialogue.mp3"
            )
            meta_name = (
                "raw_dialogue_response.json"
                if len(batches) == 1
                else f"batch_{batch_index:02d}_raw_response.json"
            )
            step2_mp3 = step2_dir / raw_name
            step2_json = step2_dir / meta_name
            shutil.copyfile(mp3_cache, step2_mp3)
            shutil.copyfile(json_cache, step2_json)
            batch_results.append(
                {
                    "index": batch_index,
                    "turns": batch_turns,
                    "mp3_path": step2_mp3,
                    "meta": meta,
                }
            )

    atomic_write_json(
        step1_dir / "dialogue_request.json",
        {
            "created_at": now_iso(),
            "endpoint": DIALOGUE_URL,
            "output_format": output_format,
            "total_turns": len(turns),
            "total_chars": total_chars,
            "batch_count": len(batches),
            "batches": request_doc,
        },
    )
    return {
        "batches": batch_results,
        "batch_count": len(batches),
        "total_chars": total_chars,
        "api_calls": api_calls,
        "cache_hits": cache_hits,
        "session_stability": session_stability,
    }


def list_english_young_male_voices(
    *, include_all_male: bool = False
) -> list[dict[str, Any]]:
    """列出账号下英文男声，默认只看 young，便于固定频道音色。"""
    api_key = load_api_key()
    with httpx.Client(timeout=30.0) as client:
        resp = client.get(VOICES_URL, headers={"xi-api-key": api_key})
        resp.raise_for_status()
        voices = resp.json().get("voices") or []

    results: list[dict[str, Any]] = []
    for voice in voices:
        labels = voice.get("labels") or {}
        if labels.get("gender") != "male":
            continue
        lang = str(labels.get("language") or "en").lower()
        accent = str(labels.get("accent") or "").lower()
        if not (
            lang.startswith("en")
            or "american" in accent
            or "british" in accent
            or "australian" in accent
        ):
            continue
        if not include_all_male and labels.get("age") != "young":
            continue
        results.append(
            {
                "name": voice.get("name"),
                "voice_id": voice.get("voice_id"),
                "category": voice.get("category"),
                "age": labels.get("age"),
                "accent": labels.get("accent"),
                "use_case": labels.get("use_case"),
                "descriptive": labels.get("descriptive"),
                "description": voice.get("description"),
                "preview_url": voice.get("preview_url"),
            }
        )
    return results