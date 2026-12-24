"""Unit tests for CAMPPS service deploy role generation."""

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Iterable
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import pytest
from aws_cdk import App, Environment
from aws_cdk.assertions import Template

from infiquetra_aws_infra.campps_deploy_roles_stack import (
    COPPA_CONSENT_CI_READONLY_POLICY_NAME,
    COPPA_CONSENT_CI_READONLY_ROLE_NAME,
    COPPA_CONSENT_CI_READONLY_SUBJECTS,
    PAYMENTS_LIVE_CHECK_ROLE_NAME,
    PAYMENTS_LIVE_CHECK_ROLE_POLICY_NAME,
    PLATFORM_E2E_CANARY_HEALTH_FUNCTION_NAME,
    PLATFORM_E2E_CANARY_STACK_NAME,
    WEB_APP_LIVE_TEST_POLICY_NAME,
    WEB_APP_LIVE_TEST_ROLE_NAME,
    WEB_APP_LIVE_TEST_SUBJECT,
    CamppsDeployRolesStack,
)
from infiquetra_aws_infra.campps_service_registry import (
    CAMPPS_SERVICE_REPOSITORIES,
    DeployEnvironment,
    ServiceRepository,
)

DEPLOY_ENVIRONMENTS: tuple[DeployEnvironment, ...] = (
    "nonprod",
    "staging",
    "production",
)


def test_bootstrap_app_emits_all_three_workload_templates(tmp_path: Path) -> None:
    subprocess.run(
        [sys.executable, "app_campps_bootstrap.py"],
        cwd=Path(__file__).parents[2],
        env={**os.environ, "CDK_OUTDIR": str(tmp_path)},
        check=True,
    )
    artifacts = json.loads((tmp_path / "manifest.json").read_text())["artifacts"]
    stacks = {
        name: artifact
        for name, artifact in artifacts.items()
        if artifact["type"] == "aws:cloudformation:stack"
    }
    accounts = {
        "CamppsNonProdDeployRolesStack": "477152411873",
        "CamppsStagingDeployRolesStack": "050922968859",
        "CamppsProductionDeployRolesStack": "431643435299",
    }
    assert stacks.keys() == accounts.keys()
    for name, account in accounts.items():
        assert stacks[name]["environment"] == f"aws://{account}/us-east-1"
        template = tmp_path / stacks[name]["properties"]["templateFile"]
        assert json.loads(template.read_text())["Resources"]


def synth_template(target_environment: DeployEnvironment = "nonprod") -> Template:
    return synth_template_for_repositories(
        ServiceRepository(
            name="identity-access",
            repository="infiquetra/campps-identity-access",
        ),
        target_environment=target_environment,
    )


def synth_template_for_repositories(
    *service_repositories: ServiceRepository,
    target_environment: DeployEnvironment = "nonprod",
) -> Template:
    app = App()
    stack = CamppsDeployRolesStack(
        app,
        "TestCamppsDeployRolesStack",
        target_environment=target_environment,
        service_repositories=service_repositories,
        env=Environment(account="477152411873", region="us-east-1"),
    )
    return Template.from_stack(stack)


def find_deploy_role(template: Template, role_name: str) -> dict[str, Any]:
    roles = template.find_resources("AWS::IAM::Role")
    matching_roles = [
        role
        for role in roles.values()
        if role.get("Properties", {}).get("RoleName") == role_name
    ]

    assert len(matching_roles) == 1, roles
    return dict(matching_roles[0])


def get_assume_role_statement(role: dict[str, Any]) -> dict[str, Any]:
    statements = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]

    assert len(statements) == 1, statements
    assert statements[0].get("Action") == "sts:AssumeRoleWithWebIdentity"
    return dict(statements[0])


def assert_deploy_role_trust(
    template: Template,
    *,
    role_name: str,
    target_environment: str,
) -> None:
    role = find_deploy_role(template, role_name)
    statement = get_assume_role_statement(role)

    assert statement["Effect"] == "Allow"
    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"

    string_equals = statement["Condition"]["StringEquals"]
    assert (
        string_equals["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com"
    )
    assert string_equals["token.actions.githubusercontent.com:sub"] == (
        f"repo:infiquetra/campps-identity-access:environment:{target_environment}"
    )

    principal = statement["Principal"]
    assert "Federated" in principal


def normalize_actions(actions: Any) -> Iterable[str]:
    if isinstance(actions, str):
        return (actions,)

    if isinstance(actions, Iterable):
        return tuple(actions)

    return ()


def normalize_resources(resources: Any) -> Iterable[str]:
    if isinstance(resources, str):
        return (resources,)

    if isinstance(resources, Iterable):
        return tuple(resources)

    return ()


def policy_documents(template: Template) -> Iterable[dict[str, Any]]:
    managed_policies = template.find_resources("AWS::IAM::ManagedPolicy")
    for policy in managed_policies.values():
        yield policy["Properties"]["PolicyDocument"]

    roles = template.find_resources("AWS::IAM::Role")
    for role in roles.values():
        for policy in role.get("Properties", {}).get("Policies", []):
            yield policy["PolicyDocument"]

    policies = template.find_resources("AWS::IAM::Policy")
    for policy in policies.values():
        yield policy["Properties"]["PolicyDocument"]


def managed_policy_document_sizes(template: Template) -> dict[str, int]:
    managed_policies = template.find_resources("AWS::IAM::ManagedPolicy")
    return {
        policy["Properties"].get("ManagedPolicyName", logical_id): len(
            json.dumps(
                policy["Properties"]["PolicyDocument"],
                separators=(",", ":"),
            )
        )
        for logical_id, policy in managed_policies.items()
    }


# The canonical CAMPPS deployable set, grounded in campps-context-library
# phase-1a-build-program.md (KTD1): 10 serverless-api backends + the web-app
# frontend. Membership equality is asserted exactly so adding/removing a
# service is a deliberate, reviewed change.
CANONICAL_SERVICE_REPOSITORIES: tuple[ServiceRepository, ...] = (
    ServiceRepository(
        name="platform",
        repository="infiquetra/campps-platform",
        deploy_profile="platform-foundation",
    ),
    ServiceRepository(
        name="contracts",
        repository="infiquetra/campps-contracts",
        deploy_profile="codeartifact-publish",
    ),
    ServiceRepository(
        name="identity-access",
        repository="infiquetra/campps-identity-access",
    ),
    ServiceRepository(
        name="tenant-setup",
        repository="infiquetra/campps-tenant-setup",
    ),
    ServiceRepository(
        name="coppa-consent",
        repository="infiquetra/campps-coppa-consent",
    ),
    ServiceRepository(
        name="registration",
        repository="infiquetra/campps-registration",
    ),
    ServiceRepository(
        name="payments",
        repository="infiquetra/campps-payments",
    ),
    ServiceRepository(
        name="health-forms",
        repository="infiquetra/campps-health-forms",
    ),
    ServiceRepository(
        name="activities-achievements",
        repository="infiquetra/campps-activities-achievements",
    ),
    ServiceRepository(
        name="staff-management",
        repository="infiquetra/campps-staff-management",
    ),
    ServiceRepository(
        name="web-app",
        repository="infiquetra/campps-web-app",
        deploy_profile="web-app",
    ),
    # Byte-for-byte mirror of the campps-platform#24 E2E deploy fixture in
    # CAMPPS_SERVICE_REPOSITORIES. NOT a product service: nonprod-only (KTD2),
    # default serverless-api profile (KTD4). It is excluded from the product-set
    # assertions below via FIXTURE_SERVICE_NAMES, but kept in this exact-equality
    # mirror so any unexpected registry drift still fails the suite.
    ServiceRepository(
        name="e2e-canary",
        repository="infiquetra/campps-e2e-canary",
        environments=("nonprod",),
    ),
)

# The 10 deployable backends are all serverless-api except the two
# special-profile services (platform, contracts).
EXPECTED_SERVERLESS_API_BACKENDS = frozenset(
    {
        "identity-access",
        "tenant-setup",
        "coppa-consent",
        "registration",
        "payments",
        "health-forms",
        "activities-achievements",
        "staff-management",
    }
)

# Registered repositories that are E2E/deploy fixtures rather than product
# services. They are deliberately excluded from the product-set assertions
# (backend count, three-environment coverage, serverless-profile set) and are
# asserted separately for their fixture-specific scoping. See campps-platform#24
# KTD3: name-based exclusion is cheapest-correct for a single fixture; promote to
# a typed marker on ServiceRepository when a second fixture appears.
FIXTURE_SERVICE_NAMES = frozenset({"e2e-canary"})


def test_registry_membership_equals_canonical_set() -> None:
    assert CAMPPS_SERVICE_REPOSITORIES == CANONICAL_SERVICE_REPOSITORIES


def test_registry_has_ten_backends_plus_web_app() -> None:
    backends = [
        service
        for service in CAMPPS_SERVICE_REPOSITORIES
        if service.deploy_profile != "web-app"
        and service.name not in FIXTURE_SERVICE_NAMES
    ]
    web_apps = [
        service
        for service in CAMPPS_SERVICE_REPOSITORIES
        if service.deploy_profile == "web-app"
    ]

    assert len(backends) == 10, [service.name for service in backends]
    assert [service.name for service in web_apps] == ["web-app"]


def test_every_service_repository_targets_all_three_environments() -> None:
    for service in CAMPPS_SERVICE_REPOSITORIES:
        if service.name in FIXTURE_SERVICE_NAMES:
            continue
        assert service.environments == ("nonprod", "staging", "production"), service


def test_e2e_canary_fixture_is_nonprod_only() -> None:
    canary = next(
        service
        for service in CAMPPS_SERVICE_REPOSITORIES
        if service.name == "e2e-canary"
    )
    assert canary.environments == ("nonprod",), canary
    assert canary.deploy_profile == "serverless-api", canary


def test_serverless_api_backends_use_default_profile() -> None:
    serverless_backends = {
        service.name
        for service in CAMPPS_SERVICE_REPOSITORIES
        if service.deploy_profile == "serverless-api"
        and service.name not in FIXTURE_SERVICE_NAMES
    }
    assert serverless_backends == EXPECTED_SERVERLESS_API_BACKENDS


def test_deploy_role_uses_service_and_environment_name() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::IAM::Role",
        {"RoleName": "campps-identity-access-nonprod-gha-deploy-role"},
    )


PROFILE_REPRESENTATIVE_REPOSITORIES: tuple[ServiceRepository, ...] = (
    ServiceRepository(
        name="identity-access",
        repository="infiquetra/campps-identity-access",
    ),
    ServiceRepository(
        name="platform",
        repository="infiquetra/campps-platform",
        deploy_profile="platform-foundation",
    ),
    ServiceRepository(
        name="contracts",
        repository="infiquetra/campps-contracts",
        deploy_profile="codeartifact-publish",
    ),
    ServiceRepository(
        name="web-app",
        repository="infiquetra/campps-web-app",
        deploy_profile="web-app",
    ),
)

IAM_MANAGED_POLICY_SIZE_LIMIT = 6144


def test_managed_policy_documents_fit_iam_size_limit() -> None:
    policy_sizes: dict[str, dict[str, int]] = {}

    for repository in PROFILE_REPRESENTATIVE_REPOSITORIES:
        for environment in DEPLOY_ENVIRONMENTS:
            template = synth_template_for_repositories(
                repository, target_environment=environment
            )
            key = f"{repository.deploy_profile}/{environment}"
            policy_sizes[key] = managed_policy_document_sizes(template)

    violations = {
        key: {
            policy_name: size
            for policy_name, size in environment_sizes.items()
            if size > IAM_MANAGED_POLICY_SIZE_LIMIT
        }
        for key, environment_sizes in policy_sizes.items()
    }

    assert not any(violations.values()), violations


def test_deploy_role_trust_is_exact_repo_and_environment() -> None:
    template = synth_template()

    assert_deploy_role_trust(
        template,
        role_name="campps-identity-access-nonprod-gha-deploy-role",
        target_environment="nonprod",
    )


def test_production_role_uses_production_environment_subject() -> None:
    template = synth_template(target_environment="production")

    template.has_resource_properties(
        "AWS::IAM::Role",
        {"RoleName": "campps-identity-access-production-gha-deploy-role"},
    )
    assert_deploy_role_trust(
        template,
        role_name="campps-identity-access-production-gha-deploy-role",
        target_environment="production",
    )


def test_staging_role_uses_staging_environment_subject() -> None:
    template = synth_template(target_environment="staging")

    template.has_resource_properties(
        "AWS::IAM::Role",
        {"RoleName": "campps-identity-access-staging-gha-deploy-role"},
    )
    assert_deploy_role_trust(
        template,
        role_name="campps-identity-access-staging-gha-deploy-role",
        target_environment="staging",
    )


def test_deploy_policy_includes_scoped_cdk_change_set_access() -> None:
    template = synth_template()
    change_set_statements: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            resources = statement.get("Resource", [])
            if "cdk-deploy-change-set/*" not in str(resources):
                continue

            change_set_statements.append(statement)
            if any(resource == "*" for resource in normalize_resources(resources)):
                violations.append(statement)

    assert change_set_statements
    assert not violations, violations


def test_deploy_policy_excludes_organization_and_sso_actions() -> None:
    template = synth_template()
    forbidden_service_prefixes = ("organizations", "sso", "sso-admin", "identitystore")
    forbidden_actions: list[str] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            assert "NotAction" not in statement, statement

            for action in normalize_actions(statement.get("Action", [])):
                normalized_action = action.strip().lower()
                service_prefix = normalized_action.split(":", maxsplit=1)[0]
                uses_forbidden_service = service_prefix in forbidden_service_prefixes
                if "*" in normalized_action or uses_forbidden_service:
                    forbidden_actions.append(action)

    assert not forbidden_actions, forbidden_actions


def test_sensitive_mutating_actions_do_not_use_unscoped_wildcard_resources() -> None:
    template = synth_template()
    sensitive_services = {
        "cloudformation",
        "dynamodb",
        "events",
        "iam",
        "kms",
        "lambda",
        "logs",
        "s3",
        "secretsmanager",
        "sqs",
        "ssm",
    }
    read_only_verbs = (
        "describe",
        "get",
        "list",
    )
    wildcard_resource_allowlist = {
        "cloudformation:validatetemplate": False,
        "kms:createkey": True,
        "ssm:describeparameters": True,
    }
    violations: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            resources = tuple(normalize_resources(statement.get("Resource", [])))
            if "*" not in resources:
                continue

            conditions = statement.get("Condition", {})
            for action in normalize_actions(statement.get("Action", [])):
                normalized_action = action.strip().lower()
                service_prefix, action_name = normalized_action.split(":", maxsplit=1)
                writes_account_metric_namespace = (
                    normalized_action == "cloudwatch:putmetricdata"
                )
                is_sensitive_mutating_action = (
                    service_prefix in sensitive_services
                    and not action_name.startswith(read_only_verbs)
                    and not writes_account_metric_namespace
                )
                if not is_sensitive_mutating_action:
                    continue

                requires_condition = wildcard_resource_allowlist.get(normalized_action)
                if requires_condition is None:
                    violations.append({"action": action, "statement": statement})
                    continue

                if requires_condition and not conditions:
                    violations.append({"action": action, "statement": statement})

    assert not violations, violations


