"""Workstation nonprod access: evaluated IAM policies, isolation and deploy leases.

The policy tests do not compare JSON shapes. They run the synthesized templates
through a small IAM evaluator and ask whether a concrete request is allowed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import boto3
import pytest
import yaml  # type: ignore[import-untyped,unused-ignore]
from aws_cdk import App, DefaultStackSynthesizer, Environment, Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_ssm as ssm
from aws_cdk.assertions import Template
from botocore.exceptions import ClientError
from botocore.loaders import Loader
from botocore.model import ServiceModel
from botocore.validate import ParamValidator

from app_workstation_nonprod_rolesanywhere import add_stacks
from infiquetra_aws_infra.organization_stack import OrganizationStack
from infiquetra_aws_infra.workstation_nonprod_rolesanywhere_stack import (
    CALIBER_NONPROD,
    CAMPPS_NONPROD,
    FORBIDDEN_ACCOUNT_IDS,
    GUARDRAIL_TAG_KEY,
    LEASE_TABLE_NAME,
    QA_MAIL_READER_FUNCTION_NAME,
    NonprodTarget,
    WorkstationNonprodRolesAnywhereStack,
)
from tools import nonprod_deploy_lease as lease_tool

ROOT = Path(__file__).resolve().parents[2]
REGION = "us-east-1"
CAMPPS = "477152411873"
CALIBER = "111122223333"
STAGING, PRODUCTION, MANAGEMENT = "050922968859", "431643435299", "645166163764"
CAMPPS_STACK = "CamppsNonprodWorkstationRolesAnywhereStack"
CALIBER_STACK = "CaliberNonprodWorkstationRolesAnywhereStack"
# Every CAMPPS stack inside an approved family that no workstation may change.
CAMPPS_PROTECTED = (
    CAMPPS_STACK,
    "CamppsNonProdDeployRolesStack",
    "CamppsQaMailStack",
    "campps-platform-nonprod-iam-baseline",
    "campps-platform-nonprod-codeartifact",
    "campps-platform-nonprod-observability",
    "campps-platform-nonprod-api-gateway-account",
)
ACCOUNT_ENV = {
    "CALIBER_NONPROD_ACCOUNT_ID": CALIBER,
    "EXPECTED_CALIBER_NONPROD_ACCOUNT_ID": CALIBER,
}
CDK_CONTEXT = json.loads((ROOT / "cdk.json").read_text())["context"]

READ_ROLE = "WorkstationDevReadRole"
DEPLOY_ROLE = "WorkstationNonprodDeployRole"
EXEC_ROLE = "WorkstationNonprodCfnExecRole"
QA_ROLE = "CaliberQaNonprodVerifierRole"
WORKSTATION_CNS = [
    "jeffs-mac-mini.infiquetra.com",
    "jeff-mac-studio.infiquetra.com",
    *(f"dev-{n}.infiquetra.com" for n in range(1, 7)),
]
QA_CNS = ["hermod.infiquetra.com", "jeffs-mac-mini.infiquetra.com"]

STANDALONE_PATHS = {
    "app_workstation_nonprod_rolesanywhere.py",
    "infiquetra_aws_infra/workstation_nonprod_rolesanywhere_stack.py",
    "tools/nonprod_deploy_lease.py",
    "tests/unit/test_workstation_nonprod_rolesanywhere_stack.py",
    "tests/unit/test_nonprod_deploy_lease.py",
}
CHANGED_PATHS = STANDALONE_PATHS | {".github/workflows/deploy-infrastructure.yml"}
# Exactly the files that pull request 205 changes.
PR205_CHANGED_PATHS = {
    "infiquetra_aws_infra/workstation_nonprod_rolesanywhere_stack.py",
    "tools/nonprod_deploy_lease.py",
    ".github/workflows/deploy-infrastructure.yml",
    "tests/unit/test_workstation_nonprod_rolesanywhere_stack.py",
    "tests/unit/test_nonprod_deploy_lease.py",
    "docs/engineering-journal/LEARNINGS.md",
}


@pytest.fixture(autouse=True)
def disposable_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Nothing here, or in a process started here, may use the real home."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        monkeypatch.setenv(name, os.devnull)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


# IAM evaluation --------------------------------------------------------------


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _wildcard(pattern: str, value: str) -> bool:
    """IAM wildcards: * and ? only, so fnmatch's [] sets do not apply."""

    regex = "".join(
        ".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern
    )
    return re.fullmatch(regex, value, re.DOTALL) is not None


def _arn_match(pattern: str, value: str) -> bool:
    """ARN operators compare each of the six components separately."""

    patterns, values = pattern.split(":", 5), value.split(":", 5)
    return len(patterns) == len(values) == 6 and all(
        _wildcard(p, v) for p, v in zip(patterns, values, strict=True)
    )


OPERATORS: dict[str, Callable[[str, str], bool]] = {
    "StringEquals": lambda policy, value: policy == value,
    "StringEqualsIgnoreCase": lambda policy, value: policy.lower() == value.lower(),
    "StringLike": _wildcard,
    "ArnEquals": _arn_match,
    "ArnLike": _arn_match,
    "Bool": lambda policy, value: policy.lower() == value.lower(),
}
NEGATED = {"StringNotEquals": "StringEquals"}


def _condition_holds(
    operator: str, key: str, expected: Any, context: Mapping[str, Any]
) -> bool:
    present = {k.lower(): v for k, v in context.items()}.get(key.lower())
    values = [] if present is None else _list(present)
    if operator == "Null":
        return (not values) == (str(expected).lower() == "true")
    qualifier, _, base = operator.rpartition(":")
    negated = base in NEGATED
    if NEGATED.get(base, base) not in OPERATORS or (negated and qualifier):
        raise NotImplementedError(f"condition operator {operator}")
    matches = OPERATORS[NEGATED.get(base, base)]
    hits = [any(matches(str(e), str(v)) for e in _list(expected)) for v in values]
    if qualifier == "ForAllValues":
        return all(hits)  # True for a missing key: the vacuous match
    if qualifier == "ForAnyValue":
        return any(hits)
    if qualifier:
        raise NotImplementedError(f"condition qualifier {qualifier}")
    if len(values) > 1:
        raise ValueError(f"{key} is multivalued and needs a set operator")
    return not any(hits) if negated else any(hits)


def _statement_applies(
    statement: Mapping[str, Any], action: str, resource: str, context: Mapping[str, Any]
) -> bool:
    unknown = set(statement) - {
        "Sid",
        "Effect",
        "Action",
        "Resource",
        "NotResource",
        "Condition",
    }
    if unknown:
        raise NotImplementedError(f"policy elements {unknown}")
    if not any(
        _wildcard(a.lower(), action.lower()) for a in _list(statement["Action"])
    ):
        return False
    if "NotResource" in statement:
        if any(_wildcard(r, resource) for r in _list(statement["NotResource"])):
            return False
    elif not any(_wildcard(r, resource) for r in _list(statement["Resource"])):
        return False
    return all(
        _condition_holds(operator, key, expected, context)
        for operator, block in statement.get("Condition", {}).items()
        for key, expected in block.items()
    )


def decide(
    statements: Iterable[Mapping[str, Any]],
    action: str,
    resource: str,
    context: Mapping[str, Any],
) -> str:
    effects = {
        s["Effect"]
        for s in statements
        if _statement_applies(s, action, resource, context)
    }
    if "Deny" in effects:
        return "explicit deny"
    return "allow" if "Allow" in effects else "implicit deny"


@dataclass(frozen=True)
class Principal:
    """A role: its identity policies and, when set, its permissions boundary."""

    arn: str
    account: str
    identity: list[dict[str, Any]]
    boundary: list[dict[str, Any]] | None = None

    def decision(self, action: str, resource: str = "*", **context: Any) -> str:
        """``context`` keys use __ for ``:`` (iam__PassedToService)."""

        request = {
            "aws:PrincipalArn": self.arn,
            "aws:RequestedRegion": REGION,
            "aws:ResourceAccount": self.account,
            **{key.replace("__", ":", 1): value for key, value in context.items()},
        }
        results = [
            decide(policy, action, resource, request)
            for policy in (self.identity, self.boundary)
            if policy is not None
        ]
        if "explicit deny" in results:
            return "explicit deny"
        return "allow" if set(results) == {"allow"} else "implicit deny"

    def allows(self, action: str, resource: str = "*", **context: Any) -> bool:
        return self.decision(action, resource, **context) == "allow"


READ_ONLY_ARN = "arn:aws:iam::aws:policy/ReadOnlyAccess"
# The part of AWS ReadOnlyAccess these tests ask about. It grants no secret values.
READ_ONLY_MODEL = {
    "Effect": "Allow",
    "Action": [
        "cloudwatch:Get*",
        "dynamodb:BatchGetItem",
        "dynamodb:Describe*",
        "dynamodb:Get*",
        "dynamodb:List*",
        "dynamodb:Query",
        "dynamodb:Scan",
        "iam:Get*",
        "lambda:Get*",
        "logs:FilterLogEvents",
        "s3:Get*",
        "s3:List*",
        "ssm:Get*",
    ],
    "Resource": "*",
}


class Synthesized:
    """One template with its references resolved to the values AWS would give."""

    def __init__(self, template: dict[str, Any], account: str) -> None:
        self.template = template
        self.account = account
        self.resources: dict[str, Any] = template["Resources"]

    def of_type(self, resource_type: str) -> dict[str, Any]:
        return {
            key: r["Properties"]
            for key, r in self.resources.items()
            if r["Type"] == resource_type
        }

    def resolve(self, value: Any) -> Any:
        if isinstance(value, list):
            return [self.resolve(item) for item in value]
        if not isinstance(value, dict):
            return value
        if set(value) == {"Fn::Join"}:
            separator, parts = value["Fn::Join"]
            return separator.join(self.resolve(parts))
        if set(value) == {"Fn::GetAtt"}:
            logical_id, attribute = value["Fn::GetAtt"]
            return self._attribute(logical_id, attribute)
        if set(value) == {"Ref"}:
            return self._reference(value["Ref"])
        return {key: self.resolve(item) for key, item in value.items()}

    def _reference(self, name: str) -> str:
        if name == "AWS::Partition":
            return "aws"
        resource = self.resources[name]
        properties = resource["Properties"]
        if resource["Type"] == "AWS::IAM::ManagedPolicy":
            path = properties.get("Path", "/")
            return (
                f"arn:aws:iam::{self.account}:policy{path}"
                f"{properties['ManagedPolicyName']}"
            )
        names = {"AWS::DynamoDB::Table": "TableName", "AWS::S3::Bucket": "BucketName"}
        return str(properties[names[resource["Type"]]])

    def _attribute(self, logical_id: str, attribute: str) -> str:
        resource = self.resources[logical_id]
        properties = resource["Properties"]
        if resource["Type"] == "AWS::IAM::Role" and attribute == "Arn":
            path = properties.get("Path", "/")
            return f"arn:aws:iam::{self.account}:role{path}{properties['RoleName']}"
        if resource["Type"] == "AWS::S3::Bucket" and attribute == "Arn":
            return f"arn:aws:s3:::{properties['BucketName']}"
        kinds = {
            ("AWS::RolesAnywhere::TrustAnchor", "TrustAnchorArn"): "trust-anchor",
            ("AWS::RolesAnywhere::Profile", "ProfileArn"): "profile",
        }
        kind = kinds[resource["Type"], attribute]
        return f"arn:aws:rolesanywhere:{REGION}:{self.account}:{kind}/{logical_id}"

    def output(self, name: str) -> str:
        return str(self.resolve(self.template["Outputs"][name]["Value"]))

    def role(self, role_name: str) -> dict[str, Any]:
        (found,) = [
            properties
            for properties in self.of_type("AWS::IAM::Role").values()
            if properties["RoleName"] == role_name
        ]
        return dict(self.resolve(found))

    def policy_documents(self, role_name: str) -> list[dict[str, Any]]:
        (role_id,) = [
            key
            for key, properties in self.of_type("AWS::IAM::Role").items()
            if properties["RoleName"] == role_name
        ]
        return [
            self.resolve(policy["PolicyDocument"])
            for policy in self.of_type("AWS::IAM::Policy").values()
            if {"Ref": role_id} in policy["Roles"]
        ]

    def managed_policies(self) -> dict[str, dict[str, Any]]:
        """Managed policies in this template, by ARN."""

        return {
            self._reference(key): self.resolve(properties["PolicyDocument"])
            for key, properties in self.of_type("AWS::IAM::ManagedPolicy").items()
        }

    def managed_statements(self, role: dict[str, Any]) -> list[dict[str, Any]]:
        """AWS managed policies on a role; only ReadOnlyAccess is modelled."""

        arns = role.get("ManagedPolicyArns", [])
        assert arns in ([], [READ_ONLY_ARN]), "unevaluated managed policy"
        return [READ_ONLY_MODEL] if arns else []

    def principal(self, role_name: str) -> Principal:
        role = self.role(role_name)
        assert not role.get("Policies"), "unevaluated inline policy"
        boundary = role.get("PermissionsBoundary")
        return Principal(
            arn=f"arn:aws:iam::{self.account}:role{role['Path']}{role_name}",
            account=self.account,
            identity=[
                *self.managed_statements(role),
                *(
                    statement
                    for document in self.policy_documents(role_name)
                    for statement in document["Statement"]
                ),
            ],
            boundary=(
                self.managed_policies()[boundary]["Statement"] if boundary else None
            ),
        )

    def workload_principal(self, name: str = "Worker") -> Principal:
        """The worst case a deployment can create: any inline policy, bounded."""

        path = "campps-nonprod" if self.account == CAMPPS else "caliber-nonprod"
        (boundary,) = self.managed_policies().values()
        return Principal(
            arn=f"arn:aws:iam::{self.account}:role/{path}/{name}",
            account=self.account,
            identity=[{"Effect": "Allow", "Action": "*", "Resource": "*"}],
            boundary=boundary["Statement"],
        )


