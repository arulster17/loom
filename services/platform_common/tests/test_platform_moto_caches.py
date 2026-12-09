"""The moto plugin (`loom_platform.testing_moto`, issues #74 and #86).

Each run is pytest in a subprocess on a tiny test tree, in a fixed order (the tree's
own pytest.ini, no xdist unless asked, no random order), so that one test can look at
what the tests before it left in moto's two class-level caches. The same tree runs
twice: with the plugin, every test after a finished mock finds both caches empty and
the EC2 backend that mock used unreachable (a weak reference, dead after one collection
in that nested run), and a mock kept active across tests keeps its caches; without it
(the suite before the plugin), the caches still hold the earlier tests' backends, which
shows both that moto keeps them and that this test sees it. The same runs check the
plugin's base-AMI setting: with it, an EC2 region backend holds exactly moto's base AMI
list; without it, the per-region lists too. A second tree misuses moto (a mock stopped
with `remove_data=False`, a mock never stopped): with the plugin the run fails and names
both tests, in one process and through an xdist worker; without it the run passes.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = "loom_platform.testing_moto"

COMMON = '''
import gc
import weakref

import boto3
from moto.core import DEFAULT_ACCOUNT_ID
from moto.core.base_backend import AccountSpecificBackend
from moto.ec2.models import ec2_backends
from moto.ec2.models.subnets import Subnet

REFS = {}


def sizes():
    """Entries in (Subnet._base_avail_ip_iterator, AccountSpecificBackend._generate_regions)."""
    return (
        Subnet._base_avail_ip_iterator.cache_info().currsize,
        AccountSpecificBackend._generate_regions.cache_info().currsize,
    )


def use_ec2(region="us-east-1"):
    # A new EC2 region backend makes its default VPC's subnets.
    assert boto3.client("ec2", region_name=region).describe_subnets()["Subnets"]


def keep_ref(name, region="us-east-1"):
    """A weak reference to the EC2 region backend in use (call inside the mock)."""
    REFS[name] = weakref.ref(ec2_backends[DEFAULT_ACCOUNT_ID][region])


def freed(name):
    """Whether that backend is gone: one collection here, in this nested test run only,
    to see whether anything still reaches it (it is a reference cycle)."""
    gc.collect()
    return REFS[name]() is None
'''

# Files run in name order, tests in file order.
TREE = {
    "common_moto.py": COMMON,
    "test_1_function_mock.py": """
import pytest
from moto import mock_aws

from common_moto import freed, keep_ref, sizes, use_ec2


@pytest.fixture
def aws():
    with mock_aws():
        yield


def test_uses_ec2_then_fails(aws):
    use_ec2()
    use_ec2("us-west-2")
    keep_ref("failed test")
    assert all(sizes())
    raise AssertionError("this test fails on purpose")


def test_after_a_failed_test():
    assert sizes() == (0, 0)


def test_the_failed_tests_backend_is_freed():
    assert freed("failed test")


def test_mock_inside_the_test():
    with mock_aws():
        use_ec2()
        keep_ref("mock inside a test")
    # The plugin runs at the teardown, not before: the caches hold the backend here.
    assert all(sizes())


def test_after_a_mock_inside_a_test():
    assert sizes() == (0, 0)


def test_the_backend_of_the_mock_inside_a_test_is_freed():
    assert freed("mock inside a test")
""",
    "test_2_module_setup_mock.py": """
import pytest
from moto import mock_aws

from common_moto import freed, keep_ref, sizes, use_ec2


@pytest.fixture(scope="module")
def ran_in_setup():
    # The way bench's g6e and perf-track runs use moto: the whole mock in fixture setup.
    with mock_aws():
        use_ec2()
        keep_ref("module setup")
    return sizes()


def test_first(ran_in_setup):
    assert all(ran_in_setup)


def test_after_the_module_setup_mock():
    assert sizes() == (0, 0)


def test_the_module_setup_backend_is_freed():
    assert freed("module setup")
