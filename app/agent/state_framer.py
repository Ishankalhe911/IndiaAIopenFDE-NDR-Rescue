from __future__ import annotations

import re
from datetime import date
from typing import Any, Literal

ToneBucket = Literal["formal", "warm"]

_FORMAL_KEYWORDS = ("formal", "strict", "enterprise", "professional", "crisp")

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")
_HINGLISH_BOILERPLATE_RE = re.compile(
    r"\b(?:i\s+understand\s+your\s+concern|i\s+understand,\s*i\s+will\s+arrange|i\s+am\s+here\s+to\s+help)\b",
    re.IGNORECASE,
)

_DISALLOWED_PREFIX_RE = re.compile(
    r"(?:"
    r"\d"
    r"|[\[\]]"
    r"|\b(?:scheduled|schedule|confirmed|confirming|confirmation|confirm|updated|updating|"
    r"booked|reattempt|re-attempt|rto|link|"
    r"discount|refund|waive|waived|kar\s+diya|ho\s+gaya|aaj)\b"
    r"|हो\s*गया|कर\s*दिया|कन्फर्म|शेड्यूल|अपडेट|रिफंड|छूट|लिंक"
    r"|உறுதி|புதுப்பிக்க|ரத்து|தள்ளுபடி|இணைப்பு"
    r")",
    re.IGNORECASE,
)

# Lightweight tone wrappers layered over one shared factual core per (event, language).
_CONFIRM_CTA: dict[str, dict[ToneBucket, str]] = {
    "en": {
        "formal": "Kindly reply Yes to confirm, or No to make a change.",
        "warm": "Reply Yes to confirm, or let me know if you'd like any change!",
    },
    "hinglish": {
        "formal": "Kripya confirm karne ke liye 'Haan' reply karein, ya badlav ke liye batayein.",
        "warm": "Confirm karne ke liye bas 'Haan' reply kar dein, ya kuch badalna ho toh batayein!",
    },
    "hi": {
        "formal": "कृपया पुष्टि करने के लिए 'हाँ' उत्तर दें, या बदलाव के लिए सूचित करें।",
        "warm": "कन्फर्म करने के लिए बस 'हाँ' लिख दें, या कुछ बदलना हो तो बताएं!",
    },
    "ta": {
        "formal": "தயவுசெய்து உறுதிப்படுத்த 'ஆம்' எனப் பதிலளிக்கவும், அல்லது மாற்றம் இருந்தால் தெரிவிக்கவும்.",
        "warm": "உறுதி செய்ய 'ஆம்' என்று பதில் அனுப்புங்கள், மாற்றம் வேண்டுமென்றால் சொல்லுங்கள்!",
    },
}

_CONFIRM_LEAD: dict[str, dict[ToneBucket, str]] = {
    "en": {"formal": "Thank you for confirming.", "warm": "Thanks for confirming!"},
    "hinglish": {"formal": "Pushti karne ke liye dhanyavaad.", "warm": "Confirm karne ke liye shukriya!"},
    "hi": {"formal": "पुष्टि करने के लिए धन्यवाद।", "warm": "कन्फर्म करने के लिए शुक्रिया!"},
    "ta": {"formal": "உறுதிப்படுத்தியதற்கு நன்றி.", "warm": "உறுதி செய்ததற்கு மிக்க நன்றி!"},
}


def build_default_agent_state(
    *,
    tms_status: str = "NDR",
    ndr_open: bool = True,
    payment_link: str | None = None,
) -> dict[str, Any]:
    """Build the authoritative, strictly PII-free persisted agent_state schema."""
    return {
        "phase": "OPEN",
        "tms_status": tms_status,
        "ndr_open": ndr_open,
        "completed_actions": [],
        "pending_action": None,
        "last_turn_event": "OPENED",
        "payment_link": payment_link,
        "invalid_attempts": 0,
        "needs_human": False,
    }


