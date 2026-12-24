"""Unit tests for the Infiquetra Identity Center stack."""

import re
from fnmatch import fnmatchcase

from aws_cdk import App, Environment
from aws_cdk.assertions import Match, Template

from infiquetra_aws_infra.campps_deploy_roles_stack import CamppsDeployRolesStack
from infiquetra_aws_infra.campps_service_registry import CAMPPS_SERVICE_REPOSITORIES
from infiquetra_aws_infra.organization_stack import OrganizationStack
from infiquetra_aws_infra.sso_stack import SSOStack


def synth_template() -> Template:
    app = App()
    organization_stack = OrganizationStack(
        app,
        "TestOrganizationStack",
        env=Environment(account="645166163764", region="us-east-1"),
    )
    sso_stack = SSOStack(
        app,
        "TestSSOStack",
        organization_stack=organization_stack,
        env=Environment(account="645166163764", region="us-east-1"),
    )
    return Template.from_stack(sso_stack)


def _as_list(value: str | dict | list) -> list:
    return value if isinstance(value, list) else [value]


def _assert_no_wildcard_role_assumption(policy: dict, identity: str) -> None:
    for statement in _as_list(policy.get("Statement", [])):
        if statement["Effect"] != "Allow":
            continue
        action_key = "NotAction" if "NotAction" in statement else "Action"
        includes_assume_role = any(
            fnmatchcase("sts:assumerole", pattern.lower())
            for pattern in _as_list(statement[action_key])
        )
        if action_key == "NotAction":
            includes_assume_role = not includes_assume_role
        if not includes_assume_role:
            continue
        assert "NotResource" not in statement, identity
        for resource in _as_list(statement["Resource"]):
            assert isinstance(resource, str), (identity, resource)
            assert "*" not in resource and "?" not in resource, (identity, resource)


def test_campps_human_permissions_exclude_wildcard_role_assumption() -> None:
    template = synth_template()
    permissions = template.find_resources("AWS::SSO::PermissionSet")
    managed = {
        "CAMPPSQAReadOnly": ["arn:aws:iam::aws:policy/job-function/ViewOnlyAccess"]
    }
    for resource in permissions.values():
        props = resource["Properties"]
        name = props["Name"]
        _assert_no_wildcard_role_assumption(props.get("InlinePolicy", {}), name)
        if name.startswith("CAMPPS") and name != "CAMPPSProdBreakGlassAdmin":
            assert props.get("ManagedPolicies", []) == managed.get(name, []), name
            assert "CustomerManagedPolicyReferences" not in props
    # Operators use permission sets. A legacy test role or pool needs review.
    template.resource_count_is("AWS::IAM::Role", 0)
    assert not any(
        r["Type"].startswith("AWS::Cognito::")
        for r in template.to_json()["Resources"].values()
    )


