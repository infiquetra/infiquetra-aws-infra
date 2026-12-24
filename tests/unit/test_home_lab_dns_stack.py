"""Unit tests for home-lab Route 53 DDNS IAM."""

import re
from fnmatch import fnmatchcase
from typing import Any

from aws_cdk import App, Environment
from aws_cdk.assertions import Match, Template

from infiquetra_aws_infra.hermod_qa_nonprod_stack import PEM_BUNDLE_PATTERN
from infiquetra_aws_infra.home_lab_dns_stack import HomeLabDnsStack

ACTIONS_CONDITION_KEY = "route53:ChangeResourceRecordSetsActions"
TYPES_CONDITION_KEY = "route53:ChangeResourceRecordSetsRecordTypes"
RECORD_NAMES_CONDITION_KEY = "route53:ChangeResourceRecordSetsNormalizedRecordNames"
CN_KEY = "aws:PrincipalTag/x509Subject/CN"
OU_KEY = "aws:PrincipalTag/x509Subject/OU"

DDNS_ROLE = "HomeLabRoute53DdnsRolesAnywhereRole"
CERTBOT_ROLE = "HomeLabWebhookCertbotRolesAnywhereRole"
PUBLIC_ZONE = "arn:aws:route53:::hostedzone/PublicHostedZoneId"
OLYMPUS_ZONE = "arn:aws:route53:::hostedzone/Z0074496WS5CEFE97RIR"
CHANGE = "arn:aws:route53:::change/C123"
WEBHOOK = "webhooks.infiquetra.com"
ACME = f"_acme-challenge.{WEBHOOK}"


def synth_template() -> Template:
    app = App()
    stack = HomeLabDnsStack(
        app,
        "TestHomeLabDnsStack",
        env=Environment(account="645166163764", region="us-east-1"),
    )
    return Template.from_stack(stack)


def policy_documents(template: Template) -> list[dict[str, Any]]:
    policies = template.find_resources("AWS::IAM::Policy")
    return [policy["Properties"]["PolicyDocument"] for policy in policies.values()]


def normalize_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def test_ddns_stack_creates_user_without_access_key() -> None:
    template = synth_template()

    template.has_parameter(
        "PublicHostedZoneId",
        {
            "Type": "String",
            "Description": Match.string_like_regexp(
                "Hosted zone ID for infiquetra.com"
            ),
        },
    )
    template.has_resource_properties(
        "AWS::IAM::User",
        {"UserName": "home-lab-route53-ddns"},
    )
    template.resource_count_is("AWS::IAM::AccessKey", 0)


def test_ddns_policy_limits_record_changes_to_allowed_a_record_upserts() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::IAM::Policy",
        {
            "PolicyName": "home-lab-route53-ddns",
            "PolicyDocument": {
                "Statement": Match.array_with(
                    [
                        Match.object_like(
                            {
                                "Action": "route53:ChangeResourceRecordSets",
                                "Resource": {
                                    "Fn::Join": Match.array_with(
                                        [
                                            "",
                                            Match.array_with(
                                                [
                                                    "arn:",
                                                    {"Ref": "AWS::Partition"},
                                                    ":route53:::hostedzone/",
                                                    {"Ref": "PublicHostedZoneId"},
                                                ]
                                            ),
                                        ]
                                    )
                                },
                                "Condition": {
                                    "ForAllValues:StringEquals": {
                                        "route53:ChangeResourceRecordSetsActions": [
                                            "UPSERT"
                                        ],
                                        "route53:ChangeResourceRecordSetsRecordTypes": [
                                            "A"
                                        ],
                                        RECORD_NAMES_CONDITION_KEY: [
                                            "webhooks.infiquetra.com"
                                        ],
                                    }
                                },
                            }
                        ),
                        Match.object_like(
                            {
                                "Action": "route53:ChangeResourceRecordSets",
                                "Resource": {
                                    "Fn::Join": Match.array_with(
                                        [
                                            "",
                                            Match.array_with(
                                                [
                                                    "arn:",
                                                    {"Ref": "AWS::Partition"},
                                                    ":route53:::hostedzone/Z0074496WS5CEFE97RIR",
                                                ]
                                            ),
                                        ]
                                    )
                                },
                                "Condition": {
                                    "ForAllValues:StringEquals": {
                                        "route53:ChangeResourceRecordSetsActions": [
                                            "UPSERT"
                                        ],
                                        "route53:ChangeResourceRecordSetsRecordTypes": [
                                            "A"
                                        ],
                                        RECORD_NAMES_CONDITION_KEY: [
                                            "webhook.olympus.infiquetra.com",
                                            "olympus.infiquetra.com",
                                        ],
                                    }
                                },
                            }
                        ),
                    ]
                )
            },
        },
    )


