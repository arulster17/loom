"""Pool manager settings: the platform's `LOOM_*` variables plus `LOOM_POOLMGR_*`
(docs/phase1-m2-spec.md §11) and `RUNPOD_API_KEY`.

- `LOOM_POOLMGR_SERVING_YAML`: the serving config (else `LOOM_SERVING_YAML`, else
  `config/serving.yaml`);
- `LOOM_POOLMGR_CA_CERT`, `LOOM_POOLMGR_CA_KEY`: the Loom pod CA, to issue pod server
  certificates;
- `LOOM_POOLMGR_CLIENT_CERT`, `LOOM_POOLMGR_CLIENT_KEY`: the manager's client
  certificate, signed by that CA;
- `LOOM_POOLMGR_CA_BUNDLE` (M4-1): the trust bundle, the CA certificates the manager
  trusts for pods and sends as each pod's `ca.crt` (the signing CA plus, during a CA
  rollover, the other one); unset: the signing CA alone;
- `LOOM_POOLMGR_SSH_KEY`: the private key serving pods authorize (`<key>.pub` next to it);
- `LOOM_POOLMGR_LEASE_BUCKET`: the S3 bucket of the lease records;
- `LOOM_POOLMGR_PROXY_BUNDLE`: the `loom-podproxy` bundle tarball (its sha256 must match
  `config/serving-artifacts.lock`);
- `LOOM_POOLMGR_METRICS_PORT`: Prometheus (9102; 0 = none);
- `LOOM_POOLMGR_LOCAL_COLD_START_S`: `provider: local`, seconds before a pod runs (20);
- `LOOM_POOLMGR_LOCAL_HOST`: `provider: local`, the host the gateway reaches the local
  pods' proxies at (127.0.0.1; any other value makes them listen on all interfaces);
- `LOOM_POOLMGR_STATE_DIR`: where the manager keeps its per-pod SSH known_hosts files
  (and, in dev, a generated SSH key and CA; with `provider: local`, the pods' directories
  in `pods/`); the pods' archived logs in `pod-logs/` (`loom_poolmgr.podlogs`); required
  outside dev
  (known_hosts must survive a restart), a temporary directory in dev when unset;
- `LOOM_POOLMGR_ALLOW_CIDRS`: dev only, `provider: local` only: comma-separated CIDRs
  added to the local pods' proxy allowlist (compose: its network's fixed subnet, so the
  gateway container reaches them while `gateway_egress_cidrs` stays empty);
- `LOOM_POOLMGR_IDLE_STOP_S`: dev only: replaces every model's `idle_stop_s` (unset: the
  serving file's; compose sets 600, so `loom-m2-acceptance` sees an idle stop in minutes
  while the M1 acceptance never sees a model go cold mid-run);
- `LOOM_POOLMGR_MOCK_BACKEND` (M3, spec §6.8): outside dev, permits `provider: local`
  and private (RFC 1918) `LOOM_POOLMGR_ALLOW_CIDRS`, and does not require the SSH key,
  lease bucket or proxy bundle; refused with `provider: runpod`;
- `LOOM_POOLMGR_GATEWAY_CERT_DIR` (M3, spec §7): where the gateway's client certificate
  is written;
- `RUNPOD_API_KEY`: the serving account's key (`provider: runpod` only).

Outside `LOOM_ENV=dev` the manager refuses to start without the CA, the client
certificate, the SSH key, the lease bucket, and (with the serving config) a non-empty
`gateway_egress_cidrs` and a provider other than `local`/`fake` (the mock backend lifts
the SSH key, lease bucket, bundle and provider rules). With `provider: runpod` the proxy
bundle and the lease bucket are required in dev too: the placeholders exist only for
`local`/`fake`.
"""

from __future__ import annotations

import ipaddress
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import SettingsConfigDict

from loom_platform.serving import LOCAL_PROVIDERS, ServingConfig
from loom_platform.settings import PlatformSettings

DEFAULT_METRICS_PORT = 9102
DEFAULT_LOCAL_COLD_START_S = 20.0


