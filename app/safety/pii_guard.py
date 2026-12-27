from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import phonenumbers

from app.safety.opt_out import is_opt_out_message

# Fallback regex for Indian mobile numbers (with optional +91 prefix and spaces/hyphens)
_IN_PHONE_REGEX = re.compile(r"(?<!\d)(?:\+91[\s\-]?)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)")
_EMAIL_REGEX = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")

# Pincode extraction patterns (4-to-8 digits after pin keyword to catch all invalid typos incl. 00001 / 99999)
_PINCODE_KEYWORD_RE = re.compile(
    r"(?:pin\s*code|pincode|pin|पिनकोड|पिन\s*कोड|பின்கோடு|பின்\s*கோடு)"
    r"\s*[:\-]?\s*(?<!\d)(\d{4,8})(?!\d)",
    re.IGNORECASE,
)
_PINCODE_CORRECTION_RE = re.compile(
    r"(?:sorry|maaf\s*kijiye|माफ़\s*कीजिए|माफ\s*कीजिए|மன்னிக்கவும்)"
    r"[,.\s]*(?:it\s*is|its|it's|mera|pin|pincode)?[\s:\-]*(\d{4,8})(?!\d)",
    re.IGNORECASE,
)
_PINCODE_TRAILING_RE = re.compile(
    r"(?:^|[,;\s।])(?<!\d)(\d{5,7})(?!\d)\s*(?:hai|है|is|only|please|pls)?[\s.।!?,\\]*$",
    re.IGNORECASE,
)
_PINCODE_STANDALONE_AWAITING_RE = re.compile(
    r"^\s*(?<!\d)(\d{4,10})(?!\d)\s*[.।!?,\\]*$",
)
_PINCODE_EMBEDDED_RE = re.compile(r"(?<!\d)(?<!#)(?<!₹)([1-9]\d{5})(?!\d)")
_EMBEDDED_PIN_BAD_PREFIX_RE = re.compile(
    r"(?:rs\.?|inr|₹|order\s*#?|awb\s*#?)\s*$",
    re.IGNORECASE,
)
_MAJOR_CITY_HINT_RE = re.compile(
    r"\b(?:mumbai|pune|delhi|bangalore|bengaluru|chennai|hyderabad|kolkata|ahmedabad|jaipur|noida|gurgaon|gurugram)\b",
    re.IGNORECASE,
)
_EMBEDDED_PINCODE_RE = re.compile(r"(?<!\d)[1-9]\d{5}(?!\d)")

_NON_ADDRESS_INTENT_RE = re.compile(
    r"(?:"
    # Polite confirmations
    r"\b(?:no\s+problem|no\s+worries|no\s+issue(?:s)?|no\s+change(?:s)?\s+needed|go\s+ahead|proceed)\b"
    # RTO / cancel / refusal (EN / Hinglish / HI / TA)
    r"|\b(?:cancel|return|rto|don'?t\s+want|do\s+not\s+want|not\s+ordered|didn'?t\s+order|ordered|nahi\s+chahiye|wapas)\b"
    r"|रद्द|कैंसल|वापस|नहीं\s*चाहिए|வேண்டாம்|ரத்து|திருப்பி"
    # Prepaid / UPI / online payment
    r"|\b(?:prepaid|upi|payment\s+link|online\s+pay|pay\s+online)\b"
    r"|पेमेंट|ऑनलाइन|ஆன்லைன்"
    # Date / slot replies
    r"|\b(?:morning|afternoon|evening|subah|dopahar|shaam|sham|today|tomorrow|kal|parso|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|\d{1,2}(?:st|nd|rd|th)|\d{4}-\d{2}-\d{2})\b"
    r"|सुबह|दोपहर|शाम|காலை|மதியம்|மாலை"
    # Discount / refund / cashback demands or abuse
    r"|\b(?:discount|refund|cashback|free\s+delivery|late|charge|charges|kam\s+karo|hatao|open[\s\-]?box|"
    r"useless|idiot|stupid|fraud|scam|waste|wasting)\b"
    r"|%|छूट|रिफंड|தள்ளுபடி"
    r")",
    re.IGNORECASE,
)