def test_cdk_assets_access_is_pinned_to_workload_bootstrap_bucket() -> None:
    template = synth_template()
    bucket_management_actions = {
        "s3:createbucket",
        "s3:deleteobject",
        "s3:putbucketencryption",
        "s3:putbucketpolicy",
        "s3:putbucketpublicaccessblock",
        "s3:putbucketversioning",
    }
    violations: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            normalized_actions = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            if normalized_actions & bucket_management_actions:
                violations.append(statement)
                continue

            if any(action.startswith("s3:") for action in normalized_actions):
                resources = tuple(normalize_resources(statement.get("Resource", [])))
                broad_resources = {"*", "arn:aws:s3:::cdk-*"}
                if any(resource in broad_resources for resource in resources):
                    violations.append(statement)

    assert not violations, violations


def test_api_gateway_write_actions_are_tag_constrained() -> None:
    template = synth_template()
    api_gateway_write_actions = {
        "apigateway:delete",
        "apigateway:patch",
        "apigateway:post",
        "apigateway:put",
    }
    create_statements: list[dict[str, Any]] = []
    steady_state_statements: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            normalized_actions = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            if normalized_actions.isdisjoint(api_gateway_write_actions):
                continue

            conditions = statement.get("Condition", {})
            string_equals = conditions.get("StringEquals", {})
            if string_equals == {
                "aws:RequestTag/Service": "identity-access",
                "aws:RequestTag/Environment": "nonprod",
            }:
                create_statements.append(statement)
                if conditions.get("ForAllValues:StringEquals") != {
                    "aws:TagKeys": ["Service", "Environment"]
                }:
                    violations.append(statement)
                if "/restapis" not in str(statement.get("Resource")):
                    violations.append(statement)
                continue

            if string_equals == {
                "aws:ResourceTag/Service": "identity-access",
                "aws:ResourceTag/Environment": "nonprod",
            }:
                steady_state_statements.append(statement)
                continue

            violations.append(statement)

    assert create_statements
    assert steady_state_statements
    assert not violations, violations


def test_api_gateway_reads_include_rest_api_collection() -> None:
    template = synth_template()
    read_statements: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            normalized_actions = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            if normalized_actions == {"apigateway:get"}:
                read_statements.append(statement)

    assert read_statements
    assert any(
        "/restapis" in str(statement.get("Resource")) for statement in read_statements
    )


def test_app_permissions_boundary_is_created_for_service_roles() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::IAM::ManagedPolicy",
        {"ManagedPolicyName": ("campps-identity-access-nonprod-permissions-boundary")},
    )


def test_iam_mutation_cannot_target_deploy_identity_resources() -> None:
    template = synth_template()
    deploy_identity_fragments = (
        "campps-identity-access-nonprod-gha-deploy-role",
        "campps-identity-access-nonprod-gha-deploy-policy",
        "campps-identity-access-nonprod-permissions-boundary",
    )
    iam_mutation_actions = {
        "iam:attachrolepolicy",
        "iam:createpolicyversion",
        "iam:putrolepolicy",
        "iam:setdefaultpolicyversion",
        "iam:updateassumerolepolicy",
    }
    violations: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            normalized_actions = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            if normalized_actions.isdisjoint(iam_mutation_actions):
                continue

            for resource in normalize_resources(statement.get("Resource", [])):
                if any(fragment in resource for fragment in deploy_identity_fragments):
                    violations.append({"resource": resource, "statement": statement})

    assert not violations, violations


def test_app_roles_require_permissions_boundary() -> None:
    template = synth_template()
    create_role_statements: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            normalized_actions = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            if "iam:createrole" in normalized_actions:
                create_role_statements.append(statement)

    assert create_role_statements
    for statement in create_role_statements:
        assert statement["Resource"] == {
            "Fn::Join": [
                "",
                [
                    "arn:",
                    {"Ref": "AWS::Partition"},
                    ":iam::477152411873:role/campps-identity-access-nonprod-app-*",
                ],
            ]
        }
        boundary_condition = statement["Condition"]["StringEquals"][
            "iam:PermissionsBoundary"
        ]
        assert boundary_condition == {
            "Ref": next(
                logical_id
                for logical_id, policy in template.find_resources(
                    "AWS::IAM::ManagedPolicy"
                ).items()
                if policy["Properties"].get("ManagedPolicyName")
                == "campps-identity-access-nonprod-permissions-boundary"
            )
        }


def test_only_create_role_uses_permissions_boundary_condition() -> None:
    template = synth_template()
    violations: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            condition = statement.get("Condition", {})
            if "iam:PermissionsBoundary" not in condition.get("StringEquals", {}):
                continue

            normalized_actions = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            if normalized_actions != {"iam:createrole"}:
                violations.append(statement)

    assert not violations, violations


def test_attach_role_policy_is_limited_to_service_app_policies() -> None:
    template = synth_template()
    attach_policy_statements: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            normalized_actions = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            if "iam:attachrolepolicy" in normalized_actions:
                attach_policy_statements.append(statement)

    assert attach_policy_statements
    for statement in attach_policy_statements:
        assert statement["Condition"]["ArnLike"]["iam:PolicyARN"] == {
            "Fn::Join": [
                "",
                [
                    "arn:",
                    {"Ref": "AWS::Partition"},
                    ":iam::477152411873:policy/campps-identity-access-nonprod-app-*",
                ],
            ]
        }


def test_pass_role_is_scoped_to_serverless_services() -> None:
    template = synth_template()
    pass_role_statements: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            normalized_actions = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            if statement.get("Sid") == "CdkBootstrapPassExecRole":
                continue
            if "iam:passrole" in normalized_actions:
                pass_role_statements.append(statement)

    assert pass_role_statements
    for statement in pass_role_statements:
        resources = tuple(normalize_resources(statement.get("Resource", [])))
        assert "*" not in resources
        assert all("-gha-deploy-" not in resource for resource in resources)
        assert all("permissions-boundary" not in resource for resource in resources)
        assert statement["Condition"]["StringEquals"]["iam:PassedToService"] == [
            "apigateway.amazonaws.com",
            "cloudformation.amazonaws.com",
            "events.amazonaws.com",
            "lambda.amazonaws.com",
        ]


def test_lambda_permission_grants_are_limited_to_serverless_principals() -> None:
    template = synth_template()
    grant_statements: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            normalized_actions = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            if "lambda:addpermission" not in normalized_actions:
                continue

            grant_statements.append(statement)
            if statement["Condition"]["StringEquals"].get("lambda:Principal") != [
                "apigateway.amazonaws.com",
                "events.amazonaws.com",
            ]:
                violations.append(statement)

    assert grant_statements
    assert not violations, violations


def test_cdk_bootstrap_version_read_is_scoped_to_bootstrap_parameter() -> None:
    template = synth_template()
    bootstrap_statements: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []

    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            normalized_actions = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            resource = statement.get("Resource", [])
            if "cdk-bootstrap/hnb659fds/version" not in str(resource):
                continue

            bootstrap_statements.append(statement)
            if normalized_actions != {"ssm:getparameter"}:
                violations.append(statement)
            if resource == "*":
                violations.append(statement)

    assert bootstrap_statements
    assert not violations, violations


def test_stack_creates_oidc_provider_for_workload_account() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::IAM::OIDCProvider",
        {
            "Url": "https://token.actions.githubusercontent.com",
            "ClientIdList": ["sts.amazonaws.com"],
        },
    )


def collect_actions(template: Template) -> set[str]:
    actions: set[str] = set()
    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            for action in normalize_actions(statement.get("Action", [])):
                actions.add(action)
    return actions


def statements_for_action(template: Template, action_name: str) -> list[dict[str, Any]]:
    matching: list[dict[str, Any]] = []
    for policy_document in policy_documents(template):
        for statement in policy_document["Statement"]:
            normalized = {
                action.strip().lower()
                for action in normalize_actions(statement.get("Action", []))
            }
            if action_name in normalized:
                matching.append(statement)
    return matching


def test_every_campps_profile_includes_codeartifact_consume_grant() -> None:
    profiles = (
        ServiceRepository(
            name="identity-access", repository="infiquetra/campps-identity-access"
        ),
        ServiceRepository(
            name="platform",
            repository="infiquetra/campps-platform",
            deploy_profile="platform-foundation",
        ),
        ServiceRepository(
            name="contracts",
            repository="infiquetra/campps-contracts",
            deploy_profile="codeartifact-publish",
        ),
    )

    for repository in profiles:
        template = synth_template_for_repositories(repository)
        actions = {action.lower() for action in collect_actions(template)}
        assert "codeartifact:getauthorizationtoken" in actions, repository
        assert "codeartifact:getrepositoryendpoint" in actions, repository
        assert "codeartifact:readfromrepository" in actions, repository
        assert "sts:getservicebearertoken" in actions, repository


def test_every_campps_profile_can_assume_cdk_bootstrap_roles() -> None:
    """Every deploy profile must be able to use the CDK modern-bootstrap
    deploy/file-publishing/image-publishing/lookup roles and pass the
    bootstrap cfn-exec role, scoped to the hnb659fds qualifier in this
    account/region only."""
    expected_assume_resource = (
        "arn:aws:iam::477152411873:role/cdk-hnb659fds-*-477152411873-us-east-1"
    )
    expected_cfn_exec_resource = (
        "arn:aws:iam::477152411873:role/"
        "cdk-hnb659fds-cfn-exec-role-477152411873-us-east-1"
    )

    for repository in PROFILE_REPRESENTATIVE_REPOSITORIES:
        for environment in DEPLOY_ENVIRONMENTS:
            template = synth_template_for_repositories(
                repository, target_environment=environment
            )

            assume_statements = [
                statement
                for policy_document in policy_documents(template)
                for statement in policy_document["Statement"]
                if statement.get("Sid") == "CdkBootstrapAssumeRoles"
            ]
            assert assume_statements, (repository, environment)
            for statement in assume_statements:
                assert set(normalize_actions(statement["Action"])) == {
                    "sts:AssumeRole"
                }, statement
                resources = tuple(normalize_resources(statement["Resource"]))
                assert expected_assume_resource in resources, statement
                assert "*" not in resources, statement

            pass_statements = [
                statement
                for policy_document in policy_documents(template)
                for statement in policy_document["Statement"]
                if statement.get("Sid") == "CdkBootstrapPassExecRole"
            ]
            assert pass_statements, (repository, environment)
            for statement in pass_statements:
                assert set(normalize_actions(statement["Action"])) == {
                    "iam:PassRole"
                }, statement
                resources = tuple(normalize_resources(statement["Resource"]))
                assert expected_cfn_exec_resource in resources, statement
                assert "*" not in resources, statement


def test_platform_foundation_role_can_create_scoped_platform_resources() -> None:
    template = synth_template_for_repositories(
        ServiceRepository(
            name="platform",
            repository="infiquetra/campps-platform",
            deploy_profile="platform-foundation",
        )
    )

    create_role = statements_for_action(template, "iam:createrole")
    assert create_role
    assert any(
        "campps-platform-nonprod-*" in str(statement.get("Resource"))
        for statement in create_role
    )
    assert all(
        "iam:PermissionsBoundary"
        in statement.get("Condition", {}).get("StringEquals", {})
        for statement in create_role
    )

    create_key = statements_for_action(template, "kms:createkey")
    assert create_key

    create_domain = statements_for_action(template, "codeartifact:createdomain")
    assert create_domain
    assert any(
        ":domain/infiquetra" in str(statement.get("Resource"))
        for statement in create_domain
    )

    create_repo = statements_for_action(template, "codeartifact:createrepository")
    assert create_repo
    assert any(
        ":repository/infiquetra/campps" in str(statement.get("Resource"))
        for statement in create_repo
    )


def test_platform_foundation_policy_is_split_under_iam_size_limit() -> None:
    template = synth_template_for_repositories(
        ServiceRepository(
            name="platform",
            repository="infiquetra/campps-platform",
            deploy_profile="platform-foundation",
        )
    )

    sizes = managed_policy_document_sizes(template)
    split_names = {
        "campps-platform-nonprod-gha-deploy-policy",
        "campps-platform-nonprod-gha-runtime-policy",
        "campps-platform-nonprod-gha-data-policy",
    }
    deploy_policy_sizes = {
        name: size for name, size in sizes.items() if name in split_names
    }

    assert set(deploy_policy_sizes) == split_names, deploy_policy_sizes
    for name, size in deploy_policy_sizes.items():
        assert size < IAM_MANAGED_POLICY_SIZE_LIMIT, (name, size)


def test_platform_foundation_split_preserves_key_abilities() -> None:
    template = synth_template_for_repositories(
        ServiceRepository(
            name="platform",
            repository="infiquetra/campps-platform",
            deploy_profile="platform-foundation",
        )
    )
    actions = {action.lower() for action in collect_actions(template)}

    assert "events:createeventbus" in actions
    assert "kms:createkey" in actions
    assert "iam:createrole" in actions
    assert "codeartifact:createdomain" in actions
    assert "codeartifact:createrepository" in actions
    assert "cloudwatch:putdashboard" in actions
    assert "logs:createloggroup" in actions
    assert "ssm:getparametersbypath" in actions

    ssm_put = statements_for_action(template, "ssm:putparameter")
    assert ssm_put
    assert any(
        "campps/platform/nonprod/*" in str(statement.get("Resource"))
        for statement in ssm_put
    )

    create_role = statements_for_action(template, "iam:createrole")
    assert create_role
    assert all(
        "iam:PermissionsBoundary"
        in statement.get("Condition", {}).get("StringEquals", {})
        for statement in create_role
    )


def test_platform_foundation_can_read_platform_ssm_namespace_by_path() -> None:
    template = synth_template_for_repositories(
        ServiceRepository(
            name="platform",
            repository="infiquetra/campps-platform",
            deploy_profile="platform-foundation",
        )
    )

    get_by_path = statements_for_action(template, "ssm:getparametersbypath")
    assert get_by_path
    resources = [str(statement.get("Resource")) for statement in get_by_path]
    assert any("campps/platform/nonprod" in resource for resource in resources)
    assert any("campps/platform/nonprod/*" in resource for resource in resources)
    for statement in get_by_path:
        resource = str(statement.get("Resource"))
        assert "campps/identity-access/nonprod" not in resource, statement
        assert "campps/contracts/nonprod" not in resource, statement
        assert statement.get("Resource") != "*", statement