def test_certbot_policy_limits_parent_zone_changes_to_public_acme_txt() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::IAM::Policy",
        {
            "PolicyName": "home-lab-webhook-certbot-route53",
            "Users": ["letsencrypt-route53"],
            "PolicyDocument": {
                "Statement": Match.array_with(
                    [
                        Match.object_like(
                            {
                                "Action": "route53:ChangeResourceRecordSets",
                                "Resource": {
                                    "Fn::Join": Match.array_with(
                                        [
                                            "",
                                            Match.array_with(
                                                [
                                                    "arn:",
                                                    {"Ref": "AWS::Partition"},
                                                    ":route53:::hostedzone/",
                                                    {"Ref": "PublicHostedZoneId"},
                                                ]
                                            ),
                                        ]
                                    )
                                },
                                "Condition": {
                                    "ForAllValues:StringEquals": {
                                        "route53:ChangeResourceRecordSetsRecordTypes": [
                                            "TXT"
                                        ],
                                        RECORD_NAMES_CONDITION_KEY: [
                                            "_acme-challenge.webhooks.infiquetra.com"
                                        ],
                                    }
                                },
                            }
                        )
                    ]
                )
            },
        },
    )


def test_ddns_policy_does_not_allow_wildcard_record_changes() -> None:
    template = synth_template()

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            actions = normalize_list(statement["Action"])
            if "route53:ChangeResourceRecordSets" not in actions:
                continue

            assert statement["Resource"] != "*"
            assert statement["Condition"]["ForAllValues:StringEquals"][
                RECORD_NAMES_CONDITION_KEY
            ]


def _render(value: Any) -> str:
    """Resolve an ARN, standing each parameter's name in for its value."""

    if isinstance(value, str):
        return value
    if "Ref" in value:
        return "aws" if value["Ref"] == "AWS::Partition" else str(value["Ref"])
    separator, parts = value["Fn::Join"]
    return str(separator).join(_render(part) for part in parts)


def _conditions_match(conditions: dict[str, Any], request: dict[str, Any]) -> bool:
    """IAM condition evaluation for the operators these policies use."""

    for operator, entries in conditions.items():
        for key, expected in entries.items():
            values = normalize_list(request[key]) if key in request else []
            if operator == "ForAllValues:StringEquals":
                # True for an empty set, which is what an absent key is.
                matched = all(value in expected for value in values)
            elif operator == "Null":
                matched = (key not in request) == (expected == "true")
            elif operator in ("StringEquals", "ArnEquals"):
                matched = key in request and request[key] in normalize_list(expected)
            else:
                raise AssertionError(f"unmodelled condition operator {operator}")
            if not matched:
                return False
    return True


def _allows(
    statements: list[dict[str, Any]],
    action: str,
    resource: str,
    request: dict[str, Any],
) -> bool:
    assert all(statement["Effect"] == "Allow" for statement in statements)
    return any(
        action in normalize_list(statement["Action"])
        and any(
            fnmatchcase(resource, _render(pattern))
            for pattern in normalize_list(statement["Resource"])
        )
        and _conditions_match(statement.get("Condition", {}), request)
        for statement in statements
    )


def _change(action: str, record_type: str, *names: str) -> dict[str, Any]:
    return {
        ACTIONS_CONDITION_KEY: [action],
        TYPES_CONDITION_KEY: [record_type],
        RECORD_NAMES_CONDITION_KEY: list(names),
    }


def _role(resources: dict[str, Any], role_name: str) -> tuple[str, dict[str, Any]]:
    ((logical_id, role),) = [
        (key, value)
        for key, value in resources.items()
        if value["Type"] == "AWS::IAM::Role"
        and value["Properties"]["RoleName"] == role_name
    ]
    return logical_id, role["Properties"]


def _role_statements(resources: dict[str, Any], role_name: str) -> list[dict[str, Any]]:
    logical_id, properties = _role(resources, role_name)
    # Nothing may reach the role except the policies collected below.
    assert "ManagedPolicyArns" not in properties
    assert "Policies" not in properties
    return [
        statement
        for resource in resources.values()
        if resource["Type"] == "AWS::IAM::Policy"
        and {"Ref": logical_id} in resource["Properties"].get("Roles", [])
        for statement in resource["Properties"]["PolicyDocument"]["Statement"]
    ]


