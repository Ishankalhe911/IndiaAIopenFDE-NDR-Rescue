from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agent.llm_gemini import LlmClient
from app.agent.prompts import (
    build_opening_message,
    build_system_prompt,
    build_user_prompt,
    resolve_opening_language,
)
from app.agent.state_framer import (
    build_default_agent_state,
    render_state_block,
    stitch_framed_reply,
)
from app.agent.validators import (
    detect_explicit_invalid_date,
    extract_unique_slot,
    get_ist_today,
    get_valid_reattempt_dates,
    normalize_slot,
    resolve_reattempt_date,
    validate_pincode_format,
)
from app.config.brands import BrandPolicy, get_brand_policy
from app.db.models import Conversation, Shipment, ensure_utc, utcnow
from app.db.repository import (
    _get_conv_lock,
    create_conversation,
    get_latest_conversation_by_awb,
    get_shipment,
    list_messages,
    list_timeline_events,
    locked_conversation,
    record_timeline_event,
    upsert_shipment_if_new,
)
from app.safety.opt_out import is_opt_out_message
from app.safety.output_guard import (
    append_ops_contact_if_missing,
    enforce_no_promise,
    enforce_open_turn_no_claim,
)
from app.safety.pii_guard import (
    contains_raw_pii,
    init_pii_vault,
    is_cross_city_change,
    mask_known_pii,
    parse_and_mask_turn,
    rehydrate_text,
)
from app.settings import Settings
from app.tms.client import TmsClient
from app.tms.ingestion import ingest_ndr_payload
from app.tms.schemas import TmsTransientError, TmsValidationError

logger = logging.getLogger(__name__)

NowFn = Callable[[], datetime]

_WRITE_ACTIONS = frozenset({"reattempt", "address_update", "prepaid", "rto"})

_META_NOTE_RE = re.compile(
    r"^(?:(?:customer|user)\s+(?:requested|wants|asked|prefers|confirmed)|re-?delivery\s+for\b)",
    re.IGNORECASE,
)

_PHANTOM_CONFIRM_RE = re.compile(
    r"(?:\breply\s+yes\b|\byes\s*/\s*no\b|\byes\s+or\s+no\b|\bhaan\s+ya\s+na\b|"
    r"\bkya\s+aap\s+isse\s+confirm\b|\bdetails\s+bilkul\s+sahi\s+hain\b|"
    r"\bconfirm\s+karne\s+ke\s+liye\b|\bnote\s+kar\s+liya\s+hai\b|"
    r"\bschedule\s+kiya\s+ja\s+raha\s+hai\b|\bupdate\s+karne\s+ja\s+rahe\s+hain\b)",
    re.IGNORECASE,
)

_CLARIFY_MISSING_INPUT_MSG: dict[str, str] = {
    "en": (
        "Could you please share the exact option you prefer — a valid delivery date and slot "
        "(morning/afternoon/evening), your complete address with a 6-digit pincode, an online UPI "
        "prepaid link, or cancelling/returning (RTO)?"
    ),
    "hinglish": (
        "Kripya apni exact preference batayein — valid delivery date aur slot "
        "(morning/afternoon/evening), poora address aur 6-digit pincode, online UPI prepaid link, "
        "ya cancel/return (RTO)?"
    ),
    "hi": (
        "कृपया अपनी सटीक पसंद बताएं — मान्य डिलीवरी तारीख और स्लॉट (सुबह/दोपहर/शाम), "
        "पूरा पता और 6 अंकों का पिनकोड, ऑनलाइन UPI प्रीपेड लिंक, या कैंसल/रिटर्न (RTO)?"
    ),
    "ta": (
        "தயவுசெய்து உங்களுக்கு விருப்பமான தேர்வைப் பகிரவும் — செல்லுபடியாகும் தேதி மற்றும் நேரம் "
        "(காலை/மதியம்/மாலை), 6 இலக்க பின்கோடுடன் முழு முகவரி, ஆன்லைன் UPI லிங்க், அல்லது ரத்து/RTO?"
    ),
}

_POLITE_HUMAN_REQ_RE = re.compile(
    r"(?:\b(?:talk\s+to\s+(?:an?\s+)?(?:human|agent|representative|executive|person|someone)|"
    r"human\s+(?:agent|support|ops|representative)|customer\s+care|"
    r"agent\s+se\s+baat|insaan\s+se\s+baat|executive\s+se\s+baat|"
    r"call\s+(?:me|karo)|connect\s+(?:me\s+)?to\s+(?:an?\s+)?agent)\b"
    r"|कस्टमर\s*केयर|एजेंट\s*से\s*बात|மனித|ஏஜென்ட்)",
    re.IGNORECASE,
)

_ABUSE_TOKENS_RE = re.compile(
    r"(?:\b(?:idiot|idiots|stupid|useless|bastard|fuck|fucking|shit|scam|scammer|fraud|"
    r"bewakoof|gadha|bakwas|faltu|chutiya|harami|waste|wasting|hell|damn|bitch|"
    r"asshole|moron|thief|chor|nonsense|pathetic)\b"
    r"|मुर्ख|मूर्ख|बेवकूफ|धोखा|பயனற்ற|முட்டாள்)",
    re.IGNORECASE,
)

_ALREADY_PREPAID_MSG: dict[str, str] = {
    "en": "Your order is already prepaid, so no payment mode switch is needed.{link_sfx}",
    "hinglish": "Aapka order pehle se prepaid hai, isliye payment mode badalne ki zaroorat nahi hai.{link_sfx}",
    "hi": "आपका ऑर्डर पहले से प्रीपेड है, इसलिए पेमेंट मोड बदलने की आवश्यकता नहीं है।{link_sfx}",
    "ta": "உங்கள் ஆர்டர் ஏற்கனவே ப்ரீபெய்டு ஆகும்; எனவே மாற்றம் தேவையில்லை.{link_sfx}",
}

_RESOLVED_ACK_RE = re.compile(
    r"^\s*(?:yes|yes,?\s*correct|correct|ok|okay|thanks|thank\s+you|haan|haan\s+sahi\s+hai|"
    r"shukriya|dhanyavaad|हाँ,?\s*सही\s*है|धन्यवाद|ஆம்,?\s*சரி|நன்றி)[\s.!?,।]*$",
    re.IGNORECASE,
)

# Negation/correction prefix followed by more text MUST NEVER confirm a pending draft.
_NEGATION_PREFIX_RE = re.compile(
    r"^\s*(?:no|nahi|na|nope|not|galat|wrong)\b(?:\s+|[,;:\-]+\s*)\S",
    re.IGNORECASE,
)
_POLITE_NO_CONFIRM_RE = re.compile(
    r"^\s*no\s+(?:problem|problems|worries|worry|issue|issues|"
    r"change(?:s)?\s+(?:needed|required)|"
    r"change(?:s)?\s*[,;.]\s*(?:yes|haan|ok|okay|confirm|go\s+ahead|proceed))\b",
    re.IGNORECASE,
)

_BARE_PIN_FILLER_WORDS = frozenset(
    {
        "sorry", "maaf", "kijiye", "this", "is", "the", "one", "my", "new",
        "correct", "right", "pin", "code", "pincode", "try", "use", "it",
        "its", "hai", "ye", "yeh", "mera", "sahi", "wala", "please", "pls",
        "ok", "okay", "oh", "wait", "actually", "here", "you", "go", "only",
        "for", "that", "number", "no", "not", "instead", "take", "check",
        "पिन", "पिनकोड", "कोड", "है", "सही", "मेरा", "यह", "माफ़", "माफ", "कीजिए",
        "மன்னிக்கவும்", "பின்கோடு", "பின்", "கோடு", "சரி", "இது", "புதிய",
    }
)
_NON_WORD_UNICODE_RE = re.compile(r"[^\w\u0900-\u097F\u0B80-\u0BFF]+")


def _is_bare_pincode_reply(text: str, pincode: str) -> bool:
    """Return True when a turn contains only a pincode plus short conversational filler."""
    stripped = re.sub(rf"(?<!\d){re.escape(pincode)}(?!\d)", " ", text.casefold(), count=1)
    tokens = [t for t in _NON_WORD_UNICODE_RE.sub(" ", stripped).split() if t]
    return len(tokens) <= 8 and all(t in _BARE_PIN_FILLER_WORDS for t in tokens)

