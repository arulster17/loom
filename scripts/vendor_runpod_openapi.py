"""Vendor the part of RunPod's REST v2 OpenAPI document that Loom checks against.

Usage: uv run python scripts/vendor_runpod_openapi.py <openapi.json> [--out PATH]
       [--fetched YYYY-MM-DD] [--url URL]

Reads the document RunPod serves at https://api.runpod.io/v2/openapi.json (read as data),
keeps the closure of `$ref`s from the schemas Loom uses (docs/runpod-v2-migration-spec.md
§6.2) and writes it, with where it came from, to
`bench/src/loom_bench/providers/runpod_openapi_v2.json` (package data, so the bench,
pool manager and devstack tests can all load it through `importlib.resources`).

`Pod` and the list and error schemas are open (no `unevaluatedProperties: false`), so an
object carrying v1 keys next to the v2 ones would still validate. The script therefore
also writes closed copies (`PodClosed`, `ListPodsResponseClosed`, ...): the original
behind a `$ref`, with `unevaluatedProperties: false` beside it and the list items closed
the same way. `PodClosed` closes the pod's nested `runtime` (and its ports, GPU, CPU and
memory entries), `gpu`, `cpu`, `ssh` (and its endpoints) and `globalNetworking` too.
`loom_bench.providers.runpod_contract` checks the fake's responses against those.

The output is deterministic: running the script again on the same document gives the same
bytes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "bench" / "src" / "loom_bench" / "providers" / "runpod_openapi_v2.json"
SOURCE_URL = "https://api.runpod.io/v2/openapi.json"
FETCHED = "2026-12-03"
EXPECTED_VERSION = "2.0.0"
PREFIX = "#/components/schemas/"

ROOTS = (
    "Pod",
    "CreatePodRequest",
    "ListPodsResponse",
    "ListNetworkVolumesResponse",
    "ListQueuedPodsResponse",
    "NetworkVolume",
    "QueuedPod",
    "ErrorResponse",
    "ConflictResponse",
    "Pagination",
)


def _refs(node: Any) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                found.append(value)
            else:
                found.extend(_refs(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_refs(value))
    return found


def closure(schemas: dict[str, Any], roots: tuple[str, ...] = ROOTS) -> list[str]:
    """Every schema name reachable from `roots` through `$ref`, roots first."""
    seen: list[str] = []
    todo = list(roots)
    while todo:
        name = todo.pop(0)
        if name in seen:
            continue
        if name not in schemas:
            raise SystemExit(f"schema {name!r} is not in the document")
        seen.append(name)
        for ref in _refs(schemas[name]):
            if not ref.startswith(PREFIX):
                raise SystemExit(f"{name}: unsupported $ref {ref!r}")
            todo.append(ref.removeprefix(PREFIX))
    return seen


def _closed(name: str, **properties: Any) -> dict[str, Any]:
    schema: dict[str, Any] = {"$ref": PREFIX + name}
    if properties:
        schema["properties"] = properties
    schema["unevaluatedProperties"] = False
    return schema


def closed_copies() -> dict[str, Any]:
    """Closed versions of the response schemas (the originals are open).

    `PodClosed` also closes the pod's nested objects that carry data Loom reads or that an
    older shape could hide in (`runtime` with its `ports[]`, `gpus[]`, `cpu` and `memory`;
    `gpu`, `cpu`, `ssh` with its endpoints, `globalNetworking`): `unevaluatedProperties`
    on the pod does not reach into them, so e.g. GraphQL's `runtime.ports[].privatePort`
    would otherwise pass."""

    def ref(name: str) -> dict[str, Any]:
        return {"$ref": PREFIX + name}

    def items(name: str) -> dict[str, Any]:
        return {"type": "array", "items": ref(name)}

    def nullable(name: str) -> dict[str, Any]:
        return {"anyOf": [ref(name), {"type": "null"}]}

    pagination = ref("PaginationClosed")
    return {
        "PodRuntimePortClosed": _closed("PodRuntimePort"),
        "PodGpuUtilizationClosed": _closed("PodGpuUtilization"),
        "UtilizationClosed": _closed("Utilization"),
        "PodRuntimeClosed": _closed(
            "PodRuntime",
            ports=items("PodRuntimePortClosed"),
            gpus=items("PodGpuUtilizationClosed"),
            cpu=ref("UtilizationClosed"),
            memory=ref("UtilizationClosed"),
        ),
        "GpuConfigClosed": _closed("GpuConfig"),
        "CpuConfigClosed": _closed("CpuConfig"),
        "PodSshEndpointClosed": _closed("PodSshEndpoint"),
        "PodSshClosed": _closed(
            "PodSsh",
            proxy=nullable("PodSshEndpointClosed"),
            direct=nullable("PodSshEndpointClosed"),
        ),
        "PodGlobalNetworkingClosed": _closed("PodGlobalNetworking"),
        "PodClosed": _closed(
            "Pod",
            runtime=nullable("PodRuntimeClosed"),
            gpu=ref("GpuConfigClosed"),
            cpu=ref("CpuConfigClosed"),
            ssh=ref("PodSshClosed"),
            globalNetworking=ref("PodGlobalNetworkingClosed"),
        ),
        "NetworkVolumeClosed": _closed("NetworkVolume"),
        "QueuedPodClosed": _closed("QueuedPod"),
        "PaginationClosed": _closed("Pagination"),
        "ErrorResponseClosed": _closed("ErrorResponse"),
        "ConflictResponseClosed": _closed("ConflictResponse"),
        "ListPodsResponseClosed": _closed(
            "ListPodsResponse", pods=items("PodClosed"), pagination=pagination
        ),
        "ListNetworkVolumesResponseClosed": _closed(
            "ListNetworkVolumesResponse",
            networkVolumes=items("NetworkVolumeClosed"),
            pagination=pagination,
        ),
        "ListQueuedPodsResponseClosed": _closed(
            "ListQueuedPodsResponse", queuedPods=items("QueuedPodClosed"), pagination=pagination
        ),
    }


def vendor(raw: bytes, *, url: str = SOURCE_URL, fetched: str = FETCHED) -> dict[str, Any]:
    doc = json.loads(raw)
    schemas = doc["components"]["schemas"]
    names = closure(schemas)
    subset = {name: schemas[name] for name in names}
    extra = closed_copies()
    clash = set(extra) & set(subset)
    if clash:
        raise SystemExit(f"closed copies clash with the document: {sorted(clash)}")
    return {
        "x-loom-source": {
            "url": url,
            "title": doc.get("info", {}).get("title"),
            "version": doc.get("info", {}).get("version"),
            "openapi": doc.get("openapi"),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "fetched": fetched,
            "generator": "scripts/vendor_runpod_openapi.py",
            "roots": list(ROOTS),
            "closed": sorted(extra),
        },
        "components": {"schemas": {**subset, **extra}},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("openapi", type=Path, help="RunPod's openapi.json, as downloaded")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--url", default=SOURCE_URL)
    parser.add_argument("--fetched", default=FETCHED, help="download date, YYYY-MM-DD")
    args = parser.parse_args(argv)
    raw = args.openapi.read_bytes()
    subset = vendor(raw, url=args.url, fetched=args.fetched)
    version = subset["x-loom-source"]["version"]
    if version != EXPECTED_VERSION:
        print(f"warning: info.version is {version!r}, not {EXPECTED_VERSION!r}", file=sys.stderr)
    text = json.dumps(subset, indent=1, ensure_ascii=False) + "\n"
    args.out.write_text(text, encoding="utf-8", newline="\n")
    count = len(subset["components"]["schemas"])
    print(f"wrote {args.out} ({count} schemas, sha256 {subset['x-loom-source']['sha256']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