def _actions(statements: list[dict[str, Any]]) -> set[str]:
    return {a for s in statements for a in normalize_list(s["Action"])}


def _assert_edge_trust(
    resources: dict[str, Any], role_name: str, anchor_id: str, subject_cn: str
) -> None:
    _, properties = _role(resources, role_name)
    assert properties.get("Path", "/") == "/"
    assert properties["MaxSessionDuration"] == 3600
    statements = properties["AssumeRolePolicyDocument"]["Statement"]
    assert _actions(statements) == {
        "sts:AssumeRole",
        "sts:TagSession",
        "sts:SetSourceIdentity",
    }
    anchor = {"Fn::GetAtt": [anchor_id, "TrustAnchorArn"]}
    for statement in statements:
        assert statement["Effect"] == "Allow"
        assert statement["Principal"] == {"Service": "rolesanywhere.amazonaws.com"}
        assert statement["Condition"] == {
            "ArnEquals": {"aws:SourceArn": anchor},
            "StringEquals": {CN_KEY: subject_cn, OU_KEY: "homelab-edge"},
        }


def test_route53_rolesanywhere_separate_edge_cns_and_non_vacuous_conditions() -> None:
    template = synth_template()
    resources = template.to_json()["Resources"]

    # The legacy principals stay, are created unconditionally, and get no keys.
    template.resource_count_is("AWS::IAM::AccessKey", 0)
    template.resource_count_is("AWS::IAM::User", 1)
    template.has_resource_properties(
        "AWS::IAM::User", {"UserName": "home-lab-route53-ddns"}
    )
    legacy = {
        value["Properties"]["PolicyName"]: value
        for value in resources.values()
        if value["Type"] == "AWS::IAM::Policy" and "Users" in value["Properties"]
    }
    assert set(legacy) == {
        "home-lab-route53-ddns",
        "home-lab-webhook-certbot-route53",
    }
    assert legacy["home-lab-webhook-certbot-route53"]["Properties"]["Users"] == [
        "letsencrypt-route53"
    ]
    assert not any("Condition" in policy for policy in legacy.values())

    # Every ForAllValues key is required to be present, in every statement.
    guarded = [
        statement
        for document in policy_documents(template)
        for statement in document["Statement"]
        if "ForAllValues:StringEquals" in statement.get("Condition", {})
    ]
    assert len(guarded) == 5  # three legacy statements and one per edge role
    for statement in guarded:
        condition = statement["Condition"]
        listed = condition["ForAllValues:StringEquals"]
        complete = {key: [values[0]] for key, values in listed.items()}
        assert _conditions_match(condition, complete)
        for key in listed:
            without = {k: v for k, v in complete.items() if k != key}
            assert not _conditions_match(condition, without), key
            # ForAllValues alone would have accepted the same request.
            assert _conditions_match({"ForAllValues:StringEquals": listed}, without), (
                key
            )
        assert not _conditions_match(condition, {})

    ((anchor_id, anchor),) = template.find_resources(
        "AWS::RolesAnywhere::TrustAnchor"
    ).items()
    assert anchor["Properties"]["Source"] == {
        "SourceType": "CERTIFICATE_BUNDLE",
        "SourceData": {"X509CertificateData": {"Ref": "TrustAnchorCertificateBundle"}},
    }
    template.resource_count_is("AWS::IAM::Role", 2)
    _assert_edge_trust(resources, DDNS_ROLE, anchor_id, "ddns.redis-bus.infiquetra.com")
    _assert_edge_trust(
        resources, CERTBOT_ROLE, anchor_id, "acme.redis-bus.infiquetra.com"
    )

    ddns = _role_statements(resources, DDNS_ROLE)
    assert _actions(ddns) == {
        "route53:ListResourceRecordSets",
        "route53:GetChange",
        "route53:ChangeResourceRecordSets",
    }
    change = "route53:ChangeResourceRecordSets"
    assert _allows(ddns, "route53:ListResourceRecordSets", PUBLIC_ZONE, {})
    assert not _allows(ddns, "route53:ListResourceRecordSets", OLYMPUS_ZONE, {})
    assert _allows(ddns, "route53:GetChange", CHANGE, {})
    assert _allows(ddns, change, PUBLIC_ZONE, _change("UPSERT", "A", WEBHOOK))
    for request in (
        _change("DELETE", "A", WEBHOOK),
        _change("CREATE", "A", WEBHOOK),
        _change("UPSERT", "AAAA", WEBHOOK),
        _change("UPSERT", "TXT", ACME),
        _change("UPSERT", "A", "infiquetra.com"),
        _change("UPSERT", "A", "olympus.infiquetra.com"),
        _change("UPSERT", "A", WEBHOOK, "infiquetra.com"),
        {},
    ):
        assert not _allows(ddns, change, PUBLIC_ZONE, request), request
    assert not _allows(ddns, change, OLYMPUS_ZONE, _change("UPSERT", "A", WEBHOOK))

    certbot = _role_statements(resources, CERTBOT_ROLE)
    assert _actions(certbot) == {
        "route53:ListHostedZones",
        "route53:GetChange",
        "route53:ChangeResourceRecordSets",
    }
    assert _allows(certbot, "route53:ListHostedZones", "*", {})
    assert _allows(certbot, "route53:GetChange", CHANGE, {})
    for action in ("UPSERT", "DELETE"):
        assert _allows(certbot, change, PUBLIC_ZONE, _change(action, "TXT", ACME))
    for request in (
        _change("CREATE", "TXT", ACME),
        _change("UPSERT", "A", ACME),
        _change("UPSERT", "A", WEBHOOK),
        _change("UPSERT", "TXT", WEBHOOK),
        _change("UPSERT", "TXT", "_acme-challenge.infiquetra.com"),
        _change("UPSERT", "TXT", ACME, "infiquetra.com"),
        {},
    ):
        assert not _allows(certbot, change, PUBLIC_ZONE, request), request
    assert not _allows(certbot, change, OLYMPUS_ZONE, _change("UPSERT", "TXT", ACME))

    template.has_resource_properties(
        "AWS::RolesAnywhere::Profile",
        {
            "Enabled": True,
            "DurationSeconds": 3600,
            "RoleArns": [
                {"Fn::GetAtt": [_role(resources, name)[0], "Arn"]}
                for name in (DDNS_ROLE, CERTBOT_ROLE)
            ],
        },
    )
    outputs = template.to_json()["Outputs"]
    for output, role_name in (
        ("HomeLabRoute53DdnsRolesAnywhereRoleArn", DDNS_ROLE),
        ("HomeLabWebhookCertbotRolesAnywhereRoleArn", CERTBOT_ROLE),
    ):
        role_id = _role(resources, role_name)[0]
        assert outputs[output]["Value"] == {"Fn::GetAtt": [role_id, "Arn"]}
    assert outputs["TrustAnchorArn"]["Value"] == {
        "Fn::GetAtt": [anchor_id, "TrustAnchorArn"]
    }
    ((profile_id, _),) = template.find_resources("AWS::RolesAnywhere::Profile").items()
    assert outputs["ProfileArn"]["Value"] == {"Fn::GetAtt": [profile_id, "ProfileArn"]}


