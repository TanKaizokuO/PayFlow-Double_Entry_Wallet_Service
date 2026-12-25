"""Outbox publisher loop and its idempotent consumer."""

import httpx

from payflow.core.clock import utcnow
from payflow.core.context import request_id_var
from payflow.core.db import transaction
from payflow.core.faults import OUTBOX_AFTER_CLAIM, fault_point
from payflow.core.logging import get_logger
from payflow.repositories import outbox as outbox_repo
from payflow.repositories.outbox import OutboxRow
from payflow.services import outbox

CONSUMER_NAME = "fake_notifier"
BATCH_SIZE = 100
WEBHOOK_TIMEOUT_S = 5.0

logger = get_logger(__name__)


class FakeNotifier:
    """A stand-in notification service that handles each event id once.

    The dedupe row and the delivery share one transaction: a failed delivery rolls the row back.
    A crash after a webhook POST but before the commit sends it again, so the receiver gets the
    event id as ``Idempotency-Key``.
    """

    def __init__(self, webhook_url: str = "", client: httpx.AsyncClient | None = None) -> None:
        self.webhook_url = webhook_url
        self.client = client

    async def __call__(self, event: OutboxRow) -> None:
        token = request_id_var.set(event.request_id)
        try:
            async with transaction() as conn:
                first = await outbox_repo.record_consumed(
                    conn, event_id=event.id, consumer=CONSUMER_NAME, now=utcnow()
                )
                if not first:
                    logger.info(
                        "duplicate_skipped", event_id=str(event.id), request_id=event.request_id
                    )
                    return
                if self.webhook_url:
                    await self._post(event)
                logger.info(
                    "notification_sent",
                    event_id=str(event.id),
                    event_type=event.event_type,
                    request_id=event.request_id,
                )
        finally:
            request_id_var.reset(token)

    async def _post(self, event: OutboxRow) -> None:
        headers = {"Idempotency-Key": str(event.id)}
        if event.request_id:
            headers["X-Request-ID"] = event.request_id
        body = {
            "id": str(event.id),
            "type": event.event_type,
            "aggregate_type": event.aggregate_type,
            "aggregate_id": event.aggregate_id,
            "data": event.payload,
        }
        client = self.client or httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_S)
        try:
            response = await client.post(self.webhook_url, json=body, headers=headers)
            response.raise_for_status()
        finally:
            if self.client is None:
                await client.aclose()


async def run_once(consumer: outbox.Consumer | None = None, batch_size: int = BATCH_SIZE) -> int:
    """Claim and publish one batch. Returns the number of events marked sent."""
    batch = await outbox.claim_batch(batch_size)
    sent = 0
    if batch:
        await fault_point(OUTBOX_AFTER_CLAIM)
        sent = (await outbox.publish(batch, consumer or FakeNotifier())).sent
    await outbox.refresh_pending_gauge()
    return sent
