"""The pool manager's image holds every program the manager runs on provider runpod.

The manager starts one outside program there: `ssh`, through `OpenSshExec` (bench
providers/runpod_ssh.py), to bootstrap each pod. Its own key comes from `cryptography`
(`SshIdentity.generate`, no `ssh-keygen`), bundles from `tarfile`, certificates from
`cryptography` (no `openssl`). The local backend runs the venv's Python only. A new program
on that path must be added to `IMAGE_PACKAGES` and installed in services/poolmgr/Dockerfile.

The scan covers loom_poolmgr and the loom_bench and loom_platform modules it imports by
name (not their own imports). A process start there fails it unless `KNOWN_SPAWNS` lists
its module or function.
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
# Package -> its source directory, for the modules the manager imports.
PACKAGES = {
    "loom_poolmgr": SRC,
    "loom_bench": ROOT / "bench" / "src" / "loom_bench",
    "loom_platform": ROOT / "services" / "platform_common" / "src" / "loom_platform",
}

# Program -> the Debian bookworm package the image installs it from (amd64 and arm64).
IMAGE_PACKAGES = {"ssh": "openssh-client"}

# Where the scanned modules may start processes ("module" or "module:function"), and why
# that needs nothing more in the image.
KNOWN_SPAWNS = {
    "loom_poolmgr.local": "the local backend: the venv's python (proxy, mock engine)",
    "loom_bench.providers.runpod_ssh:OpenSshExec.run": "ssh, argv from ssh_argv (checked)",
    "loom_bench.providers.runpod_ssh:generate_keypair": "ssh-keygen: the manager never calls it",
    "loom_bench.providers.runpod_api:_keychain_lookup": (
        "macOS `security`, only through load_runpod_api_key: the manager never calls it"
    ),
}
# Bench functions that start a program the image lacks: no manager module may name them.
NOT_CALLED = {"generate_keypair": "runs ssh-keygen", "load_runpod_api_key": "runs `security`"}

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


def _is_spawn(node: ast.AST) -> bool:
    """A call of `module.<spawner>` or an import of a spawner by name."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in _SPAWNERS
    ):
        return bool(_SPAWNERS[node.func.value.id].match(node.func.attr))
    return (
        isinstance(node, ast.ImportFrom)
        and node.module in _SPAWNERS
        and any(_SPAWNERS[node.module].match(a.name) for a in node.names)
    )


def spawn_calls(tree: ast.AST) -> list[tuple[str, int]]:
    """(enclosing function's qualified name, or "", line) of each process start."""
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        if _is_spawn(node):
            found.append((".".join(scope), getattr(node, "lineno", 0)))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = (*scope, node.name)
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, ())
    return found


def module_path(module: str) -> Path | None:
    top, *rest = module.split(".")
    if top not in PACKAGES:
        return None
    base = PACKAGES[top].joinpath(*rest)
    for path in (base.with_suffix(".py"), base / "__init__.py"):
        if path.is_file():
            return path
    return None


def scanned_modules() -> dict[str, Path]:
    """loom_poolmgr's modules, and each module they import from loom_bench or loom_platform
    (`from a.b import c` is `a.b.c` when that is a module, else `a.b`)."""
    modules = {f"loom_poolmgr.{p.stem}": p for p in SRC.glob("*.py")}
    for path in list(modules.values()):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [
                    f"{node.module}.{a.name}"
                    if module_path(f"{node.module}.{a.name}")
                    else node.module
                    for a in node.names
                ]
            for name in names:
                if name.split(".")[0] != "loom_poolmgr" and (found := module_path(name)):
                    modules[name] = found
    return modules


def unknown_spawns(modules: dict[str, Path]) -> dict[str, list[int]]:
    unknown: dict[str, list[int]] = {}
    for module, path in sorted(modules.items()):
        for scope, line in spawn_calls(ast.parse(path.read_text(encoding="utf-8"))):
            if module not in KNOWN_SPAWNS and f"{module}:{scope}" not in KNOWN_SPAWNS:
                unknown.setdefault(f"{module}:{scope}", []).append(line)
    return unknown


def test_the_scan_covers_the_bench_modules_on_the_runpod_path() -> None:
    modules = scanned_modules()
    for name in (
        "loom_poolmgr.local",
        "loom_bench.providers.runpod_ssh",
        "loom_bench.providers.runpod_api",
        "loom_platform.serving",
    ):
        assert name in modules, name
    assert "loom_bench.providers" not in modules, "only the module a name comes from"


def test_the_scan_finds_a_new_helper_in_a_bench_module(tmp_path: Path) -> None:
    helper = tmp_path / "runpod_ssh.py"
    helper.write_text(
        "import subprocess\n"
        "class OpenSshExec:\n"
        "    async def run(self):\n"
        "        await asyncio.create_subprocess_exec('ssh')\n"
        "def sync(src):\n"
        "    subprocess.run(['rsync', src])\n",
        encoding="utf-8",
    )
    assert unknown_spawns({"loom_bench.providers.runpod_ssh": helper}) == {
        "loom_bench.providers.runpod_ssh:sync": [6]
    }


def test_only_the_known_modules_start_processes() -> None:
    modules = scanned_modules()
    unknown = unknown_spawns(modules)
    assert not unknown, (
        f"new process starts {unknown}: add the program to IMAGE_PACKAGES and the Dockerfile,"
        " then to KNOWN_SPAWNS"
    )
    stale = {k for k in KNOWN_SPAWNS if k.split(":")[0] not in modules}
    assert not stale, f"KNOWN_SPAWNS names modules the scan no longer reaches: {stale}"
    for module, path in modules.items():
        if not module.startswith("loom_poolmgr."):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        for name, why in NOT_CALLED.items():
            assert name not in names, f"{path.name}: {name} {why}"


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
    option this OpenSSH does not know is an error. This runs the host's ssh (OpenSSH 9.6 on
    CI's ubuntu-24.04), not the image's (bookworm's 9.2), so an option added between 9.2
    and 9.6 passes here and fails in the image. The ControlMaster options (`control_dir`)
    are left out: the manager never sets it (`ssh_target` in bootstrap.py)."""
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
