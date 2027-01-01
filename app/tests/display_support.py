"""Exercise application display only through the owner's preview and decision."""

from uuid import uuid4

from app.domain.display import DisplayDecision, DisplayRequest, PreferenceDecision
from app.domain.library_search import MaterialTarget
from app.domain.run_consent import ReadWithdrawal, RunTarget
from app.domain.user_data import Owner


async def set_display(lib, subject, material_id, app, visible=True, version_no=1):
    request = DisplayRequest(
        app=app,
        visible=visible,
        targets=(MaterialTarget(material_id=material_id, version_no=version_no),),
    )
    impact = await lib.display_preview(subject, request)
    return await lib.decide_display(
        subject,
        DisplayDecision(
            request=request,
            operation_id=uuid4(),
            checks=impact.checks,
            preview_id=impact.preview_id,
        ),
    )


async def choose_display(
    lib, subject, *, upload=("knowbench", "knowlab"), collected=(), revision=0
):
    return await lib.change_preference(
        subject,
        PreferenceDecision(
            revision=revision, operation_id=uuid4(), upload=upload, collected=collected
        ),
    )


async def withdraw_input(runs, subject, grant):
    [item] = grant.items
    target = RunTarget(
        grant_id=grant.id, material_id=item.material_id, version_no=item.version_no
    )
    owner = Owner(subject, grant.executor_app)
    current = await runs.run_use(owner, target)
    result = await runs.run_use(
        owner,
        target,
        ReadWithdrawal(
            operation_id=uuid4(),
            revision=current.revision,
            preview_id=current.preview_id,
        ),
    )
    assert result.state == "revoked"
    return result
