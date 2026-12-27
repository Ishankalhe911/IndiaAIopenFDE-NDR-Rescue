from __future__ import annotations

import asyncio
import contextlib
import logging

from sqlalchemy import select

from app.agent.orchestrator import ConversationOrchestrator
from app.db.models import Conversation, Shipment
from app.db.session import get_session_factory
from app.services.reminders import sweep_no_reply_conversations
from app.services.voice_caller import VoiceCallAdapter
from app.settings import Settings
from app.tms.client import TmsClient
from app.tms.ingestion import poll_open_ndrs_once

logger = logging.getLogger(__name__)


class BackgroundWorkers:
    """Lightweight asyncio loops for TMS polling and no-reply reminder/voice sweeps."""

    def __init__(
        self,
        *,
        settings: Settings,
        tms_client: TmsClient,
        orchestrator: ConversationOrchestrator,
    ) -> None:
        self._settings = settings
        self._tms_client = tms_client
        self._orchestrator = orchestrator
        self._voice_caller = VoiceCallAdapter()
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        if self._tasks:
            return
        if self._settings.enable_auto_poll:
            self._tasks.append(asyncio.create_task(self._poller_loop(), name="tms-poller"))
        self._tasks.append(asyncio.create_task(self._reminder_loop(), name="reminder-sweeper"))
        logger.info("BackgroundWorkers started (%d loops, auto_poll=%s)", len(self._tasks), self._settings.enable_auto_poll)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        logger.info("BackgroundWorkers stopped")

    async def _poller_loop(self) -> None:
        interval = max(10, self._settings.poll_interval_seconds)
        while True:
            api_key = self._settings.tms_default_api_key.strip()
            if api_key:
                try:
                    factory = get_session_factory()
                    summary = await poll_open_ndrs_once(factory, self._tms_client, api_key)
                    if summary["newly_ingested"] > 0:
                        async with factory() as session:
                            subq = select(Conversation.awb)
                            ships = list(
                                (
                                    await session.execute(
                                        select(Shipment).where(
                                            Shipment.ndr_status == "open",
                                            Shipment.opted_out.is_(False),
                                            Shipment.awb.not_in(subq),
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            for ship in ships:
                                await self._orchestrator.start_conversation(
                                    session,
                                    awb=ship.awb,
                                    tms_api_key=api_key,
                                )
                except Exception as exc:  # noqa: BLE001 — keep worker loop alive
                    logger.warning("Poller loop iteration failed: %s", type(exc).__name__)
            await asyncio.sleep(interval)

    async def _reminder_loop(self) -> None:
        interval = min(60, max(10, self._settings.reminder_delay_seconds // 2))
        while True:
            try:
                await sweep_no_reply_conversations(
                    get_session_factory(),
                    reminder_delay_seconds=self._settings.reminder_delay_seconds,
                    escalation_delay_seconds=self._settings.escalation_delay_seconds,
                    voice_caller=self._voice_caller,
                )
            except Exception as exc:  # noqa: BLE001 — keep worker loop alive
                logger.warning("Reminder sweeper iteration failed: %s", type(exc).__name__)
            await asyncio.sleep(interval)
