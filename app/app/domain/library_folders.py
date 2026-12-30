"""个人目录及批量整理。目录归属指向资料，办理时仍须出示选定版本。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.library_search import MaterialTarget


class Folder(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    parent: UUID | None


class FolderTree(BaseModel):
    revision: int
    items: list[Folder]

    def branch(self, root: UUID) -> list[UUID]:
        children: dict[UUID, list[UUID]] = {}
        for item in self.items:
            if item.parent:
                children.setdefault(item.parent, []).append(item.id)
        result = [root]
        for key in result:
            result.extend(children.get(key, []))
        return result


class Organize(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    revision: int = Field(ge=0, strict=True)
    action: Literal["create", "rename", "move", "delete", "add", "transfer", "remove"]
    folder: UUID | None = None
    destination: UUID | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)
    targets: tuple[MaterialTarget, ...] = Field(default=(), max_length=50)

    @model_validator(mode="after")
    def operands(self):
        if (self.folder is not None) != (self.action not in {"create", "add"}):
            raise ValueError("invalid source folder")
        if self.action in {"add", "transfer"} and self.destination is None:
            raise ValueError("select a destination")
        if self.destination and (
            self.destination == self.folder
            or self.action not in {"create", "move", "add", "transfer"}
        ):
            raise ValueError("invalid destination")
        if (self.name is not None) != (self.action in {"create", "rename"}):
            raise ValueError("invalid folder name")
        if bool(self.targets) != (self.action in {"add", "transfer", "remove"}) or len(
            {t.material_id for t in self.targets}
        ) != len(self.targets):
            raise ValueError("select each material once")
        return self


class FolderResult(MaterialTarget):
    status: Literal["changed", "unchanged", "missing_source", "unavailable"]


class FolderImpact(BaseModel):
    subtree: list[UUID]
    affected: int
    unfiled: int
    results: list[FolderResult]
    preview_id: UUID


class FolderDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: Organize
    operation_id: UUID
    preview_id: UUID


class FolderReceipt(BaseModel):
    operation_id: UUID
    revision: int
    selected: UUID | None
    results: list[FolderResult]