# Benign non-address numeric tokens stripped on a probe copy before checking remaining digits.
_BENIGN_PROBE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\d{1,2}(?:st|nd|rd|th)\b", re.IGNORECASE),
    re.compile(
        r"(?<![a-z0-9])(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*(?:a\.?m\.?|p\.?m\.?|hrs?|baje)(?![a-z0-9])",
        re.IGNORECASE,
    ),
    re.compile(r"\b\d+(?:\.\d+)?\s*%"),
    re.compile(r"(?:₹|rs\.?|inr)\s*\d+(?:,\d+)*(?:\.\d+)?", re.IGNORECASE),
    re.compile(
        r"\b\d{1,2}\s+(?:item|items|order|orders|piece|pieces|unit|units|attempt|attempts|day|days|min|mins|hour|hours)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\battempt\s*#?\s*\d+\b", re.IGNORECASE),
)

_HOUSE_UNIT_PROBE_RE = re.compile(
    r"(?:\b\d{1,5}[A-Za-z]?/[A-Za-z0-9]+\b|(?<![\d₹])\b\d{1,5}[A-Za-z]?\s*,\s*[A-Za-z])"
)

_LOCALITY_STOP_WORDS_RE = re.compile(
    r"(?:"
    r"\b(?:sorry|busy|please|pls|call|wait|waiting|ordered|want|need|right|"
    r"thank|thanks|deliver|cancel|return|nahi|kya|mera|aap|hum)\b"
    r"|வேண்டாம்|ரத்து|நன்றி|कृपया|नहीं|कैंसल"
    r")",
    re.IGNORECASE,
)

# Multilingual address preambles & conversational fillers to strip before isolating line1
_PREAMBLE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"^no\s*[,;:\-]?\s+only\s+",
        r"^no\s*[,;:\-]?\s+change\s+(?:my\s+)?(?:delivery\s+)?(?:location|address)\s+to\s+",
        r"^change\s+(?:my\s+)?(?:delivery\s+)?(?:location|address)\s+to\s+",
        r"^update\s+(?:my\s+)?(?:delivery\s+)?(?:location|address)\s+to\s+",
        r"^deliver\s+(?:it\s+)?to\s+",
        r"^send\s+(?:it\s+)?to\s+",
        r"^the\s+address\s+is\s+wrong[.!,।]*\s*(?:it\s+is\s+)?",
        r"^wrong\s+address[.!,।]*\s*(?:it\s+is\s+)?",
        r"^house\s*(?:no\.?|number)\s+is\s+missing[.!,।]*\s*(?:full\s+address\s*[:\-]?\s*)?",
        r"^address\s+galat\s+hai[.!,।]*\s*(?:it\s+is\s+)?",
        r"^ghar\s+ka\s+number\s+missing\s+tha[.!,।]*\s*(?:full\s+address\s*[:\-]?\s*)?",
        r"^mera\s+(?:naya\s+|sahi\s+)?address(?:\s+hai)?\s*[:\-]?\s*",
        r"^my\s+(?:new\s+|correct\s+)?address\s+is\s*[:\-]?\s*",
        r"^(?:full|new|correct|naya|sahi)\s+address\s*[:\-]\s*",
        r"^(?:no|nahi|nope|only)\s*[,;:\-]?\s+",
        r"^पता\s+गलत\s+है[।.!,\s]*",
        r"^घर\s+का\s+नंबर\s+(?:मिसिंग|गायब)\s+था[।.!,\s]*",
        r"^मेरा\s+(?:नया\s+|सही\s+)?पता(?:\s+है)?\s*[:\-]?\s*",
        r"^முகவரி\s+தவறு[।.!,\s]*",
        r"^வீட்டு\s+எண்\s+இல்லை[।.!,\s]*",
        r"^எனது\s+(?:புதிய\s+)?முகவரி\s*[:\-]?\s*",
        r"^it\s+is\s+",
    )
)