@pytest.mark.parametrize(
    ("condition", "context", "expected"),
    [
        # A missing key fails a positive operator and passes a negated one.
        ({"StringEquals": {"k": "a"}}, {}, False),
        ({"StringEquals": {"k": ["a", "b"]}}, {"k": "b"}, True),
        ({"StringEquals": {"k": "a*"}}, {"k": "ab"}, False),
        ({"StringNotEquals": {"k": "a"}}, {}, True),
        ({"StringNotEquals": {"k": "a"}}, {"k": "a"}, False),
        ({"StringNotEquals": {"k": ["a", "b"]}}, {"k": "b"}, False),
        ({"StringLike": {"k": "a*"}}, {"k": "ab"}, True),
        ({"StringLike": {"k": "a*"}}, {"k": "Ab"}, False),
        ({"ArnEquals": {"k": "arn:aws:s3:::a*"}}, {"k": "arn:aws:s3:::ab"}, True),
        # A wildcard cannot run over a colon into the next ARN component.
        (
            {"ArnLike": {"k": "arn:aws:iam::*:role/x"}},
            {"k": "arn:aws:iam:r:1:role/x"},
            False,
        ),
        ({"Null": {"k": "false"}}, {}, False),
        ({"Null": {"k": "false"}}, {"k": "a"}, True),
        ({"Null": {"k": "true"}}, {"k": []}, True),
        ({"ForAllValues:StringEquals": {"k": ["a", "b"]}}, {"k": ["a", "b"]}, True),
        ({"ForAllValues:StringEquals": {"k": "a"}}, {"k": ["a", "c"]}, False),
        ({"ForAllValues:StringEquals": {"k": "a"}}, {}, True),
        (
            {"ForAllValues:StringEquals": {"k": "a"}, "Null": {"k": "false"}},
            {},
            False,
        ),
        ({"ForAnyValue:StringEqualsIgnoreCase": {"k": "a"}}, {"k": ["c", "A"]}, True),
        ({"ForAnyValue:StringEqualsIgnoreCase": {"k": "a"}}, {}, False),
    ],
)
def test_evaluator_follows_documented_condition_semantics(
    condition: dict[str, Any], context: dict[str, Any], expected: bool
) -> None:
    statement = {
        "Effect": "Allow",
        "Action": "x:*",
        "Resource": "*",
        "Condition": condition,
    }
    assert (decide([statement], "x:Do", "r", context) == "allow") is expected


def test_evaluator_applies_deny_not_resource_and_boundary() -> None:
    allow: dict[str, Any] = {"Effect": "Allow", "Action": "s3:*", "Resource": "*"}
    deny: dict[str, Any] = {
        "Effect": "Deny",
        "Action": "S3:get*",
        "NotResource": ["ok/*"],
    }
    assert decide([allow, deny], "s3:GetObject", "ok/a", {}) == "allow"
    assert decide([allow, deny], "s3:GetObject", "no/a", {}) == "explicit deny"
    assert decide([allow], "ec2:Run", "ok/a", {}) == "implicit deny"
    for boundary, expected in (
        ([allow], "allow"),
        ([{**allow, "Action": "ec2:*"}], "implicit deny"),
        ([allow, deny], "explicit deny"),
    ):
        role = Principal("arn", CAMPPS, [allow], boundary)
        assert role.decision("s3:GetObject", "no/a") == expected
    with pytest.raises(NotImplementedError):
        decide([{**allow, "Condition": {"IpAddress": {"k": "v"}}}], "s3:A", "r", {})
    with pytest.raises(NotImplementedError):
        decide([{**allow, "NotAction": "s3:B"}], "s3:A", "r", {})


# Isolated synthesis ------------------------------------------------------------

DOTENV_SENTINEL = "harmless-parent-dotenv-sentinel"
PYTHON_GUARD = """
import os, sys
def deny(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        with open(os.environ["NETWORK_LOG"], "a") as log:
            log.write(f"python {event}\\n")
        raise OSError("network denied")
sys.addaudithook(deny)
"""
NODE_GUARD = """
const fs = require('fs');
const deny = (what) => function () {
  fs.appendFileSync(process.env.NETWORK_LOG, `node ${what}\\n`);
  throw new Error('network denied');
};
require('net').Socket.prototype.connect = deny('connect');
require('dgram').Socket.prototype.send = deny('send');
require('dns').lookup = deny('lookup');
"""


