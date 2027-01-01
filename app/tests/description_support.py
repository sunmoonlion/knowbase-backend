"""Exercise the same preview and decision as the personal material page."""

from uuid import uuid4


async def edit_description(client, path, json):
    current = await client.get(path)
    assert current.status_code == 200, current.text
    form = dict(
        description=json,
        revision=current.json()["description_revision"],
        version=current.json()["version"]["version_no"],
    )
    preview = await client.post(path + "/description/preview", json=form)
    if preview.status_code != 200:
        return preview
    change = preview.json()
    reply = await client.post(
        path + "/description/changes",
        json=dict(
            **form,
            operation=str(uuid4()),
            reason="本人核对原归属及用途",
            digest=change["digest"],
        ),
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["revision"] == form["revision"] + 1
    return await client.get(path)
