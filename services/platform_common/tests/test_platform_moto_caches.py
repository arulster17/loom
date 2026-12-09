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

A third tree checks the plugin's shared botocore model data: tests each in their own
`mock_aws()` create ec2 clients. With the plugin, a later mock's client wraps the very
dict that an earlier mock's client parsed (held alive by the earlier test, so a second
parse would be another object), while each botocore session still has its own
`Loader`, and nothing that the first test configured (credentials, region, retries,
endpoint URL, event handlers on its session and client) reaches the later client; a
loader whose search paths a test changed parses its own copy, and s3's model and the
endpoint data, which botocore changes in place, stay per session. Without the plugin,
every mock parses the model again. In one process the run also shows botocore's own
loader factory put back at exit. A tree whose test changes a shared model fails the run
naming it, and a tree that never uses boto3 shows the plugin does not import botocore.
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


LOADERS = {
    "conftest.py": """
import atexit
import sys


def _report():
    session = sys.modules.get("botocore.session")
    loaders = sys.modules.get("botocore.loaders")
    restored = session is not None and session.create_loader is loaders.create_loader
    print(f"LOADER FACTORY RESTORED: {restored}")


atexit.register(_report)
""",
    "test_1_loaders.py": """
import boto3
from botocore.config import Config
from moto import mock_aws

FIRST = {}
SECOND = {}


def model_of(client):
    # The dict that the client's loader parsed from ec2's service-2.json.
    return client.meta.service_model._service_description


def loader_of(session):
    return session._session.get_component("data_loader")


def test_first_mock_configures_its_session_and_client():
    calls = FIRST["calls"] = []
    with mock_aws():
        boto3.setup_default_session(
            aws_access_key_id="AKIDFIRST",
            aws_secret_access_key="first-secret",
            region_name="eu-west-1",
        )
        session = boto3.DEFAULT_SESSION
        session.events.register("before-call.ec2", lambda **kw: calls.append("session"))
        client = boto3.client("ec2", region_name="us-east-1")
        client.meta.events.register("before-call.ec2", lambda **kw: calls.append("client"))
        client.describe_regions()
        assert sorted(calls) == ["client", "session"]
        FIRST["model"] = model_of(client)
        FIRST["loader"] = loader_of(session)
        configured = boto3.Session(
            aws_access_key_id="AKIDFIRST",
            aws_secret_access_key="first-secret",
            region_name="eu-west-1",
        ).client(
            "ec2",
            config=Config(retries={"max_attempts": 7, "mode": "standard"}),
            endpoint_url="http://first.invalid",
        )
        # What the first test configured took effect there.
        assert session.get_credentials().access_key == "AKIDFIRST"
        assert configured.meta.region_name == "eu-west-1"
        assert configured.meta.endpoint_url == "http://first.invalid"
        FIRST["retries"] = configured.meta.config.retries
        FIRST["configured model"] = model_of(configured)


def test_two_sessions_in_one_mock_share_the_model():
    assert FIRST["configured model"] is FIRST["model"]


def test_second_mock_sees_nothing_the_first_configured():
    calls = FIRST["calls"]
    before = list(calls)
    with mock_aws():
        client = boto3.client("ec2")
        client.describe_regions()
        assert calls == before  # neither handler of the first test ran
        assert client.meta.region_name == "us-east-1"
        assert client.meta.endpoint_url == "https://ec2.us-east-1.amazonaws.com"
        assert client.meta.config.retries != FIRST["retries"]
        assert boto3.DEFAULT_SESSION.get_credentials().access_key != "AKIDFIRST"
        assert boto3.DEFAULT_SESSION.region_name == "us-east-1"
        SECOND["model"] = model_of(client)
        SECOND["loader"] = loader_of(boto3.DEFAULT_SESSION)


def test_the_second_mock_reused_the_first_mocks_parsed_model():
    assert SECOND["loader"] is not FIRST["loader"]  # a Loader per session, as before
    assert SECOND["model"] is FIRST["model"]


def test_a_loader_with_another_search_path_parses_its_own(tmp_path):
    with mock_aws():
        session = boto3.Session(region_name="us-east-1")
        loader_of(session).search_paths.insert(0, str(tmp_path))
        model = model_of(session.client("ec2"))
    assert model is not FIRST["model"]
    assert model == FIRST["model"]


def test_after_it_default_sessions_still_share():
    with mock_aws():
        assert model_of(boto3.client("ec2")) is FIRST["model"]


def endpoint_data(session):
    return session._session._get_internal_component("endpoint_resolver")._endpoint_data


def test_data_botocore_changes_in_place_stays_per_session():
    # botocore rewrites s3's operations at their first call and merges defaults into the
    # endpoint entries it resolves: those must not reach another session.
    with mock_aws():
        first, second = boto3.Session(), boto3.Session()
        s3 = first.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="loom-shared-loader")
        s3.put_object(Bucket="loom-shared-loader", Key="k", Body=b"x")
        other = second.client("s3", region_name="us-east-1")
        assert model_of(other) is not model_of(s3)
        put = model_of(other)["operations"]["PutObject"]["http"]
        assert put["requestUri"] == "/{Bucket}/{Key+}" and "authPath" not in put
        assert endpoint_data(second) is not endpoint_data(first)
        ec2 = first.client("ec2", region_name="us-east-1")
        assert model_of(second.client("ec2", region_name="us-east-1")) is model_of(ec2)
""",
}

