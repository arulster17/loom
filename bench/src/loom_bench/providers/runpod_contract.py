"""RunPod REST v2 contract checks for tests (docs/runpod-v2-migration-spec.md D14, §6.2).

The schemas come from `runpod_openapi_v2.json`, a subset of RunPod's OpenAPI document
written by `scripts/vendor_runpod_openapi.py` (source, version and sha256 in its
`x-loom-source`). OpenAPI 3.1 schemas are JSON Schema 2020-12, so a plain
`Draft202012Validator` with the subset in a `referencing` registry resolves its
`#/components/schemas/...` references. `format` is not enforced (as RunPod's own
validator need not either); the closed copies (`PodClosed`, ...) refuse unknown keys at
the top level of each response object and, for a pod, in its nested `runtime` (with its
`ports[]`, `gpus[]`, `cpu`, `memory`), `gpu`, `cpu`, `ssh` (with its endpoints) and
`globalNetworking`, so an older port shape (GraphQL's `privatePort`/`publicPort`) is
refused too; `assert_no_v1_keys` refuses the v1 field names anywhere in a body.
`shape_diff` compares an answer with a real one (`runpod_fake.real_pod`) where the schema
allows more than RunPod sends: key sets at every level and JSON types.

Used by the fake RunPod (every response it sends, and every create body it receives) and
by the contract tests. Never used outside tests.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from functools import cache
from importlib import resources
from typing import Any

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from referencing import Registry
from referencing.jsonschema import DRAFT202012

SUBSET = "runpod_openapi_v2.json"
_URI = "urn:loom:runpod-openapi-v2"

# v1 field names that must not appear anywhere in a v2 response or a "good" fixture
# (spec D14): each was renamed or dropped in v2.
V1_KEYS = frozenset(
    {
        "desiredStatus",
        "costPerHr",
        "adjustedCostPerHr",
        "machine",
        "machineId",
        "publicIp",
        "portMappings",
        "gpuTypeIds",
        "gpuCount",
        "imageName",
        "lastStatusChange",
        "networkVolumeId",
        "networkVolume",
    }
)


class ContractError(AssertionError):
    """An instance does not match the vendored RunPod v2 schema (or carries v1 keys)."""


@cache
def subset() -> dict[str, Any]:
    """The vendored subset (parsed once)."""
    text = resources.files("loom_bench.providers").joinpath(SUBSET).read_text(encoding="utf-8")
    data: dict[str, Any] = json.loads(text)
    return data


def source() -> dict[str, Any]:
    """Where the subset came from: url, version, sha256, fetch date."""
    src: dict[str, Any] = subset()["x-loom-source"]
    return src


def schema_names() -> list[str]:
    return sorted(subset()["components"]["schemas"])


@cache
def _registry() -> Registry[Any]:
    return Registry().with_resource(_URI, DRAFT202012.create_resource(subset()))


@cache
def validator(name: str) -> Any:
    """A `Draft202012Validator` for `#/components/schemas/<name>` of the subset."""
    if name not in subset()["components"]["schemas"]:
        raise KeyError(f"no schema {name!r} in {SUBSET}")
    return Draft202012Validator(
        {"$ref": f"{_URI}#/components/schemas/{name}"}, registry=_registry()
    )


def _where(path: Any) -> str:
    out = "$"
    for part in path:
        out += f"[{part}]" if isinstance(part, int) else f".{part}"
    return out


def errors(instance: Any, name: str) -> list[str]:
    """Every validation error of `instance` against schema `name`, as `$.path: message`
    (empty when valid). Errors under `allOf`/`$ref` are flattened to their leaves."""
    out: list[str] = []

    def leaves(err: Any) -> Iterator[Any]:
        if err.context:
            for sub in err.context:
                yield from leaves(sub)
        else:
            yield err

    for err in validator(name).iter_errors(instance):
        for leaf in leaves(err):
            out.append(f"{_where(leaf.absolute_path)}: {leaf.message}")
    return sorted(set(out))


def is_valid(instance: Any, name: str) -> bool:
    return bool(validator(name).is_valid(instance))


def v1_keys(obj: Any, _path: str = "$") -> list[str]:
    """Paths of every v1 key (`V1_KEYS`) anywhere in `obj`, searched recursively."""
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            here = f"{_path}.{key}"
            if key in V1_KEYS:
                found.append(here)
            found.extend(v1_keys(value, here))
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            found.extend(v1_keys(value, f"{_path}[{i}]"))
    return found


def assert_no_v1_keys(obj: Any, *, what: str = "body") -> None:
    found = v1_keys(obj)
    if found:
        raise ContractError(f"{what} carries RunPod v1 keys: {', '.join(found)}")


def check(instance: Any, name: str, *, what: str | None = None) -> None:
    """Raise `ContractError` unless `instance` matches schema `name` and has no v1 key."""
    label = what or name
    problems = errors(instance, name)
    if problems:
        raise ContractError(f"{label} does not match {name}: " + "; ".join(problems[:20]))
    assert_no_v1_keys(instance, what=label)


# Objects keyed by free names (a pod's `env`): only the types of their values count.
MAP_PATHS = frozenset({"$.env"})


def json_type(value: Any) -> str:
    """The JSON type of a parsed value (`integer` and `number` apart, as the schema has them)."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def shape_diff(got: Any, real: Any, _path: str = "$") -> list[str]:
    """Where `got` is not shaped like `real` (empty when it is): the same JSON type at
    every path, the same keys in every object, and every array item shaped like `real`'s
    first item (an empty array on either side matches any array). Values are not compared;
    objects in `MAP_PATHS` are compared by the types of their values only."""
    got_type, real_type = json_type(got), json_type(real)
    if got_type != real_type:
        return [f"{_path}: {got_type}, real {real_type}"]
    out: list[str] = []
    if isinstance(got, dict):
        if _path in MAP_PATHS:
            if got and real:
                ref = next(iter(real.values()))
                for key, value in got.items():
                    out += shape_diff(value, ref, f"{_path}.{key}")
            return out
        out += [
            f"{_path}.{k}: missing (the real answer has it)" for k in sorted(set(real) - set(got))
        ]
        out += [f"{_path}.{k}: not in the real answer" for k in sorted(set(got) - set(real))]
        for key in sorted(set(got) & set(real)):
            out += shape_diff(got[key], real[key], f"{_path}.{key}")
    elif isinstance(got, list) and got and real:
        for i, item in enumerate(got):
            out += shape_diff(item, real[0], f"{_path}[{i}]")
    return out