""",
    "test_3_module_active_mock.py": """
import pytest
from moto import mock_aws

from common_moto import keep_ref, sizes, use_ec2


@pytest.fixture(scope="module")
def active():
    with mock_aws():
        use_ec2()
        keep_ref("module mock")
        yield


def test_first(active):
    assert all(sizes())


def test_second_while_the_mock_is_active(active):
    # Not cleared while a mock is active: its subnets keep their IP iterators.
    assert all(sizes())
""",
    "test_4_after_module_mock.py": """
from common_moto import freed, sizes


def test_after_the_module_mock_ended():
    assert sizes() == (0, 0)


def test_the_module_mocks_backend_is_freed():
    assert freed("module mock")
""",
    "test_5_default_amis.py": """
import boto3
from moto import mock_aws
from moto.core import DEFAULT_ACCOUNT_ID
from moto.ec2.models import ec2_backends
from moto.utilities.utils import load_resource

# The regions the bench AWS tests use.
REGIONS = ("us-east-1", "us-east-2", "us-west-2")


def test_only_the_base_ami_list_is_loaded():
    base = {ami["ami_id"] for ami in load_resource("ec2/resources/amis.json")}
    with mock_aws():
        for region in REGIONS:
            boto3.client("ec2", region_name=region).describe_regions()
            assert set(ec2_backends[DEFAULT_ACCOUNT_ID][region].amis) == base, region


def test_the_amzn2_image_the_aws_tests_use_is_there():
    # bench/tests/aws/conftest.amazon_ami() takes the first of these in every region.
    with mock_aws():
        for region in REGIONS:
            images = boto3.client("ec2", region_name=region).describe_images(
                Owners=["amazon"], Filters=[{"Name": "name", "Values": ["amzn2-ami-hvm-*"]}]
            )["Images"]
            assert images, (
                f"moto has no amazon-owned amzn2-ami-hvm-* image in {region}: "
                "bench/tests/aws/conftest.amazon_ami() needs one"
            )
""",
}

# Tests whose outcome the plugin decides; every other test passes with or without it.
AFTER_A_MOCK = {
    "test_1_function_mock.py::test_after_a_failed_test",
    "test_1_function_mock.py::test_the_failed_tests_backend_is_freed",
    "test_1_function_mock.py::test_after_a_mock_inside_a_test",
    "test_1_function_mock.py::test_the_backend_of_the_mock_inside_a_test_is_freed",
    "test_2_module_setup_mock.py::test_after_the_module_setup_mock",
    "test_2_module_setup_mock.py::test_the_module_setup_backend_is_freed",
    "test_4_after_module_mock.py::test_after_the_module_mock_ended",
    "test_4_after_module_mock.py::test_the_module_mocks_backend_is_freed",
}
FAILS_ON_PURPOSE = "test_1_function_mock.py::test_uses_ec2_then_fails"
BASE_AMIS = "test_5_default_amis.py::test_only_the_base_ami_list_is_loaded"

# Moto used in the two ways that stop the plugin's clearing; every test passes.
MISUSE = {
    "common_moto.py": COMMON,
    "test_1_keeps_data.py": """
from moto import mock_aws

from common_moto import sizes, use_ec2


def test_stops_its_mock_keeping_the_data():
    mock = mock_aws()
    mock.start()
    use_ec2()
    mock.stop(remove_data=False)


def test_after_it_the_caches_are_not_cleared():
    # Its subnets are still registered: their IP iterators must stay.
    assert all(sizes())
""",
    "test_2_never_stops.py": """
from moto import mock_aws

from common_moto import use_ec2


def test_starts_a_mock_and_never_stops_it():
    mock_aws().start()
    use_ec2()


def test_after_it():
    pass
