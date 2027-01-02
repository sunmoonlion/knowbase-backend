"""Version details open a disclosure. My contributions restores decisions by number."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Query

from app.application.dto import contributions as m
from app.infrastructure.repositories import contributions
from app.interfaces.endpoints.sharing import Actor

router = APIRouter(prefix="/contributions")


@router.get("")
async def my_contributions(a: Actor, q: Annotated[m.Position, Query()]) -> m.Page:
    return await contributions.list_applications(a, q)


@router.post("")
async def contribution_action(
    a: Actor, body: Annotated[m.Save | m.Decision, Body(discriminator="action")]
) -> m.Receipt:
    return await contributions.apply(a, body)


@router.get("/receipts/{operation}")
async def contribution_receipt(a: Actor, operation: UUID) -> m.Receipt:
    return await contributions.receipt(a, operation)


@router.get("/{application}")
async def contribution(a: Actor, application: UUID) -> m.Detail:
    return await contributions.detail(a, application)