class Sandbox:
    """The app, copied under a parent directory that holds a tempting .env file."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.app_dir = root / "parent" / "checkout"
        self.app_dir.mkdir(parents=True)
        self.app = self.app_dir / "app_workstation_nonprod_rolesanywhere.py"
        shutil.copy(ROOT / self.app.name, self.app)
        (self.app_dir / "infiquetra_aws_infra").symlink_to(
            ROOT / "infiquetra_aws_infra"
        )
        (root / "parent" / ".env").write_text(
            f"WORKSTATION_SENTINEL={DOTENV_SENTINEL}\n"
            "CALIBER_NONPROD_ACCOUNT_ID=222233334444\n"
            "EXPECTED_CALIBER_NONPROD_ACCOUNT_ID=222233334444\n"
        )
        guard = root / "guard"
        guard.mkdir()
        (guard / "sitecustomize.py").write_text(PYTHON_GUARD)
        (guard / "guard.js").write_text(NODE_GUARD)
        self.guard = guard
        self.home = root / "home"
        self.home.mkdir()

    def env(self, name: str, **extra: str) -> dict[str, str]:
        """No inherited values; its own credential provider and network logs."""

        directory = self.root / name
        directory.mkdir()
        provider = directory / "provider.sh"
        provider.write_text(
            f"#!/bin/sh\necho call >> '{directory}/provider.log'\n"
            'echo \'{"Version": 1, "AccessKeyId": "fake",'
            ' "SecretAccessKey": "fake", "SessionToken": "fake"}\'\n'
        )
        provider.chmod(0o755)
        (directory / "config").write_text(
            f"[default]\nregion = {REGION}\ncredential_process = {provider}\n"
        )
        return {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "PYTHONPATH": str(self.guard),
            "PYTHONDONTWRITEBYTECODE": "1",
            "NODE_OPTIONS": f"--require={self.guard}/guard.js",
            "NETWORK_LOG": str(directory / "network.log"),
            "AWS_CONFIG_FILE": str(directory / "config"),
            "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_EC2_METADATA_DISABLED": "true",
            "CDK_DISABLE_VERSION_CHECK": "1",
            # Otherwise the CDK CLI leaves a detached process that reports usage.
            "CDK_DISABLE_CLI_TELEMETRY": "true",
            "CDK_OUTDIR": str(directory / "out"),
            "CDK_CONTEXT_JSON": json.dumps(CDK_CONTEXT),
            **extra,
        }

    def log(self, name: str, kind: str) -> list[str]:
        path = self.root / name / f"{kind}.log"
        return path.read_text().splitlines() if path.exists() else []


@dataclass(frozen=True)
class IsolatedRun:
    sandbox: Sandbox
    output: str
    absent_accounts: subprocess.CompletedProcess[str]
    stacks: dict[str, Synthesized]


@pytest.fixture(scope="module")
def run(tmp_path_factory: pytest.TempPathFactory) -> IsolatedRun:
    """Synthesize as an operator would, and once without the account variables."""

    sandbox = Sandbox(tmp_path_factory.mktemp("isolated"))
    command = [sys.executable, str(sandbox.app)]
    children = [
        subprocess.Popen(
            command,
            cwd=sandbox.app_dir,
            env=sandbox.env(name, **extra),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        for name, extra in (("normal", ACCOUNT_ENV), ("absent", {}))
    ]
    normal, absent = [
        subprocess.CompletedProcess(command, child.returncode, output, None)
        for child in children
        for output in [child.communicate(timeout=300)[0]]
    ]
    assert normal.returncode == 0, normal.stdout
    out = sandbox.root / "normal" / "out"
    return IsolatedRun(
        sandbox=sandbox,
        output=normal.stdout,
        absent_accounts=absent,
        stacks={
            name: Synthesized(
                json.loads((out / f"{name}.template.json").read_text()), account
            )
            for name, account in ((CAMPPS_STACK, CAMPPS), (CALIBER_STACK, CALIBER))
        },
    )


@pytest.fixture
def campps(run: IsolatedRun) -> Synthesized:
    return run.stacks[CAMPPS_STACK]


@pytest.fixture
def caliber(run: IsolatedRun) -> Synthesized:
    return run.stacks[CALIBER_STACK]


@pytest.fixture(params=[CAMPPS_STACK, CALIBER_STACK])
def either(request: pytest.FixtureRequest, run: IsolatedRun) -> Synthesized:
    return run.stacks[request.param]


def _cdk_synth(
    sandbox: Sandbox, name: str, app: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools/locked_cdk.py"),
            "--no-lookups",
            # The CLI would otherwise download service notices.
            "--no-notices",
            "--app",
            str(app),
            "--output",
            str(sandbox.root / name / "cli-out"),
            "synth",
            "--quiet",
        ],
        cwd=sandbox.root / name,
        env={**sandbox.env(name), "AWS_CONFIG_FILE": os.devnull},
        text=True,
        capture_output=True,
        check=False,
        timeout=120,
    )


# Account binding, trust and isolation ----------------------------------------------


@pytest.mark.parametrize(
    ("configured", "expected", "message"),
    [
        (None, CALIBER, "CALIBER_NONPROD_ACCOUNT_ID is required"),
        ("", CALIBER, "CALIBER_NONPROD_ACCOUNT_ID is required"),
        (CALIBER, None, "EXPECTED_CALIBER_NONPROD_ACCOUNT_ID is required"),
        ("1111-2222-3333", CALIBER, "12-digit"),
        (f" {CALIBER}", CALIBER, "12-digit"),
        (f"{CALIBER}\n", f"{CALIBER}\n", "12-digit"),
        ("\u0661" * 12, "\u0661" * 12, "12-digit"),
        (CALIBER, "11112222333", "12-digit"),
        ("${AWS::AccountId}", CALIBER, "12-digit"),
        (CAMPPS, CAMPPS, "duplicates campps-nonprod"),
        ("222233334444", CALIBER, "does not match"),
        *((bad, bad, "must not be") for bad in (STAGING, PRODUCTION, MANAGEMENT)),
        *((CALIBER, bad, "must not be") for bad in (STAGING, PRODUCTION, MANAGEMENT)),
    ],
)
def test_app_rejects_unbound_caliber_account(
    configured: str | None, expected: str | None, message: str
) -> None:
    environ = {
        key: value
        for key, value in (
            ("CALIBER_NONPROD_ACCOUNT_ID", configured),
            ("EXPECTED_CALIBER_NONPROD_ACCOUNT_ID", expected),
        )
        if value is not None
    }
    app = App()
    with pytest.raises(ValueError, match=message):
        add_stacks(app, environ)
    assert not [child for child in app.node.children if isinstance(child, Stack)]


@pytest.mark.parametrize("target", [CAMPPS_NONPROD, CALIBER_NONPROD])
@pytest.mark.parametrize(
    ("account", "region"),
    [
        (STAGING, REGION),
        (PRODUCTION, REGION),
        (MANAGEMENT, REGION),
        (None, REGION),
        ("222233334444", REGION),
        ("own", "us-west-2"),
        ("own", None),
    ],
)
def test_stack_rejects_any_other_environment(
    target: Any, account: str | None, region: str | None
) -> None:
    own = CAMPPS if target is CAMPPS_NONPROD else CALIBER
    with pytest.raises(ValueError, match=r"nonprod-only|must deploy"):
        WorkstationNonprodRolesAnywhereStack(
            App(),
            "Rejected",
            target=target,
            expected_account_id=own,
            env=Environment(
                account=own if account == "own" else account, region=region
            ),
        )


def _check_outputs(stack: Synthesized, name: str) -> None:
    role = f"arn:aws:iam::{stack.account}:role"
    expected = {
        "WorkstationDevReadRoleArn": f"{role}/workstation/{READ_ROLE}",
        "WorkstationNonprodDeployRoleArn": f"{role}/workstation/{DEPLOY_ROLE}",
        "WorkstationNonprodCfnExecRoleArn": f"{role}/workstation/{EXEC_ROLE}",
        "DeployLeaseTableName": "infiquetra-nonprod-deploy-leases",
    }
    if name == CALIBER_STACK:
        expected["CaliberQaVerifierRoleArn"] = f"{role}/hermod-qa/{QA_ROLE}"
    outputs = stack.template["Outputs"]
    assert set(outputs) == {*expected, "TrustAnchorArn", "ProfileArn"}
    assert {key: stack.output(key) for key in expected} == expected
    assert stack.output("TrustAnchorArn").split("/")[1] == "StepCaTrustAnchor"
    assert ":profile/" in stack.output("ProfileArn")


def _check_trust(stack: Synthesized, roles: dict[str, tuple[list[str], str]]) -> None:
    assert not [t for t in _types(stack) if t.startswith("AWS::ACMPCA::")]
    (anchor,) = stack.of_type("AWS::RolesAnywhere::TrustAnchor").values()
    assert anchor["Source"] == {
        "SourceType": "CERTIFICATE_BUNDLE",
        "SourceData": {"X509CertificateData": {"Ref": "TrustAnchorCertificateBundle"}},
    }
    (profile,) = stack.of_type("AWS::RolesAnywhere::Profile").values()
    assert profile["DurationSeconds"] == 3600
    assert {arn.rsplit("/", 1)[1] for arn in stack.resolve(profile["RoleArns"])} == set(
        roles
    )

    anchor_arn = stack.output("TrustAnchorArn")
    trusting = {
        properties["RoleName"]
        for properties in stack.of_type("AWS::IAM::Role").values()
        if "rolesanywhere" in json.dumps(properties["AssumeRolePolicyDocument"])
    }
    assert trusting == set(roles)
    for role_name, (cns, ou) in roles.items():
        role = stack.role(role_name)
        assert role["MaxSessionDuration"] == 3600
        statements = role["AssumeRolePolicyDocument"]["Statement"]
        for statement in statements:
            assert statement["Principal"] == {"Service": "rolesanywhere.amazonaws.com"}
        evaluable = [
            {k: v for k, v in s.items() if k != "Principal"} | {"Resource": "*"}
            for s in statements
        ]

        def trusted(
            action: str,
            cn: str | None,
            unit: str | None,
            source: str | None = anchor_arn,
            evaluable: list[dict[str, Any]] = evaluable,
        ) -> bool:
            context = {
                "aws:SourceArn": source,
                "aws:PrincipalTag/x509Subject/CN": cn,
                "aws:PrincipalTag/x509Subject/OU": unit,
            }
            return decide(evaluable, action, "*", context) == "allow"

        for action in ("sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"):
            for name in {*WORKSTATION_CNS, *QA_CNS}:
                assert trusted(action, name, ou) is (name in cns), (role_name, name)
            for cn, unit, source in (
                (cns[0], ou, anchor_arn + "x"),
                (cns[0], ou, None),
                (cns[0], None, anchor_arn),
                (None, ou, anchor_arn),
                ("jeff-mac-mini.infiquetra.com", ou, anchor_arn),
                ("dev-7.infiquetra.com", ou, anchor_arn),
                *(
                    (cns[0], other, anchor_arn)
                    for other in (
                        "workstation-dev",
                        "workstation-nonprod-deploy",
                        "team-hermod-qa",
                        "homelab-edge",
                    )
                    if other != ou
                ),
            ):
                assert not trusted(action, cn, unit, source), (role_name, cn, unit)


def _types(stack: Synthesized) -> set[str]:
    return {r["Type"] for r in stack.resources.values()}


def _check_isolation(run: IsolatedRun) -> None:
    """Nothing leaked, and each detector works (so an empty log means something)."""

    sandbox = run.sandbox
    assert run.absent_accounts.returncode != 0
    assert "CALIBER_NONPROD_ACCOUNT_ID is required" in run.absent_accounts.stdout
    rendered = "".join(
        path.read_text() for path in (sandbox.root / "normal/out").glob("*.json")
    )
    for text in (rendered, run.output, run.absent_accounts.stdout):
        assert DOTENV_SENTINEL not in text and "222233334444" not in text
    for name in ("normal", "absent"):
        assert sandbox.log(name, "provider") == []
        assert sandbox.log(name, "network") == []

    env = sandbox.env("control")
    probe = sandbox.app_dir / "probe.py"
    probe.write_text(
        "import os, socket, boto3\n"
        "from dotenv import load_dotenv\n"
        "load_dotenv()\n"
        "print(os.environ['WORKSTATION_SENTINEL'])\n"
        "boto3.Session().get_credentials().get_frozen_credentials()\n"
        "try:\n"
        "    socket.create_connection(('127.0.0.1', 9))\n"
        "except OSError as error:\n"
        "    print(error)\n"
    )
    python = subprocess.run(
        [sys.executable, str(probe)],
        env=env,
        text=True,
        capture_output=True,
        check=True,
        timeout=60,
    )
    assert python.stdout.split("\n")[:2] == [DOTENV_SENTINEL, "network denied"]
    assert sandbox.log("control", "provider") == ["call"]
    node = subprocess.run(
        ["node", "-e", "require('net').connect(9, '127.0.0.1')"],
        env=env,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert node.returncode != 0
    assert {line.split()[0] for line in sandbox.log("control", "network")} == {
        "python",
        "node",
    }


def _check_forced_lookup_fails_locally(run: IsolatedRun) -> None:
    sandbox = run.sandbox
    normal = _cdk_synth(sandbox, "cli-normal", sandbox.root / "normal/out")
    assert normal.returncode == 0, normal.stderr

    lookup = sandbox.root / "lookup-app"
    app = App(outdir=str(lookup), context=CDK_CONTEXT)
    stack = Stack(app, "Lookup", env=Environment(account=CAMPPS, region=REGION))
    ssm.StringParameter.value_from_lookup(stack, "/not/in/context")
    app.synth()
    assert json.loads((lookup / "manifest.json").read_text())["missing"]
    refused = _cdk_synth(sandbox, "cli-lookup", lookup)
    assert refused.returncode != 0
    assert "lookups have been disabled" in refused.stderr
    assert sandbox.log("cli-normal", "network") == []
    assert sandbox.log("cli-lookup", "network") == []


def test_account_binding_exports_airgapped_offline_isolation_and_trust_policies(
    run: IsolatedRun,
) -> None:
    organization = Template.from_stack(
        OrganizationStack(
            App(), "Org", env=Environment(account=MANAGEMENT, region=REGION)
        )
    ).to_json()
    # The expected Caliber account has one source: this output of the foundation.
    account_id, attribute = organization["Outputs"]["CaliberNonProdAccountId"]["Value"][
        "Fn::GetAtt"
    ]
    assert attribute == "AccountId"
    account = organization["Resources"][account_id]["Properties"]
    assert account["AccountName"] == "caliber-nonprod"

    workstation = {
        READ_ROLE: (WORKSTATION_CNS, "workstation-dev"),
        DEPLOY_ROLE: (WORKSTATION_CNS, "workstation-nonprod-deploy"),
    }
    for name, roles in (
        (CAMPPS_STACK, workstation),
        (CALIBER_STACK, {**workstation, QA_ROLE: (QA_CNS, "team-hermod-qa")}),
    ):
        stack = run.stacks[name]
        rendered = json.dumps(stack.template)
        accounts = set(re.findall(r"(?<![0-9A-Za-z])\d{12}(?![0-9A-Za-z])", rendered))
        assert accounts == {stack.account}
        _check_outputs(stack, name)
        _check_trust(stack, roles)
    assert set(FORBIDDEN_ACCOUNT_IDS) == {STAGING, PRODUCTION, MANAGEMENT}

    _check_isolation(run)
    _check_forced_lookup_fails_locally(run)


# Effective permissions -------------------------------------------------------------


def _arn(stack: Synthesized, service: str, resource: str) -> str:
    return f"arn:aws:{service}:{REGION}:{stack.account}:{resource}"


def _role_arn(stack: Synthesized, path_and_name: str) -> str:
    return f"arn:aws:iam::{stack.account}:role/{path_and_name}"


def _names(stack: Synthesized) -> tuple[str, str]:
    """An approved stack name and the workload IAM path."""

    if stack.account == CAMPPS:
        return "CamppsSample", "campps-nonprod"
    return "CaliberSample", "caliber-nonprod"


def _boundary_arn(stack: Synthesized) -> str:
    return f"arn:aws:iam::{stack.account}:policy/NonprodDeployPermissionsBoundary"


def _check_direct_stack_operations(stack: Synthesized) -> None:
    """The service role must be named in every request, and must be ours."""

    deploy = stack.principal(DEPLOY_ROLE)
    exec_role = stack.output("WorkstationNonprodCfnExecRoleArn")
    family, _ = _names(stack)
    existing = _arn(stack, "cloudformation", f"stack/{family}/0a1b")
    unrelated = _role_arn(
        stack, f"cdk-hnb659fds-cfn-exec-role-{stack.account}-{REGION}"
    )
    for operation in (
        "CreateStack",
        "UpdateStack",
        "DeleteStack",
        "ContinueUpdateRollback",
    ):
        action = f"cloudformation:{operation}"
        assert deploy.allows(action, existing, cloudformation__RoleArn=exec_role)
        # Omitting RoleARN would reuse whatever role the stack already has.
        assert not deploy.allows(action, existing), operation
        assert not deploy.allows(action, existing, cloudformation__RoleArn=unrelated)
        for other in ("Other", "CDKToolkit", f"x{family}"):
            resource = _arn(stack, "cloudformation", f"stack/{other}/0a1b")
            assert not deploy.allows(
                action, resource, cloudformation__RoleArn=exec_role
            )
        for elsewhere in (
            existing.replace(REGION, "us-west-2"),
            existing.replace(stack.account, PRODUCTION),
        ):
            assert not deploy.allows(
                action, elsewhere, cloudformation__RoleArn=exec_role
            )

    # Both halves of the condition are in the statement, not just their effect.
    for statement in deploy.identity:
        mutating = {
            a
            for a in _list(statement["Action"])
            if re.match(r"cloudformation:(Create|Update|Delete|Continue)", a)
        }
        if statement["Effect"] == "Allow" and mutating:
            assert statement["Condition"] == {
                "StringEquals": {"cloudformation:RoleArn": exec_role},
                "Null": {"cloudformation:RoleArn": "false"},
            }

    change_set = _arn(stack, "cloudformation", "changeSet/prepared-by-admin/9")
    for operation in ("CreateChangeSet", "ExecuteChangeSet", "DeleteChangeSet"):
        for resource in (existing, change_set):
            assert (
                deploy.decision(
                    f"cloudformation:{operation}",
                    resource,
                    cloudformation__RoleArn=exec_role,
                    cloudformation__ChangeSetName="prepared-by-admin",
                )
                == "explicit deny"
            )
    for action in (
        "cloudformation:RollbackStack",
        "cloudformation:CancelUpdateStack",
        "cloudformation:SetStackPolicy",
        "cloudformation:UpdateTerminationProtection",
        "cloudformation:CreateStackSet",
        "cloudformation:ExecuteStackRefactor",
        "cloudformation:CreateResource",
    ):
        assert not deploy.allows(action, existing, cloudformation__RoleArn=exec_role)


def _check_protected_stacks(stack: Synthesized, names: Sequence[str]) -> None:
    """Identity stacks whose names fall inside an approved family."""

    deploy = stack.principal(DEPLOY_ROLE)
    exec_role = stack.output("WorkstationNonprodCfnExecRoleArn")
    for name in names:
        resource = _arn(stack, "cloudformation", f"stack/{name}/0a1b")
        for operation in (
            "UpdateStack",
            "DeleteStack",
            "CreateStack",
            "ContinueUpdateRollback",
            "TagResource",
        ):
            assert (
                deploy.decision(
                    f"cloudformation:{operation}",
                    resource,
                    cloudformation__RoleArn=exec_role,
                    cloudformation__CreateAction="UpdateStack",
                )
                == "explicit deny"
            ), (name, operation)
        assert deploy.allows("cloudformation:DescribeStacks", resource), name


def _check_role_passing(stack: Synthesized) -> None:
    _, path = _names(stack)
    exec_role = stack.output("WorkstationNonprodCfnExecRoleArn")
    workload = _role_arn(stack, f"{path}/Worker")
    services = {
        "lambda.amazonaws.com",
        "ecs-tasks.amazonaws.com",
        "apigateway.amazonaws.com",
        "states.amazonaws.com",
    }
    others = {"cloudformation.amazonaws.com", "ec2.amazonaws.com"}
    deploy, cfn = stack.principal(DEPLOY_ROLE), stack.principal(EXEC_ROLE)
    for principal in (deploy, cfn):
        for service in services | others:
            assert principal.allows(
                "iam:PassRole", workload, iam__PassedToService=service
            ) is (service in services)
        assert not principal.allows("iam:PassRole", workload)
        for refused in (
            f"cdk-hnb659fds-cfn-exec-role-{stack.account}-{REGION}",
            f"cdk-hnb659fds-deploy-role-{stack.account}-{REGION}",
            f"workstation/{DEPLOY_ROLE}",
            "Admin",
            f"{path}x/Worker",
        ):
            for service in services | others:
                assert (
                    principal.decision(
                        "iam:PassRole",
                        _role_arn(stack, refused),
                        iam__PassedToService=service,
                    )
                    == "explicit deny"
                )
    for service in services | others:
        assert deploy.allows(
            "iam:PassRole", exec_role, iam__PassedToService=service
        ) is (service == "cloudformation.amazonaws.com")
        assert not cfn.allows("iam:PassRole", exec_role, iam__PassedToService=service)
    for bootstrap in ("deploy", "file-publishing", "image-publishing", "lookup"):
        name = f"cdk-hnb659fds-{bootstrap}-role-{stack.account}-{REGION}"
        assert (
            deploy.decision("sts:AssumeRole", _role_arn(stack, name)) == "explicit deny"
        )
    assert not [
        statement
        for statement in deploy.identity
        if statement["Effect"] == "Allow"
        and any(a.startswith("sts:") for a in _list(statement["Action"]))
    ]


def _check_exec_role_trust(stack: Synthesized) -> None:
    (statement,) = stack.role(EXEC_ROLE)["AssumeRolePolicyDocument"]["Statement"]
    assert statement == {
        "Effect": "Allow",
        "Action": "sts:AssumeRole",
        "Principal": {"Service": "cloudformation.amazonaws.com"},
        "Condition": {"StringEquals": {"aws:SourceAccount": stack.account}},
    }


def _check_role_creation_is_bounded(stack: Synthesized) -> None:
    cfn = stack.principal(EXEC_ROLE)
    _, path = _names(stack)
    other_path = "caliber-nonprod" if path == "campps-nonprod" else "campps-nonprod"
    boundary = _boundary_arn(stack)
    assert stack.role(EXEC_ROLE)["PermissionsBoundary"] == boundary
    workload = _role_arn(stack, f"{path}/Worker")
    substitutes = (
        "arn:aws:iam::aws:policy/AdministratorAccess",
        f"arn:aws:iam::{stack.account}:policy/{path}/NonprodDeployPermissionsBoundary",
        boundary.replace(stack.account, PRODUCTION),
        boundary + "2",
    )
    for action in ("iam:CreateRole", "iam:PutRolePermissionsBoundary"):
        assert cfn.allows(action, workload, iam__PermissionsBoundary=boundary)
        assert cfn.decision(action, workload) == "explicit deny"
        for substitute in substitutes:
            assert (
                cfn.decision(action, workload, iam__PermissionsBoundary=substitute)
                == "explicit deny"
            )
        for name in ("Worker", f"{other_path}/Worker", f"workstation/{path}/Worker"):
            assert not cfn.allows(
                action, _role_arn(stack, name), iam__PermissionsBoundary=boundary
            )
    # For these the key is the boundary the existing role carries, if any.
    for action in (
        "iam:PutRolePolicy",
        "iam:UpdateAssumeRolePolicy",
        "iam:DetachRolePolicy",
        "iam:DeleteRolePolicy",
        "iam:DeleteRole",
    ):
        assert cfn.allows(action, workload, iam__PermissionsBoundary=boundary)
        assert not cfn.allows(action, workload)
        assert not cfn.allows(action, workload, iam__PermissionsBoundary=substitutes[0])
    assert (
        cfn.decision(
            "iam:DeleteRolePermissionsBoundary",
            workload,
            iam__PermissionsBoundary=boundary,
        )
        == "explicit deny"
    )
    # The identity policy alone also requires the boundary, on every write that
    # supports the key.
    for statement in cfn.identity:
        if statement["Effect"] == "Allow" and {
            "iam:CreateRole",
            "iam:AttachRolePolicy",
            "iam:PutRolePolicy",
        } & set(_list(statement["Action"])):
            condition = statement["Condition"]
            assert condition["StringEquals"] == {"iam:PermissionsBoundary": boundary}
            assert condition["Null"] == {"iam:PermissionsBoundary": "false"}


def _check_policy_attachment(stack: Synthesized) -> None:
    cfn = stack.principal(EXEC_ROLE)
    _, path = _names(stack)
    workload = _role_arn(stack, f"{path}/Worker")
    boundary = _boundary_arn(stack)
    own = f"arn:aws:iam::{stack.account}:policy"
    for policy, allowed in (
        ("arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole", True),
        (f"{own}/{path}/Worker", True),
        ("arn:aws:iam::aws:policy/AdministratorAccess", False),
        ("arn:aws:iam::aws:policy/PowerUserAccess", False),
        ("arn:aws:iam::aws:policy/IAMFullAccess", False),
        (f"{own}/CdkIntermediatePolicy", False),
        (f"{own.replace(stack.account, PRODUCTION)}/{path}/Worker", False),
    ):
        assert (
            cfn.allows(
                "iam:AttachRolePolicy",
                workload,
                iam__PermissionsBoundary=boundary,
                iam__PolicyARN=policy,
            )
            is allowed
        ), policy
    assert not cfn.allows(
        "iam:AttachRolePolicy",
        workload,
        iam__PolicyARN=f"{own}/{path}/Worker",
    )
    # A broad policy of the deployment's own is possible, but not the boundary's.
    assert cfn.allows("iam:CreatePolicyVersion", f"{own}/{path}/Worker")
    for action in (
        "iam:CreatePolicyVersion",
        "iam:SetDefaultPolicyVersion",
        "iam:DeletePolicyVersion",
        "iam:DeletePolicy",
        "iam:TagPolicy",
    ):
        assert cfn.decision(action, boundary) == "explicit deny"


def _check_exec_role_cannot_touch_guardrails(stack: Synthesized) -> None:
    cfn, worker = stack.principal(EXEC_ROLE), stack.workload_principal()
    boundary = _boundary_arn(stack)
    table = _arn(stack, "dynamodb", f"table/{LEASE_TABLE_NAME}")
    for principal in (cfn, worker, stack.principal(DEPLOY_ROLE)):
        for role in (
            f"workstation/{EXEC_ROLE}",
            f"workstation/{DEPLOY_ROLE}",
            f"workstation/{READ_ROLE}",
            f"hermod-qa/{QA_ROLE}",
            "HermodQaNonprodVerifierRole",
        ):
            for action in (
                "iam:PutRolePolicy",
                "iam:AttachRolePolicy",
                "iam:UpdateAssumeRolePolicy",
                "iam:DeleteRole",
                "iam:DeleteRolePolicy",
                "iam:PutRolePermissionsBoundary",
                "iam:DeleteRolePermissionsBoundary",
                "iam:UpdateRole",
                "iam:TagRole",
            ):
                assert (
                    principal.decision(
                        action,
                        _role_arn(stack, role),
                        iam__PermissionsBoundary=boundary,
                    )
                    == "explicit deny"
                ), (principal.arn, action, role)
    for principal in (cfn, worker):
        for operation in (
            "DeleteTable",
            "UpdateTable",
            "UpdateTimeToLive",
            "PutItem",
            "DeleteItem",
            "Scan",
        ):
            assert principal.decision(f"dynamodb:{operation}", table) == "explicit deny"
        # Tagged resources are refused, and the tag cannot be set or removed.
        workload_table = _arn(stack, "dynamodb", f"table/{_names(stack)[0]}-T")
        assert not principal.allows(
            "dynamodb:DescribeTable",
            workload_table,
            **{f"aws__ResourceTag/{GUARDRAIL_TAG_KEY.upper()}": "TRUE"},
        )
        for keys in ([GUARDRAIL_TAG_KEY], ["team", GUARDRAIL_TAG_KEY.upper()]):
            for action in ("dynamodb:TagResource", "dynamodb:UntagResource"):
                assert (
                    principal.decision(action, workload_table, aws__TagKeys=keys)
                    == "explicit deny"
                )
    assert cfn.allows("dynamodb:TagResource", workload_table, aws__TagKeys=["team"])


def _check_representative_deployment(stack: Synthesized) -> None:
    """What CloudFormation needs for a serverless workload, by resource name."""

    cfn = stack.principal(EXEC_ROLE)
    family, _ = _names(stack)
    bucket = f"cdk-hnb659fds-assets-{stack.account}-{REGION}"
    assert cfn.allows("s3:GetObject", f"arn:aws:s3:::{bucket}/workstation/a.zip")
    assert not cfn.allows("s3:GetObject", f"arn:aws:s3:::{bucket}/a.zip")
    assert not cfn.allows("s3:PutObject", f"arn:aws:s3:::{bucket}/workstation/a.zip")
    for service, action, resource in (
        ("lambda", "CreateFunction", "function:{}-Handler-1"),
        ("lambda", "UpdateFunctionCode", "function:{}-Handler-1"),
        ("lambda", "DeleteFunction", "function:{}-Handler-1"),
        ("dynamodb", "CreateTable", "table/{}-Items"),
        ("dynamodb", "DeleteTable", "table/{}-Items"),
        ("sqs", "CreateQueue", "{}-Work"),
        ("sns", "CreateTopic", "{}-Alerts"),
        ("events", "PutRule", "rule/{}-Nightly"),
        ("events", "PutTargets", "rule/{}-Nightly"),
        ("logs", "CreateLogGroup", "log-group:/aws/lambda/{}-Handler-1"),
        ("states", "CreateStateMachine", "stateMachine:{}-Flow"),
        ("ssm", "PutParameter", "parameter/{}-Setting"),
        ("secretsmanager", "CreateSecret", "secret:{}-Token"),
        ("cloudwatch", "PutMetricAlarm", "alarm:{}-Errors"),
    ):
        assert cfn.allows(
            f"{service}:{action}", _arn(stack, service, resource.format(family))
        ), action
        assert not cfn.allows(
            f"{service}:{action}", _arn(stack, service, resource.format("other"))
        ), action
    assert cfn.allows("s3:CreateBucket", f"arn:aws:s3:::{family.lower()}-data-1")
    assert cfn.allows("apigateway:POST", f"arn:aws:apigateway:{REGION}::/restapis")
    for action in (
        "ec2:RunInstances",
        "cloudformation:CreateStack",
        "lambda:CreateFunction",
    ):
        assert not cfn.allows(action, "arn:aws:any:us-east-1:1:thing")


def _check_workload_roles_are_contained(stack: Synthesized) -> None:
    """A workload role that allows itself everything still gets only runtime use."""

    worker = stack.workload_principal()
    family, path = _names(stack)
    boundary = _boundary_arn(stack)
    assert worker.allows(
        "dynamodb:PutItem", _arn(stack, "dynamodb", f"table/{family}-T")
    )
    assert worker.allows("sqs:SendMessage", _arn(stack, "sqs", f"{family}-Q"))
    assert worker.allows("cloudwatch:PutMetricData")
    for action, resource in (
        ("iam:CreateRole", _role_arn(stack, f"{path}/Another")),
        ("iam:PutRolePolicy", _role_arn(stack, f"{path}/Worker")),
        ("iam:PassRole", _role_arn(stack, f"{path}/Worker")),
        ("sts:AssumeRole", _role_arn(stack, "Admin")),
        ("lambda:UpdateFunctionCode", _arn(stack, "lambda", f"function:{family}-F")),
        ("lambda:InvokeFunction", _arn(stack, "lambda", "function:other")),
        ("dynamodb:PutItem", _arn(stack, "dynamodb", "table/other")),
        ("secretsmanager:GetSecretValue", _arn(stack, "secretsmanager", "secret:x")),
        (
            "cloudformation:CreateStack",
            _arn(stack, "cloudformation", f"stack/{family}/1"),
        ),
        ("ec2:RunInstances", "*"),
    ):
        assert not worker.allows(
            action,
            resource,
            iam__PermissionsBoundary=boundary,
            iam__PassedToService="lambda.amazonaws.com",
        ), action


def _check_identity_and_audit_denies(stack: Synthesized) -> None:
    roles = [READ_ROLE, DEPLOY_ROLE, EXEC_ROLE]
    if stack.account == CALIBER:
        roles.append(QA_ROLE)
    _, path = _names(stack)
    principals = [stack.principal(name) for name in roles]
    # Without its boundary too: the role's own policy carries the denies.
    exec_principal = stack.principal(EXEC_ROLE)
    principals.append(
        Principal(exec_principal.arn, stack.account, exec_principal.identity)
    )
    principals.append(stack.workload_principal())
    for principal in principals:
        for action in (
            "iam:CreateUser",
            "iam:PutUserPolicy",
            "iam:AttachUserPolicy",
            "iam:CreateAccessKey",
            "iam:UpdateAccessKey",
            "iam:CreateLoginProfile",
            "iam:DeleteRolePermissionsBoundary",
            "organizations:LeaveOrganization",
            "organizations:DescribeOrganization",
            "sso:CreateAccountAssignment",
            "sso-directory:CreateUser",
            "identitystore:CreateUser",
            "account:PutContactInformation",
            "rolesanywhere:CreateTrustAnchor",
            "rolesanywhere:UpdateTrustAnchor",
            "rolesanywhere:UpdateProfile",
            "rolesanywhere:DisableTrustAnchor",
            "cloudtrail:DeleteTrail",
            "cloudtrail:StopLogging",
            "cloudtrail:UpdateTrail",
            "kms:ScheduleKeyDeletion",
            "kms:DisableKey",
            "sts:AssumeRole",
        ):
            for resource in ("*", f"arn:aws:iam::{stack.account}:user/{path}/x"):
                assert principal.decision(action, resource) == "explicit deny", (
                    principal.arn,
                    action,
                )


def _codeartifact_requests(stack: Synthesized) -> list[tuple[str, str]]:
    """Domain, repository and package requests, for either repository name."""

    requests = [
        (
            "codeartifact:GetAuthorizationToken",
            _arn(stack, "codeartifact", "domain/infiquetra"),
        ),
        ("codeartifact:CreateDomain", "*"),
    ]
    for name in ("caliber", "campps"):
        repository = _arn(stack, "codeartifact", f"repository/infiquetra/{name}")
        package = _arn(stack, "codeartifact", f"package/infiquetra/{name}/pypi//x")
        requests += [
            ("codeartifact:GetRepositoryEndpoint", repository),
            ("codeartifact:ReadFromRepository", repository),
            ("codeartifact:PublishPackageVersion", package),
        ]
    return requests


def _check_no_codeartifact(stack: Synthesized) -> None:
    read = stack.principal(READ_ROLE)
    assert not read.allows(
        "sts:GetServiceBearerToken", sts__AWSServiceName="codeartifact.amazonaws.com"
    )
    for action, resource in _codeartifact_requests(stack):
        assert read.decision(action, resource) == "explicit deny", (action, resource)


def _check_codeartifact_read(stack: Synthesized, repository: str) -> None:
    read = stack.principal(READ_ROLE)
    domain = _arn(stack, "codeartifact", "domain/infiquetra")
    # 1. domain authorization, 2. bearer token, 3. repository reads
    assert read.allows("codeartifact:GetAuthorizationToken", domain)
    assert not read.allows("codeartifact:GetAuthorizationToken", domain + "2")
    assert read.allows(
        "sts:GetServiceBearerToken", sts__AWSServiceName="codeartifact.amazonaws.com"
    )
    assert not read.allows("sts:GetServiceBearerToken")
    assert not read.allows(
        "sts:GetServiceBearerToken", sts__AWSServiceName="ecr.amazonaws.com"
    )
    other = "caliber" if repository == "campps" else "campps"
    for action in (
        "codeartifact:GetRepositoryEndpoint",
        "codeartifact:ReadFromRepository",
    ):
        assert read.allows(
            action, _arn(stack, "codeartifact", f"repository/infiquetra/{repository}")
        )
        for name in (
            f"infiquetra/{other}",
            f"infiquetra/{repository}-private",
            f"other/{repository}",
        ):
            assert (
                read.decision(action, _arn(stack, "codeartifact", f"repository/{name}"))
                == "explicit deny"
            )
    assert not read.allows(
        "codeartifact:PublishPackageVersion",
        _arn(stack, "codeartifact", f"package/infiquetra/{repository}/pypi//x"),
    )


def _check_read_role(stack: Synthesized, repository: str | None) -> None:
    if repository is None:
        _check_no_codeartifact(stack)
    else:
        _check_codeartifact_read(stack, repository)

    read = stack.principal(READ_ROLE)
    family, path = _names(stack)
    target = _arn(stack, "cloudformation", f"stack/{family}/0a1b")
    exec_role = stack.output("WorkstationNonprodCfnExecRoleArn")
    for action in (
        "cloudformation:DescribeStacks",
        "cloudformation:DescribeStackEvents",
        "logs:FilterLogEvents",
        "logs:StartQuery",
        "cloudwatch:GetMetricData",
        "xray:GetTraceSummaries",
        "xray:BatchGetTraces",
    ):
        assert read.allows(action, target), action
    for action in (
        "cloudformation:CreateStack",
        "cloudformation:UpdateStack",
        "cloudformation:DeleteStack",
        "cloudformation:ContinueUpdateRollback",
        "cloudformation:CreateChangeSet",
        "cloudformation:ExecuteChangeSet",
        "iam:PassRole",
    ):
        assert (
            read.decision(action, target, cloudformation__RoleArn=exec_role)
            == "explicit deny"
        ), action
    for action in (
        "s3:PutObject",
        "dynamodb:PutItem",
        "secretsmanager:GetSecretValue",
        "lambda:UpdateFunctionCode",
        "lambda:InvokeFunction",
        "logs:DeleteLogGroup",
        "logs:PutLogEvents",
    ):
        assert not read.allows(action), action
    # Only campps-nonprod workstations read application data.
    for action in (
        "s3:GetObject",
        "dynamodb:GetItem",
        "dynamodb:Scan",
        "ssm:GetParameter",
    ):
        assert read.allows(action) == (stack.account == CAMPPS), action
    assert not read.allows("iam:GetRole")
    assert path


def _check_qa_verifier(caliber: Synthesized) -> None:
    qa = caliber.principal(QA_ROLE)
    evidence = f"arn:aws:s3:::infiquetra-qa-artifacts-{CALIBER}/run/1.png"
    for action in (
        "cloudformation:DescribeStacks",
        "logs:FilterLogEvents",
        "cloudwatch:GetMetricData",
        "xray:GetTraceSummaries",
        "lambda:GetFunctionConfiguration",
        "dynamodb:DescribeTable",
        "sqs:GetQueueAttributes",
        "states:DescribeExecution",
    ):
        assert qa.allows(action), action
    assert qa.allows("apigateway:GET", f"arn:aws:apigateway:{REGION}::/restapis/a")
    assert qa.allows("s3:GetObject", evidence)

    def upload(**context: str) -> str:
        return qa.decision("s3:PutObject", evidence, **context)

    creates = {"s3__ObjectCreationOperation": "true"}
    assert upload(**creates, **{"s3__if-none-match": "*"}) == "allow"
    assert upload(**creates) == "explicit deny"
    # A part of a multipart upload cannot carry the header; completing it must.
    assert upload(s3__ObjectCreationOperation="false") == "allow"

    # The bucket refuses the same overwrite from any principal.
    (policy,) = caliber.of_type("AWS::S3::BucketPolicy").values()
    statements = [
        {k: v for k, v in s.items() if k != "Principal"}
        for s in caliber.resolve(policy["PolicyDocument"])["Statement"]
        if s["Principal"] == {"AWS": "*"} and s["Effect"] == "Deny"
    ]
    plain = {"s3:ObjectCreationOperation": "true", "aws:SecureTransport": "true"}
    assert decide(statements, "s3:PutObject", evidence, plain) == "explicit deny"
    conditional = {**plain, "s3:if-none-match": "*"}
    assert decide(statements, "s3:PutObject", evidence, conditional) == "implicit deny"
    insecure = {**conditional, "aws:SecureTransport": "false"}
    assert decide(statements, "s3:PutObject", evidence, insecure) == "explicit deny"
    (bucket,) = caliber.of_type("AWS::S3::Bucket").values()
    assert all(bucket["PublicAccessBlockConfiguration"].values())
    assert bucket["VersioningConfiguration"] == {"Status": "Enabled"}

    for action in (
        "s3:DeleteObject",
        "s3:DeleteObjectVersion",
        "s3:PutBucketPolicy",
        "s3:PutLifecycleConfiguration",
        "dynamodb:GetItem",
        "dynamodb:Scan",
        "dynamodb:PutItem",
        "secretsmanager:GetSecretValue",
        "ssm:GetParameter",
        "sqs:ReceiveMessage",
        "lambda:InvokeFunction",
        "lambda:UpdateFunctionCode",
        "kms:Decrypt",
        "cloudformation:UpdateStack",
        "cloudformation:DeleteStack",
        "cloudformation:ExecuteChangeSet",
        "logs:DeleteLogGroup",
        "iam:GetRole",
    ):
        assert qa.decision(action, evidence) == "explicit deny", action
    for action in ("s3:GetObject", "s3:PutObject"):
        assert (
            qa.decision(action, "arn:aws:s3:::caliber-data/x", **creates)
            == "explicit deny"
        )


def _set_operator_statements(stack: Synthesized) -> Iterator[dict[str, Any]]:
    for r in stack.resources.values():
        properties = r["Properties"]
        for name in ("PolicyDocument", "AssumeRolePolicyDocument"):
            for statement in properties.get(name, {}).get("Statement", []):
                yield stack.resolve(statement)


def _check_set_operators(stack: Synthesized) -> None:
    """A ForAllValues match on a missing key would grant the whole statement."""

    seen_all = seen_tag_deny = 0
    for statement in _set_operator_statements(stack):
        condition = statement.get("Condition", {})
        for operator, block in condition.items():
            if operator.startswith("ForAllValues:"):
                for key, expected in block.items():
                    seen_all += 1
                    assert condition.get("Null", {}).get(key) == "false", key
                    action = _list(statement["Action"])[0]
                    resource = _list(statement["Resource"])[0]
                    match = {key: [_list(expected)[0]]}
                    assert _statement_applies(statement, action, resource, match)
                    assert not _statement_applies(statement, action, resource, {})
                    # The vacuous match is real once the Null partner is removed.
                    unpaired = {
                        **statement,
                        "Condition": {operator: block},
                    }
                    assert _statement_applies(unpaired, action, resource, {})
            if "aws:TagKeys" in block and statement["Effect"] == "Deny":
                seen_tag_deny += 1
                assert operator == "ForAnyValue:StringEqualsIgnoreCase"
    assert seen_all >= 1 and seen_tag_deny >= 2


# The calls `cdk deploy --method=direct` (CDK CLI 2.1144.0) makes with the workload
# synthesizer below, recorded against a local stand-in for the AWS endpoints.
def _direct_deployment_calls(
    account: str, stack_name: str, template_key: str, asset_key: str, exec_role: str
) -> list[tuple[str, str, dict[str, str]]]:
    bucket = f"arn:aws:s3:::cdk-hnb659fds-assets-{account}-{REGION}"
    stack = f"arn:aws:cloudformation:{REGION}:{account}:stack/{stack_name}/0a1b"
    role = {"cloudformation__RoleArn": exec_role}
    version = (
        f"arn:aws:ssm:{REGION}:{account}:parameter/cdk-bootstrap/hnb659fds/version"
    )
    return [
        ("s3:GetBucketLocation", bucket, {}),
        ("s3:GetEncryptionConfiguration", bucket, {}),
        ("s3:ListBucket", bucket, {"s3__prefix": template_key}),
        ("s3:ListBucket", bucket, {"s3__prefix": asset_key}),
        ("s3:PutObject", f"{bucket}/{template_key}", {}),
        ("s3:PutObject", f"{bucket}/{asset_key}", {}),
        ("ssm:GetParameter", version, {}),
        ("cloudformation:DescribeStacks", stack, {}),
        ("cloudformation:CreateStack", stack, role),
        ("cloudformation:UpdateStack", stack, role),
        ("cloudformation:DescribeStackEvents", stack, {}),
        ("cloudformation:GetTemplate", stack, {}),
        # CloudFormation makes these with the caller's permissions.
        ("s3:GetObject", f"{bucket}/{template_key}", {}),
        ("ssm:GetParameters", version, {}),
        (
            "iam:PassRole",
            exec_role,
            {"iam__PassedToService": "cloudformation.amazonaws.com"},
        ),
    ]


def _check_direct_workload(stack: Synthesized, directory: Path) -> None:
    """A workload synthesized as documented selects only the bounded pair."""

    family, path = _names(stack)
    deploy_role = stack.output("WorkstationNonprodDeployRoleArn")
    exec_role = stack.output("WorkstationNonprodCfnExecRoleArn")
    code = directory / "code"
    code.mkdir()
    (code / "index.py").write_text("def handler(event, context):\n    return event\n")
    app = App(outdir=str(directory / "out"), context=CDK_CONTEXT)
    workload = Stack(
        app,
        family,
        env=Environment(account=stack.account, region=REGION),
        synthesizer=DefaultStackSynthesizer(
            deploy_role_arn=deploy_role,
            file_asset_publishing_role_arn=deploy_role,
            image_asset_publishing_role_arn=deploy_role,
            lookup_role_arn=deploy_role,
            cloud_formation_execution_role=exec_role,
            bucket_prefix="workstation/",
        ),
    )
    lambda_.Function(
        workload,
        "Handler",
        runtime=lambda_.Runtime.PYTHON_3_13,
        handler="index.handler",
        code=lambda_.Code.from_asset(str(code)),
        role=iam.Role(
            workload,
            "HandlerRole",
            path=f"/{path}/",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            permissions_boundary=iam.ManagedPolicy.from_managed_policy_arn(
                workload, "Boundary", _boundary_arn(stack)
            ),
        ),
    )
    app.synth()

    manifest = (directory / "out/manifest.json").read_text()
    assets = (directory / f"out/{family}.assets.json").read_text()
    template = (directory / f"out/{family}.template.json").read_text()
    # No bootstrap role anywhere; the shared bucket and version are still used.
    roles = set(re.findall(r"arn:[^\"]*:role/[^\"]+", manifest + assets))
    assert roles == {deploy_role, exec_role}
    assert not re.search(r"cdk-hnb659fds-[a-z-]*role", manifest + assets + template)
    properties = json.loads(manifest)["artifacts"][family]["properties"]
    assert properties["assumeRoleArn"] == deploy_role
    assert properties["cloudFormationExecutionRoleArn"] == exec_role
    keys: dict[str, str] = {}
    for file in json.loads(assets)["files"].values():
        (destination,) = file["destinations"].values()
        assert destination["assumeRoleArn"] == deploy_role
        keys[destination["objectKey"].rsplit(".", 1)[1]] = destination["objectKey"]
    assert set(keys) == {"json", "zip"}

    deploy = stack.principal(DEPLOY_ROLE)
    calls = _direct_deployment_calls(
        stack.account, family, keys["json"], keys["zip"], exec_role
    )
    for action, resource, context in calls:
        assert deploy.allows(action, resource, **context), action
    # Keys that pipelines read, and a bucket squatted by another account.
    bucket = f"arn:aws:s3:::cdk-hnb659fds-assets-{stack.account}-{REGION}"
    assert not deploy.allows("s3:PutObject", f"{bucket}/{keys['json'].split('/')[1]}")
    assert not deploy.allows("s3:ListBucket", bucket)
    assert not deploy.allows(
        "s3:PutObject", f"{bucket}/{keys['json']}", aws__ResourceAccount=PRODUCTION
    )
    assert not deploy.allows("s3:DeleteObject", f"{bucket}/{keys['json']}")
    # campps-nonprod operators may read workload parameters; Caliber may not.
    for name, account in (("campps", CAMPPS), ("caliber", CALIBER)):
        parameter = _arn(stack, "ssm", f"parameter/{name}/secret")
        assert deploy.allows("ssm:GetParameter", parameter) == (
            stack.account == account == CAMPPS
        ), name

    # CloudFormation then creates the template's role with the execution role.
    (role,) = [
        r["Properties"]
        for r in json.loads(template)["Resources"].values()
        if r["Type"] == "AWS::IAM::Role"
    ]
    assert stack.principal(EXEC_ROLE).allows(
        "iam:CreateRole",
        _role_arn(stack, f"{role['Path'].strip('/')}/{family}-HandlerRole-1"),
        iam__PermissionsBoundary=role["PermissionsBoundary"],
    )


def test_effective_deploy_cfn_role_arn_read_codeartifact_and_verifier_policies(
    run: IsolatedRun, tmp_path: Path
) -> None:
    for name, repository in ((CAMPPS_STACK, "campps"), (CALIBER_STACK, None)):
        stack = run.stacks[name]
        _check_direct_stack_operations(stack)
        _check_role_passing(stack)
        _check_exec_role_trust(stack)
        _check_role_creation_is_bounded(stack)
        _check_policy_attachment(stack)
        _check_exec_role_cannot_touch_guardrails(stack)
        _check_representative_deployment(stack)
        _check_workload_roles_are_contained(stack)
        _check_identity_and_audit_denies(stack)
        _check_read_role(stack, repository)
        _check_set_operators(stack)
        directory = tmp_path / stack.account
        directory.mkdir()
        _check_direct_workload(stack, directory)
    _check_qa_verifier(run.stacks[CALIBER_STACK])


def test_identity_stacks_inside_an_approved_family_are_protected(
    run: IsolatedRun,
) -> None:
    _check_protected_stacks(run.stacks[CAMPPS_STACK], CAMPPS_PROTECTED)
    _check_protected_stacks(run.stacks[CALIBER_STACK], [CALIBER_STACK])


@pytest.mark.parametrize(
    ("stack_name", "name"),
    [
        (CAMPPS_STACK, "campps-registration-nonprod"),
        (CAMPPS_STACK, "campps-platform-nonprod-event-bus"),
        (CAMPPS_STACK, "campps-platform-nonprod-api"),
        # A region inside a stack name does not change where the stack lives.
        (CALIBER_STACK, "caliber-nonprod-us-east-1"),
        (CALIBER_STACK, "caliber-nonprod-us-west-2"),
    ],
)
def test_lowercase_stack_families_deploy_only_in_us_east_1(
    run: IsolatedRun, stack_name: str, name: str
) -> None:
    stack = run.stacks[stack_name]
    deploy = stack.principal(DEPLOY_ROLE)
    exec_role = stack.output("WorkstationNonprodCfnExecRoleArn")
    resource = _arn(stack, "cloudformation", f"stack/{name}/0a1b")
    elsewhere = (
        resource.replace(f":{REGION}:", ":us-west-2:"),
        resource.replace(stack.account, PRODUCTION),
    )
    for operation in (
        "CreateStack",
        "UpdateStack",
        "DeleteStack",
        "ContinueUpdateRollback",
    ):
        action = f"cloudformation:{operation}"
        assert deploy.allows(action, resource, cloudformation__RoleArn=exec_role)
        assert not deploy.allows(action, resource), operation
        for other in elsewhere:
            assert not deploy.allows(action, other, cloudformation__RoleArn=exec_role)

    table = _arn(stack, "dynamodb", f"table/{LEASE_TABLE_NAME}")
    key = f"{stack.account}:{REGION}:{name}"
    for action in ("GetItem", "PutItem", "UpdateItem", "DeleteItem"):
        assert deploy.allows(f"dynamodb:{action}", table, dynamodb__LeadingKeys=[key])
        for other in (
            f"{stack.account}:us-west-2:{name}",
            f"{PRODUCTION}:{REGION}:{name}",
        ):
            assert not deploy.allows(
                f"dynamodb:{action}", table, dynamodb__LeadingKeys=[key, other]
            )


@pytest.mark.parametrize(
    "name",
    [
        "other-stack",
        "camPPs-bad",
        "cALIBER-bad",
        "camppsother",
        "caliberother",
        "CDKToolkit",
        "the other account",
    ],
)
def test_deploy_role_refuses_unrelated_stack_names(
    either: Synthesized, name: str
) -> None:
    if name == "the other account":
        name = (
            "caliber-nonprod-us-east-1"
            if either.account == CAMPPS
            else "campps-registration-nonprod"
        )
    deploy = either.principal(DEPLOY_ROLE)
    exec_role = either.output("WorkstationNonprodCfnExecRoleArn")
    resource = _arn(either, "cloudformation", f"stack/{name}/0a1b")
    for operation in ("CreateStack", "UpdateStack", "DeleteStack"):
        assert not deploy.allows(
            f"cloudformation:{operation}", resource, cloudformation__RoleArn=exec_role
        )
    table = _arn(either, "dynamodb", f"table/{LEASE_TABLE_NAME}")
    assert not deploy.allows(
        "dynamodb:PutItem",
        table,
        dynamodb__LeadingKeys=[f"{either.account}:{REGION}:{name}"],
    )


def test_campps_keeps_its_scoped_codeartifact_repository(campps: Synthesized) -> None:
    assert CAMPPS_NONPROD.codeartifact_repository == "campps"
    _check_codeartifact_read(campps, "campps")


def test_caliber_target_has_no_codeartifact_repository() -> None:
    assert CALIBER_NONPROD.codeartifact_repository is None


@pytest.mark.parametrize("repository", ["", "   ", "\t\n"])
def test_target_rejects_a_blank_codeartifact_repository(repository: str) -> None:
    with pytest.raises(ValueError):
        replace(CALIBER_NONPROD, codeartifact_repository=repository)


@pytest.mark.parametrize("repository", [None, "caliber"])
def test_target_accepts_no_repository_or_a_named_one(repository: str | None) -> None:
    target: NonprodTarget = replace(CALIBER_NONPROD, codeartifact_repository=repository)
    assert target.codeartifact_repository == repository


def test_caliber_policies_allow_no_codeartifact_access(caliber: Synthesized) -> None:
    documents = [
        *(
            document
            for role in (READ_ROLE, DEPLOY_ROLE, EXEC_ROLE, QA_ROLE)
            for document in caliber.policy_documents(role)
        ),
        *caliber.managed_policies().values(),
    ]
    allowed = [
        action
        for document in documents
        for statement in document["Statement"]
        if statement["Effect"] == "Allow"
        for action in _list(statement["Action"])
        if action.lower().startswith("codeartifact:")
        or _wildcard(action.lower(), "sts:getservicebearertoken")
    ]
    assert allowed == []


@pytest.mark.parametrize(
    "role_name", [READ_ROLE, DEPLOY_ROLE, EXEC_ROLE, "bounded workload role"]
)
def test_caliber_explicitly_denies_codeartifact(
    caliber: Synthesized, role_name: str
) -> None:
    if role_name == "bounded workload role":
        # Allows itself everything, so only the boundary can refuse.
        principal = caliber.workload_principal()
    else:
        # Without any boundary: the role's own policy must carry the deny.
        role = caliber.principal(role_name)
        principal = Principal(role.arn, caliber.account, role.identity)
    for action, resource in _codeartifact_requests(caliber):
        assert principal.decision(action, resource) == "explicit deny", (
            action,
            resource,
        )


def test_caliber_iam_stays_inside_the_workload_path(caliber: Synthesized) -> None:
    """The root-path caliber-platform-delivery role is out of reach."""

    boundary = _boundary_arn(caliber)
    (statement,) = [
        statement
        for document in caliber.managed_policies().values()
        for statement in document["Statement"]
        if statement.get("Sid") == "DenyIamOutsideWorkloadPath"
    ]
    principals = [
        caliber.principal(DEPLOY_ROLE),
        caliber.principal(EXEC_ROLE),
        caliber.workload_principal(),
    ]
    for name in (
        "caliber-platform-delivery",
        "caliber-nonprod-x/Worker",
        "workstation/caliber-nonprod/Worker",
    ):
        resource = _role_arn(caliber, name)
        for action in (
            "iam:CreateRole",
            "iam:DeleteRole",
            "iam:PutRolePolicy",
            "iam:AttachRolePolicy",
            "iam:UpdateAssumeRolePolicy",
            "iam:PassRole",
        ):
            assert decide([statement], action, resource, {}) == "explicit deny"
            for principal in principals:
                assert (
                    principal.decision(
                        action,
                        resource,
                        iam__PermissionsBoundary=boundary,
                        iam__PassedToService="lambda.amazonaws.com",
                    )
                    == "explicit deny"
                ), (principal.arn, action, resource)


def test_deployments_cannot_reach_qa_mail_or_the_seeder(campps: Synthesized) -> None:
    topic = "campps-qa-mail-events"
    log_group = "log-group:/aws/lambda/campps-qa-mail-reader"
    for principal in (campps.principal(EXEC_ROLE), campps.workload_principal()):
        for action, resource in (
            ("lambda:UpdateFunctionCode", "lambda|function:campps-qa-mail-reader"),
            ("lambda:InvokeFunction", "lambda|function:campps-qa-mail-reader"),
            ("lambda:InvokeFunction", "lambda|function:hermod-qa-cognito-seeder"),
            ("sqs:ReceiveMessage", "sqs|campps-qa-mail-events"),
            ("sqs:SetQueueAttributes", "sqs|campps-qa-mail-events-dlq"),
            ("sns:Subscribe", f"sns|{topic}"),
            ("sns:DeleteTopic", f"sns|{topic}"),
            ("sns:SetTopicAttributes", f"sns|{topic}"),
            ("sns:Publish", f"sns|{topic}"),
            ("sns:Unsubscribe", f"sns|{topic}:example-subscription"),
            ("logs:DeleteLogGroup", f"logs|{log_group}"),
            ("logs:DeleteLogGroup", f"logs|{log_group}:*"),
            ("logs:PutRetentionPolicy", f"logs|{log_group}:*"),
            ("logs:CreateLogStream", f"logs|{log_group}:log-stream:example"),
            ("logs:PutLogEvents", f"logs|{log_group}:log-stream:example"),
        ):
            arn = _arn(campps, *resource.split("|"))
            assert principal.decision(action, arn) == "explicit deny", arn


def test_deploy_role_uses_only_lease_rows_for_its_own_stacks(
    either: Synthesized,
) -> None:
    deploy = either.principal(DEPLOY_ROLE)
    table = _arn(either, "dynamodb", f"table/{LEASE_TABLE_NAME}")
    key = f"{either.account}:{REGION}:{_names(either)[0]}"
    for action in ("GetItem", "PutItem", "UpdateItem", "DeleteItem"):
        assert deploy.allows(f"dynamodb:{action}", table, dynamodb__LeadingKeys=[key])
        assert not deploy.allows(f"dynamodb:{action}", table)
        for other in (f"{PRODUCTION}:{REGION}:CamppsSample", f"{key[:13]}Other"):
            assert not deploy.allows(
                f"dynamodb:{action}", table, dynamodb__LeadingKeys=[key, other]
            )
    for action in ("Scan", "BatchWriteItem", "DeleteTable", "UpdateTimeToLive"):
        assert not deploy.allows(
            f"dynamodb:{action}", table, dynamodb__LeadingKeys=[key]
        )
    (properties,) = either.of_type("AWS::DynamoDB::Table").values()
    assert properties["TableName"] == lease_tool.TABLE_NAME == LEASE_TABLE_NAME
    assert properties["KeySchema"] == [
        {"AttributeName": "stack_key", "KeyType": "HASH"}
    ]
    assert properties["TimeToLiveSpecification"] == {
        "AttributeName": "expires_at_epoch",
        "Enabled": True,
    }


def _data_requests(stack: Synthesized, name: str) -> list[tuple[str, str]]:
    return [
        ("dynamodb:Scan", _arn(stack, "dynamodb", f"table/{name}")),
        ("dynamodb:PutItem", _arn(stack, "dynamodb", f"table/{name}")),
        ("dynamodb:DeleteItem", _arn(stack, "dynamodb", f"table/{name}")),
        ("lambda:InvokeFunction", _arn(stack, "lambda", f"function:{name}")),
        ("sqs:SendMessage", _arn(stack, "sqs", name)),
    ]


def test_campps_operators_read_and_change_workload_data(campps: Synthesized) -> None:
    read = campps.principal(READ_ROLE)
    deploy = campps.principal(DEPLOY_ROLE)
    table = _arn(campps, "dynamodb", "table/campps-identity-access-nonprod")
    assert read.allows("dynamodb:Scan", table)
    assert not read.allows("dynamodb:PutItem", table)
    for action, resource in _data_requests(campps, "campps-sample-nonprod"):
        assert deploy.allows(action, resource), action
    for action, resource in _data_requests(campps, "other-team-nonprod"):
        assert not deploy.allows(action, resource), action

    # Customer-managed keys work only as part of a data service call.
    key = _arn(campps, "kms", "key/abc")
    via_table = {"kms__ViaService": f"dynamodb.{REGION}.amazonaws.com"}
    for principal in (read, deploy):
        assert principal.allows("kms:Decrypt", key, **via_table)
        assert not principal.allows("kms:Decrypt", key)
    assert not read.allows("kms:Encrypt", key, **via_table)


@pytest.mark.parametrize(
    "bucket",
    [
        "campps-nonprod-management-managementevidence1",
        "campps-identity-access-nonp-invokeevidence1",
        "campps-coppa-consent-nonp-exportretrievalauditbuck-1",
    ],
)
def test_campps_operators_cannot_change_audit_evidence(
    campps: Synthesized, bucket: str
) -> None:
    deploy = campps.principal(DEPLOY_ROLE)
    log = f"arn:aws:s3:::{bucket}/AWSLogs/1.json.gz"
    assert deploy.allows("s3:GetObject", log)
    for action in ("s3:PutObject", "s3:DeleteObject"):
        assert not deploy.allows(action, log), action
    assert not deploy.allows(
        "logs:PutLogEvents", _arn(campps, "logs", "log-group:campps-audit")
    )


def test_campps_operators_cannot_change_guardrail_data(campps: Synthesized) -> None:
    deploy = campps.principal(DEPLOY_ROLE)
    mail = _arn(campps, "lambda", f"function:{QA_MAIL_READER_FUNCTION_NAME}")
    assert deploy.decision("lambda:InvokeFunction", mail) == "explicit deny"
    table = _arn(campps, "dynamodb", "table/campps-sample-nonprod")
    tagged = {f"aws__ResourceTag/{GUARDRAIL_TAG_KEY}": "true"}
    assert deploy.decision("dynamodb:PutItem", table, **tagged) == "explicit deny"
    assert not deploy.allows(
        "dynamodb:Scan", _arn(campps, "dynamodb", f"table/{LEASE_TABLE_NAME}")
    )


def test_caliber_operators_read_and_change_no_workload_data(
    caliber: Synthesized,
) -> None:
    for role_name in (READ_ROLE, DEPLOY_ROLE):
        principal = caliber.principal(role_name)
        for action, resource in _data_requests(caliber, "caliber-sample-nonprod"):
            assert not principal.allows(action, resource), (role_name, action)


def test_policies_fit_iam_size_limits(either: Synthesized) -> None:
    def size(document: Any) -> int:
        return len(json.dumps(document, separators=(",", ":")))

    # Exactly one managed policy: CDK did not spill a role policy into another.
    ((arn, boundary),) = either.managed_policies().items()
    assert arn == _boundary_arn(either)
    assert size(boundary) <= 6144
    for role in either.of_type("AWS::IAM::Role").values():
        inline = sum(map(size, either.policy_documents(role["RoleName"])))
        assert 0 < inline <= 10240, role["RoleName"]
        assert size(either.resolve(role["AssumeRolePolicyDocument"])) <= 2048


# Deploy lease ------------------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.time = 1_800_000_000.0

    def __call__(self) -> float:
        return self.time


def client_error(code: str, message: str = "") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "Operation")


class FakeDynamoDB:
    """Evaluates the tool's conditions; checks each request against the API model."""

    # Only botocore's packaged models: a client would also read the user's files.
    model = ServiceModel(
        Loader(
            extra_search_paths=[Loader.BUILTIN_DATA_PATH],
            include_default_search_paths=False,
        ).load_service_model("dynamodb", "service-2")
    )

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.outage: Exception | None = None

    def _begin(self, operation: str, request: dict[str, Any]) -> str:
        shape = self.model.operation_model(operation).input_shape
        assert shape is not None
        report = ParamValidator().validate(request, shape)
        assert not report.has_errors(), report.generate_report()
        assert request["TableName"] == "infiquetra-nonprod-deploy-leases"
        key = str((request.get("Item") or request["Key"])["stack_key"]["S"])
        self.calls.append((operation, key))
        if self.outage:
            raise self.outage
        condition = request.get("ConditionExpression")
        if condition and not self._holds(condition, key, request):
            raise client_error("ConditionalCheckFailedException")
        return key

    def _holds(self, condition: str, key: str, request: dict[str, Any]) -> bool:
        row = self.rows.get(key, {})
        values = request["ExpressionAttributeValues"]

        def number(attribute: dict[str, str]) -> int:
            return int(attribute["N"])

        if condition == "lease_id = :mine":
            return bool(row.get("lease_id") == values[":mine"])
        assert condition == "attribute_not_exists(stack_key) OR expires_at_epoch < :now"
        return not row or number(row["expires_at_epoch"]) < number(values[":now"])

    def put_item(self, **request: Any) -> None:
        self.rows[self._begin("PutItem", request)] = dict(request["Item"])

    def update_item(self, **request: Any) -> None:
        key = self._begin("UpdateItem", request)
        assert request["UpdateExpression"] == (
            "SET #status = :status, expires_at_epoch = :expires"
        )
        assert request["ExpressionAttributeNames"] == {"#status": "status"}
        values = request["ExpressionAttributeValues"]
        self.rows[key]["status"] = values[":status"]
        self.rows[key]["expires_at_epoch"] = values[":expires"]

    def delete_item(self, **request: Any) -> None:
        del self.rows[self._begin("DeleteItem", request)]

    def get_item(self, **request: Any) -> dict[str, Any]:
        assert request["ConsistentRead"] is True
        row = self.rows.get(self._begin("GetItem", request))
        return {"Item": row} if row else {}