def test_nonprod_deployment_and_test_roles_trust_only_their_github_subjects() -> None:
    stack = CamppsDeployRolesStack(
        App(),
        "TestNonprodDeployRoles",
        target_environment="nonprod",
        env=Environment(account="000000000000", region="us-east-1"),
    )
    template = Template.from_stack(stack)
    resources = template.to_json()["Resources"]
    assert not any(r["Type"].startswith("AWS::Cognito::") for r in resources.values())
    (provider_id,) = template.find_resources("AWS::IAM::OIDCProvider")
    host = "token.actions.githubusercontent.com"
    provider = resources[provider_id]["Properties"]
    assert provider["Url"] == f"https://{host}"
    assert provider["ClientIdList"] == ["sts.amazonaws.com"]

    test_subjects = {
        "campps-coppa-consent-gha-ci-readonly-role": [
            "repo:infiquetra/campps-coppa-consent:ref:refs/heads/main",
            "repo:infiquetra/campps-coppa-consent:pull_request",
        ],
        "campps-e2e-canary-nonprod-gha-live-proof-role": (
            "repo:infiquetra/campps-e2e-canary:environment:nonprod"
        ),
        "campps-web-app-nonprod-gha-live-test-role": (
            "repo:infiquetra/campps-web-app:environment:nonprod-live-tests"
        ),
        "campps-payments-nonprod-gha-live-check": (
            "repo:infiquetra/campps-payments:environment:nonprod-live-tests"
        ),
    }
    subjects = {
        f"campps-{service.name}-nonprod-gha-deploy-role": (
            f"repo:{service.repository}:environment:nonprod"
        )
        for service in CAMPPS_SERVICE_REPOSITORIES
        if "nonprod" in service.environments
    } | test_subjects
    roles = template.find_resources("AWS::IAM::Role")
    assert {r["Properties"]["RoleName"] for r in roles.values()} == subjects.keys()
    test_role_targets = []
    for logical_id, role in roles.items():
        props = role["Properties"]
        name = props["RoleName"]
        assert props["AssumeRolePolicyDocument"]["Statement"] == [
            {
                "Effect": "Allow",
                "Action": "sts:AssumeRoleWithWebIdentity",
                "Principal": {"Federated": {"Fn::GetAtt": [provider_id, "Arn"]}},
                "Condition": {
                    "StringEquals": {
                        f"{host}:aud": "sts.amazonaws.com",
                        f"{host}:sub": subjects[name],
                    }
                },
            }
        ], name
        if name in test_subjects:
            test_role_targets.extend([name, {"Ref": logical_id}])
            for policy in props.get("Policies", []):
                _assert_no_wildcard_role_assumption(policy["PolicyDocument"], name)
            for ref in props.get("ManagedPolicyArns", []):
                policy = resources[ref["Ref"]]["Properties"]
                _assert_no_wildcard_role_assumption(policy["PolicyDocument"], name)

    # A policy can also attach itself to a role, independently of the role resource.
    for resource in resources.values():
        props = resource.get("Properties", {})
        if resource["Type"] == "AWS::IAM::RolePolicy":
            targets = [props["RoleName"]]
        elif resource["Type"] in {"AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"}:
            targets = props.get("Roles", [])
        else:
            continue
        for target in targets:
            if target in test_role_targets:
                _assert_no_wildcard_role_assumption(
                    props["PolicyDocument"], str(target)
                )


def _developer_statements() -> list[dict]:
    resource = synth_template().to_json()["Resources"]["CamppsDeveloperPermissionSet"]
    properties = resource["Properties"]
    assert properties["Name"] == "CAMPPSDeveloper"
    assert "ManagedPolicies" not in properties
    assert "CustomerManagedPolicyReferences" not in properties
    statements = properties["InlinePolicy"]["Statement"]
    assert isinstance(statements, list)
    return statements


