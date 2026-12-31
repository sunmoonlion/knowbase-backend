"""Prepare a verified supply handoff. Rights always remain with the recipient."""

import hashlib
import json
import re
from dataclasses import dataclass, replace
from datetime import date

from app.domain.original_evidence import Origin
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import (
    UserDataError,
    clean_name,
    kind_of,
    refused,
)
from app.domain.user_library import (
    PUBLIC_OWNER,
    ContentVersion,
    Description,
    License,
    Material,
    Rendition,
    check_license,
)
from app.domain.vocabulary import VOCAB_VERSION, format_of_media

MAX_PUBLIC_BYTES = 200 * 1024 * 1024
_CHANNEL = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
_CHANNEL_DOC = re.compile(r"^[A-Za-z0-9._:/-]{1,200}$")


def denied_scope() -> UserDataError:
    return UserDataError(
        403, "service_scope_denied", "only knowfeed delivers originals"
    )


@dataclass(frozen=True)
class Recipient:
    owner: str
    license: License
    description: Description
    entitlement: dict[str, object]

    @property
    def realm(self) -> str:
        if self.owner == PUBLIC_OWNER:
            return "disclosure"
        # Separate even two grants of the same owner. A new source cannot
        # silently extend permissions or renew revoked processing consent.
        return fingerprint([self.owner, self.entitlement["item_ref"]])