class FakeCloudFormation:
    """DescribeStacks with the errors and response fields AWS returns."""

    def __init__(self, account: str = CAMPPS) -> None:
        self.account = account
        self.status: dict[str, str | Exception] = {}
        self.probes: list[str] = []
        self.on_probe: Callable[[str], None] = lambda _: None

    def describe_stacks(self, *, StackName: str) -> dict[str, Any]:  # noqa: N803
        self.probes.append(StackName)
        self.on_probe(StackName)
        status = self.status.get(StackName)
        if status is None:
            raise client_error(
                "ValidationError", f"Stack with id {StackName} does not exist"
            )
        if isinstance(status, Exception):
            raise status
        arn = f"arn:aws:cloudformation:{REGION}:{self.account}:stack/{StackName}/0a1b"
        return {"Stacks": [{"StackId": arn, "StackStatus": status}]}


@dataclass
class FakeChild:
    """A deploy command that runs for ``duration`` seconds of the fake clock."""

    clock: FakeClock
    duration: float = 5
    exit_code: int = 0
    ignores_sigterm: bool = False
    on_tick: Callable[[], None] = lambda: None
    events: list[str] = field(default_factory=list)
    stopped: int | None = None

    def __post_init__(self) -> None:
        self.ends_at = self.clock() + self.duration

    def wait(self, timeout: float) -> int | None:
        if self.stopped is None and self.clock() >= self.ends_at:
            self.stopped = self.exit_code
        if self.stopped is None:
            self.clock.time += timeout
            self.on_tick()
        return self.stopped

    def terminate(self) -> None:
        self.events.append("SIGTERM")
        if not self.ignores_sigterm and self.stopped is None:
            self.stopped = -signal.SIGTERM

    def kill(self) -> None:
        self.events.append("SIGKILL")
        if self.stopped is None:
            self.stopped = -signal.SIGKILL


