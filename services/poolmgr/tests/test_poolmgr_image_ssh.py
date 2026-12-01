"""The pool manager's image holds every program the manager runs on provider runpod.

The manager starts one outside program there: `ssh`, through `OpenSshExec` (bench
providers/runpod_ssh.py), to bootstrap each pod. Its own key comes from `cryptography`
(`SshIdentity.generate`, no `ssh-keygen`), bundles from `tarfile`, certificates from
`cryptography` (no `openssl`). The local backend runs the venv's Python only. A new program
on that path must be added to `IMAGE_PACKAGES` and installed in services/poolmgr/Dockerfile.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from loom_bench.providers.runpod_ssh import SshTarget, ssh_argv
from loom_poolmgr.manager import SshIdentity

ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = ROOT / "services" / "poolmgr" / "Dockerfile"
SRC = ROOT / "services" / "poolmgr" / "src" / "loom_poolmgr"

# Program -> the Debian bookworm package the image installs it from (amd64 and arm64).
IMAGE_PACKAGES = {"ssh": "openssh-client"}

# Modules of loom_poolmgr that may start processes, and why that needs nothing installed.
SPAWNING_MODULES = {"local.py": "the local backend: the venv's python (proxy, mock engine)"}

# The calls that start a process, by module.
_SPAWNERS = {
    "subprocess": re.compile(
        r"^(run|Popen|call|check_call|check_output|getoutput|getstatusoutput)$"
    ),
    "asyncio": re.compile(r"^create_subprocess_(exec|shell)$"),
    "os": re.compile(r"^(system|popen|exec[lv]p?e?|spawn[lv]p?e?|posix_spawnp?|fork.*)$"),
    "shutil": re.compile(r"^which$"),
    "pty": re.compile(r"^(spawn|fork)$"),
}


def final_stage() -> str:
    text = DOCKERFILE.read_text(encoding="utf-8")
    return re.split(r"^\s*FROM\s", text, flags=re.M | re.I)[-1]


def run_instructions() -> list[str]:
    """The final stage's RUN instructions, continuation lines joined."""
    joined = re.sub(r"\\\n", " ", final_stage())
    return [m.group(1) for m in re.finditer(r"^\s*RUN\s+(.*)$", joined, re.M | re.I)]


def apt_install() -> str:
    runs = [r for r in run_instructions() if "apt-get install" in r]
    assert len(runs) == 1, f"one apt-get install in the final stage, found {len(runs)}"
    return runs[0]


def test_ssh_argv_runs_a_program_the_image_installs(tmp_path: Path) -> None:
    target = SshTarget("203.0.113.7", 22022, tmp_path / "id_ed25519", tmp_path / "kh")
    assert ssh_argv(target)[0] in IMAGE_PACKAGES


def test_the_image_installs_each_package_lean_and_early() -> None:
    run = apt_install()
    words = run.split()
    for program, package in IMAGE_PACKAGES.items():
        assert package in words, f"{program}: {package} is not installed"
    assert "--no-install-recommends" in words
    assert "apt-get update" in run, "update in the same RUN, or a stale list layer is reused"
    assert "rm -rf /var/lib/apt/lists/*" in run, "the apt lists stay in the image"
    assert "openssh-server" not in DOCKERFILE.read_text(encoding="utf-8")
    runs = run_instructions()
    first_sync = next(i for i, r in enumerate(runs) if "uv sync" in r)
    assert runs.index(run) < first_sync, "install before the uv layers so they never rebuild it"


def test_the_image_runs_as_a_user_ssh_can_look_up() -> None:
    """ssh exits 255 for a uid with no passwd entry; the manager runs as root (uid 0 in
    loom-deploy's table) and no compose file overrides `user`."""
    assert not re.search(r"^\s*USER\s", final_stage(), re.M | re.I)
    for compose in (ROOT / "docker-compose.yml", ROOT / "deploy" / "compose.prod.yml"):
        svc = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]["poolmgr"]
        assert str(svc.get("user", "0")).split(":")[0] in ("0", "root"), compose.name


def spawn_calls(tree: ast.AST) -> list[int]:
    """Lines calling `module.<spawner>` or importing a spawner by name."""
    lines = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in _SPAWNERS
            and _SPAWNERS[node.func.value.id].match(node.func.attr)
        ):
            lines.append(node.lineno)
        if (
            isinstance(node, ast.ImportFrom)
            and node.module in _SPAWNERS
            and any(_SPAWNERS[node.module].match(a.name) for a in node.names)
        ):
            lines.append(node.lineno)
    return lines


def test_only_the_known_modules_start_processes() -> None:
    found = {}
    for path in sorted(SRC.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if lines := spawn_calls(tree):
            found[path.name] = lines
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        assert "generate_keypair" not in names, f"{path.name}: generate_keypair runs ssh-keygen"
    unknown = {m: lines for m, lines in found.items() if m not in SPAWNING_MODULES}
    assert not unknown, (
        f"new process starts {unknown}: add the program to IMAGE_PACKAGES and the Dockerfile"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_the_generated_key_is_private_and_openssh_reads_it(tmp_path: Path) -> None:
    """The dev key `SshIdentity.generate` writes is 0600 (ssh refuses a key others can
    read) and in a format OpenSSH loads (checked when ssh-keygen is installed)."""
    ident = SshIdentity.generate(tmp_path / "ssh")
    assert stat.S_IMODE(os.stat(ident.key_path).st_mode) == 0o600
    assert ident.known_hosts_dir.is_dir()
    keygen = shutil.which("ssh-keygen")
    if keygen is None:
        return
    out = subprocess.run(
        [keygen, "-y", "-f", str(ident.key_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    ).stdout.split()
    assert out[:2] == ident.public_key.split()[:2]


@pytest.mark.skipif(shutil.which("ssh") is None or sys.platform == "win32", reason="no ssh")
def test_the_installed_ssh_accepts_every_option(tmp_path: Path) -> None:
    """`ssh -G` parses the options and prints the configuration without connecting: an
    option this OpenSSH does not know is an error (bookworm ships 9.2)."""
    target = SshTarget("203.0.113.7", 22022, tmp_path / "id_ed25519", tmp_path / "kh")
    argv = ssh_argv(target)
    done = subprocess.run(
        [shutil.which("ssh") or "ssh", "-G", *argv[1:]],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert done.returncode == 0, done.stderr
    config = done.stdout.lower()
    assert "stricthostkeychecking accept-new" in config
    assert f"userknownhostsfile {target.known_hosts}".lower() in config
