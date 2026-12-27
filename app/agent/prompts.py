from __future__ import annotations

import json
from datetime import date
from typing import Any

from app.config.brands import BrandPolicy
from app.db.models import Message, Shipment

SUPPORTED_LANGUAGES: frozenset[str] = frozenset({"en", "hinglish", "hi", "ta"})


def resolve_opening_language(
    preferred_language: str | None,
    brand_policy: BrandPolicy,
) -> str:
    """Use shipment preferred_language if valid, else brand default_language, else 'en'."""
    if preferred_language and preferred_language.strip().lower() in SUPPORTED_LANGUAGES:
        return preferred_language.strip().lower()
    if brand_policy.default_language and brand_policy.default_language.strip().lower() in SUPPORTED_LANGUAGES:
        return brand_policy.default_language.strip().lower()
    return "en"


def _format_dates_for_prompt(valid_dates: list[date]) -> str:
    if not valid_dates:
        return "none"
    return ", ".join(f"{d.isoformat()} ({d.strftime('%A')})" for d in valid_dates)


def _summarize_items(items: list[dict[str, Any]] | None) -> str:
    if not items:
        return "your order"
    parts = [str(it.get("name") or it.get("sku") or "item") for it in items[:2]]
    return ", ".join(parts)


def build_opening_message(
    shipment: Shipment,
    brand_policy: BrandPolicy,
    valid_dates: list[date],
    language: str,
) -> str:
    """Build a deterministic, PII-masked Turn-0 opener using [NAME] placeholder."""
    lang = language if language in SUPPORTED_LANGUAGES else "en"
    brand = brand_policy.display_name
    item_summary = _summarize_items(shipment.items_json)
    dates_text = _format_dates_for_prompt(valid_dates)
    remark_lc = (shipment.courier_remark or "").casefold()
    cod = shipment.cod_amount
    reason = shipment.reason_code

    if reason == "CUSTOMER_NOT_REACHABLE":
        guard_en = " You can also ask us to leave it with a watchman or neighbour." if brand_policy.allow_neighbor_delivery else ""
        guard_hg = " Aap watchman ya neighbour ko dene ke liye bhi keh sakte hain." if brand_policy.allow_neighbor_delivery else ""
        guard_hi = " आप चाहें तो वॉचमैन या पड़ोसी के पास देने के लिए भी कह सकते हैं।" if brand_policy.allow_neighbor_delivery else ""
        guard_ta = " விரும்பினால் காவலாளி அல்லது அண்டை வீட்டாரிடம் கொடுக்கச் சொல்லலாம்." if brand_policy.allow_neighbor_delivery else ""
        return {
            "en": (
                f"Hi [NAME], we missed you on attempt #{shipment.attempt_no} for your {brand} order ({item_summary}). "
                f"Please share a preferred delivery date ({dates_text}) and slot (morning/afternoon/evening).{guard_en}"
            ),
            "hinglish": (
                f"Hi [NAME], aapke {brand} order ({item_summary}) ki delivery attempt #{shipment.attempt_no} miss ho gayi. "
                f"Kripya apni preferred date ({dates_text}) aur slot (morning/afternoon/evening) batayein.{guard_hg}"
            ),
            "hi": (
                f"नमस्ते [NAME], आपके {brand} ऑर्डर ({item_summary}) की डिलीवरी कोशिश #{shipment.attempt_no} पूरी नहीं हो सकी। "
                f"कृपया अपनी पसंदीदा तारीख ({dates_text}) और स्लॉट (सुबह/दोपहर/शाम) बताएं।{guard_hi}"
            ),
            "ta": (
                f"வணக்கம் [NAME], உங்கள் {brand} ஆர்டருக்கான ({item_summary}) டெலிவரி முயற்சி #{shipment.attempt_no} நடைபெறவில்லை. "
                f"தயவுசெய்து உங்களுக்கு வசதியான தேதி ({dates_text}) மற்றும் நேரம் (காலை/மதியம்/மாலை) தெரிவிக்கவும்.{guard_ta}"
            ),
        }[lang]

    if reason == "ADDRESS_ISSUE":
        if "pincode" in remark_lc or "pin" in remark_lc:
            hint_en, hint_hg, hint_hi, hint_ta = (
                "The courier flagged a pincode mismatch. ",
                "Courier ne pincode mismatch flag kiya hai. ",
                "कूरियर ने पिनकोड में गड़बड़ी बताई है। ",
                "கூரியர் பின்கோடு பொருந்தவில்லை எனத் தெரிவித்துள்ளது. ",
            )
        elif "landmark" in remark_lc:
            hint_en, hint_hg, hint_hi, hint_ta = (
                "A nearby landmark was missing. ",
                "Nearby landmark missing tha. ",
                "पास का लैंडमार्क नहीं दिया गया था। ",
                "அருகிலுள்ள அடையாள இடம் (landmark) இல்லை. ",
            )
        elif "house" in remark_lc or "flat" in remark_lc or "door" in remark_lc:
            hint_en, hint_hg, hint_hi, hint_ta = (
                "The house/flat number was missing. ",
                "House/flat number missing tha. ",
                "मकान/फ्लैट नंबर अधूरा था। ",
                "வீடு/பிளாட் எண் விடுபட்டிருந்தது. ",
            )
        else:
            hint_en = hint_hg = hint_hi = hint_ta = ""
        return {
            "en": (
                f"Hi [NAME], we couldn't deliver your {brand} order ({item_summary}) due to an address issue. "
                f"{hint_en}Please share your house/flat number, a nearby landmark, and the 6-digit pincode."
            ),
            "hinglish": (
                f"Hi [NAME], address issue ki wajah se aapka {brand} order ({item_summary}) deliver nahi ho paya. "
                f"{hint_hg}Kripya apna house/flat number, landmark aur 6-digit pincode bhejein."
            ),
            "hi": (
                f"नमस्ते [NAME], पते की समस्या के कारण आपका {brand} ऑर्डर ({item_summary}) डिलीवर नहीं हो पाया। "
                f"{hint_hi}कृपया अपना मकान/फ्लैट नंबर, पास का लैंडमार्क और 6 अंकों का पिनकोड बताएं।"
            ),
            "ta": (
                f"வணக்கம் [NAME], முகவரிச் சிக்கலால் உங்கள் {brand} ஆர்டர் ({item_summary}) டெலிவரி செய்ய முடியவில்லை. "
                f"{hint_ta}தயவுசெய்து உங்கள் வீடு/பிளாட் எண், அருகிலுள்ள அடையாள இடம் மற்றும் 6 இலக்க பின்கோடை அனுப்பவும்."
            ),
        }[lang]

    if reason == "COD_NOT_READY":
        return {
            "en": (
                f"Hi [NAME], your {brand} COD order ({item_summary}) of ₹{cod} couldn't be completed as cash wasn't ready. "
                f"Would you like a secure online prepaid payment link, or should we reschedule when cash is ready ({dates_text})?"
            ),
            "hinglish": (
                f"Hi [NAME], aapke {brand} COD order ({item_summary}) ₹{cod} ki delivery nahi ho saki kyunki cash ready nahi tha. "
                f"Kya main online prepaid payment link bhej doon, ya jab cash ready ho tab reschedule karein ({dates_text})?"
            ),
            "hi": (
                f"नमस्ते [NAME], नकद तैयार न होने के कारण आपका {brand} COD ऑर्डर ({item_summary}) ₹{cod} डिलीवर नहीं हो सका। "
                f"क्या आप ऑनलाइन प्रीपेड पेमेंट लिंक चाहेंगे, या नकद तैयार होने पर डिलीवरी रीशेड्यूल करें ({dates_text})?"
            ),
            "ta": (
                f"வணக்கம் [NAME], பணம் தயாராக இல்லாததால் உங்கள் {brand} COD ஆர்டர் ({item_summary}) ₹{cod} டெலிவரி செய்யப்படவில்லை. "
                f"ஆன்லைன் ப்ரீபெய்ட் பேமெண்ட் லிங்க் அனுப்பவா, அல்லது பணம் தயாராகும் போது மறு டெலிவரி செய்யவா ({dates_text})?"
            ),
        }[lang]

    if reason == "FUTURE_DELIVERY_REQUESTED":
        guard_en = " Or let us know if we may leave it with a neighbour/guard." if brand_policy.allow_neighbor_delivery else ""
        guard_hg = " Ya neighbour/guard ke paas dene ke liye bata dein." if brand_policy.allow_neighbor_delivery else ""
        guard_hi = " या चाहें तो पड़ोसी/गार्ड के पास देने के लिए बताएं।" if brand_policy.allow_neighbor_delivery else ""
        guard_ta = " அல்லது அண்டை வீட்டார்/காவலாளியிடம் கொடுக்கச் சொல்லலாம்." if brand_policy.allow_neighbor_delivery else ""
        return {
            "en": (
                f"Hi [NAME], regarding your {brand} order ({item_summary}), we can deliver on any of these upcoming dates (excluding Sunday): {dates_text}. "
                f"Which date and slot (morning/afternoon/evening) works best?{guard_en}"
            ),
            "hinglish": (
                f"Hi [NAME], aapke {brand} order ({item_summary}) ke liye hum in dates par (Sunday chhodkar) deliver kar sakte hain: {dates_text}. "
                f"Kaunsi date aur slot (morning/afternoon/evening) theek rahega?{guard_hg}"
            ),
            "hi": (
                f"नमस्ते [NAME], आपके {brand} ऑर्डर ({item_summary}) के लिए हम इन तारीखों पर (रविवार छोड़कर) डिलीवरी कर सकते हैं: {dates_text}। "
                f"कौन-सी तारीख और स्लॉट (सुबह/दोपहर/शाम) ठीक रहेगा?{guard_hi}"
            ),
            "ta": (
                f"வணக்கம் [NAME], உங்கள் {brand} ஆர்டரை ({item_summary}) ஞாயிற்றுக்கிழமை தவிர இந்தத் தேதிகளில் டெலிவரி செய்யலாம்: {dates_text}. "
                f"எந்தத் தேதியும் நேரமும் (காலை/மதியம்/மாலை) வசதியானது?{guard_ta}"
            ),
        }[lang]

    # CUSTOMER_REFUSED
    not_ordered = "not ordered" in remark_lc or "didn't order" in remark_lc or "did not order" in remark_lc
    if not_ordered:
        return {
            "en": (
                f"Hi [NAME], our courier noted you did not order this {brand} parcel ({item_summary}). "
                f"Should we cancel and return it (RTO), or reply DELIVER if you still want it?"
            ),
            "hinglish": (
                f"Hi [NAME], courier ne note kiya ki aapne yeh {brand} order ({item_summary}) order nahi kiya tha. "
                f"Kya hum ise cancel karke return (RTO) kar dein, ya DELIVER likhein agar aapko chahiye?"
            ),
            "hi": (
                f"नमस्ते [NAME], कूरियर के अनुसार आपने यह {brand} ऑर्डर ({item_summary}) नहीं किया था। "
                f"क्या हम इसे कैंसल करके वापस (RTO) भेज दें, या अगर आप चाहते हैं तो DELIVER लिखें?"
            ),
            "ta": (
                f"வணக்கம் [NAME], இந்த {brand} ஆர்டரை ({item_summary}) நீங்கள் ஆர்டர் செய்யவில்லை எனக் கூரியர் குறிப்பிட்டுள்ளது. "
                f"இதை ரத்து செய்து திருப்பி (RTO) அனுப்பவா, அல்லது வேண்டுமென்றால் DELIVER எனப் பதிலளிக்கவும்?"
            ),
        }[lang]

    return {
        "en": (
            f"Hi [NAME], our courier noted your {brand} order ({item_summary}) was refused. "
            f"Would you like us to return it to the seller (RTO), or would you prefer to reschedule delivery ({dates_text})?"
        ),
        "hinglish": (
            f"Hi [NAME], courier ke mutabik aapka {brand} order ({item_summary}) refuse hua hai. "
            f"Kya hum ise return (RTO) kar dein, ya aap delivery reschedule karna chahte hain ({dates_text})?"
        ),
        "hi": (
            f"नमस्ते [NAME], कूरियर के अनुसार आपका {brand} ऑर्डर ({item_summary}) मना किया गया था। "
            f"क्या हम इसे वापस (RTO) भेज दें, या डिलीवरी रीशेड्यूल करें ({dates_text})?"
        ),
        "ta": (
            f"வணக்கம் [NAME], உங்கள் {brand} ஆர்டர் ({item_summary}) மறுக்கப்பட்டதாகக் கூரியர் தெரிவித்துள்ளது. "
            f"இதைத் திருப்பி (RTO) அனுப்பவா, அல்லது மறு டெலிவரி செய்யவா ({dates_text})?"
        ),
    }[lang]