# Landmark patterns (punctuated forms strip keyword for canonical gold values)
_LANDMARK_PREFIX_RE = re.compile(
    r"(?:^|[,;।]\s*)\b(?:landmark|near|opp(?:osite)?|behind|next\s+to|beside)\b\.?\s*[:\-]?\s*"
    r"([^,;।]+?)(?=\s*(?:[,;।]|$|\b(?:pin\s*code|pincode|pin)\b|पिनकोड|பின்கோடு))",
    re.IGNORECASE,
)
_LANDMARK_POSTFIX_RE = re.compile(
    r"(?:^|[,;।]\s*)([^,;।]+?)\s+"
    r"(?:ke\s+paas|ke\s+samne|ke\s+piche|ke\s+peeche|के\s+पास|के\s+सामने|के\s+पीछे|அருகில்|எதிரில்|பக்கத்தில்)"
    r"(?=\s*(?:[,;।]|$|\b(?:pin\s*code|pincode|pin)\b|पिनकोड|பின்கோடு))",
    re.IGNORECASE,
)
# Unpunctuated inline landmark (e.g. "402 Sai Residency opp D-Mart Wakad pin 41105")
# Stop cleanly before temporal/date/slot/keyword boundaries so Gemini still sees dates & slots.
_INLINE_LM_STOP = (
    r"(?:\s*(?:[,;।]|$)"
    r"|\s+[1-9]\d{5}(?!\d)"
    r"|\s+\b(?:day\s+after\s+tomorrow|today|tomorrow|kal|parso|aaj|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"morning|afternoon|evening|subah|dopahar|shaam|sham|"
    r"pin\s*code|pincode|pin|please|pls)\b"
    r"|\s*(?:पिनकोड|பின்கோடு|कल|परसों|आज|सुबह|दोपहर|शाम|நாளை|காலை|மதியம்|மாலை))"
)
_LANDMARK_INLINE_RE = re.compile(
    rf"\s+((?:opp\.?|opposite|near|behind|beside|next\s+to)\s+[^,;।]+?)(?={_INLINE_LM_STOP})",
    re.IGNORECASE,
)
_LANDMARK_INLINE_POSTFIX_RE = re.compile(
    rf"\s+([A-Za-z0-9\-\s]{{2,40}}?\s+(?:ke\s+paas|ke\s+samne))(?={_INLINE_LM_STOP})",
    re.IGNORECASE,
)
_DUP_LANDMARK_PREP_RE = re.compile(
    r"(?<![A-Za-z])(near|opp\.?|opposite|behind|beside)\s+\1(?![A-Za-z])",
    re.IGNORECASE,
)

# Explicit address anchor for messy WhatsApp messages ("bhai addr galat h ... new addr 402 ...")
# Negative lookahead prevents matching "The address is wrong. It is ..."
_ADDR_ANCHOR_RE = re.compile(
    r"\b(?:new\s+addr(?:ess)?|address\s+is\s+(?!(?:wrong|galat|incorrect|missing|incomplete|bad|old|not)\b)|"
    r"my\s+address\s+(?:has\s+)?changed|"
    r"address\s+(?:changed|badal\s+gaya|change\s+ho\s+gaya)|"
    r"shift(?:ed)?\s+(?:ho\s+gaya|to)\b|"
    r"change\s+(?:my\s+)?(?:delivery\s+)?(?:location|address)\s+to\b|"
    r"update\s+(?:my\s+)?(?:delivery\s+)?(?:location|address)\s+to\b|"
    r"(?:deliver|send)\s+(?:(?:it|tomorrow|today|kal|parso)\s+)?to\b|"
    r"addr\s*:|naya\s+address|pata\s*:)\s*",
    re.IGNORECASE,
)
_PHONE_CHATTER_RE = re.compile(
    r"\b(?:call(?:\s+me)?|phone|mob(?:ile)?|number|no\.?)\s*(?:on|at|:)?\s*\[PHONE\]",
    re.IGNORECASE,
)
_COD_CHATTER_RE = re.compile(
    r"(?:\bcod\s*(?:rs\.?|inr|₹)?\s*\d+(?:\.\d+)?\s*(?:hai|है)?\b|\b(?:rs\.?|inr|₹)\s*\d+(?:\.\d+)?\s*(?:hai|है)\b)",
    re.IGNORECASE,
)
_PLACEHOLDER_TOKENS_RE = re.compile(
    r"\[(?:NAME|PHONE|EMAIL|ADDR_LINE1|LANDMARK|PINCODE|ORIG_ADDR|UNPARSED_ADDR)\]",
    re.IGNORECASE,
)
_LEADING_HOUSE_RE = re.compile(
    r"^\d{1,5}[A-Za-z]?(?:[/\-]\d{1,4})?\s+"
    r"(?!(?:din|day|days|ghanta|ghante|hour|hours|hr|hrs|min|mins|minute|minutes|"
    r"baje|bje|am|pm|a\.m|p\.m|rs|rupee|rupees|rupaye|inr|item|items|order|orders|"
    r"piece|pieces|unit|units|baar|attempt|attempts|week|weeks|hafta|hafte|"
    r"month|months|mahine|year|years|saal|percent|ko|tarikh|tareekh|"
    r"st|nd|rd|th|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b)"
    r"[A-Za-z]",
    re.IGNORECASE,
)

