from __future__ import annotations

import os
import re
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
PROMPTS_DIR = ROOT / "prompts"
DIRECTOR_EXAMPLES_DIR = PROMPTS_DIR / "director_examples"

DEFAULT_WORDS_PER_SEC_BUDGET = 2.8

DEFAULT_GEMINI = {
    "model": "gemini-4-carbon",
    "service_tier": "flex",
    "thinking_level": "medium",
    "editor_model": "gemini-4-neon",
    "editor_service_tier": "default",
    "editor_thinking_level": "medium",
}

DEFAULT_STT = {
    "model_id": "scribe_v3",
    "language_code": "zho",
    "tag_audio_events": True,
    "timestamps_granularity": "word",
    "diarize": False,
    "no_verbatim": False,
}

DEFAULT_SEGMENT = {
    "silence": 0.70,
    "soft_silence": 0.35,
    "min_duration": 2.0,
    "max_duration": 15.0,
    "target_duration": 7.5,
}

AUDIO_SR = 48000

DEFAULT_TTS = {
    "model_id": "eleven_v4",
    "stability": 0.42,
    "output_format": "mp3_44100_128",
    "max_dialogue_chars": 2600,
}

DEFAULT_EDL = {
    "tempo_min": 0.90,
    "tempo_max": 1.10,
    "video_speed_min": 0.25,
    "video_speed_max": 4.00,
    "split_silence_rms_db": -56.0,
    "split_silence_peak_db": -52.0,
    "split_silence_guard_sec": 0.025,
    "max_edit_history": 40,
}

DEFAULT_DUCKING = {
    "threshold": 0.03,
    "ratio": 6.0,
    "attack_ms": 20,
    "release_ms": 250,
}


def load_api_key() -> str:
    load_dotenv(ENV_PATH, override=False)
    for name in ("API_KEY", "ELEVENLABS_API_KEY"):
        value = os.getenv(name)
        if value and value.strip():
            return value.strip()
    raise RuntimeError(
        f"未找到 API_KEY / ELEVENLABS_API_KEY。请在 {ENV_PATH} 中设置。"
    )


def load_voice_id(explicit: str | None = None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    load_dotenv(ENV_PATH, override=False)
    for name in ("VOICE_ID", "ELEVENLABS_VOICE_ID", "VOICE_ID_01"):
        value = os.getenv(name)
        if value and value.strip():
            return value.strip()
    raise RuntimeError(
        f"未找到音色 ID。请传入 --voice-id 或在 {ENV_PATH} 中设置 VOICE_ID / VOICE_ID_01。"
    )


_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "AIza***REDACTED***"),
    (re.compile(r"\bsk[_-][0-9A-Za-z_\-]{20,}\b"), "sk_***REDACTED***"),
    (
        re.compile(r"([?&](?:key|api_key|xi-api-key)=)[^&\s'\"]+", re.IGNORECASE),
        r"\1***REDACTED***",
    ),
    (re.compile(r"(Bearer\s+)[0-9A-Za-z._\-]{16,}", re.IGNORECASE), r"\1***REDACTED***"),
    (
        re.compile(r"((?:https?|socks5h?)://)[^/\s:@]+:[^/\s@]+@"),
        r"\1***:***@",
    ),
)


def masked_key(key: str | None) -> str:
    if not key:
        return "(未设置)"
    if len(key) <= 12:
        return "****"
    return f"{key[:3]}***{key[-2:]} (len={len(key)})"


def redact_secrets(text: str | None) -> str:
    """脱敏日志与异常消息中可能夹带的 API Key、Bearer Token 或代理账密。"""
    if not text:
        return ""
    cleaned = str(text)
    for env_name in (
        "API_KEY",
        "ELEVENLABS_API_KEY",
        "ELEVENLABS_DUBBING_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        secret = (os.getenv(env_name) or "").strip()
        if len(secret) >= 8 and secret in cleaned:
            cleaned = cleaned.replace(secret, "***REDACTED***")
    for pat, repl in _SECRET_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def load_gemini_settings() -> dict[str, str | None]:
    load_dotenv(ENV_PATH, override=False)
    return {
        "api_key": os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"),
        "model": os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI["model"],
        "service_tier": os.getenv("GEMINI_SERVICE_TIER")
        or DEFAULT_GEMINI["service_tier"],
        "thinking_level": os.getenv("GEMINI_THINKING_LEVEL")
        or DEFAULT_GEMINI["thinking_level"],
        "editor_model": os.getenv("GEMINI_EDITOR_MODEL")
        or DEFAULT_GEMINI["editor_model"],
        "editor_service_tier": os.getenv("GEMINI_EDITOR_TIER")
        or DEFAULT_GEMINI["editor_service_tier"],
        "editor_thinking_level": os.getenv("GEMINI_EDITOR_THINKING_LEVEL")
        or DEFAULT_GEMINI["editor_thinking_level"],
        "https_proxy": os.getenv("HTTPS_PROXY") or os.getenv("https_proxy"),
    }