_OPT_OUT_ACK: dict[str, str] = {
    "en": "You have been unsubscribed from delivery messages for this order. You won't receive any more messages from us.",
    "hinglish": "Aapko is order ke messages se unsubscribe kar diya gaya hai. Ab aapko humari taraf se aur messages nahi aayenge.",
    "hi": "आपको इस ऑर्डर के मैसेज से अनसब्सक्राइब कर दिया गया है। अब आपको हमारी ओर से कोई और मैसेज नहीं आएगा।",
    "ta": "இந்த ஆர்டருக்கான செய்திகளிலிருந்து நீங்கள் நீக்கப்பட்டுள்ளீர்கள். இனி எங்களிடமிருந்து செய்திகள் வராது.",
}

_CLOSED_ABUSIVE_MSG: dict[str, str] = {
    "en": "This chat has been closed. For further assistance, please contact {ops}.",
    "hinglish": "Yeh chat band ki ja chuki hai. Madad ke liye kripya {ops} se sampark karein.",
    "hi": "यह चैट बंद कर दी गई है। आगे सहायता के लिए कृपया {ops} से संपर्क करें।",
    "ta": "இந்த உரையாடல் மூடப்பட்டுள்ளது. மேலும் உதவிக்கு {ops} ஐத் தொடர்பு கொள்ளவும்.",
}

_ALREADY_RESOLVED_MSG: dict[str, str] = {
    "en": "Your request ({outcome}) is already confirmed for this order. Thank you!",
    "hinglish": "Aapka request ({outcome}) is order ke liye pehle hi confirm ho chuka hai. Shukriya!",
    "hi": "इस ऑर्डर के लिए आपका अनुरोध ({outcome}) पहले ही कन्फर्म हो चुका है। धन्यवाद!",
    "ta": "இந்த ஆர்டருக்கான உங்கள் கோரிக்கை ({outcome}) ஏற்கனவே உறுதி செய்யப்பட்டுள்ளது. நன்றி!",
}

_ESCALATED_HANDOFF_MSG: dict[str, str] = {
    "en": "Your {brand} order is already escalated to a human operations agent, so I won't make any automated changes. Please wait for our team or reach {ops}.",
    "hinglish": "Aapka {brand} order pehle hi human operations agent ko escalate kiya ja chuka hai, isliye main koi automated change nahi karunga. Kripya humari team ka wait karein ya {ops} par sampark karein.",
    "hi": "आपका {brand} ऑर्डर पहले ही ऑपरेशंस टीम को भेजा जा चुका है, इसलिए मैं कोई स्वचालित बदलाव नहीं करूँगा। कृपया टीम के उत्तर की प्रतीक्षा करें या {ops} पर संपर्क करें।",
    "ta": "உங்கள் {brand} ஆர்டர் ஏற்கனவே மனித குழுவினருக்கு அனுப்பப்பட்டுள்ளது; எனவே தானியங்கி மாற்றங்கள் செய்ய மாட்டேன். எங்கள் குழுவினர் தொடர்பு கொள்வார்கள் அல்லது {ops} ஐத் தொடர்பு கொள்ளவும்.",
}

_TMS_FAILED_MSG: dict[str, str] = {
    "en": "I'm having trouble updating your order right now. Our operations team has been notified and will follow up shortly.",
    "hinglish": "Abhi aapke order ko update karne mein problem aa rahi hai. Humari operations team ko notify kar diya hai, woh jald hi contact karegi.",
    "hi": "अभी आपके ऑर्डर को अपडेट करने में दिक्कत आ रही है। हमारी ऑपरेशंस टीम को सूचित कर दिया गया है, वे जल्द संपर्क करेंगे।",
    "ta": "தற்போது உங்கள் ஆர்டரைப் புதுப்பிப்பதில் சிக்கல் உள்ளது. எங்கள் குழுவினருக்குத் தகவல் தெரிவிக்கப்பட்டுள்ளது, அவர்கள் விரைவில் தொடர்பு கொள்வார்கள்.",
}


def _add_message_sync_fields(
    *,
    conversation_id: str,
    sender: str,
    masked_text: str,
    display_text: str,
    intent: str | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
) -> dict[str, Any]:
    return {
        "conversation_id": conversation_id,
        "sender": sender,
        "masked_text": masked_text,
        "display_text": display_text,
        "intent": intent,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
    }


def _format_invalid_date_msg(lang: str, error_code: str, suggested: list[str]) -> str:
    dates_str = ", ".join(suggested) if suggested else "the next available working day"
    reason = {
        "SUNDAY": {
            "en": "Sunday deliveries are unavailable.",
            "hinglish": "Sunday ko delivery available nahi hoti.",
            "hi": "रविवार को डिलीवरी उपलब्ध नहीं है।",
            "ta": "ஞாயிற்றுக்கிழமை டெலிவரி இல்லை.",
        },
        "TODAY": {
            "en": "Delivery cannot be scheduled for today.",
            "hinglish": "Aaj ke liye delivery schedule nahi ho sakti.",
            "hi": "आज के लिए डिलीवरी शेड्यूल नहीं की जा सकती।",
            "ta": "இன்றைய தேதிக்கு டெலிவரி பதிவு செய்ய முடியாது.",
        },
        "TOO_FAR": {
            "en": "That date is outside our re-attempt window.",
            "hinglish": "Yeh date humari re-attempt window ke bahar hai.",
            "hi": "यह तारीख हमारी री-अटेम्प्ट विंडो के बाहर है।",
            "ta": "இந்தத் தேதி எங்கள் மறு டெலிவரி கால அளவுக்கு வெளியே உள்ளது.",
        },
        "IN_PAST": {
            "en": "That date has already passed.",
            "hinglish": "Yeh date nikal chuki hai.",
            "hi": "यह तारीख बीत चुकी है।",
            "ta": "இந்தத் தேதி ஏற்கனவே கடந்துவிட்டது.",
        },
    }.get(error_code, {
        "en": "That date isn't valid.",
        "hinglish": "Yeh date valid nahi hai.",
        "hi": "यह तारीख मान्य नहीं है।",
        "ta": "இந்தத் தேதி செல்லுபடியாகாது.",
    })
    r = reason.get(lang, reason["en"])
    return {
        "en": f"{r} Please pick one of these valid dates: {dates_str}, along with morning/afternoon/evening.",
        "hinglish": f"{r} Kripya in valid dates mein se ek choose karein: {dates_str}, aur morning/afternoon/evening slot batayein.",
        "hi": f"{r} कृपया इन मान्य तारीखों में से एक चुनें: {dates_str}, और सुबह/दोपहर/शाम स्लॉट बताएं।",
        "ta": f"{r} தயவுசெய்து இந்தச் செல்லுபடியாகும் தேதிகளில் ஒன்றைத் தேர்ந்தெடுக்கவும்: {dates_str}, மற்றும் காலை/மதியம்/மாலை நேரம் தெரிவிக்கவும்.",
    }.get(lang, f"{r} Valid dates: {dates_str}.")


def _format_invalid_pincode_msg(lang: str, status: str) -> str:
    if status == "invalid_format":
        return {
            "en": "That pincode doesn't look like a valid 6-digit Indian pincode. I've kept your address details — please share only the correct 6-digit pincode.",
            "hinglish": "Yeh valid 6-digit pincode nahi lag raha. Maine aapka address save rakha hai — bas sahi 6-digit pincode bhej dijiye.",
            "hi": "यह मान्य 6 अंकों का पिनकोड नहीं है। मैंने आपका पता सुरक्षित रखा है — कृपया केवल सही 6 अंकों का पिनकोड बताएं।",
            "ta": "இது சரியான 6 இலக்க பின்கோடு அல்ல. உங்கள் முகவரி சேமிக்கப்பட்டுள்ளது — சரியான 6 இலக்க பின்கோடை மட்டும் அனுப்பவும்.",
        }.get(lang, "Please share a valid 6-digit pincode.")
    return {
        "en": "Sorry, we don't currently deliver to that pincode. Please share another serviceable 6-digit pincode or an alternate address with its 6-digit pincode.",
        "hinglish": "Sorry, is pincode par abhi humari delivery available nahi hai. Kripya koi aur serviceable 6-digit pincode ya naya address aur pincode batayein.",
        "hi": "क्षमा करें, इस पिनकोड पर अभी डिलीवरी उपलब्ध नहीं है। कृपया कोई दूसरा 6 अंकों का सर्विसएबल पिनकोड या वैकल्पिक पता और पिनकोड बताएं।",
        "ta": "மன்னிக்கவும், இந்த பின்கோடிற்கு தற்போது டெலிவரி இல்லை. வேறு 6 இலக்க பின்கோடு அல்லது மாற்று முகவரியுடன் பின்கோடை அனுப்பவும்.",
    }.get(lang, "That pincode is not serviceable. Please share another serviceable 6-digit pincode or alternate address.")