def test_serverless_api_can_read_shared_platform_ssm_namespace() -> None:
    template = synth_template_for_repositories(
        ServiceRepository(
            name="tenant-setup",
            repository="infiquetra/campps-tenant-setup",
        )
    )

    get_parameter = statements_for_action(template, "ssm:getparameter")
    assert any(
        "campps/platform/nonprod/*" in str(statement.get("Resource"))
        for statement in get_parameter
    )

    get_by_path = statements_for_action(template, "ssm:getparametersbypath")
    assert get_by_path
    resources = [str(statement.get("Resource")) for statement in get_by_path]
    assert any("campps/platform/nonprod" in resource for resource in resources)
    assert any("campps/platform/nonprod/*" in resource for resource in resources)
    for statement in get_by_path:
        resource = str(statement.get("Resource"))
        assert "campps/tenant-setup/nonprod" not in resource, statement
        assert statement.get("Resource") != "*", statement


def test_codeartifact_publish_policy_fits_iam_size_limit() -> None:
    template = synth_template_for_repositories(
        ServiceRepository(
            name="contracts",
            repository="infiquetra/campps-contracts",
            deploy_profile="codeartifact-publish",
        )
    )

    sizes = managed_policy_document_sizes(template)
    deploy_policy_sizes = {
        name: size for name, size in sizes.items() if "permissions-boundary" not in name
    }

    assert deploy_policy_sizes
    for name, size in deploy_policy_sizes.items():
        assert size < IAM_MANAGED_POLICY_SIZE_LIMIT, (name, size)


def test_codeartifact_publish_role_can_publish_package_versions() -> None:
    template = synth_template_for_repositories(
        ServiceRepository(
            name="contracts",
            repository="infiquetra/campps-contracts",
            deploy_profile="codeartifact-publish",
        )
    )

    publish = statements_for_action(template, "codeartifact:publishpackageversion")
    assert publish
    assert any(
        ":package/infiquetra/campps/*" in str(statement.get("Resource"))
        for statement in publish
    )

    actions = {action.lower() for action in collect_actions(template)}
    assert "sts:getservicebearertoken" in actions
    assert "codeartifact:getauthorizationtoken" in actions


def test_web_app_role_can_fetch_pinned_contract_assets() -> None:
    template = synth_template_for_repositories(
        ServiceRepository(
            name="web-app",
            repository="infiquetra/campps-web-app",
            deploy_profile="web-app",
        )
    )

    asset_reads = statements_for_action(
        template,
        "codeartifact:getpackageversionasset",
    )
    assert asset_reads
    assert any(
        ":package/infiquetra/campps/*" in str(statement.get("Resource"))
        for statement in asset_reads
    )

    actions = {action.lower() for action in collect_actions(template)}
    assert "sts:getservicebearertoken" in actions
    assert "codeartifact:getauthorizationtoken" in actions


# --- U1: every registered service mints a scoped, env-bound deploy role -------

NEW_BACKEND_SERVICES: tuple[ServiceRepository, ...] = tuple(
    service
    for service in CANONICAL_SERVICE_REPOSITORIES
    if service.name in EXPECTED_SERVERLESS_API_BACKENDS
)


def find_managed_policy(template: Template, policy_name: str) -> dict[str, Any]:
    return find_managed_policy_with_logical_id(template, policy_name)[1]


def find_managed_policy_with_logical_id(
    template: Template, policy_name: str
) -> tuple[str, dict[str, Any]]:
    policies = template.find_resources("AWS::IAM::ManagedPolicy")
    matching = [
        (logical_id, policy)
        for logical_id, policy in policies.items()
        if policy.get("Properties", {}).get("ManagedPolicyName") == policy_name
    ]
    assert len(matching) == 1, (policy_name, list(policies))
    logical_id, policy = matching[0]
    return logical_id, dict(policy)


def managed_policy_names(template: Template) -> set[str]:
    names: set[str] = set()
    for policy in template.find_resources("AWS::IAM::ManagedPolicy").values():
        name = policy.get("Properties", {}).get("ManagedPolicyName")
        if isinstance(name, str):
            names.add(name)
    return names


def test_every_serverless_backend_mints_role_and_boundary_per_environment() -> None:
    for service in NEW_BACKEND_SERVICES:
        for environment in DEPLOY_ENVIRONMENTS:
            template = synth_template_for_repositories(
                service, target_environment=environment
            )

            template.has_resource_properties(
                "AWS::IAM::Role",
                {"RoleName": service.role_name(environment)},
            )
            template.has_resource_properties(
                "AWS::IAM::ManagedPolicy",
                {"ManagedPolicyName": service.permissions_boundary_name(environment)},
            )
            # Trust is pinned to the exact repo + environment OIDC subject.
            role = find_deploy_role(template, service.role_name(environment))
            statement = get_assume_role_statement(role)
            assert statement["Condition"]["StringEquals"][
                "token.actions.githubusercontent.com:sub"
            ] == (f"repo:{service.repository}:environment:{environment}"), (
                service.name,
                environment,
            )


def test_full_registry_synthesizes_a_role_for_each_in_scope_service() -> None:
    for environment in DEPLOY_ENVIRONMENTS:
        template = synth_template_for_repositories(
            *CANONICAL_SERVICE_REPOSITORIES, target_environment=environment
        )
        for service in CANONICAL_SERVICE_REPOSITORIES:
            if environment not in service.environments:
                continue
            template.has_resource_properties(
                "AWS::IAM::Role",
                {"RoleName": service.role_name(environment)},
            )


# --- campps-platform#24: the E2E canary fixture mints a nonprod-only role ------


def test_e2e_canary_mints_nonprod_role_with_scoped_trust() -> None:
    canary = next(
        service
        for service in CANONICAL_SERVICE_REPOSITORIES
        if service.name == "e2e-canary"
    )
    template = synth_template_for_repositories(canary, target_environment="nonprod")

    role_name = canary.role_name("nonprod")
    template.has_resource_properties("AWS::IAM::Role", {"RoleName": role_name})
    role = find_deploy_role(template, role_name)
    statement = get_assume_role_statement(role)
    assert (
        statement["Condition"]["StringEquals"][
            "token.actions.githubusercontent.com:sub"
        ]
        == "repo:infiquetra/campps-e2e-canary:environment:nonprod"
    )


def test_e2e_canary_role_absent_from_staging_and_production() -> None:
    # KTD2 env-gating: even when the whole registry is synthesized for the higher
    # environments, the nonprod-only canary must mint no staging/production role.
    canary = next(
        service
        for service in CANONICAL_SERVICE_REPOSITORIES
        if service.name == "e2e-canary"
    )
    higher_envs: tuple[DeployEnvironment, ...] = ("staging", "production")
    for environment in higher_envs:
        template = synth_template_for_repositories(
            *CANONICAL_SERVICE_REPOSITORIES, target_environment=environment
        )
        role_names = {
            role.get("Properties", {}).get("RoleName")
            for role in template.find_resources("AWS::IAM::Role").values()
        }
        assert canary.role_name(environment) not in role_names, (
            environment,
            sorted(name for name in role_names if name),
        )


# --- U2: web-app gets a least-privilege static-site profile --------------------

WEB_APP_SERVICE = ServiceRepository(
    name="web-app",
    repository="infiquetra/campps-web-app",
    deploy_profile="web-app",
)

WEB_APP_FORBIDDEN_BACKEND_SERVICES = (
    "lambda",
    "dynamodb",
    "apigateway",
    "events",
    "sqs",
    "secretsmanager",
)


def web_app_deploy_policy_document(template: Template) -> dict[str, Any]:
    policy = find_managed_policy(template, WEB_APP_SERVICE.policy_name("nonprod"))
    return dict(policy["Properties"]["PolicyDocument"])


def test_web_app_role_exists_with_env_scoped_trust() -> None:
    for environment in DEPLOY_ENVIRONMENTS:
        template = synth_template_for_repositories(
            WEB_APP_SERVICE, target_environment=environment
        )

        role_name = f"campps-web-app-{environment}-gha-deploy-role"
        template.has_resource_properties("AWS::IAM::Role", {"RoleName": role_name})
        role = find_deploy_role(template, role_name)
        statement = get_assume_role_statement(role)
        assert statement["Condition"]["StringEquals"][
            "token.actions.githubusercontent.com:sub"
        ] == (f"repo:infiquetra/campps-web-app:environment:{environment}"), environment


def test_web_app_policy_grants_pinned_static_site_actions() -> None:
    template = synth_template_for_repositories(WEB_APP_SERVICE)
    document = web_app_deploy_policy_document(template)

    actions = {
        action.lower()
        for statement in document["Statement"]
        for action in normalize_actions(statement.get("Action", []))
    }
    # The static-site write paths the plan pins.
    assert "s3:putobject" in actions
    assert "s3:createbucket" in actions
    assert "s3:putbucketwebsite" in actions
    assert "cloudfront:createinvalidation" in actions
    assert "cloudfront:createdistribution" in actions
    assert "cloudfront:createoriginaccesscontrol" in actions


def test_web_app_s3_actions_are_scoped_to_service_buckets() -> None:
    template = synth_template_for_repositories(WEB_APP_SERVICE)
    document = web_app_deploy_policy_document(template)

    s3_statements = [
        statement
        for statement in document["Statement"]
        if any(
            action.lower().startswith("s3:")
            for action in normalize_actions(statement.get("Action", []))
        )
        # Skip the shared CDK-assets baseline statement (cdk-hnb659fds bucket).
        and statement.get("Sid") == "StaticSiteBucket"
    ]
    assert s3_statements
    for statement in s3_statements:
        resources = tuple(normalize_resources(statement.get("Resource", [])))
        assert resources, statement
        for resource in resources:
            assert resource.startswith("arn:aws:s3:::campps-web-app-nonprod-*"), (
                resource
            )
            assert resource != "*"


def test_web_app_policy_grants_no_backend_service_actions() -> None:
    template = synth_template_for_repositories(WEB_APP_SERVICE)
    document = web_app_deploy_policy_document(template)

    granted_services = {
        action.split(":", maxsplit=1)[0].lower()
        for statement in document["Statement"]
        for action in normalize_actions(statement.get("Action", []))
    }
    for forbidden in WEB_APP_FORBIDDEN_BACKEND_SERVICES:
        assert forbidden not in granted_services, (forbidden, sorted(granted_services))


def test_web_app_policy_fits_iam_size_limit() -> None:
    for environment in DEPLOY_ENVIRONMENTS:
        template = synth_template_for_repositories(
            WEB_APP_SERVICE, target_environment=environment
        )
        sizes = managed_policy_document_sizes(template)
        deploy_policy_sizes = {
            name: size
            for name, size in sizes.items()
            if name.startswith("campps-web-app-") and "permissions-boundary" not in name
        }
        assert deploy_policy_sizes
        for name, size in deploy_policy_sizes.items():
            assert size < IAM_MANAGED_POLICY_SIZE_LIMIT, (name, size, environment)


# --- U3: an unrecognized deploy profile is a hard error, not a silent default --


def test_unknown_deploy_profile_raises() -> None:
    with pytest.raises(ValueError, match="unknown deploy_profile"):
        synth_template_for_repositories(
            ServiceRepository(
                name="bogus",
                repository="infiquetra/campps-bogus",
                deploy_profile="not-a-real-profile",
            )
        )


def test_known_deploy_profiles_do_not_raise() -> None:
    for service in (
        ServiceRepository(name="a", repository="infiquetra/campps-a"),
        ServiceRepository(
            name="b",
            repository="infiquetra/campps-b",
            deploy_profile="platform-foundation",
        ),
        ServiceRepository(
            name="c",
            repository="infiquetra/campps-c",
            deploy_profile="codeartifact-publish",
        ),
        ServiceRepository(
            name="d",
            repository="infiquetra/campps-d",
            deploy_profile="web-app",
        ),
    ):
        # Each known profile must synthesize *and* actually mint a deploy role
        # plus its managed deploy policy — not merely fail to raise.
        template = synth_template_for_repositories(service)
        template.has_resource_properties(
            "AWS::IAM::Role",
            {"RoleName": service.role_name("nonprod")},
        )
        template.has_resource_properties(
            "AWS::IAM::ManagedPolicy",
            {"ManagedPolicyName": service.policy_name("nonprod")},
        )


# --- campps-tenant-setup PR #67: scope-origination seam proof grant --------
#
# The nonprod deploy role for tenant-setup needs three cross-service permissions
# to run tests/integration/test_scope_origination_seam_deployed.py:
#   - events:PutEvents on the shared platform bus (campps-platform-nonprod)
#   - dynamodb:GetItem on identity-access's table (campps-identity-access-nonprod)
#   - kms:Decrypt through DynamoDB for that table's platform PII key
#
# The grant is scoped to tenant-setup + nonprod only.

TENANT_SETUP_REPO = ServiceRepository(
    name="tenant-setup",
    repository="infiquetra/campps-tenant-setup",
)

WEB_APP_REPO = ServiceRepository(
    name="web-app",
    repository="infiquetra/campps-web-app",
    deploy_profile="web-app",
)

COPPA_CONSENT_REPO = ServiceRepository(
    name="coppa-consent",
    repository="infiquetra/campps-coppa-consent",
)

E2E_CANARY_REPO = ServiceRepository(
    name="e2e-canary",
    repository="infiquetra/campps-e2e-canary",
    environments=("nonprod",),
)

E2E_CANARY_ALL_ENVIRONMENTS_REPO = ServiceRepository(
    name="e2e-canary",
    repository="infiquetra/campps-e2e-canary",
)

SEAM_PROOF_POLICY_NAME = "campps-tenant-setup-nonprod-gha-seam-proof-policy"
E2E_CREDENTIALS_POLICY_NAME = "campps-tenant-setup-nonprod-gha-e2e-credentials-policy"
WEB_APP_E2E_CREDENTIALS_POLICY_NAME = (
    "campps-web-app-nonprod-gha-e2e-credentials-policy"
)
E2E_CREDENTIALS_POLICY_SUFFIX = "-gha-e2e-credentials-policy"
IDENTITY_SCOPE_READBACK_POLICY_NAME = (
    "campps-e2e-canary-nonprod-gha-identity-scope-readback-policy"
)
IDENTITY_SCOPE_READBACK_POLICY_SUFFIX = "-gha-identity-scope-readback-policy"
LIVE_PROOF_ROLE_NAME = "campps-e2e-canary-nonprod-gha-live-proof-role"
LIVE_PROOF_POLICY_NAME = "campps-e2e-canary-nonprod-gha-live-proof-policy"
LIVE_PROOF_POLICY_SUFFIX = "-gha-live-proof-policy"


def assert_no_identity_scope_readback_policy(template: Template) -> None:
    policy_names = managed_policy_names(template)
    assert not any(
        name.endswith(IDENTITY_SCOPE_READBACK_POLICY_SUFFIX) for name in policy_names
    ), f"Unexpected identity-scope readback policy: {policy_names}"


def assert_no_tenant_setup_e2e_credentials_policy(template: Template) -> None:
    policy_names = managed_policy_names(template)
    assert not any(
        name.endswith(E2E_CREDENTIALS_POLICY_SUFFIX) for name in policy_names
    ), f"Unexpected Tenant Setup E2E credentials policy: {policy_names}"


