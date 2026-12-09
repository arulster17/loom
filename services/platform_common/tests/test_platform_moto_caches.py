"""The moto plugin (`loom_platform.testing_moto`, issues #74 and #86).

Each run is pytest in a subprocess on a tiny test tree, in a fixed order (the tree's
own pytest.ini, no xdist, no random order), so that one test can look at what the tests
before it left in moto's two class-level caches. The same tree runs twice: with the
plugin, every test after a finished mock finds both caches empty, and a mock kept active
across tests keeps its caches; without it (the suite before the plugin), the caches
still hold the earlier tests' backends, which shows both that moto keeps them and that
this test sees it. The same runs check the plugin's base-AMI setting: with it, an EC2
region backend holds exactly moto's base AMI list; without it, the per-region lists too.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

PLUGIN = "loom_platform.testing_moto"

COMMON = '''
import boto3
from moto.core.base_backend import AccountSpecificBackend
from moto.ec2.models.subnets import Subnet


def sizes():
    """Entries in (Subnet._base_avail_ip_iterator, AccountSpecificBackend._generate_regions)."""
    return (
        Subnet._base_avail_ip_iterator.cache_info().currsize,
        AccountSpecificBackend._generate_regions.cache_info().currsize,
    )


def use_ec2(region="us-east-1"):
    # A new EC2 region backend makes its default VPC's subnets.
    assert boto3.client("ec2", region_name=region).describe_subnets()["Subnets"]
'''

# Files run in name order, tests in file order.
TREE = {
    "common_moto.py": COMMON,
    "test_1_function_mock.py": """
import pytest
from moto import mock_aws

from common_moto import sizes, use_ec2


@pytest.fixture
def aws():
    with mock_aws():
        yield


def test_uses_ec2_then_fails(aws):
    use_ec2()
    use_ec2("us-west-2")
    assert all(sizes())
    raise AssertionError("this test fails on purpose")


def test_after_a_failed_test():
    assert sizes() == (0, 0)


def test_mock_inside_the_test():
    with mock_aws():
        use_ec2()
    # The plugin runs at the teardown, not before: the caches hold the backend here.
    assert all(sizes())


def test_after_a_mock_inside_a_test():
    assert sizes() == (0, 0)
""",
    "test_2_module_setup_mock.py": """
import pytest
from moto import mock_aws

from common_moto import sizes, use_ec2


@pytest.fixture(scope="module")
def ran_in_setup():
    # The way bench's g6e and perf-track runs use moto: the whole mock in fixture setup.
    with mock_aws():
        use_ec2()
    return sizes()


def test_first(ran_in_setup):
    assert all(ran_in_setup)


def test_after_the_module_setup_mock():
    assert sizes() == (0, 0)
""",
    "test_3_module_active_mock.py": """
import pytest
from moto import mock_aws

from common_moto import sizes, use_ec2


@pytest.fixture(scope="module")
def active():
    with mock_aws():
        use_ec2()
        yield


def test_first(active):
    assert all(sizes())


def test_second_while_the_mock_is_active(active):
    # Not cleared while a mock is active: its subnets keep their IP iterators.
    assert all(sizes())
""",
    "test_4_after_module_mock.py": """
from common_moto import sizes


def test_after_the_module_mock_ended():
    assert sizes() == (0, 0)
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
    "test_1_function_mock.py::test_after_a_mock_inside_a_test",
    "test_2_module_setup_mock.py::test_after_the_module_setup_mock",
    "test_4_after_module_mock.py::test_after_the_module_mock_ended",
}
FAILS_ON_PURPOSE = "test_1_function_mock.py::test_uses_ec2_then_fails"
BASE_AMIS = "test_5_default_amis.py::test_only_the_base_ami_list_is_loaded"


def run_tree(tmp_path: Path, *plugins: str) -> dict[str, str]:
    """Outcome per test id (PASSED, FAILED or ERROR; ERROR also for a teardown error)."""
    addopts = " ".join(
        ["-p no:cacheprovider", "-p no:randomly", "-p no:xdist", *(f"-p {p}" for p in plugins)]
    )
    (tmp_path / "pytest.ini").write_text(f"[pytest]\naddopts = {addopts}\n")
    for name, text in TREE.items():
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
    assert len(outcomes) == 11, proc.stdout + proc.stderr
    return outcomes


def test_caches_are_empty_after_every_finished_mock(tmp_path: Path) -> None:
    outcomes = run_tree(tmp_path, PLUGIN)
    expected = {test: "PASSED" for test in outcomes}
    expected[FAILS_ON_PURPOSE] = "FAILED"
    assert outcomes == expected


def test_without_the_plugin_moto_keeps_the_backends(tmp_path: Path) -> None:
    # The control: the same tree as the suite ran before the plugin.
    outcomes = run_tree(tmp_path)
    failed = {test for test, outcome in outcomes.items() if outcome != "PASSED"}
    assert failed == AFTER_A_MOCK | {FAILS_ON_PURPOSE, BASE_AMIS}


def test_the_repo_loads_the_plugin_in_every_pytest_run() -> None:
    # pytest.ini's addopts reach every xdist worker too.
    ini = (Path(__file__).resolve().parents[3] / "pytest.ini").read_text()
    assert f"\n    -p {PLUGIN}\n" in ini
