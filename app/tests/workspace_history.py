"""Seed an immutable pre-cutover output without reopening its retired write API."""

import hashlib

from app.application.services.user_run_service import UserRunService
from app.domain.user_data import kind_of
from app.domain.user_library import (
    ContentVersion,
    Description,
    Holding,
    Material,
    version_object_key,
)
from app.domain.user_runs import Output
from app.domain.vocabulary import VOCAB_VERSION, format_of_media


async def historical_output(
    service: UserRunService,
    owner: str,
    task: str,
    run: str,
    name: str,
    content: bytes,
    *,
    provenance: dict[str, object] | None = None,
) -> tuple[Material, ContentVersion]:
    now = service.now()
    ref = service.new_id()
    key = version_object_key(service.prefix, owner, ref, 1)
    media = kind_of(name, content)
    await service.objects.put(key, content, media)
    file = ContentVersion(
        service.new_id(),
        ref,
        1,
        hashlib.sha256(content).hexdigest(),
        len(content),
        media,
        key,
        now,
        "knowbench",
    )
    source = {
        "caller": "knowbench",
        "task_ref": task,
        "run_ref": run,
        "evidence": False,
        **(provenance or {}),
    }
    item = Material(
        ref,
        owner,
        name,
        "output",
        "self",
        Description(data_format=format_of_media(media), vocab_version=VOCAB_VERSION),
        1,
        now,
        provenance=source,
    )
    held = Holding(service.new_id(), owner, ref, "output", "self", now)
    record = Output(ref, owner, "knowbench", task, run, name, False, now)
    return await service.runs.add_output(item, file, held, record), file
