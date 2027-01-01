"""Prepare personal uploads and the content versions shared with incoming deliveries."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from app.application.ports.user_data import FirstPageReader, UserObjects
from app.domain.classification import Catalog
from app.domain.recognition import Recognition, recognize
from app.domain.user_data import (
    MAX_ITEM_BYTES,
    UserDataError,
    clean_name,
    kind_of,
    refused,
)
from app.domain.user_library import (
    ContentVersion,
    Description,
    Holding,
    LogEntry,
    Material,
    Use,
    check_license,
    license_rank,
    processing_use,
    version_object_key,
)
from app.domain.vocabulary import (
    VOCAB_VERSION,
    format_of_media,
)


@dataclass(frozen=True)
class UploadPreparation:
    objects: UserObjects
    prefix: str
    now: Callable[[], datetime]
    new_id: Callable[[], str]
    first_page: FirstPageReader | None

    async def recognize(
        self, name: str | None, content: bytes, *, catalog: Catalog
    ) -> Recognition:
        """选文件后先识别描述（文件名、首页文字、表头），交本人确认或改
        （0044 第 2.3 节）。

        识别过程不另存文件或抽取的文字。
        """
        filename = clean_name(name)
        media_type = kind_of(filename, content)
        if not content:
            raise refused("empty", "file is empty")
        if len(content) > MAX_ITEM_BYTES:
            raise UserDataError(413, "too_large", "file is larger than 50 MB")
        text = (
            await asyncio.to_thread(self.first_page, media_type, content)
            if self.first_page
            else ""
        )
        return recognize(
            filename,
            text,
            format_of_media(media_type),
            catalog=catalog,
        )

    async def prepare_upload(
        self,
        subject: str,
        name: str | None,
        content: bytes,
        description: Description | None,
        confirm: bool,
        license_: str,
        attest: bool,
        process: bool,
        catalog: Catalog,
        object_key: str,
    ) -> tuple[Material, ContentVersion, Holding, list[Use], list[LogEntry]]:
        """Prepare the confirmed item with its reserved object key."""
        filename = clean_name(name)
        media_type = kind_of(filename, content)
        license_value = check_license(license_)
        if license_rank(license_value) > license_rank("self") and not attest:
            raise refused("attest_required", "raising the license needs an attestation")
        checked = self.description(description, media_type, confirm)
        checked.affiliations(catalog)
        recognition = await self.recognize(filename, content, catalog=catalog)
        material_id = self.new_id()
        now = self.now()
        version = self.content_version(
            subject, material_id, 1, media_type, content, now, object_key
        )
        material = Material(
            id=material_id,
            owner=subject,
            name=filename,
            content_origin="upload",
            license=license_value,
            description=checked,
            current_version=1,
            created_at=now,
        )
        holding = Holding(
            id=self.new_id(),
            subject=subject,
            material_id=material_id,
            basis="upload",
            license=license_value,
            created_at=now,
        )
        logs = [
            LogEntry(
                "recognized",
                {},
                {**recognition.as_log(), "confirmed": confirm},
            )
        ]
        if license_rank(license_value) > license_rank("self"):
            logs.append(
                LogEntry(
                    "license",
                    {"license": None},
                    {"license": license_value, "attested": attest, "at": "upload"},
                )
            )
        uses = []
        if process:
            uses.append(self.processing_basis(subject, version))
        return material, version, holding, uses, logs

    def processing_basis(self, subject: str, version: ContentVersion) -> Use:
        return Use(
            id=self.new_id(),
            subject=subject,
            use=processing_use(version.id),
            scope={"by_reading": True},
            created_at=self.now(),
            created_via="user",
            material_id=version.material_id,
            version_no=version.version_no,
        )

    def content_version(
        self,
        subject: str,
        material_id: str,
        version_no: int,
        media_type: str,
        content: bytes,
        now: datetime,
        object_key: str | None,
    ) -> ContentVersion:
        version_id = self.new_id()
        if object_key is None:
            # Direct deliveries have no staged item or reviewed object.
            object_key = version_object_key(
                self.prefix, subject, material_id, version_no
            )
            if version_no > 1:
                object_key += "/" + version_id
        return ContentVersion(
            id=version_id,
            material_id=material_id,
            version_no=version_no,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            media_type=media_type,
            object_key=object_key,
            created_at=now,
            created_by=subject,
        )

    @staticmethod
    def description(
        given: Description | None, media_type: str, confirm: bool
    ) -> Description:
        base = given or Description()
        filled = replace(
            base,
            data_format=base.data_format or format_of_media(media_type),
            status="confirmed" if confirm else "unconfirmed",
            vocab_version=VOCAB_VERSION,
        )
        return filled.checked()