class Bench:
    """One account's lease table and stacks, shared by any number of holders."""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.dynamodb = FakeDynamoDB()
        self.cloudformation = FakeCloudFormation()
        self.launches: list[list[str]] = []
        self.messages: list[str] = []
        self.child_options: dict[str, Any] = {}
        self.children: list[FakeChild] = []
        self.holders = 0

    def launch(self, command: Sequence[str]) -> FakeChild:
        self.launches.append(list(command))
        self.children.append(FakeChild(self.clock, **self.child_options))
        return self.children[-1]

    def lease(
        self, *stacks: str, cn: str = "dev-1.infiquetra.com"
    ) -> lease_tool.DeployLease:
        self.holders += 1
        return lease_tool.DeployLease(
            store=lease_tool.LeaseStore(self.dynamodb, self.clock),
            stack_idle_checker=lambda target: lease_tool.stack_status(
                self.cloudformation, target
            ),
            launch=self.launch,
            now=self.clock,
            targets=lease_tool.resolve_targets(
                CAMPPS, REGION, stacks or ("CamppsA",), None
            ),
            holder_cn=cn,
            lease_id=f"{cn}:host:{self.holders}:id",
            interruption=lease_tool.Interruption(),
            report=self.messages.append,
        )

    def row(self, stack: str = "CamppsA") -> dict[str, Any] | None:
        return self.dynamodb.rows.get(f"{CAMPPS}:{REGION}:{stack}")

    def status(self, stack: str = "CamppsA") -> str | None:
        row = self.row(stack)
        return row["status"]["S"] if row else None

    def refused(self, lease: lease_tool.DeployLease) -> lease_tool.LeaseError:
        before = len(self.launches)
        with pytest.raises(lease_tool.LeaseError) as caught:
            lease.run(["deploy"])
        assert len(self.launches) == before
        return caught.value


