from __future__ import annotations

import re

# Split on sentence boundaries and contrast conjunctions so a negated clause cannot mask
# an affirmative promise in the next clause (e.g. "I can't refund, but I'll give 20% off").
_CLAUSE_SPLIT_RE = re.compile(
    r"(?:[.!?\n;।—]+|\s*,\s*(?:but|however|lekin|par|magar|लेकिन|पर|मगर|ஆனால்)\s+)",
    re.IGNORECASE,
)

# Forbidden monetary/perk promise terms across EN, Hinglish, Hindi Devanagari, and Tamil.
_PROMISE_TERM_RE = re.compile(
    r"(?:"
    # English / Hinglish
    r"\b(?:refund|refunds|refunded|discount|discounts|discounted|cashback|cash\s*back|"
    r"coupon|promo\s*code|voucher|waive|waiver|free\s+delivery|free\s+shipping|"
    r"muft\s+delivery|muft|chhoot|chut|credit\s+note|compensation|store\s+credit|"
    r"open[\s\-]?box(?:\s+delivery)?|"
    r"(?:size|colou?r|sku|variant)\s+(?:change|exchange|replace|swap|badal|update)(?:\s+request)?|"
    r"(?:change|exchange|replace|swap|badal)\s+(?:the\s+|your\s+|my\s+)?(?:size|colou?r|sku|variant|item))\b"
    r"|\b\d{1,3}\s*%\s*off\b"
    r"|\b(?:rs\.?|inr|₹)\s*\d+\s*off\b"
    # Hindi Devanagari
    r"|रिफंड|रिफ़ंड|छूट|कैशबैक|कूपन|मुफ़्त|मुफ्त|फ्री\s*डिलीवरी|साइज़\s*बदल|साइज\s*बदल|रंग\s*बदल|ओपन[\s\-]?बॉक्स|एक्सचेंज"
    # Tamil
    r"|தள்ளுபடி|பணம்\s*திரும்ப|ரீஃபண்ட்|ரூபாய்\s*திரும்ப|இலவச\s*டெலிவரி|இலவசம்|கூப்பன்|அளவு\s*மாற்ற|நிறம்\s*மாற்ற|ஓபன்[\s\-]?பாக்ஸ்"
    r")",
    re.IGNORECASE,
)

# Benign filler negations must NOT suppress an affirmative promise in the same clause.
_BENIGN_NEGATION_RE = re.compile(
    r"(?:\b(?:no\s+problem|no\s+worries|no\s+issues?|no\s+doubt|"
    r"don't\s+worry|dont\s+worry|do\s+not\s+worry|"
    r"koi\s+baat\s+nahi|tension\s+mat\s+lo|chinta\s+mat\s+karo)\b"
    r"|फिक्र\s*मत\s*करो|चिंता\s*मत\s*करो|கவலை\s*வேண்டாம்)",
    re.IGNORECASE,
)

# Explicit refusal / negation markers across EN, Hinglish, Hindi Devanagari, and Tamil.
_NEGATION_RE = re.compile(
    r"(?:"
    # English
    r"\b(?:cannot|can't|cant|unable\s+to|not\s+able\s+to|not\s+authorized|not\s+possible|"
    r"won't|will\s+not|don't|do\s+not|cannot\s+offer|never\s+offer|without|"
    r"no\s+(?:refund|discount|cashback|coupon|free\s+delivery|waiver))\b"
    # Hinglish
    r"|\b(?:nahi|nahin|nhi|mana|possible\s+nahi|de\s+nahi|nahi\s+de|nahi\s+kar|nahi\s+mil|nahi\s+milega)\b"
    # Hindi Devanagari
    r"|नहीं|नही|असमर्थ|मना|बिना|मुमकिन\s*नहीं"
    # Tamil
    r"|முடியாது|இல்லை|இயலாது|வழங்க\s*முடியாது|தர\s*முடியாது|கொடுக்க\s*முடியாது|அனுமதி\s*இல்லை"
    r")",
    re.IGNORECASE,
)

SAFE_NO_PROMISE_FALLBACK: dict[str, str] = {
    "en": (
        "I'm unable to offer any refund, discount, or free delivery. "
        "However, I can either schedule a re-attempt delivery or arrange a return (RTO) "
        "for your order. Which would you prefer?"
    ),
    "hinglish": (
        "Main koi refund, discount ya free delivery offer nahi kar sakta. "
        "Aap chahein toh main aapke order ka re-attempt schedule kar doon ya return (RTO) "
        "arrange kar doon. Aap kya chahte hain?"
    ),
    "hi": (
        "मैं कोई रिफंड, छूट या मुफ़्त डिलीवरी नहीं दे सकता। "
        "हालाँकि, मैं आपके ऑर्डर की री-अटेम्प्ट डिलीवरी शेड्यूल कर सकता हूँ या रिटर्न (RTO) "
        "की व्यवस्था कर सकता हूँ। आप क्या पसंद करेंगे?"
    ),
    "ta": (
        "என்னால் பணம் திரும்பப் பெறுதல், தள்ளுபடி அல்லது இலவச டெலிவரி வழங்க முடியாது. "
        "இருப்பினும், உங்கள் ஆர்டருக்கு மறு டெலிவரி (re-attempt) அல்லது திருப்பி அனுப்புதல் (RTO) "
        "ஏற்பாடு செய்ய முடியும். உங்களுக்கு எது வசதியானது?"
    ),
}