def test_developer_grants_only_inspection_and_package_consumption() -> None:
    statements = _developer_statements()
    grants = [s for s in statements if s["Effect"] == "Allow"]
    by_sid = {s["Sid"]: s for s in grants}
    assert len(by_sid) == len(grants) == 5
    discovery = by_sid["DiscoverWorkloadsAndReadMetrics"]
    inspection = by_sid["InspectCamppsWorkloads"]
    region = {"aws:RequestedRegion": ["us-east-1", "us-west-2"]}
    assert discovery["Resource"] == "*"
    assert discovery["Condition"] == {"StringEquals": region}
    assert set(discovery["Action"]) == {
        "cloudformation:ListStacks",
        "cloudwatch:GetMetricData",
        "cloudwatch:GetMetricStatistics",
        "cloudwatch:ListMetrics",
        "dynamodb:ListTables",
        "logs:DescribeLogGroups",
    }
    assert inspection["Condition"] == {
        "StringEquals": {**region, "aws:ResourceAccount": "${aws:PrincipalAccount}"}
    }
    assert set(inspection["Resource"]) == {
        "arn:aws:cloudformation:*:*:stack/campps-*/*",
        "arn:aws:dynamodb:*:*:table/campps-*",
        "arn:aws:lambda:*:*:function:campps-*",
        "arn:aws:logs:*:*:log-group:/aws/apigateway/campps-*",
        "arn:aws:logs:*:*:log-group:/aws/lambda/campps-*",
    }
    assert set(inspection["Action"]) == {
        "cloudformation:DescribeStackEvents",
        "cloudformation:DescribeStacks",
        "cloudformation:ListStackResources",
        "dynamodb:DescribeTable",
        "lambda:GetFunctionConcurrency",
        "lambda:ListAliases",
        "logs:DescribeLogStreams",
        "logs:FilterLogEvents",
        "logs:GetLogEvents",
        "logs:GetQueryResults",
        "logs:StartQuery",
    }

    registry = "arn:aws:codeartifact:us-east-1:477152411873"
    for sid, actions, resource in (
        (
            "GetPackageDomainToken",
            ["codeartifact:GetAuthorizationToken"],
            f"{registry}:domain/infiquetra",
        ),
        (
            "ReadPackageIndex",
            ["codeartifact:GetRepositoryEndpoint", "codeartifact:ReadFromRepository"],
            f"{registry}:repository/infiquetra/campps",
        ),
    ):
        assert by_sid[sid] == {
            "Sid": sid,
            "Effect": "Allow",
            "Action": actions,
            "Resource": resource,
        }
    assert by_sid["GetCodeArtifactBearerToken"] == {
        "Sid": "GetCodeArtifactBearerToken",
        "Effect": "Allow",
        "Action": ["sts:GetServiceBearerToken"],
        "Resource": "*",
        "Condition": {
            "StringEquals": {"sts:AWSServiceName": "codeartifact.amazonaws.com"}
        },
    }


def test_identity_operations_have_unconditional_developer_denies() -> None:
    statements = _developer_statements()
    function = (
        "arn:aws:lambda:us-east-1:000000000000:function:campps-identity-access-demo-ops"
    )
    table = "arn:aws:dynamodb:us-east-1:000000000000:table/campps-identity-access-demo"
    operations = [
        (f"dynamodb:{action}", table)
        for action in (
            "BatchWriteItem",
            "BulkPutItems",
            "DeleteItem",
            "PartiQLDelete",
            "PartiQLInsert",
            "PartiQLUpdate",
            "PutItem",
            "TransactWriteItems",
            "UpdateItem",
        )
    ]
    operations.extend(
        (action, resource)
        for action in ("lambda:InvokeFunction", "lambda:InvokeFunctionUrl")
        for resource in (function, f"{function}:example", f"{function}:2")
    )
    for action, resource in operations:
        effects = set()
        for statement in statements:
            patterns = statement["Resource"]
            if isinstance(patterns, str):
                patterns = [patterns]
            if not any(fnmatchcase(resource, pattern) for pattern in patterns):
                continue
            if "NotAction" in statement:
                matches = not fnmatchcase(
                    action.lower(), statement["NotAction"].lower()
                )
            else:
                matches = any(
                    fnmatchcase(action.lower(), a.lower()) for a in statement["Action"]
                )
            if matches:
                # Count even conditional allows. Only unconditional denies suffice.
                if statement["Effect"] == "Deny":
                    assert "Condition" not in statement
                effects.add(statement["Effect"])
        assert effects == {"Deny"}, (action, resource, effects)


def test_admin_and_production_permissions_retain_managed_access() -> None:
    resources = synth_template().find_resources("AWS::SSO::PermissionSet")
    by_name = {r["Properties"]["Name"]: r["Properties"] for r in resources.values()}
    for name, policy in (
        ("CoreAdministrator", "AdministratorAccess"),
        ("AppsAdministrator", "AdministratorAccess"),
        ("CAMPPSProdBreakGlassAdmin", "AdministratorAccess"),
        ("ReadOnlyAccess", "ReadOnlyAccess"),
    ):
        properties = by_name[name]
        assert properties["ManagedPolicies"] == [f"arn:aws:iam::aws:policy/{policy}"]
        assert "InlinePolicy" not in properties
        assert "CustomerManagedPolicyReferences" not in properties
        assert "PermissionsBoundary" not in properties