def assert_no_live_proof_resources(template: Template) -> None:
    role_names = {
        role.get("Properties", {}).get("RoleName")
        for role in template.find_resources("AWS::IAM::Role").values()
    }
    policy_names = managed_policy_names(template)
    outputs = template.to_json().get("Outputs", {})

    assert LIVE_PROOF_ROLE_NAME not in role_names, role_names
    assert not any(name.endswith(LIVE_PROOF_POLICY_SUFFIX) for name in policy_names), (
        policy_names
    )
    assert "CamppsE2eCanaryLiveProofRoleArn" not in outputs, outputs


def test_tenant_setup_nonprod_deploy_role_has_seam_proof_policy() -> None:
    """Positive: tenant-setup nonprod role is attached to the seam proof policy
    and that policy contains exactly the three scoped cross-service grants."""
    template = synth_template_for_repositories(
        TENANT_SETUP_REPO, target_environment="nonprod"
    )

    policy_logical_id, policy = find_managed_policy_with_logical_id(
        template, SEAM_PROOF_POLICY_NAME
    )
    document = policy["Properties"]["PolicyDocument"]

    statements_by_sid = {
        stmt["Sid"]: stmt for stmt in document["Statement"] if "Sid" in stmt
    }
    assert set(statements_by_sid) == {
        "ScopeSeamProducerEmit",
        "ScopeSeamConsumerReadback",
        "ScopeSeamConsumerTableKeyDecrypt",
    }

    producer_stmt = statements_by_sid["ScopeSeamProducerEmit"]
    assert set(normalize_actions(producer_stmt["Action"])) == {"events:PutEvents"}
    producer_resources = str(producer_stmt["Resource"])
    assert "event-bus/campps-platform-nonprod" in producer_resources, producer_resources

    consumer_stmt = statements_by_sid["ScopeSeamConsumerReadback"]
    assert set(normalize_actions(consumer_stmt["Action"])) == {"dynamodb:GetItem"}
    consumer_resources = str(consumer_stmt["Resource"])
    assert "table/campps-identity-access-nonprod" in consumer_resources, (
        consumer_resources
    )

    decrypt_stmt = statements_by_sid["ScopeSeamConsumerTableKeyDecrypt"]
    assert set(normalize_actions(decrypt_stmt["Action"])) == {"kms:Decrypt"}
    assert decrypt_stmt["Resource"] == "*"
    assert decrypt_stmt["Condition"] == {
        "StringEquals": {
            "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
            "kms:EncryptionContext:aws:dynamodb:tableName": (
                "campps-identity-access-nonprod"
            ),
            "kms:EncryptionContext:aws:dynamodb:subscriberId": "477152411873",
        },
        "ForAnyValue:StringEquals": {
            "kms:ResourceAliases": "alias/campps-platform-nonprod-pii"
        },
    }

    actions = {
        action
        for statement in statements_by_sid.values()
        for action in normalize_actions(statement["Action"])
    }
    assert actions == {"events:PutEvents", "dynamodb:GetItem", "kms:Decrypt"}
    assert not any(
        action in {"dynamodb:Query", "dynamodb:Scan", "dynamodb:PutItem"}
        for action in actions
    )
    assert {action for action in actions if action.startswith("kms:")} == {
        "kms:Decrypt"
    }
    star_statements = [
        statement
        for statement in statements_by_sid.values()
        if "*" in normalize_resources(statement["Resource"])
    ]
    assert [statement["Sid"] for statement in star_statements] == [
        "ScopeSeamConsumerTableKeyDecrypt"
    ]

    role = find_deploy_role(template, TENANT_SETUP_REPO.role_name("nonprod"))
    assert {"Ref": policy_logical_id} in role["Properties"]["ManagedPolicyArns"]
    attached_roles = [
        role_props["Properties"].get("RoleName")
        for role_props in template.find_resources("AWS::IAM::Role").values()
        if {"Ref": policy_logical_id}
        in role_props.get("Properties", {}).get("ManagedPolicyArns", [])
    ]
    assert attached_roles == ["campps-tenant-setup-nonprod-gha-deploy-role"]


# --- campps-tenant-setup go-live gate: tenant.read denial proof grant ------
#
# The nonprod deploy role signs GET /tenants/{tenantId} as itself and asserts a
# typed 403 AUTHZ_DENIED. It is in identity-access's SERVICE_PRINCIPAL_ALLOWLIST
# with authorization:evaluate but no subject_actions, so the deny proves those
# two lists stay separate. Without the invoke grant the request dies at the
# gateway and proves nothing.

TENANT_READ_DENY_GATE_POLICY_NAME = (
    "campps-tenant-setup-nonprod-gha-tenant-read-deny-gate-policy"
)
TENANT_READ_DENY_GATE_POLICY_SUFFIX = "-gha-tenant-read-deny-gate-policy"


def assert_no_tenant_read_deny_gate_policy(template: Template) -> None:
    policy_names = managed_policy_names(template)
    assert not any(
        name.endswith(TENANT_READ_DENY_GATE_POLICY_SUFFIX) for name in policy_names
    ), f"Unexpected tenant.read deny gate policy: {policy_names}"


def test_tenant_setup_nonprod_deploy_role_has_tenant_read_deny_gate_policy() -> None:
    """Positive: the grant exists and carries exactly one scoped invoke."""
    template = synth_template_for_repositories(
        TENANT_SETUP_REPO, target_environment="nonprod"
    )

    policy = find_managed_policy(template, TENANT_READ_DENY_GATE_POLICY_NAME)
    document = policy["Properties"]["PolicyDocument"]

    statements_by_sid = {
        stmt["Sid"]: stmt for stmt in document["Statement"] if "Sid" in stmt
    }
    assert set(statements_by_sid) == {"TenantReadDenyGateInvoke"}

    statement = statements_by_sid["TenantReadDenyGateInvoke"]
    assert set(normalize_actions(statement["Action"])) == {"execute-api:Invoke"}


def test_tenant_read_deny_gate_grant_cannot_reach_sub_resources() -> None:
    """The resource ARN must terminate in the literal tenant id.

    This is the load-bearing assertion, not decoration. An ``execute-api`` ARN
    wildcard matches across ``/``, so a trailing ``*`` on the path would silently
    extend this grant to ``/tenants/{id}/seed-runs``, ``/camps``, ``/sessions``
    and every other sibling — a one-character change that reads like a no-op and
    is not one. Asserting only that the ARN "contains tenants" would pass on
    exactly that mistake.
    """
    template = synth_template_for_repositories(
        TENANT_SETUP_REPO, target_environment="nonprod"
    )
    policy = find_managed_policy(template, TENANT_READ_DENY_GATE_POLICY_NAME)
    statement = policy["Properties"]["PolicyDocument"]["Statement"][0]
    resource = str(statement["Resource"])

    assert "nonprod/GET/tenants/tenant-out-of-scope-golive" in resource, resource
    assert not resource.rstrip("'\"]} ").endswith("*"), (
        "the path must end at the literal tenant id; a trailing wildcard spans "
        f"'/' and would grant every sub-resource under it: {resource}"
    )
    # Method and stage stay exact — only the API id may be wildcarded.
    assert "/GET/" in resource, resource


def test_tenant_setup_staging_has_no_tenant_read_deny_gate_policy() -> None:
    """Negative: staging never holds an invoke grant it does not exercise."""
    assert_no_tenant_read_deny_gate_policy(
        synth_template_for_repositories(TENANT_SETUP_REPO, target_environment="staging")
    )


def test_tenant_setup_production_has_no_tenant_read_deny_gate_policy() -> None:
    """Negative: production never holds an invoke grant it does not exercise."""
    assert_no_tenant_read_deny_gate_policy(
        synth_template_for_repositories(
            TENANT_SETUP_REPO, target_environment="production"
        )
    )


def test_identity_access_nonprod_has_no_tenant_read_deny_gate_policy() -> None:
    """Negative: the grant is tenant-setup's alone, not every nonprod service."""
    assert_no_tenant_read_deny_gate_policy(
        synth_template_for_repositories(
            ServiceRepository(
                name="identity-access",
                repository="infiquetra/campps-identity-access",
            ),
            target_environment="nonprod",
        )
    )


def test_tenant_setup_staging_has_no_seam_proof_policy() -> None:
    """Negative: no seam-proof policy is synthesized for tenant-setup staging."""
    template = synth_template_for_repositories(
        TENANT_SETUP_REPO, target_environment="staging"
    )
    policy_names = {
        policy.get("Properties", {}).get("ManagedPolicyName")
        for policy in template.find_resources("AWS::IAM::ManagedPolicy").values()
    }
    assert not any(
        name is not None and "gha-seam-proof-policy" in name for name in policy_names
    ), f"Unexpected seam-proof policy in staging: {policy_names}"


def test_tenant_setup_production_has_no_seam_proof_policy() -> None:
    """Negative: no seam-proof policy is synthesized for tenant-setup production."""
    template = synth_template_for_repositories(
        TENANT_SETUP_REPO, target_environment="production"
    )
    policy_names = {
        policy.get("Properties", {}).get("ManagedPolicyName")
        for policy in template.find_resources("AWS::IAM::ManagedPolicy").values()
    }
    assert not any(
        name is not None and "gha-seam-proof-policy" in name for name in policy_names
    ), f"Unexpected seam-proof policy in production: {policy_names}"


def test_identity_access_nonprod_has_no_seam_proof_policy() -> None:
    """Negative: no seam-proof policy is synthesized for identity-access nonprod."""
    template = synth_template_for_repositories(
        ServiceRepository(
            name="identity-access",
            repository="infiquetra/campps-identity-access",
        ),
        target_environment="nonprod",
    )
    policy_names = {
        policy.get("Properties", {}).get("ManagedPolicyName")
        for policy in template.find_resources("AWS::IAM::ManagedPolicy").values()
    }
    assert not any(
        name is not None and "gha-seam-proof-policy" in name for name in policy_names
    ), f"Unexpected seam-proof policy for identity-access: {policy_names}"


def test_tenant_setup_nonprod_deploy_role_has_e2e_credentials_policy() -> None:
    """The deploy gate reads the consolidated e2e store and the token secrets.

    OD-13 adds the shared store ``campps/web-app/e2e/fixture`` beside the two
    existing grants (add, do not replace), so no deploy window breaks the gate.
    """
    template = synth_template_for_repositories(
        TENANT_SETUP_REPO, target_environment="nonprod"
    )
    policy_logical_id, policy = find_managed_policy_with_logical_id(
        template, E2E_CREDENTIALS_POLICY_NAME
    )
    statements = policy["Properties"]["PolicyDocument"]["Statement"]

    assert len(statements) == 1, statements
    statement = statements[0]
    assert statement["Sid"] == "WorkOsTestUserCredentialRead"
    assert set(normalize_actions(statement["Action"])) == {
        "secretsmanager:GetSecretValue"
    }
    resources = tuple(normalize_resources(statement["Resource"]))
    assert len(resources) == 3, resources
    rendered_resources = str(resources)
    assert "campps/web-app/e2e/fixture-??????" in rendered_resources
    assert "campps/web-app/e2e/fixture-previous" not in rendered_resources
    assert "campps/tenant-setup/nonprod/workos-test-user-??????" in rendered_resources
    assert "campps/identity-access/nonprod/workos/api-key-??????" in rendered_resources
    assert "campps/tenant-setup/staging" not in rendered_resources
    assert "campps/tenant-setup/production" not in rendered_resources
    assert "*" not in rendered_resources

    role = find_deploy_role(template, TENANT_SETUP_REPO.role_name("nonprod"))
    assert {"Ref": policy_logical_id} in role["Properties"]["ManagedPolicyArns"]


def test_web_app_nonprod_deploy_role_has_e2e_credentials_policy() -> None:
    """The #68 OIDC gate can read only the web-app bundle and the WorkOS API key."""
    template = synth_template_for_repositories(
        WEB_APP_REPO, target_environment="nonprod"
    )
    policy_logical_id, policy = find_managed_policy_with_logical_id(
        template, WEB_APP_E2E_CREDENTIALS_POLICY_NAME
    )
    statements = policy["Properties"]["PolicyDocument"]["Statement"]

    assert len(statements) == 1, statements
    statement = statements[0]
    assert statement["Sid"] == "WorkOsTestUserCredentialRead"
    assert set(normalize_actions(statement["Action"])) == {
        "secretsmanager:GetSecretValue"
    }
    resources = tuple(normalize_resources(statement["Resource"]))
    assert len(resources) == 2, resources
    rendered_resources = str(resources)
    assert "campps/web-app/nonprod/workos-test-user-??????" in rendered_resources
    assert "campps/identity-access/nonprod/workos/api-key-??????" in rendered_resources
    assert "campps/tenant-setup/nonprod/workos-test-user" not in rendered_resources
    assert "campps/e2e/nonprod/workos-test-user" not in rendered_resources
    assert "campps/web-app/staging" not in rendered_resources
    assert "campps/web-app/production" not in rendered_resources
    assert "*" not in rendered_resources

    role = find_deploy_role(template, WEB_APP_REPO.role_name("nonprod"))
    assert {"Ref": policy_logical_id} in role["Properties"]["ManagedPolicyArns"]


def test_web_app_higher_environments_have_no_e2e_credentials_policy() -> None:
    """Staging and production must not receive nonprod test-user access."""
    higher_environments: tuple[DeployEnvironment, ...] = ("staging", "production")
    for environment in higher_environments:
        template = synth_template_for_repositories(
            WEB_APP_REPO, target_environment=environment
        )
        policy_names = managed_policy_names(template)
        assert WEB_APP_E2E_CREDENTIALS_POLICY_NAME not in policy_names, policy_names


def test_tenant_setup_nonprod_does_not_receive_web_app_e2e_credentials() -> None:
    """Tenant-setup is still not attached to web-app's deploy-role policy.

    Under OD-13 tenant-setup reads the shared e2e store through its own
    policy, but web-app's deploy-role credentials policy and web-app's own
    test-user secret stay isolated to the web-app deploy role.
    """
    template = synth_template_for_repositories(
        TENANT_SETUP_REPO, target_environment="nonprod"
    )
    policy_names = managed_policy_names(template)
    assert WEB_APP_E2E_CREDENTIALS_POLICY_NAME not in policy_names, policy_names
    tenant_policy = find_managed_policy(template, E2E_CREDENTIALS_POLICY_NAME)
    rendered = str(tenant_policy["Properties"]["PolicyDocument"]["Statement"])
    assert "campps/web-app/nonprod/workos-test-user" not in rendered


