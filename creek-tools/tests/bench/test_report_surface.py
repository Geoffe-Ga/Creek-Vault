"""The report's shape and its version number move together, or a test fails.

:data:`~creek_mcp.bench.report.REPORT_SCHEMA_VERSION` promises that two reports
with one number have one shape. Four changes broke that promise without anyone
deciding to, because nothing asked the question (#1915). This asks it.

``report_surface.json`` records every model, field, type, required flag and
closed vocabulary reachable from :class:`~creek_mcp.bench.report.BenchReport`,
beside the version they belong to. To change the shape: bump the version, say
why in its docstring, and record the new surface with
``python -m tests.bench.test_report_surface``.

The surface is reduced from the JSON schema rather than compared with it, so a
docstring edit or a pydantic upgrade that words the schema differently does not
fail here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

from creek_mcp.bench import HARNESS_VERSION
from creek_mcp.bench.report import REPORT_SCHEMA_VERSION, BenchReport

_SURFACE_FILE: Final[Path] = Path(__file__).with_name("report_surface.json")


def _type_of(node: dict[str, Any]) -> str:
    """Reduce one JSON-schema node to a short, stable type expression."""
    if "$ref" in node:
        return str(node["$ref"]).rsplit("/", maxsplit=1)[-1]
    if "anyOf" in node:
        return " | ".join(sorted(_type_of(option) for option in node["anyOf"]))
    if "const" in node:
        return json.dumps(node["const"])
    if "enum" in node:
        return " | ".join(json.dumps(value) for value in sorted(node["enum"]))
    if node.get("type") == "array":
        return f"array[{_type_of(node['items'])}]"
    if isinstance(node.get("additionalProperties"), dict):
        return f"map[{_type_of(node['additionalProperties'])}]"
    return str(node.get("type", "any"))


def _definition(node: dict[str, Any]) -> str | dict[str, str]:
    """Reduce a vocabulary to its members, or a model to its fields."""
    if "properties" not in node:
        return _type_of(node)
    required = set(node.get("required", ()))
    return {
        name: f"{_type_of(field)}{'' if name in required else ' (optional)'}"
        for name, field in sorted(node["properties"].items())
    }


def _surface() -> dict[str, Any]:
    """Return the current report's version and everything a reader can see."""
    schema = BenchReport.model_json_schema()
    definitions = {BenchReport.__name__: schema, **schema["$defs"]}
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "definitions": {
            name: _definition(node) for name, node in sorted(definitions.items())
        },
    }


def test_the_report_shape_is_the_one_recorded_for_its_version() -> None:
    """A field or vocabulary change without a version bump fails here."""
    recorded = json.loads(_SURFACE_FILE.read_text(encoding="utf-8"))
    current = _surface()
    assert current["schema_version"] == recorded["schema_version"], (
        "REPORT_SCHEMA_VERSION moved: record its surface with "
        "`python -m tests.bench.test_report_surface`"
    )
    assert current["definitions"] == recorded["definitions"], (
        "the report's shape changed under an unchanged REPORT_SCHEMA_VERSION: "
        "bump it, then record the new surface"
    )


def test_the_surface_reaches_the_vocabularies_that_moved_unseen() -> None:
    """Each kind of change #1915 lists is visible in what is compared.

    Without this, a walker that stopped descending would compare two equally
    empty surfaces and pass.
    """
    definitions = _surface()["definitions"]
    assert '"insufficient_quota"' in definitions["Outcome"]
    assert definitions["RunMetadata"]["provider"] == '"fake" | "ollama" | "pool"'
    assert definitions["RunMetadata"]["pool_vendor"] == "null | string (optional)"
    assert definitions["BenchReport"]["tokens_per_reflection"] == "TokensPerReflection"
    assert definitions["DimensionScore"]["score"] == "null | number"


def test_the_version_is_stated_once() -> None:
    """The constant, the field and the harness's major version agree."""
    field = BenchReport.model_fields["schema_version"]
    assert field.default == REPORT_SCHEMA_VERSION
    assert int(HARNESS_VERSION.split(".")[0]) == REPORT_SCHEMA_VERSION


if __name__ == "__main__":
    _SURFACE_FILE.write_text(json.dumps(_surface(), indent=2) + "\n", encoding="utf-8")
