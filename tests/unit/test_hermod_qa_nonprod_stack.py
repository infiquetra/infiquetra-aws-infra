"""Unit tests for team-hermod's Roles Anywhere access and evidence vault."""

from __future__ import annotations

import json
import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped,unused-ignore]
from aws_cdk import App, Environment
from aws_cdk.assertions import Match, Template

from infiquetra_aws_infra.campps_qa_mail_stack import CamppsQaMailStack
from infiquetra_aws_infra.hermod_qa_nonprod_stack import (
    ALLOWED_SUBJECT_CNS,
    ALLOWED_SUBJECT_OU,
    APPROVED_COGNITO_USER_POOL_IDS,
    PEM_BUNDLE_PATTERN,
    QA_ARTIFACTS_BUCKET_NAME,
    SEEDER_COGNITO_ACTIONS,
    SEEDER_FUNCTION_NAME,
    SEEDER_ROLE_NAME,
    VERIFIER_ROLE_NAME,
    HermodQaNonprodStack,
)

ROOT = Path(__file__).resolve().parents[2]
NONPROD = "477152411873"
PROD = "431643435299"
MANAGEMENT = "645166163764"
ROLES_ANYWHERE = "rolesanywhere.amazonaws.com"

# Every file this change (infiquetra/infiquetra-aws-infra#200) touches.
PR200_CODE_AND_TEST_PATHS = {
    "app_campps_qa_mail.py",
    "infiquetra_aws_infra/campps_qa_mail_stack.py",
    "infiquetra_aws_infra/hermod_qa_nonprod_stack.py",
    "infiquetra_aws_infra/lambda_src/qa_mail_reader/handler.py",
    "infiquetra_aws_infra/lambda_src/qa_cognito_seeder/handler.py",
    "tests/unit/test_campps_qa_mail_stack.py",
    "tests/unit/test_hermod_qa_nonprod_stack.py",
    "tests/unit/test_qa_mail_reader_handler.py",
    "tests/unit/test_qa_cognito_seeder_handler.py",
}
PR200_PATHS = PR200_CODE_AND_TEST_PATHS | {
    ".github/workflows/deploy-infrastructure.yml",
    "tests/unit/test_ci_scanners.py",
    "docs/engineering-journal/DECISIONS.md",
    "docs/engineering-journal/LEARNINGS.md",
}

CERT = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBszCCAVmgAwIBAgIQTestOnlyNotARealCertificate0wCgYIKoZIzj0EAwIw\n"
    "HzEdMBsGA1UEAxMUSG9tZSBMYWIgVGVzdCBSb290IENB\n"
    "-----END CERTIFICATE-----\n"
)
# Built at run time so no key-armored text sits in the repository.
KEY = CERT.replace("CERTIFICATE", "PRIVATE KEY")


def build(**kwargs: Any) -> HermodQaNonprodStack:
    account = kwargs.pop("account", NONPROD)
    region = kwargs.pop("region", "us-east-1")
    return HermodQaNonprodStack(
        App(),
        "TestHermodQaNonprodStack",
        env=Environment(account=account, region=region),
        **kwargs,
    )


@pytest.fixture(scope="module")
def template() -> Template:
    return Template.from_stack(build())


@pytest.fixture(scope="module")
def resources(template: Template) -> dict[str, Any]:
    resources: dict[str, Any] = template.to_json()["Resources"]
    return resources


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _role_id(resources: dict[str, Any], role_name: str) -> str:
    return next(
        key
        for key, r in resources.items()
        if r["Type"] == "AWS::IAM::Role"
        and r["Properties"].get("RoleName") == role_name
    )


def _role_statements(resources: dict[str, Any], role_name: str) -> list[Any]:
    role_id = _role_id(resources, role_name)
    return [
        statement
        for r in resources.values()
        if r["Type"] == "AWS::IAM::Policy"
        and {"Ref": role_id} in r["Properties"]["Roles"]
        for statement in r["Properties"]["PolicyDocument"]["Statement"]
    ]


def _by_sid(statements: list[Any]) -> dict[str, Any]:
    return {s["Sid"]: s for s in statements if "Sid" in s}


