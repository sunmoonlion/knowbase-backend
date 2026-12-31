"""Client-side steps for a real HTTP file transfer in isolated tests."""

import hashlib
from uuid import uuid4

from test_user_data import CSV

WEB = "/api/web/v1/library"


def details(data=CSV, path="入库/明细.csv"):
    return dict(path=path, size=len(data), sha256=hashlib.sha256(data).hexdigest())


def address():
    return f"{WEB}/uploads/{uuid4()}/{uuid4()}"


async def stage(client, data=CSV, path="入库/明细.csv", url=None):
    url = url or address()
    manifest = details(data, path)
    init = await client.post(url, json=manifest)
    assert init.status_code == 200, init.text
    for i in init.json()["missing"]:
        size = init.json()["part_size"]
        part = await client.put(
            f"{url}/parts/{i}", content=data[i * size : (i + 1) * size]
        )
        assert part.status_code == 200, part.text
    return url


async def review(client, url):
    response = await client.get(url + "/review")
    assert response.status_code == 200, response.text
    return response.json()


async def save(client, url, **params):
    checked = await review(client, url)
    payload = {"action": "new", "review": checked["review"], **params}
    result = await client.post(url + "/save", json=payload)
    assert result.status_code == 200, result.text
    return result.json()