def resolve_tone_bucket(tone: str | None) -> ToneBucket:
    """Map brands.yaml tone strings into lightweight 'formal' or 'warm' buckets."""
    lowered = (tone or "").casefold()
    if any(kw in lowered for kw in _FORMAL_KEYWORDS):
        return "formal"
    return "warm"


def sanitize_empathy_prefix(
    prefix: str | None,
    language: str | None = None,
) -> str:
    """Return a clean short acknowledgment or '' if unsafe, too long, wrong script, or claiming action."""
    if not prefix:
        return ""
    cleaned = re.sub(r"\s+", " ", prefix.strip())
    if not cleaned or len(cleaned) > 110:
        return ""
    if _DISALLOWED_PREFIX_RE.search(cleaned):
        return ""
    if language == "hi" and not _DEVANAGARI_RE.search(cleaned):
        return ""
    if language == "ta" and not _TAMIL_RE.search(cleaned):
        return ""
    if language == "en" and (_DEVANAGARI_RE.search(cleaned) or _TAMIL_RE.search(cleaned)):
        return ""
    if language == "hinglish" and (
        _DEVANAGARI_RE.search(cleaned)
        or _TAMIL_RE.search(cleaned)
        or _HINGLISH_BOILERPLATE_RE.search(cleaned)
    ):
        return ""
    return cleaned


def _format_dates(valid_dates: list[date]) -> str:
    if not valid_dates:
        return "the next available working day"
    return ", ".join(f"{d.isoformat()} ({d.strftime('%a')})" for d in valid_dates)


def _format_pending_address(pii_vault: dict[str, Any], city: str, pincode: str) -> str:
    line1 = str(pii_vault.get("new_line1") or "").strip()
    landmark = str(pii_vault.get("new_landmark") or "").strip()
    parts = [p for p in (line1, landmark, city, pincode) if p]
    return ", ".join(parts)


_GUARD_HANDOVER_RE = re.compile(
    r"(?:\b(?:watchman|guard|security|gate|neighbou?r|padosi)\b|चौकीदार|गार्ड|पड़ोसी|காவலாளி)",
    re.IGNORECASE,
)


