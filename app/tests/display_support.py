"""Exercise application display only through the owner's preview and decision."""

from uuid import uuid4

from app.domain.display import DisplayDecision, DisplayRequest, PreferenceDecision
from app.domain.library_search import MaterialTarget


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
            preview_id=impact.preview_id,
            revision=impact.revision,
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