class PoolmgrSettings(PlatformSettings):
    model_config = SettingsConfigDict(
        env_prefix="LOOM_", extra="ignore", frozen=True, populate_by_name=True
    )

    poolmgr_serving_yaml: Path | None = None
    poolmgr_ca_cert: Path | None = None
    poolmgr_ca_key: Path | None = None
    poolmgr_client_cert: Path | None = None
    poolmgr_client_key: Path | None = None
    poolmgr_ca_bundle: Path | None = None
    poolmgr_ssh_key: Path | None = None
    poolmgr_lease_bucket: str | None = None
    poolmgr_proxy_bundle: Path | None = None
    poolmgr_metrics_port: Annotated[int, Field(ge=0, lt=65536)] = DEFAULT_METRICS_PORT
    poolmgr_local_cold_start_s: Annotated[float, Field(ge=0)] = DEFAULT_LOCAL_COLD_START_S
    poolmgr_local_host: str = "127.0.0.1"
    poolmgr_state_dir: Path | None = None
    poolmgr_allow_cidrs: str = ""
    poolmgr_idle_stop_s: Annotated[int, Field(ge=0)] | None = None
    poolmgr_mock_backend: bool = False
    poolmgr_gateway_cert_dir: Path | None = None
    runpod_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("RUNPOD_API_KEY", "runpod_api_key")
    )

    @field_validator(
        "poolmgr_lease_bucket",
        "runpod_api_key",
        "poolmgr_idle_stop_s",
        "poolmgr_gateway_cert_dir",
        "poolmgr_ca_bundle",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, v: object) -> object:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("poolmgr_allow_cidrs")
    @classmethod
    def _cidrs(cls, v: str) -> str:
        for part in _split(v):
            try:
                ipaddress.ip_network(part, strict=False)
            except ValueError:
                raise ValueError(f"LOOM_POOLMGR_ALLOW_CIDRS: {part!r} is not a CIDR") from None
        return v

    @property
    def allow_cidrs(self) -> tuple[str, ...]:
        """`LOOM_POOLMGR_ALLOW_CIDRS` as a list (normalised, e.g. `10.0.0.0/24`)."""
        return tuple(
            str(ipaddress.ip_network(p, strict=False)) for p in _split(self.poolmgr_allow_cidrs)
        )

    def production_problems(self, config: ServingConfig | None = None) -> list[str]:
        """The platform's checks plus the manager's own (see the module docstring)."""
        problems = super().production_problems()
        if config is not None and config.provider == "runpod":
            # Whatever LOOM_ENV is: no paid pod is ever bootstrapped with the dev
            # placeholder bundle or without lease records (spec §11).
            if not self.poolmgr_proxy_bundle:
                problems.append("LOOM_POOLMGR_PROXY_BUNDLE is not set (provider runpod)")
            if not self.poolmgr_lease_bucket:
                problems.append("LOOM_POOLMGR_LEASE_BUCKET is not set (provider runpod)")
        if config is not None and config.provider == "runpod" and self.poolmgr_mock_backend:
            # Whatever LOOM_ENV is (M4 removes the flag).
            problems.append(
                "LOOM_POOLMGR_MOCK_BACKEND is not allowed with provider runpod "
                "(the mock backend is for provider local)"
            )
        if self.env == "dev":
            return problems
        mock = self.poolmgr_mock_backend
        # Dev-only knobs (compose and the acceptance); the mock backend permits private
        # networks in ALLOW_CIDRS.
        if self.allow_cidrs and not mock:
            problems.append("LOOM_POOLMGR_ALLOW_CIDRS is dev only")
        elif mock:
            public = [c for c in self.allow_cidrs if not _is_rfc1918(c)]
            if public:
                problems.append(
                    "LOOM_POOLMGR_ALLOW_CIDRS with LOOM_POOLMGR_MOCK_BACKEND takes only private "
                    f"(RFC 1918) networks, not {', '.join(public)}"
                )
        if self.poolmgr_idle_stop_s is not None:
            problems.append("LOOM_POOLMGR_IDLE_STOP_S is dev only")
        required: dict[str, Path | str | None] = {
            "LOOM_POOLMGR_CA_CERT": self.poolmgr_ca_cert,
            "LOOM_POOLMGR_CA_KEY": self.poolmgr_ca_key,
            "LOOM_POOLMGR_CLIENT_CERT": self.poolmgr_client_cert,
            "LOOM_POOLMGR_CLIENT_KEY": self.poolmgr_client_key,
            # The pods' known_hosts files must survive a restart (spec §11).
            "LOOM_POOLMGR_STATE_DIR": self.poolmgr_state_dir,
        }
        if not mock:  # the local backend uses neither SSH, leases nor the bundle
            required |= {
                "LOOM_POOLMGR_SSH_KEY": self.poolmgr_ssh_key,
                "LOOM_POOLMGR_LEASE_BUCKET": self.poolmgr_lease_bucket,
                "LOOM_POOLMGR_PROXY_BUNDLE": self.poolmgr_proxy_bundle,
            }
        problems += [f"{name} is not set" for name, value in required.items() if not value]
        if config is not None:
            if config.provider in LOCAL_PROVIDERS and not mock:
                problems.append(f"provider {config.provider} is dev only")
            if not config.network.gateway_egress_cidrs:
                problems.append("network.gateway_egress_cidrs is empty")
            if config.provider == "runpod" and self.runpod_api_key is None:
                problems.append("RUNPOD_API_KEY is not set")
        return problems


_RFC1918 = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def _is_rfc1918(cidr: str) -> bool:
    net = ipaddress.ip_network(cidr, strict=False)
    return any(net.version == 4 and net.subnet_of(p) for p in _RFC1918)  # type: ignore[arg-type]


def _split(value: str) -> list[str]:
    return [p.strip() for p in value.split(",") if p.strip()]


@lru_cache(maxsize=1)
def get_poolmgr_settings() -> PoolmgrSettings:
    return PoolmgrSettings()
