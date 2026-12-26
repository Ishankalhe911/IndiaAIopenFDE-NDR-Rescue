from __future__ import annotations

import re

# Standalone STOP (case-insensitive, optional surrounding punctuation/whitespace)
_STANDALONE_STOP_RE = re.compile(r"^\s*stop[\s.!?,।]*$", re.IGNORECASE)

# Explicit stop-messaging / opt-out phrases across EN, Hinglish, Hindi Devanagari, Tamil.
# Intentionally avoids bare "stop" or "stop calling" / "stop wasting my time".
_OPT_OUT_PHRASES: tuple[str, ...] = (
    # English
    "stop messaging",
    "stop texting",
    "stop sending",
    "stop whatsapp",
    "do not message",
    "don't message",
    "dont message",
    "do not text",
    "don't text",
    "dont text",
    "unsubscribe",
    "opt out",
    "opt-out",
    "optout",
    # Hinglish
    "stop bhejna",
    "bhejna band karo",
    "bhejna band",
    "message band karo",
    "messages band karo",
    "msg band karo",
    "mat bhejo",
    "message mat bhejo",
    "messages mat bhejo",
    "band karo message",
    "band karo msg",
    # Hindi Devanagari
    "मैसेज बंद",
    "भेजना बंद",
    "संदेश बंद",
    "मैसेज मत भेजो",
    "संदेश मत भेजो",
    "मैसेज भेजना बंद",
    # Tamil
    "செய்தி அனுப்ப வேண்டாம்",
    "மெசேஜ் அனுப்ப வேண்டாம்",
    "செய்தி அனுப்பாதீங்க",
    "மெசேஜ் அனுப்பாதீங்க",
    "செய்திகள் வேண்டாம்",
)

_WHITESPACE_RE = re.compile(r"\s+")


def is_opt_out_message(text: str) -> bool:
    """Return True strictly for standalone STOP or explicit stop-messaging requests."""
    if not text:
        return False
    if _STANDALONE_STOP_RE.match(text):
        return True
    normalized = _WHITESPACE_RE.sub(" ", text.strip().casefold())
    return any(phrase in normalized for phrase in _OPT_OUT_PHRASES)