""",
}


def run_tree(
    tmp_path: Path, tree: dict[str, str], *plugins: str, xdist: bool = False
) -> tuple[dict[str, str], subprocess.CompletedProcess[str]]:
    """Outcome per test id (PASSED, FAILED or ERROR; ERROR also for a teardown error),
    and the finished run."""
    addopts = " ".join(
        [
            "-p no:cacheprovider",
            "-p no:randomly",
            "-n 1" if xdist else "-p no:xdist",
            *(f"-p {p}" for p in plugins),
        ]
    )
    (tmp_path / "pytest.ini").write_text(f"[pytest]\naddopts = {addopts}\n")
    for name, text in tree.items():
        (tmp_path / name).write_text(text)
    # Nothing from this run's own environment: xdist names its worker there, a real AWS
    # profile must never be used, and this run's plugin set MOTO_AMIS_PATH.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTEST_", "AWS_", "LOOM_TEST_", "MOTO_"))
    }
    env.update(
        AWS_ACCESS_KEY_ID="testing",
        AWS_SECRET_ACCESS_KEY="testing",
        AWS_DEFAULT_REGION="us-east-1",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-rA", "-q"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=100,
    )
    outcomes: dict[str, str] = {}
    for m in re.finditer(r"^(PASSED|FAILED|ERROR) (\S+?\.py::\w+)", proc.stdout, re.M):
        # A test with a teardown error has both PASSED and ERROR lines: ERROR wins.
        if outcomes.get(m[2]) != "ERROR":
            outcomes[m[2]] = m[1]
    expected = sum(text.count("\ndef test_") for text in tree.values())
    assert len(outcomes) == expected, proc.stdout + proc.stderr
    return outcomes, proc


def test_caches_are_empty_after_every_finished_mock(tmp_path: Path) -> None:
    outcomes, proc = run_tree(tmp_path, TREE, PLUGIN)
    expected = {test: "PASSED" for test in outcomes}
    expected[FAILS_ON_PURPOSE] = "FAILED"
    assert outcomes == expected
    assert proc.returncode == 1  # the test that fails on purpose, nothing else
    assert "moto's caches not cleared" not in proc.stdout


def test_without_the_plugin_moto_keeps_the_backends(tmp_path: Path) -> None:
    # The control: the same tree as the suite ran before the plugin.
    outcomes, _ = run_tree(tmp_path, TREE)
    failed = {test for test, outcome in outcomes.items() if outcome != "PASSED"}
    assert failed == AFTER_A_MOCK | {FAILS_ON_PURPOSE, BASE_AMIS}


@pytest.mark.parametrize("xdist", [False, True], ids=["one process", "xdist worker"])
def test_a_kept_or_never_stopped_mock_fails_the_run_naming_the_test(
    tmp_path: Path, xdist: bool
) -> None:
    outcomes, proc = run_tree(tmp_path, MISUSE, PLUGIN, xdist=xdist)
    assert set(outcomes.values()) == {"PASSED"}, proc.stdout
    assert proc.returncode == 1, proc.stdout + proc.stderr
    worker = "gw0: " if xdist else ""
    out = " ".join(proc.stdout.split())  # the terminal wraps long lines
    assert (
        f"ERROR {worker}after test_1_keeps_data.py::test_stops_its_mock_keeping_the_data"
        " and after 1 later tests, no mock_aws() was started but moto still held its"
    ) in out, proc.stdout
    assert (
        f"ERROR {worker}a mock_aws() was still started at the end of the session (1 started,"
        " since the teardown of test_2_never_stops.py::test_starts_a_mock_and_never_stops_it)"
    ) in out, proc.stdout


def test_without_the_plugin_the_misuse_goes_unseen(tmp_path: Path) -> None:
    # The control: before the plugin, the same tree passed.
    outcomes, proc = run_tree(tmp_path, MISUSE)
    assert set(outcomes.values()) == {"PASSED"}, proc.stdout
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_the_repo_loads_the_plugin_in_every_pytest_run() -> None:
    # pytest.ini's addopts reach every xdist worker too.
    ini = (Path(__file__).resolve().parents[3] / "pytest.ini").read_text()
    assert f"\n    -p {PLUGIN}\n" in ini