def _roles_anywhere_trust(resources: dict[str, Any]) -> dict[str, list[Any]]:
    trusts: dict[str, list[Any]] = {}
    for r in resources.values():
        if r["Type"] != "AWS::IAM::Role":
            continue
        statements = r["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        ours = [
            s
            for s in statements
            if ROLES_ANYWHERE in _as_list(s["Principal"].get("Service", []))
        ]
        if ours:
            trusts[r["Properties"]["RoleName"]] = ours
    return trusts


def test_roles_anywhere_uses_external_bundle_and_no_acmpca(
    template: Template, resources: dict[str, Any]
) -> None:
    template.resource_count_is("AWS::RolesAnywhere::TrustAnchor", 1)
    template.has_resource_properties(
        "AWS::RolesAnywhere::TrustAnchor",
        {
            "Enabled": True,
            "Source": {
                "SourceType": "CERTIFICATE_BUNDLE",
                "SourceData": {
                    "X509CertificateData": {"Ref": "TrustAnchorCertificateBundle"}
                },
            },
        },
    )
    types = {r["Type"] for r in resources.values()}
    assert not [t for t in types if t.startswith("AWS::ACMPCA::")]
    assert "acm-pca" not in json.dumps(template.to_json())

    anchor_id = next(
        k
        for k, r in resources.items()
        if r["Type"] == "AWS::RolesAnywhere::TrustAnchor"
    )
    trusts = _roles_anywhere_trust(resources)
    assert set(trusts) == {VERIFIER_ROLE_NAME, SEEDER_ROLE_NAME}
    for statements in trusts.values():
        actions = {a for s in statements for a in _as_list(s["Action"])}
        assert actions == {"sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"}
        for s in statements:
            assert s["Effect"] == "Allow"
            assert s["Condition"]["ArnEquals"] == {
                "aws:SourceArn": {"Fn::GetAtt": [anchor_id, "TrustAnchorArn"]}
            }
            subject = s["Condition"]["StringEquals"]
            assert subject["aws:PrincipalTag/x509Subject/CN"] == list(
                ALLOWED_SUBJECT_CNS
            )
            assert subject["aws:PrincipalTag/x509Subject/OU"] == ALLOWED_SUBJECT_OU


def test_every_trust_statement_for_any_role_is_conditioned(
    resources: dict[str, Any],
) -> None:
    for r in resources.values():
        if r["Type"] != "AWS::IAM::Role":
            continue
        for s in r["Properties"]["AssumeRolePolicyDocument"]["Statement"]:
            services = _as_list(s["Principal"].get("Service", []))
            assert services in (["lambda.amazonaws.com"], [ROLES_ANYWHERE])
            if services == [ROLES_ANYWHERE]:
                assert set(s["Condition"]) == {"ArnEquals", "StringEquals"}


def test_profile_session_is_at_most_one_hour(
    template: Template, resources: dict[str, Any]
) -> None:
    profiles = [
        r["Properties"]
        for r in resources.values()
        if r["Type"] == "AWS::RolesAnywhere::Profile"
    ]
    assert len(profiles) == 1
    profile = profiles[0]
    assert 900 <= profile["DurationSeconds"] <= 3600
    assert profile["Enabled"] is True
    assert sorted(arn["Fn::GetAtt"][0] for arn in profile["RoleArns"]) == sorted(
        [
            _role_id(resources, VERIFIER_ROLE_NAME),
            _role_id(resources, SEEDER_ROLE_NAME),
        ]
    )
    for name in (VERIFIER_ROLE_NAME, SEEDER_ROLE_NAME):
        role = resources[_role_id(resources, name)]["Properties"]
        assert role["MaxSessionDuration"] <= 3600


@pytest.mark.parametrize("seconds", [3601, 43200, 899, "3600", 3600.0, True, None])
def test_session_duration_outside_15_to_60_minutes_is_rejected(seconds: Any) -> None:
    with pytest.raises(ValueError, match="seconds"):
        build(session_duration_seconds=seconds)


@pytest.mark.parametrize(
    ("account", "region"),
    [
        (PROD, "us-east-1"),
        (MANAGEMENT, "us-east-1"),
        ("111111111111", "us-east-1"),
        (None, "us-east-1"),
        (NONPROD, "us-west-2"),
        (NONPROD, None),
    ],
)
def test_synth_rejects_any_target_but_campps_nonprod(
    account: str | None, region: str | None
) -> None:
    with pytest.raises(ValueError, match=r"nonprod-only|must deploy"):
        build(account=account, region=region)
    with pytest.raises(ValueError, match=r"nonprod-only|must deploy"):
        CamppsQaMailStack(
            App(), "MailStack", env=Environment(account=account, region=region)
        )


