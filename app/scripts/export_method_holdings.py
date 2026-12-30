"""Export only the two authenticated method holding consumers, or check for drift."""

import argparse
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

from app.domain.personal_methods import HoldingNotice, HoldingReceipt

APP = Path(__file__).resolve().parents[1]
WORKSPACE = APP.parents[2]
CONTRACT = APP.parents[1] / "contracts/method-holdings/v1"


def encoded(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n"


def generated() -> Iterator[tuple[Path, str]]:
    domain = (APP / "app/domain/personal_methods.py").read_text()
    _, wire_source = domain.split("# Exported imports")
    imports, body = wire_source.split("# Holding wire model")
    models, _ = body.split("# Personal web views")
    shared = (
        (CONTRACT / "client.py.in")
        .read_text()
        .replace("@IMPORTS@", imports.strip())
        .replace("@MODELS@", models.strip())
    )
    schemas = {
        m.__name__: m.model_json_schema() for m in (HoldingNotice, HoldingReceipt)
    }
    wire = encoded(schemas)
    yield CONTRACT / "messages.json", wire
    for app, source, relation in (
        ("knowlab", "author", "user-data-directory"),
        ("knowmart", "market", "user-data-purchase"),
    ):
        repo = WORKSPACE / f"{app}-app"
        client = shared.replace("@RELATION@", relation).replace("@SOURCE@", source)
        yield (
            repo / f"{app}-backend/app/app/infrastructure/external/method_holding.py",
            client,
        )
        yield (
            repo / "contracts/knowbase-method-holdings-lock.json",
            encoded(
                {
                    "contract": "knowbase/method-holdings/v1",
                    "source": source,
                    "scope": f"knowbase:{relation}",
                    "messages_sha256": hashlib.sha256(wire.encode()).hexdigest(),
                    "client_sha256": hashlib.sha256(client.encode()).hexdigest(),
                }
            ),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    check = parser.parse_args().check
    for target, value in generated():
        if check:
            if not target.exists() or target.read_text() != value:
                raise SystemExit(f"Contract drift in {target}")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(value)
