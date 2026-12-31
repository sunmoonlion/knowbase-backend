"""资料库：上传、内容版本、描述、许可档、总栏、下载、删、同意依据（SDD 0043 第二节）。

谁能做什么：
- 资料的所有者：传新版本、改描述与许可档、在栏里删；
- 有使用权的人（所有者、买家）：在总栏看到、下载他能用的那一版
  （买家只到交易那一版）。
所有动作都以用户本人的身份（换来的令牌，`sub`）；`actor` 记代办的应用，
读数留痕时写进去。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

from app.application.ports.user_data import FirstPageReader, UserObjects
from app.application.ports.user_library import UserLibraryRepository
from app.domain.classification import Catalog
from app.domain.display import (
    DisplayDecision,
    DisplayPreference,
    DisplayPreview,
    DisplayReceipt,
    DisplayRequest,
    PreferenceDecision,
)
from app.domain.library_reader import ReadingPage, ReadingPin, ReadWindow, reading_page
from app.domain.library_search import ListedEntry, ShelfQuery, ShelfWindow
from app.domain.personal_table import TablePage, TableWindow
from app.domain.recognition import Recognition, recognize
from app.domain.table_format import TableFormat, table_formats
from app.domain.user_data import (
    MAX_ITEM_BYTES,
    QUOTA_BYTES,
    Owner,
    UserDataError,
    check_size,
    clean_name,
    conflict,
    kind_of,
    not_found,
    refused,
)
from app.domain.user_library import (
    COLUMN_USES,
    PUBLIC_OWNER,
    ContentVersion,
    Description,
    Expert,
    Holding,
    HoldingMatch,
    License,
    LogEntry,
    Material,
    PreparationMaterial,
    PurchaseLine,
    ShelfEntry,
    SubscriptionScope,
    Use,
    check_license,
    check_material_use,
    frozen_expert_use,
    license_rank,
    platform_use,
    processing_use,
    subscription_use,
    version_object_key,
)
from app.domain.user_readings import Page, TextReading
from app.domain.vocabulary import (
    VOCAB_VERSION,
    VocabularyError,
    check_doc_type,
    check_edition,
    format_of_media,
    is_periodic,
    report_period,
    snapshot,
    subject_kind,
)

# 公开原件不算谁的空间；招股书这类比用户上传的上限（50 MB）大
MAX_PUBLIC_BYTES = 200 * 1024 * 1024
_CHANNEL = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
_CHANNEL_DOC = re.compile(r"^[A-Za-z0-9._:/-]{1,200}$")


def denied_scope() -> UserDataError:
    return UserDataError(
        403, "service_scope_denied", "only knowfeed delivers originals"
    )


class UserLibraryService:
    def __init__(
        self,
        repo: UserLibraryRepository,
        objects: UserObjects,
        *,
        prefix: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
        first_page: FirstPageReader | None = None,
    ) -> None:
        self.repo = repo
        self.objects = objects
        self.prefix = prefix
        self.now = clock
        self.new_id = new_id
        self.first_page = first_page

    # —— 上传与版本 ——

    async def vocabulary(self) -> dict[str, object]:
        catalog = await self.repo.classification()
        definition = catalog.definition
        return {
            **snapshot(),
            "attributes": [
                r.model_dump(mode="json") for r in definition.fields.values()
            ],
            "classification_revision": catalog.revision,
            "industries": [
                node.model_dump(include={"code", "parent", "label", "active"})
                for node in definition.industries
            ],
            "specialties": [
                node.model_dump(
                    include={"code", "parent", "label", "active", "industry"}
                )
                for node in definition.specialties
            ],
        }

    async def recognize(
        self, name: str | None, content: bytes, *, catalog: Catalog | None = None
    ) -> Recognition:
        """选文件后先识别描述（文件名、首页文字、表头），交本人确认或改
        （0044 第 2.3 节）。

        只读不存：文件不落盘，读出来的字不留。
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
            catalog=catalog or await self.repo.classification(),
        )

    async def usage(self, subject: str) -> tuple[int, int]:
        """空间用量：已用多少、上限多少（1 GB，0044 第 2.1 节）。"""
        return await self.repo.bytes_used(subject), QUOTA_BYTES

    async def upload(
        self,
        subject: str,
        name: str | None,
        content: bytes,
        *,
        description: Description | None = None,
        confirm: bool = False,
        license_: str = "self",
        attest: bool = False,
        process: bool = False,
    ) -> tuple[Material, ContentVersion]:
        """用户上传一份新资料：记资料、第 1 版、所有者的使用权（取得依据 upload）。

        描述是本人填的、勾了确认才算「用户确认过」（参与解析）；没填的格式按内容类型补。
        许可档选高于「只许本人用」的要本人勾「我有权」，和改高一样留痕（0044 第 2.2、
        2.3 节）。上传时按文件名与首页识别一次，把用的规则版本与认出的值记进留痕
        （0049 第六节）。`process`：本人按页面说明采用加工，就是这一版的加工依据。
        """
        filename = clean_name(name)
        media_type = kind_of(filename, content)
        check_size(len(content), await self.repo.bytes_used(subject))
        license_value = check_license(license_)
        if license_rank(license_value) > license_rank("self") and not attest:
            raise refused("attest_required", "raising the license needs an attestation")
        checked = self._description(description, media_type, confirm)
        catalog = await self.repo.classification()
        checked.affiliations(catalog)
        recognition = await self.recognize(filename, content, catalog=catalog)
        material_id = self.new_id()
        now = self.now()
        version = await self._store(subject, material_id, 1, media_type, content, now)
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
            uses.append(self._processing_basis(subject, version))
        try:
            saved = await self.repo.add_material(
                material, version, holding, uses=uses, logs=logs
            )
        except UserDataError as exc:
            # The transaction explicitly rejected this fresh upload. For an
            # unknown commit result keep the original until reconciliation.
            if exc.code in {
                "classification_changed",
                "classification_pending",
                "classification_invalid",
            }:
                await self.objects.delete(version.object_key)
            raise
        return saved, version

    async def add_version(
        self,
        subject: str,
        material_id: str,
        name: str | None,
        content: bytes,
        *,
        expected_version: int,
        process: bool = False,
    ) -> tuple[Material, ContentVersion]:
        """所有者传这份资料的新内容版本；旧版本照旧留着，钉住旧版的照旧读旧的。

        产出区的不改（测试证据只增不改）；要改先转为数据。
        """
        material = await self._owned(subject, material_id)
        if material.in_output_zone:
            raise refused("output_immutable", "outputs are not revised")
        if (
            type(expected_version) is not int
            or expected_version != material.current_version
        ):
            raise conflict(
                "version_conflict", "review the current version before adding content"
            )
        media_type = kind_of(clean_name(name or material.name), content)
        check_size(len(content), await self.repo.bytes_used(subject))
        version = await self._store(
            subject,
            material.id,
            material.current_version + 1,
            media_type,
            content,
            self.now(),
        )
        uses = []
        if process and material.content_origin == "upload":
            uses.append(self._processing_basis(subject, version))
        saved = await self._register_version(version, uses=uses)
        return saved, version

    # —— 描述、许可档 ——

    async def describe(
        self,
        subject: str,
        material_id: str,
        description: Description,
        *,
        confirm: bool,
    ) -> Material:
        """所有者改描述：整份替换；勾了确认才算用户确认过。改描述不产生新的内容版本。"""
        material = await self._owned(subject, material_id)
        current = await self.repo.version(material.id, material.current_version)
        media_type = current.media_type if current else ""
        updated = self._description(description, media_type, confirm)
        return await self.repo.set_description(
            material.id, updated, subject, self.now()
        )

    async def set_license(
        self, subject: str, material_id: str, license_: str, *, attest: bool
    ) -> Material:
        """所有者改许可档。只有自己上传的能改；改高要本人勾「我有权」，改高改低都留痕。

        改低只影响新的销售与公开用途；买家已有的使用权按交易时的依据，不动。
        """
        material = await self._owned(subject, material_id)
        if material.content_origin != "upload":
            raise refused(
                "license_fixed",
                "the license of collected or derived material is set by the system",
            )
        target: License = check_license(license_)
        if license_rank(target) > license_rank(material.license) and not attest:
            raise refused("attest_required", "raising the license needs an attestation")
        if target == material.license:
            return material
        return await self.repo.set_license(
            material.id, target, subject, self.now(), attest
        )

    # —— 看、下载、删 ——

    async def search(
        self, subject: str, query: ShelfQuery
    ) -> tuple[ShelfWindow, list[ListedEntry]]:
        window, entries = await self.repo.search(subject, query)
        if any(
            e.holding.subject != subject or not e.holding.covers(e.version.version_no)
            for e in entries
        ):
            raise not_found()
        return window, entries

    async def preparation_materials(self, owner: Owner) -> list[PreparationMaterial]:
        if owner.app != "knowbench":
            raise UserDataError(
                403, "column_denied", "only knowbench can prepare materials"
            )
        return await self.repo.preparation_materials(owner.subject)

    async def session_materials(self, subject: str, app: str) -> list[ShelfEntry]:
        """按应用展示及公开引用列出可选版本，不能据此推断读取权。"""
        shown = await self.column(subject, app)
        references = await self.repo.shelf(subject, references_only=True)
        by_version = {}
        for entry in [*shown, *references]:
            by_version.setdefault((entry.material.id, entry.version.version_no), entry)
        return list(by_version.values())

    async def get(
        self,
        subject: str,
        material_id: str,
        *,
        version_no: int | None = None,
        holding_id: str | None = None,
    ) -> ListedEntry:
        result = await self.repo.listed(subject, material_id, version_no, holding_id)
        if result is None:
            raise not_found()
        return result

    async def versions(self, subject: str, material_id: str) -> list[ContentVersion]:
        """所有者看全部版本；买家只看到交易那一版。"""
        material, holding = await self._held_version(subject, material_id, None)
        versions = await self.repo.versions(material.id)
        if holding.version_no is None:
            return versions
        holdings = await self.repo.holdings_of(subject, material.id)
        allowed = {h.version_no for h in holdings}
        return [v for v in versions if v.version_no in allowed]

    async def history(self, subject: str, material_id: str) -> list[dict[str, object]]:
        material = await self._owned(subject, material_id)
        return await self.repo.history(material.id)

    async def download(
        self,
        subject: str,
        actor: str | None,
        material_id: str,
        version_no: int | None = None,
        *,
        holding_id: str | None = None,
    ) -> tuple[ContentVersion, bytes]:
        entry, content = await self._original(
            subject, material_id, version_no, holding_id=holding_id
        )
        await self._record_personal_read(subject, actor, entry, "owner-download")
        return entry.version, content

    async def personal_table(
        self,
        subject: str,
        material_id: str,
        version_no: int,
        query: TableWindow,
        holding_id: str,
    ) -> TablePage:
        entry = await self.get(
            subject, material_id, version_no=version_no, holding_id=holding_id
        )
        if query.sha256 != entry.version.sha256:
            raise conflict("sha256_mismatch", "wrong original version")
        page = await self.repo.personal_table(entry, query)
        await self._record_personal_read(
            subject,
            "knowbase",
            entry,
            "rendition",
            read_id=page.read_id,
            reading=page.evidence(query),
        )
        return page

    async def read_window(
        self,
        subject: str,
        material_id: str,
        version_no: int,
        query: ReadWindow,
        prepared: Callable[[str, ReadingPin], Awaitable[TextReading | list[Page]]],
        holding_id: str | None = None,
    ) -> ReadingPage:
        entry = await self.get(
            subject, material_id, version_no=version_no, holding_id=holding_id
        )
        if query.sha256 != entry.version.sha256:
            raise conflict("sha256_mismatch", "wrong original version")
        content = (
            await prepared(entry.version.id, query.rendition)
            if query.rendition
            else await self.verified_blob(entry.version)
        )
        result = await asyncio.to_thread(reading_page, entry.version, content, query)
        await self._record_personal_read(
            subject,
            "knowbase",
            entry,
            "rendition" if query.rendition else "content",
            read_id=result.read_id,
            reading={**result.evidence(query), "holding": entry.holding.id},
        )
        return result

    async def _original(
        self,
        subject: str,
        material_id: str,
        version_no: int | None,
        holding_id: str | None = None,
    ) -> tuple[ShelfEntry, bytes]:
        entry = await self.repo.listed(subject, material_id, version_no, holding_id)
        if entry is None:
            if holding_id is None and version_no is not None:
                # Distinguish a missing version from a missing asset.
                await self._held_version(subject, material_id, version_no)
                raise not_found("version")
            raise not_found()
        return entry, await self.verified_blob(entry.version)

    async def verified_blob(self, version: ContentVersion) -> bytes:
        content = await self.objects.get(version.object_key)
        if hashlib.sha256(content).hexdigest() != version.sha256:
            raise UserDataError(
                503, "storage_mismatch", "stored content does not match"
            )
        return content

    async def _record_personal_read(
        self,
        subject: str,
        actor: str | None,
        entry: ShelfEntry,
        operation: str,
        *,
        read_id: uuid.UUID | None = None,
        reading: dict[str, object] | None = None,
        display_id: str | None = None,
    ) -> None:
        await self.repo.record_read(
            owner=entry.material.owner,
            holding_id=entry.holding.id,
            material_id=entry.material.id,
            version_no=entry.version.version_no,
            sha256=entry.version.sha256,
            reader=subject,
            operation=operation,
            read_id=read_id,
            reading=reading,
            display_id=display_id,
            acting_app=actor,
            at=self.now(),
        )

    async def remove(self, subject: str, material_id: str) -> None:
        """所有者在栏里删：逻辑删，内容不删；买家的使用权、钉住的测试与专家版本照旧可读。"""
        material = await self._owned(subject, material_id)
        await self.repo.remove(material.id, subject, self.now())

    async def read_format(
        self,
        subject: str,
        actor: str,
        material_id: str,
        version_no: int,
        *,
        header_sheet: str | None = None,
    ) -> tuple[ContentVersion, tuple[TableFormat, ...]]:
        """本人挑给应用的资料格式；精确到版本，展示与使用权每次重查。"""
        use = COLUMN_USES.get(actor)
        if use is None:
            raise not_found()
        display = next(
            (
                u
                for u in await self.repo.uses_of(subject, material_id)
                if u.use == use and (use == "market" or u.version_no == version_no)
            ),
            None,
        )
        if display is None:
            raise not_found()
        entry, content = await self._original(subject, material_id, version_no)
        try:
            tables = await asyncio.to_thread(
                table_formats, entry.version.media_type, content, header_sheet
            )
        except UserDataError as exc:
            if header_sheet is None or exc.code != "format_unreadable":
                raise
            tables = ()
        await self._record_personal_read(
            subject, actor, entry, "format", display_id=display.id
        )
        return entry.version, tables

    # —— 展示与绑定（同意依据，块 1b） ——

    async def display_preview(
        self, subject: str, request: DisplayRequest
    ) -> DisplayPreview:
        return await self.repo.display_preview(subject, request, self.now())

    async def decide_display(
        self, subject: str, action: DisplayDecision | uuid.UUID
    ) -> DisplayReceipt:
        return await self.repo.decide_display(subject, action, self.now)

    async def display_receipt(
        self, subject: str, operation_id: uuid.UUID
    ) -> DisplayReceipt:
        return await self.repo.display_receipt(subject, operation_id)

    async def show(self, subject: str, material_id: str, use: str) -> Use:
        """交给 knowmart 或绑给名下专家。

        绑给专家：有使用权的都能点（买来的也能给自用专家用）；
        交给 knowmart：只有所有者能点（上架时 knowmart 再核许可）。
        """
        checked = check_material_use(use)
        material, _ = await self._held_version(subject, material_id, None)
        if checked == "market" and material.owner != subject:
            raise refused("not_owner", "only the owner can hand material to knowmart")
        if checked.startswith("expert:"):
            mine = {e.expert_id for e in await self.repo.experts_of(subject)}
            if checked.removeprefix("expert:") not in mine:
                raise not_found("expert")
        return await self._add_use(subject, material.id, checked, "user")

    async def hide(self, subject: str, material_id: str, use: str) -> None:
        """撤交给市场或绑定下一版专家的依据。

        取消「绑给专家」只影响下一版，已冻结的 `expert:<专家>@<版本>` 不撤。
        """
        checked = check_material_use(use)
        material, _ = await self._held_version(subject, material_id, None)
        await self.repo.withdraw_use(subject, material.id, checked, self.now())

    async def uses(self, subject: str, material_id: str) -> list[Use]:
        material, _ = await self._held_version(subject, material_id, None)
        return await self.repo.uses_of(subject, material.id)

    async def column(self, subject: str, app: str) -> list[ShelfEntry]:
        """某个应用的知识库栏：这个用户展示给这个应用、自己还有使用权的资料。"""
        use = COLUMN_USES.get(app)
        if use is None:
            raise refused("column_invalid", "no such column")
        if use.startswith("app:"):
            return await self.repo.display_column(subject, use)
        shown = await self.repo.material_ids_with_use(subject, use)
        return [e for e in await self.repo.shelf(subject) if e.material.id in shown]

    # —— knowmart 成批核条目里的资料（后台定时下架用） ——

    async def offer_states(
        self, caller: str, items: list[tuple[str, str]]
    ) -> list[tuple[str, str, str]]:
        """（卖家, 资料）→ offered / not_for_sale / gone。只读，只认 knowmart。

        offered：是这位卖家的、还在、还交给着 knowmart、许可「可以出售」；
        not_for_sale：还在、还交给着 knowmart，许可改低了；其余（没有、不是这位卖家的、
        删了、禁用了、不再交给 knowmart）都是 gone。不是谁的与没有的一样，不多说。
        """
        if caller != "knowmart":
            raise UserDataError(
                403, "service_scope_denied", "only knowmart checks market offers"
            )
        if not 1 <= len(items) <= 200:
            raise refused("items_invalid", "give 1 to 200 items")
        handed: dict[str, set[str]] = {}
        states: list[tuple[str, str, str]] = []
        for seller, material_id in items:
            material = await self.repo.get_material(material_id)
            if material is None or material.owner != seller or not material.live:
                states.append((seller, material_id, "gone"))
                continue
            if seller not in handed:
                handed[seller] = await self.repo.material_ids_with_use(seller, "market")
            if material.id not in handed[seller]:
                state = "gone"
            elif material.license != "sale":
                state = "not_for_sale"
            else:
                state = "offered"
            states.append((seller, material_id, state))
        return states

    async def binding_states(
        self, caller: str, items: list[tuple[str, str, int, str | None]]
    ) -> list[tuple[str, str, int, str, str | None, bool, str | None]]:
        """专家所绑的每份（作者, 资料, 版本）现在怎样，只读（0043 第 4.3 节
        「两种许可检查」）。

        knowmart 收清单时硬查、后台定时核在售专家；knowlab 运营审核门预查。
        回（作者, 资料, 版本, 状态, 许可, 能不能经专家给别人用）。状态：
        live 在；deleted 删了（作者删、卖家删都算，只影响新的公开用途）；
        disabled 禁用；gone 没有、作者没有这一版的使用权。许可：自己的是资料
        现在的许可档，买来的是成交时定的那一档（不得升档）。不是作者的与
        没有的一样，不多说。带了 `basis_ref`（`expert:<专家>@<版本>`）的再回冻结时的
        许可：能不能给别人用还要冻结的那一档够（签授权看的是它）。
        """
        if caller not in ("knowmart", "knowlab"):
            raise UserDataError(
                403, "service_scope_denied", "only knowmart and knowlab check bindings"
            )
        if not 1 <= len(items) <= 200:
            raise refused("items_invalid", "give 1 to 200 items")
        out: list[tuple[str, str, int, str, str | None, bool, str | None]] = []
        for owner, material_id, version_no, basis_ref in items:
            material = await self.repo.get_material(material_id)
            if (
                material is None
                or material.purged_at is not None
                or await self.repo.version(material.id, version_no) is None
            ):
                out.append((owner, material_id, version_no, "gone", None, False, None))
                continue
            if material.owner == owner:
                # 自己的：删了也还是这个人的那一份，照实说「删了」
                license_: str = material.license
            else:
                holding = next(
                    (
                        h
                        for h in await self.repo.holdings_of(owner, material.id)
                        if h.active and h.covers(version_no)
                    ),
                    None,
                )
                if holding is None:
                    out.append(
                        (owner, material_id, version_no, "gone", None, False, None)
                    )
                    continue
                license_ = holding.license
            state = (
                "disabled"
                if material.disabled_at is not None
                else "deleted"
                if material.deleted_at is not None
                else "live"
            )
            frozen_license: str | None = None
            if basis_ref is not None:
                # 冻结了的：签请专家的授权看冻结时记下的许可（0043 第 2.2 节），
                # 给别人用要冻结的那一档也够；这一版没冻结这一份就是没绑
                scope = next(
                    (
                        u.scope
                        for u in await self.repo.named(owner, basis_ref)
                        if u.use == basis_ref
                        and u.material_id == material.id
                        and u.version_no == version_no
                    ),
                    None,
                )
                if scope is None:
                    out.append(
                        (owner, material_id, version_no, "gone", None, False, None)
                    )
                    continue
                frozen_license = str(scope.get("license") or "self")
            via = license_rank("via_expert")
            shareable = (
                state == "live"
                and license_rank(license_) >= via
                and (frozen_license is None or license_rank(frozen_license) >= via)
            )
            out.append(
                (
                    owner,
                    material_id,
                    version_no,
                    state,
                    license_,
                    shareable,
                    frozen_license,
                )
            )
        return out

    # —— 平台过程、订阅、加工（块 1b 余下） ——

    async def consent_platform(
        self,
        subject: str,
        app: str,
        kind: str,
        ref: str,
        items: list[tuple[str, int | None]],
    ) -> list[Use]:
        """本人在 knowlab 选平台、交审、提交交付时：这次过程能看哪几份，每份一行。

        范围是这次过程：用途里带过程编号，过程结束、撤回、不受理时整个撤。重跑要读的
        冻结输入带版本号，不带的取当前版本（买来的取成交那一版）；那一版要在本人的
        使用权里。
        """
        use = platform_use(app, kind, ref)
        if len(items) > 200:
            raise refused("items_invalid", "give at most 200 items")
        made: list[Use] = []
        for material_id, version_no in dict.fromkeys(items):
            material, holding = await self._held_version(
                subject, material_id, version_no
            )
            wanted = version_no or holding.version_no or material.current_version
            if (
                not holding.covers(wanted)
                or await self.repo.version(material.id, wanted) is None
            ):
                raise not_found("version")
            made.append(
                Use(
                    id=self.new_id(),
                    subject=subject,
                    use=use,
                    created_at=self.now(),
                    created_via=f"user:{app}",
                    material_id=material.id,
                    version_no=wanted,
                    scope={"kind": kind, "ref": ref},
                )
            )
        if not made:
            # 只带公开原件、引用的机器重跑也必须有本次过程的本人决定。
            made.append(
                Use(
                    id=self.new_id(),
                    subject=subject,
                    use=use,
                    created_at=self.now(),
                    created_via=f"user:{app}",
                    scope={"kind": kind, "ref": ref},
                )
            )
        return await self.repo.add_platform_scope(made)

    async def platform_consents(
        self, subject: str, app: str, kind: str, ref: str
    ) -> list[Use]:
        use = platform_use(app, kind, ref)
        return [u for u in await self.repo.named(subject, use) if u.use == use]

    async def subscribe(
        self,
        subject: str,
        subscription_id: str,
        revision: int,
        scope: SubscriptionScope,
        via: str,
    ) -> Use:
        """建订阅、续订时本人留下的长期范围同意；一个修订定了就不改，改范围出新修订。"""
        use = subscription_use(subscription_id, revision)
        wanted = scope.checked().as_dict()
        saved = await self.repo.add_use(
            Use(
                id=self.new_id(),
                subject=subject,
                use=use,
                created_at=self.now(),
                created_via=via,
                scope=wanted,
            )
        )
        if saved.scope != wanted:
            raise conflict(
                "subscription_revision_exists",
                "this revision already has another scope; renew as a new revision",
            )
        return saved

    async def unsubscribe(
        self, subject: str, subscription_id: str, revision: int
    ) -> int:
        return await self.repo.withdraw_named(
            subject, subscription_use(subscription_id, revision), self.now()
        )

    async def subscriptions(self, subject: str) -> list[Use]:
        return await self.repo.named(subject, "subscription:")

    async def live_subscription(
        self, caller: str, subject: str, subscription_id: str, revision: int
    ) -> Use:
        """knowfeed 生成新需求前核：这一修订的订阅范围同意还在不在。

        原订阅办理结束后由 KnowFeed 凭本人授权按修订撤回。后台跑订阅时用服务身份
        查此依据，撤回后返回 404 并停止生成新需求。
        """
        if caller != "knowfeed":
            raise denied_scope()
        use = subscription_use(subscription_id, revision)
        for found in await self.repo.named(subject, use):
            if found.use == use:
                scope = found.scope or {}
                today = self.now().date()
                starts_on, ends_on = scope.get("starts_on"), scope.get("ends_on")
                if starts_on and today < date.fromisoformat(str(starts_on)):
                    raise UserDataError(
                        403, "subscription_not_started", "subscription has not started"
                    )
                if ends_on and today > date.fromisoformat(str(ends_on)):
                    raise UserDataError(
                        403, "subscription_expired", "subscription has expired"
                    )
                return found
        raise not_found("subscription")

    async def consent_processing(
        self, subject: str, material_id: str, version_no: int
    ) -> Use:
        """本人对已传的一版补采用加工（上传时没勾的）；只限上传的、只这一版。"""
        material = await self._owned(subject, material_id)
        if material.content_origin != "upload":
            raise refused(
                "not_upload", "only uploaded material is processed on consent"
            )
        version = await self.repo.version(material.id, version_no)
        if version is None:
            raise not_found("version")
        return await self.repo.add_use(self._processing_basis(subject, version))

    # —— 账号设置 ——

    async def display_preference(
        self, subject: str, operation_id: uuid.UUID | None
    ) -> DisplayPreference:
        return await self.repo.display_preference(subject, operation_id)

    async def change_preference(
        self, subject: str, action: PreferenceDecision
    ) -> DisplayPreference:
        return await self.repo.change_preference(subject, action, self.now())

    # —— 名下专家（knowlab 推来） ——

    async def upsert_expert(
        self, expert_id: str, owner: str, name: str, latest_version: str | None
    ) -> Expert:
        if not expert_id or len(expert_id) > 64 or not name or len(name) > 200:
            raise refused("expert_invalid", "expert id or name is invalid")
        return await self.repo.upsert_expert(
            Expert(
                expert_id=expert_id,
                owner=owner,
                name=name,
                latest_version=latest_version,
                updated_at=self.now(),
            )
        )

    async def experts(self, subject: str) -> list[Expert]:
        return await self.repo.experts_of(subject)

    async def freeze_binding(
        self, author: str, expert_id: str, version: str, *, preview: bool = False
    ) -> list[tuple[Use, str]]:
        """交付时把「绑给专家」冻结成 `expert:<专家>@<版本>`，每份钉在当时那一版。

        knowlab 交付那一刻调；以后作者取消绑定、传新版，都只影响下一版。冻结只一次：
        同一版再调回的是第一次冻结的那几条（版本、许可都照第一次，摘要按冻结的那一版
        取），不会照现在的版本、许可另冻一份——买家请这一版时读的就是冻结的那一版。
        这一版冻结时还没有、后来才绑的那几份，同一版里也不再冻进来（要出新一版）。
        preview：不写，回「现在冻结会冻成什么」，给 knowlab 提交前预查许可用。
        每条连同钉住那一版的摘要回去（knowlab 照它写清单 v2 的 `bindings`）。
        """
        frozen = frozen_expert_use(expert_id, version)
        if expert_id not in {e.expert_id for e in await self.repo.experts_of(author)}:
            raise not_found("expert")
        already = await self.repo.frozen_uses(author, frozen)
        if already is not None:
            return await self._binding_digests(already)
        made: list[tuple[Use, str]] = []
        bound = await self.repo.material_ids_with_use(author, f"expert:{expert_id}")
        for material_id in sorted(bound):
            material, holding = await self._held_version(author, material_id, None)
            version_no = holding.version_no or material.current_version
            pinned = await self.repo.version(material.id, version_no)
            if pinned is None:
                raise not_found("version")
            # 交付那一刻的许可：给别人用要「可以经专家给别人用」以上，作者后来
            # 改低只影响新的销售（0043 第 2.2 节）。自己的取资料现在的许可档，
            # 买来的取成交时定的
            license_ = (
                material.license if holding.version_no is None else holding.license
            )
            use = Use(
                id=self.new_id(),
                subject=author,
                use=frozen,
                created_at=self.now(),
                created_via="knowlab-delivery",
                material_id=material.id,
                version_no=version_no,
                scope={"license": license_},
            )
            made.append((use, pinned.sha256))
        if preview:
            return made
        saved = await self.repo.frozen_uses(author, frozen, create=[u for u, _ in made])
        assert saved is not None
        return await self._binding_digests(saved)

    async def _binding_digests(self, uses: Sequence[Use]) -> list[tuple[Use, str]]:
        result = []
        for use in sorted(uses, key=lambda u: str(u.material_id)):
            assert use.material_id is not None and use.version_no is not None
            pinned = await self.repo.version(use.material_id, use.version_no)
            if pinned is None:
                raise not_found("version")
            result.append((use, pinned.sha256))
        return result

    async def raise_frozen_license(
        self,
        caller: str,
        author: str,
        expert_id: str,
        version: str,
        material_id: str,
        license_: str,
        *,
        attest: bool,
    ) -> tuple[Use, str]:
        """自用转公开时作者把冻结的那一份许可往高改（决定 10-30）：只许往高、要本人勾
        「我有权」、作者现在对这一份的许可确实不低于目标档；留许可留痕。清单不变，不用
        出新一版。knowlab 凭本人在场的那次提交代办。

        回（改好的那条，钉住那一版的摘要）。"""
        if caller != "knowlab":
            raise denied_scope()
        target = check_license(license_)
        if not attest:
            raise refused("attest_required", "raising the license needs an attestation")
        frozen = frozen_expert_use(expert_id, version)
        found = next(
            (
                u
                for u in await self.repo.named(author, frozen)
                if u.use == frozen and u.material_id == material_id
            ),
            None,
        )
        if found is None or found.version_no is None:
            raise not_found("binding")
        old = str(found.scope.get("license") or "self")
        if license_rank(target) <= license_rank(old):
            raise refused("license_not_higher", "the frozen license only goes up")
        material, holding = await self._held_version(
            author, material_id, found.version_no
        )
        current = material.license if holding.version_no is None else holding.license
        if not material.live or license_rank(current) < license_rank(target):
            raise refused(
                "license_too_low", "the current license is lower than the target"
            )
        raised = await self.repo.raise_frozen_license(
            author, frozen, material.id, found.version_no, target, self.now()
        )
        if raised is None:
            raise not_found("binding")
        pinned = await self.repo.version(material.id, found.version_no)
        if pinned is None:
            raise not_found("version")
        return raised, pinned.sha256

    # —— 公开原件：knowfeed 交来，只存一份（0047 第二节） ——

    async def deliver_collected(
        self,
        caller: str,
        channel: str,
        channel_doc_id: str,
        name: str,
        content: bytes,
        beneficiaries: list[dict[str, Any]],
        *,
        license_: str = "self",
        source_url: str | None = None,
    ) -> list[dict[str, Any]]:
        """knowfeed 为提了需求/订阅的用户交一份采集到的原件（SDD 0045/0043）。

        每位受益人各得一份自己名下的；同一需求项重试回原来那份。原来那份他删了或
        被禁用了的，这一位跳过、不列在回包里，别人照常交。"""
        if caller not in ("knowfeed",):
            raise denied_scope()
        if not _CHANNEL.fullmatch(channel) or not _CHANNEL_DOC.fullmatch(
            channel_doc_id
        ):
            raise refused("channel_invalid", "channel or document id is invalid")
        if source_url is not None and not source_url.startswith(
            ("https://", "http://")
        ):
            raise refused("url_invalid", "source url is invalid")
        filename = clean_name(name)
        media_type = kind_of(filename, content)
        if not 0 < len(content) <= MAX_PUBLIC_BYTES:
            raise UserDataError(
                413, "too_large", "collected originals are at most 200 MB"
            )
        now = self.now()
        target_license: License = check_license(license_)

        sha = hashlib.sha256(content).hexdigest()
        recipients = []
        for beneficiary in beneficiaries:
            subject = beneficiary.get("subject")
            item_ref = beneficiary.get("item_ref")
            if (
                not isinstance(subject, str)
                or not subject
                or not isinstance(item_ref, str)
                or not item_ref
            ):
                raise refused(
                    "beneficiary_invalid", "subject and item_ref are required"
                )
            prefill = beneficiary.get("prefill") or {}
            if not isinstance(prefill, dict):
                raise refused("description_invalid", "prefill must be an object")
            description = _collected_description(prefill, media_type)
            recipients.append(
                (
                    subject,
                    item_ref,
                    prefill,
                    description,
                    _collected_basis(beneficiary.get("basis")),
                )
            )
        stored_keys: list[str] = []
        async with self.repo.collected_batch(channel, channel_doc_id) as batch:
            try:
                results: list[dict[str, Any]] = []
                for sub, item_ref, prefill, description, basis in recipients:
                    existing = await batch.find(sub, item_ref)
                    if existing is not None:
                        mat, ver = existing
                        if not mat.live:
                            # 已删除的副本不重建，其余受益人照常交付。
                            continue
                        if ver.sha256 != sha:
                            raise conflict(
                                "collected_content_conflict",
                                "collection item already received different bytes",
                            )
                        ready = {}
                        for reading in await batch.renditions(ver.id):
                            if reading.status == "ready" and (
                                reading.kind not in ready
                                or reading.rendition_no
                                > ready[reading.kind].rendition_no
                            ):
                                ready[reading.kind] = reading
                        results.append(
                            {
                                "subject": sub,
                                "item_ref": item_ref,
                                "material_id": mat.id,
                                "version_no": ver.version_no,
                                "created": False,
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
                        )
                        continue

                    mat_id = self.new_id()
                    ver = await self._store(sub, mat_id, 1, media_type, content, now)
                    stored_keys.append(ver.object_key)
                    prov = {
                        "channel": channel,
                        "channel_doc_id": channel_doc_id,
                        "source_url": source_url,
                        "item_ref": item_ref,
                        "basis": basis,
                        **(
                            {
                                "source_query": json.dumps(
                                    prefill["source_query"],
                                    ensure_ascii=False,
                                    sort_keys=True,
                                    separators=(",", ":"),
                                )
                            }
                            if prefill.get("source_query")
                            else {}
                        ),
                    }
                    material = await batch.insert(
                        Material(
                            id=mat_id,
                            owner=sub,
                            name=filename,
                            content_origin="collected",
                            license=target_license,
                            description=description,
                            current_version=1,
                            created_at=now,
                            provenance=prov,
                        ),
                        ver,
                        Holding(
                            id=self.new_id(),
                            subject=sub,
                            material_id=mat_id,
                            basis="collect",
                            license=target_license,
                            created_at=now,
                        ),
                        Use(
                            id=self.new_id(),
                            subject=sub,
                            use=processing_use(ver.id),
                            created_at=now,
                            created_via=caller,
                            material_id=mat_id,
                            version_no=ver.version_no,
                        ),
                    )
                    results.append(
                        {
                            "subject": sub,
                            "item_ref": item_ref,
                            "material_id": material.id,
                            "version_no": ver.version_no,
                            "created": True,
                            "has_readings": False,
                            "readings": [],
                            "renditions": [],
                        }
                    )
            except Exception:
                # A failure inside the transaction cannot publish these private objects.
                for key in stored_keys:
                    await self.objects.delete(key)
                raise
        return results

    async def deliver_public(
        self,
        caller: str,
        channel: str,
        channel_doc_id: str,
        name: str,
        content: bytes,
        description: Description,
        *,
        source_url: str | None = None,
        references: list[tuple[str, str]] | None = None,
    ) -> tuple[Material, ContentVersion, list[Holding]]:
        material, version, made, _ = await self.deliver_public_with_receipt(
            caller,
            channel,
            channel_doc_id,
            name,
            content,
            description,
            source_url=source_url,
            references=references,
        )
        return material, version, made

    async def deliver_public_with_receipt(
        self,
        caller: str,
        channel: str,
        channel_doc_id: str,
        name: str,
        content: bytes,
        description: Description,
        *,
        source_url: str | None = None,
        references: list[tuple[str, str]] | None = None,
    ) -> tuple[Material, ContentVersion, list[Holding], bool]:
        """knowfeed 交一份公开披露：同一渠道同一编号只存一份，内容变了记新版本；
        给提了需求的用户各记一条可用的引用（取得依据「引用」，ref 记需求依据编号）。

        描述按入库质检过算（参与解析）；许可由系统定为「可以经专家给别人用」。
        """
        if caller not in ("knowfeed",):
            raise denied_scope()
        if not _CHANNEL.fullmatch(channel) or not _CHANNEL_DOC.fullmatch(
            channel_doc_id
        ):
            raise refused("channel_invalid", "channel or document id is invalid")
        if source_url is not None and not source_url.startswith(
            ("https://", "http://")
        ):
            raise refused("url_invalid", "source url is invalid")
        filename = clean_name(name)
        media_type = kind_of(filename, content)
        if not 0 < len(content) <= MAX_PUBLIC_BYTES:
            raise UserDataError(413, "too_large", "public originals are at most 200 MB")
        checked = replace(
            description,
            data_format=description.data_format or format_of_media(media_type),
            status="checked",
            vocab_version=VOCAB_VERSION,
        ).checked()
        sha = hashlib.sha256(content).hexdigest()
        async with self.repo.public_batch(channel, channel_doc_id) as batch:
            current = await batch.current()
            created = current is None or current[1].sha256 != sha
            now = self.now()
            if current is None:
                material_id = self.new_id()
                version = await self._store(
                    PUBLIC_OWNER, material_id, 1, media_type, content, now
                )
                version = replace(
                    version, disclosed_on=checked.disclosed_on, source_url=source_url
                )
                material = await batch.insert(
                    Material(
                        id=material_id,
                        owner=PUBLIC_OWNER,
                        name=filename,
                        content_origin="disclosure",
                        license="via_expert",
                        description=checked,
                        current_version=1,
                        created_at=now,
                        provenance={
                            "channel": channel,
                            "channel_doc_id": channel_doc_id,
                            "source_url": source_url,
                        },
                    ),
                    version,
                    Holding(
                        id=self.new_id(),
                        subject=PUBLIC_OWNER,
                        material_id=material_id,
                        basis="collect",
                        license="via_expert",
                        created_at=now,
                    ),
                )
            else:
                material, latest = current
                if latest.sha256 == sha:
                    version = latest
                else:
                    # 更正版：同一份资料的新内容版本，旧版照旧留着
                    version = await self._store(
                        PUBLIC_OWNER,
                        material.id,
                        material.current_version + 1,
                        media_type,
                        content,
                        now,
                    )
                    version = replace(
                        version,
                        disclosed_on=checked.disclosed_on,
                        source_url=source_url,
                    )
                    material = await batch.append(version, checked)
        made = await self.add_public_references(
            caller, material.id, version.version_no, references or []
        )
        return material, version, made, created

    async def add_public_references(
        self,
        caller: str,
        material_id: str,
        version_no: int,
        references: list[tuple[str, str]],
    ) -> list[Holding]:
        """给提了需求的用户各记一条可用的引用，到交来的那一版；同一需求依据只记一条。"""
        if caller not in ("knowfeed",):
            raise denied_scope()
        material = await self.repo.get_material(material_id)
        if material is None or material.owner != PUBLIC_OWNER:
            raise not_found()
        if await self.repo.version(material.id, version_no) is None:
            raise not_found("version")
        made: list[Holding] = []
        for subject, ref in dict.fromkeys(references):
            if not subject or subject == PUBLIC_OWNER or not ref or len(ref) > 255:
                raise refused("reference_invalid", "reference needs a user and a ref")
            made.append(
                await self.repo.add_holding(
                    Holding(
                        id=self.new_id(),
                        subject=subject,
                        material_id=material.id,
                        basis="reference",
                        license="via_expert",
                        created_at=self.now(),
                        version_no=version_no,
                        ref=ref,
                    )
                )
            )
        return made

    # —— knowmart 成交：给买家加使用权（不复制） ——

    async def purchase(
        self,
        seller: str,
        material_id: str,
        buyer: str,
        transaction_ref: str,
        *,
        resale_allowed: bool = False,
    ) -> Holding:
        """成交后给买家建使用权，只到成交那一个内容版本；同一笔交易重试只建一条。

        卖的资料要「可以出售」；买家的许可继承卖家的转卖设置，不得升档：不许转卖的
        只许本人用。卖家后来删、下架、改低许可，都不影响这条使用权。
        """
        if not transaction_ref or len(transaction_ref) > 255:
            raise refused("transaction_ref_invalid", "transaction_ref is invalid")
        material = await self.repo.get_material(material_id)
        if material is None or material.owner != seller:
            raise not_found()
        license_value = "sale" if resale_allowed else "self"
        for holding in await self.repo.holdings_of(buyer, material_id):
            if holding.ref == transaction_ref:
                if holding.basis != "purchase" or holding.license != license_value:
                    raise conflict("purchase_conflict", "transaction terms differ")
                return holding
        if not material.live:
            raise not_found()
        if material.license != "sale":
            raise refused("not_for_sale", "this material is not licensed for sale")
        return await self.repo.add_holding(
            Holding(
                id=self.new_id(),
                subject=buyer,
                material_id=material.id,
                basis="purchase",
                license="sale" if resale_allowed else "self",
                created_at=self.now(),
                version_no=material.current_version,
                ref=transaction_ref,
            )
        )

    async def purchase_locations(
        self, lines: Sequence[PurchaseLine], *, seller_view: bool
    ) -> dict[str, str | None]:
        refs = [line.transaction_ref for line in lines]
        if len(set(refs)) != len(refs):
            raise refused("transaction_ref_invalid", "duplicate transaction reference")
        found = await self.repo.purchase_locations(lines, seller_view=seller_view)
        return {ref: found.get(ref) for ref in refs}

    async def revoke_purchase(
        self, seller: str, material_id: str, buyer: str, transaction_ref: str
    ) -> None:
        await self.repo.revoke_purchase(
            seller, material_id, buyer, transaction_ref, self.now()
        )

    async def purchased_version(self, holding: Holding) -> ContentVersion:
        if holding.basis != "purchase" or holding.version_no is None:
            raise conflict(
                "purchase_conflict", "purchase has no pinned content version"
            )
        version = await self.repo.version(holding.material_id, holding.version_no)
        if version is None:
            raise conflict("purchase_conflict", "purchased version is unavailable")
        return version

    # —— 管理端（0044 第四节）：用户资料用量、词表、禁用资料 ——

    async def usage_overview(
        self, limit: int = 100, offset: int = 0
    ) -> list[dict[str, object]]:
        return await self.repo.usage_by_subject(max(1, min(limit, 500)), max(0, offset))

    async def description_overview(self) -> list[dict[str, object]]:
        return await self.repo.description_stats()

    async def public_holdings(
        self, *, subject: str, doc_type: str, period: str, edition: str = "full"
    ) -> tuple[datetime, list[HoldingMatch]]:
        # 年份按统一词表展开定期报告；显式区间则逐端点匹配，不猜披露年。
        try:
            subject_kind(subject)
            check_doc_type(doc_type)
            check_edition(edition)
            if re.fullmatch(r"[0-9]{4}", period) and is_periodic(doc_type):
                start, end = report_period(doc_type, int(period))
            else:
                if not re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}/"
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
                    period,
                ):
                    raise ValueError("use a report year or YYYY-MM-DD/YYYY-MM-DD")
                start, end = (date.fromisoformat(part) for part in period.split("/"))
                if start > end:
                    raise ValueError("period starts after it ends")
        except (ValueError, VocabularyError) as exc:
            raise refused("holdings_query_invalid", str(exc)) from None
        queried_at = self.now()
        matches = await self.repo.public_holdings(
            subject=subject, doc_type=doc_type, start=start, end=end, edition=edition
        )
        return queried_at, matches

    async def find_for_admin(
        self,
        *,
        owner: str | None = None,
        material_id: str | None = None,
        disabled: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Material]:
        if owner is None and material_id is None and not disabled:
            raise refused("filter_required", "give an owner, an id, or disabled")
        return await self.repo.find_materials(
            owner=owner,
            material_id=material_id,
            disabled=disabled,
            limit=max(1, min(limit, 500)),
            offset=max(0, offset),
        )

    # —— 内部 ——

    async def _add_use(self, subject: str, material_id: str, use: str, via: str) -> Use:
        return await self.repo.add_use(
            Use(
                id=self.new_id(),
                subject=subject,
                use=use,
                created_at=self.now(),
                created_via=via,
                material_id=material_id,
            )
        )

    def _processing_basis(self, subject: str, version: ContentVersion) -> Use:
        return Use(
            id=self.new_id(),
            subject=subject,
            use=processing_use(version.id),
            created_at=self.now(),
            created_via="user",
            material_id=version.material_id,
            version_no=version.version_no,
        )

    async def _register_version(
        self, version: ContentVersion, *, uses: Sequence[Use] = ()
    ) -> Material:
        try:
            return await self.repo.add_version(version, uses=uses)
        except UserDataError as exc:
            if exc.code == "version_conflict":
                await self.objects.delete(version.object_key)
            raise

    async def _store(
        self,
        subject: str,
        material_id: str,
        version_no: int,
        media_type: str,
        content: bytes,
        now: datetime,
    ) -> ContentVersion:
        key = version_object_key(self.prefix, subject, material_id, version_no)
        version_id = self.new_id()
        if version_no > 1:
            # 两个写者可竞争同一版号，但只能各自写入和回收自己的对象。
            key = f"{key}/{version_id}"
        await self.objects.put(key, content, media_type)
        return ContentVersion(
            id=version_id,
            material_id=material_id,
            version_no=version_no,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            media_type=media_type,
            object_key=key,
            created_at=now,
            created_by=subject,
        )

    @staticmethod
    def _description(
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

    async def _owned(self, subject: str, material_id: str) -> Material:
        material = await self.repo.get_material(material_id)
        if material is None or material.owner != subject or not material.live:
            raise not_found()
        return material

    async def _held_version(
        self,
        subject: str,
        material_id: str,
        version_no: int | None,
    ) -> tuple[Material, Holding]:
        """优先所有权。指定版必须有覆盖该版的权源，未指定时取本人持有的最新版。"""
        material = await self.repo.get_material(material_id)
        if material is None or material.disabled_at is not None:
            raise not_found()
        holdings = await self.repo.holdings_of(subject, material.id)
        owner = next((h for h in holdings if h.version_no is None), None)
        if owner is not None:
            return material, owner
        if not holdings:
            raise not_found()
        if version_no is not None:
            found = next((h for h in holdings if h.covers(version_no)), None)
            if found is None:  # 有使用权、只是不到这一版
                raise not_found("version")
            return material, found
        return material, max(holdings, key=lambda h: h.version_no or 0)


def _collected_description(prefill: dict[str, Any], media_type: str) -> Description:
    dates: dict[str, date | None] = {}
    for field in ("period_start", "period_end", "disclosed_on"):
        value = prefill.get(field)
        try:
            dates[field] = (
                date.fromisoformat(value) if isinstance(value, str) else value
            )
            if dates[field] is not None and not isinstance(dates[field], date):
                raise ValueError("not a date")
        except ValueError:
            raise refused(
                "description_invalid", f"{field} must be an ISO date"
            ) from None
    desc = Description(
        subject=prefill.get("subject"),
        doc_type=prefill.get("doc_type") or "other_text",
        period_start=dates["period_start"],
        period_end=dates["period_end"],
        disclosed_on=dates["disclosed_on"],
        edition=prefill.get("edition") or "full",
        topics=tuple(prefill.get("topics") or ()),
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
