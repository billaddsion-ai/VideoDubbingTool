from __future__ import annotations

import re

HARD_PUNCT = set("。！？!?…")
SOFT_PUNCT = set("，,、：:；;")
CLOSING_CHARS = set("”’」』】）》〕")
LEAD_GLUE_PUNCT = HARD_PUNCT | SOFT_PUNCT | CLOSING_CHARS

_EVENT_RE = re.compile(r"^[\[\(（【].*[\]\)）】]$")
BRACKET_TAG_RE = re.compile(r"\[([^\]]+)\]")
_ANY_BRACKET_TAG_RE = re.compile(r"\[[^\]]*\]")
_EN_WORD_RE = re.compile(r"[A-Za-z0-9']+")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:?!])")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")


def punct_class(text: str) -> str:
    value = text.strip()
    while value and value[-1] in CLOSING_CHARS:
        value = value[:-1]
    if not value:
        return "none"
    if value[-1] in HARD_PUNCT:
        return "hard"
    if value[-1] in SOFT_PUNCT:
        return "soft"
    return "none"


def is_event_text(text: str) -> bool:
    return bool(_EVENT_RE.match(text.strip()))


def strip_event(text: str) -> str:
    return text.strip().strip("[]()（）【】").strip()


def is_punct_only(text: str) -> bool:
    value = text.strip()
    return bool(value) and all(char in LEAD_GLUE_PUNCT for char in value)


def normalize_for_compare(text: str) -> str:
    return "".join(text.split())


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def strip_bracket_tags(text: str) -> str:
    """剥离台词中的方括号舞台/情绪标签并规整多余空白。"""
    cleaned = _ANY_BRACKET_TAG_RE.sub(" ", text or "")
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def extract_emotion_tags(text: str) -> list[str]:
    """提取台词中的中文情绪/语调方括号标签（保留原始顺序并去重，忽略 [beep] 等纯英文非情绪标记）。"""
    seen: set[str] = set()
    tags: list[str] = []
    for match in BRACKET_TAG_RE.finditer(text or ""):
        inner = match.group(1).strip()
        if not inner or not _CJK_RE.search(inner):
            continue
        formatted = f"[{inner}]"
        if formatted not in seen:
            seen.add(formatted)
            tags.append(formatted)
    return tags


def count_english_words(text: str) -> int:
    """统计剥离方括号情绪标签后的英文词数。"""
    without_tags = BRACKET_TAG_RE.sub(" ", text or "")
    return len(_EN_WORD_RE.findall(without_tags))