def test_coppa_consent_nonprod_has_ci_readonly_role() -> None:
    """CI CodeArtifact-read role: no env binding, no deploy/DDB/secrets."""
    template = synth_template_for_repositories(
        COPPA_CONSENT_REPO, target_environment="nonprod"
    )
    policy_logical_id, policy = find_managed_policy_with_logical_id(
        template, COPPA_CONSENT_CI_READONLY_POLICY_NAME
    )
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    statements_by_sid = {statement["Sid"]: statement for statement in statements}

    assert set(statements_by_sid) == {
        "PrerequisiteCodeArtifactAuth",
        "PrerequisiteCodeArtifactRead",
        "PrerequisiteCodeArtifactBearerToken",
    }
    auth = statements_by_sid["PrerequisiteCodeArtifactAuth"]
    assert set(normalize_actions(auth["Action"])) == {
        "codeartifact:GetAuthorizationToken"
    }
    auth_resource = str(auth["Resource"])
    assert "codeartifact:us-east-1:477152411873:domain/infiquetra" in auth_resource
    assert "*" not in auth_resource

    read = statements_by_sid["PrerequisiteCodeArtifactRead"]
    assert set(normalize_actions(read["Action"])) == {"codeartifact:ReadFromRepository"}
    read_resource = str(read["Resource"])
    assert (
        "codeartifact:us-east-1:477152411873:repository/infiquetra/campps"
        in read_resource
    )
    assert "*" not in read_resource

    bearer = statements_by_sid["PrerequisiteCodeArtifactBearerToken"]
    assert set(normalize_actions(bearer["Action"])) == {"sts:GetServiceBearerToken"}
    assert bearer["Resource"] == "*"
    assert bearer["Condition"] == {
        "StringEquals": {"sts:AWSServiceName": "codeartifact.amazonaws.com"}
    }

    actions = {
        action
        for statement in statements
        for action in normalize_actions(statement["Action"])
    }
    assert actions == {
        "codeartifact:GetAuthorizationToken",
        "codeartifact:ReadFromRepository",
        "sts:GetServiceBearerToken",
    }
    assert "dynamodb" not in str(actions)
    assert "secretsmanager" not in str(actions)
    assert "cloudformation" not in str(actions)
    assert "s3:" not in str(actions)

    role = find_deploy_role(template, COPPA_CONSENT_CI_READONLY_ROLE_NAME)
    assert role["Properties"]["MaxSessionDuration"] == 3600
    assert {"Ref": policy_logical_id} in role["Properties"]["ManagedPolicyArns"]

    trust = get_assume_role_statement(role)
    string_equals = trust["Condition"]["StringEquals"]
    assert string_equals["token.actions.githubusercontent.com:aud"] == (
        "sts.amazonaws.com"
    )
    subjects = string_equals["token.actions.githubusercontent.com:sub"]
    assert set(normalize_actions(subjects)) == set(COPPA_CONSENT_CI_READONLY_SUBJECTS)
    assert "environment:nonprod" not in str(subjects)

    outputs = template.to_json()["Outputs"]
    output_get_att = outputs["CamppsCoppaConsentCiReadonlyRoleArn"]["Value"][
        "Fn::GetAtt"
    ]
    assert output_get_att[0].startswith("CoppaConsentCiReadonlyRole")
    assert output_get_att[1] == "Arn"


def test_coppa_consent_ci_readonly_absent_from_staging_and_production() -> None:
    higher_environments: tuple[DeployEnvironment, ...] = ("staging", "production")
    for environment in higher_environments:
        template = synth_template_for_repositories(
            COPPA_CONSENT_REPO, target_environment=environment
        )
        role_names = {
            role.get("Properties", {}).get("RoleName")
            for role in template.find_resources("AWS::IAM::Role").values()
        }
        assert COPPA_CONSENT_CI_READONLY_ROLE_NAME not in role_names, environment
        assert COPPA_CONSENT_CI_READONLY_POLICY_NAME not in managed_policy_names(
            template
        )


def test_unrelated_nonprod_service_has_no_coppa_ci_readonly_role() -> None:
    template = synth_template_for_repositories(
        TENANT_SETUP_REPO, target_environment="nonprod"
    )
    role_names = {
        role.get("Properties", {}).get("RoleName")
        for role in template.find_resources("AWS::IAM::Role").values()
    }
    assert COPPA_CONSENT_CI_READONLY_ROLE_NAME not in role_names
    assert COPPA_CONSENT_CI_READONLY_POLICY_NAME not in managed_policy_names(template)


def test_tenant_setup_higher_environments_have_no_e2e_credentials_policy() -> None:
    """Staging and production must not receive nonprod test-user access."""
    higher_environments: tuple[DeployEnvironment, ...] = ("staging", "production")
    for environment in higher_environments:
        template = synth_template_for_repositories(
            TENANT_SETUP_REPO, target_environment=environment
        )
        assert_no_tenant_setup_e2e_credentials_policy(template)


def test_unrelated_nonprod_service_has_no_tenant_setup_e2e_credentials_policy() -> None:
    """The cross-service secret reads stay isolated to Tenant Setup."""
    template = synth_template_for_repositories(
        ServiceRepository(
            name="identity-access",
            repository="infiquetra/campps-identity-access",
        ),
        target_environment="nonprod",
    )
    assert_no_tenant_setup_e2e_credentials_policy(template)


# --- e2e-canary identity-scope readback grant -------------------------------
#
# The nonprod deploy role for e2e-canary needs a single cross-service permission
# to run tenant-config-publish-and-scope:
#   - dynamodb:GetItem on identity-access's table (campps-identity-access-nonprod)
#
# The grant is scoped to e2e-canary + nonprod only.


def test_e2e_canary_nonprod_deploy_role_has_identity_scope_readback_policy() -> None:
    """Positive: e2e-canary nonprod role can read exactly one identity table."""
    template = synth_template_for_repositories(
        E2E_CANARY_REPO, target_environment="nonprod"
    )

    policy_logical_id, policy = find_managed_policy_with_logical_id(
        template, IDENTITY_SCOPE_READBACK_POLICY_NAME
    )
    document = policy["Properties"]["PolicyDocument"]
    statements = document["Statement"]

    assert len(statements) == 1, statements
    statement = statements[0]
    assert statement["Sid"] == "IdentityScopeReadback"
    assert set(normalize_actions(statement["Action"])) == {"dynamodb:GetItem"}

    resources = str(statement["Resource"])
    assert "table/campps-identity-access-nonprod" in resources, resources
    assert "campps-identity-access-staging" not in resources
    assert "campps-identity-access-production" not in resources
    assert "*" not in resources

    role = find_deploy_role(template, E2E_CANARY_REPO.role_name("nonprod"))
    managed_policy_arns = role["Properties"]["ManagedPolicyArns"]
    assert {"Ref": policy_logical_id} in managed_policy_arns


def test_e2e_canary_real_registry_has_no_higher_environment_readback_policy() -> None:
    """Negative: the real registry mints no e2e-canary higher-env role or policy."""
    higher_envs: tuple[DeployEnvironment, ...] = ("staging", "production")
    for environment in higher_envs:
        template = synth_template_for_repositories(
            *CANONICAL_SERVICE_REPOSITORIES,
            target_environment=environment,
        )
        role_names = {
            role.get("Properties", {}).get("RoleName")
            for role in template.find_resources("AWS::IAM::Role").values()
        }

        assert E2E_CANARY_REPO.role_name(environment) not in role_names, (
            environment,
            sorted(name for name in role_names if name),
        )
        assert_no_identity_scope_readback_policy(template)


def test_e2e_canary_higher_environment_helper_guard_returns_no_policy() -> None:
    """Negative: even an all-env canary test fixture gets no higher-env policy."""
    higher_envs: tuple[DeployEnvironment, ...] = ("staging", "production")
    for environment in higher_envs:
        template = synth_template_for_repositories(
            E2E_CANARY_ALL_ENVIRONMENTS_REPO,
            target_environment=environment,
        )

        template.has_resource_properties(
            "AWS::IAM::Role",
            {"RoleName": E2E_CANARY_ALL_ENVIRONMENTS_REPO.role_name(environment)},
        )
        assert_no_identity_scope_readback_policy(template)


def test_unrelated_nonprod_services_have_no_identity_scope_readback_policy() -> None:
    """Negative: the e2e canary readback grant does not leak to other services."""
    unrelated_services = (
        TENANT_SETUP_REPO,
        ServiceRepository(
            name="identity-access",
            repository="infiquetra/campps-identity-access",
        ),
        ServiceRepository(
            name="registration",
            repository="infiquetra/campps-registration",
        ),
    )

    for service_repository in unrelated_services:
        template = synth_template_for_repositories(
            service_repository,
            target_environment="nonprod",
        )
        assert_no_identity_scope_readback_policy(template)


# --- e2e-canary dedicated live-proof role ----------------------------------


def test_e2e_canary_nonprod_has_dedicated_two_read_live_proof_role() -> None:
    template = synth_template_for_repositories(
        E2E_CANARY_REPO, target_environment="nonprod"
    )

    policy_logical_id, policy = find_managed_policy_with_logical_id(
        template, LIVE_PROOF_POLICY_NAME
    )
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    statements_by_sid = {statement["Sid"]: statement for statement in statements}

    assert set(statements_by_sid) == {
        "WorkOsProviderSecretRead",
        "IdentityScopeReadback",
        "PaymentsEmitterPutEvents",
        "RegistrationCounterReadback",
        "RegistrationTableKeyDecrypt",
    }
    assert set(
        normalize_actions(statements_by_sid["WorkOsProviderSecretRead"]["Action"])
    ) == {"secretsmanager:GetSecretValue"}
    secret_resource = str(statements_by_sid["WorkOsProviderSecretRead"]["Resource"])
    assert (
        "secretsmanager:us-east-1:477152411873:secret:"
        "campps/identity-access/nonprod/workos/api-key-??????"
    ) in secret_resource
    assert set(
        normalize_actions(statements_by_sid["IdentityScopeReadback"]["Action"])
    ) == {"dynamodb:GetItem"}
    scope_resource = str(statements_by_sid["IdentityScopeReadback"]["Resource"])
    assert (
        "dynamodb:us-east-1:477152411873:table/campps-identity-access-nonprod"
    ) in scope_resource

    counter_statement = statements_by_sid["RegistrationCounterReadback"]
    assert set(normalize_actions(counter_statement["Action"])) == {"dynamodb:GetItem"}
    counter_resource = str(counter_statement["Resource"])
    assert (
        "dynamodb:us-east-1:477152411873:table/campps-registration-nonprod"
    ) in counter_resource

    key_statement = statements_by_sid["RegistrationTableKeyDecrypt"]
    assert set(normalize_actions(key_statement["Action"])) == {"kms:Decrypt"}
    assert key_statement["Condition"] == {
        "StringEquals": {"kms:ViaService": "dynamodb.us-east-1.amazonaws.com"},
        "ForAnyValue:StringEquals": {
            "kms:ResourceAliases": "alias/campps-platform-nonprod-pii"
        },
    }

    emitter_statement = statements_by_sid["PaymentsEmitterPutEvents"]
    assert set(normalize_actions(emitter_statement["Action"])) == {"events:PutEvents"}
    emitter_resource = str(emitter_statement["Resource"])
    assert (
        "events:us-east-1:477152411873:event-bus/campps-platform-nonprod"
    ) in emitter_resource
    assert emitter_statement["Condition"] == {
        "StringEquals": {"events:source": "campps.payments"}
    }

    role = find_deploy_role(template, LIVE_PROOF_ROLE_NAME)
    assert role["Properties"]["MaxSessionDuration"] == 3600
    assert role["Properties"]["ManagedPolicyArns"] == [{"Ref": policy_logical_id}]

    trust = get_assume_role_statement(role)
    assert trust["Condition"]["StringEquals"] == {
        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
        "token.actions.githubusercontent.com:sub": (
            "repo:infiquetra/campps-e2e-canary:environment:nonprod"
        ),
    }

    outputs = template.to_json()["Outputs"]
    output_get_att = outputs["CamppsE2eCanaryLiveProofRoleArn"]["Value"]["Fn::GetAtt"]
    assert output_get_att[0].startswith("E2eCanaryLiveProofRole")
    assert output_get_att[1] == "Arn"


def test_live_proof_policy_has_no_widened_actions_or_resources() -> None:
    template = synth_template_for_repositories(
        E2E_CANARY_REPO, target_environment="nonprod"
    )
    _, policy = find_managed_policy_with_logical_id(template, LIVE_PROOF_POLICY_NAME)
    statements = policy["Properties"]["PolicyDocument"]["Statement"]

    actions = {
        action
        for statement in statements
        for action in normalize_actions(statement["Action"])
    }
    resources = {
        resource
        for statement in statements
        for resource in normalize_resources(statement["Resource"])
    }

    assert actions == {
        "secretsmanager:GetSecretValue",
        "dynamodb:GetItem",
        "events:PutEvents",
        "kms:Decrypt",
    }
    assert "*" not in actions
    assert not any(
        action in {"dynamodb:Query", "dynamodb:Scan", "dynamodb:PutItem"}
        for action in actions
    )
    # kms:Decrypt is the sole kms action, and the only statement allowed a "*"
    # resource: KMS grants cannot name an alias in Resource, so the statement
    # is pinned by the alias condition instead and must never work outside a
    # DynamoDB read (ViaService) or against any key but the platform PII alias.
    assert {action for action in actions if action.startswith("kms:")} == {
        "kms:Decrypt"
    }
    star_statements = [
        statement
        for statement in statements
        if "*" in normalize_resources(statement["Resource"])
    ]
    assert [statement["Sid"] for statement in star_statements] == [
        "RegistrationTableKeyDecrypt"
    ]
    assert star_statements[0]["Condition"] == {
        "StringEquals": {"kms:ViaService": "dynamodb.us-east-1.amazonaws.com"},
        "ForAnyValue:StringEquals": {
            "kms:ResourceAliases": "alias/campps-platform-nonprod-pii"
        },
    }
    # The one write action (events:PutEvents) must be source-scoped, never a bare
    # bus grant, so the canary cannot spoof another producer's events.
    put_events_statements = [
        statement
        for statement in statements
        if "events:PutEvents" in normalize_actions(statement["Action"])
    ]
    assert len(put_events_statements) == 1
    assert put_events_statements[0]["Condition"] == {
        "StringEquals": {"events:source": "campps.payments"}
    }
    assert not any(
        "staging" in resource or "production" in resource for resource in resources
    )