def contains_forbidden_promise(text: str) -> bool:
    """Return True if any clause affirmatively offers a refund, discount, or free delivery."""
    if not text or not text.strip():
        return False

    for clause in _CLAUSE_SPLIT_RE.split(text):
        stripped = clause.strip()
        if not stripped:
            continue
        if not _PROMISE_TERM_RE.search(stripped):
            continue
        cleaned_for_neg = _BENIGN_NEGATION_RE.sub(" ", stripped)
        if not _NEGATION_RE.search(cleaned_for_neg):
            return True
    return False


def enforce_no_promise(text: str, language: str = "en") -> tuple[str, bool]:
    """Replace outgoing text with a localized safe refusal if it leaks a forbidden promise."""
    if not contains_forbidden_promise(text):
        return text, False
    lang_key = (language or "en").strip().lower()
    fallback = SAFE_NO_PROMISE_FALLBACK.get(lang_key, SAFE_NO_PROMISE_FALLBACK["en"])
    return fallback, True


def append_ops_contact_if_missing(text: str, ops_contact: str) -> str:
    """Append the brand ops contact only if neither phone nor email is already present."""
    lowered = (text or "").casefold()
    if (
        "1800-120-delv" in lowered
        or "help@dellivery.example" in lowered
        or (ops_contact and ops_contact.casefold() in lowered)
    ):
        return text
    base = (text or "").rstrip()
    return f"{base} For further assistance, please contact {ops_contact}.".strip()


# False TMS-completion claims forbidden on OPEN_TURN replies when no write executed.
_FALSE_COMPLETION_RE = re.compile(
    r"(?:"
    r"\b(?:have\s+scheduled|is\s+scheduled|has\s+been\s+scheduled|confirmed\s+your|"
    r"booking\s+confirmed|address\s+(?:is\s+|has\s+been\s+)?updated|has\s+been\s+updated|"
    r"has\s+been\s+confirmed|has\s+been\s+switched|confirm\s+kar\s+diya|"
    r"re[\s\-]?attempt\s+kiya\s+ja\s+raha|update\s+kar\s+diya|schedule\s+kar\s+diya|"
    r"ho\s+gaya\s+hai|book\s+kar\s+diya)\b"
    r"|शेड्यूल\s*हो\s*गया|अपडेट\s*हो\s*गया|बुक\s*हो\s*गया|कन्फर्म\s*हो\s*गया"
    r"|பதிவு\s*செய்யப்பட்டது|புதுப்பிக்கப்பட்டது"
    r")",
    re.IGNORECASE,
)

_CLAIM_NEGATION_RE = re.compile(
    r"(?:\b(?:not\s+(?:yet\s+)?(?:scheduled|updated|confirmed|booked)|cannot|can't|couldn't|"
    r"could\s+not|unable|abhi\s+.*\s+nahi|nahi\s+hua|nahi\s+hui|nahi\s+kar)\b"
    r"|नहीं\s*हुआ|नहीं\s*हुई|अभी\s*नहीं|இல்லை|முடியவில்லை)",
    re.IGNORECASE,
)

SAFE_OPEN_TURN_FALLBACK: dict[str, str] = {
    "en": (
        "No changes have been saved yet. Could you please share the exact delivery date and slot "
        "(morning/afternoon/evening) or your complete address with a 6-digit pincode so I can confirm it with you first?"
    ),
    "hinglish": (
        "Abhi koi change save nahi hua hai. Kripya apni exact date aur slot (morning/afternoon/evening) "
        "ya poora address aur 6-digit pincode batayein taaki main pehle aapse confirm kar sakoon."
    ),
    "hi": (
        "अभी कोई बदलाव सेव नहीं हुआ है। कृपया अपनी सही तारीख और स्लॉट (सुबह/दोपहर/शाम) "
        "या पूरा पता और 6 अंकों का पिनकोड बताएं ताकि मैं पहले आपसे कन्फर्म कर सकूँ।"
    ),
    "ta": (
        "இன்னும் எந்த மாற்றமும் சேமிக்கப்படவில்லை. முதலில் உங்களிடம் உறுதி செய்ய, "
        "தயவுசெய்து சரியான தேதி/நேரம் அல்லது 6 இலக்க பின்கோடுடன் முழு முகவரியைப் பகிரவும்."
    ),
}


def contains_false_completion_claim(text: str) -> bool:
    """Return True if text claims a TMS write succeeded without an explicit negation."""
    if not text or not text.strip():
        return False
    for clause in _CLAUSE_SPLIT_RE.split(text):
        stripped = clause.strip()
        if not stripped or not _FALSE_COMPLETION_RE.search(stripped):
            continue
        if not _CLAIM_NEGATION_RE.search(stripped):
            return True
    return False


def enforce_open_turn_no_claim(text: str, language: str = "en") -> tuple[str, bool]:
    """Replace hallucinated completion claims on OPEN_TURN replies with a safe prompt."""
    if not contains_false_completion_claim(text):
        return text, False
    lang_key = (language or "en").strip().lower()
    return SAFE_OPEN_TURN_FALLBACK.get(lang_key, SAFE_OPEN_TURN_FALLBACK["en"]), True
