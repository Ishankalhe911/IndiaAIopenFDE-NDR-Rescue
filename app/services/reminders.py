from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Conversation, Shipment, ensure_utc, utcnow
from app.db.repository import add_message, record_timeline_event
from app.services.voice_caller import VoiceCallAdapter

NowFn = Callable[[], datetime]

_REMINDER_TEMPLATES: dict[str, str] = {
    "en": (
        "Gentle reminder: we're waiting to confirm your delivery preference for this order. "
        "Please reply with your preferred date/slot or let us know if you'd like to return it."
    ),
    "hinglish": (
        "Gentle reminder: hum is order ki delivery preference ka wait kar rahe hain. "
        "Kripya apni preferred date/slot batayein ya return (RTO) ke liye reply karein."
    ),
    "hi": (
        "एक छोटा रिमाइंडर: हम इस ऑर्डर की डिलीवरी पसंद के बारे में आपके जवाब का इंतज़ार कर रहे हैं। "
        "कृपया तारीख/स्लॉट या रिटर्न (RTO) के लिए जवाब दें।"
    ),
    "ta": (
        "நினைவூட்டல்: இந்த ஆர்டருக்கான உங்கள் டெலிவரி விருப்பத்திற்காகக் காத்திருக்கிறோம். "
        "தயவுசெய்து தேதி/நேரம் அல்லது திருப்பி அனுப்புதல் (RTO) குறித்து பதிலளிக்கவும்."
    ),
}


async def sweep_no_reply_conversations(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    reminder_delay_seconds: int,
    escalation_delay_seconds: int,
    voice_caller: VoiceCallAdapter | None = None,
    now_fn: NowFn | None = None,
) -> dict[str, int]:
    """Send at most 1 reminder, then escalate silent conversations to ops + voice call."""
    now = ensure_utc(now_fn() if now_fn is not None else utcnow())
    assert now is not None
    summary = {"reminders_sent": 0, "escalated": 0, "voice_calls_triggered": 0}

    async with session_factory() as session:
        stmt = select(Conversation).where(
            Conversation.status.in_(["active", "awaiting_confirm"]),
            Conversation.human_takeover.is_(False),
        )
        convs = list((await session.execute(stmt)).scalars().all())

        for conv in convs:
            last_agent = ensure_utc(conv.last_agent_msg_at or conv.first_contacted_at or conv.created_at)
            last_cust = ensure_utc(conv.last_customer_msg_at)
            if last_agent is None:
                continue
            # Skip once the customer has replied (also prevents re-escalating re-engaged chats
            # that still carry an earlier reminder_sent_at).
            if last_cust is not None:
                continue

            if conv.reminder_sent_at is None:
                elapsed = (now - last_agent).total_seconds()
                if elapsed >= reminder_delay_seconds:
                    reminder_text = _REMINDER_TEMPLATES.get(conv.language, _REMINDER_TEMPLATES["en"])
                    await add_message(
                        session,
                        conversation_id=conv.id,
                        sender="ai",
                        masked_text=reminder_text,
                        display_text=reminder_text,
                        intent="reminder",
                    )
                    conv.reminder_sent_at = now
                    conv.last_agent_msg_at = now
                    await record_timeline_event(
                        session,
                        awb=conv.awb,
                        conversation_id=conv.id,
                        event_type="REMINDER_SENT",
                        detail={"language": conv.language},
                    )
                    summary["reminders_sent"] += 1
            elif not conv.needs_human:
                reminded_at = ensure_utc(conv.reminder_sent_at)
                if reminded_at is not None and (now - reminded_at).total_seconds() >= escalation_delay_seconds:
                    conv.status = "needs_human"
                    conv.needs_human = True
                    conv.outcome_action = "no_reply"
                    conv.escalation_reason = "no_reply_after_reminder"
                    await record_timeline_event(
                        session,
                        awb=conv.awb,
                        conversation_id=conv.id,
                        event_type="ESCALATED_NO_REPLY",
                        detail={"language": conv.language},
                    )
                    summary["escalated"] += 1

                    if voice_caller is not None:
                        shipment = await session.get(Shipment, conv.awb)
                        await voice_caller.trigger_outbound_call(
                            session,
                            awb=conv.awb,
                            conversation_id=conv.id,
                            language=conv.language,
                            brand=shipment.brand if shipment is not None else "Partner Brand",
                            reason_code=shipment.reason_code if shipment is not None else "CUSTOMER_NOT_REACHABLE",
                        )
                        conv.voice_call_triggered_at = now
                        summary["voice_calls_triggered"] += 1

        await session.commit()

    return summary