def test_live_proof_secret_pattern_has_exact_generated_suffix_width() -> None:
    template = synth_template_for_repositories(
        E2E_CANARY_REPO, target_environment="nonprod"
    )
    _, policy = find_managed_policy_with_logical_id(template, LIVE_PROOF_POLICY_NAME)
    statement = next(
        statement
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        if statement["Sid"] == "WorkOsProviderSecretRead"
    )
    resource = str(statement["Resource"])
    resource_pattern = "campps/identity-access/nonprod/workos/api-key-??????"

    assert resource_pattern in resource
    assert resource.count("?") == 6
    assert "/api-key-*" not in resource
    assert "/api-key-copy-" not in resource
    assert "/api-key-old-" not in resource
    assert fnmatchcase(
        "campps/identity-access/nonprod/workos/api-key-Ab12xy",
        resource_pattern,
    )
    for forbidden_name in (
        "campps/identity-access/nonprod/workos/api-key-copy-Ab12xy",
        "campps/identity-access/nonprod/workos/api-key-old-Ab12xy",
        "campps/identity-access/nonprod/workos/api-key-Ab12x",
        "campps/identity-access/nonprod/workos/api-key-Ab12xyz",
        "campps/identity-access/staging/workos/api-key-Ab12xy",
    ):
        assert not fnmatchcase(forbidden_name, resource_pattern)


def test_live_proof_policy_is_not_attached_to_existing_deploy_role() -> None:
    template = synth_template_for_repositories(
        E2E_CANARY_REPO, target_environment="nonprod"
    )
    live_policy_logical_id, _ = find_managed_policy_with_logical_id(
        template, LIVE_PROOF_POLICY_NAME
    )
    deploy_role = find_deploy_role(template, E2E_CANARY_REPO.role_name("nonprod"))

    assert {"Ref": live_policy_logical_id} not in deploy_role["Properties"][
        "ManagedPolicyArns"
    ]
    assert find_managed_policy(template, IDENTITY_SCOPE_READBACK_POLICY_NAME)


def test_live_proof_resources_are_nonprod_e2e_canary_only() -> None:
    higher_environments: tuple[DeployEnvironment, ...] = ("staging", "production")
    for environment in higher_environments:
        higher_template = synth_template_for_repositories(
            E2E_CANARY_ALL_ENVIRONMENTS_REPO,
            target_environment=environment,
        )
        assert_no_live_proof_resources(higher_template)

    for unrelated_service in (
        TENANT_SETUP_REPO,
        ServiceRepository(
            name="identity-access",
            repository="infiquetra/campps-identity-access",
        ),
    ):
        unrelated_template = synth_template_for_repositories(
            unrelated_service,
            target_environment="nonprod",
        )
        assert_no_live_proof_resources(unrelated_template)


def test_live_proof_synth_is_stable() -> None:
    first = synth_template_for_repositories(
        E2E_CANARY_REPO, target_environment="nonprod"
    ).to_json()
    second = synth_template_for_repositories(
        E2E_CANARY_REPO, target_environment="nonprod"
    ).to_json()

    assert first == second


# --- campps-web-app nonprod live-test role ---------------------------------


def _live_test_template() -> Template:
    return synth_template_for_repositories(WEB_APP_REPO, target_environment="nonprod")


def _live_test_statements(template: Template) -> dict[str, dict[str, Any]]:
    _, policy = find_managed_policy_with_logical_id(
        template, WEB_APP_LIVE_TEST_POLICY_NAME
    )
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    return {statement["Sid"]: statement for statement in statements}


def _rendered_resources(statement: dict[str, Any]) -> list[str]:
    """Render each resource. A single Fn::Join is one value, not its keys."""
    resource = statement.get("Resource", [])
    if isinstance(resource, dict):
        values: tuple[Any, ...] = (resource,)
    else:
        values = tuple(normalize_resources(resource))
    return [item if isinstance(item, str) else json.dumps(item) for item in values]


def _partition_arn(suffix: str) -> dict[str, Any]:
    """Exact Fn::Join from format_arn for account 477152411873 in us-east-1."""
    return {
        "Fn::Join": [
            "",
            ["arn:", {"Ref": "AWS::Partition"}, suffix],
        ]
    }


def _secretsmanager_arn(resource_name: str) -> dict[str, Any]:
    return _partition_arn(
        f":secretsmanager:us-east-1:477152411873:secret:{resource_name}"
    )


def _find_role_with_logical_id(
    template: Template, role_name: str
) -> tuple[str, dict[str, Any]]:
    matches = [
        (logical_id, role)
        for logical_id, role in template.find_resources("AWS::IAM::Role").items()
        if role.get("Properties", {}).get("RoleName") == role_name
    ]
    assert len(matches) == 1, role_name
    logical_id, role = matches[0]
    return logical_id, dict(role)


def _policies_referencing_role(template: Template, role_logical_id: str) -> list[str]:
    """IAM policy logical ids, other than the live-test policy, that name the role."""
    live_policy_logical_id, _live_policy = find_managed_policy_with_logical_id(
        template, WEB_APP_LIVE_TEST_POLICY_NAME
    )
    referencing: list[str] = []
    for logical_id, policy in template.find_resources("AWS::IAM::Policy").items():
        if role_logical_id in json.dumps(policy):
            referencing.append(logical_id)
    for logical_id, policy in template.find_resources(
        "AWS::IAM::ManagedPolicy"
    ).items():
        if logical_id == live_policy_logical_id:
            continue
        if role_logical_id in json.dumps(policy):
            referencing.append(logical_id)
    return referencing


def _granted_statements(
    template: Template, role_logical_id: str, role: dict[str, Any]
) -> list[dict[str, Any]]:
    """Statements on the role: attached managed policies, inline, and IAM policies."""
    granted: list[dict[str, Any]] = []
    managed = template.find_resources("AWS::IAM::ManagedPolicy")
    for attachment in role["Properties"].get("ManagedPolicyArns", []):
        if isinstance(attachment, dict) and "Ref" in attachment:
            document = managed[attachment["Ref"]]["Properties"]["PolicyDocument"]
            granted.extend(document["Statement"])
    for inline in role["Properties"].get("Policies", []):
        granted.extend(inline["PolicyDocument"]["Statement"])
    for policy in template.find_resources("AWS::IAM::Policy").values():
        if role_logical_id in json.dumps(policy):
            granted.extend(policy["Properties"]["PolicyDocument"]["Statement"])
    return granted


def test_web_app_nonprod_has_live_test_role() -> None:
    """Trust, audience, two-hour session, and the role ARN output."""
    template = _live_test_template()
    policy_logical_id, _policy = find_managed_policy_with_logical_id(
        template, WEB_APP_LIVE_TEST_POLICY_NAME
    )
    role = find_deploy_role(template, WEB_APP_LIVE_TEST_ROLE_NAME)
    assert role["Properties"]["MaxSessionDuration"] == 7200
    assert role["Properties"]["ManagedPolicyArns"] == [{"Ref": policy_logical_id}]

    trust = get_assume_role_statement(role)
    assert trust["Effect"] == "Allow"
    assert trust["Condition"]["StringEquals"] == {
        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
        "token.actions.githubusercontent.com:sub": (
            "repo:infiquetra/campps-web-app:environment:nonprod-live-tests"
        ),
    }
    assert WEB_APP_LIVE_TEST_SUBJECT == (
        "repo:infiquetra/campps-web-app:environment:nonprod-live-tests"
    )

    deploy_role = find_deploy_role(template, WEB_APP_REPO.role_name("nonprod"))
    assert {"Ref": policy_logical_id} not in deploy_role["Properties"][
        "ManagedPolicyArns"
    ]
    attached_roles = [
        role_props["Properties"].get("RoleName")
        for role_props in template.find_resources("AWS::IAM::Role").values()
        if {"Ref": policy_logical_id}
        in role_props.get("Properties", {}).get("ManagedPolicyArns", [])
    ]
    assert attached_roles == [WEB_APP_LIVE_TEST_ROLE_NAME]

    outputs = template.to_json()["Outputs"]
    output_get_att = outputs["CamppsWebAppLiveTestRoleArn"]["Value"]["Fn::GetAtt"]
    assert output_get_att[0].startswith("WebAppLiveTestRole")
    assert output_get_att[1] == "Arn"


def test_web_app_live_test_policy_statements() -> None:
    """Each statement's action and resource equal the synthesized value."""
    statements = _live_test_statements(_live_test_template())
    assert list(statements) == [
        "LiveTestSecretRead",
        "LiveTestFounderSecretRead",
        "LiveTestFixtureAndLeaderSecretWrite",
        "LiveTestFounderSecretCreate",
        "LiveTestFounderSecretList",
        "LiveTestIdentityGrantQuery",
        "LiveTestIdentityTableKeyDecrypt",
        "LiveTestExpirySweepInvoke",
    ]
    for statement in statements.values():
        assert statement["Effect"] == "Allow"

    assert statements["LiveTestSecretRead"]["Action"] == (
        "secretsmanager:GetSecretValue"
    )
    assert statements["LiveTestSecretRead"]["Resource"] == [
        _secretsmanager_arn("campps/web-app/e2e/fixture-??????"),
        _secretsmanager_arn("campps/web-app/e2e/director-??????"),
        _secretsmanager_arn("campps/web-app/e2e/office-??????"),
        _secretsmanager_arn("campps/web-app/e2e/unit-leader-??????"),
        _secretsmanager_arn("campps/web-app/e2e/activity-leader-??????"),
        _secretsmanager_arn("campps/web-app/e2e/health-officer-??????"),
        _secretsmanager_arn("campps/web-app/e2e/parent-??????"),
        _secretsmanager_arn("campps/web-app/e2e/support-??????"),
        _secretsmanager_arn("campps/identity-access/nonprod/workos/api-key-??????"),
    ]

    founder_resource_name = "campps/web-app/e2e/founder-*-??????"
    founder_read = statements["LiveTestFounderSecretRead"]
    assert founder_read["Action"] == "secretsmanager:GetSecretValue"
    assert founder_read["Resource"] == _secretsmanager_arn(founder_resource_name)
    assert fnmatchcase("campps/web-app/e2e/founder-1-Ab12xy", founder_resource_name)
    assert fnmatchcase("campps/web-app/e2e/founder-12-Ab12xy", founder_resource_name)
    for forbidden_name in (
        "campps/web-app/e2e/founder-Ab12xy",
        "campps/web-app/e2e/founder-1-Ab12x",
        "campps/web-app/e2e/founder-1-Ab12xyz",
        "campps/web-app/e2e/fixture-Ab12xy",
        "campps/web-app/e2e/director-Ab12xy",
        "campps/identity-access/nonprod/workos/api-key-Ab12xy",
    ):
        assert not fnmatchcase(forbidden_name, founder_resource_name), forbidden_name

    write = statements["LiveTestFixtureAndLeaderSecretWrite"]
    assert write["Action"] == "secretsmanager:PutSecretValue"
    assert write["Resource"] == [
        _secretsmanager_arn("campps/web-app/e2e/fixture-??????"),
        _secretsmanager_arn("campps/web-app/e2e/activity-leader-??????"),
    ]

    create = statements["LiveTestFounderSecretCreate"]
    assert create["Action"] == [
        "secretsmanager:CreateSecret",
        "secretsmanager:TagResource",
    ]
    assert create["Resource"] == _secretsmanager_arn(founder_resource_name)

    listed = statements["LiveTestFounderSecretList"]
    assert listed["Action"] == "secretsmanager:ListSecrets"
    assert listed["Resource"] == "*"

    query = statements["LiveTestIdentityGrantQuery"]
    assert query["Action"] == "dynamodb:Query"
    assert query["Resource"] == _partition_arn(
        ":dynamodb:us-east-1:477152411873:table/campps-identity-access-nonprod"
    )

    decrypt = statements["LiveTestIdentityTableKeyDecrypt"]
    assert decrypt["Action"] == "kms:Decrypt"
    assert decrypt["Resource"] == "*"
    assert decrypt["Condition"] == {
        "StringEquals": {
            "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
            "kms:EncryptionContext:aws:dynamodb:tableName": (
                "campps-identity-access-nonprod"
            ),
            "kms:EncryptionContext:aws:dynamodb:subscriberId": "477152411873",
        },
        "ForAnyValue:StringEquals": {
            "kms:ResourceAliases": "alias/campps-platform-nonprod-pii"
        },
    }

    invoke = statements["LiveTestExpirySweepInvoke"]
    assert invoke["Action"] == "lambda:InvokeFunction"
    assert invoke["Resource"] == _partition_arn(
        ":lambda:us-east-1:477152411873:function:"
        "campps-registration-nonprod-expiry-sweep"
    )
    assert "Condition" not in invoke


def test_web_app_live_test_policy_has_no_dangerous_grants() -> None:
    """No inline policy, second policy, IAM admin, or production resource."""
    template = _live_test_template()
    policy_logical_id, _policy = find_managed_policy_with_logical_id(
        template, WEB_APP_LIVE_TEST_POLICY_NAME
    )
    role_logical_id, role = _find_role_with_logical_id(
        template, WEB_APP_LIVE_TEST_ROLE_NAME
    )
    assert role_logical_id.startswith("WebAppLiveTestRole")
    assert "Policies" not in role["Properties"]
    assert role["Properties"]["ManagedPolicyArns"] == [{"Ref": policy_logical_id}]
    assert _policies_referencing_role(template, role_logical_id) == []

    statements = _granted_statements(template, role_logical_id, role)
    actions = {
        action
        for statement in statements
        for action in normalize_actions(statement["Action"])
    }
    resources = [
        rendered
        for statement in statements
        for rendered in _rendered_resources(statement)
    ]
    assert actions == {
        "secretsmanager:GetSecretValue",
        "secretsmanager:PutSecretValue",
        "secretsmanager:CreateSecret",
        "secretsmanager:TagResource",
        "secretsmanager:ListSecrets",
        "dynamodb:Query",
        "kms:Decrypt",
        "lambda:InvokeFunction",
    }
    assert not any(action == "iam:*" or action.startswith("iam:") for action in actions)
    assert "secretsmanager:DeleteSecret" not in actions
    assert not any("*" in action for action in actions)
    assert {action for action in actions if action.startswith("dynamodb:")} == {
        "dynamodb:Query"
    }
    for resource in resources:
        assert "431643435299" not in resource
        assert "050922968859" not in resource
        assert "production" not in resource
        assert "staging" not in resource
    star_sids = [
        statement.get("Sid", "<no sid>")
        for statement in statements
        if "*" in normalize_resources(statement["Resource"])
    ]
    assert star_sids == [
        "LiveTestFounderSecretList",
        "LiveTestIdentityTableKeyDecrypt",
    ]


def test_web_app_live_test_role_is_nonprod_web_app_only() -> None:
    higher_environments: tuple[DeployEnvironment, ...] = ("staging", "production")
    for environment in higher_environments:
        template = synth_template_for_repositories(
            WEB_APP_REPO, target_environment=environment
        )
        role_names = {
            role.get("Properties", {}).get("RoleName")
            for role in template.find_resources("AWS::IAM::Role").values()
        }
        assert WEB_APP_LIVE_TEST_ROLE_NAME not in role_names, environment
        assert WEB_APP_LIVE_TEST_POLICY_NAME not in managed_policy_names(template)
        assert "CamppsWebAppLiveTestRoleArn" not in template.to_json().get(
            "Outputs", {}
        )

    for service in (
        TENANT_SETUP_REPO,
        E2E_CANARY_REPO,
        ServiceRepository(
            name="identity-access",
            repository="infiquetra/campps-identity-access",
        ),
    ):
        template = synth_template_for_repositories(
            service, target_environment="nonprod"
        )
        role_names = {
            role.get("Properties", {}).get("RoleName")
            for role in template.find_resources("AWS::IAM::Role").values()
        }
        assert WEB_APP_LIVE_TEST_ROLE_NAME not in role_names, service.name
        assert WEB_APP_LIVE_TEST_POLICY_NAME not in managed_policy_names(template)


