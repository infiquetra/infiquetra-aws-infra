"""Local target checks of the nonprod deploy lease.

Which stack names the tool accepts, which it refuses before it reaches AWS, and
that its lists cannot drift from the IAM targets of the workstation stack.

The protected lists are read inside the tests, so a tool that lacks them fails
those tests instead of failing collection.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

import boto3
import pytest

from infiquetra_aws_infra.workstation_nonprod_rolesanywhere_stack import (
    CALIBER_NONPROD,
    CAMPPS_NONPROD,
    NonprodTarget,
)
from tools import nonprod_deploy_lease as lease_tool

REGION = "us-east-1"
CAMPPS = "477152411873"
CALIBER = "111122223333"
CAMPPS_STACK = "CamppsNonprodWorkstationRolesAnywhereStack"
CALIBER_STACK = "CaliberNonprodWorkstationRolesAnywhereStack"
CAMPPS_PROTECTED = (
    CAMPPS_STACK,
    "CamppsNonProdDeployRolesStack",
    "CamppsQaMailStack",
    "campps-platform-nonprod-iam-baseline",
    "campps-platform-nonprod-codeartifact",
    "campps-platform-nonprod-observability",
    "campps-platform-nonprod-api-gateway-account",
)
ACCEPTED = [
    (CAMPPS, "campps-registration-nonprod"),
    (CAMPPS, "campps-platform-nonprod-api"),
    (CAMPPS, "campps-platform-nonprod-event-bus"),
    (CALIBER, "caliber-nonprod-us-east-1"),
    # A region inside a stack name does not change where the stack lives.
    (CALIBER, "caliber-nonprod-us-west-2"),
]
# Account, a stack that may be leased, and a protected stack of that account.
PROTECTED = [
    *((CAMPPS, "campps-platform-nonprod-api", name) for name in CAMPPS_PROTECTED),
    (CALIBER, "caliber-nonprod-us-east-1", CALIBER_STACK),
]


@pytest.fixture(autouse=True)
def no_real_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        monkeypatch.setenv(name, os.devnull)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def resolve(
    account: str, *stacks: str, region: str = REGION
) -> list[lease_tool.StackTarget]:
    return lease_tool.resolve_targets(account, region, stacks, CALIBER)


def deploy_command(*stacks: str, options: Sequence[str] = ()) -> list[str]:
    cdk = ["npx", "cdk", "deploy", "--method=direct", "--exclusively"]
    return [*cdk, *stacks, *options]


@pytest.mark.parametrize(("account", "stack"), ACCEPTED)
def test_lowercase_stack_is_accepted_in_us_east_1(account: str, stack: str) -> None:
    targets = resolve(account, stack)
    assert [target.key for target in targets] == [f"{account}:{REGION}:{stack}"]
    for options in ((), ("--region", REGION), (f"--region={REGION}",)):
        lease_tool.check_command_targets(
            deploy_command(stack, options=options), targets
        )


@pytest.mark.parametrize(("account", "stack"), ACCEPTED)
def test_us_west_2_region_is_refused(account: str, stack: str) -> None:
    targets = resolve(account, stack)
    with pytest.raises(lease_tool.TargetError, match="us-west-2"):
        resolve(account, stack, region="us-west-2")
    for options in (("--region", "us-west-2"), ("--region=us-west-2",)):
        with pytest.raises(lease_tool.TargetError, match="us-west-2"):
            lease_tool.check_command_targets(
                deploy_command(stack, options=options), targets
            )


@pytest.mark.parametrize(("account", "allowed", "protected"), PROTECTED)
def test_protected_stack_is_refused_locally(
    account: str, allowed: str, protected: str
) -> None:
    # The control shows that protection, not an unknown family, is the reason.
    resolve(account, allowed)
    for stacks in ((protected,), (allowed, protected)):
        with pytest.raises(lease_tool.TargetError) as refusal:
            resolve(account, *stacks)
        assert refusal.value.exit_code == lease_tool.EXIT_BAD_TARGET


@pytest.mark.parametrize(("account", "allowed", "protected"), PROTECTED)
def test_command_cannot_add_a_protected_stack_to_a_lease(
    account: str, allowed: str, protected: str
) -> None:
    targets = resolve(account, allowed)
    with pytest.raises(lease_tool.TargetError) as refusal:
        lease_tool.check_command_targets(deploy_command(allowed, protected), targets)
    assert refusal.value.exit_code == lease_tool.EXIT_BAD_TARGET


@pytest.mark.parametrize(("account", "allowed", "protected"), PROTECTED)
def test_protected_stack_never_reaches_aws(
    account: str,
    allowed: str,
    protected: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sessions: list[str] = []

    def session(**kwargs: str) -> None:
        sessions.append(kwargs["region_name"])
        raise AssertionError("no AWS session for a protected stack")

    monkeypatch.setattr(boto3, "Session", session)
    monkeypatch.setenv("EXPECTED_CALIBER_NONPROD_ACCOUNT_ID", CALIBER)
    arguments = ["--account", account, "--certificate", str(tmp_path / "absent.crt")]
    command = ["--stack", protected, "--", *deploy_command(protected)]

    assert lease_tool.main([*arguments, *command]) == lease_tool.EXIT_BAD_TARGET
    assert sessions == []


@pytest.mark.parametrize(
    ("account", "stack"),
    [
        *(
            (CAMPPS, stack)
            for stack in (
                "other-stack",
                "camPPs-bad",
                "camppsother",
                "CDKToolkit",
                "CaliberSample",
                "caliber-nonprod-us-east-1",
            )
        ),
        *(
            (CALIBER, stack)
            for stack in (
                "other-stack",
                "cALIBER-bad",
                "caliberother",
                "CDKToolkit",
                "CamppsSample",
                "campps-registration-nonprod",
            )
        ),
        # Neither nonprod account, whatever the stack is called.
        ("222233334444", "campps-registration-nonprod"),
        ("050922968859", "campps-registration-nonprod"),
        ("431643435299", "campps-registration-nonprod"),
        ("645166163764", "caliber-nonprod-us-east-1"),
    ],
)
def test_unrelated_and_cross_account_stacks_are_refused(
    account: str, stack: str
) -> None:
    with pytest.raises(lease_tool.TargetError) as refusal:
        resolve(account, stack)
    assert refusal.value.exit_code == lease_tool.EXIT_BAD_TARGET


@pytest.mark.parametrize(
    ("target", "prefix", "lowercase", "guardrail", "protected"),
    [
        (CAMPPS_NONPROD, "CAMPPS", "campps-*", CAMPPS_STACK, CAMPPS_PROTECTED),
        (CALIBER_NONPROD, "CALIBER", "caliber-*", CALIBER_STACK, (CALIBER_STACK,)),
    ],
    ids=["campps", "caliber"],
)
def test_lease_tool_matches_the_iam_target(
    target: NonprodTarget,
    prefix: str,
    lowercase: str,
    guardrail: str,
    protected: tuple[str, ...],
) -> None:
    families = getattr(lease_tool, f"{prefix}_FAMILIES")
    assert set(target.stack_families) == {f"{family}*" for family in families}
    assert lowercase in target.stack_families

    local = getattr(lease_tool, f"{prefix}_PROTECTED_STACKS")
    assert set(local) == {*target.protected_stacks, guardrail}
    assert set(local) == set(protected)
