"""KnowBase browser locations. No bearer token, document text or free-text search."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from app.domain.cross_app import UPLOAD_REF

UUID_PATH = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")

# Scope conflicts must reach their owner intact. In particular, do not pick the
# first consent or subscription revision out of an ambiguous address.
RETURN_FIELDS = {
    "library": (
        "category",
        "material",
        "version_no",
        "holding_id",
        "displayOperation",
        "folder",
        "folderOperation",
        "markOperation",
        "favoriteOperation",
        "recycleOperation",
        "readingOperation",
        "descriptionOperation",
        "organizationOperation",
        "organization_work",
        "correction",
        "feedback",
        "verification",
        "method_kind",
        "method_holding",
    ),
    "contributions": ("material", "version", "application", "operation", "after"),
    "consents": (
        "material_id",
        "version_no",
        "view",
        "withdrawal",
        "shareOperation",
        "authorization_id",
        "kind",
        "state",
        "days",
    ),
    "subscriptions": ("subscription", "revision"),
    "upload": ("from", "ref", "batch", "folder"),
    "resume": ("ref",),
    "settings": ("preferenceOperation",),
    "supply": ("line",),
}
WEB_RETURN_PATHS = ",".join(
    f"/{locale}/{page}" for page in RETURN_FIELDS for locale in ("zh-CN", "en")
)


def web_return(value: str, fallback: str) -> str:
    """Narrow a profile-approved location before storing it and after SSO."""
    parsed = urlsplit(value)
    parts = parsed.path.split("/")
    if len(parts) < 3 or parts[1] not in ("zh-CN", "en"):
        return fallback
    page = parts[2]
    if page == "supply":
        if len(parts) != 4 or not UUID_PATH.fullmatch(parts[3]):
            return fallback
    elif len(parts) != 3 or page not in RETURN_FIELDS:
        return fallback
    fields = RETURN_FIELDS[page]
    entries = parse_qsl(parsed.query, keep_blank_values=True)
    params = [(k, v) for k, v in entries if k in fields]
    loc = dict(params)
    if page == "supply" and params:
        line = loc["line"]
        if len(params) != 1 or not UUID_PATH.fullmatch(line) or line == parts[3]:
            return fallback
    if page in {"library", "upload", "resume", "settings"} and len(loc) != len(params):
        return parsed.path
    if (
        page == "consents"
        and "shareOperation" in loc
        and (
            len(loc) != len(params)
            or "withdrawal" in loc
            or not UUID_PATH.fullmatch(loc["shareOperation"])
        )
    ):
        return parsed.path
    if page == "contributions" and loc:
        if len(loc) != len(params):
            return parsed.path
        if set(loc) == {"material", "version"}:
            if not UUID_PATH.fullmatch(loc["material"]) or not re.fullmatch(
                r"[1-9][0-9]{0,8}", loc["version"]
            ):
                return parsed.path
        elif (
            len(loc) != 1
            or not loc.keys() <= {"application", "operation", "after"}
            or not UUID_PATH.fullmatch(next(iter(loc.values())))
        ):
            return parsed.path
    if page == "settings" and not UUID_PATH.fullmatch(
        loc.get("preferenceOperation", "")
    ):
        return parsed.path
    if page == "resume" and not UUID_PATH.fullmatch(loc.get("ref", "")):
        return parsed.path
    if page == "upload" and (
        (
            ("from" in loc or "ref" in loc)
            and (
                loc.get("from") != "knowbench"
                or not UPLOAD_REF.fullmatch(loc.get("ref", ""))
            )
        )
        or any(
            k in loc and not UUID_PATH.fullmatch(loc[k]) for k in ("batch", "folder")
        )
        or ("folder" in loc and "from" in loc)
    ):
        return parsed.path
    if page == "library":
        if "organization_work" in loc and len(loc) != 1:
            return parsed.path
        if "verification" in loc and (
            len(loc) != 1
            or not re.fullmatch(
                UUID_PATH.pattern + r"\.[1-9][0-9]{0,8}\.(0|[1-9][0-9]?|1[0-9]{2})",
                loc["verification"],
            )
        ):
            return parsed.path
        for field in ("correction", "feedback"):
            if field in loc and (len(loc) != 1 or not UUID_PATH.fullmatch(loc[field])):
                return parsed.path
        if "method_kind" in loc or "method_holding" in loc:
            if (
                loc.get("method_kind") not in {"tool", "expert"}
                or loc.keys() - {"method_kind", "method_holding"}
                or (
                    "method_holding" in loc
                    and not UUID_PATH.fullmatch(loc["method_holding"])
                )
            ):
                return parsed.path
        if (
            (
                "material" in loc
                and ("from", "knowmart") in entries
                and "holding_id" not in loc
            )
            or (
                any(
                    key in loc and not UUID_PATH.fullmatch(loc[key])
                    for key in (
                        "displayOperation",
                        "folderOperation",
                        "markOperation",
                        "favoriteOperation",
                        "recycleOperation",
                        "readingOperation",
                        "descriptionOperation",
                        "organizationOperation",
                        "organization_work",
                    )
                )
            )
            or ("descriptionOperation" in loc and "material" not in loc)
            or (
                "folder" in loc
                and loc["folder"] != "unfiled"
                and not UUID_PATH.fullmatch(loc["folder"])
            )
            or (
                "material" in loc
                and not re.fullmatch(r"[A-Za-z0-9-]{1,64}", loc["material"])
            )
            or (
                "category" in loc and not re.fullmatch(r"[a-z_]{1,32}", loc["category"])
            )
            or (
                "holding_id" in loc
                and (
                    "version_no" not in loc
                    or not UUID_PATH.fullmatch(loc["holding_id"])
                )
            )
            or (
                "version_no" in loc
                and (
                    "material" not in loc
                    or not re.fullmatch(r"[1-9][0-9]{0,8}", loc["version_no"])
                )
            )
        ):
            return parsed.path
    query = urlencode(params)
    return parsed.path + ("?" + query if query else "")