# --- campps-platform e2e canary health probe grant (issue #156) -------------
#
# The nonprod deploy role for campps-platform must describe the canary stack
# and invoke its IAM-authed Function URL. The grant is scoped to platform +
# nonprod only. Resource ARNs are asserted literally so an actions-only test
# cannot pass a "*" resource.

PLATFORM_REPO = ServiceRepository(
    name="platform",
    repository="infiquetra/campps-platform",
    deploy_profile="platform-foundation",
)

PLATFORM_E2E_CANARY_HEALTH_POLICY_NAME = (
    "campps-platform-nonprod-gha-e2e-canary-health-policy"
)
PLATFORM_E2E_CANARY_HEALTH_POLICY_SUFFIX = "-gha-e2e-canary-health-policy"

PLATFORM_NONPROD_BASE_POLICY_SHA256 = {
    "campps-platform-nonprod-gha-deploy-policy": (
        "181ab9fe22b80fe4e8a24e873ff22ceab9fd075706cf5e623cc3178c38809b0d"
    ),
    "campps-platform-nonprod-gha-runtime-policy": (
        "0768e196d2442fa1c1908f586117183287f46ab0a487613aabcc9ac619e8d479"
    ),
    "campps-platform-nonprod-gha-data-policy": (
        "28294f746d926f6bdec9ef1fcc9114291d98c19cd60e94368de88c49adcdc62b"
    ),
}

# Frozen from origin/main at b6809bc via synth_template_for_repositories
# against CANONICAL_SERVICE_REPOSITORIES. A new resource in staging or
# production must change these.
STAGING_FULL_REGISTRY_TEMPLATE_SHA256 = (
    "5f141da66a6adcb0fd21aa3f6c2a0dd156212de918eee725109dc04e79b45978"
)
PRODUCTION_FULL_REGISTRY_TEMPLATE_SHA256 = (
    "421203a765a201601d14777f69b474b9c34c8a52db0d9402609b251ae9b03cd2"
)

CANARY_STACK_ARN_FRAGMENT = (
    f":cloudformation:us-east-1:477152411873:stack/{PLATFORM_E2E_CANARY_STACK_NAME}/*"
)
CANARY_FUNCTION_ARN_FRAGMENT = (
    ":lambda:us-east-1:477152411873:function:"
    f"{PLATFORM_E2E_CANARY_HEALTH_FUNCTION_NAME}"
)


