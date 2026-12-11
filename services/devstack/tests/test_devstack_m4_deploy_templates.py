"""M4's serving files and the compose side of the serving modes (docs/phase1-m4-spec.md
§2 P10, §3; the M4 guard $29.50, the user's answer of 2026-12-11, §6, §9 Q24).

- `deploy/serving.m4-8b.yaml` and `deploy/serving.m4-70b.yaml` list one model each and are
  exactly §3: provider runpod, `gateway_egress_cidrs` the Elastic IP's slot (one, filled
  by loom-deploy), `monthly_cap_usd` 29.5 (`m4_session.SERVING_GUARD_USD`, which C0 and
  the probe check the file against), `max_price_ratio` 1.05,
  `max_replacements_per_hour` 1, `lease_ttl_s` 1200, `bootstrap_timeout_s` 1200,
  `idle_stop_s` 600, `max_replicas` 1; every other value is config/serving.yaml's. Filled,
  each loads with the model registry check, as the manager loads it.
- `deploy/compose.prod.yml` takes the serving variables from compose.env by name (no value
  in the file): `LOOM_CLOUD` on the gateway, the rest on the poolmgr, exactly loom-deploy's
  `SERVING_ENV`; the mock backend's subnet is the compose network's; gateway and poolmgr
  read the serving file from the serving directory, read-only.
- With docker compose on PATH, `docker compose config` on compose.env files as loom-deploy
  renders them shows each mode's set in the containers and none of the other's.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from devstack_m4_kit import ELASTIC_IP, LEASE_BUCKET, M4_MODES, MOCK

from loom_bench.registry import load_registry
from loom_devstack import deploy
from loom_devstack.m4_session import SERVING_GUARD_USD
from loom_platform.serving import load_serving

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"
PROD = DEPLOY / "compose.prod.yml"
SLOT = "__LOOM_ELASTIC_IP__"
MODELS = {"m4-8b": "qwen3-8b", "m4-70b": "llama-3.3-70b-instruct-fp8"}
SERVING_MOUNT = "${LOOM_DEPLOY_ROOT:-}/run/loom/serving:/etc/loom/serving:ro"


def template(mode: str) -> str:
    return (DEPLOY / f"serving.{mode}.yaml").read_text(encoding="utf-8")


def filled(mode: str) -> dict[str, Any]:
    doc = yaml.safe_load(template(mode).replace(SLOT, ELASTIC_IP))
    assert isinstance(doc, dict)
    return doc


def committed() -> dict[str, Any]:
    doc = yaml.safe_load((ROOT / "config" / "serving.yaml").read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


@pytest.mark.parametrize("mode", M4_MODES)
def test_the_template_has_one_slot_in_the_egress_list(mode: str) -> None:
    text = template(mode)
    assert text.count(SLOT) == 1, f"{mode}: {text.count(SLOT)} slots"
    line = next(ln for ln in text.splitlines() if SLOT in ln)
    assert line.strip().startswith(f'gateway_egress_cidrs: ["{SLOT}/32"]'), line


@pytest.mark.parametrize("mode", M4_MODES)
def test_the_template_is_section_3(mode: str) -> None:
    doc = filled(mode)
    model = MODELS[mode]
    assert doc["provider"] == "runpod"
    assert list(doc["models"]) == [model], doc["models"]
    assert doc["network"]["gateway_egress_cidrs"] == [f"{ELASTIC_IP}/32"]
    assert doc["spend"]["monthly_cap_usd"] == 29.5 == float(SERVING_GUARD_USD)
    assert doc["spend"]["max_price_ratio"] == 1.05
    assert doc["lifecycle"]["max_replacements_per_hour"] == 1
    assert doc["lifecycle"]["lease_ttl_s"] == 1200
    assert doc["health"]["bootstrap_timeout_s"] == 1200
    assert doc["models"][model]["idle_stop_s"] == 600
    assert doc["models"][model]["max_replicas"] == 1
    assert doc["models"][model]["min_replicas"] == 0


@pytest.mark.parametrize("mode", M4_MODES)
def test_everything_else_is_config_serving_yaml(mode: str) -> None:
    """The values §3 does not name are the committed defaults (pinned engine envs, cold
    start estimates, timings), so M4 measures what M5 will run."""
    model = MODELS[mode]
    want = copy.deepcopy(committed())
    want["provider"] = "runpod"
    want["spend"].update(monthly_cap_usd=29.5, max_price_ratio=1.05)
    want["placement"]["container_disk_gb"] = {model: want["placement"]["container_disk_gb"][model]}
    want["network"]["gateway_egress_cidrs"] = [f"{ELASTIC_IP}/32"]
    want["lifecycle"].update(lease_ttl_s=1200, max_replacements_per_hour=1)
    want["health"]["bootstrap_timeout_s"] = 1200
    want["models"] = {model: {**want["models"][model], "idle_stop_s": 600, "max_replicas": 1}}
    assert filled(mode) == want


@pytest.mark.parametrize("mode", M4_MODES)
def test_the_filled_template_loads_as_the_manager_loads_it(mode: str, tmp_path: Path) -> None:
    path = tmp_path / "serving.yaml"
    path.write_text(template(mode).replace(SLOT, ELASTIC_IP), encoding="utf-8")
    config = load_serving(path, registry=load_registry())
    assert config.provider == "runpod"
    assert list(config.models) == [MODELS[mode]]
    # A lost manager costs one lease, and the manager's deadline comes first (spec §3).
    assert config.health.bootstrap_timeout_s <= config.lifecycle.lease_ttl_s


def test_the_m3_file_is_still_the_mock_backend() -> None:
    doc = yaml.safe_load((DEPLOY / "serving.m3.yaml").read_text(encoding="utf-8"))
    assert doc["provider"] == "local"
    assert doc["network"]["gateway_egress_cidrs"] == [MOCK["LOOM_POOLMGR_ALLOW_CIDRS"]]
    assert SLOT not in (DEPLOY / "serving.m3.yaml").read_text(encoding="utf-8")


# ---------------------------------------------------------------- compose.prod.yml


def services() -> dict[str, Any]:
    doc = yaml.safe_load(PROD.read_text(encoding="utf-8"))
    return doc["services"]  # type: ignore[no-any-return]


def passed_through(svc: dict[str, Any]) -> set[str]:
    """The environment names a service takes from compose.env by name (no value)."""
    env = svc.get("environment") or {}
    if isinstance(env, dict):
        return {k for k, v in env.items() if v is None}
    return {str(e) for e in env if "=" not in str(e)}


def test_compose_takes_exactly_the_serving_variables_by_name() -> None:
    svcs = services()
    assert passed_through(svcs["gateway"]) == {"LOOM_CLOUD"}
    assert passed_through(svcs["poolmgr"]) == set(deploy.SERVING_ENV) - {"LOOM_CLOUD"}
    for name, svc in svcs.items():
        if name not in ("gateway", "poolmgr"):
            assert not passed_through(svc), f"{name} takes {passed_through(svc)} from compose.env"
    # No mode's value is written into the file any more.
    for name in ("gateway", "poolmgr"):
        env = svcs[name].get("environment") or {}
        for key in deploy.SERVING_ENV:
            assert env.get(key) is None, f"{name} sets {key}={env.get(key)!r} in the file"


def test_the_mock_subnet_is_the_compose_networks() -> None:
    doc = yaml.safe_load(PROD.read_text(encoding="utf-8"))
    subnets = [c["subnet"] for c in doc["networks"]["default"]["ipam"]["config"]]
    assert subnets == [deploy.MOCK_ENV["LOOM_POOLMGR_ALLOW_CIDRS"]]
    assert deploy.MOCK_ENV == MOCK


def test_gateway_and_poolmgr_read_the_serving_directory() -> None:
    svcs = services()
    for name, var in (("gateway", "LOOM_SERVING_YAML"), ("poolmgr", "LOOM_POOLMGR_SERVING_YAML")):
        svc = svcs[name]
        assert SERVING_MOUNT in svc["volumes"], svc["volumes"]
        assert svc["environment"][var] == f"{deploy.SERVING_DIR_IN_CONTAINER}/serving.yaml"
        assert not [v for v in svc["volumes"] if "serving.m3.yaml" in str(v)]
    m4 = deploy.serving_env("m4-8b", {"elastic_ip": ELASTIC_IP, "lease_bucket": LEASE_BUCKET})
    assert m4["LOOM_POOLMGR_PROXY_BUNDLE"].startswith(deploy.SERVING_DIR_IN_CONTAINER + "/")
    poolmgr_secrets = "${LOOM_DEPLOY_ROOT:-}/run/loom/secrets/poolmgr:/run/loom/secrets/poolmgr:ro"
    assert poolmgr_secrets in svcs["poolmgr"]["volumes"]
    for var in ("LOOM_POOLMGR_SSH_KEY", "AWS_SHARED_CREDENTIALS_FILE"):
        assert m4[var].startswith("/run/loom/secrets/poolmgr/"), m4[var]


# ---------------------------------------------------------------- docker compose config


def compose_available() -> bool:
    docker = shutil.which("docker")
    if not docker:
        return False
    r = subprocess.run([docker, "compose", "version"], capture_output=True, text=True)
    return r.returncode == 0


def configured(tmp_path: Path, mode: str) -> dict[str, Any]:
    """`docker compose config` of compose.prod.yml with a compose.env as loom-deploy
    renders it for `mode` (stand-in images; empty env files under a scratch root)."""
    root = tmp_path / mode
    for svc in deploy.ENV_SERVICES:
        p = root / "run" / "loom" / "env" / f"{svc}.env"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
    values = {"LOOM_DEPLOY_ROOT": str(root).replace("\\", "/")}
    for var in deploy.IMAGE_VARS:
        values[var] = "example.test/loom/x@sha256:" + "0" * 64
    keys = {"elastic_ip": ELASTIC_IP, "lease_bucket": LEASE_BUCKET}
    values.update(deploy.serving_env(mode, keys))
    env_file = root / "compose.env"
    env_file.write_text(deploy.env_text(values))
    env = {k: v for k, v in os.environ.items() if k not in deploy.SERVING_ENV}
    r = subprocess.run(
        ["docker", "compose", "-p", "loom-m4cfg", "-f", str(PROD), "--env-file", str(env_file),
         "config", "--format", "json"],
        capture_output=True, text=True, env=env, timeout=60,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    doc: dict[str, Any] = json.loads(r.stdout)
    return doc


@pytest.mark.skipif(not compose_available(), reason="no docker compose on PATH")
@pytest.mark.parametrize("mode", ["m3", *M4_MODES])
def test_compose_passes_the_modes_set_and_nothing_else(tmp_path: Path, mode: str) -> None:
    doc = configured(tmp_path, mode)
    want = deploy.serving_env(mode, {"elastic_ip": ELASTIC_IP, "lease_bucket": LEASE_BUCKET})
    for svc in ("gateway", "poolmgr"):
        env = doc["services"][svc].get("environment") or {}
        got = {k: v for k, v in env.items() if k in deploy.SERVING_ENV and v is not None}
        expect = {k: v for k, v in want.items() if (k == "LOOM_CLOUD") == (svc == "gateway")}
        assert got == expect, f"{mode} {svc}: {got}"