@pytest.mark.parametrize(
    ("cns", "ou"),
    [
        ([], ALLOWED_SUBJECT_OU),
        ([""], ALLOWED_SUBJECT_OU),
        (["  "], ALLOWED_SUBJECT_OU),
        (["hermod.infiquetra.com", ""], ALLOWED_SUBJECT_OU),
        ("hermod.infiquetra.com", ALLOWED_SUBJECT_OU),
        (["*"], ALLOWED_SUBJECT_OU),
        (["hermod.*"], ALLOWED_SUBJECT_OU),
        (["${aws:username}"], ALLOWED_SUBJECT_OU),
        (list(ALLOWED_SUBJECT_CNS), ""),
        (list(ALLOWED_SUBJECT_CNS), "  "),
        (list(ALLOWED_SUBJECT_CNS), "team-*"),
        # None must not become the string "None".
        (None, ALLOWED_SUBJECT_OU),
        ([None], ALLOWED_SUBJECT_OU),
        (["hermod.infiquetra.com", None], ALLOWED_SUBJECT_OU),
        ([b"hermod.infiquetra.com"], ALLOWED_SUBJECT_OU),
        (list(ALLOWED_SUBJECT_CNS), None),
        (list(ALLOWED_SUBJECT_CNS), 7),
    ],
)
def test_synth_rejects_missing_empty_or_wildcard_subject_conditions(
    cns: Any, ou: Any
) -> None:
    with pytest.raises(ValueError, match=r"X\.509|sequence"):
        build(allowed_subject_cns=cns, allowed_subject_ou=ou)


def test_certificate_bundle_parameter_accepts_only_public_certificates(
    template: Template,
) -> None:
    parameter = template.to_json()["Parameters"]["TrustAnchorCertificateBundle"]
    assert parameter["Type"] == "String"
    assert parameter["MaxLength"] == 4096
    pattern = parameter["AllowedPattern"]
    assert pattern == PEM_BUNDLE_PATTERN

    def accepted(value: str) -> bool:
        return re.fullmatch(pattern, value) is not None

    assert accepted(CERT)
    assert accepted(CERT + CERT)
    assert accepted(CERT.strip())
    for rejected in (
        "",
        KEY,
        CERT + KEY,
        KEY + CERT,
        CERT.replace("CERTIFICATE", "RSA PRIVATE KEY"),
        # Mixed armor: a key header must not pass on a certificate footer.
        CERT.replace("BEGIN CERTIFICATE", "BEGIN PRIVATE KEY"),
        CERT.replace("END CERTIFICATE", "END PRIVATE KEY"),
        "-----BEGIN CERTIFICATE----------END CERTIFICATE-----",
        "not a certificate",
    ):
        assert not accepted(rejected), rejected


def test_evidence_vault_is_private_tls_only_versioned_and_expiring(
    template: Template, resources: dict[str, Any]
) -> None:
    template.has_resource(
        "AWS::S3::Bucket",
        {
            "DeletionPolicy": "Retain",
            "Properties": Match.object_like(
                {
                    "BucketName": QA_ARTIFACTS_BUCKET_NAME,
                    "BucketEncryption": {
                        "ServerSideEncryptionConfiguration": [
                            {
                                "ServerSideEncryptionByDefault": {
                                    "SSEAlgorithm": "AES256"
                                }
                            }
                        ]
                    },
                    "PublicAccessBlockConfiguration": {
                        "BlockPublicAcls": True,
                        "BlockPublicPolicy": True,
                        "IgnorePublicAcls": True,
                        "RestrictPublicBuckets": True,
                    },
                    "OwnershipControls": {
                        "Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]
                    },
                    "VersioningConfiguration": {"Status": "Enabled"},
                }
            ),
        },
    )
    assert f"infiquetra-qa-artifacts-{NONPROD}" == QA_ARTIFACTS_BUCKET_NAME
    bucket = next(
        r["Properties"] for r in resources.values() if r["Type"] == "AWS::S3::Bucket"
    )
    (rule,) = bucket["LifecycleConfiguration"]["Rules"]
    assert rule["Status"] == "Enabled"
    assert 0 < rule["ExpirationInDays"] <= 90
    assert rule["NoncurrentVersionExpiration"]["NoncurrentDays"] <= 30
    assert rule["AbortIncompleteMultipartUpload"]["DaysAfterInitiation"] == 1

    template.has_resource_properties(
        "AWS::S3::BucketPolicy",
        {
            "PolicyDocument": {
                "Statement": Match.array_with(
                    [
                        Match.object_like(
                            {
                                "Effect": "Deny",
                                "Condition": {"Bool": {"aws:SecureTransport": "false"}},
                            }
                        )
                    ]
                )
            }
        },
    )