def render_state_block(
    event: str,
    *,
    language: str,
    tone: str | None,
    brand: str,
    item_summary: str,
    cod_amount: int,
    pending_payload: dict[str, Any] | None = None,
    valid_dates: list[date] | None = None,
    pii_vault: dict[str, Any] | None = None,
    payment_link: str | None = None,
    ops_contact: str = "Dellivery Support at 1800-120-DELV or help@dellivery.example",
    orig_city: str = "",
    current_pincode: str = "",
    target_city: str = "",
    reason_detail: str = "",
    is_cod: bool = False,
) -> str:
    """Render deterministic, factual, tone-aligned reply blocks for hard state transitions."""
    lang = language if language in ("en", "hinglish", "hi", "ta") else "en"
    bucket = resolve_tone_bucket(tone)
    cta = _CONFIRM_CTA[lang][bucket]
    lead = _CONFIRM_LEAD[lang][bucket]
    payload = pending_payload or {}
    vault = pii_vault or {}
    dates_text = _format_dates(valid_dates or [])

    if event == "STAGED_REATTEMPT":
        dt = str(payload.get("date") or "")
        slot = str(payload.get("slot") or "")
        note = str(payload.get("note") or "").strip()
        note_sfx = f" (note: {note})" if note else ""
        cod_nudge = ""
        if is_cod and note and _GUARD_HANDOVER_RE.search(note):
            cod_nudge = {
                "en": f" Please ensure exact cash (₹{cod_amount}) is ready at handover, or let me know if you prefer an online UPI link first.",
                "hinglish": f" Kripya handover par exact cash (₹{cod_amount}) ready rakhein, ya pehle online UPI link le sakte hain.",
                "hi": f" कृपया हैंडओवर के लिए सटीक नकद (₹{cod_amount}) तैयार रखें, या पहले ऑनलाइन UPI लिंक चुन सकते हैं।",
                "ta": f" ஒப்படைப்பின் போது சரியான தொகையை (₹{cod_amount}) தயாராக வைக்கவும், அல்லது முதலில் ஆன்லைன் UPI லிங்க் பெறலாம்.",
            }[lang]
        core = {
            "en": f"Please confirm if we should schedule delivery of your {brand} order ({item_summary}) on {dt} during the {slot} slot{note_sfx}.",
            "hinglish": f"Kripya batayein kya hum aapke {brand} order ({item_summary}) ki delivery {dt} ko {slot} slot mein schedule karein{note_sfx}?",
            "hi": f"क्या हम आपके {brand} ऑर्डर ({item_summary}) की डिलीवरी {dt} को {slot} स्लॉट में शेड्यूल करें{note_sfx}?",
            "ta": f"உங்கள் {brand} ஆர்டரின் ({item_summary}) டெலிவரியை {dt} அன்று {slot} நேரத்தில் பதிவு செய்யலாமா{note_sfx}?",
        }[lang]
        return f"{core}{cod_nudge} {cta}"

    if event == "STAGED_ADDRESS_UPDATE":
        city = str(payload.get("city") or orig_city)
        pin = str(payload.get("pincode") or vault.get("new_pincode") or current_pincode)
        addr_str = _format_pending_address(vault, city, pin)
        core = {
            "en": f"Please confirm if we should save this updated address for your {brand} order: {addr_str}.",
            "hinglish": f"Kripya batayein kya hum aapke {brand} order ke liye yeh naya address save karein: {addr_str}?",
            "hi": f"क्या हम आपके {brand} ऑर्डर के लिए यह नया पता सेव करें: {addr_str}?",
            "ta": f"உங்கள் {brand} ஆர்டருக்காக இந்தப் புதிய முகவரியைச் சேமிக்கலாமா: {addr_str}?",
        }[lang]
        return f"{core} {cta}"

    if event == "STAGED_PREPAID":
        core = {
            "en": f"Please confirm if we should switch your {brand} COD order ({item_summary}, ₹{cod_amount}) to prepaid and generate a payment link.",
            "hinglish": f"Kripya batayein kya hum aapke {brand} COD order ({item_summary}, ₹{cod_amount}) ko prepaid mein switch karke payment link generate karein?",
            "hi": f"क्या हम आपके {brand} COD ऑर्डर ({item_summary}, ₹{cod_amount}) को प्रीपेड में बदलकर पेमेंट लिंक जनरेट करें?",
            "ta": f"உங்கள் {brand} COD ஆர்டரை ({item_summary}, ₹{cod_amount}) ப்ரீபெய்டாக மாற்றி பேமெண்ட் லிங்க் உருவாக்கலாமா?",
        }[lang]
        return f"{core} {cta}"

    if event == "STAGED_RTO":
        reason = str(payload.get("reason") or "customer_refused").casefold()
        is_not_ordered = "not_ordered" in reason or "not ordered" in reason
        override_en = " (or reply DELIVER if you still want it)" if is_not_ordered else ""
        override_hg = " (ya DELIVER likhein agar aapko chahiye)" if is_not_ordered else ""
        override_hi = " (या अगर आपको चाहिए तो DELIVER लिखें)" if is_not_ordered else ""
        override_ta = " (அல்லது வேண்டுமென்றால் DELIVER எனப் பதிலளிக்கவும்)" if is_not_ordered else ""
        core = {
            "en": f"Please confirm if we should cancel and return your {brand} order ({item_summary}) to the seller (RTO){override_en}.",
            "hinglish": f"Kripya batayein kya hum aapke {brand} order ({item_summary}) ko cancel karke seller ko return (RTO) kar dein{override_hg}?",
            "hi": f"क्या हम आपके {brand} ऑर्डर ({item_summary}) को कैंसल करके विक्रेता को वापस (RTO) भेज दें{override_hi}?",
            "ta": f"உங்கள் {brand} ஆர்டரை ({item_summary}) ரத்து செய்து விற்பனையாளருக்கு திருப்பி (RTO) அனுப்பலாமா{override_ta}?",
        }[lang]
        return f"{core} {cta}"

    if event == "COMMITTED_ADDRESS_OPEN":
        pin = str(payload.get("pincode") or vault.get("new_pincode") or current_pincode)
        core = {
            "en": (
                f"Your updated address and pincode {pin} are saved for your {brand} order. "
                f"Delivery is NOT yet scheduled — please choose a valid date ({dates_text}) and slot (morning/afternoon/evening) for re-delivery."
            ),
            "hinglish": (
                f"Aapke {brand} order ka naya address aur pincode {pin} save ho gaya hai. "
                f"Delivery ABHI schedule nahi hui hai — kripya re-delivery ke liye ek valid date ({dates_text}) aur slot (morning/afternoon/evening) batayein."
            ),
            "hi": (
                f"आपके {brand} ऑर्डर का नया पता और पिनकोड {pin} सेव हो गया है। "
                f"डिलीवरी अभी शेड्यूल नहीं हुई है — कृपया री-डिलीवरी के लिए मान्य तारीख ({dates_text}) और स्लॉट (सुबह/दोपहर/शाम) चुनें।"
            ),
            "ta": (
                f"உங்கள் {brand} ஆர்டருக்கான புதிய முகவரி மற்றும் பின்கோடு {pin} சேமிக்கப்பட்டது. "
                f"டெலிவரி இன்னும் பதிவு செய்யப்படவில்லை — மறு டெலிவரிக்குச் செல்லுபடியாகும் தேதி ({dates_text}) மற்றும் நேரம் (காலை/மதியம்/மாலை) தெரிவிக்கவும்."
            ),
        }[lang]
        return f"{lead} {core}"

    if event == "COMMITTED_REATTEMPT":
        dt = str(payload.get("date") or "")
        slot = str(payload.get("slot") or "")
        core = {
            "en": f"Your {brand} order ({item_summary}) re-attempt delivery is scheduled for {dt} ({slot}).",
            "hinglish": f"Aapke {brand} order ({item_summary}) ki re-attempt delivery {dt} ({slot}) ke liye schedule ho gayi hai.",
            "hi": f"आपके {brand} ऑर्डर ({item_summary}) की री-अटेम्प्ट डिलीवरी {dt} ({slot}) के लिए शेड्यूल हो गई है।",
            "ta": f"உங்கள் {brand} ஆர்டரின் ({item_summary}) மறு டெலிவரி {dt} ({slot}) அன்று பதிவு செய்யப்பட்டுள்ளது.",
        }[lang]
        return f"{lead} {core}"

    if event == "COMMITTED_PREPAID":
        link_str = payment_link or ""
        core = {
            "en": f"Your {brand} order ({item_summary}, ₹{cod_amount}) has been switched to prepaid. Complete payment here: {link_str}".strip(),
            "hinglish": f"Aapka {brand} order ({item_summary}, ₹{cod_amount}) prepaid mein switch ho gaya hai. Payment link: {link_str}".strip(),
            "hi": f"आपका {brand} ऑर्डर ({item_summary}, ₹{cod_amount}) प्रीपेड में बदल दिया गया है। पेमेंट लिंक: {link_str}".strip(),
            "ta": f"உங்கள் {brand} ஆர்டர் ({item_summary}, ₹{cod_amount}) ப்ரீபெய்டாக மாற்றப்பட்டது. பேமெண்ட் லிங்க்: {link_str}".strip(),
        }[lang]
        return f"{lead} {core}"

    if event == "COMMITTED_RTO":
        core = {
            "en": f"Return to origin (RTO) has been confirmed for your {brand} order ({item_summary}). No further delivery attempts will be made.",
            "hinglish": f"Aapke {brand} order ({item_summary}) ka return (RTO) confirm ho gaya hai. Ab koi delivery attempt nahi hoga.",
            "hi": f"आपके {brand} ऑर्डर ({item_summary}) की वापसी (RTO) कन्फर्म हो गई है। अब आगे कोई डिलीवरी कोशिश नहीं होगी।",
            "ta": f"உங்கள் {brand} ஆர்டரின் ({item_summary}) திருப்பி அனுப்புதல் (RTO) உறுதி செய்யப்பட்டது. இனி டெலிவரி முயற்சிகள் நடைபெறாது.",
        }[lang]
        return f"{lead} {core}"

    if event == "RETRY_CAP_ESCALATED":
        return {
            "en": f"I've reached the maximum retry attempts and have notified a human operations agent to assist you with your {brand} order. You can also reach {ops_contact}.",
            "hinglish": f"Maximum retry limit poori ho gayi hai, isliye maine aapke {brand} order ke liye human ops agent ko notify kar diya hai. Aap {ops_contact} par bhi sampark kar sakte hain.",
            "hi": f"अधिकतम कोशिशें पूरी हो चुकी हैं, इसलिए मैंने आपके {brand} ऑर्डर के लिए ऑपरेशंस टीम को सूचित कर दिया है। आप {ops_contact} पर भी संपर्क कर सकते हैं।",
            "ta": f"அதிகபட்ச முயற்சிகள் முடிந்ததால், உங்கள் {brand} ஆர்டருக்கு உதவ எங்கள் குழுவினருக்குத் தகவல் தெரிவிக்கப்பட்டுள்ளது. {ops_contact} ஐயும் தொடர்பு கொள்ளலாம்.",
        }[lang]

    if event == "TMS_ERROR_ESCALATED":
        return {
            "en": f"We could not complete your request right now due to a temporary courier system issue. Our operations team has been notified and will follow up shortly ({ops_contact}).",
            "hinglish": f"Abhi courier system mein temporary problem ki wajah se aapka request complete nahi ho saka. Humari operations team ko notify kar diya hai, woh jald hi sampark karegi ({ops_contact}).",
            "hi": f"कूरियर सिस्टम में अस्थायी समस्या के कारण आपका अनुरोध अभी पूरा नहीं हो सका। हमारी ऑपरेशंस टीम को सूचित कर दिया गया है, वे जल्द संपर्क करेंगे ({ops_contact})।",
            "ta": f"கூரியர் அமைப்பில் தற்காலிகச் சிக்கல் காரணமாக உங்கள் கோரிக்கையை இப்போது முடிக்க முடியவில்லை. எங்கள் குழுவினருக்குத் தகவல் தெரிவிக்கப்பட்டுள்ளது ({ops_contact}).",
        }[lang]

    if event == "CROSS_CITY_BLOCKED":
        dest = target_city or current_pincode
        route_txt = f" ({orig_city} to {dest})" if orig_city and dest else ""
        return {
            "en": f"Cross-city address changes{route_txt} cannot be processed automatically for your {brand} order. I've escalated this to our operations team for manual review ({ops_contact}).",
            "hinglish": f"Cross-city address change{route_txt} aapke {brand} order ke liye automatically process nahi ho sakta. Maine ise operations team ko escalate kar diya hai ({ops_contact}).",
            "hi": f"आपके {brand} ऑर्डर के लिए शहर बदलने (cross-city){route_txt} का पता बदलाव स्वचालित रूप से नहीं किया जा सकता। मैंने इसे ऑपरेशंस टीम को भेज दिया है ({ops_contact})।",
            "ta": f"உங்கள் {brand} ஆர்டருக்கு நகர மாற்றம் (cross-city){route_txt} தானாகச் செய்ய முடியாது. இதனை எங்கள் குழுவினருக்கு அனுப்பியுள்ளேன் ({ops_contact}).",
        }[lang]

    return reason_detail


def stitch_framed_reply(
    empathy_prefix: str | None,
    state_block: str,
    *,
    allow_prefix: bool = True,
    language: str | None = None,
) -> str:
    """Safely combine a guarded 1-sentence LLM empathy prefix with a factual state block."""
    if not allow_prefix:
        return state_block.strip()
    safe_prefix = sanitize_empathy_prefix(empathy_prefix, language=language)
    if not safe_prefix:
        return state_block.strip()
    return f"{safe_prefix} {state_block.strip()}".strip()
