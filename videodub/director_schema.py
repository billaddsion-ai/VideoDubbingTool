from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator

from .text import BRACKET_TAG_RE, count_english_words

WHISPER_FLOOR_TAGS = {"quietly", "whispers", "whispering", "耳语", "气声", "悄悄话"}
_ENGLISH_LETTERS_RE = re.compile(r"[A-Za-z]{2,}")
_NEGATIVE_TAG_RE = re.compile(r"(?:不要|别|勿|禁止|不能|不许)")

FORBIDDEN_WORDS_RE = re.compile(
    r"\b(?:shit\w*|bullshit|fuck\w*|motherfuck\w*|bitch\w*)\b",
    re.IGNORECASE,
)

MAX_SLOT_FIELDS = 80


class SlotEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    note: str = Field(
        description="10字以内的极简语气/气口锚点，如 '自然轻快开场'、'憋笑立Flag'、'平调快速探路'",
    )
    en: str = Field(
        description="自然松弛的母语实况英文配音台词，统一搭配正向 [中文情绪/语调标签]（如 [自然平调]、[平调快速]、[憋笑]、[故作高手，微微升调]）",
    )
    stability: float = Field(
        description="0.34–0.48 的 ElevenLabs v4 稳定性建议值",
    )


class DirectorLine(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(
        description="必须与输入 segment 的 id 严格一一对应（如 '1', '2'）",
    )
    delivery_note: str = Field(
        default="",
        description="简短语气/状态备注",
    )
    en: str = Field(
        description="母语实况英文配音台词",
    )
    stability: float | None = Field(
        default=None,
        description="0.25–0.60 的 ElevenLabs v4 稳定性建议值",
    )

    @field_validator("id", mode="before")
    @classmethod
    def _normalize_id(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()


def build_slot_model(segment_ids: list[str]) -> type[BaseModel]:
    fields: dict[str, Any] = {
        f"seg_{seg_id}": (
            SlotEntry,
            Field(description=f"对应输入分段 id={seg_id} 的配音槽位"),
        )
        for seg_id in segment_ids
    }
    return create_model("DirectorSlotSheet", **fields)


def slots_to_lines(sheet: BaseModel, segment_ids: list[str]) -> list[DirectorLine]:
    lines: list[DirectorLine] = []
    for seg_id in segment_ids:
        entry: SlotEntry = getattr(sheet, f"seg_{seg_id}")
        lines.append(
            DirectorLine(
                id=str(seg_id),
                delivery_note=entry.note.strip(),
                en=entry.en.strip(),
                stability=round(float(entry.stability), 2),
            )
        )
    return lines


def find_forbidden_profanity(text: str) -> list[str]:
    without_tags = BRACKET_TAG_RE.sub(" ", text or "")
    return sorted({m.group(0).lower() for m in FORBIDDEN_WORDS_RE.finditer(without_tags)})


def soft_warnings(
    lines: list[DirectorLine], llm_input: dict[str, Any]
) -> list[str]:
    warnings: list[str] = []
    input_segments = llm_input.get("segments") or []
    expected_ids = [str(segment["id"]) for segment in input_segments]
    max_words_by_id = {
        str(segment["id"]): int(segment.get("max_words", 0))
        for segment in input_segments
    }
    output_ids = [line.id for line in lines if line.id]

    if output_ids != expected_ids:
        warnings.append(
            f"输出 id 序列与输入不完全一致（输出 {len(lines)} 行 vs 输入 {len(input_segments)} 段）"
        )
        missing = [seg_id for seg_id in expected_ids if seg_id not in set(output_ids)]
        if missing:
            warnings.append("缺失的输入 id: " + ", ".join(missing[:12]))
        extra = [seg_id for seg_id in output_ids if seg_id not in set(expected_ids)]
        if extra:
            warnings.append("多余/未知的 id: " + ", ".join(extra[:12]))

    english_tag_hits: list[str] = []
    negative_tag_hits: list[str] = []
    exclam_lines = 0
    for index, line in enumerate(lines, start=1):
        label = line.id or f"line{index}"
        bad_words = find_forbidden_profanity(line.en)
        if bad_words:
            warnings.append(f"{label}: 命中禁用脏话 {bad_words}")
        raw_tags = BRACKET_TAG_RE.findall(line.en or "")
        for raw_tag in raw_tags:
            if _ENGLISH_LETTERS_RE.search(raw_tag):
                english_tag_hits.append(f"{label}:[{raw_tag}]")
            if _NEGATIVE_TAG_RE.search(raw_tag):
                negative_tag_hits.append(f"{label}:[{raw_tag}]")
        tags = {
            part.strip().lower()
            for raw_tag in raw_tags
            for part in re.split(r"[,，]", raw_tag)
            if part.strip()
        }
        whisper_bad = sorted(tags & WHISPER_FLOOR_TAGS)
        if whisper_bad:
            warnings.append(
                f"{label}: 含耳语级标签 {whisper_bad}（eleven_v4 下易骤降 -15dB 导致混音听不清，建议改为 [平调放松] 或 [自然平调]）"
            )
        without_tags = BRACKET_TAG_RE.sub("", line.en or "")
        if "!" in without_tags:
            exclam_lines += 1
        if line.stability is not None and not (0.25 <= line.stability <= 0.65):
            warnings.append(
                f"{label}: stability={line.stability} 超出建议区间 0.25–0.65，建议检查"
            )
        limit = max_words_by_id.get(line.id or "")
        if limit:
            words = count_english_words(line.en)
            if words > limit * 1.35:
                warnings.append(
                    f"{label}: {words} words > max_words {limit} × 1.35（不拦截）"
                )

    if english_tag_hits:
        warnings.append(
            f"检测到英文情绪标签（{', '.join(english_tag_hits[:8])}）；规范要求统一使用中文方括号标签（如 [自然平调]、[平调快速]、[憋笑]）"
        )
    if negative_tag_hits:
        warnings.append(
            f"检测到否定/反向提示词标签（{', '.join(negative_tag_hits[:8])}）；TTS 不吃否定指令，请改为正向描述（如 [平调放松]）"
        )
    if exclam_lines > 3:
        warnings.append(
            f"含感叹号 '!' 的句子过多（{exclam_lines} 句），易触发 TTS 词词重音发力，建议常规句统一改为句号 '.'"
        )
    return warnings