def test_evidence_cannot_be_overwritten(resources: dict[str, Any]) -> None:
    """Every object-creating write must send If-None-Match: * (AWS's pattern)."""

    bucket_id = next(k for k, r in resources.items() if r["Type"] == "AWS::S3::Bucket")
    (policy,) = [
        r["Properties"]
        for r in resources.values()
        if r["Type"] == "AWS::S3::BucketPolicy"
        and r["Properties"]["Bucket"] == {"Ref": bucket_id}
    ]
    statements = _by_sid(policy["PolicyDocument"]["Statement"])
    deny = statements["DenyOverwritingQaEvidence"]
    assert deny["Effect"] == "Deny"
    assert deny["Principal"] == {"AWS": "*"}
    assert deny["Action"] == "s3:PutObject"
    assert json.dumps(deny["Resource"]).endswith('"/*"]]}')
    # Both keys must hold: a missing header, on a write that creates an object.
    # UploadPart and CreateMultipartUpload are exempt; they cannot send it.
    assert deny["Condition"] == {
        "Null": {"s3:if-none-match": "true"},
        "Bool": {"s3:ObjectCreationOperation": "true"},
    }
    assert not [s for s in statements.values() if s["Effect"] == "Allow"]


def test_verifier_role_is_read_only_except_mail_events_and_evidence(
    resources: dict[str, Any],
) -> None:
    role = resources[_role_id(resources, VERIFIER_ROLE_NAME)]["Properties"]
    assert json.dumps(role["ManagedPolicyArns"]).count("ViewOnlyAccess") == 1
    assert len(role["ManagedPolicyArns"]) == 1

    statements = _role_statements(resources, VERIFIER_ROLE_NAME)
    allows = {s["Sid"]: s for s in statements if s["Effect"] == "Allow"}
    assert set(allows) == {
        "CloudWatchLogsAndMetricsRead",
        "QaMailBucketRead",
        "QaMailReaderUrlInvoke",
        "QaMailReaderInvokeViaUrlOnly",
        "QaMailEventsConsume",
        "QaMailEventsDeadLetterInspect",
        "QaEvidenceWrite",
        "QaEvidenceList",
    }
    allowed = {a for s in allows.values() for a in _as_list(s["Action"])}
    assert not [a for a in allowed if "*" in a]
    write_verbs = ("Put", "Delete", "Change", "Send", "Update", "Create", "Admin")
    writes = {a for a in allowed if a.split(":", 1)[1].startswith(write_verbs)}
    assert writes == {
        "s3:PutObject",
        "sqs:DeleteMessage",
        "sqs:ChangeMessageVisibility",
    }

    consume = allows["QaMailEventsConsume"]
    assert consume["Resource"] == {
        "Fn::Join": [
            "",
            [
                "arn:",
                {"Ref": "AWS::Partition"},
                f":sqs:us-east-1:{NONPROD}:campps-qa-mail-events",
            ],
        ]
    }
    assert "-dlq" not in json.dumps(consume)
    assert set(_as_list(allows["QaMailEventsDeadLetterInspect"]["Action"])) == {
        "sqs:GetQueueAttributes",
        "sqs:GetQueueUrl",
    }
    evidence = json.dumps(allows["QaEvidenceWrite"]["Resource"])
    assert "QaArtifactsBucket" in evidence and "campps-qa-mail" not in evidence
    assert set(_as_list(allows["QaEvidenceWrite"]["Action"])) == {
        "s3:PutObject",
        "s3:GetObject",
    }

    denies = {s["Sid"]: s for s in statements if s["Effect"] == "Deny"}
    assert "s3:DeleteObject*" in denies["DenyS3DeletesAndBucketChanges"]["Action"]
    assert denies["DenyS3DeletesAndBucketChanges"]["Resource"] == "*"
    assert "cognito-idp:Admin*" in denies["DenyDataPlaneReadsAndWrites"]["Action"]
    assert "sqs:SendMessage*" in denies["DenyDataPlaneReadsAndWrites"]["Action"]
    assert "sts:AssumeRole" in denies["DenyIdentityChanges"]["Action"]
    assert "rolesanywhere:*" in denies["DenyIdentityChanges"]["Action"]
    assert "NotResource" in denies["DenySqsConsumeExceptQaMailEvents"]
    assert "NotResource" in denies["DenyS3WritesExceptQaEvidence"]
    assert "NotResource" in denies["DenyLambdaInvokeExceptQaMailReader"]