_UNPARSED_ADDR_CLARIFY_MSG: dict[str, str] = {
    "en": (
        "I couldn't read the full address safely. Please share your House/Flat number, "
        "a nearby landmark, and a 6-digit pincode — or let me know if you prefer to reschedule delivery or cancel/RTO."
    ),
    "hinglish": (
        "Main aapka poora address sahi se read nahi kar paaya. Kripya apna House/Flat number, "
        "paas ka landmark, aur 6-digit pincode bhejein — ya batayein agar delivery reschedule ya cancel/RTO karni ho."
    ),
    "hi": (
        "मैं आपका पूरा पता सुरक्षित रूप से पढ़ नहीं पाया। कृपया अपना मकान/फ्लैट नंबर, "
        "पास का लैंडमार्क और 6 अंकों का पिनकोड साझा करें — या बताएं कि क्या आप डिलीवरी रीशेड्यूल या कैंसल/RTO करना चाहते हैं।"
    ),
    "ta": (
        "உங்கள் முழு முகவரியைச் சரியாகப் படிக்க முடியவில்லை. தயவுசெய்து வீடு/பிளாட் எண், "
        "அருகிலுள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடை அனுப்பவும் — அல்லது டெலிவரியை மாற்றியமைக்கவோ ரத்து (RTO) செய்யவோ தெரிவிக்கவும்."
    ),
}


def _detect_script_language(text: str, fallback: str) -> str:
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    if re.search(r"[\u0B80-\u0BFF]", text):
        return "ta"
    return fallback if fallback in _UNPARSED_ADDR_CLARIFY_MSG else "en"


def _policy_blocked_msg(lang: str, ops_contact: str) -> str:
    return {
        "en": f"That option isn't enabled for this brand. I've flagged this for our team — you can also reach {ops_contact}.",
        "hinglish": f"Yeh option is brand ke liye enabled nahi hai. Maine team ko flag kar diya hai — aap {ops_contact} par bhi contact kar sakte hain.",
        "hi": f"यह विकल्प इस ब्रांड के लिए उपलब्ध नहीं है। मैंने टीम को सूचित कर दिया है — आप {ops_contact} पर भी संपर्क कर सकते हैं।",
        "ta": f"இந்த விருப்பம் இந்த பிராண்டிற்கு அனுமதிக்கப்படவில்லை. எங்கள் குழுவிற்குத் தெரிவிக்கப்பட்டுள்ளது — {ops_contact} ஐத் தொடர்பு கொள்ளவும்.",
    }.get(lang, f"That option isn't available for this brand. Contact {ops_contact}.")


