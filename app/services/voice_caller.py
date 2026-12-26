from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repository import record_timeline_event

logger = logging.getLogger(__name__)

_IVR_SCRIPTS: dict[str, str] = {
    "en": (
        "Hello, this is a delivery call regarding your {brand} order. "
        "We could not reach you on WhatsApp. Please press 1 to schedule a re-attempt, "
        "or press 2 to speak with support."
    ),
    "hinglish": (
        "Namaste, yeh aapke {brand} order ki delivery ke liye call hai. "
        "Hum WhatsApp par sampark nahi kar paye. Re-attempt ke liye 1 dabayein, "
        "ya support ke liye 2 dabayein."
    ),
    "hi": (
        "नमस्ते, यह आपके {brand} ऑर्डर की डिलीवरी के लिए कॉल है। "
        "व्हाट्सऐप पर संपर्क नहीं हो सका। री-अटेम्प्ट के लिए 1 दबाएं, या सहायता के लिए 2 दबाएं।"
    ),
    "ta": (
        "வணக்கம், இது உங்கள் {brand} ஆர்டர் டெலிவரி தொடர்பான அழைப்பு. "
        "வாட்ஸ்அப்பில் தொடர்பு கொள்ள முடியவில்லை. மறு டெலிவரிக்கு 1 அழுத்தவும், "
        "அல்லது உதவிக்கு 2 அழுத்தவும்."
    ),
}


class VoiceCallAdapter:
    """Simulated outbound IVR voice caller triggered after no-reply escalation (Bonus)."""

    async def trigger_outbound_call(
        self,
        session: AsyncSession,
        *,
        awb: str,
        conversation_id: str,
        language: str,
        brand: str,
        reason_code: str,
    ) -> dict[str, Any]:
        lang_key = language if language in _IVR_SCRIPTS else "en"
        script = _IVR_SCRIPTS[lang_key].format(brand=brand)
        await record_timeline_event(
            session,
            awb=awb,
            conversation_id=conversation_id,
            event_type="VOICE_CALL_TRIGGERED",
            detail={
                "provider": "simulated_ivr",
                "language": lang_key,
                "status": "queued",
                "reason_code": reason_code,
            },
        )
        logger.info(
            "Simulated IVR voice call queued (awb=%s, lang=%s, reason=%s)",
            awb,
            lang_key,
            reason_code,
        )
        return {
            "provider": "simulated_ivr",
            "status": "queued",
            "language": lang_key,
            "awb": awb,
            "script": script,
        }
