#!/usr/bin/env python3
"""Convert Kubernetes CustomResourceDefinition JSON/YAML files to JSON Schema.

Vendored from yannh/kubeconform@6ae8c45bc156ceeb1d421e9b217cfc0c7ba5828d
(scripts/openapi2jsonschema.py) and restricted to local files only.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any


def additional_properties(data: Any, skip: bool = False) -> Any:
    """Recreate kubectl's openAPIV3Schema additionalProperties behavior."""
    if isinstance(data, dict):
        if "properties" in data and not skip:
            if "additionalProperties" not in data:
                data["additionalProperties"] = False
        for value in data.values():
            additional_properties(value)
    return data


def replace_int_or_string(data: Any) -> Any:
    if isinstance(data, dict):
        new: dict[str, Any] = {}
        for key, value in data.items():
            if isinstance(value, dict) and value.get("format") == "int-or-string":
                new[key] = {"oneOf": [{"type": "string"}, {"type": "integer"}]}
            else:
                new[key] = replace_int_or_string(value)
        return new
    if isinstance(data, list):
        return [replace_int_or_string(item) for item in data]
    return data


def write_schema_file(schema: dict[str, Any], filename: str) -> None:
    schema = additional_properties(
        schema, skip=not os.getenv("DENY_ROOT_ADDITIONAL_PROPERTIES")
    )
    schema = replace_int_or_string(schema)
    schema_json = json.dumps(schema, indent=2)
    safe_name = os.path.basename(filename)
    with open(safe_name, "w", encoding="utf-8") as handle:
        print(schema_json, file=handle)
    print(f"JSON schema written to {safe_name}")


def load_documents(crd_file: str) -> list[Any]:
    path = Path(crd_file)
    if path.suffix.lower() == ".json":
        with path.open("r", encoding="utf-8") as handle:
            doc = json.load(handle)
        return [doc] if doc is not None else []

    import yaml

    def construct_value(_load: Any, node: Any) -> Any:
        if not isinstance(node, yaml.ScalarNode):
            raise yaml.constructor.ConstructorError(
                "while constructing a value",
                node.start_mark,
                f"expected a scalar, but found {node.id}",
                node.start_mark,
            )
        yield str(node.value)

    yaml.SafeLoader.add_constructor("tag:yaml.org,2002:value", construct_value)
    with path.open("r", encoding="utf-8") as handle:
        return [doc for doc in yaml.load_all(handle, Loader=yaml.SafeLoader) if doc is not None]


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(f"Missing FILE parameter.\nUsage: {argv[0]} [FILE]", file=sys.stderr)
        return 1

    filename_format = os.getenv("FILENAME_FORMAT", "{kind}_{version}")

    for crd_file in argv[1:]:
        defs: list[dict[str, Any]] = []
        for doc in load_documents(crd_file):
            if not isinstance(doc, dict):
                continue
            if "items" in doc and isinstance(doc["items"], list):
                defs.extend(item for item in doc["items"] if isinstance(item, dict))
            if doc.get("kind") == "CustomResourceDefinition":
                defs.append(doc)

        for crd in defs:
            spec = crd.get("spec")
            if not isinstance(spec, dict):
                continue
            names = spec.get("names") or {}
            kind = names.get("kind")
            fullgroup = spec.get("group")
            if not kind or not fullgroup:
                continue
            group = fullgroup.split(".")[0]

            versions = spec.get("versions")
            if versions:
                for version in versions:
                    if not isinstance(version, dict):
                        continue
                    schema = None
                    if isinstance(version.get("schema"), dict) and "openAPIV3Schema" in version["schema"]:
                        schema = version["schema"]["openAPIV3Schema"]
                    elif isinstance(spec.get("validation"), dict) and "openAPIV3Schema" in spec["validation"]:
                        schema = spec["validation"]["openAPIV3Schema"]
                    if schema is None:
                        continue
                    filename = (
                        filename_format.format(
                            kind=kind,
                            group=group,
                            fullgroup=fullgroup,
                            version=version["name"],
                        ).lower()
                        + ".json"
                    )
                    write_schema_file(schema, filename)
            elif isinstance(spec.get("validation"), dict) and "openAPIV3Schema" in spec["validation"]:
                filename = (
                    filename_format.format(
                        kind=kind,
                        group=group,
                        fullgroup=fullgroup,
                        version=spec["version"],
                    ).lower()
                    + ".json"
                )
                write_schema_file(spec["validation"]["openAPIV3Schema"], filename)

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
