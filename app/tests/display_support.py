"""Exercise application display only through the owner's preview and decision."""

from uuid import uuid4

from app.domain.display import DisplayDecision, DisplayRequest, DisplayTarget


async def set_display(lib, subject, material_id, app, visible=True, version_no=1):
    request = DisplayRequest(
        app=app,
        visible=visible,
        targets=(DisplayTarget(material_id=material_id, version_no=version_no),),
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
