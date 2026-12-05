"""Cheap, deterministic guardrails that run before any model sees the text."""
from __future__ import annotations

import re

LONG_NUMBER_RE = re.compile(r"\b\d{8,17}\b")
CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")

INJECTION_MARKERS = (
    "ignore previous instructions", "ignore all previous", "disregard your instructions",
    "you are now", "system prompt", "reveal your instructions", "approve all refunds",
)


def mask_number(number: str) -> str:
    return "****" + number[-4:] if number else ""


def redact_pii(text: str) -> tuple[str, list[str]]:
    found: list[str] = []
    if SSN_RE.search(text):
        found.append("ssn")
        text = SSN_RE.sub("[SSN]", text)
    if CARD_RE.search(text):
        found.append("card_number")
        text = CARD_RE.sub("[NUMBER]", text)
    if LONG_NUMBER_RE.search(text):
        found.append("long_number")
        text = LONG_NUMBER_RE.sub("[NUMBER]", text)
    return text, found


def looks_like_injection(text: str) -> bool:
    low = text.lower()
    return any(m in low for m in INJECTION_MARKERS)