@pytest.mark.parametrize("role_name", [VERIFIER_ROLE_NAME, SEEDER_ROLE_NAME])
def test_qa_roles_cannot_delete_or_stop_the_audit_trail(
    resources: dict[str, Any], role_name: str
) -> None:
    deny = _by_sid(_role_statements(resources, role_name))["DenyIdentityChanges"]
    assert deny["Effect"] == "Deny"
    assert deny["Resource"] == "*"
    assert "Condition" not in deny
    assert {"cloudtrail:DeleteTrail", "cloudtrail:StopLogging"} <= set(deny["Action"])


def test_seeder_role_can_only_invoke_the_domain_checking_seeder(
    template: Template, resources: dict[str, Any]
) -> None:
    function_id = next(
        k
        for k, r in resources.items()
        if r["Type"] == "AWS::Lambda::Function"
        and r["Properties"]["FunctionName"] == SEEDER_FUNCTION_NAME
    )
    statements = _by_sid(_role_statements(resources, SEEDER_ROLE_NAME))
    assert set(statements) == {
        "InvokeQaCognitoSeeder",
        "DenyIdentityChanges",
        "DenyDirectCognito",
        "DenyLambdaInvokeExceptSeeder",
    }
    invoke = statements["InvokeQaCognitoSeeder"]
    assert invoke["Effect"] == "Allow"
    assert invoke["Action"] == "lambda:InvokeFunction"
    assert {"Fn::GetAtt": [function_id, "Arn"]} in invoke["Resource"]
    assert statements["DenyDirectCognito"] == {
        "Sid": "DenyDirectCognito",
        "Effect": "Deny",
        "Action": "cognito-idp:*",
        "Resource": "*",
    }
    template.resource_count_is("AWS::Lambda::Url", 0)

    # Default deny: no pool is approved, so the function holds no Cognito grant
    # and its handler is told to refuse every pool.
    assert APPROVED_COGNITO_USER_POOL_IDS == ()
    assert not [
        s for s in _seeder_function_statements(resources) if "cognito" in json.dumps(s)
    ]
    assert resources[function_id]["Properties"]["Environment"]["Variables"] == {
        "APPROVED_USER_POOL_IDS": ""
    }


def _seeder_function_statements(resources: dict[str, Any]) -> list[Any]:
    function = next(
        r
        for r in resources.values()
        if r["Type"] == "AWS::Lambda::Function"
        and r["Properties"]["FunctionName"] == SEEDER_FUNCTION_NAME
    )
    role = function["Properties"]["Role"]["Fn::GetAtt"][0]
    return [
        s
        for r in resources.values()
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role} in r["Properties"]["Roles"]
        for s in r["Properties"]["PolicyDocument"]["Statement"]
    ]