def test_prod_breakglass_permission_set_exists() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::SSO::PermissionSet",
        {
            "Name": "CAMPPSProdBreakGlassAdmin",
            "SessionDuration": "PT4H",
            "ManagedPolicies": ["arn:aws:iam::aws:policy/AdministratorAccess"],
        },
    )


def test_permission_set_names_fit_identity_center_limit() -> None:
    template_json = synth_template().to_json()
    permission_sets = [
        resource["Properties"]
        for resource in template_json["Resources"].values()
        if resource["Type"] == "AWS::SSO::PermissionSet"
    ]

    assert permission_sets
    for permission_set in permission_sets:
        assert len(permission_set["Name"]) <= 32


def test_optional_group_parameters_exist() -> None:
    template = synth_template()

    template.has_parameter("InfiquetraAdminsGroupId", {"Type": "String", "Default": ""})
    template.has_parameter("CamppsDevelopersGroupId", {"Type": "String", "Default": ""})
    template.has_parameter(
        "CamppsProdReadOnlyGroupId", {"Type": "String", "Default": ""}
    )
    template.has_parameter(
        "CamppsProdBreakGlassAdminsGroupId", {"Type": "String", "Default": ""}
    )


def test_group_assignments_target_expected_accounts() -> None:
    template = synth_template()

    template.resource_count_is("AWS::SSO::Assignment", 7)
    template.has_resource_properties(
        "AWS::SSO::Assignment",
        {
            "PrincipalType": "GROUP",
            "PrincipalId": {"Ref": "InfiquetraAdminsGroupId"},
            "TargetId": "645166163764",
            "TargetType": "AWS_ACCOUNT",
        },
    )
    template.has_resource_properties(
        "AWS::SSO::Assignment",
        {
            "PrincipalType": "GROUP",
            "PrincipalId": {"Ref": "CamppsDevelopersGroupId"},
            "TargetId": "477152411873",
            "TargetType": "AWS_ACCOUNT",
        },
    )
    template.has_resource_properties(
        "AWS::SSO::Assignment",
        {
            "PrincipalType": "GROUP",
            "PrincipalId": {"Ref": "CamppsDevelopersGroupId"},
            "TargetId": {
                "Fn::ImportValue": Match.string_like_regexp(
                    "TestOrganizationStack:ExportsOutputFnGetAttCamppsStagingAccountAccountId.*"
                )
            },
            "TargetType": "AWS_ACCOUNT",
        },
    )
    template.has_resource_properties(
        "AWS::SSO::Assignment",
        {
            "PrincipalType": "GROUP",
            "PrincipalId": {"Ref": "CamppsProdReadOnlyGroupId"},
            "TargetId": "431643435299",
            "TargetType": "AWS_ACCOUNT",
        },
    )
    template.has_resource_properties(
        "AWS::SSO::Assignment",
        {
            "PrincipalType": "GROUP",
            "PrincipalId": {"Ref": "CamppsProdBreakGlassAdminsGroupId"},
            "TargetId": "431643435299",
            "TargetType": "AWS_ACCOUNT",
        },
    )


def test_group_assignments_are_conditionally_created() -> None:
    template_json = synth_template().to_json()
    # Fixed-principal assignments are intentionally unconditional (no CfnParameter).
    unconditional_assignments = {
        "CamppsQaNonprodAssignment",
        "CaliberNonProdOperatorAdminAssignment",
    }
    assignment_resources = [
        resource
        for logical_id, resource in template_json["Resources"].items()
        if resource["Type"] == "AWS::SSO::Assignment"
        and logical_id not in unconditional_assignments
    ]

    assert assignment_resources
    for resource in assignment_resources:
        assert "Condition" in resource
        assert resource["Condition"].endswith("Provided")


def test_caliber_nonprod_operator_admin_assignment_targets_caliber_nonprod() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::SSO::Assignment",
        {
            "PrincipalType": "USER",
            "PrincipalId": "90676975b4-c8e7f90d-ea45-4f5e-9715-bb483f59c11c",
            "PermissionSetArn": (
                "arn:aws:sso:::permissionSet/ssoins-7223f05fc9da6e24/ps-4908f02414180aa1"
            ),
            "TargetId": {
                "Fn::ImportValue": Match.string_like_regexp(
                    "TestOrganizationStack:ExportsOutputFnGetAttCaliberNonProdAccountAccountId.*"
                )
            },
            "TargetType": "AWS_ACCOUNT",
        },
    )


