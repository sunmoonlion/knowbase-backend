"""Identity concerns a publication. A delivery and an entitlement have other keys."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.domain.original_evidence import Origin, RelatedPublication
from app.domain.semantic_catalog import fingerprint
from app.domain.user_library import Description
from app.domain.vocabulary import EDITIONS, is_periodic, report_period

Decision = Literal["new", "forward", "correction", "review"]


class IdentityRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    label: str
    description: str
    fields: tuple[str, ...]
    calendar: tuple[str, ...] = ()
    instants: tuple[str, ...] = ()
    relations: bool = False


class PublicationRules(BaseModel):
    source: str
    revision: str
    digest: str
    rules: dict[str, IdentityRule]


@dataclass(frozen=True)
class Keys:
    source: str
    business: str
    terms: dict[str, str]
    related: str | None = None


def _instant(value: str) -> str:
    # Do not silently assume the receiving server's zone or truncate finer precision.
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        value,
    ) or value.endswith("-00:00"):
        raise ValueError
    return (
        datetime.fromisoformat(value).astimezone(UTC).isoformat().replace("+00:00", "Z")
    )


def positions(proof: Origin, description: Description) -> dict[str, str | None]:
    return {
        "issuer": proof.issuer,
        "publication": proof.publication,
        "revision": proof.revision,
        "corrects": proof.corrects,
        "document_type": description.doc_type,
        "subject": description.subject,
        "edition": description.edition,
        "period_start": description.period_start
        and description.period_start.isoformat(),
        "period_end": description.period_end and description.period_end.isoformat(),
        "disclosed_on": description.disclosed_on
        and description.disclosed_on.isoformat(),
    }


def keys(
    proof: Origin, rule: IdentityRule | None, description: Description, *, public: bool
) -> Keys | str:
    """A reason leaves the delivery open for review. Never infer missing values."""
    if rule is None:
        return "unknown_rule"
    if proof.related and (
        not rule.relations
        or proof.related.edition not in EDITIONS
        or proof.related.publication == proof.publication
    ):
        return "invalid_relation"
    if not proof.evidence:
        return "missing_evidence"
    if proof.kind == "response":
        # One private result archived by its request, without claiming a publication.
        if (
            public
            or proof.correction
            or proof.dimensions
            or any((proof.issuer, proof.publication, proof.revision))
        ):
            return "invalid_response"
        request = str(proof.handoff)
        digest = fingerprint(["response", request])
        return Keys(digest, digest, {"handoff": request})
    if not proof.issuer or not proof.publication or not proof.revision:
        return "missing_origin"
    if proof.correction and not proof.corrects:
        return "missing_predecessor"
    if proof.corrects == proof.revision:
        return "cyclic_correction"
    values = positions(proof, description)
    periodic = bool(description.doc_type and is_periodic(description.doc_type))
    if periodic != (proof.kind == "periodic"):
        return "wrong_type"
    if set(proof.dimensions) - (set(rule.fields) - set(values)):
        return "unknown_dimension"
    values.update(proof.dimensions)
    terms: dict[str, str] = {}
    for field in rule.fields:
        raw = values.get(field)
        if not raw:
            return "missing_" + field
        try:
            if field in rule.calendar and date.fromisoformat(raw).isoformat() != raw:
                return "invalid_" + field
            terms[field] = _instant(raw) if field in rule.instants else raw
        except (ValueError, OverflowError):
            return "invalid_" + field
    if periodic and description.period_end and description.doc_type:
        if report_period(description.doc_type, description.period_end.year) != (
            description.period_start,
            description.period_end,
        ):
            return "period_conflict"
    return Keys(
        fingerprint([proof.issuer, proof.publication, description.edition]),
        fingerprint([proof.kind, terms]),
        terms,
        fingerprint([proof.issuer, proof.related.publication, proof.related.edition])
        if proof.related
        else None,
    )


@dataclass(frozen=True)
class Prior:
    source: str
    business: str
    revision: str
    sha256: str
    previous: str | None
    disclosed: date | None
    related: RelatedPublication | None


def decide(
    proof: Origin,
    identity: Keys,
    sha256: str,
    disclosed: date | None,
    *,
    exact: Prior | None,
    latest: Prior | None,
) -> tuple[Decision, str]:
    # A late redelivery returns its own version, even after a correction.
    for previous in (latest, exact):
        if previous and (
            previous.source != identity.source or previous.business != identity.business
        ):
            return "review", "identity_conflict"
    if exact:
        if exact.sha256 != sha256:
            return "review", "conflicting_content"
        if (
            exact.previous != proof.corrects
            or exact.disclosed != disclosed
            or exact.related != proof.related
        ):
            return "review", "conflicting_evidence"
        return "forward", "same_revision"
    if not latest:
        if proof.correction:
            return "review", "predecessor_unknown"
        return "new", "first_release"
    if not proof.correction or proof.corrects != latest.revision:
        return "review", "unconfirmed_change"
    if latest.related != proof.related:
        return "review", "conflicting_evidence"
    if latest.disclosed and disclosed and disclosed < latest.disclosed:
        return "review", "out_of_order"
    return "correction", "explicit_correction"


class SourceRead(BaseModel):
    """No external URLs, entitlement details, credentials or private handoff ids."""

    channel: str | None
    issuer: str | None
    publication: str | None
    revision: str | None
    policy: str
    related: RelatedPublication | None
    decision: Literal["legacy", "new", "forward", "correction"]
    received: datetime


class SourcePage(BaseModel):
    sources: list[SourceRead]
    corrected: bool
    more: bool