@dataclass(frozen=True)
class OriginalDelivery:
    origin: Origin
    name: str
    media: str
    content: bytes
    sha256: str
    channel: str
    channel_doc_id: str
    source_url: str | None

    @classmethod
    def prepare(
        cls,
        caller: str,
        origin: Origin,
        channel: str,
        channel_doc_id: str,
        name: str,
        content: bytes,
        source_url: str | None,
    ) -> "OriginalDelivery":
        if caller != "knowfeed":
            raise denied_scope()
        if not _CHANNEL.fullmatch(channel) or not _CHANNEL_DOC.fullmatch(
            channel_doc_id
        ):
            raise refused("channel_invalid", "channel or document id is invalid")
        if source_url is not None and not source_url.startswith(
            ("https://", "http://")
        ):
            raise refused("url_invalid", "source url is invalid")
        if not 0 < len(content) <= MAX_PUBLIC_BYTES:
            raise UserDataError(413, "too_large", "originals are at most 200 MB")
        filename = clean_name(name)
        return cls(
            origin,
            filename,
            kind_of(filename, content),
            content,
            hashlib.sha256(content).hexdigest(),
            channel,
            channel_doc_id,
            source_url,
        )

    def public(self, description: Description) -> Recipient:
        checked = replace(
            description,
            data_format=description.data_format or format_of_media(self.media),
            status="checked",
            vocab_version=VOCAB_VERSION,
        ).checked()
        return Recipient(PUBLIC_OWNER, "via_expert", checked, {})

    def private(
        self, beneficiaries: list[dict[str, object]], license_: str
    ) -> list[Recipient]:
        target_license = check_license(license_)
        recipients: dict[str, Recipient] = {}
        for beneficiary in beneficiaries:
            subject = beneficiary.get("subject")
            item_ref = beneficiary.get("item_ref")
            if (
                not isinstance(subject, str)
                or not subject
                or subject == PUBLIC_OWNER
                or not isinstance(item_ref, str)
                or not item_ref
            ):
                raise refused(
                    "beneficiary_invalid", "subject and item_ref are required"
                )
            prefill = beneficiary.get("prefill") or {}
            if not isinstance(prefill, dict):
                raise refused("description_invalid", "prefill must be an object")
            entitlement: dict[str, object] = {
                "item_ref": item_ref,
                "basis": _collected_basis(beneficiary.get("basis")),
            }
            if prefill.get("source_query"):
                entitlement["source_query"] = json.dumps(
                    prefill["source_query"],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            target = Recipient(
                subject,
                target_license,
                _collected_description(prefill, self.media),
                entitlement,
            )
            if target.realm in recipients:
                raise refused("beneficiary_invalid", "duplicate recipient")
            recipients[target.realm] = target
        if not recipients:
            raise refused("beneficiary_invalid", "a recipient is required")
        return list(recipients.values())

    def provenance(self, target: Recipient) -> dict[str, object]:
        return {
            "channel": self.channel,
            "channel_doc_id": self.channel_doc_id,
            "source_url": self.source_url,
            **target.entitlement,
        }

    def evidence(self, target: Recipient) -> dict[str, object]:
        return {
            "origin": self.origin.model_dump(mode="json"),
            "provenance": self.provenance(target),
            "name": self.name,
            "media": self.media,
            "license": target.license,
            "description": target.description.as_dict(),
        }


@dataclass(frozen=True)
class Delivered:
    material: Material
    version: ContentVersion
    created: bool
    readings: list[Rendition]

    def private_receipt(self, target: Recipient) -> dict[str, object]:
        ready: dict[str, Rendition] = {}
        for reading in self.readings:
            if reading.status == "ready" and (
                reading.kind not in ready
                or reading.rendition_no > ready[reading.kind].rendition_no
            ):
                ready[reading.kind] = reading
        return {
            "subject": target.owner,
            "item_ref": target.entitlement["item_ref"],
            "material_id": self.material.id,
            "version_no": self.version.version_no,
            "created": self.created,
            "has_readings": bool(ready),
            "readings": sorted(ready),
            "renditions": [
                {
                    "kind": r.kind,
                    "rendition_no": r.rendition_no,
                    "sha256": r.sha256,
                    "processor": r.processor,
                    "processor_version": r.processor_version,
                }
                for _, r in sorted(ready.items())
            ],
        }


def _collected_description(prefill: dict[str, object], media_type: str) -> Description:
    dates: dict[str, date | None] = {}
    for field in ("period_start", "period_end", "disclosed_on"):
        value = prefill.get(field)
        try:
            dates[field] = date.fromisoformat(value) if isinstance(value, str) else None
            if value is not None and dates[field] is None:
                raise ValueError("not a date")
        except ValueError:
            raise refused(
                "description_invalid", f"{field} must be an ISO date"
            ) from None

    def token(field: str) -> str | None:
        raw = prefill.get(field)
        if raw is not None and not isinstance(raw, str):
            raise refused("description_invalid", f"invalid {field}")
        return raw

    topics = prefill.get("topics")
    if topics is None:
        topics = []
    if not isinstance(topics, (list, tuple)) or not all(
        isinstance(x, str) for x in topics
    ):
        raise refused("description_invalid", "invalid topics")
    desc = Description(
        subject=token("subject"),
        doc_type=token("doc_type") or "other_text",
        period_start=dates["period_start"],
        period_end=dates["period_end"],
        disclosed_on=dates["disclosed_on"],
        edition=token("edition") or "full",
        topics=tuple(topics),
        data_format=format_of_media(media_type),
        status="checked",
        vocab_version=VOCAB_VERSION,
    )
    return desc.checked()


def _collected_basis(value: object) -> dict[str, object] | None:
    """受益人的合规依据，只认 knowfeed 交来的两种：确认单（`confirmation_id` +
    `item_id`）或订阅（`subscription_id` + `revision`）；不带就是没有。别的形状拒收，
    不原样写进出处。"""
    if value is None:
        return None
    if isinstance(value, dict):
        if set(value) == {"confirmation_id", "item_id"} and all(
            isinstance(value[k], str) and 0 < len(value[k]) <= 255 for k in value
        ):
            return dict(value)
        if (
            set(value) == {"subscription_id", "revision"}
            and isinstance(value["subscription_id"], str)
            and 0 < len(value["subscription_id"]) <= 255
            and type(value["revision"]) is int
            and value["revision"] >= 1
        ):
            return dict(value)
    raise refused("beneficiary_invalid", "basis is a confirmation or a subscription")