def test_core_admin_assignment_uses_core_admin_permission_set() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::SSO::Assignment",
        {
            "PrincipalId": {"Ref": "InfiquetraAdminsGroupId"},
            "PermissionSetArn": {
                "Fn::GetAtt": [
                    Match.string_like_regexp("CoreAdminPermissionSet.*"),
                    "PermissionSetArn",
                ]
            },
        },
    )


def test_campps_qa_permission_set_is_four_hour_view_only() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::SSO::PermissionSet",
        {
            "Name": "CAMPPSQAReadOnly",
            "SessionDuration": "PT4H",
            "ManagedPolicies": ["arn:aws:iam::aws:policy/job-function/ViewOnlyAccess"],
        },
    )


def test_campps_qa_assignment_targets_only_nonprod() -> None:
    template_json = synth_template().to_json()
    resources = template_json["Resources"]
    qa_logical_ids = [
        logical_id
        for logical_id, resource in resources.items()
        if resource["Type"] == "AWS::SSO::PermissionSet"
        and resource["Properties"]["Name"] == "CAMPPSQAReadOnly"
    ]
    assert len(qa_logical_ids) == 1
    qa_assignments = [
        resource
        for resource in resources.values()
        if resource["Type"] == "AWS::SSO::Assignment"
        and resource["Properties"]["PermissionSetArn"]
        == {"Fn::GetAtt": [qa_logical_ids[0], "PermissionSetArn"]}
    ]

    assert len(qa_assignments) == 1
    assert qa_assignments[0]["Properties"]["TargetId"] == "477152411873"
    assert qa_assignments[0]["Properties"]["PrincipalId"] == (
        "5458e4b8-2051-700c-0959-b2b12771a084"
    )
    assert qa_assignments[0]["Properties"]["PrincipalType"] == "GROUP"
    assert "Condition" not in qa_assignments[0]


def _qa_policy_statements() -> list[dict]:
    import json

    resources = synth_template().to_json()["Resources"]
    qa = next(
        r
        for r in resources.values()
        if r["Type"] == "AWS::SSO::PermissionSet"
        and r["Properties"]["Name"] == "CAMPPSQAReadOnly"
    )
    policy = qa["Properties"]["InlinePolicy"]
    policy = json.loads(policy) if isinstance(policy, str) else policy
    statements: list[dict] = policy["Statement"]
    return statements


def test_campps_qa_s3_read_exception_is_limited_to_qa_mail_bucket() -> None:
    bucket_arn = "arn:aws:s3:::infiquetra-campps-qa-mail-477152411873"
    statements = _qa_policy_statements()

    s3_allows = [
        s
        for s in statements
        if s["Effect"] == "Allow" and any(str(a).startswith("s3:") for a in s["Action"])
    ]
    assert len(s3_allows) == 1
    assert sorted(s3_allows[0]["Action"]) == ["s3:GetObject", "s3:ListBucket"]
    assert sorted(s3_allows[0]["Resource"]) == [bucket_arn, f"{bucket_arn}/*"]

    get_object_denies = [
        s
        for s in statements
        if s["Effect"] == "Deny"
        and any(str(a).startswith("s3:GetObject") for a in s["Action"])
    ]
    assert len(get_object_denies) == 1
    assert "Resource" not in get_object_denies[0]
    assert get_object_denies[0]["NotResource"] == [f"{bucket_arn}/*"]


def test_campps_qa_group_is_not_a_parameter() -> None:
    template_json = synth_template().to_json()

    assert "CamppsQaGroupId" not in template_json.get("Parameters", {})
    assert "CamppsQaGroupIdProvided" not in template_json.get("Conditions", {})


