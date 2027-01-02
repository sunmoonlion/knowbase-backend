"""Knowledge domain extension for the shared durable task runtime."""

import uuid
from functools import partial

from app.infrastructure.messaging.durable_tasks import Handler


async def ingest(session, payload):
    from app.infrastructure.messaging.index_delivery import (
        process_ingestion_job,
    )

    generation, step = payload.get("generation"), payload.get("step")
    if (
        type(generation) is not int
        or type(step) is not int
        or generation < 0
        or step < 0
    ):
        raise ValueError("legacy or invalid ingestion command requires investigation")
    await process_ingestion_job(
        session,
        ingestion_id=uuid.UUID(payload["ingestion_id"]),
        generation=generation,
        step=step,
    )


def get_delivery_handlers() -> dict[str, Handler]:
    from app.infrastructure.messaging.reading_inbox import notify
    from app.infrastructure.repositories import (
        object_feedback,
        object_matching,
        object_scans,
        object_verdicts,
    )
    from app.infrastructure.repositories import standard_batches as batches
    from app.infrastructure.repositories.contribution_record import NOTIFY as REVIEW
    from app.infrastructure.repositories.reading_corrections import NOTIFY
    from app.infrastructure.repositories.sharing import NOTIFY as SHARE

    return {
        "knowledge.ingest.v1": ingest,
        NOTIFY: partial(notify, source="correction"),
        SHARE: partial(notify, source="sharing"),
        REVIEW: partial(notify, source="contribution"),
        object_feedback.NOTIFY: partial(notify, source="object_feedback"),
        object_verdicts.ADOPT: object_verdicts.adopt,
        object_scans.EXAMINE: object_matching.examine,
        object_scans.RECONCILE: object_matching.reconcile,
        batches.DISPATCH: batches.dispatch,
        batches.CALCULATE: batches.calculate,
    }