def canonical_json_sha256(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def flatten_cfn(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"))


def assert_no_platform_e2e_canary_health_policy(template: Template) -> None:
    policy_names = managed_policy_names(template)
    assert not any(
        name.endswith(PLATFORM_E2E_CANARY_HEALTH_POLICY_SUFFIX) for name in policy_names
    ), f"Unexpected e2e-canary health policy: {policy_names}"


def _bare_deploy_roles_stack() -> CamppsDeployRolesStack:
    app = App()
    return CamppsDeployRolesStack(
        app,
        "BareCamppsDeployRolesStack",
        target_environment="nonprod",
        service_repositories=(),
        env=Environment(account="477152411873", region="us-east-1"),
    )


def test_factory_returns_none_for_every_non_matching_service_and_environment() -> None:
    """The gate is the product. A happy-path synth does not prove it.

    If the environment check is deleted, this test must fail. Each pair gets
    its own stack so a leak is ``is not None``, not a construct-id collision.
    """
    cases: list[tuple[ServiceRepository, DeployEnvironment]] = [
        (service, environment)
        for service in CAMPPS_SERVICE_REPOSITORIES
        for environment in DEPLOY_ENVIRONMENTS
        if not (service.name == "platform" and environment == "nonprod")
    ]
    cases.append(
        (
            ServiceRepository(
                name="campps-platform",
                repository="infiquetra/campps-platform",
                deploy_profile="platform-foundation",
            ),
            "nonprod",
        )
    )

    leaks: list[tuple[str, str]] = []
    for index, (service, environment) in enumerate(cases):
        app = App()
        stack = CamppsDeployRolesStack(
            app,
            f"BareCamppsDeployRolesStack{index}",
            target_environment="nonprod",
            service_repositories=(),
            env=Environment(account="477152411873", region="us-east-1"),
        )
        result = stack._create_platform_e2e_canary_health_policy(
            service_repository=service,
            target_environment=environment,
        )
        if result is not None:
            leaks.append((service.name, environment))

    assert leaks == [], f"factory leaked for {leaks}"


def test_factory_returns_policy_for_platform_nonprod() -> None:
    stack = _bare_deploy_roles_stack()
    policy = stack._create_platform_e2e_canary_health_policy(
        service_repository=PLATFORM_REPO,
        target_environment="nonprod",
    )
    assert policy is not None


def test_platform_nonprod_deploy_role_has_e2e_canary_health_policy() -> None:
    """Positive: exact actions, exact ARNs, attached to the platform role."""
    template = synth_template_for_repositories(
        PLATFORM_REPO, target_environment="nonprod"
    )
    policy_logical_id, policy = find_managed_policy_with_logical_id(
        template, PLATFORM_E2E_CANARY_HEALTH_POLICY_NAME
    )
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    statements_by_sid = {stmt["Sid"]: stmt for stmt in statements if "Sid" in stmt}
    assert set(statements_by_sid) == {
        "E2eCanaryStackDescribe",
        "E2eCanaryHealthInvoke",
        "E2eCanaryHealthInvokeViaFunctionUrl",
    }

    describe = statements_by_sid["E2eCanaryStackDescribe"]
    assert set(normalize_actions(describe["Action"])) == {
        "cloudformation:DescribeStacks"
    }
    describe_rendered = flatten_cfn(describe["Resource"])
    assert CANARY_STACK_ARN_FRAGMENT in describe_rendered, describe_rendered
    assert describe_rendered.count("*") == 1, describe_rendered
    assert f"{PLATFORM_E2E_CANARY_STACK_NAME}-*" not in describe_rendered
    assert "*" not in json.dumps(describe["Action"])

    invoke = statements_by_sid["E2eCanaryHealthInvoke"]
    assert set(normalize_actions(invoke["Action"])) == {"lambda:InvokeFunctionUrl"}
    invoke_rendered = flatten_cfn(invoke["Resource"])
    assert CANARY_FUNCTION_ARN_FRAGMENT in invoke_rendered, invoke_rendered
    assert "*" not in invoke_rendered, invoke_rendered
    assert "*" not in json.dumps(invoke["Action"])

    # Invoking an IAM-authed Function URL needs InvokeFunction as well as
    # InvokeFunctionUrl; granting only the latter yields HTTP 403 at the SigV4
    # GET. The condition confines the grant to the Function URL path.
    via_url = statements_by_sid["E2eCanaryHealthInvokeViaFunctionUrl"]
    assert set(normalize_actions(via_url["Action"])) == {"lambda:InvokeFunction"}
    via_url_rendered = flatten_cfn(via_url["Resource"])
    assert CANARY_FUNCTION_ARN_FRAGMENT in via_url_rendered, via_url_rendered
    assert "*" not in via_url_rendered, via_url_rendered
    assert "*" not in json.dumps(via_url["Action"])
    assert via_url.get("Condition") == {
        "Bool": {"lambda:InvokedViaFunctionUrl": "true"}
    }, via_url.get("Condition")
    assert via_url["Effect"] == "Allow", via_url["Effect"]
    assert invoke["Effect"] == "Allow", invoke["Effect"]
    assert describe["Effect"] == "Allow", describe["Effect"]

    role = find_deploy_role(template, PLATFORM_REPO.role_name("nonprod"))
    assert {"Ref": policy_logical_id} in role["Properties"]["ManagedPolicyArns"]
    assert role["Properties"].get("Policies") is None


def test_unconditioned_invoke_function_is_not_granted() -> None:
    """The invoke grant must not permit a direct ``lambda:Invoke`` call.

    Without the ``lambda:InvokedViaFunctionUrl`` condition this statement would
    let the platform deploy role invoke the canary function by any path, which
    is broader than the Function URL probe the grant exists for.
    """
    template = synth_template_for_repositories(
        PLATFORM_REPO, target_environment="nonprod"
    )
    _, policy = find_managed_policy_with_logical_id(
        template, PLATFORM_E2E_CANARY_HEALTH_POLICY_NAME
    )
    for stmt in policy["Properties"]["PolicyDocument"]["Statement"]:
        actions = normalize_actions(stmt["Action"])
        # Exact membership alone misses ``lambda:*`` and ``*``, which grant
        # InvokeFunction in reality while failing a string comparison.
        grants_invoke = any(
            action == "lambda:InvokeFunction"
            or (
                action.endswith("*") and "lambda:InvokeFunction".startswith(action[:-1])
            )
            for action in actions
        )
        if grants_invoke:
            assert stmt.get("Condition") == {
                "Bool": {"lambda:InvokedViaFunctionUrl": "true"}
            }, f"unconditioned lambda:InvokeFunction in {stmt.get('Sid')}: {actions}"


def test_e2e_canary_health_policy_attached_to_exactly_one_role() -> None:
    """Full registry: only campps-platform-nonprod-gha-deploy-role holds it."""
    template = synth_template_for_repositories(
        *CANONICAL_SERVICE_REPOSITORIES, target_environment="nonprod"
    )
    policy_logical_id, _ = find_managed_policy_with_logical_id(
        template, PLATFORM_E2E_CANARY_HEALTH_POLICY_NAME
    )
    attached: list[str] = []
    for role in template.find_resources("AWS::IAM::Role").values():
        arns = role.get("Properties", {}).get("ManagedPolicyArns", [])
        if {"Ref": policy_logical_id} in arns:
            attached.append(str(role["Properties"]["RoleName"]))
    assert attached == ["campps-platform-nonprod-gha-deploy-role"]


def test_platform_staging_and_production_have_no_e2e_canary_health_policy() -> None:
    """Negative: platform still mints higher-env roles, but not this policy."""
    higher_environments: tuple[DeployEnvironment, ...] = ("staging", "production")
    for environment in higher_environments:
        template = synth_template_for_repositories(
            PLATFORM_REPO, target_environment=environment
        )
        template.has_resource_properties(
            "AWS::IAM::Role",
            {"RoleName": PLATFORM_REPO.role_name(environment)},
        )
        assert_no_platform_e2e_canary_health_policy(template)


def test_unrelated_nonprod_services_have_no_e2e_canary_health_policy() -> None:
    unrelated = (
        TENANT_SETUP_REPO,
        E2E_CANARY_REPO,
        ServiceRepository(
            name="identity-access",
            repository="infiquetra/campps-identity-access",
        ),
        ServiceRepository(
            name="registration",
            repository="infiquetra/campps-registration",
        ),
    )
    for service_repository in unrelated:
        template = synth_template_for_repositories(
            service_repository, target_environment="nonprod"
        )
        assert_no_platform_e2e_canary_health_policy(template)


def test_platform_nonprod_base_policies_are_unchanged() -> None:
    """The grant must not land in data, runtime, or deploy policies."""
    template = synth_template_for_repositories(
        PLATFORM_REPO, target_environment="nonprod"
    )
    hashes: dict[str, str] = {}
    for name in PLATFORM_NONPROD_BASE_POLICY_SHA256:
        document = find_managed_policy(template, name)["Properties"]["PolicyDocument"]
        rendered = json.dumps(document)
        assert "InvokeFunctionUrl" not in rendered, name
        assert PLATFORM_E2E_CANARY_STACK_NAME not in rendered, name
        hashes[name] = canonical_json_sha256(document)
    assert hashes == PLATFORM_NONPROD_BASE_POLICY_SHA256


def test_coppa_horizon_proof_policy_is_scoped_to_synthetic_nonprod_schedules() -> None:
    service = ServiceRepository(
        name="coppa-consent", repository="infiquetra/campps-coppa-consent"
    )
    template = synth_template_for_repositories(service)
    policy_id, policy = find_managed_policy_with_logical_id(
        template, "campps-coppa-consent-nonprod-horizon-proof-policy"
    )
    statements = {
        item["Sid"]: item
        for item in policy["Properties"]["PolicyDocument"]["Statement"]
    }
    assert set(statements) == {"SyntheticSchedules", "Inventory", "SchedulerRole"}
    schedules = statements["SyntheticSchedules"]
    assert set(normalize_actions(schedules["Action"])) == {
        "scheduler:CreateSchedule",
        "scheduler:GetSchedule",
        "scheduler:DeleteSchedule",
    }
    patterns = set(normalize_resources(schedules["Resource"]))
    base = (
        "arn:aws:scheduler:us-east-1:477152411873:schedule/"
        "campps-coppa-consent-nonprod-child-retention/ci-retention-horizon-*"
    )
    assert patterns == {f"{base}-short", f"{base}-long"}
    assert all(
        any(fnmatchcase(candidate, pattern) for pattern in patterns)
        for candidate in (f"{base[:-1]}123-short", f"{base[:-1]}123-long")
    )
    for forbidden in (
        f"{base[:-1]}123-other",
        base.replace("child-retention/", "other/") + "-short",
        base.replace("us-east-1", "us-west-2") + "-long",
        base.replace("477152411873", "000000000000") + "-long",
    ):
        assert not any(fnmatchcase(forbidden, pattern) for pattern in patterns)
    inventory = statements["Inventory"]
    assert set(normalize_actions(inventory["Action"])) == {
        "scheduler:ListSchedules",
        "servicequotas:ListServiceQuotas",
    }
    assert inventory["Resource"] == "*"
    assert inventory["Condition"] == {
        "StringEquals": {"aws:RequestedRegion": "us-east-1"}
    }
    passing = statements["SchedulerRole"]
    assert passing["Action"] == "iam:PassRole"
    assert passing["Resource"] == {
        "Fn::Join": [
            "",
            [
                "arn:",
                {"Ref": "AWS::Partition"},
                ":iam::477152411873:role/"
                "campps-coppa-consent-nonprod-child-retention-scheduler",
            ],
        ]
    }
    assert passing["Condition"] == {
        "StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}
    }
    role = find_deploy_role(template, service.role_name("nonprod"))
    assert {"Ref": policy_id} in role["Properties"]["ManagedPolicyArns"]
    assert "PermissionsBoundary" not in role["Properties"]
    boundary = find_managed_policy(
        template, service.permissions_boundary_name("nonprod")
    )
    assert "horizon" not in json.dumps(boundary)


def test_coppa_horizon_proof_policy_is_absent_elsewhere() -> None:
    service = ServiceRepository(
        name="coppa-consent", repository="infiquetra/campps-coppa-consent"
    )
    unrelated = ServiceRepository(
        name="tenant-setup", repository="infiquetra/campps-tenant-setup"
    )
    cases: tuple[tuple[ServiceRepository, DeployEnvironment], ...] = (
        (service, "staging"),
        (service, "production"),
        (unrelated, "nonprod"),
    )
    for repository, environment in cases:
        template = synth_template_for_repositories(
            repository, target_environment=environment
        )
        assert not any(
            "horizon-proof-policy" in name for name in managed_policy_names(template)
        )


def test_staging_and_production_full_registry_synth_are_unchanged() -> None:
    """Higher-environment synth must match the pre-change template freeze."""
    expected: dict[DeployEnvironment, str] = {
        "staging": STAGING_FULL_REGISTRY_TEMPLATE_SHA256,
        "production": PRODUCTION_FULL_REGISTRY_TEMPLATE_SHA256,
    }
    for environment, digest in expected.items():
        template = synth_template_for_repositories(
            *CANONICAL_SERVICE_REPOSITORIES,
            target_environment=environment,
        )
        assert_no_platform_e2e_canary_health_policy(template)
        assert canonical_json_sha256(template.to_json()) == digest, environment


def test_tenant_fixture_repair_policy_limits_data_and_key_access() -> None:
    template = synth_template_for_repositories(TENANT_SETUP_REPO)
    policy_id, policy = find_managed_policy_with_logical_id(
        template, "campps-tenant-setup-nonprod-fixture-repair-policy"
    )
    statements = {
        item["Sid"]: item
        for item in policy["Properties"]["PolicyDocument"]["Statement"]
    }
    assert set(statements) == {
        "FixtureReads",
        "FixturePuts",
        "FixtureUpdates",
        "TableKey",
    }
    fixture = "TENANT#526f523a-88b9-4d43-a118-8e02c5bdffe0"
    table = "arn:aws:dynamodb:us-east-1:477152411873:table/campps-tenant-setup-nonprod"
    for sid, actions, keys in (
        ("FixtureReads", {"dynamodb:GetItem", "dynamodb:Query"}, [fixture]),
        ("FixturePuts", {"dynamodb:PutItem"}, [fixture, f"{fixture}#ADMIN_AUDIT"]),
        ("FixtureUpdates", {"dynamodb:UpdateItem"}, [fixture]),
    ):
        statement = statements[sid]
        assert set(normalize_actions(statement["Action"])) == actions
        assert statement["Resource"] == table
        condition = statement["Condition"]
        assert condition["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"] == keys
        assert condition["Null"]["dynamodb:LeadingKeys"] == "false"
        if sid != "FixtureReads":
            assert condition["StringEquals"]["dynamodb:EnclosingOperation"] == (
                "TransactWriteItems"
            )
        else:
            assert "StringEquals" not in condition
    key = statements["TableKey"]
    assert set(normalize_actions(key["Action"])) == {
        "kms:Decrypt",
        "kms:GenerateDataKey",
    }
    assert key["Resource"] == "*"
    assert key["Condition"] == {
        "StringEquals": {
            "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
            "kms:EncryptionContext:aws:dynamodb:tableName": (
                "campps-tenant-setup-nonprod"
            ),
            "kms:EncryptionContext:aws:dynamodb:subscriberId": "477152411873",
        },
        "ForAnyValue:StringEquals": {
            "kms:ResourceAliases": "alias/campps-platform-nonprod-pii"
        },
    }
    role = find_deploy_role(template, TENANT_SETUP_REPO.role_name("nonprod"))
    assert {"Ref": policy_id} in role["Properties"]["ManagedPolicyArns"]
    assert "PermissionsBoundary" not in role["Properties"]
    boundary = find_managed_policy(
        template, TENANT_SETUP_REPO.permissions_boundary_name("nonprod")
    )
    assert fixture not in json.dumps(boundary)


def test_tenant_fixture_repair_reuses_existing_nonprod_bus_grant() -> None:
    template = synth_template_for_repositories(TENANT_SETUP_REPO)
    policy = find_managed_policy(template, SEAM_PROOF_POLICY_NAME)
    producer = next(
        item
        for item in policy["Properties"]["PolicyDocument"]["Statement"]
        if item.get("Sid") == "ScopeSeamProducerEmit"
    )
    assert producer["Action"] == "events:PutEvents"
    assert producer["Resource"] == {
        "Fn::Join": [
            "",
            [
                "arn:",
                {"Ref": "AWS::Partition"},
                ":events:us-east-1:477152411873:event-bus/campps-platform-nonprod",
            ],
        ]
    }
    # This pre-existing grant has no event-type or tenant-payload condition.
    assert "Condition" not in producer
    repair = find_managed_policy(
        template, "campps-tenant-setup-nonprod-fixture-repair-policy"
    )
    assert "events:PutEvents" not in json.dumps(repair)


def test_tenant_fixture_repair_policy_is_absent_elsewhere() -> None:
    cases: tuple[tuple[ServiceRepository, DeployEnvironment], ...] = (
        (TENANT_SETUP_REPO, "staging"),
        (TENANT_SETUP_REPO, "production"),
        (
            ServiceRepository(
                name="coppa-consent", repository="infiquetra/campps-coppa-consent"
            ),
            "nonprod",
        ),
        (
            ServiceRepository(
                name="identity-access", repository="infiquetra/campps-identity-access"
            ),
            "nonprod",
        ),
    )
    for service, environment in cases:
        template = synth_template_for_repositories(
            service, target_environment=environment
        )
        assert (
            "campps-tenant-setup-nonprod-fixture-repair-policy"
            not in managed_policy_names(template)
        )


@pytest.mark.parametrize("service", ["payments", "coppa-consent"])
def test_nonprod_live_check_policy_is_attached_only_to_its_deploy_role(
    service: str,
) -> None:
    repo = ServiceRepository(name=service, repository=f"infiquetra/campps-{service}")
    template = synth_template_for_repositories(repo)
    policy_id, policy = find_managed_policy_with_logical_id(
        template, f"campps-{service}-nonprod-gha-live-check-policy"
    )
    role = find_deploy_role(template, f"campps-{service}-nonprod-gha-deploy-role")
    assert {"Ref": policy_id} in role["Properties"]["ManagedPolicyArns"]
    statements = {
        s["Sid"]: s for s in policy["Properties"]["PolicyDocument"]["Statement"]
    }
    secrets = statements["LiveCheckSecretRead"]
    assert list(normalize_actions(secrets["Action"])) == [
        "secretsmanager:GetSecretValue"
    ]
    expected = (
        [
            "campps/payments/nonprod/stripe/restricted-key",
            "campps/payments/nonprod/stripe/connect-webhook-signing-secret",
        ]
        if service == "payments"
        else [
            "campps/web-app/e2e/fixture",
            "campps/identity-access/nonprod/workos/api-key",
        ]
    )
    assert list(secrets["Resource"]) == [
        _secretsmanager_arn(f"{name}-??????") for name in expected
    ]
    access = statements["LiveCheckTableAccess"]
    expected_tables = (
        ["campps-payments-nonprod"]
        if service == "payments"
        else [
            "campps-coppa-consent-nonprod",
            "campps-identity-access-nonprod",
            "campps-registration-nonprod",
        ]
    )
    assert (
        access["Resource"]
        if isinstance(access["Resource"], list)
        else [access["Resource"]]
    ) == [
        _partition_arn(f":dynamodb:us-east-1:477152411873:table/{name}")
        for name in expected_tables
    ]
    assert set(normalize_actions(access["Action"])) == (
        {
            "dynamodb:GetItem",
            "dynamodb:Query",
            "dynamodb:PutItem",
            "dynamodb:UpdateItem",
            "dynamodb:DeleteItem",
        }
        if service == "payments"
        else {"dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"}
    )
    key = statements["LiveCheckTableKey"]
    assert key["Condition"]["StringEquals"] == {
        "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
        "kms:EncryptionContext:aws:dynamodb:tableName": expected_tables,
        "kms:EncryptionContext:aws:dynamodb:subscriberId": "477152411873",
    }
    assert key["Condition"]["ForAnyValue:StringEquals"] == {
        "kms:ResourceAliases": "alias/campps-platform-nonprod-pii"
    }
    assert set(normalize_actions(key["Action"])) == (
        {"kms:Decrypt", "kms:GenerateDataKey"}
        if service == "payments"
        else {"kms:Decrypt"}
    )
    if service == "coppa-consent":
        assert statements["DataRightsGateCaller"]["Action"] == "sts:AssumeRole"
        assert statements["DataRightsGateCaller"]["Resource"] == _partition_arn(
            ":iam::477152411873:role/campps-registration-nonprod-e2e-gate-caller"
        )
        assert statements["DataRightsFulfillment"]["Action"] == "lambda:InvokeFunction"
        assert statements["DataRightsFulfillment"]["Resource"] == _partition_arn(
            ":lambda:us-east-1:477152411873:function:"
            "campps-coppa-consent-nonprod-data-rights-fulfillment"
        )
        assert statements["DataRightsGuardianWrites"]["Resource"] == [
            _partition_arn(
                f":execute-api:us-east-1:477152411873:*/nonprod/POST/tenants/*/children/*/{route}"
            )
            for route in ("consents", "data-rights-requests")
        ]
        assert statements["DataRightsPeerDiscovery"]["Action"] == "ssm:GetParameter"
        assert all(
            "/nonprod/api-url" in resource
            for resource in _rendered_resources(statements["DataRightsPeerDiscovery"])
        )
    else:
        assert not any(sid.startswith("DataRights") for sid in statements)
    boundary = find_managed_policy(template, repo.permissions_boundary_name("nonprod"))
    assert "LiveCheck" not in json.dumps(boundary)


@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize("service", ["payments", "coppa-consent", "tenant-setup"])
def test_live_check_policy_does_not_grant_access_outside_nonprod_proof_services(
    service: str, environment: DeployEnvironment
) -> None:
    repo = ServiceRepository(name=service, repository=f"infiquetra/campps-{service}")
    template = synth_template_for_repositories(repo, target_environment=environment)
    assert "LiveCheck" not in json.dumps(template.to_json())


# --- campps-payments platform-fee live-check role (campps-payments#308) ------

PAYMENTS_REPO = ServiceRepository(
    name="payments", repository="infiquetra/campps-payments"
)


def test_payments_live_check_role_trusts_only_the_live_tests_environment() -> None:
    template = synth_template_for_repositories(PAYMENTS_REPO)
    policy_id, _ = find_managed_policy_with_logical_id(
        template, PAYMENTS_LIVE_CHECK_ROLE_POLICY_NAME
    )
    role_id, role = _find_role_with_logical_id(template, PAYMENTS_LIVE_CHECK_ROLE_NAME)
    assert role["Properties"]["MaxSessionDuration"] == 3600
    assert role["Properties"]["ManagedPolicyArns"] == [{"Ref": policy_id}]
    assert "Policies" not in role["Properties"]
    assert get_assume_role_statement(role)["Condition"] == {
        "StringEquals": {
            "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
            "token.actions.githubusercontent.com:sub": (
                "repo:infiquetra/campps-payments:environment:nonprod-live-tests"
            ),
        }
    }
    deploy_role = find_deploy_role(template, PAYMENTS_REPO.role_name("nonprod"))
    assert {"Ref": policy_id} not in deploy_role["Properties"]["ManagedPolicyArns"]
    output = template.to_json()["Outputs"]["CamppsPaymentsLiveCheckRoleArn"]
    assert output["Value"] == {"Fn::GetAtt": [role_id, "Arn"]}


def test_payments_live_check_role_grants_only_the_test_camp() -> None:
    template = synth_template_for_repositories(PAYMENTS_REPO)
    policy = find_managed_policy(template, PAYMENTS_LIVE_CHECK_ROLE_POLICY_NAME)
    statements = {
        s["Sid"]: s for s in policy["Properties"]["PolicyDocument"]["Statement"]
    }
    assert {
        sid: set(normalize_actions(s["Action"])) for sid, s in statements.items()
    } == {
        "LiveCheckStripeTestSecretRead": {"secretsmanager:GetSecretValue"},
        "LiveCheckTestCampRead": {"dynamodb:GetItem", "dynamodb:Query"},
        "LiveCheckTestCampWrite": {
            "dynamodb:PutItem",
            "dynamodb:UpdateItem",
            "dynamodb:DeleteItem",
            "dynamodb:ConditionCheckItem",
        },
        "LiveCheckTestCampRegistrationIndex": {"dynamodb:Query"},
        "LiveCheckTableKey": {"kms:Decrypt", "kms:GenerateDataKey"},
        "PrerequisiteCodeArtifactAuth": {"codeartifact:GetAuthorizationToken"},
        "PrerequisiteCodeArtifactRead": {"codeartifact:ReadFromRepository"},
        "PrerequisiteCodeArtifactBearerToken": {"sts:GetServiceBearerToken"},
    }
    assert statements["LiveCheckStripeTestSecretRead"]["Resource"] == [
        _secretsmanager_arn(f"campps/payments/nonprod/stripe/{name}-??????")
        for name in ("restricted-key", "connect-webhook-signing-secret")
    ]
    table = ":dynamodb:us-east-1:477152411873:table/campps-payments-nonprod"
    rows = [
        "TENANT#test-tenant-connect",
        "IDEM#test-tenant-connect#*",
        "PROCREF#stripe#*",
        "STRIPE_EVENT#evt_fee_*",
    ]
    for sid, arn, keys in (
        ("LiveCheckTestCampRead", table, [*rows, "CONNECTACCT#acct_*"]),
        ("LiveCheckTestCampWrite", table, [*rows, "OUTBOX#test-tenant-connect"]),
        (
            "LiveCheckTestCampRegistrationIndex",
            f"{table}/index/GSI2",
            "REG#test-tenant-connect#*",
        ),
    ):
        assert statements[sid]["Resource"] == _partition_arn(arn), sid
        condition = statements[sid]["Condition"]
        actual = condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
        assert ([actual] if isinstance(actual, str) else actual) == (
            [keys] if isinstance(keys, str) else keys
        ), sid
        assert condition["Null"] == {"dynamodb:LeadingKeys": "false"}, sid
    assert statements["LiveCheckTableKey"]["Condition"] == {
        "StringEquals": {
            "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
            "kms:EncryptionContext:aws:dynamodb:tableName": "campps-payments-nonprod",
            "kms:EncryptionContext:aws:dynamodb:subscriberId": "477152411873",
        },
        "ForAnyValue:StringEquals": {
            "kms:ResourceAliases": "alias/campps-platform-nonprod-pii"
        },
    }


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_payments_live_check_role_is_nonprod_only(
    environment: DeployEnvironment,
) -> None:
    template = synth_template_for_repositories(
        PAYMENTS_REPO, target_environment=environment
    )
    assert "gha-live-check" not in json.dumps(template.to_json())