@pytest.fixture
def bench() -> Bench:
    return Bench()


def _check_target_derivation() -> None:
    targets = lease_tool.resolve_targets(
        CAMPPS, REGION, ["CamppsB", "CAMPPSA", "CamppsB"], None
    )
    assert [t.key for t in targets] == [
        f"{CAMPPS}:{REGION}:CAMPPSA",
        f"{CAMPPS}:{REGION}:CamppsB",
    ]
    (caliber,) = lease_tool.resolve_targets(CALIBER, REGION, ["CaliberA"], CALIBER)
    assert caliber.key == f"{CALIBER}:{REGION}:CaliberA"
    for account, region, stacks, expected in (
        (CAMPPS, REGION, ["CaliberA"], CALIBER),
        (CAMPPS, REGION, ["CamppsA", "Other"], CALIBER),
        (CAMPPS, REGION, ["CamppsA:x"], CALIBER),
        (CAMPPS, REGION, [], CALIBER),
        (CAMPPS, "us-west-2", ["CamppsA"], CALIBER),
        (CALIBER, REGION, ["CamppsA"], CALIBER),
        (CALIBER, REGION, ["CaliberA"], None),
        (CALIBER, REGION, ["CaliberA"], "222233334444"),
        ("", REGION, ["CaliberA"], ""),
        *((a, REGION, ["CaliberA"], a) for a in (STAGING, PRODUCTION, MANAGEMENT)),
    ):
        with pytest.raises(lease_tool.TargetError):
            lease_tool.resolve_targets(account, region, stacks, expected)