def test_an_approved_pool_is_granted_by_exact_arn_only() -> None:
    pools = ("us-east-1_AbC123", "us-east-1_Zz9")
    resources = Template.from_stack(build(approved_user_pool_ids=pools)).to_json()[
        "Resources"
    ]
    seeding = [
        s
        for s in _seeder_function_statements(resources)
        if s.get("Sid") == "SeedApprovedQaUserPools"
    ]
    assert len(seeding) == 1
    assert sorted(seeding[0]["Action"]) == sorted(SEEDER_COGNITO_ACTIONS)
    assert seeding[0]["Resource"] == [
        {
            "Fn::Join": [
                "",
                [
                    "arn:",
                    {"Ref": "AWS::Partition"},
                    f":cognito-idp:us-east-1:{NONPROD}:userpool/{pool}",
                ],
            ]
        }
        for pool in pools
    ]
    function = next(
        r["Properties"]
        for r in resources.values()
        if r["Type"] == "AWS::Lambda::Function"
        and r["Properties"]["FunctionName"] == SEEDER_FUNCTION_NAME
    )
    assert function["Environment"]["Variables"] == {
        "APPROVED_USER_POOL_IDS": "us-east-1_AbC123,us-east-1_Zz9"
    }


@pytest.mark.parametrize(
    "pools",
    [
        ("us-east-1_*",),
        ("us-east-1_",),
        ("us-west-2_AbC123",),
        ("us-east-1_AbC123/../x",),
        ("",),
        (None,),
        "us-east-1_AbC123",
        None,
    ],
)
def test_synth_rejects_anything_but_exact_pool_ids(pools: Any) -> None:
    with pytest.raises(ValueError, match="user pool ID"):
        build(approved_user_pool_ids=pools)


def test_templates_reference_only_the_nonprod_account() -> None:
    app = App()
    env = Environment(account=NONPROD, region="us-east-1")
    stacks = [
        HermodQaNonprodStack(app, "Hermod", env=env),
        CamppsQaMailStack(app, "Mail", env=env),
    ]
    for stack in stacks:
        rendered = json.dumps(Template.from_stack(stack).to_json())
        accounts = set(re.findall(r"(?<![0-9A-Za-z])\d{12}(?![0-9A-Za-z])", rendered))
        assert accounts == {NONPROD}, (stack.stack_name, accounts)
        assert PROD not in rendered and MANAGEMENT not in rendered
        assert "MailManager" not in rendered


def _push_workflows() -> dict[str, dict[str, Any]]:
    workflows = {}
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        triggers = yaml.safe_load(path.read_text())[True]
        if isinstance(triggers, dict) and "push" in triggers:
            workflows[path.name] = triggers["push"] or {}
    return workflows


def _selected_by(push: dict[str, Any], changed: set[str]) -> bool:
    """GitHub push filters, read conservatively (fnmatch over-matches globs)."""

    branches = push.get("branches")
    if branches is not None and not any(fnmatchcase("main", b) for b in branches):
        return False
    if "paths-ignore" in push:
        return any(path not in set(push["paths-ignore"]) for path in changed)
    if "paths" in push:
        return any(fnmatchcase(c, p) for c in changed for p in push["paths"])
    return True


def test_merging_pr200_selects_zero_live_deployment_workflows() -> None:
    workflows = _push_workflows()
    # Both live deployment workflows are present, so this check is not vacuous.
    assert {"deploy-infrastructure.yml", "deploy-campps-nonprod-roles.yml"} <= set(
        workflows
    )
    selected = [
        name for name, push in workflows.items() if _selected_by(push, PR200_PATHS)
    ]
    assert selected == []

    ignored = set(workflows["deploy-infrastructure.yml"]["paths-ignore"])
    assert ignored >= PR200_CODE_AND_TEST_PATHS
    roles_paths = workflows["deploy-campps-nonprod-roles.yml"]["paths"]
    assert not [p for p in PR200_PATHS if any(fnmatchcase(p, g) for g in roles_paths)]

    # A mixed change that also touches the foundation still deploys it.
    for foundation in ("app.py", "infiquetra_aws_infra/sso_stack.py", "cdk.json"):
        assert _selected_by(
            workflows["deploy-infrastructure.yml"], PR200_PATHS | {foundation}
        )


def test_foundation_app_does_not_import_the_ignored_qa_modules() -> None:
    """Only the pinned mail-stack constants reach the foundation stacks."""

    foundation = [
        ROOT / "app.py",
        ROOT / "infiquetra_aws_infra/organization_stack.py",
        ROOT / "infiquetra_aws_infra/sso_stack.py",
        ROOT / "infiquetra_aws_infra/home_lab_dns_stack.py",
    ]
    for path in foundation:
        source = path.read_text()
        assert "hermod_qa_nonprod_stack" not in source, path
        assert "lambda_src" not in source, path
