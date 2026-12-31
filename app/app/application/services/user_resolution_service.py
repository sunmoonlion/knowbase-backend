"""按描述查、解析、确认、偏好（SDD 0043 第三节，块 2）。

- 按描述查：只认精确的键，只答「这一份在不在、在哪个范围」；同一用户限流。
- 解析：这件委托的描述（第 0 步提出、用户改过的）按任务日期展开成一条条，逐条在
  请的人名下找，每条一个结果（已定、你有没放开、待确认、采不来、有歧义、等数据、
  不能用），存成解析清单；用户在确认前改了（换主体、改期间、去掉、加一样）出新修订；
  运行中冒出的新需求也出新修订，已有的条目不动。
- 确认：用户点一次，应用凭本人令牌交来；记清单修订、条目、清单快照、供给条件快照，
  7 天有效；按入口分支告诉应用哪些已经齐了、哪些要交 knowfeed。knowfeed 受理前来核。
- 偏好：用户 × 使用者 × 描述；只是排序输入，每次仍核当前权利；词表改版就不用。
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime

from app.application.ports.user_library import UserLibraryRepository
from app.application.ports.user_resolution import ResolutionRepository
from app.application.ports.user_runs import UserRunRepository
from app.application.services.call_rate import RateLimiter
from app.domain.fact_needs import FactKey, FactNeed, pick
from app.domain.public_access import PublicGate
from app.domain.user_data import UserDataError, not_found, refused
from app.domain.user_library import Holding, require_industry
from app.domain.user_resolution import (
    CONFIRMATION_TTL,
    CONTRACT_VERSION,
    MAX_ITEMS,
    MAX_NEEDS,
    AnyNeed,
    Candidate,
    Confirmation,
    DescriptionKey,
    NeedSpec,
    Preference,
    Resolution,
    ResultItem,
    TaskParams,
    Wanted,
    expand,
    industry_pins,
    key_from_dict,
    key_id,
    rank,
)
from app.domain.user_runs import denied
from app.domain.vocabulary import VOCAB_VERSION, collectable

RESOLVING_APPS = ("knowbench", "knowlab")
SUPPLIERS = ("knowfeed",)
LOOKUPS_PER_MINUTE = 60
MAX_SUPPLY_BYTES = 64 * 1024
_URL = re.compile(r"^https?://[^\s]{1,2000}$")
_CONSUMER = re.compile(r"^[A-Za-z0-9._:@/-]{1,160}$")
_lookups = RateLimiter(LOOKUPS_PER_MINUTE)


class UserResolutionService:
    def __init__(
        self,
        repo: ResolutionRepository,
        library: UserLibraryRepository,
        runs: UserRunRepository,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
        limiter: RateLimiter | None = None,
        gate: PublicGate | None = None,
    ) -> None:
        self.repo = repo
        self.library = library
        self.runs = runs
        self.now = clock
        self.new_id = new_id
        self.limiter = limiter or _lookups
        # 公开原件那道门（资格、权限、平台总开关，0047）：过得去时公开原件层算候选
        self.gate = gate or PublicGate()

    # —— 按描述查 ——

    async def lookup(
        self, subject: str, app: str, key: DescriptionKey
    ) -> tuple[str, str | None]:
        """（在不在，在哪个范围）。shown：能用（放开给这个应用的、他名下的引用、
        开关开着时的公开原件）；held：在、没放开；unusable：在、不能用；absent：没有。
        范围：own（他名下的）、public（公开原件层）。"""
        key.checked()
        if key.industry:
            require_industry(
                await self.library.classification(),
                key.industry,
                key.classification_revision,
            )
        if not self.limiter.allow(f"lookup:{subject}"):
            raise UserDataError(429, "too_many_lookups", "slow down")
        found = await self.repo.candidates(
            subject, app, key, public_access=self.gate.allows(subject)
        )
        usable = [c for c in found if c.usable]
        shown = [c for c in usable if c.shown]
        if shown:
            own = [c for c in shown if c.basis != "public"]
            return "shown", "own" if own else "public"
        if usable:
            return "held", "own"
        if found:
            return "unusable", "own"
        return "absent", None

    # —— 解析 ——

    async def resolve(
        self,
        subject: str,
        app: str,
        consumer: str,
        contract_version: str,
        needs: Sequence[AnyNeed],
        params: TaskParams,
        task_ref: str | None = None,
    ) -> Resolution:
        self._resolving_app(app)
        if contract_version != CONTRACT_VERSION:
            raise refused("contract_version_invalid", f"only {CONTRACT_VERSION}")
        if not _CONSUMER.fullmatch(consumer):
            raise refused("consumer_invalid", "consumer is invalid")
        # 可以先建一张空清单：请专家时本人在场先建，委托第 0 步提出的再出新修订
        checked = _checked_needs(needs, allow_empty=True)
        params.checked()
        items = await self._resolve_needs(subject, app, consumer, checked, params)
        return await self.repo.add_resolution(
            Resolution(
                id=self.new_id(),
                revision=0,
                subject=subject,
                app=app,
                consumer=consumer,
                contract_version=contract_version,
                vocab_version=VOCAB_VERSION,
                needs=tuple(checked),
                params=params,
                items=tuple(items),
                created_at=self.now(),
                task_ref=task_ref,
            ),
            expected_revision=0,
        )

    async def add_needs(
        self, subject: str, app: str, resolution_id: str, needs: Sequence[AnyNeed]
    ) -> Resolution:
        """运行中冒出的新需求：清单出新修订，已有条目原样带过去（冻结部分不动）。"""
        current = await self._own_resolution(subject, app, resolution_id, None)
        extra = _checked_needs(needs)
        known = {n.key for n in current.needs}
        if any(n.key in known for n in extra):
            raise refused("need_key_taken", "a need with this key is already there")
        if len(known) + len(extra) > MAX_NEEDS:
            raise refused("needs_invalid", f"at most {MAX_NEEDS} needs")
        items = await self._resolve_needs(
            subject, app, current.consumer, extra, current.params
        )
        return await self.repo.add_resolution(
            Resolution(
                id=current.id,
                revision=0,
                subject=subject,
                app=app,
                consumer=current.consumer,
                contract_version=current.contract_version,
                vocab_version=VOCAB_VERSION,
                needs=current.needs + tuple(extra),
                params=current.params,
                items=current.items + tuple(items),
                created_at=self.now(),
                task_ref=current.task_ref,
            ),
            expected_revision=current.revision,
        )

    async def revise_needs(
        self, subject: str, app: str, resolution_id: str, needs: Sequence[AnyNeed]
    ) -> Resolution:
        """用户确认前改了这张清单（换主体、改期间、去掉、自己加一样）：整份描述换成
        改过的，重新解析，出新修订；描述没变的那几样照样解析，换选按条目编号接着认。"""
        current = await self._own_resolution(subject, app, resolution_id, None)
        checked = _checked_needs(needs)
        items = await self._resolve_needs(
            subject, app, current.consumer, checked, current.params
        )
        return await self.repo.add_resolution(
            Resolution(
                id=current.id,
                revision=0,
                subject=subject,
                app=app,
                consumer=current.consumer,
                contract_version=current.contract_version,
                vocab_version=VOCAB_VERSION,
                needs=tuple(checked),
                params=current.params,
                items=tuple(items),
                created_at=self.now(),
                task_ref=current.task_ref,
            ),
            expected_revision=current.revision,
        )

    async def add_needs_for_run(
        self, caller: str, subject: str, resolution_id: str, needs: Sequence[AnyNeed]
    ) -> Resolution:
        """运行中专家提的新需求（0048 第五节 `request_data`）：执行的应用以服务身份
        提，只出清单新修订、不签授权，待确认的仍要本人确认。"""
        current = await self.repo.resolution(resolution_id, None)
        if current is None or current.subject != subject or current.app != caller:
            raise not_found("resolution")
        return await self.add_needs(subject, caller, resolution_id, needs)

    async def refresh_mine(
        self, subject: str, app: str, resolution_id: str
    ) -> Resolution:
        """本人重新核对自己的清单；只重解析，不确认、不授权、不采集。"""
        self._resolving_app(app)
        current = await self._own_resolution(subject, app, resolution_id, None)
        return await self._refresh(current)

    async def refresh_for_run(
        self, caller: str, subject: str, resolution_id: str
    ) -> Resolution:
        """数据到了：执行的应用以服务身份请重解析（所有者 10-27 定「等数据后
        自动接着跑」）。

        已定的条目原样带过去（开跑前列给用户的那一份不变），没定的按当前名下
        重找，出清单新修订；什么都没变就回当前修订，不出新的。
        """
        current = await self._run_resolution(caller, subject, resolution_id, None)
        return await self._refresh(current)

    async def _refresh(self, current: Resolution) -> Resolution:
        fresh = await self._resolve_needs(
            current.subject,
            current.app,
            current.consumer,
            list(current.needs),
            current.params,
            continuing=True,
        )
        settled = {
            (i.need_key, i.key): i for i in current.items if i.status == "resolved"
        }
        items = tuple(settled.get((i.need_key, i.key), i) for i in fresh)
        if items == current.items:
            return current
        return await self.repo.add_resolution(
            Resolution(
                id=current.id,
                revision=0,
                subject=current.subject,
                app=current.app,
                consumer=current.consumer,
                contract_version=current.contract_version,
                vocab_version=VOCAB_VERSION,
                needs=current.needs,
                params=current.params,
                items=items,
                created_at=self.now(),
                task_ref=current.task_ref,
            ),
            expected_revision=current.revision,
            continuing=True,
        )

    async def confirmed_for_run(
        self,
        caller: str,
        subject: str,
        confirmation_id: str,
        ref: str,
        resolution_id: str,
        revision: int,
    ) -> tuple[Resolution, frozenset[str]]:
        """凭确认续签之前核：确认是这个人在这个应用上点的、7 天内、对的是这件任务
        和这张清单。回要签的那一修订，与确认时那一修订里有的需求项：签进授权的只能是
        这些需求项的候选——运行中专家新加的需求项（request_data）要本人另行确认，
        不能借这次确认签（模型不能替用户确认，0043 第 3.3 节第 6 条）。"""
        confirmation = await self.repo.confirmation(confirmation_id)
        if (
            confirmation is None
            or confirmation.subject != subject
            or confirmation.app != caller
        ):
            raise not_found("confirmation")
        if not confirmation.valid(self.now()):
            raise denied(
                "confirmation_expired", "the confirmation is older than 7 days"
            )
        if confirmation.task_ref != ref or confirmation.resolution_id != resolution_id:
            raise denied(
                "confirmation_mismatch", "the confirmation is for another task or list"
            )
        resolution = await self._run_resolution(
            caller, subject, resolution_id, revision
        )
        confirmed = await self._run_resolution(
            caller, subject, resolution_id, confirmation.resolution_revision
        )
        # A caller can reuse a need key while removing its industry restriction.
        # Only unchanged requirements from the confirmed revision are eligible.
        if revision < confirmed.revision:
            raise denied("confirmation_mismatch", "revision predates confirmation")
        prior = {n.key: n for n in confirmed.needs}
        eligible = [n for n in resolution.needs if prior.get(n.key) == n]
        if pins := industry_pins(eligible):
            await self.repo.check_industries(pins, continuing=True)
        return resolution, frozenset(n.key for n in eligible)

    async def get_resolution(
        self, subject: str, app: str, resolution_id: str, revision: int | None
    ) -> Resolution:
        return await self._own_resolution(subject, app, resolution_id, revision)

    async def get_for_run(
        self, caller: str, subject: str, resolution_id: str, revision: int | None
    ) -> Resolution:
        """执行的应用替在等数据的任务看清单（哪几项定了、哪几项还没）。"""
        return await self._run_resolution(caller, subject, resolution_id, revision)

    async def _resolve_needs(
        self,
        subject: str,
        app: str,
        consumer: str,
        needs: Sequence[AnyNeed],
        params: TaskParams,
        *,
        continuing: bool = False,
    ) -> list[ResultItem]:
        if pins := industry_pins(needs):
            await self.repo.check_industries(pins, continuing=continuing)
        preferences = {
            p.key_id: p
            for p in await self.repo.preferences(subject, consumer)
            if p.vocab_version == VOCAB_VERSION
        }
        items: list[ResultItem] = []
        for need in needs:
            groups: dict[str | None, list[tuple[Wanted, ResultItem]]] = {}
            for wanted in expand(need, params):
                result = await self._resolve_one(
                    subject,
                    app,
                    need,
                    wanted,
                    preferences.get(key_id(wanted.key)),
                    params,
                )
                groups.setdefault(wanted.key.subject, []).append((wanted, result))
            for group in groups.values():
                items.extend(_settle_tentative(group))
        if len(items) > MAX_ITEMS:
            raise refused("too_many_items", f"more than {MAX_ITEMS} items")
        return items

    async def _resolve_one(
        self,
        subject: str,
        app: str,
        need: AnyNeed,
        wanted: Wanted,
        preference: Preference | None,
        params: TaskParams,
    ) -> ResultItem:
        if isinstance(wanted.key, FactKey):
            assert isinstance(need, FactNeed)
            return await self._resolve_facts(subject, app, need, wanted.key)
        assert isinstance(need, NeedSpec)
        key = wanted.key
        found = [
            c
            for c in await self.repo.candidates(
                subject,
                app,
                key,
                public_access=self.gate.allows(subject),
                as_of=params.task_date if need.period.disclosed_by_task_date else None,
            )
            if c.data_format in need.formats
            and (not need.sources or c.content_origin in need.sources)
        ]
        if need.period.disclosed_by_task_date:
            # 法定截止日用于展开报告期，实际披露日用于核定时点。
            found = [
                c
                for c in found
                if c.disclosed_on and c.disclosed_on <= params.task_date
            ]
        usable = [c for c in found if c.usable]
        shown = [c for c in usable if c.shown]
        reading_missing = False
        if need.reading != "original" and shown:
            with_reading = [await self._with_reading(c, need.reading) for c in shown]
            ready = [c for c in with_reading if c is not None]
            reading_missing = not ready
            shown = ready
        if shown:
            chosen, reason = _choose(shown, need, preference)
            if chosen is None:
                return ResultItem(
                    need.key, key, "ambiguous", candidates=tuple(shown), reason=reason
                )
            if len(chosen) >= need.min_count:
                return ResultItem(
                    need.key, key, "resolved", chosen=tuple(chosen), reason=reason
                )
        hidden = [c for c in usable if not c.shown]
        if hidden and not reading_missing:
            return ResultItem(need.key, key, "not_shown", candidates=tuple(hidden))
        if found and not usable:
            return ResultItem(need.key, key, "unusable", reason="disabled")
        if reading_missing:
            # 原件在、读法没齐：交 knowfeed 补读法
            return ResultItem(need.key, key, "to_confirm", reason="reading_missing")
        if key.source_query is not None:
            return ResultItem(need.key, key, "to_confirm")
        if key.subject is None:
            # 不限主体的：渠道按主体采，交不了 knowfeed
            return ResultItem(need.key, key, "not_collectable", reason="no_subject")
        if collectable(key.subject, key.doc_type):
            return ResultItem(need.key, key, "to_confirm")
        reason = "needs_url" if key.doc_type == "webpage" else "private"
        return ResultItem(need.key, key, "not_collectable", reason=reason)

    async def _resolve_facts(
        self, subject: str, app: str, need: FactNeed, key: FactKey
    ) -> ResultItem:
        """要哪些数（SDD 0051 第 2.2 节）：在他能用的资料的表格读法里找这一期这几个数，
        按披露版本挑；齐了就定，缺的交 knowfeed（取法由 knowfeed 定）。"""
        found = await self.repo.fact_candidates(
            subject, app, key, public_access=self.gate.allows(subject)
        )
        usable = [(c, facts) for c, facts in found if c.usable]
        if found and not usable:
            return ResultItem(need.key, key, "unusable", reason="disabled")
        shown = [(c, facts) for c, facts in usable if c.shown]
        picked = pick(key.need_for(need), [f for _, facts in shown for f in facts])
        if picked.undecided:
            return ResultItem(
                need.key,
                key,
                "ambiguous",
                candidates=tuple(c for c, _ in shown),
                reason="several_reports",
            )
        if not picked.missing:
            used = {(row.material_id, row.version_no) for row in picked.facts.values()}
            return ResultItem(
                need.key,
                key,
                "resolved",
                chosen=tuple(
                    c for c, _ in shown if (c.material_id, c.version_no) in used
                ),
                reason=key.disclosure,
            )
        hidden = [(c, facts) for c, facts in usable if not c.shown]
        if hidden:
            everything = pick(
                key.need_for(need), [f for _, facts in usable for f in facts]
            )
            if not everything.missing and not everything.undecided:
                return ResultItem(
                    need.key, key, "not_shown", candidates=tuple(c for c, _ in hidden)
                )
        return ResultItem(need.key, key, "to_confirm", reason="facts_missing")

    async def _with_reading(self, c: Candidate, reading: str) -> Candidate | None:
        """要正文、按页文字、表格的：取那一版最新的就绪读法；没有就是 None。"""
        version = await self.library.version(c.material_id, c.version_no)
        if version is None:
            return None
        ready = [
            r
            for r in await self.runs.renditions(version.id)
            if r.kind == reading and r.status == "ready"
        ]
        if not ready:
            return None
        latest = max(ready, key=lambda r: r.rendition_no)
        return Candidate(
            **{
                **c.__dict__,
                "rendition_kind": latest.kind,
                "rendition_no": latest.rendition_no,
                "rendition_sha256": latest.sha256,
            }
        )

    # 确认是 7 天内可用于受理/续签的授权依据，不是采集执行状态。
    # 是否正在取由消费方持有的 demand_id 与 knowfeed 回执证明；没有读法就仍待确认。
    # 不扫描别的任务确认单，否则失败旧单、甚至不同 reading 会锁住新任务。

    # —— 确认 ——

    async def confirm(
        self,
        subject: str,
        app: str,
        kind: str,
        items: list[dict[str, object]],
        supply: dict[str, object],
        *,
        task_ref: str | None = None,
        resolution_id: str | None = None,
        revision: int | None = None,
    ) -> tuple[Confirmation, list[dict[str, str]]]:
        """用户点一次；返回确认与入口分支（每条 ready：已经齐了，supply：交 knowfeed）。

        有清单的只认那张清单修订里待确认的条目（可以少确认几条：取消即降级或变更需求）；
        没清单的（给网址、按主题勾候选、直接按描述要）照样能确认。
        """
        self._resolving_app(app)
        if kind not in ("description", "url", "topic"):
            raise refused("kind_invalid", "kind is description, url or topic")
        if not 1 <= len(items) <= MAX_ITEMS:
            raise refused("items_invalid", f"give 1 to {MAX_ITEMS} items")
        if len(json.dumps(supply, ensure_ascii=False)) > MAX_SUPPLY_BYTES:
            raise refused("supply_too_large", "supply snapshot is too large")
        needs: tuple[dict[str, object], ...] = ()
        resolution = None
        if resolution_id is not None:
            if kind != "description":
                raise refused("kind_invalid", "a resolution confirms descriptions")
            resolution = await self._own_resolution(
                subject, app, resolution_id, revision
            )
        cleaned = [
            _confirm_item(kind, i, n + 1, resolution) for n, i in enumerate(items)
        ]
        if resolution is not None:
            used = {str(i["need_key"]) for i in cleaned}
            needs = tuple(n.as_dict() for n in resolution.needs if n.key in used)
        now = self.now()
        confirmation = await self.repo.add_confirmation(
            Confirmation(
                id=self.new_id(),
                subject=subject,
                app=app,
                kind=kind,  # type: ignore[arg-type]
                items=tuple(cleaned),
                supply=dict(supply),
                created_at=now,
                expires_at=now + CONFIRMATION_TTL,
                task_ref=task_ref,
                resolution_id=resolution.id if resolution else None,
                resolution_revision=resolution.revision if resolution else None,
                needs=needs,
            )
        )
        branches = []
        for item in cleaned:
            branch = "supply"
            if kind == "description":
                branch = await self._entry_branch(subject, app, confirmation, item)
            branches.append({"item_id": str(item["item_id"]), "branch": branch})
        return confirmation, branches

    async def _entry_branch(
        self,
        subject: str,
        app: str,
        confirmation: Confirmation,
        item: dict[str, object],
    ) -> str:
        """入口分支（0043 第 3.3 节第 4 条）：他已经能用、读法也齐 → ready；他还没有、
        但公开原件层这一份与要的读法都齐 → 当场按这次确认记一条引用，立即完成（ready）；
        否则交 knowfeed（supply）。"""
        key = key_from_dict(item["key"])  # type: ignore[arg-type]
        if isinstance(key, FactKey):
            return await self._facts_entry_branch(subject, app, confirmation, item, key)
        reading = str(item.get("reading") or "original")
        found = await self.repo.candidates(subject, app, key, public_access=True)
        for candidate in [c for c in found if c.usable and c.shown]:
            ready = (
                candidate
                if reading == "original"
                else await self._with_reading(candidate, reading)
            )
            if ready is None:
                continue
            if candidate.basis == "public":
                await self.library.add_holding(
                    Holding(
                        id=self.new_id(),
                        subject=subject,
                        material_id=candidate.material_id,
                        basis="reference",
                        license="via_expert",
                        created_at=self.now(),
                        version_no=candidate.version_no,
                        ref=f"confirmation:{confirmation.id}:{item['item_id']}",
                    )
                )
            return "ready"
        return "supply"

    async def _facts_entry_branch(
        self,
        subject: str,
        app: str,
        confirmation: Confirmation,
        item: dict[str, object],
        key: FactKey,
    ) -> str:
        """「要哪些数」的入口分支：他能用的、加上公开原件层的，这几个数都齐、
        挑得出 → ready（用到的公开原件当场记引用）；否则交 knowfeed。"""
        need = FactNeed(
            key=str(item.get("need_key") or "facts"),
            name="facts",
            subject=key.subject,
            start=key.period_end,
            end=key.period_end,
            codes=key.codes,
            consolidation=key.consolidation,
            duration=key.duration,
            disclosure=key.disclosure,
        )
        found = [
            (c, facts)
            for c, facts in await self.repo.fact_candidates(
                subject, app, key, public_access=True
            )
            if c.usable and c.shown
        ]
        picked = pick(need, [f for _, facts in found for f in facts])
        if picked.missing or picked.undecided:
            return "supply"
        used = {(row.material_id, row.version_no) for row in picked.facts.values()}
        for candidate, _ in found:
            if candidate.material_id in used and candidate.basis == "public":
                await self.library.add_holding(
                    Holding(
                        id=self.new_id(),
                        subject=subject,
                        material_id=candidate.material_id,
                        basis="reference",
                        license="via_expert",
                        created_at=self.now(),
                        version_no=candidate.version_no,
                        ref=f"confirmation:{confirmation.id}:{item['item_id']}",
                    )
                )
        return "ready"

    async def check_confirmation(
        self, caller: str, confirmation_id: str, subject: str
    ) -> Confirmation:
        """knowfeed 受理前核：确认真、是这个用户的、还在 7 天里。"""
        if caller not in SUPPLIERS:
            raise denied("service_scope_denied", "only knowfeed checks confirmations")
        confirmation = await self.repo.confirmation(confirmation_id)
        if confirmation is None or confirmation.subject != subject:
            raise not_found("confirmation")
        if not confirmation.valid(self.now()):
            raise denied(
                "confirmation_expired", "the confirmation is older than 7 days"
            )
        if pins := confirmation.industry_pins():
            await self.repo.check_industries(pins, continuing=True)
        return confirmation

    # —— 偏好 ——

    async def preferences(self, subject: str, consumer: str) -> list[Preference]:
        return [
            p
            for p in await self.repo.preferences(subject, consumer)
            if p.vocab_version == VOCAB_VERSION
        ]

    async def record_preference(
        self,
        subject: str,
        consumer: str,
        key: DescriptionKey,
        material_ids: list[str],
    ) -> Preference:
        """用户换过：记成偏好（按描述）。"""
        key.checked()
        if not 1 <= len(material_ids) <= MAX_ITEMS:
            raise refused("items_invalid", "give the chosen materials")
        return await self.repo.save_preference(
            Preference(
                subject=subject,
                consumer=consumer,
                key_id=key_id(key),
                material_ids=tuple(dict.fromkeys(material_ids)),
                vocab_version=VOCAB_VERSION,
                updated_at=self.now(),
            ),
            key,
        )

    # —— 内部 ——

    async def _own_resolution(
        self, subject: str, app: str, resolution_id: str, revision: int | None
    ) -> Resolution:
        found = await self.repo.resolution(resolution_id, revision)
        if found is None or found.subject != subject or found.app != app:
            raise not_found("resolution")
        return found

    async def _run_resolution(
        self, caller: str, subject: str, resolution_id: str, revision: int | None
    ) -> Resolution:
        if caller not in RESOLVING_APPS:
            raise denied("service_scope_denied", "only executing apps may do this")
        return await self._own_resolution(subject, caller, resolution_id, revision)

    @staticmethod
    def _resolving_app(app: str) -> None:
        if app not in RESOLVING_APPS:
            raise refused("app_invalid", "resolution runs for knowbench or knowlab")


def _checked_needs(
    needs: Sequence[AnyNeed], *, allow_empty: bool = False
) -> list[AnyNeed]:
    if not (0 if allow_empty else 1) <= len(needs) <= MAX_NEEDS:
        raise refused("needs_invalid", f"give 1 to {MAX_NEEDS} needs")
    checked = [n.checked() for n in needs]
    # A query is an acquisition, not a timeless document descriptor. Keep this
    # identity through revision/refresh, but never silently reuse a prior task's
    # "latest" response for a newly proposed query.
    for index, need in enumerate(checked):
        if isinstance(need, NeedSpec) and need.source_query:
            query = json.loads(need.source_query)
            if not query.get("request_id"):
                query["request_id"] = uuid.uuid4().hex
                checked[index] = replace(
                    need,
                    source_query=json.dumps(
                        query, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    ),
                )
    if len({n.key for n in checked}) != len(checked):
        raise refused("need_key_taken", "each need needs its own key")
    return checked


def _choose(
    shown: list[Candidate], need: NeedSpec, preference: Preference | None
) -> tuple[list[Candidate] | None, str | None]:
    """挑：偏好优先，其次按优先策略分档；挑不出来（同档多于空位）就是有歧义。"""
    preferred_ids = preference.material_ids if preference else ()
    preferred = [c for c in shown if c.material_id in preferred_ids]
    remaining = [c for c in shown if c.material_id not in preferred_ids]
    chosen: list[Candidate] = []
    for tier in rank(preferred, need.priority) + rank(remaining, need.priority):
        room = need.max_count - len(chosen)
        if room <= 0:
            break
        if len(tier) > room:
            return None, "several_candidates"
        chosen.extend(tier)
    return chosen, "preference" if preferred else need.priority


def _settle_tentative(
    group: list[tuple[Wanted, ResultItem]],
) -> list[ResultItem]:
    """一个主体的「最近 N 期」：没到截止的那一期拿到了就用它、去掉最老的一期，
    没拿到就不列（不算缺）。"""
    tentative = [r for w, r in group if w.tentative]
    firm = [r for w, r in group if not w.tentative]
    used = [r for r in tentative if r.status == "resolved"]
    if used and firm:
        firm = firm[: len(firm) - len(used)]
    return used + firm


def _confirm_item(
    kind: str, given: dict[str, object], number: int, resolution: Resolution | None
) -> dict[str, object]:
    item_id = f"c{number}"
    if kind == "description":
        raw = given.get("key")
        if not isinstance(raw, dict):
            raise refused("item_invalid", "a description item has a key")
        key = key_from_dict(raw).checked()
        need_key = given.get("need_key")
        reading = given.get("reading") or "original"
        if reading not in ("original", "text", "pages", "table"):
            raise refused("reading_invalid", "reading is invalid")
        if resolution is not None:
            allowed = {
                (i.need_key, json.dumps(i.key.as_dict(), sort_keys=True))
                for i in resolution.items
                if i.status == "to_confirm"
            }
            if (need_key, json.dumps(key.as_dict(), sort_keys=True)) not in allowed:
                raise denied(
                    "outside_resolution", "an item is not waiting for confirmation"
                )
            need = next(n for n in resolution.needs if n.key == need_key)
            reading = need.reading
            required = need.required
        else:
            required = bool(given.get("required", True))
        return {
            "item_id": item_id,
            "key": key.as_dict(),
            "need_key": need_key,
            "reading": reading,
            "required": required,
        }
    url = given.get("url")
    if not isinstance(url, str) or not _URL.fullmatch(url):
        raise refused("url_invalid", "url is invalid")
    item: dict[str, object] = {"item_id": item_id, "url": url}
    if kind == "topic":
        ref = given.get("candidate_ref")
        if not isinstance(ref, str) or not 1 <= len(ref) <= 255:
            raise refused("candidate_invalid", "a topic pick names its candidate")
        item["candidate_ref"] = ref
    title = given.get("title")
    if isinstance(title, str):
        item["title"] = title[:200]
    follow_links = given.get("follow_links")
    if follow_links is not None:
        item["follow_links"] = bool(follow_links)
    return item