def _check_first_create_and_order(bench: Bench) -> None:
    """Every stack is reserved, then every stack is probed, then all go ACTIVE."""

    seen: list[tuple[str, str | None, str | None]] = []
    bench.cloudformation.on_probe = lambda stack: seen.append(
        (stack, bench.status("CamppsA"), bench.status("CamppsB"))
    )
    at_launch: list[str | None] = []
    bench.child_options = {
        "on_tick": lambda: at_launch.append(bench.status("CamppsA")),
        "duration": 1,
    }
    assert bench.lease("CamppsB", "CamppsA").run(["deploy"]) == 0
    assert seen[:2] == [
        ("CamppsA", "CHECKING", "CHECKING"),
        ("CamppsB", "CHECKING", "CHECKING"),
    ]
    assert set(at_launch) == {"ACTIVE"}
    puts = [key for operation, key in bench.dynamodb.calls if operation == "PutItem"]
    assert puts == [f"{CAMPPS}:{REGION}:CamppsA", f"{CAMPPS}:{REGION}:CamppsB"]
    assert len(bench.launches) == 1
    assert bench.dynamodb.rows == {}


def _check_contention(bench: Bench) -> None:
    """Same host or another host: the holder's CN and expiry are reported."""

    holder = bench.lease("CamppsB", cn="dev-3.infiquetra.com")
    holder._acquire()
    expires = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(bench.clock.time) + 900)
    )
    for cn in ("dev-3.infiquetra.com", "jeff-mac-studio.infiquetra.com"):
        bench.clock.time += 60
        error = bench.refused(bench.lease("CamppsC", "CamppsB", "CamppsA", cn=cn))
        assert error.exit_code == lease_tool.EXIT_CONTENTION
        assert "dev-3.infiquetra.com" in str(error) and expires in str(error)
        # The partial reservation is rolled back; the holder's row is untouched.
        assert set(bench.dynamodb.rows) == {f"{CAMPPS}:{REGION}:CamppsB"}
        assert bench.status("CamppsB") == "ACTIVE"
    assert not [key for _, key in bench.dynamodb.calls if key.endswith("CamppsC")]


def _check_probe_refusals() -> None:
    """Only exact idle states and AWS's exact missing-stack error may launch."""

    missing = "Stack with id {} does not exist"
    refusals: list[str | Exception] = [
        "CREATE_IN_PROGRESS",
        "UPDATE_IN_PROGRESS",
        "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS",
        "DELETE_IN_PROGRESS",
        "REVIEW_IN_PROGRESS",
        "UPDATE_ROLLBACK_FAILED",
        "DELETE_FAILED",
        "SOMETHING_NEW",
        client_error("ValidationError", "1 validation error detected"),
        client_error("ValidationError", missing.format("CamppsOther")),
        client_error("ValidationError", missing.format("CamppsA") + "?"),
        client_error("AccessDenied", missing.format("CamppsA")),
        client_error("Throttling", "Rate exceeded"),
        ConnectionError("network"),
    ]
    for status in refusals:
        bench = Bench()
        bench.cloudformation.status["CamppsA"] = status
        assert bench.refused(bench.lease()).exit_code == lease_tool.EXIT_REFUSED
        assert bench.dynamodb.rows == {}, status
    for idle in sorted(lease_tool.IDLE_STATUSES - {"StackNotFound"}):
        bench = Bench()
        bench.cloudformation.status["CamppsA"] = idle
        assert bench.lease().run(["deploy"]) == 0
        assert len(bench.launches) == 1
    assert {
        "CREATE_COMPLETE",
        "UPDATE_COMPLETE",
        "UPDATE_ROLLBACK_COMPLETE",
        "ROLLBACK_COMPLETE",
        "IMPORT_COMPLETE",
        "StackNotFound",
    } == lease_tool.IDLE_STATUSES


def _check_store_outage() -> None:
    bench = Bench()
    bench.dynamodb.outage = ConnectionError("store unreachable")
    assert bench.refused(bench.lease()).exit_code == lease_tool.EXIT_REFUSED
    assert bench.cloudformation.probes == []


def _check_missing_or_expired_row_does_not_mean_idle() -> None:
    """The row can be gone while AWS is still updating the stack."""

    for leftover in ("deleted by TTL", "expired"):
        bench = Bench()
        interrupted = bench.lease(cn="dev-2.infiquetra.com")
        interrupted._acquire()
        if leftover == "deleted by TTL":
            bench.dynamodb.rows.clear()
        else:
            bench.clock.time += 901
        bench.cloudformation.status["CamppsA"] = "UPDATE_IN_PROGRESS"
        error = bench.refused(bench.lease())
        assert "UPDATE_IN_PROGRESS" in str(error)
        assert bench.launches == []
        bench.cloudformation.status["CamppsA"] = "UPDATE_COMPLETE"
        assert bench.lease().run(["deploy"]) == 0
        assert len(bench.launches) == 1


def _check_lost_renewal() -> None:
    """Another holder's lease stops our command at the next renewal."""

    bench = Bench()
    thief = "dev-6.infiquetra.com:host:9:id"

    def reacquired() -> None:
        row = bench.row()
        assert row is not None
        row["lease_id"] = {"S": thief}

    bench.child_options = {"duration": 10_000, "on_tick": reacquired}
    started = bench.clock.time
    with pytest.raises(lease_tool.LeaseLostError):
        bench.lease().run(["deploy"])
    (child,) = bench.children
    assert child.events == ["SIGTERM", "SIGKILL"]
    assert bench.clock.time - started <= lease_tool.HEARTBEAT_SECONDS + 1
    # The stale holder's release leaves the new lease alone.
    row = bench.row()
    assert row is not None and row["lease_id"] == {"S": thief}
    assert row["status"] == {"S": "ACTIVE"}


def _check_interruption(signum: signal.Signals) -> None:
    for remote, left in (("UPDATE_COMPLETE", None), ("UPDATE_IN_PROGRESS", "ABORTING")):
        bench = Bench()
        lease = bench.lease(cn="dev-4.infiquetra.com")

        def interrupt(
            lease: lease_tool.DeployLease = lease,
            bench: Bench = bench,
            remote: str = remote,
        ) -> None:
            lease.interruption(signum, None)
            bench.cloudformation.status["CamppsA"] = remote

        bench.child_options = {
            "duration": 600,
            "on_tick": interrupt,
            "ignores_sigterm": True,
        }
        assert lease.run(["deploy"]) == 128 + signum
        assert bench.children[0].events == ["SIGTERM", "SIGKILL"]
        assert bench.children[0].stopped == -signal.SIGKILL
        assert bench.status() == left
        if left:
            contender = bench.refused(bench.lease())
            assert contender.exit_code == lease_tool.EXIT_CONTENTION
            assert "ABORTING lease held by dev-4.infiquetra.com" in str(contender)
            # Expiry alone is not enough, and then an idle stack is.
            bench.clock.time += 901
            bench.refused(bench.lease())
            bench.cloudformation.status["CamppsA"] = "UPDATE_ROLLBACK_COMPLETE"
            bench.child_options = {}
            assert bench.lease().run(["deploy"]) == 0