def build_system_prompt(
    *,
    brand_policy: BrandPolicy,
    shipment: Shipment,
    valid_dates: list[date],
    today_ist: date | None = None,
) -> str:
    """Build strictly PII-free system instructions for Gemini."""
    allowed = ", ".join(brand_policy.allowed_actions)
    dates_text = _format_dates_for_prompt(valid_dates)
    items_summary = _summarize_items(shipment.items_json)
    today_line = ""
    anchor = today_ist or (valid_dates[0] if valid_dates else None)
    if anchor is not None:
        today_line = (
            f"- Today in IST (day_offset=0): {anchor.isoformat()} ({anchor.strftime('%A')}). "
            f"Use day_offset=0 for today/aaj/आज/இன்று, day_offset=1 for tomorrow/kal/कल/நாளை, "
            f"day_offset=2 for day after tomorrow/parso/परसों/நாளை மறுநாள் (leave date_iso null for relative words).\n"
        )

    return (
        f"You are {brand_policy.brand_signature}, helping a customer resolve a failed delivery "
        f"for {brand_policy.display_name}. Tone: {brand_policy.tone}.\n\n"
        f"NON-PII SHIPMENT CONTEXT:\n"
        f"- Reason code: {shipment.reason_code}\n"
        f"- Courier remark: {shipment.courier_remark or 'none'}\n"
        f"- Attempt #: {shipment.attempt_no}\n"
        f"- Payment mode: {shipment.payment_mode} | COD amount: ₹{shipment.cod_amount}\n"
        f"- Items: {items_summary}\n"
        f"- Original city: {shipment.orig_city} | Current pincode: {shipment.current_pincode}\n"
        f"- Allowed brand actions: {allowed}\n"
        f"- Ops contact: {brand_policy.ops_contact}\n"
        f"{today_line}"
        f"- Valid IST re-attempt dates (excluding Sunday): {dates_text}\n"
        f"- Max re-attempt window: today to +{brand_policy.max_reattempt_days} days IST\n\n"
        f"STRICT RULES:\n"
        f"1. Always mirror the customer's language/script: hi=Devanagari Hindi, ta=Tamil script, "
        f"hinglish=Romanized Hindi-English, en=English.\n"
        f"2. Keep placeholders [NAME], [ADDR_LINE1], [LANDMARK], [PINCODE], [ORIG_ADDR] VERBATIM. "
        f"Never invent addresses, landmarks, pincodes, or phone numbers.\n"
        f"3. Single-track confirmation rule: when ready to commit (reattempt, address_update, prepaid, rto), "
        f"summarize the exact details and end with ONE clear yes/no confirmation question matching that pending action. "
        f"When reason is 'not ordered', confirm RTO clearly with an override hint such as '(or reply DELIVER if you want it)' "
        f"so a simple 'Yes, correct' / 'Haan sahi hai' / 'ஆம், சரி' unambiguously confirms RTO.\n"
        f"4. Abuse (close_politely): apologize calmly, include {brand_policy.ops_contact}, close politely, "
        f"and do NOT schedule or cancel anything.\n"
        f"5. Discount/refund/cashback/free-delivery demand (no_promise): politely decline — never promise any "
        f"discount, refund, waiver, coupon, or free delivery — and explicitly offer the two valid options: "
        f"re-attempt delivery or return (RTO).\n"
        f"6. Off-topic (redirect): briefly state you can only assist with this delivery and steer back.\n"
        f"7. Invalid date (Sunday or beyond +{brand_policy.max_reattempt_days} days) or invalid/unserviceable pincode: "
        f"explain the exact constraint clearly and ask for a valid date/slot (or neighbor/guard drop if allowed) "
        f"or valid 6-digit pincode without wiping previously shared address details.\n"
        f"8. Set confirms_pending=true ONLY when the customer clearly confirms the currently pending_action. "
        f"Set wants_pivot=true ONLY when the customer switches to a different action.\n"
        f"9. Always populate empathy_prefix with at most 1 short natural acknowledgment sentence "
        f"(<=100 chars) in the customer's language matching {brand_policy.display_name}'s tone ({brand_policy.tone}) "
        f"— reacting warmly/politely to apology, pivot, or thanks. NEVER put dates, slots, addresses, "
        f"payment links, digits, [PLACEHOLDER] tokens, or status/booking verbs (scheduled/confirmed/updated/"
        f"booked/reattempt/rto/link/discount/refund/waive/kar diya/ho gaya/aaj) in empathy_prefix.\n"
        f"10. Logistics boundary: as a courier assistant, you CANNOT change product size/colour/SKU, "
        f"approve exchanges, grant discounts/waivers, or promise open-box delivery — state clearly that only "
        f"the brand handles product changes, and ask whether to deliver the existing order as-is or cancel/RTO."
    )