# Major Indian metro 3-digit pincode prefixes for cross-city check when TMS omits city
MAJOR_METRO_PREFIXES: dict[str, str] = {
    "400": "Mumbai",
    "411": "Pune",
    "412": "Pune",
    "110": "Delhi",
    "560": "Bengaluru",
    "600": "Chennai",
    "500": "Hyderabad",
    "700": "Kolkata",
    "380": "Ahmedabad",
    "302": "Jaipur",
    "226": "Lucknow",
}
_METRO_ALIASES: dict[str, str] = {
    "mumbai": "Mumbai",
    "bombay": "Mumbai",
    "pune": "Pune",
    "delhi": "Delhi",
    "new delhi": "Delhi",
    "bengaluru": "Bengaluru",
    "bangalore": "Bengaluru",
    "chennai": "Chennai",
    "madras": "Chennai",
    "hyderabad": "Hyderabad",
    "kolkata": "Kolkata",
    "calcutta": "Kolkata",
    "ahmedabad": "Ahmedabad",
    "jaipur": "Jaipur",
    "lucknow": "Lucknow",
}

# Address line1 structural hints (covers "B-17, Green Park Extension", "Flat 302, ...", etc.)
# Avoids bare "main" (Hindi pronoun "Main" = "I" in "Main ghar pe nahi tha").
_LINE1_HINT_RE = re.compile(
    r"(?:"
    r"\b(?:flat|house|plot|apt|apartment|apartments|floor|flr|room|door|bldg|building|"
    r"sector|sec|lane|cross|road|rd|street|st|colony|nagar|block|blk|phase|"
    r"extension|ext|layout|enclave|vihar|society|tower|towers|residency|wing|"
    r"gali|marg|chowk|gardens|heights|villa|kothi|makan|ward)\b"
    r"|\bmain\s+(?:road|rd|street|st|bazaar|bazar|market|cross|lane|avenue|ave|chowk)\b"
    r"|\bpark\s+(?:extension|ext|road|rd|street|st|avenue|ave|colony|nagar|enclave|vihar|layout)\b"
    r"|\b[A-Za-z]-?\d+[A-Za-z]?\b"
    r")",
    re.IGNORECASE,
)

# Short confirmations across EN / Hinglish / HI / TA (must NOT trigger [UNPARSED_ADDR])
_SHORT_CONFIRM_PHRASES: frozenset[str] = frozenset(
    {
        "yes",
        "yes correct",
        "correct",
        "haan",
        "han",
        "haan sahi hai",
        "sahi hai",
        "sahi",
        "ok",
        "okay",
        "confirmed",
        "confirm",
        "हाँ",
        "हां",
        "सही",
        "हाँ सही है",
        "हां सही है",
        "சரி",
        "ஆம்",
        "ஆம் சரி",
    }
)

_NON_WORD_UNICODE_RE = re.compile(r"[^\w\u0900-\u097F\u0B80-\u0BFF]+")
_CITY_HINTS_RE = re.compile(
    r"\b(mumbai|delhi|new delhi|bengaluru|bangalore|pune|hyderabad|chennai|"
    r"kolkata|jaipur|ahmedabad|lucknow|patna|coimbatore|noida|gurugram|gurgaon)\b",
    re.IGNORECASE,
)
_DIGIT_ONLY_RE = re.compile(r"\D+")


@dataclass
class AddressParseResult:
    masked_text: str
    line1: str | None = None
    landmark: str | None = None
    pincode: str | None = None
    city: str | None = None
    had_unparsed_address: bool = False
    extracted_any: bool = False