def test_nonprod_deploy_lease_two_phase_idle_gate_deleted_ttl_and_interruption() -> (
    None
):
    _check_target_derivation()
    _check_first_create_and_order(Bench())
    _check_contention(Bench())
    _check_probe_refusals()
    _check_store_outage()
    _check_missing_or_expired_row_does_not_mean_idle()
    _check_lost_renewal()
    _check_interruption(signal.SIGINT)
    _check_interruption(signal.SIGTERM)


def test_stale_release_and_abort_do_not_change_a_newer_lease(bench: Bench) -> None:
    stale, current = bench.lease(), bench.lease(cn="dev-2.infiquetra.com")
    (target,) = stale.targets
    stale._acquire()
    bench.clock.time += 901
    current._acquire()
    before = dict(bench.row() or {})
    assert stale.store.release(target, stale.lease_id) is False
    assert stale.store.set_status(target, stale.lease_id, "ABORTING") is False
    assert bench.row() == before
    assert current.store.release(target, current.lease_id) is True
    assert bench.row() is None


def test_long_deployment_keeps_its_lease_through_a_brief_store_outage(
    bench: Bench,
) -> None:
    started = bench.clock.time

    def tick() -> None:
        elapsed = bench.clock.time - started
        down = 300 <= elapsed < 500
        bench.dynamodb.outage = ConnectionError("down") if down else None
        row = bench.row()
        assert row is not None
        assert int(row["expires_at_epoch"]["N"]) > bench.clock.time

    bench.child_options = {"duration": 3600, "on_tick": tick}
    assert bench.lease().run(["deploy"]) == 0
    assert bench.children[0].events == []
    assert bench.dynamodb.rows == {}


def test_deployment_stops_before_an_unrenewable_lease_expires(bench: Bench) -> None:
    lease = bench.lease()

    def tick() -> None:
        bench.dynamodb.outage = ConnectionError("down")

    bench.child_options = {"duration": 10_000, "on_tick": tick, "ignores_sigterm": True}
    with pytest.raises(lease_tool.LeaseLostError):
        lease.run(["deploy"])
    row = bench.row()
    assert row is not None
    assert bench.children[0].stopped == -signal.SIGKILL
    assert bench.clock.time < int(row["expires_at_epoch"]["N"])


def test_interruption_before_launch_runs_nothing(bench: Bench) -> None:
    lease = bench.lease("CamppsA", "CamppsB")
    bench.cloudformation.on_probe = lambda _: lease.interruption(signal.SIGTERM, None)
    assert bench.refused(lease).exit_code == 128 + signal.SIGTERM
    assert bench.dynamodb.rows == {}


def test_lease_lost_between_check_and_activation_runs_nothing(bench: Bench) -> None:
    bench.cloudformation.on_probe = lambda _: bench.dynamodb.rows.clear()
    assert bench.refused(bench.lease()).exit_code == lease_tool.EXIT_LEASE_LOST


def test_retried_reservation_recognizes_its_own_row(bench: Bench) -> None:
    lease = bench.lease()
    (target,) = lease.targets
    lease.store.reserve(target, lease.lease_id, lease.holder_cn)
    lease.store.reserve(target, lease.lease_id, lease.holder_cn)
    with pytest.raises(lease_tool.ContentionError):
        lease.store.reserve(target, "someone-else", lease.holder_cn)


def test_failed_reservation_reply_does_not_leave_a_row(bench: Bench) -> None:
    """The write landed but its reply was lost, so the row must still be removed."""

    lease = bench.lease()
    original = bench.dynamodb.put_item

    def put_item(**request: Any) -> None:
        original(**request)
        raise ConnectionError("reply lost")

    bench.dynamodb.put_item = put_item  # type: ignore[method-assign]
    assert bench.refused(lease).exit_code == lease_tool.EXIT_REFUSED
    assert bench.dynamodb.rows == {}


def test_command_failures_keep_their_exit_code_and_probe_before_release(
    bench: Bench,
) -> None:
    def tick() -> None:
        bench.cloudformation.status["CamppsA"] = "UPDATE_IN_PROGRESS"

    bench.child_options = {"exit_code": 3, "on_tick": tick}
    assert bench.lease().run(["deploy"]) == 3
    assert bench.status() == "ABORTING"

    other = Bench()

    def launch(_: Sequence[str]) -> FakeChild:
        raise FileNotFoundError("no such command")

    lease = other.lease()
    lease.launch = launch
    assert lease.run(["missing"]) == lease_tool.EXIT_CANNOT_RUN
    assert other.dynamodb.rows == {}


def test_credentials_for_another_account_are_refused(bench: Bench) -> None:
    bench.cloudformation.account = CALIBER
    bench.cloudformation.status["CamppsA"] = "CREATE_COMPLETE"
    assert bench.refused(bench.lease()).exit_code == lease_tool.EXIT_BAD_TARGET


@pytest.mark.parametrize(
    ("command", "accepted"),
    [
        ("npx cdk deploy --method=direct --exclusively CamppsA CamppsB", True),
        ("python tools/locked_cdk.py deploy -e CamppsA CamppsB", True),
        ("aws cloudformation x --stack-name=CamppsA --other CamppsB", True),
        ("deploy CamppsA CamppsB --region us-east-1", True),
        ("deploy CamppsA CamppsB --region us-west-2", False),
        ("deploy CamppsA CamppsB --region=us-west-2", False),
        ("deploy CamppsA", False),
        ("deploy CamppsA CamppsB CamppsC", False),
        ("deploy CamppsA CamppsB CaliberA", False),
        ("cdk deploy CamppsA CamppsB", False),
        ("cdk deploy -e --all CamppsA CamppsB", False),
        ("cdk deploy -e CamppsA CamppsB Campps*", False),
        ("cdk deploy -e CamppsA CamppsB --profile prod", False),
        ("cdk deploy -e CamppsA CamppsB --profile=prod", False),
        ("", False),
    ],
)
def test_command_must_name_exactly_the_leased_stacks(
    command: str, accepted: bool
) -> None:
    targets = lease_tool.resolve_targets(CAMPPS, REGION, ["CamppsA", "CamppsB"], None)
    if accepted:
        lease_tool.check_command_targets(command.split(), targets)
    else:
        with pytest.raises(lease_tool.TargetError):
            lease_tool.check_command_targets(command.split(), targets)


def test_process_group_kills_a_real_child_that_ignores_sigterm(tmp_path: Path) -> None:
    """Including a helper process that the command started."""

    ready = tmp_path / "ready"
    script = (
        "import os, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "helper = os.fork()\n"
        "if helper:\n"
        "    open(sys.argv[1] + '.tmp', 'w').write(str(helper))\n"
        "    os.rename(sys.argv[1] + '.tmp', sys.argv[1])\n"
        "time.sleep(60)\n"
    )
    child = lease_tool.ProcessGroup(
        [sys.executable, "-c", script, str(ready)], dict(os.environ)
    )
    try:
        deadline = time.monotonic() + 20
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        helper = int(ready.read_text())
        child.terminate()
        assert child.wait(0.3) is None
    finally:
        child.kill()
    assert child.wait(10) == -signal.SIGKILL
    assert _gone(helper)


def _gone(pid: int) -> bool:
    """True once the process has exited, even if nothing has reaped it yet."""

    for _ in range(250):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except FileNotFoundError:
            if Path("/proc/self/stat").exists():
                return True
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            state = "?"
        if state == "Z":
            return True
        time.sleep(0.02)
    return False


def test_real_signal_is_recorded_once_and_handlers_are_restored() -> None:
    previous = signal.getsignal(signal.SIGTERM)
    interruption = lease_tool.Interruption()
    with interruption.installed():
        os.kill(os.getpid(), signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGINT)
        for _ in range(100):
            if interruption.signum is not None:
                break
            time.sleep(0.01)
    assert interruption.signum in (signal.SIGTERM, signal.SIGINT)
    assert signal.getsignal(signal.SIGTERM) is previous


def test_main_wires_the_certificate_credentials_and_child_environment(
    bench: Bench,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    openssl = tmp_path / "openssl"
    openssl.write_text(
        "#!/bin/sh\necho 'subject=OU=workstation-nonprod-deploy,"
        "CN=dev-5.infiquetra.com'\n"
    )
    openssl.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    account = [CAMPPS]

    class Sts:
        def get_caller_identity(self) -> dict[str, str]:
            return {"Account": account[0]}

    clients = {
        "sts": Sts(),
        "dynamodb": bench.dynamodb,
        "cloudformation": bench.cloudformation,
    }

    class Session:
        def __init__(self, region_name: str) -> None:
            assert region_name == REGION

        def client(self, service: str, config: Any) -> Any:
            assert config.read_timeout <= 10
            return clients[service]

    monkeypatch.setattr(boto3, "Session", Session)
    owners: list[str] = []
    original = bench.dynamodb.put_item

    def put_item(**request: Any) -> None:
        owners.append(request["Item"]["lease_id"]["S"])
        original(**request)

    bench.dynamodb.put_item = put_item  # type: ignore[method-assign]
    result = tmp_path / "region"
    script = f"import os; open({str(result)!r}, 'w').write(os.environ['AWS_REGION'])"
    certificate = ["--certificate", str(tmp_path / "deploy.crt")]
    arguments = ["--account", CAMPPS, *certificate, "--stack", "CamppsA", "--"]
    command = [sys.executable, "-c", script, "CamppsA"]

    assert lease_tool.main([*arguments, *command]) == 0
    assert result.read_text() == REGION
    cn, _host, pid, unique = owners[0].split(":")
    assert (cn, pid) == ("dev-5.infiquetra.com", str(os.getpid()))
    assert re.fullmatch(r"[0-9a-f-]{36}", unique)

    result.unlink()
    account[0] = PRODUCTION
    assert lease_tool.main([*arguments, *command]) == lease_tool.EXIT_BAD_TARGET
    assert "credentials are for" in capsys.readouterr().err
    openssl.write_text("#!/bin/sh\nexit 1\n")
    assert lease_tool.main([*arguments, *command]) == lease_tool.EXIT_REFUSED
    assert not result.exists()
    assert len(owners) == 1


def test_lease_tool_and_stack_agree_on_accounts_and_families() -> None:
    assert set(FORBIDDEN_ACCOUNT_IDS) == set(lease_tool.FORBIDDEN_ACCOUNT_IDS)
    assert lease_tool.CAMPPS_NONPROD_ACCOUNT_ID == CAMPPS
    for target, families in (
        (CAMPPS_NONPROD, lease_tool.CAMPPS_FAMILIES),
        (CALIBER_NONPROD, lease_tool.CALIBER_FAMILIES),
    ):
        assert target.stack_families == tuple(f"{family}*" for family in families)


# Workflow isolation -------------------------------------------------------------------


def _push_trigger(name: str) -> dict[str, Any]:
    document = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
    push: dict[str, Any] = document[True]["push"]
    return push


def _selected_by(push: dict[str, Any], changed: set[str]) -> bool:
    """GitHub push filters, read conservatively (fnmatch over-matches globs)."""

    if "paths-ignore" in push:
        return any(path not in set(push["paths-ignore"]) for path in changed)
    return any(fnmatchcase(c, p) for c in changed for p in push["paths"])


def test_pr202a_workflow_isolation_positive_and_mixed_change_controls() -> None:
    foundation = _push_trigger("deploy-infrastructure.yml")
    roles = _push_trigger("deploy-campps-nonprod-roles.yml")
    ignored = foundation["paths-ignore"]
    for path in STANDALONE_PATHS:
        assert ignored.count(path) == 1
        assert not set("*?[]!+") & set(path)
        assert (ROOT / path).is_file()
    assert not [p for p in ignored if set("*?[]!+") & set(p)]

    assert len(CHANGED_PATHS) == 6
    assert not _selected_by(foundation, CHANGED_PATHS)
    assert not _selected_by(roles, CHANGED_PATHS)
    # No other workflow deploys on push for these paths either.
    for workflow in sorted((ROOT / ".github/workflows").glob("*.yml")):
        triggers = yaml.safe_load(workflow.read_text())[True]
        if isinstance(triggers, dict) and "push" in triggers:
            assert workflow.name in {
                "deploy-infrastructure.yml",
                "deploy-campps-nonprod-roles.yml",
            }

    for path in STANDALONE_PATHS:
        remaining = {"paths-ignore": [p for p in ignored if p != path]}
        assert _selected_by(remaining, CHANGED_PATHS)
    for managed in (
        "app.py",
        "cdk.json",
        "uv.lock",
        "infiquetra_aws_infra/organization_stack.py",
        "infiquetra_aws_infra/sso_stack.py",
        "infiquetra_aws_infra/home_lab_dns_stack.py",
        # The old name of a renamed file counts as a change to that path.
        "infiquetra_aws_infra/workstation_nonprod_stack.py",
    ):
        assert _selected_by(foundation, CHANGED_PATHS | {managed}), managed
    assert _selected_by(roles, CHANGED_PATHS | {roles["paths"][0]})

    assert len(PR205_CHANGED_PATHS) == 6
    assert not _selected_by(foundation, PR205_CHANGED_PATHS)
    assert not _selected_by(roles, PR205_CHANGED_PATHS)
    assert _selected_by(foundation, PR205_CHANGED_PATHS | {"cdk.json"})
    assert _selected_by(roles, PR205_CHANGED_PATHS | {"cdk.json"})


def test_foundation_app_does_not_import_the_ignored_modules() -> None:
    for path in (
        "app.py",
        "infiquetra_aws_infra/organization_stack.py",
        "infiquetra_aws_infra/sso_stack.py",
        "infiquetra_aws_infra/home_lab_dns_stack.py",
    ):
        source = (ROOT / path).read_text()
        assert "workstation_nonprod_rolesanywhere" not in source, path
        assert "nonprod_deploy_lease" not in source, path
