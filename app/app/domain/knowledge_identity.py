"""Identity concerns a publication. A delivery and an entitlement have other keys."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.domain.original_evidence import Origin
from app.domain.semantic_catalog import fingerprint
from app.domain.user_library import Description
from app.domain.vocabulary import is_periodic, report_period

Decision = Literal["new", "forward", "correction", "review"]


class IdentityRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    label: str
    description: str
    fields: tuple[str, ...]
    calendar: tuple[str, ...] = ()


@dataclass(frozen=True)
class Keys:
    source: str
    business: str
    terms: dict[str, str]


def keys(
    proof: Origin, rule: IdentityRule, description: Description, *, public: bool
) -> Keys | str:
    """A reason leaves the delivery open for review. Never infer missing values."""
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
    values = {
        "issuer": proof.issuer,
        "publication": proof.publication,
        "document_type": description.doc_type,
        "subject": description.subject,
        "edition": description.edition,
        "period_start": description.period_start
        and description.period_start.isoformat(),
        "period_end": description.period_end and description.period_end.isoformat(),
    }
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
        if field in rule.calendar:
            try:
                if date.fromisoformat(raw).isoformat() != raw:
                    return "invalid_" + field
            except ValueError:
                return "invalid_" + field
        terms[field] = raw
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
    )


@dataclass(frozen=True)
class Prior:
    source: str
    business: str
    revision: str
    sha256: str
    previous: str | None
    disclosed: date | None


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
        if exact.previous != proof.corrects or exact.disclosed != disclosed:
            return "review", "conflicting_evidence"
        return "forward", "same_revision"
    if not latest:
        if proof.correction:
            return "review", "predecessor_unknown"
        return "new", "first_release"
    if not proof.correction or proof.corrects != latest.revision:
        return "review", "unconfirmed_change"
    if latest.disclosed and disclosed and disclosed < latest.disclosed:
        return "review", "out_of_order"
    return "correction", "explicit_correction"


class SourceRead(BaseModel):
    """No external URLs, entitlement details, credentials or private handoff ids."""

    channel: str | None
    issuer: str | None
    publication: str | None
    revision: str | None
    decision: Literal["legacy", "new", "forward", "correction"]
    received: datetime


class SourcePage(BaseModel):
    sources: list[SourceRead]
    corrected: bool
    more: bool