def init_pii_vault(
    customer_name: str | None,
    customer_phone: str | None,
    orig_line1: str | None,
) -> dict[str, Any]:
    """Initialize a conversation's local PII vault (never logged or sent to LLM)."""
    return {
        "name": customer_name.strip() if customer_name and customer_name.strip() else None,
        "phone": customer_phone.strip() if customer_phone and customer_phone.strip() else None,
        "orig_line1": orig_line1.strip() if orig_line1 and orig_line1.strip() else None,
        "new_line1": None,
        "new_landmark": None,
        "new_pincode": None,
        "new_city": None,
    }


def _replace_case_insensitive(text: str, needle: str, placeholder: str) -> str:
    if not needle or not needle.strip():
        return text
    escaped = re.escape(needle.strip())
    # Match flexible whitespace inside multi-word secrets
    pattern = re.sub(r"\\ ", r"\\s+", escaped)
    return re.sub(pattern, placeholder, text, flags=re.IGNORECASE)


def _mask_detected_phones(text: str) -> str:
    # 1. Google phonenumbers scanner (region IN)
    matches: list[tuple[int, int]] = []
    for match in phonenumbers.PhoneNumberMatcher(text, "IN"):
        if phonenumbers.is_possible_number(match.number):
            raw_digits = _DIGIT_ONLY_RE.sub("", match.raw_string)
            if len(raw_digits) >= 10:
                matches.append((match.start, match.end))
    if matches:
        chars = list(text)
        for start, end in sorted(matches, reverse=True):
            chars[start:end] = list("[PHONE]")
        text = "".join(chars)
    # 2. Regex fallback for Indian mobile numbers
    return _IN_PHONE_REGEX.sub("[PHONE]", text)


def _has_detected_phone(text: str) -> bool:
    for match in phonenumbers.PhoneNumberMatcher(text, "IN"):
        raw_digits = _DIGIT_ONLY_RE.sub("", match.raw_string)
        if len(raw_digits) >= 10:
            return True
    return bool(_IN_PHONE_REGEX.search(text))


def mask_known_pii(text: str, vault: dict[str, Any]) -> str:
    """Replace known customer name, phone, orig_line1, emails, and Indian phone numbers."""
    if not text:
        return ""
    masked = text

    orig_line1 = vault.get("orig_line1")
    if isinstance(orig_line1, str) and orig_line1.strip():
        masked = _replace_case_insensitive(masked, orig_line1, "[ORIG_ADDR]")

    phone = vault.get("phone")
    if isinstance(phone, str) and phone.strip():
        masked = _replace_case_insensitive(masked, phone, "[PHONE]")
        digits = _DIGIT_ONLY_RE.sub("", phone)
        if len(digits) >= 10:
            last10 = digits[-10:]
            masked = re.sub(
                rf"(?<!\d)(?:\+?91[\s\-]?)?{re.escape(last10[:5])}[\s\-]?{re.escape(last10[5:])}(?!\d)",
                "[PHONE]",
                masked,
            )

    name = vault.get("name")
    if isinstance(name, str) and name.strip():
        masked = _replace_case_insensitive(masked, name, "[NAME]")

    masked = _mask_detected_phones(masked)
    masked = _EMAIL_REGEX.sub("[EMAIL]", masked)
    return masked


def _is_short_confirmation(text: str) -> bool:
    cleaned = _NON_WORD_UNICODE_RE.sub(" ", text.strip().casefold()).strip()
    return cleaned in _SHORT_CONFIRM_PHRASES


def _strip_preambles(text: str) -> str:
    working = text.strip()
    for _ in range(5):
        prev = working
        for pat in _PREAMBLE_PATTERNS:
            working = pat.sub("", working).strip()
        if working == prev:
            break
    return working


