"""Dedicated JSON-only workflow workers; no legacy fan-out, beat or model execution."""
import asyncio

from celery import Celery
from celery.signals import worker_init
from kombu import Queue

from app.config import get_settings
from app.queue_transport import transport_options
from app.workflow_queue import QUEUES

cfg = get_settings()
celery = Celery("tracecase-delivery", broker=cfg.delivery_broker or None)
celery.conf.update(task_serializer="json", accept_content=["json"], result_serializer="json",
    task_ignore_result=True, task_acks_late=True, task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1, broker_connection_retry_on_startup=True, broker_connection_timeout=2,
    broker_transport_options=transport_options(cfg.delivery_broker_url, 2, visibility_timeout=600),
    task_queues=tuple(Queue(name, routing_key=name, durable=True) for name in QUEUES.values()) if cfg.delivery_broker_url else None,
    task_default_queue="tp.delivery.control", task_create_missing_queues=not bool(cfg.delivery_broker_url),
    task_default_delivery_mode="persistent",
    task_publish_retry=False, timezone="UTC", worker_hijack_root_logger=False)


@worker_init.connect
def preflight(**kwargs):
    if not cfg.enable_delivery_queue or not cfg.local_workflow_only:
        raise SystemExit("DELIVERY_QUEUE_PROFILE_REQUIRED")
    from app.db import init_db
    asyncio.run(init_db())


@celery.task(name="tracecase.delivery.execute", acks_late=True, reject_on_worker_lost=True, ignore_result=True)
def execute(dispatch_id, generation, epoch, contract_sha256):
    from app.workflow_queue import execute as run
    return asyncio.run(run({"dispatch_id": dispatch_id, "generation": generation,
                           "epoch": epoch, "contract_sha256": contract_sha256}))


@celery.task(name="tracecase.delivery.reconcile", ignore_result=True)
def reconcile():
    from app.db import db_session
    from app.workflow_queue import reconcile as scan

    async def work():
        async with db_session(fenced=False) as session:
            return await scan(session)
    return asyncio.run(work())
