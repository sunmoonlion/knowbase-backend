"""Personal locators. Neither the locator nor its receipt is a grant."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.user_library import Basis


class FavoriteDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: UUID
    material_id: UUID
    version_no: int = Field(strict=True, ge=1, le=2147483647)
    revision: int = Field(strict=True, ge=0, le=2147483646)


class FavoriteReceipt(FavoriteDecision):
    saved: bool


class PublicCard(BaseModel):
    material_id: UUID
    name: str
    version_no: int
    channel: str
    revision: int
    saved: bool


class PublicCards(BaseModel):
    items: list[PublicCard]
    more: bool


class PersonalSource(BaseModel):
    holding_id: UUID
    basis: Basis
    version_no: int


class FavoriteCard(BaseModel):
    material_id: UUID
    name: str
    version_no: int
    revision: int
    public: bool
    sources: list[PersonalSource]


class FavoriteCards(BaseModel):
    items: list[FavoriteCard]
    more: bool