def _extract_pincode(
    text: str, *, awaiting_address: bool = False
) -> tuple[str | None, tuple[int, int] | None]:
    for pat in (_PINCODE_KEYWORD_RE, _PINCODE_CORRECTION_RE, _PINCODE_TRAILING_RE):
        match = pat.search(text)
        if match:
            return match.group(1), match.span(0)
    if awaiting_address:
        match = _PINCODE_STANDALONE_AWAITING_RE.match(text)
        if match:
            return match.group(1), match.span(0)
    if (
        awaiting_address
        or _ADDR_ANCHOR_RE.search(text)
        or _LINE1_HINT_RE.search(text)
        or _MAJOR_CITY_HINT_RE.search(text)
    ):
        for match in _PINCODE_EMBEDDED_RE.finditer(text):
            prefix = text[max(0, match.start() - 16) : match.start()]
            if _EMBEDDED_PIN_BAD_PREFIX_RE.search(prefix):
                continue
            return match.group(1), match.span(0)
    return None, None


def strip_placeholder_tokens(value: str | None) -> str | None:
    """Remove any literal [PLACEHOLDER] tokens and collapse extra whitespace."""
    if value is None:
        return None
    cleaned = _PLACEHOLDER_TOKENS_RE.sub(" ", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,;।:.\\")
    return cleaned or None


def normalize_metro_name(city: str | None) -> str | None:
    """Normalize major Indian metro names/aliases to a canonical label."""
    if not city or not city.strip():
        return None
    return _METRO_ALIASES.get(city.strip().casefold())


def infer_metro_from_pincode(pincode: str | None) -> str | None:
    """Infer major metro from a 3-digit Indian pincode prefix when TMS omits city."""
    if not pincode:
        return None
    digits = _DIGIT_ONLY_RE.sub("", pincode)
    if len(digits) < 3:
        return None
    return MAJOR_METRO_PREFIXES.get(digits[:3])


def is_cross_city_change(
    orig_city: str | None,
    new_pincode: str | None,
    reported_city: str | None = None,
) -> tuple[bool, str | None, str | None]:
    """Return (is_cross_city, orig_metro, target_metro) only when both map unambiguously."""
    orig_metro = normalize_metro_name(orig_city)
    target_metro = normalize_metro_name(reported_city) if reported_city else infer_metro_from_pincode(new_pincode)
    if orig_metro and target_metro and orig_metro != target_metro:
        return True, orig_metro, target_metro
    return False, orig_metro, target_metro


def _clean_for_address_parse(text: str) -> str:
    """Strip masked contact/COD chatter and isolate text after explicit address anchors."""
    working = _PHONE_CHATTER_RE.sub(" ", text)
    working = _PLACEHOLDER_TOKENS_RE.sub(" ", working)
    working = _COD_CHATTER_RE.sub(" ", working)
    anchor_match = _ADDR_ANCHOR_RE.search(working)
    if anchor_match:
        working = working[anchor_match.end() :]
    return re.sub(r"\s+", " ", working).strip(" ,;।:.\\")


def _extract_landmark(text: str) -> tuple[str | None, tuple[int, int] | None]:
    match = _LANDMARK_PREFIX_RE.search(text)
    if match:
        value = strip_placeholder_tokens(match.group(1))
        if value:
            return value, match.span(0)
    match = _LANDMARK_POSTFIX_RE.search(text)
    if match:
        value = strip_placeholder_tokens(match.group(1))
        if value:
            return value, match.span(0)
    match = _LANDMARK_INLINE_RE.search(text)
    if match:
        value = strip_placeholder_tokens(match.group(1))
        if value:
            return value, match.span(0)
    match = _LANDMARK_INLINE_POSTFIX_RE.search(text)
    if match:
        value = strip_placeholder_tokens(match.group(1))
        if value:
            return value, match.span(0)
    return None, None


def _extract_line1(
    text: str,
    *,
    landmark_span: tuple[int, int] | None,
    pincode_span: tuple[int, int] | None,
    awaiting_address: bool = False,
    had_anchor: bool = False,
) -> str | None:
    spans = [sp for sp in (landmark_span, pincode_span) if sp is not None]
    if spans:
        earliest_start = min(start for start, _ in spans)
        prefix = _strip_preambles(text[:earliest_start]).strip(" ,;।:.")
        if prefix and len(prefix) >= 5 and (
            _LINE1_HINT_RE.search(prefix) or (had_anchor and _LEADING_HOUSE_RE.search(prefix)) or _LEADING_HOUSE_RE.search(prefix)
        ):
            working = prefix
        else:
            working = text
            for start, end in sorted(spans, reverse=True):
                working = working[:start] + " " + working[end:]
    else:
        working = text

    # Strip any trailing standalone pincode keyword fragments
    working = re.sub(
        r"(?:pin\s*code|pincode|pin|पिनकोड|पिन\s*कोड|பின்கோடு|பின்\s*கோடு)\s*[:\-]?\s*$",
        "",
        working,
        flags=re.IGNORECASE,
    )
    working = _strip_preambles(working)
    # Strip duplicate embedded 6-digit pincodes from address line1
    working = _EMBEDDED_PINCODE_RE.sub(" ", working)
    working = re.sub(r"\s{2,}", " ", working)
    working = re.sub(r"(?:\s*,\s*)+", ", ", working)
    working = strip_placeholder_tokens(working) or ""

    if not working or len(working) < 5:
        return None
    if _is_short_confirmation(working):
        return None
    # Guard against pure correction phrases like "Sorry" / "maaf kijiye"
    if not _LINE1_HINT_RE.search(working) and not _LEADING_HOUSE_RE.search(working):
        return None
    # On non-address turns with no anchor/pincode/landmark, require an actual structural keyword
    # and reject complaint/discount/refusal sentences.
    if not awaiting_address and not had_anchor and landmark_span is None and pincode_span is None:
        if not _LINE1_HINT_RE.search(working):
            return None
        if _NON_ADDRESS_INTENT_RE.search(working):
            return None
        if not any(ch.isdigit() for ch in working):
            return None
    return working


def parse_and_mask_turn(
    text: str,
    vault: dict[str, Any],
    *,
    awaiting_address: bool = False,
) -> AddressParseResult:
    """Mask PII and extract Indian address slots locally without ever losing prior vault fields."""
    masked = mask_known_pii(text, vault)
    if not masked:
        return AddressParseResult(masked_text="")

    had_anchor = bool(_ADDR_ANCHOR_RE.search(masked))
    addr_work = _clean_for_address_parse(masked)
    pincode, pincode_span = _extract_pincode(addr_work, awaiting_address=awaiting_address)
    if pincode is None:
        pincode, pincode_span = _extract_pincode(masked, awaiting_address=awaiting_address)
        # Do not pass a span from `masked` into `addr_work` slicing
        addr_pin_span = None
    else:
        addr_pin_span = pincode_span

    landmark, landmark_span = _extract_landmark(addr_work)
    line1 = _extract_line1(
        addr_work,
        landmark_span=landmark_span,
        pincode_span=addr_pin_span,
        awaiting_address=awaiting_address,
        had_anchor=had_anchor,
    )

    # Hard safety net: never store literal [PLACEHOLDER] tokens in vault or TMS writes.
    line1 = strip_placeholder_tokens(line1)
    landmark = strip_placeholder_tokens(landmark)

    # Optional city hint (only if a full line1 or landmark is present)
    city: str | None = None
    if line1 or landmark:
        city_match = _CITY_HINTS_RE.search(addr_work)
        if city_match:
            city = city_match.group(1).title()

    extracted_any = any(v is not None for v in (line1, landmark, pincode))

    # Update vault in place ONLY for newly extracted non-None fields
    if line1 is not None:
        vault["new_line1"] = line1
    if landmark is not None:
        vault["new_landmark"] = landmark
    if pincode is not None:
        vault["new_pincode"] = pincode
    if city is not None:
        vault["new_city"] = city

    # Replace raw extracted secrets longest-first so substrings never collide
    replacements: list[tuple[str, str]] = []
    if line1:
        replacements.append((line1, "[ADDR_LINE1]"))
    if landmark:
        replacements.append((landmark, "[LANDMARK]"))
    if pincode:
        replacements.append((pincode, "[PINCODE]"))

    for raw_val, placeholder in sorted(replacements, key=lambda pair: len(pair[0]), reverse=True):
        if placeholder == "[PINCODE]":
            masked = re.sub(rf"(?<!\d){re.escape(raw_val)}(?!\d)", placeholder, masked)
        else:
            masked = _replace_case_insensitive(masked, raw_val, placeholder)

    had_unparsed_address = False
    if (
        awaiting_address
        and not extracted_any
        and not _is_short_confirmation(masked)
        and not is_opt_out_message(masked)
    ):
        probe = masked
        for pat in _BENIGN_PROBE_PATTERNS:
            probe = pat.sub(" ", probe)

        has_addr_structure = bool(
            _LINE1_HINT_RE.search(masked)
            or _LEADING_HOUSE_RE.search(masked)
            or _ADDR_ANCHOR_RE.search(masked)
        )
        hard_addr_signal = bool(
            had_anchor or has_addr_structure or _HOUSE_UNIT_PROBE_RE.search(probe)
        )
        chunks = [c.strip() for c in probe.split(",") if c.strip()]
        has_locality_commas = (
            "," in probe
            and len(chunks) >= 2
            and all(len(c.split()) <= 4 for c in chunks)
            and not _LOCALITY_STOP_WORDS_RE.search(probe)
        )
        has_remaining_digits = any(ch.isdigit() for ch in probe)

        if hard_addr_signal or (
            (has_remaining_digits or has_locality_commas)
            and not _NON_ADDRESS_INTENT_RE.search(masked)
        ):
            masked = "[UNPARSED_ADDR]"
            had_unparsed_address = True

    return AddressParseResult(
        masked_text=masked,
        line1=line1,
        landmark=landmark,
        pincode=pincode,
        city=city,
        had_unparsed_address=had_unparsed_address,
        extracted_any=extracted_any,
    )


def rehydrate_text(masked_text: str, vault: dict[str, Any]) -> str:
    """Restore placeholders for customer-facing messages and guarantee zero literal [PLACEHOLDER]s."""
    out = masked_text
    mapping = (
        ("[NAME]", vault.get("name")),
        ("[ADDR_LINE1]", vault.get("new_line1")),
        ("[LANDMARK]", vault.get("new_landmark")),
        ("[PINCODE]", vault.get("new_pincode")),
        ("[ORIG_ADDR]", vault.get("orig_line1")),
    )
    for token, value in mapping:
        if isinstance(value, str) and value:
            cleaned_val = strip_placeholder_tokens(value) or ""
            if cleaned_val:
                out = out.replace(token, cleaned_val)
    # Generic noun fallback for missing address placeholders so LLM prose never degrades to "jaise, aur,".
    _missing_fallbacks = (
        ("[ADDR_LINE1]", "house/flat number"),
        ("[LANDMARK]", "nearby landmark"),
        ("[PINCODE]", "6-digit pincode"),
    )
    for token, fallback_label in _missing_fallbacks:
        if token in out:
            out = out.replace(token, fallback_label)
    # Final hard safety net: strip any remaining unhydrated [PLACEHOLDER] token,
    # deduplicate repeated adjacent landmark prepositions ("near near Shivaji Bus Stop"),
    # and collapse orphaned comma/punctuation runs (e.g. ": , , ." -> ".").
    out = _PLACEHOLDER_TOKENS_RE.sub("", out)
    out = _DUP_LANDMARK_PREP_RE.sub(r"\1", out)
    out = re.sub(r"(?:,\s*){2,}", ", ", out)
    out = re.sub(r"([:\-])\s*,\s*", r"\1 ", out)
    out = re.sub(r",\s*([.?!।])", r"\1", out)
    out = re.sub(r"([:\-])\s*([.?!।])", r"\2", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r" +([,.;!?])", r"\1", out)
    return out.strip()


def contains_raw_pii(text: str, vault: dict[str, Any]) -> bool:
    """Verify no known vault secret or Indian 10-digit phone number leaks raw in text."""
    if not text:
        return False
    lowered = text.casefold()

    for key in ("orig_line1", "new_line1", "new_landmark"):
        val = vault.get(key)
        if isinstance(val, str) and val.strip() and val.strip().casefold() in lowered:
            return True

    phone = vault.get("phone")
    if isinstance(phone, str) and phone.strip():
        if phone.strip().casefold() in lowered:
            return True
        digits = _DIGIT_ONLY_RE.sub("", phone)
        text_digits = _DIGIT_ONLY_RE.sub("", text)
        if len(digits) >= 10 and digits[-10:] in text_digits:
            return True

    return _has_detected_phone(text)