def test_edge_resources_exist_only_with_a_certificate_bundle() -> None:
    template_json = synth_template().to_json()
    provided = "TrustAnchorCertificateBundleProvided"
    assert template_json["Conditions"][provided] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "TrustAnchorCertificateBundle"}, ""]}]
    }

    legacy_types = {"AWS::IAM::User", "AWS::IAM::Policy"}
    for logical_id, resource in template_json["Resources"].items():
        properties = resource["Properties"]
        legacy = resource["Type"] in legacy_types and "Roles" not in properties
        if resource["Type"] == "AWS::CDK::Metadata":
            continue
        assert resource.get("Condition") == (None if legacy else provided), logical_id

    for output in (
        "TrustAnchorArn",
        "ProfileArn",
        "HomeLabRoute53DdnsRolesAnywhereRoleArn",
        "HomeLabWebhookCertbotRolesAnywhereRoleArn",
    ):
        assert template_json["Outputs"][output]["Condition"] == provided

    parameter = template_json["Parameters"]["TrustAnchorCertificateBundle"]
    assert parameter["Default"] == ""
    assert parameter["MaxLength"] == 4096
    pattern = parameter["AllowedPattern"]
    # The same armor rule as the QA trust anchor, except that empty passes.
    assert pattern == PEM_BUNDLE_PATTERN.removesuffix("+$") + "*$"
    certificate = (
        "-----BEGIN CERTIFICATE-----\n" + "x" * 32 + "\n-----END CERTIFICATE-----\n"
    )
    for accepted in ("", certificate, certificate * 2):
        assert re.fullmatch(pattern, accepted)
    for rejected in (
        " ",
        "x" * 32,
        certificate.replace("CERTIFICATE", "PRIVATE KEY"),
        certificate + certificate.replace("CERTIFICATE", "PRIVATE KEY"),
    ):
        assert not re.fullmatch(pattern, rejected), rejected
