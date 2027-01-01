"""An intake editor can revise public affiliations, never the source document."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select

from app.application.dto import governed_editions as m
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.semantic_catalog import fingerprint
from app.domain.specialty_display import affiliation_paths
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataMaterialLog as Log,
)
from app.infrastructure.models.user_data import (
    UserDataVersion as Version,
)
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.user_library import item_description


def _actor(a: Assigned) -> str:
    a.actor_scope()
    if a.duty != "knowbase.intake":
        raise ForbiddenError()
    return str(a.operator.actor_id)


async def receipt(a: Assigned, operation: UUID) -> m.Receipt:
    review = await a.db.scalar(
        select(Log.review)
        .join(Item, Log.item_id == Item.id)
        .where(
            Log.id == operation,
            Log.actor == _actor(a),
            Item.owner_subject == PUBLIC_OWNER,
            Item.purged_at.is_(None),
        )
    )
    if not review or "edition" not in review:
        raise NotFoundError()
    return m.Receipt.model_validate(review)


async def compare(
    a: Assigned, key: UUID, edit: m.Edit
) -> tuple[Item, dict[str, list[str]], m.Comparison]:
    _actor(a)
    catalog_now = await catalog(a.db, writing=True)
    item = await a.db.scalar(
        select(Item)
        .join(Version, Version.item_id == Item.id)
        .where(
            Version.id == key,
            Version.version_no == Item.current_version,
            Item.owner_subject == PUBLIC_OWNER,
            Item.purged_at.is_(None),
            Item.disabled_at.is_(None),
            Item.deleted_at.is_(None),
        )
        .with_for_update(of=Item)
    )
    if not item:
        raise NotFoundError()
    if (
        item.description_revision != edit.revision
        or edit.selection.revision != catalog_now.revision
    ):
        raise AppException("description_changed", 409)
    try:
        groups = catalog_now.group(edit.selection)
    except ValueError as error:
        raise AppException("classification_invalid", 422) from error
    if (
        item.affiliations == groups
        and item.classification_revision == catalog_now.revision
    ):
        raise AppException("description_unchanged", 409)
    signature = fingerprint(
        [
            str(key),
            item.sha256,
            item.description_revision,
            item.affiliations,
            catalog_now.revision,
            groups,
        ]
    )
    return (
        item,
        groups,
        m.Comparison(
            signature=signature,
            before=affiliation_paths(catalog_now, item.affiliations),
            after=affiliation_paths(catalog_now, groups),
        ),
    )


async def save(a: Assigned, key: UUID, cmd: m.Confirm) -> m.Receipt:
    actor = _actor(a)
    async with a.db.begin():
        await a.db.execute(
            select(func.pg_advisory_xact_lock(4914, func.hashtext(str(cmd.operation))))
        )
        existing = await a.db.get(Log, cmd.operation)
        request = fingerprint([str(key), cmd.model_dump(mode="json")])
        if existing:
            if (
                not existing.review
                or existing.review.get("request") != request
                or existing.actor != actor
            ):
                raise AppException("description_operation", 409)
            return await receipt(a, cmd.operation)
        item, groups, view = await compare(a, key, cmd)
        if view.signature != cmd.signature:
            raise AppException("description_changed", 409)
        before = item_description(item).as_dict()
        item.description_revision += 1
        item.classification_revision = cmd.selection.revision
        item.affiliations = groups
        result = m.Receipt(
            **view.model_dump(),
            edition=key,
            operation=cmd.operation,
            revision=item.description_revision,
            reason=cmd.reason,
            at=datetime.now(UTC),
        )
        a.db.add(
            Log(
                id=result.operation,
                item_id=item.id,
                at=result.at,
                actor=actor,
                what="description",
                before=before,
                after=item_description(item).as_dict(),
                review={
                    **result.model_dump(mode="json"),
                    "material_id": str(item.id),
                    "version": item.current_version,
                    "digest": view.signature,
                    "request": request,
                },
            )
        )
        return result