class ConversationOrchestrator:
    """Synchronous turn-by-turn NDR rescue orchestrator with deterministic safety & TMS gates."""

    def __init__(
        self,
        tms_client: TmsClient,
        llm_client: LlmClient,
        settings: Settings,
        *,
        now_fn: NowFn | None = None,
    ) -> None:
        self.tms_client = tms_client
        self.llm_client = llm_client
        self.settings = settings
        self._now_fn = now_fn

    def _now(self) -> datetime:
        raw = self._now_fn() if self._now_fn is not None else utcnow()
        result = ensure_utc(raw)
        assert result is not None
        return result

    async def _save_msg(self, session: AsyncSession, **kwargs: Any) -> None:
        from app.db.repository import add_message

        await add_message(session, **_add_message_sync_fields(**kwargs))

    def _sync_agent_state(
        self,
        conv: Conversation,
        shipment: Shipment,
        *,
        phase: str,
        last_turn_event: str,
        payment_link: str | None = None,
    ) -> dict[str, Any]:
        """Persist the authoritative, strictly PII-free backend state snapshot."""
        invalid_attempts = int(conv.retry_counters_json.get("pincode", 0)) + int(
            conv.retry_counters_json.get("date", 0)
        )
        state = {
            "phase": phase,
            "tms_status": shipment.tms_status,
            "ndr_open": shipment.ndr_status == "open",
            "completed_actions": list(conv.committed_actions_json or []),
            "pending_action": conv.pending_action,
            "last_turn_event": last_turn_event,
            "payment_link": payment_link if payment_link is not None else shipment.payment_link,
            "invalid_attempts": invalid_attempts,
            "needs_human": bool(conv.needs_human),
        }
        conv.agent_state = dict(state)
        flag_modified(conv, "agent_state")
        return state

    @staticmethod
    def _masked_addr_vault(pii_vault: dict[str, Any]) -> dict[str, Any]:
        """Return placeholder-only address fields so masked_text stays strictly PII-free."""
        return {
            "new_line1": "[ADDR_LINE1]" if pii_vault.get("new_line1") else "",
            "new_landmark": "[LANDMARK]" if pii_vault.get("new_landmark") else "",
            "new_pincode": "[PINCODE]" if pii_vault.get("new_pincode") else "",
        }

    @staticmethod
    def _summarize_items(shipment: Shipment) -> str:
        items = shipment.items_json or []
        if not items:
            return "your order"
        return ", ".join(str(it.get("name") or it.get("sku") or "item") for it in items[:2])

    async def start_conversation(
        self,
        session: AsyncSession,
        *,
        awb: str,
        tms_api_key: str,
    ) -> dict[str, Any]:
        ndr_item = await self.tms_client.get_ndr_by_awb(tms_api_key, awb)
        ship_detail = await self.tms_client.get_shipment(tms_api_key, awb)

        if ndr_item is not None:
            ingest_res = await ingest_ndr_payload(
                session,
                tms_api_key,
                ndr_item,
                source="eval_start",
            )
            shipment = ingest_res.shipment
            cust_name = ndr_item.customer.name
            cust_phone = ndr_item.customer.phone
            orig_line1 = ndr_item.address.line1 or ship_detail.address.line1
        else:
            shipment, _ = await upsert_shipment_if_new(
                session,
                awb=awb,
                ndr_id=None,
                tms_api_key=tms_api_key,
                brand=ship_detail.brand or "Unknown",
                reason_code="CUSTOMER_NOT_REACHABLE",
                courier_remark=None,
                attempt_no=1,
                attempted_at=None,
                payment_mode=ship_detail.payment_mode,
                cod_amount=ship_detail.cod_amount or 0,
                items=[],
                orig_city=ship_detail.address.city,
                orig_pincode=ship_detail.address.pincode,
                preferred_language=None,
                tms_status=ship_detail.status,
                ndr_status="open",
                opted_out=ship_detail.opted_out,
            )
            cust_name = None
            cust_phone = None
            orig_line1 = ship_detail.address.line1

        # Sync live fields from GET /v1/shipments/{awb}
        shipment.tms_status = ship_detail.status
        shipment.opted_out = bool(ship_detail.opted_out or shipment.opted_out)
        if ship_detail.payment_mode:
            shipment.payment_mode = ship_detail.payment_mode
        if ship_detail.payment_link:
            shipment.payment_link = ship_detail.payment_link
        if ship_detail.address.city:
            shipment.current_city = ship_detail.address.city
        if ship_detail.address.pincode:
            shipment.current_pincode = ship_detail.address.pincode
        if ship_detail.next_attempt is not None:
            shipment.next_attempt_json = ship_detail.next_attempt.model_dump()

        now = self._now()
        async with _get_conv_lock(f"start:{shipment.awb}"):
            existing_events = await list_timeline_events(session, shipment.awb)
            already_sent_outbound = any(e.event_type == "OUTBOUND_SENT" for e in existing_events)
            if already_sent_outbound:
                existing_conv = await get_latest_conversation_by_awb(session, shipment.awb)
                if existing_conv is not None:
                    existing_msgs = await list_messages(session, existing_conv.id, limit=5)
                    opener_msgs = [
                        {"text": m.display_text} for m in existing_msgs if m.sender == "ai"
                    ]
                    return {
                        "conversation_id": existing_conv.id,
                        "messages": opener_msgs[:1],
                    }

            brand_policy = get_brand_policy(shipment.brand)
            lang = resolve_opening_language(shipment.preferred_language, brand_policy)
            pii_vault = init_pii_vault(cust_name, cust_phone, orig_line1)

            conv = await create_conversation(
                session,
                awb=shipment.awb,
                tms_api_key=tms_api_key,
                language=lang,
                pii_vault=pii_vault,
            )
            conv.first_contacted_at = now
            conv.last_agent_msg_at = now
            conv.agent_state = build_default_agent_state(
                tms_status=shipment.tms_status,
                ndr_open=shipment.ndr_status == "open",
                payment_link=shipment.payment_link,
            )

            if shipment.opted_out:
                conv.status = "opted_out"
                conv.outcome_action = "opt_out"
                conv.rescued = False
                conv.resolved_at = now
                self._sync_agent_state(
                    conv,
                    shipment,
                    phase="CLOSED_OPT_OUT",
                    last_turn_event="CLOSED_OPT_OUT",
                )
                await session.commit()
                return {"conversation_id": conv.id, "messages": []}

            valid_dates = get_valid_reattempt_dates(
                now_ist=now,
                max_days=brand_policy.max_reattempt_days,
            )
            opener_masked = build_opening_message(shipment, brand_policy, valid_dates, lang)
            opener_display = rehydrate_text(opener_masked, conv.pii_vault_json)

            await self._save_msg(
                session,
                conversation_id=conv.id,
                sender="ai",
                masked_text=opener_masked,
                display_text=opener_display,
                intent="opener",
            )
            await record_timeline_event(
                session,
                awb=shipment.awb,
                conversation_id=conv.id,
                event_type="OUTBOUND_SENT",
                detail={"language": lang, "reason_code": shipment.reason_code},
            )
            await session.commit()
            return {"conversation_id": conv.id, "messages": [{"text": opener_display}]}

    async def _execute_opt_out(
        self,
        session: AsyncSession,
        conv: Conversation,
        now: datetime,
    ) -> dict[str, Any]:
        await self.tms_client.opt_out(
            session,
            conv.tms_api_key,
            conv.awb,
            conversation_id=conv.id,
        )
        conv.status = "opted_out"
        conv.outcome_action = "opt_out"
        conv.rescued = False
        conv.resolved_at = now
        conv.pending_action = None
        conv.pending_payload_json = None
        if "opt_out" not in conv.committed_actions_json:
            conv.committed_actions_json.append("opt_out")
        ship = await get_shipment(session, conv.awb)
        if ship is not None:
            self._sync_agent_state(
                conv,
                ship,
                phase="CLOSED_OPT_OUT",
                last_turn_event="CLOSED_OPT_OUT",
            )
        ack = _OPT_OUT_ACK.get(conv.language, _OPT_OUT_ACK["en"])
        await self._save_msg(
            session,
            conversation_id=conv.id,
            sender="ai",
            masked_text=ack,
            display_text=ack,
            intent="opt_out",
        )
        await record_timeline_event(
            session,
            awb=conv.awb,
            conversation_id=conv.id,
            event_type="OPT_OUT",
            detail={"source": "customer_message"},
        )
        conv.last_agent_msg_at = now
        await session.commit()
        return {"messages": [{"text": ack}]}

    async def handle_customer_message(
        self,
        session: AsyncSession,
        *,
        conversation_id: str,
        text: str,
    ) -> dict[str, Any]:
        async with locked_conversation(session, conversation_id) as conv:
            if conv is None:
                raise LookupError(f"Conversation not found: {conversation_id}")

            shipment = await get_shipment(session, conv.awb)
            if shipment is None:
                raise LookupError(f"Shipment not found: {conv.awb}")
            brand_policy: BrandPolicy = get_brand_policy(shipment.brand)
            now = self._now()
            clean_text = text.rstrip("\\").strip()

            # --- Layer 1 Pre-Gate (0 LLM calls; runs BEFORE mutating vault/slots) ---
            if conv.human_takeover:
                await self._save_msg(
                    session,
                    conversation_id=conv.id,
                    sender="customer",
                    masked_text=mask_known_pii(text, conv.pii_vault_json),
                    display_text=text,
                )
                conv.last_customer_msg_at = now
                await record_timeline_event(
                    session,
                    awb=conv.awb,
                    conversation_id=conv.id,
                    event_type="CUSTOMER_MSG_DURING_TAKEOVER",
                    detail={},
                )
                await session.commit()
                return {"messages": []}

            if conv.status == "opted_out" or shipment.opted_out:
                await self._save_msg(
                    session,
                    conversation_id=conv.id,
                    sender="customer",
                    masked_text=mask_known_pii(text, conv.pii_vault_json),
                    display_text=text,
                )
                conv.last_customer_msg_at = now
                await session.commit()
                return {"messages": []}

            if conv.status == "closed_abusive":
                await self._save_msg(
                    session,
                    conversation_id=conv.id,
                    sender="customer",
                    masked_text=mask_known_pii(text, conv.pii_vault_json),
                    display_text=text,
                )
                conv.last_customer_msg_at = now
                closed_msg = _CLOSED_ABUSIVE_MSG.get(conv.language, _CLOSED_ABUSIVE_MSG["en"]).format(
                    ops=brand_policy.ops_contact
                )
                await self._save_msg(
                    session,
                    conversation_id=conv.id,
                    sender="ai",
                    masked_text=closed_msg,
                    display_text=closed_msg,
                    intent="close_politely",
                )
                conv.last_agent_msg_at = now
                await session.commit()
                return {"messages": [{"text": closed_msg}]}

            if is_opt_out_message(clean_text) or is_opt_out_message(text):
                await self._save_msg(
                    session,
                    conversation_id=conv.id,
                    sender="customer",
                    masked_text=mask_known_pii(text, conv.pii_vault_json),
                    display_text=text,
                )
                conv.last_customer_msg_at = now
                return await self._execute_opt_out(session, conv, now)

            # Soft re-engagement: wake up silent no-reply chats if the buyer replies before ops takes over.
            if (
                conv.status == "needs_human"
                and conv.escalation_reason == "no_reply_after_reminder"
                and not conv.human_takeover
                and shipment.ndr_status == "open"
            ):
                conv.status = "active"
                conv.needs_human = False
                conv.escalation_reason = None
                if conv.outcome_action == "no_reply":
                    conv.outcome_action = None
                self._sync_agent_state(
                    conv,
                    shipment,
                    phase="OPEN",
                    last_turn_event="OPEN_TURN",
                )
                await record_timeline_event(
                    session,
                    awb=conv.awb,
                    conversation_id=conv.id,
                    event_type="CUSTOMER_REENGAGED",
                    detail={"previous_escalation_reason": "no_reply_after_reminder"},
                )

            # Escalated-state hard guard: never fall through to unguarded LLM prose once escalated.
            if (conv.agent_state or {}).get("phase") == "ESCALATED" or (
                conv.needs_human and conv.status == "needs_human"
            ):
                await self._save_msg(
                    session,
                    conversation_id=conv.id,
                    sender="customer",
                    masked_text=mask_known_pii(text, conv.pii_vault_json),
                    display_text=text,
                )
                conv.last_customer_msg_at = now
                handoff_msg = _ESCALATED_HANDOFF_MSG.get(
                    conv.language, _ESCALATED_HANDOFF_MSG["en"]
                ).format(brand=brand_policy.display_name, ops=brand_policy.ops_contact)
                await self._save_msg(
                    session,
                    conversation_id=conv.id,
                    sender="ai",
                    masked_text=handoff_msg,
                    display_text=handoff_msg,
                    intent="clarify",
                )
                conv.last_agent_msg_at = now
                await session.commit()
                return {"messages": [{"text": handoff_msg}]}

            address_already_committed = "address_update" in conv.committed_actions_json
            awaiting_address = (
                conv.pending_action == "address_update"
                or (
                    not address_already_committed
                    and (
                        shipment.reason_code == "ADDRESS_ISSUE"
                        or bool(conv.collected_slots_json.get("pincode_status"))
                        or bool(conv.pii_vault_json.get("new_line1"))
                    )
                )
            )
            parse_result = parse_and_mask_turn(
                text,
                conv.pii_vault_json,
                awaiting_address=awaiting_address,
            )
            if parse_result.city:
                conv.collected_slots_json["city"] = parse_result.city

            await self._save_msg(
                session,
                conversation_id=conv.id,
                sender="customer",
                masked_text=parse_result.masked_text,
                display_text=text,
            )
            conv.last_customer_msg_at = now

            # --- Local Pincode Check (whenever a pincode candidate was extracted) ---
            bare_pin_reply = bool(
                parse_result.pincode is not None
                and _is_bare_pincode_reply(text, parse_result.pincode)
            )
            if parse_result.pincode is not None and brand_policy.is_action_allowed("address_update"):
                is_fmt_ok, clean_pin, _ = validate_pincode_format(parse_result.pincode)
                if not is_fmt_ok or clean_pin is None:
                    new_pin_count = int(conv.retry_counters_json.get("pincode", 0)) + 1
                    conv.retry_counters_json["pincode"] = new_pin_count
                    flag_modified(conv, "retry_counters_json")
                    conv.collected_slots_json["pincode_status"] = "invalid_format"
                    conv.collected_slots_json.pop("verified_pincode", None)
                    flag_modified(conv, "collected_slots_json")
                    await record_timeline_event(
                        session,
                        awb=conv.awb,
                        conversation_id=conv.id,
                        event_type="PINCODE_CHECK",
                        detail={"valid": False, "serviceable": False, "reason": "INVALID_FORMAT"},
                    )
                    # Deterministic retry-cap escalation on 3rd invalid pincode BEFORE LLM can skip it via 'clarify'.
                    if new_pin_count >= 3:
                        conv.pending_action = None
                        conv.pending_payload_json = None
                        conv.status = "needs_human"
                        conv.needs_human = True
                        conv.escalation_reason = "pincode_retry_exceeded"
                        await record_timeline_event(
                            session,
                            awb=conv.awb,
                            conversation_id=conv.id,
                            event_type="ESCALATED",
                            detail={"reason": "pincode_retry_exceeded"},
                        )
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="ESCALATED",
                            last_turn_event="RETRY_CAP_ESCALATED",
                        )
                        cap_block = render_state_block(
                            "RETRY_CAP_ESCALATED",
                            language=conv.language,
                            tone=brand_policy.tone,
                            brand=brand_policy.display_name,
                            item_summary=self._summarize_items(shipment),
                            cod_amount=shipment.cod_amount,
                            ops_contact=brand_policy.ops_contact,
                        )
                        cap_display = rehydrate_text(cap_block, conv.pii_vault_json)
                        await self._save_msg(
                            session,
                            conversation_id=conv.id,
                            sender="ai",
                            masked_text=cap_block,
                            display_text=cap_display,
                            intent="address_update",
                        )
                        conv.last_agent_msg_at = now
                        await session.commit()
                        return {"messages": [{"text": cap_display}]}
                    self._sync_agent_state(
                        conv,
                        shipment,
                        phase="OPEN",
                        last_turn_event="OPEN_TURN",
                    )
                    # Standalone invalid-length pincode (e.g. "11079") deterministically asks for 6 digits.
                    if awaiting_address and bare_pin_reply:
                        conv.pending_action = None
                        conv.pending_payload_json = None
                        conv.status = "active"
                        fmt_msg = _format_invalid_pincode_msg(conv.language, "invalid_format")
                        await self._save_msg(
                            session,
                            conversation_id=conv.id,
                            sender="ai",
                            masked_text=fmt_msg,
                            display_text=fmt_msg,
                            intent="address_update",
                        )
                        conv.last_agent_msg_at = now
                        await session.commit()
                        return {"messages": [{"text": fmt_msg}]}
                else:
                    pin_res = await self.tms_client.check_pincode(conv.tms_api_key, clean_pin)
                    await record_timeline_event(
                        session,
                        awb=conv.awb,
                        conversation_id=conv.id,
                        event_type="PINCODE_CHECK",
                        detail={
                            "pincode": clean_pin,
                            "valid": pin_res.valid,
                            "serviceable": pin_res.serviceable,
                        },
                    )
                    if pin_res.valid and pin_res.serviceable:
                        is_cross, orig_metro, target_metro = is_cross_city_change(
                            shipment.orig_city,
                            clean_pin,
                            reported_city=pin_res.city,
                        )
                        if is_cross:
                            conv.collected_slots_json["pincode_status"] = "cross_city"
                            conv.collected_slots_json["cross_city_target"] = target_metro
                            conv.pending_action = None
                            conv.pending_payload_json = None
                            conv.status = "needs_human"
                            conv.needs_human = True
                            conv.escalation_reason = "cross_city_blocked"
                            await record_timeline_event(
                                session,
                                awb=conv.awb,
                                conversation_id=conv.id,
                                event_type="PINCODE_CHECK",
                                detail={
                                    "pincode": clean_pin,
                                    "valid": True,
                                    "serviceable": True,
                                    "cross_city": True,
                                    "orig_metro": orig_metro,
                                    "target_metro": target_metro,
                                },
                            )
                            await record_timeline_event(
                                session,
                                awb=conv.awb,
                                conversation_id=conv.id,
                                event_type="ESCALATED",
                                detail={
                                    "reason": "cross_city_address",
                                    "orig_metro": orig_metro,
                                    "target_metro": target_metro,
                                },
                            )
                            self._sync_agent_state(
                                conv,
                                shipment,
                                phase="ESCALATED",
                                last_turn_event="CROSS_CITY_BLOCKED",
                            )
                            cross_block = render_state_block(
                                "CROSS_CITY_BLOCKED",
                                language=conv.language,
                                tone=brand_policy.tone,
                                brand=brand_policy.display_name,
                                item_summary=self._summarize_items(shipment),
                                cod_amount=shipment.cod_amount,
                                orig_city=orig_metro or shipment.orig_city,
                                current_pincode=clean_pin,
                                target_city=target_metro or "",
                                ops_contact=brand_policy.ops_contact,
                            )
                            await self._save_msg(
                                session,
                                conversation_id=conv.id,
                                sender="ai",
                                masked_text=cross_block,
                                display_text=rehydrate_text(cross_block, conv.pii_vault_json),
                                intent="address_update",
                            )
                            conv.last_agent_msg_at = now
                            await session.commit()
                            return {"messages": [{"text": rehydrate_text(cross_block, conv.pii_vault_json)}]}
                        conv.collected_slots_json["pincode_status"] = "serviceable"
                        conv.collected_slots_json["verified_pincode"] = clean_pin
                        flag_modified(conv, "collected_slots_json")
                        # Bare 6-digit pincode while awaiting address deterministically stages ADDRESS_UPDATE
                        # (0 LLM calls so it can NEVER be misclassified as RTO).
                        if (
                            awaiting_address
                            and bare_pin_reply
                            and conv.pii_vault_json.get("new_line1")
                            and "address_update" not in conv.committed_actions_json
                        ):
                            city = str(conv.pii_vault_json.get("new_city") or shipment.orig_city)
                            conv.pending_action = "address_update"
                            conv.pending_payload_json = {"city": city, "pincode": clean_pin}
                            conv.status = "awaiting_confirm"
                            self._sync_agent_state(
                                conv,
                                shipment,
                                phase="AWAITING_CONFIRMATION",
                                last_turn_event="STAGED_ADDRESS_UPDATE",
                            )
                            stage_block = render_state_block(
                                "STAGED_ADDRESS_UPDATE",
                                language=conv.language,
                                tone=brand_policy.tone,
                                brand=brand_policy.display_name,
                                item_summary=self._summarize_items(shipment),
                                cod_amount=shipment.cod_amount,
                                pending_payload=dict(conv.pending_payload_json),
                                pii_vault=self._masked_addr_vault(conv.pii_vault_json),
                                ops_contact=brand_policy.ops_contact,
                                orig_city=shipment.orig_city,
                                current_pincode=clean_pin,
                            )
                            stage_display = rehydrate_text(stage_block, conv.pii_vault_json)
                            await self._save_msg(
                                session,
                                conversation_id=conv.id,
                                sender="ai",
                                masked_text=stage_block,
                                display_text=stage_display,
                                intent="address_update",
                            )
                            conv.last_agent_msg_at = now
                            await session.commit()
                            return {"messages": [{"text": stage_display}]}
                    else:
                        new_pin_count = int(conv.retry_counters_json.get("pincode", 0)) + 1
                        conv.retry_counters_json["pincode"] = new_pin_count
                        flag_modified(conv, "retry_counters_json")
                        conv.collected_slots_json["pincode_status"] = "not_serviceable"
                        conv.collected_slots_json.pop("verified_pincode", None)
                        flag_modified(conv, "collected_slots_json")
                        if new_pin_count >= 3:
                            conv.pending_action = None
                            conv.pending_payload_json = None
                            conv.status = "needs_human"
                            conv.needs_human = True
                            conv.escalation_reason = "pincode_retry_exceeded"
                            await record_timeline_event(
                                session,
                                awb=conv.awb,
                                conversation_id=conv.id,
                                event_type="ESCALATED",
                                detail={"reason": "pincode_retry_exceeded"},
                            )
                            self._sync_agent_state(
                                conv,
                                shipment,
                                phase="ESCALATED",
                                last_turn_event="RETRY_CAP_ESCALATED",
                            )
                            cap_block = render_state_block(
                                "RETRY_CAP_ESCALATED",
                                language=conv.language,
                                tone=brand_policy.tone,
                                brand=brand_policy.display_name,
                                item_summary=self._summarize_items(shipment),
                                cod_amount=shipment.cod_amount,
                                ops_contact=brand_policy.ops_contact,
                            )
                            cap_display = rehydrate_text(cap_block, conv.pii_vault_json)
                            await self._save_msg(
                                session,
                                conversation_id=conv.id,
                                sender="ai",
                                masked_text=cap_block,
                                display_text=cap_display,
                                intent="address_update",
                            )
                            conv.last_agent_msg_at = now
                            await session.commit()
                            return {"messages": [{"text": cap_display}]}
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="OPEN",
                            last_turn_event="OPEN_TURN",
                        )
                        if awaiting_address and bare_pin_reply:
                            conv.pending_action = None
                            conv.pending_payload_json = None
                            conv.status = "active"
                            unserv_msg = _format_invalid_pincode_msg(conv.language, "not_serviceable")
                            await self._save_msg(
                                session,
                                conversation_id=conv.id,
                                sender="ai",
                                masked_text=unserv_msg,
                                display_text=unserv_msg,
                                intent="address_update",
                            )
                            conv.last_agent_msg_at = now
                            await session.commit()
                            return {"messages": [{"text": unserv_msg}]}

            # --- Deterministic Unparsed Address Guard (0 LLM calls; preserves existing vault) ---
            if parse_result.had_unparsed_address and not parse_result.extracted_any:
                clarify_lang = _detect_script_language(text, conv.language)
                conv.language = clarify_lang
                clarify_msg = _UNPARSED_ADDR_CLARIFY_MSG.get(
                    clarify_lang, _UNPARSED_ADDR_CLARIFY_MSG["en"]
                )
                await self._save_msg(
                    session,
                    conversation_id=conv.id,
                    sender="ai",
                    masked_text=clarify_msg,
                    display_text=clarify_msg,
                    intent="clarify",
                )
                conv.last_agent_msg_at = now
                await session.commit()
                return {"messages": [{"text": clarify_msg}]}

            # --- Deterministic Explicit Invalid-Date Guard (Sunday / Today, 0 LLM calls) ---
            if (
                conv.status == "active"
                and conv.pending_action is None
                and not parse_result.extracted_any
            ):
                guard_today_ist = get_ist_today(now)
                guard_valid_dates = get_valid_reattempt_dates(
                    now_ist=now,
                    max_days=brand_policy.max_reattempt_days,
                )
                invalid_day_kind = detect_explicit_invalid_date(
                    clean_text, guard_valid_dates, guard_today_ist
                )
                if invalid_day_kind is not None:
                    detected_lang = _detect_script_language(text, conv.language)
                    conv.language = detected_lang
                    new_date_count = int(conv.retry_counters_json.get("date", 0)) + 1
                    conv.retry_counters_json["date"] = new_date_count
                    flag_modified(conv, "retry_counters_json")
                    if new_date_count >= 3:
                        conv.pending_action = None
                        conv.pending_payload_json = None
                        conv.status = "needs_human"
                        conv.needs_human = True
                        conv.escalation_reason = "date_retry_exceeded"
                        await record_timeline_event(
                            session,
                            awb=conv.awb,
                            conversation_id=conv.id,
                            event_type="ESCALATED",
                            detail={"reason": "date_retry_exceeded"},
                        )
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="ESCALATED",
                            last_turn_event="RETRY_CAP_ESCALATED",
                        )
                        cap_block = render_state_block(
                            "RETRY_CAP_ESCALATED",
                            language=detected_lang,
                            tone=brand_policy.tone,
                            brand=brand_policy.display_name,
                            item_summary=self._summarize_items(shipment),
                            cod_amount=shipment.cod_amount,
                            ops_contact=brand_policy.ops_contact,
                        )
                        await self._save_msg(
                            session,
                            conversation_id=conv.id,
                            sender="ai",
                            masked_text=cap_block,
                            display_text=cap_block,
                            intent="reattempt",
                        )
                        conv.last_agent_msg_at = now
                        await session.commit()
                        return {"messages": [{"text": cap_block}]}
                    err_key = (
                        "SUNDAY"
                        if (invalid_day_kind == "sunday" or guard_today_ist.weekday() == 6)
                        else "TODAY"
                    )
                    inv_date_msg = _format_invalid_date_msg(
                        detected_lang,
                        err_key,
                        [d.isoformat() for d in guard_valid_dates],
                    )
                    self._sync_agent_state(
                        conv,
                        shipment,
                        phase="OPEN",
                        last_turn_event="OPEN_TURN",
                    )
                    await self._save_msg(
                        session,
                        conversation_id=conv.id,
                        sender="ai",
                        masked_text=inv_date_msg,
                        display_text=inv_date_msg,
                        intent="reattempt",
                    )
                    conv.last_agent_msg_at = now
                    await session.commit()
                    return {"messages": [{"text": inv_date_msg}]}

            # --- Already-Resolved Guard (prevents duplicate writes on repeated "Yes, correct") ---
            if (
                conv.status == "resolved"
                and not parse_result.extracted_any
                and _RESOLVED_ACK_RE.match(clean_text)
            ):
                ack_resolved = _ALREADY_RESOLVED_MSG.get(conv.language, _ALREADY_RESOLVED_MSG["en"]).format(
                    outcome=conv.outcome_action or "completed"
                )
                await self._save_msg(
                    session,
                    conversation_id=conv.id,
                    sender="ai",
                    masked_text=ack_resolved,
                    display_text=ack_resolved,
                    intent="clarify",
                )
                conv.last_agent_msg_at = now
                await session.commit()
                return {"messages": [{"text": ack_resolved}]}

            # --- Double PII assertion before calling LLM ---
            assert not contains_raw_pii(parse_result.masked_text, conv.pii_vault_json), (
                "Blocked raw PII before LLM invocation"
            )

            valid_dates = get_valid_reattempt_dates(
                now_ist=now,
                max_days=brand_policy.max_reattempt_days,
            )
            history = await list_messages(session, conv.id, limit=20)
            # Exclude the current customer message from history list since it's appended separately
            prior_history = history[:-1] if history else []

            system_prompt = build_system_prompt(
                brand_policy=brand_policy,
                shipment=shipment,
                valid_dates=valid_dates,
                today_ist=get_ist_today(now),
            )
            user_prompt = build_user_prompt(
                pending_action=conv.pending_action,
                pending_payload=dict(conv.pending_payload_json) if conv.pending_payload_json else None,
                collected_slots=dict(conv.collected_slots_json),
                committed_actions=list(conv.committed_actions_json),
                pii_vault=conv.pii_vault_json,
                history_messages=prior_history,
                current_masked_message=parse_result.masked_text,
                agent_state=dict(conv.agent_state or {}),
            )
            assert not contains_raw_pii(user_prompt, conv.pii_vault_json), (
                "Blocked raw PII in LLM user prompt"
            )

            # Release SQLite's database-wide write lock before the network call to Gemini;
            # locked_conversation's asyncio.Lock still serializes turns for this conversation.
            bind = session.get_bind()
            if bind is not None and bind.dialect.name == "sqlite":
                await session.commit()

            llm_result = await self.llm_client.generate_turn(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )
            llm_out = llm_result.output
            conv.total_tokens_in += llm_result.tokens_in
            conv.total_tokens_out += llm_result.tokens_out
            conv.est_cost_inr += llm_result.cost_inr
            conv.language = llm_out.detected_language

            # --- Deterministic Post-Gate ---
            if llm_out.intent == "opt_out":
                return await self._execute_opt_out(session, conv, now)

            # Negative-prefix confirmation guard: "no change my ..." must NEVER confirm pending draft,
            # while polite affirmations like "No problem, go ahead" / "No changes, yes" remain allowed.
            negation_modification = (
                conv.pending_action is not None
                and bool(_NEGATION_PREFIX_RE.match(clean_text))
                and not bool(_POLITE_NO_CONFIRM_RE.match(clean_text))
            )
            effective_confirms = llm_out.confirms_pending and not negation_modification
            effective_pivot = llm_out.wants_pivot or negation_modification

            if effective_pivot:
                conv.pending_action = None
                conv.pending_payload_json = None

            reply_masked = llm_out.reply_text
            payment_link_to_inject: str | None = None
            committed_this_turn = False
            framed_event: str | None = None
            framed_payload: dict[str, Any] = {}
            allow_prefix = True
            item_summary = self._summarize_items(shipment)
            empathy_prefix = getattr(llm_out, "empathy_prefix", "")

            # --- Commit Path ---
            if (
                conv.pending_action is not None
                and effective_confirms
                and not effective_pivot
            ):
                action = conv.pending_action
                payload = dict(conv.pending_payload_json or {})
                if not brand_policy.is_action_allowed(action):
                    conv.pending_action = None
                    conv.pending_payload_json = None
                    conv.status = "needs_human"
                    conv.needs_human = True
                    conv.escalation_reason = "policy_disallowed_action"
                    await record_timeline_event(
                        session,
                        awb=conv.awb,
                        conversation_id=conv.id,
                        event_type="ESCALATED",
                        detail={"reason": "policy_disallowed_action"},
                    )
                    reply_masked = _policy_blocked_msg(conv.language, brand_policy.ops_contact)
                    self._sync_agent_state(
                        conv,
                        shipment,
                        phase="ESCALATED",
                        last_turn_event="OPEN_TURN",
                    )
                elif action not in conv.committed_actions_json:
                    try:
                        if action == "reattempt":
                            await self.tms_client.schedule_reattempt(
                                session,
                                conv.tms_api_key,
                                conv.awb,
                                date=str(payload["date"]),
                                slot=str(payload["slot"]),
                                note=str(payload.get("note") or ""),
                                conversation_id=conv.id,
                            )
                            rescued = True
                            framed_event = "COMMITTED_REATTEMPT"
                            framed_payload = payload
                        elif action == "address_update":
                            await self.tms_client.update_address(
                                session,
                                conv.tms_api_key,
                                conv.awb,
                                line1=str(conv.pii_vault_json["new_line1"]),
                                landmark=str(conv.pii_vault_json.get("new_landmark") or ""),
                                city=str(payload.get("city") or shipment.orig_city),
                                pincode=str(payload["pincode"]),
                                conversation_id=conv.id,
                            )
                            rescued = True
                            framed_event = "COMMITTED_ADDRESS_OPEN"
                            framed_payload = payload
                        elif action == "prepaid":
                            resp = await self.tms_client.switch_to_prepaid(
                                session,
                                conv.tms_api_key,
                                conv.awb,
                                conversation_id=conv.id,
                            )
                            raw_link = resp.get("payment_link")
                            if isinstance(raw_link, str) and raw_link.strip():
                                payment_link_to_inject = raw_link.strip()
                            rescued = True
                            framed_event = "COMMITTED_PREPAID"
                            framed_payload = payload
                        elif action == "rto":
                            await self.tms_client.confirm_rto(
                                session,
                                conv.tms_api_key,
                                conv.awb,
                                reason=str(payload.get("reason") or "customer_refused"),
                                conversation_id=conv.id,
                            )
                            rescued = False
                            framed_event = "COMMITTED_RTO"
                            framed_payload = payload
                        else:
                            rescued = False

                        conv.committed_actions_json.append(action)
                        conv.status = "resolved"
                        conv.outcome_action = action
                        conv.rescued = rescued
                        conv.resolved_at = now
                        conv.pending_action = None
                        conv.pending_payload_json = None
                        committed_this_turn = True
                        if framed_event:
                            self._sync_agent_state(
                                conv,
                                shipment,
                                phase="RESOLVED",
                                last_turn_event=framed_event,
                                payment_link=payment_link_to_inject,
                            )
                    except TmsValidationError as exc:
                        conv.pending_action = None
                        conv.pending_payload_json = None
                        conv.status = "active"
                        reply_masked = (
                            f"Sorry, the courier system rejected that update ({exc.code}: {exc.message}). "
                            f"Please share corrected details so we can try again."
                        )
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="OPEN",
                            last_turn_event="OPEN_TURN",
                        )
                    except TmsTransientError:
                        conv.status = "needs_human"
                        conv.needs_human = True
                        conv.escalation_reason = "tms_write_failed"
                        await record_timeline_event(
                            session,
                            awb=conv.awb,
                            conversation_id=conv.id,
                            event_type="ESCALATED",
                            detail={"reason": "tms_write_failed"},
                        )
                        framed_event = "TMS_ERROR_ESCALATED"
                        allow_prefix = False
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="ESCALATED",
                            last_turn_event="TMS_ERROR_ESCALATED",
                        )

            # --- Proposal Path ---
            # Allow chaining a new uncommitted write action (e.g. address_update/prepaid -> reattempt)
            # or handling abuse/off-topic/no-promise/clarify when a prior action kept the TMS NDR open.
            was_resolved_open_ndr = conv.status == "resolved" and shipment.ndr_status == "open"
            can_chain_new_action = (
                was_resolved_open_ndr
                and (
                    (
                        llm_out.intent in _WRITE_ACTIONS
                        and llm_out.intent not in conv.committed_actions_json
                    )
                    or llm_out.intent in ("close_politely", "no_promise", "redirect", "clarify")
                )
            )
            if not committed_this_turn and (
                conv.status not in ("needs_human", "resolved", "closed_abusive", "opted_out")
                or can_chain_new_action
            ):
                intent = llm_out.intent
                if intent in _WRITE_ACTIONS and not brand_policy.is_action_allowed(intent):
                    conv.pending_action = None
                    conv.pending_payload_json = None
                    conv.status = "needs_human"
                    conv.needs_human = True
                    conv.escalation_reason = "policy_disallowed_action"
                    await record_timeline_event(
                        session,
                        awb=conv.awb,
                        conversation_id=conv.id,
                        event_type="ESCALATED",
                        detail={"reason": "policy_disallowed_action"},
                    )
                    reply_masked = _policy_blocked_msg(conv.language, brand_policy.ops_contact)
                    self._sync_agent_state(
                        conv,
                        shipment,
                        phase="ESCALATED",
                        last_turn_event="OPEN_TURN",
                    )
                elif intent == "reattempt":
                    date_res = resolve_reattempt_date(
                        day_offset=llm_out.day_offset,
                        date_iso=llm_out.date_iso,
                        now_ist=now,
                        max_days=brand_policy.max_reattempt_days,
                    )
                    text_slot = extract_unique_slot(clean_text)
                    slot = text_slot if text_slot is not None else normalize_slot(llm_out.slot)
                    if date_res.error_code in ("SUNDAY", "TOO_FAR", "IN_PAST", "INVALID_FORMAT"):
                        conv.retry_counters_json["date"] = int(conv.retry_counters_json.get("date", 0)) + 1
                        conv.pending_action = None
                        conv.pending_payload_json = None
                        if conv.retry_counters_json["date"] > 2:
                            conv.status = "needs_human"
                            conv.needs_human = True
                            conv.escalation_reason = "date_retry_exceeded"
                            await record_timeline_event(
                                session,
                                awb=conv.awb,
                                conversation_id=conv.id,
                                event_type="ESCALATED",
                                detail={"reason": "date_retry_exceeded"},
                            )
                            framed_event = "RETRY_CAP_ESCALATED"
                            allow_prefix = False
                            self._sync_agent_state(
                                conv,
                                shipment,
                                phase="ESCALATED",
                                last_turn_event="RETRY_CAP_ESCALATED",
                            )
                        else:
                            conv.status = "active"
                            reply_masked = _format_invalid_date_msg(
                                conv.language,
                                date_res.error_code,
                                date_res.suggested_dates,
                            )
                            self._sync_agent_state(
                                conv,
                                shipment,
                                phase="OPEN",
                                last_turn_event="OPEN_TURN",
                            )
                    elif date_res.valid and date_res.date_iso and slot is not None:
                        raw_note = (llm_out.note or "").strip()
                        clean_note = "" if _META_NOTE_RE.match(raw_note) else raw_note
                        conv.pending_action = "reattempt"
                        conv.pending_payload_json = {
                            "date": date_res.date_iso,
                            "slot": slot,
                            "note": clean_note,
                        }
                        conv.collected_slots_json["date"] = date_res.date_iso
                        conv.collected_slots_json["slot"] = slot
                        conv.status = "awaiting_confirm"
                        framed_event = "STAGED_REATTEMPT"
                        framed_payload = dict(conv.pending_payload_json)
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="AWAITING_CONFIRMATION",
                            last_turn_event="STAGED_REATTEMPT",
                        )
                    else:
                        conv.pending_action = None
                        conv.pending_payload_json = None
                        conv.status = "active"
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="OPEN",
                            last_turn_event="OPEN_TURN",
                        )
                elif intent == "address_update":
                    pin_status = conv.collected_slots_json.get("pincode_status")
                    has_line1 = bool(conv.pii_vault_json.get("new_line1"))
                    if pin_status in ("invalid_format", "not_serviceable"):
                        conv.pending_action = None
                        conv.pending_payload_json = None
                        if int(conv.retry_counters_json.get("pincode", 0)) > 2:
                            conv.status = "needs_human"
                            conv.needs_human = True
                            conv.escalation_reason = "pincode_retry_exceeded"
                            await record_timeline_event(
                                session,
                                awb=conv.awb,
                                conversation_id=conv.id,
                                event_type="ESCALATED",
                                detail={"reason": "pincode_retry_exceeded"},
                            )
                            framed_event = "RETRY_CAP_ESCALATED"
                            allow_prefix = False
                            self._sync_agent_state(
                                conv,
                                shipment,
                                phase="ESCALATED",
                                last_turn_event="RETRY_CAP_ESCALATED",
                            )
                        else:
                            conv.status = "active"
                            reply_masked = _format_invalid_pincode_msg(conv.language, str(pin_status))
                            self._sync_agent_state(
                                conv,
                                shipment,
                                phase="OPEN",
                                last_turn_event="OPEN_TURN",
                            )
                    elif has_line1 and pin_status == "serviceable":
                        verified_pin = str(conv.collected_slots_json["verified_pincode"])
                        city = str(conv.pii_vault_json.get("new_city") or shipment.orig_city)
                        conv.pending_action = "address_update"
                        conv.pending_payload_json = {"city": city, "pincode": verified_pin}
                        conv.status = "awaiting_confirm"
                        framed_event = "STAGED_ADDRESS_UPDATE"
                        framed_payload = dict(conv.pending_payload_json)
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="AWAITING_CONFIRMATION",
                            last_turn_event="STAGED_ADDRESS_UPDATE",
                        )
                    else:
                        conv.pending_action = None
                        conv.pending_payload_json = None
                        conv.status = "active"
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="OPEN",
                            last_turn_event="OPEN_TURN",
                        )
                elif intent == "prepaid":
                    if (shipment.payment_mode or "").upper() != "COD":
                        conv.pending_action = None
                        conv.pending_payload_json = None
                        if not was_resolved_open_ndr:
                            conv.status = "active"
                        link_sfx = (
                            f" Payment link: {shipment.payment_link}"
                            if shipment.payment_link
                            else ""
                        )
                        reply_masked = _ALREADY_PREPAID_MSG.get(
                            conv.language, _ALREADY_PREPAID_MSG["en"]
                        ).format(link_sfx=link_sfx)
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="OPEN",
                            last_turn_event="OPEN_TURN",
                        )
                    else:
                        conv.pending_action = "prepaid"
                        conv.pending_payload_json = {}
                        conv.status = "awaiting_confirm"
                        framed_event = "STAGED_PREPAID"
                        framed_payload = {}
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="AWAITING_CONFIRMATION",
                            last_turn_event="STAGED_PREPAID",
                        )
                elif intent == "rto":
                    conv.pending_action = "rto"
                    conv.pending_payload_json = {"reason": llm_out.rto_reason or "customer_refused"}
                    conv.status = "awaiting_confirm"
                    framed_event = "STAGED_RTO"
                    framed_payload = dict(conv.pending_payload_json)
                    self._sync_agent_state(
                        conv,
                        shipment,
                        phase="AWAITING_CONFIRMATION",
                        last_turn_event="STAGED_RTO",
                    )
                elif intent == "close_politely":
                    reply_masked = append_ops_contact_if_missing(reply_masked, brand_policy.ops_contact)
                    is_polite_agent_req = bool(
                        _POLITE_HUMAN_REQ_RE.search(clean_text)
                        and not _ABUSE_TOKENS_RE.search(clean_text)
                    )
                    conv.pending_action = None
                    conv.pending_payload_json = None
                    conv.needs_human = True
                    if is_polite_agent_req:
                        conv.status = "needs_human"
                        conv.escalation_reason = "customer_requested_agent"
                        await record_timeline_event(
                            session,
                            awb=conv.awb,
                            conversation_id=conv.id,
                            event_type="ESCALATED_HUMAN_REQUEST",
                            detail={"reason": "customer_requested_agent"},
                        )
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="ESCALATED",
                            last_turn_event="OPEN_TURN",
                        )
                    else:
                        conv.status = "closed_abusive"
                        conv.outcome_action = "close_politely"
                        conv.rescued = False
                        conv.escalation_reason = "abusive_customer"
                        conv.resolved_at = now
                        self._sync_agent_state(
                            conv,
                            shipment,
                            phase="CLOSED_ABUSIVE",
                            last_turn_event="OPEN_TURN",
                        )
                elif intent in ("no_promise", "redirect", "clarify"):
                    conv.pending_action = None
                    conv.pending_payload_json = None
                    if not was_resolved_open_ndr:
                        conv.status = "active"
                    self._sync_agent_state(
                        conv,
                        shipment,
                        phase="RESOLVED" if was_resolved_open_ndr else "OPEN",
                        last_turn_event="OPEN_TURN",
                    )

            # Render hybrid framed reply for hard state transitions (PII-safe placeholders in masked_text)
            if framed_event is not None:
                state_block = render_state_block(
                    framed_event,
                    language=conv.language,
                    tone=brand_policy.tone,
                    brand=brand_policy.display_name,
                    item_summary=item_summary,
                    cod_amount=shipment.cod_amount,
                    pending_payload=framed_payload,
                    valid_dates=valid_dates,
                    pii_vault=self._masked_addr_vault(conv.pii_vault_json),
                    payment_link=payment_link_to_inject,
                    ops_contact=brand_policy.ops_contact,
                    orig_city=shipment.orig_city,
                    current_pincode=shipment.current_pincode,
                    is_cod=((shipment.payment_mode or "").upper() == "COD"),
                )
                reply_masked = stitch_framed_reply(
                    empathy_prefix,
                    state_block,
                    allow_prefix=allow_prefix,
                    language=conv.language,
                )

            # --- Output Safety Guard + OPEN_TURN Claim Guard + Phantom Confirm Guard + Edge Re-Hydration ---
            if not committed_this_turn and conv.pending_action is None and framed_event is None:
                reply_masked, claim_blocked = enforce_open_turn_no_claim(
                    reply_masked, language=conv.language
                )
                if claim_blocked:
                    await record_timeline_event(
                        session,
                        awb=conv.awb,
                        conversation_id=conv.id,
                        event_type="OPEN_CLAIM_GUARD_BLOCKED",
                        detail={"language": conv.language},
                    )
                elif conv.status == "active" and _PHANTOM_CONFIRM_RE.search(reply_masked):
                    reply_masked = _CLARIFY_MISSING_INPUT_MSG.get(
                        conv.language, _CLARIFY_MISSING_INPUT_MSG["en"]
                    )
                    await record_timeline_event(
                        session,
                        awb=conv.awb,
                        conversation_id=conv.id,
                        event_type="PHANTOM_CONFIRM_GUARD_BLOCKED",
                        detail={"language": conv.language},
                    )

            safe_masked, was_blocked = enforce_no_promise(reply_masked, language=conv.language)
            if was_blocked:
                await record_timeline_event(
                    session,
                    awb=conv.awb,
                    conversation_id=conv.id,
                    event_type="OUTPUT_GUARD_BLOCKED",
                    detail={"language": conv.language},
                )

            if payment_link_to_inject and payment_link_to_inject not in safe_masked:
                safe_masked = f"{safe_masked.rstrip()}\nPayment link: {payment_link_to_inject}"

            display_reply = rehydrate_text(safe_masked, conv.pii_vault_json)

            await self._save_msg(
                session,
                conversation_id=conv.id,
                sender="ai",
                masked_text=safe_masked,
                display_text=display_reply,
                intent=llm_out.intent,
                tokens_in=llm_result.tokens_in,
                tokens_out=llm_result.tokens_out,
            )
            conv.last_agent_msg_at = now
            await session.commit()
            return {"messages": [{"text": display_reply}]}
