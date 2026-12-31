import uuid

from app.domain.original_evidence import Origin


def report_origin(issuer="600519.SH", revision=1, handoff=None):
    return Origin(
        handoff=handoff
        or uuid.uuid5(uuid.NAMESPACE_URL, f"report/{issuer}/{revision}"),
        kind="periodic",
        issuer=issuer,
        publication="annual-2025",
        revision=str(revision),
        evidence=f"archive/{issuer}/{revision}",
        correction=revision > 1,
        corrects=str(revision - 1) if revision > 1 else None,
    )


def private_origin():
    return Origin(handoff=uuid.UUID(int=385), kind="response", evidence="request/385")


def header(origin):
    return {"X-SunMoon-Origin": origin.model_dump_json()}