def test_campps_qa_lambda_invoke_exception_is_limited_to_qa_mail_reader() -> None:
    reader_arn = "arn:aws:lambda:us-east-1:477152411873:function:campps-qa-mail-reader"
    statements = _qa_policy_statements()

    lambda_allows = [
        s
        for s in statements
        if s["Effect"] == "Allow"
        and any(str(a).startswith("lambda:") for a in s["Action"])
    ]
    assert sorted(a for s in lambda_allows for a in s["Action"]) == [
        "lambda:InvokeFunction",
        "lambda:InvokeFunctionUrl",
    ]
    for s in lambda_allows:
        assert s["Resource"] == [reader_arn, f"{reader_arn}:*"]
    invoke = next(s for s in lambda_allows if s["Action"] == ["lambda:InvokeFunction"])
    assert invoke["Condition"] == {"Bool": {"lambda:InvokedViaFunctionUrl": "true"}}

    invoke_denies = [
        s
        for s in statements
        if s["Effect"] == "Deny"
        and any(a in ("lambda:InvokeFunction", "lambda:*") for a in s["Action"])
    ]
    assert len(invoke_denies) == 1
    assert invoke_denies[0]["NotResource"] == [reader_arn, f"{reader_arn}:*"]
    assert not any(
        "lambda:InvokeFunctionUrl" in s["Action"]
        for s in statements
        if s["Effect"] == "Deny"
    )


FEDERATION_OUTPUTS = {
    "WorkOsSamlIdpIssuerUrl": "WorkOsSamlIssuer",
    "WorkOsSamlIdpSignInUrl": "WorkOsSamlSignInUrl",
    "IdentityCenterScimEndpointUrl": "WorkOsScimTargetEndpoint",
}


def test_every_parameter_defaults_to_empty_for_the_unattended_deploy() -> None:
    parameters = synth_template().to_json()["Parameters"]

    for name, parameter in parameters.items():
        if name != "BootstrapVersion":
            assert parameter.get("Default") == "", name


def test_workos_federation_readiness_is_optional_public_metadata() -> None:
    template_json = synth_template().to_json()
    outputs = template_json["Outputs"]

    for parameter, output in FEDERATION_OUTPUTS.items():
        assert template_json["Parameters"][parameter]["Default"] == ""
        condition = f"{parameter}Provided"
        assert template_json["Conditions"][condition] == {
            "Fn::Not": [{"Fn::Equals": [{"Ref": parameter}, ""]}]
        }
        assert outputs[output]["Value"] == {"Ref": parameter}
        assert outputs[output]["Condition"] == condition

    assert outputs["IdentityCenterInstanceArn"]["Value"] == (
        "arn:aws:sso:::instance/ssoins-7223f05fc9da6e24"
    )
    prerequisite = outputs["WorkOsFederationPrerequisite"]["Value"]
    for required in ("SAML 2.0", "SCIM", "before", "OAuth/OIDC, not SAML"):
        assert required in prerequisite

    # Readiness metadata only: it is never consumed by a resource.
    resources = str(template_json["Resources"])
    for parameter in FEDERATION_OUTPUTS:
        assert parameter not in resources


def test_workos_federation_parameters_refuse_secret_material() -> None:
    parameters = synth_template().to_json()["Parameters"]
    token = "x" * 32
    pem = f"-----BEGIN CERTIFICATE-----\n{token}\n-----END CERTIFICATE-----"

    for name in FEDERATION_OUTPUTS:
        pattern = parameters[name]["AllowedPattern"]
        for accepted in (
            "",
            "https://idp.example.com/saml/abc_123",
            "https://scim.us-east-1.amazonaws.com/AbC-123/scim/v2/",
        ):
            assert re.fullmatch(pattern, accepted), (name, accepted)
        for rejected in (
            token,
            f"Bearer {token}",
            pem,
            "http://idp.example.com/saml",
            f"https://user:{token}@idp.example.com/saml",
            f"https://idp.example.com/saml?access_token={token}",
            f"https://idp.example.com/saml#{token}",
        ):
            assert not re.fullmatch(pattern, rejected), (name, rejected)