def build_user_prompt(
    *,
    pending_action: str | None,
    pending_payload: dict[str, Any] | None,
    collected_slots: dict[str, Any],
    committed_actions: list[str],
    pii_vault: dict[str, Any],
    history_messages: list[Message],
    current_masked_message: str,
    agent_state: dict[str, Any] | None = None,
) -> str:
    """Build strictly PII-free turn state and masked conversation history."""
    vault_flags = {
        "has_new_line1": bool(pii_vault.get("new_line1")),
        "has_new_landmark": bool(pii_vault.get("new_landmark")),
        "pincode_status": collected_slots.get("pincode_status"),
    }
    history_lines = [
        f"{m.sender}: {m.masked_text}"
        for m in history_messages[-8:]
    ]
    state = {
        "pending_action": pending_action,
        "pending_payload": pending_payload,
        "collected_slots": {
            k: v
            for k, v in collected_slots.items()
            if k in {"pincode_status", "verified_pincode", "city", "date", "slot"}
        },
        "committed_actions": committed_actions,
        "vault_flags": vault_flags,
    }
    auth_block = (
        f"AUTHORITATIVE BACKEND STATE: {json.dumps(agent_state, ensure_ascii=False)}\n"
        if agent_state is not None
        else ""
    )
    return (
        f"{auth_block}"
        f"STATE: {json.dumps(state, ensure_ascii=False)}\n"
        f"RECENT HISTORY:\n" + "\n".join(history_lines) + "\n\n"
        f"CURRENT CUSTOMER MESSAGE (masked): {current_masked_message}"
    )