# A test that changes the shared parsed data in place.
CHANGES_DATA = {
    "test_1_changes_data.py": """
import boto3
from moto import mock_aws


def test_changes_a_parsed_model():
    with mock_aws():
        model = boto3.client("ec2").meta.service_model._service_description
        model["metadata"]["loomChanged"] = True


def test_after_it():
    pass
""",
}

# The loader tree's tests that fail without the plugin: every mock parses again.
PARSED_AGAIN = {
    "test_1_loaders.py::test_two_sessions_in_one_mock_share_the_model",
    "test_1_loaders.py::test_the_second_mock_reused_the_first_mocks_parsed_model",
    "test_1_loaders.py::test_after_it_default_sessions_still_share",
    "test_1_loaders.py::test_data_botocore_changes_in_place_stays_per_session",
}

NO_BOTO = {
    "test_1_no_boto.py": """
import sys


def test_the_plugin_did_not_import_botocore():
    assert "botocore" not in sys.modules
""",
}


@pytest.mark.parametrize("xdist", [False, True], ids=["one process", "xdist worker"])
def test_later_mocks_reuse_the_parsed_model_and_nothing_else(tmp_path: Path, xdist: bool) -> None:
    outcomes, proc = run_tree(tmp_path, LOADERS, PLUGIN, xdist=xdist)
    assert set(outcomes.values()) == {"PASSED"}, proc.stdout + proc.stderr
    assert proc.returncode == 0, proc.stdout + proc.stderr
    if not xdist:  # the controller never imports botocore; the worker's exit is not shown
        assert "LOADER FACTORY RESTORED: True" in proc.stdout, proc.stdout


def test_without_the_plugin_every_mock_parses_the_model_again(tmp_path: Path) -> None:
    # The control: the same tree as the suite ran before the plugin shared the data.
    outcomes, proc = run_tree(tmp_path, LOADERS)
    failed = {test for test, outcome in outcomes.items() if outcome != "PASSED"}
    assert failed == PARSED_AGAIN, proc.stdout
    assert "LOADER FACTORY RESTORED: True" in proc.stdout, proc.stdout


def test_shared_data_changed_in_place_fails_the_run_naming_it(tmp_path: Path) -> None:
    outcomes, proc = run_tree(tmp_path, CHANGES_DATA, PLUGIN)
    assert set(outcomes.values()) == {"PASSED"}, proc.stdout
    assert proc.returncode == 1, proc.stdout + proc.stderr
    out = " ".join(proc.stdout.split())
    assert (
        "ERROR botocore's parsed data that this plugin shares between sessions was changed"
        " in place after it was loaded (("
    ) in out, proc.stdout
    assert "('load_service_model', 'ec2', " in out, proc.stdout


def test_the_plugin_does_not_import_botocore(tmp_path: Path) -> None:
    outcomes, proc = run_tree(tmp_path, NO_BOTO, PLUGIN)
    assert set(outcomes.values()) == {"PASSED"}, proc.stdout + proc.stderr


def test_the_repo_loads_the_plugin_in_every_pytest_run() -> None:
    # pytest.ini's addopts reach every xdist worker too.
    ini = (Path(__file__).resolve().parents[3] / "pytest.ini").read_text()
    assert f"\n    -p {PLUGIN}\n" in ini
