"""Versioned KnowBase queries backed by live data grants."""

import hashlib
import json

from app.application.services.data_functions import TOOLS


def object_schema(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


REGISTERED_QUERIES = tuple(TOOLS)
FACT_QUERIES = ("query_facts", "read_facts", "query_metric")


def auxiliary_output_schema(name):
    string = {"type": "string"}
    nullable = {"type": ["string", "null"]}
    integer = {"type": "integer"}

    def array(item):
        return {"type": "array", "items": item}

    if name == "lookup":
        return object_schema(
            {
                "status": {"enum": ["shown", "held", "unusable", "absent"]},
                "zone": {"enum": ["own", "public", None]},
            }
        )
    if name == "list_library":
        item = object_schema(
            {
                "material_id": string,
                "name": string,
                "version_no": integer,
                "subject": nullable,
                "doc_type": nullable,
                "period_end": nullable,
                "category": string,
            }
        )
        return object_schema({"materials": array(item)})
    if name == "describe_items":
        return object_schema(
            {
                "version": integer,
                "cas_taxonomy": string,
                "company_types": array(string),
                "items": array(
                    object_schema(
                        {
                            "code": string,
                            "name": string,
                            "statement": string,
                            "company_types": array(string),
                            "aliases": array(string),
                            "cas_element": nullable,
                            "cas_note": nullable,
                        }
                    )
                ),
                "metrics": array(
                    object_schema(
                        dict.fromkeys(("key", "name", "kind", "formula"), string)
                    )
                ),
                "vocabulary": {
                    "type": "object",
                    "required": [
                        "version",
                        "doc_classes",
                        "doc_types",
                        "editions",
                        "topics",
                        "classification_revision",
                        "industries",
                        "specialties",
                        "languages",
                        "attributes",
                    ],
                },
            }
        )
    source = {"material_id": string, "version_no": integer, "sha256": string}
    if name == "read_method_input":
        return object_schema(
            {
                "source": object_schema(
                    source | {"grant_id": string, "method_call_id": string}
                ),
                "text": string,
            }
        )
    if name != "search_evidence":
        raise ValueError("Unknown data operation")
    hit = object_schema(
        {
            "source": object_schema(
                source
                | {
                    "reading": string,
                    "reading_sha256": string,
                    "page": {"type": ["integer", "null"]},
                    "line": {"type": ["integer", "null"]},
                    "start": integer,
                    "end": integer,
                }
            ),
            "snippet": string,
            "score": {"type": "number", "minimum": 0, "maximum": 1},
        }
    )
    return object_schema(
        {
            "method": {"const": "hybrid"},
            "coverage": {"enum": ["complete", "partial", "unavailable", "no_scope"]},
            "materials_searched": integer,
            "passages": array(hit),
        }
    )


def fact_row_schema():
    nullable_text = {"type": ["string", "null"]}
    source = object_schema(
        {
            "material_id": {"type": "string"},
            "name": {"type": "string"},
            "version_no": {"type": "integer"},
            "reading": {"type": "string"},
            "reading_status": {"enum": ["current", "corrected", "unconfirmed"]},
            "page": {"type": ["integer", "null"]},
        }
    )
    return object_schema(
        {
            "ref": {"type": "string"},
            "subject": nullable_text,
            "code": nullable_text,
            "label": {"type": "string"},
            "value": nullable_text,
            "unit": {"type": "string"},
            "currency": {"type": "string"},
            "period_end": nullable_text,
            "duration": nullable_text,
            "consolidation": nullable_text,
            "source": source,
        }
    )


def input_list_schema():
    text = {"type": "string"}
    nullable = {"type": ["string", "null"]}
    integer = {"type": "integer"}
    item = object_schema(
        {
            "material_id": text,
            "name": nullable,
            "version_no": integer,
            "subject": nullable,
            "doc_type": nullable,
            "period_start": nullable,
            "period_end": nullable,
            "readings": {"type": "array", "items": text},
            "owner": {"enum": ["public", "yours", "author"]},
            "basis": text,
            "grant_revision": integer,
        }
    )
    output_schema = object_schema({"inputs": {"type": "array", "items": item}})
    output_schema["properties"]["run"] = text
    return output_schema


def material_read_schema():
    text = {"type": "string"}
    nullable = {"type": ["string", "null"]}
    integer = {"type": "integer"}
    flag = {"type": "boolean"}
    source = object_schema(
        {
            "material_id": text,
            "version_no": integer,
            "sha256": text,
            "reading": nullable,
        }
    )
    page = object_schema({"page": integer, "text": text})
    variants = [
        {"pages": {"type": "array", "items": page}, "total_pages": integer},
        {
            "title": nullable,
            "published_on": nullable,
            "text": text,
            "offset": integer,
            "more": flag,
        },
        {
            "media_type": text,
            "sheets": {"type": "array", "items": text},
            "header": nullable,
        },
        {"text": text, "more": flag},
    ]
    return {
        "type": "object",
        "oneOf": [object_schema({"source": source, **variant}) for variant in variants],
    }


def fact_output_schema(name):
    facts = {"type": "array", "items": fact_row_schema()}
    output = {"facts": facts}
    if name == "read_facts":
        output["not_found"] = {"type": "array", "items": {"type": "string"}}
    elif name == "query_metric":
        text = {"type": "string"}
        nullable = {"type": ["string", "null"]}
        value = object_schema(
            {
                "subject": nullable,
                "period_end": text,
                "duration": text,
                "consolidation": text,
                "value": nullable,
                "inputs": facts,
            }
        )
        output = {
            "metric": text,
            "name": text,
            "formula": text,
            "values": {"type": "array", "items": value},
        }
    return object_schema(output)


def function_revision(name):
    if name not in REGISTERED_QUERIES:
        raise ValueError("Unknown KnowBase query")
    if name == "read_input":
        output_schema = material_read_schema()
    elif name == "list_inputs":
        output_schema = input_list_schema()
    elif name in FACT_QUERIES:
        output_schema = fact_output_schema(name)
    else:
        output_schema = auxiliary_output_schema(name)
    operation = TOOLS[name]
    contract = {
        "description": operation["description"],
        "operation": name,
        "scenes": {
            "list_library": ["native"],
            "read_method_input": ["incubation", "step"],
            "read_input": ["native", "step"],
            "describe_items": ["native", "step"],
            "lookup": ["native", "step"],
        }.get(name, ["incubation", "native", "planning", "step"]),
        "required_permissions": [
            {
                "list_inputs": "inputs.list",
                "read_input": "inputs.read",
                "describe_items": "vocabulary.read",
                "lookup": "materials.lookup",
                "search_evidence": "evidence.search",
                "list_library": "library.list",
                "read_method_input": "method.inputs.read",
            }.get(name, "facts.read")
        ],
        "input_schema": operation["inputSchema"],
        "output_schema": output_schema,
    }
    expected = {
        "provider": "knowbase",
        "name": name,
        "version": 2 if name in FACT_QUERIES or name == "search_evidence" else 1,
        "contract": contract,
    }
    encoded = json.dumps(
        expected, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()
    expected["digest"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    return expected
