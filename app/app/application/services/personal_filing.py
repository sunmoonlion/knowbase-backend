"""Per-file owner decisions. A delivery receipt is valid even after access ends."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from app.application.ports.user_data import UserObjects
from app.application.ports.user_library import UserLibraryRepository
from app.application.ports.user_runs import UserRunRepository
from app.domain.personal_filing import Delivery, Filing, digest
from app.domain.user_data import (
    UserDataError,
    check_size,
    clean_name,
    conflict,
    kind_of,
    not_found,
    refused,
)
from app.domain.user_library import (
    ContentVersion,
    Description,
    Holding,
    License,
    Material,
    check_license,
    license_rank,
    version_object_key,
)
from app.domain.user_runs import denied
from app.domain.vocabulary import VOCAB_VERSION, format_of_media


class PersonalFilings:
    def __init__(
        self,
        library: UserLibraryRepository,
        runs: UserRunRepository,
        objects: UserObjects,
        prefix: str,
        clock: Callable[[], datetime],
        new_id: Callable[[], str],
    ):
        self.library, self.runs, self.objects = library, runs, objects
        self.prefix, self.now, self.new_id = prefix, clock, new_id

    async def history(
        self, subject: str, material_id: str
    ) -> tuple[Material, License, list[tuple[str, int]]]:
        source = await self.library.get_material(material_id)
        if (
            source is None
            or source.owner != subject
            or not source.live
            or not source.in_output_zone
        ):
            raise not_found()
        record = await self.runs.output(source.id)
        prov = source.provenance or {}
        if (
            not record
            or record.owner != subject
            or record.evidence
            or record.caller != "knowbench"
            or prov.get("evidence")
        ):
            raise denied(
                "evidence_only", "Only an owned historical deliverable can be saved"
            )
        if prov.get("can_retain") is False:
            raise denied("retention_denied", "Retention is not permitted")
        cap, pins = await self.limits(subject, prov)
        return source, cap, pins

    async def convert(
        self,
        subject: str,
        material_id: str,
        *,
        operation: UUID,
        name: str | None = None,
        license_: str = "self",
        attest: bool = False,
    ) -> tuple[Material, ContentVersion]:
        source, cap, pins = await self.history(subject, material_id)
        target = check_license(license_)
        if license_rank(target) > license_rank(cap):
            raise refused("license_above_upstream", f"upstream allows at most {cap}")
        if target != "self" and not attest:
            raise refused("attest_required", "raising the license needs an attestation")
        filename = clean_name(name or source.name)
        old = await self.library.version(source.id, source.current_version)
        if old is None:
            raise not_found("version")
        origin = f"history:{source.id}:{old.version_no}"
        fingerprint = digest(
            dict(
                origin=origin,
                sha256=old.sha256,
                name=filename,
                license=target,
                attest=attest,
            )
        )
        prior = await self.runs.filing(subject, operation=operation, origin=origin)
        if prior:
            return await self.entry(subject, prior.verify(origin, fingerprint))
        content = await self.objects.get(old.object_key)
        if hashlib.sha256(content).hexdigest() != old.sha256:
            raise UserDataError(
                503, "storage_mismatch", "stored content does not match"
            )
        receipt = await self._save(
            subject,
            operation,
            origin,
            fingerprint,
            filename,
            content,
            old.media_type,
            source.description,
            target,
            {
                "converted_from": source.id,
                "converted_version": old.version_no,
                "source": dict(source.provenance or {}),
            },
            pins,
        )
        return await self.entry(subject, receipt)

    async def entry(
        self, subject: str, receipt: Filing
    ) -> tuple[Material, ContentVersion]:
        item = await self.library.get_material(receipt.material_id)
        if (
            not item
            or not item.live
            or item.owner != subject
            or not any(
                h.covers(receipt.version_no)
                for h in await self.library.holdings_of(subject, item.id)
            )
        ):
            raise not_found()
        version = await self.library.version(item.id, receipt.version_no)
        if not version or version.sha256 != receipt.sha256:
            raise not_found("version")
        return item, version

    async def workspace(
        self,
        subject: str,
        file: Delivery,
        *,
        operation: UUID | None = None,
        content: bytes | None = None,
    ) -> Filing | None:
        if subject != file.beneficiary:
            raise denied("beneficiary_mismatch", "Not this owner")
        data = file.model_dump(mode="json", exclude_none=True)
        fingerprint = digest(data)
        receipt = await self.runs.filing(
            subject, operation=operation, origin=file.origin
        )
        if content is not None and hashlib.sha256(content).hexdigest() != file.sha256:
            raise conflict("filing_conflict", "File no longer matches the delivery")
        if receipt:
            return receipt.verify(file.origin, fingerprint)
        if not file.can_retain:
            raise denied("retention_denied", "This delivery cannot be retained")
        name = clean_name(file.name)
        _, pins = await self.limits(subject, data)
        if content is None:
            return None
        if operation is None:
            raise refused("operation_required", "Owner's confirmation required")
        media = kind_of(name, content)
        description = Description(
            data_format=format_of_media(media), vocab_version=VOCAB_VERSION
        )
        return await self._save(
            subject,
            operation,
            file.origin,
            fingerprint,
            name,
            content,
            media,
            description,
            "self",
            {
                "caller": "knowbench",
                "workspace": data,
            },
            pins,
        )

    async def _save(
        self,
        subject: str,
        operation: UUID,
        origin: str,
        fingerprint: str,
        name: str,
        content: bytes,
        media: str,
        description: Description,
        license_: License,
        provenance: dict[str, object],
        pins: list[tuple[str, int]],
    ) -> Filing:
        check_size(len(content), await self.library.bytes_used(subject))
        new_id = self.new_id()
        now = self.now()
        key = version_object_key(self.prefix, subject, new_id, 1)
        sha = hashlib.sha256(content).hexdigest()
        version = ContentVersion(
            self.new_id(), new_id, 1, sha, len(content), media, key, now, subject
        )
        material = Material(
            new_id,
            subject,
            name,
            "output",
            license_,
            description,
            1,
            now,
            provenance={
                **provenance,
                "inputs": [{"material_id": m, "version_no": n} for m, n in pins],
            },
        )
        holding = Holding(self.new_id(), subject, new_id, "convert", license_, now)
        receipt = Filing(
            operation=operation,
            origin=origin,
            request_digest=fingerprint,
            material_id=new_id,
            version_no=1,
            sha256=sha,
            created_at=now,
        )
        await self.objects.put(key, content, media)
        try:
            saved = await self.runs.file_personal(
                receipt, material, version, holding, pins
            )
        except UserDataError:
            # Only discard a staged copy after a definite rejection.
            await self.objects.delete(key)
            raise
        if saved.material_id != new_id:
            await self.objects.delete(key)
        return saved

    async def limits(
        self, subject: str, prov: dict[str, object]
    ) -> tuple[License, list[tuple[str, int]]]:
        """Keep constraints from inputs, grant records and overlapping sessions.
        Missing provenance can only restrict use, never expand it.
        """
        set_id = prov.get("input_set_id")
        grant_ref = prov.get("grant_ref")
        pins: set[tuple[str, int]] = set()
        cap: License = "sale" if set_id or grant_ref else "self"
        if set_id:
            input_set = await self.runs.input_set(str(set_id))
            if input_set is None:
                cap = "self"
            else:
                pins.update((p.material_id, p.version_no) for p in input_set.pins)
        window = _task_window(prov)
        if window or grant_ref:
            pins.update(
                await self.runs.filing_constraints(
                    subject,
                    ref=str(grant_ref) if grant_ref else None,
                    session_window=window,
                )
            )
        if pins:
            cap = min(
                cap,
                await self.runs.retention_ceiling(subject, sorted(pins)),
                key=license_rank,
            )
        return cap, sorted(pins)


def _task_window(prov: dict[str, object]) -> tuple[datetime, datetime] | None:
    """出处里记的委托起止；缺一头或写坏了就当没有。"""
    started, finished = prov.get("task_started_at"), prov.get("task_finished_at")
    if not isinstance(started, str) or not isinstance(finished, str):
        return None
    try:
        return datetime.fromisoformat(started), datetime.fromisoformat(finished)
    except ValueError:
        return None
