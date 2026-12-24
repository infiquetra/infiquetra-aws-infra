"""CAMPPS workload-account deploy roles for GitHub Actions."""

from collections.abc import Sequence
from typing import Any, Literal

from aws_cdk import ArnFormat, CfnOutput, Duration, Stack
from aws_cdk import aws_iam as iam
from constructs import Construct

from infiquetra_aws_infra.campps_service_registry import (
    CAMPPS_SERVICE_REPOSITORIES,
    DeployEnvironment,
    ServiceRepository,
)

CAMPPS_NONPROD_ACCOUNT_ID = "477152411873"
CAMPPS_STAGING_ACCOUNT_ID = "050922968859"
CAMPPS_PROD_ACCOUNT_ID = "431643435299"

GITHUB_OIDC_URL = "https://token.actions.githubusercontent.com"
GITHUB_OIDC_HOST = "token.actions.githubusercontent.com"
GITHUB_OIDC_AUDIENCE = "sts.amazonaws.com"

CODEARTIFACT_DOMAIN = "infiquetra"
CODEARTIFACT_REPOSITORY = "campps"

#: The out-of-scope tenant the campps-tenant-setup go-live gate reads to prove
#: ``tenant.read`` is denied to a registered service principal that holds no
#: ``subject_actions``. Must stay in step with
#: ``CAMPPS_GOLIVE_OUT_OF_SCOPE_TENANT_ID`` in that repo's deploy-nonprod
#: workflow. Deliberately a tenant that does not exist: the grant below names it
#: literally, so wildcarding the API id costs nothing.
TENANT_READ_DENY_GATE_TENANT_ID = "tenant-out-of-scope-golive"

#: Canary stack the campps-platform nonprod deploy role describes to read
#: ``HealthUrl``. Pinned to the nonprod literal so a forgotten environment gate
#: cannot name a staging or production stack. Cross-repo coupling: this is the
#: construct id in campps-e2e-canary ``infra/app.py``.
PLATFORM_E2E_CANARY_STACK_NAME = "campps-e2e-canary-nonprod"

#: Explicit ``function_name`` of the canary health Lambda (campps-e2e-canary
#: ``E2ECanaryStack``). The live Function URL is IAM-authed on this function.
#: The function resource policy names the *canary* deploy role, not platform's,
#: so the platform role needs an identity-based ``InvokeFunctionUrl`` grant.
PLATFORM_E2E_CANARY_HEALTH_FUNCTION_NAME = "campps-e2e-canary-nonprod-health"

#: Dedicated CI CodeArtifact-read role for campps-coppa-consent. CI jobs have
#: no GitHub Environment binding, so they cannot assume the deploy role
#: (trust is ``environment:nonprod`` only). Nonprod stack only.
COPPA_CONSENT_CI_READONLY_ROLE_NAME = "campps-coppa-consent-gha-ci-readonly-role"
COPPA_CONSENT_CI_READONLY_POLICY_NAME = "campps-coppa-consent-gha-ci-readonly-policy"
COPPA_CONSENT_CI_READONLY_SUBJECTS: tuple[str, ...] = (
    "repo:infiquetra/campps-coppa-consent:ref:refs/heads/main",
    "repo:infiquetra/campps-coppa-consent:pull_request",
)

COPPA_HORIZON_PROOF_POLICY_NAME = "campps-coppa-consent-nonprod-horizon-proof-policy"

#: Verified by the lead against the nonprod environment configuration after
#: tenant-setup fixture repair run 40658035352 on 2026-10-28. The workflow's
#: CAMPPS_SCOPED_SESSION_FIXTURE_TENANT_ID must match this literal. A changed
#: fixture fails its first table read until this grant is separately reviewed.
TENANT_SCOPED_SESSION_FIXTURE_ID = "526f523a-88b9-4d43-a118-8e02c5bdffe0"
TENANT_FIXTURE_REPAIR_POLICY_NAME = "campps-tenant-setup-nonprod-fixture-repair-policy"

#: Dedicated GitHub Actions role for the campps-web-app nonprod live suites.
#: Trust is the ``nonprod-live-tests`` environment, not the deploy environment.
#: The nonprod stack is the only stack that mints it.
WEB_APP_LIVE_TEST_ROLE_NAME = "campps-web-app-nonprod-gha-live-test-role"
WEB_APP_LIVE_TEST_POLICY_NAME = "campps-web-app-nonprod-gha-live-test-policy"
WEB_APP_LIVE_TEST_SUBJECT = (
    "repo:infiquetra/campps-web-app:environment:nonprod-live-tests"
)
WEB_APP_LIVE_TEST_EXPIRY_SWEEP_FUNCTION = "campps-registration-nonprod-expiry-sweep"

#: Dedicated GitHub Actions role for the campps-payments platform-fee live check
#: (campps-payments#308). Trust is the ``nonprod-live-tests`` environment, not
#: the deploy environment. The nonprod stack is the only stack that mints it.
PAYMENTS_LIVE_CHECK_ROLE_NAME = "campps-payments-nonprod-gha-live-check"
PAYMENTS_LIVE_CHECK_ROLE_POLICY_NAME = (
    "campps-payments-nonprod-gha-live-check-role-policy"
)
PAYMENTS_LIVE_CHECK_SUBJECT = (
    "repo:infiquetra/campps-payments:environment:nonprod-live-tests"
)
#: The seeded Stripe Connect test camp (``FEE_CAMP_TENANT`` in that repo's
#: tests/live/connect_support.py). The table grants below name it literally.
PAYMENTS_LIVE_CHECK_TENANT = "test-tenant-connect"


class CamppsDeployRolesStack(Stack):
    """Create per-service GitHub Actions deploy roles in a CAMPPS account."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        target_environment: DeployEnvironment,
        service_repositories: Sequence[ServiceRepository] = CAMPPS_SERVICE_REPOSITORIES,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        oidc_provider = iam.CfnOIDCProvider(
            self,
            "GitHubActionsOidcProvider",
            url=GITHUB_OIDC_URL,
            client_id_list=[GITHUB_OIDC_AUDIENCE],
        )

        for service_repository in service_repositories:
            if target_environment not in service_repository.environments:
                continue

            deploy_role = self._create_deploy_role(
                oidc_provider=oidc_provider,
                service_repository=service_repository,
                target_environment=target_environment,
            )
            permissions_boundary = self._create_app_permissions_boundary(
                service_repository=service_repository,
                target_environment=target_environment,
            )
            deploy_policies = self._create_deploy_policies(
                service_repository=service_repository,
                target_environment=target_environment,
                permissions_boundary=permissions_boundary,
            )
            for deploy_policy in deploy_policies:
                deploy_role.add_managed_policy(deploy_policy)

            live_check_policy = self._create_nonprod_live_check_policy(
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if live_check_policy is not None:
                deploy_role.add_managed_policy(live_check_policy)

            horizon_proof_policy = self._create_coppa_horizon_proof_policy(
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if horizon_proof_policy is not None:
                deploy_role.add_managed_policy(horizon_proof_policy)

            fixture_repair_policy = self._create_tenant_fixture_repair_policy(
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if fixture_repair_policy is not None:
                deploy_role.add_managed_policy(fixture_repair_policy)

            seam_proof_policy = self._create_scope_seam_proof_policy(
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if seam_proof_policy is not None:
                deploy_role.add_managed_policy(seam_proof_policy)

            tenant_read_deny_gate_policy = self._create_tenant_read_deny_gate_policy(
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if tenant_read_deny_gate_policy is not None:
                deploy_role.add_managed_policy(tenant_read_deny_gate_policy)

            e2e_credentials_policy = self._create_tenant_setup_e2e_credentials_policy(
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if e2e_credentials_policy is not None:
                deploy_role.add_managed_policy(e2e_credentials_policy)

            web_app_e2e_credentials_policy = (
                self._create_web_app_e2e_credentials_policy(
                    service_repository=service_repository,
                    target_environment=target_environment,
                )
            )
            if web_app_e2e_credentials_policy is not None:
                deploy_role.add_managed_policy(web_app_e2e_credentials_policy)

            identity_scope_readback_policy = (
                self._create_e2e_canary_identity_scope_readback_policy(
                    service_repository=service_repository,
                    target_environment=target_environment,
                )
            )
            if identity_scope_readback_policy is not None:
                deploy_role.add_managed_policy(identity_scope_readback_policy)

            e2e_canary_health_policy = self._create_platform_e2e_canary_health_policy(
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if e2e_canary_health_policy is not None:
                deploy_role.add_managed_policy(e2e_canary_health_policy)

            live_proof_role = self._create_e2e_canary_live_proof_role(
                oidc_provider=oidc_provider,
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if live_proof_role is not None:
                CfnOutput(
                    self,
                    "CamppsE2eCanaryLiveProofRoleArn",
                    value=live_proof_role.role_arn,
                    description=(
                        "Nonprod live-proof role ARN for "
                        f"{service_repository.repository}"
                    ),
                )

            live_test_role = self._create_web_app_live_test_role(
                oidc_provider=oidc_provider,
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if live_test_role is not None:
                CfnOutput(
                    self,
                    "CamppsWebAppLiveTestRoleArn",
                    value=live_test_role.role_arn,
                    description=(
                        "Nonprod live-test role ARN for "
                        f"{service_repository.repository}"
                    ),
                )

            payments_live_check_role = self._create_payments_live_check_role(
                oidc_provider=oidc_provider,
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if payments_live_check_role is not None:
                CfnOutput(
                    self,
                    "CamppsPaymentsLiveCheckRoleArn",
                    value=payments_live_check_role.role_arn,
                    description=(
                        "Nonprod live-check role ARN for "
                        f"{service_repository.repository}"
                    ),
                )

            ci_readonly_role = self._create_coppa_consent_ci_readonly_role(
                oidc_provider=oidc_provider,
                service_repository=service_repository,
                target_environment=target_environment,
            )
            if ci_readonly_role is not None:
                CfnOutput(
                    self,
                    "CamppsCoppaConsentCiReadonlyRoleArn",
                    value=ci_readonly_role.role_arn,
                    description=(
                        "CI CodeArtifact-read role ARN for "
                        f"{service_repository.repository} "
                        "(no environment binding)"
                    ),
                )

            CfnOutput(
                self,
                f"{self._logical_id_prefix(service_repository.name)}DeployRoleArn",
                value=deploy_role.role_arn,
                description=(
                    f"Deploy role ARN for {service_repository.repository} "
                    f"{target_environment} deployments"
                ),
            )

    def _create_nonprod_live_check_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.ManagedPolicy | None:
        """Runtime reads for the two main-only, manually dispatched nonprod proofs.

        Application permissions boundaries stay unchanged: these grants attach
        to the GHA deploy roles, never to service Lambda roles.
        """
        service = service_repository.name
        if target_environment != "nonprod" or service not in (
            "payments",
            "coppa-consent",
        ):
            return None
        tables: tuple[str, ...]
        if service == "payments":
            secrets = (
                "campps/payments/nonprod/stripe/restricted-key",
                "campps/payments/nonprod/stripe/connect-webhook-signing-secret",
            )
            tables = ("campps-payments-nonprod",)
            actions = [
                "dynamodb:GetItem",
                "dynamodb:Query",
                "dynamodb:PutItem",
                "dynamodb:UpdateItem",
                "dynamodb:DeleteItem",
            ]
        else:
            secrets = (
                "campps/web-app/e2e/fixture",
                "campps/identity-access/nonprod/workos/api-key",
            )
            tables = (
                "campps-coppa-consent-nonprod",
                "campps-identity-access-nonprod",
                "campps-registration-nonprod",
            )
            actions = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"]
        statements = [
            iam.PolicyStatement(
                sid="LiveCheckSecretRead",
                actions=["secretsmanager:GetSecretValue"],
                resources=[
                    self.format_arn(
                        service="secretsmanager",
                        resource="secret",
                        resource_name=f"{name}-??????",
                        arn_format=ArnFormat.COLON_RESOURCE_NAME,
                    )
                    for name in secrets
                ],
            ),
            iam.PolicyStatement(
                sid="LiveCheckTableAccess",
                actions=actions,
                resources=[
                    self.format_arn(
                        service="dynamodb",
                        resource="table",
                        resource_name=name,
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    )
                    for name in tables
                ],
            ),
            iam.PolicyStatement(
                sid="LiveCheckTableKey",
                actions=["kms:Decrypt", "kms:GenerateDataKey"]
                if service == "payments"
                else ["kms:Decrypt"],
                resources=[
                    self.format_arn(
                        service="kms",
                        resource="key",
                        resource_name="*",
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    )
                ],
                conditions={
                    "StringEquals": {
                        "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
                        "kms:EncryptionContext:aws:dynamodb:tableName": list(tables),
                        "kms:EncryptionContext:aws:dynamodb:subscriberId": (
                            CAMPPS_NONPROD_ACCOUNT_ID
                        ),
                    },
                    "ForAnyValue:StringEquals": {
                        "kms:ResourceAliases": "alias/campps-platform-nonprod-pii",
                    },
                },
            ),
        ]
        if service == "coppa-consent":
            statements.extend(
                [
                    iam.PolicyStatement(
                        sid="DataRightsGateCaller",
                        actions=["sts:AssumeRole"],
                        resources=[
                            self.format_arn(
                                service="iam",
                                region="",
                                resource="role",
                                resource_name="campps-registration-nonprod-e2e-gate-caller",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="DataRightsGuardianWrites",
                        actions=["execute-api:Invoke"],
                        resources=[
                            self.format_arn(
                                service="execute-api",
                                resource="*",
                                resource_name=f"nonprod/POST/tenants/*/children/*/{route}",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                            for route in ("consents", "data-rights-requests")
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="DataRightsFulfillment",
                        actions=["lambda:InvokeFunction"],
                        resources=[
                            self.format_arn(
                                service="lambda",
                                resource="function",
                                resource_name="campps-coppa-consent-nonprod-data-rights-fulfillment",
                                arn_format=ArnFormat.COLON_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="DataRightsPeerDiscovery",
                        actions=["ssm:GetParameter"],
                        resources=[
                            self.format_arn(
                                service="ssm",
                                resource="parameter",
                                resource_name=f"campps/services/{peer}/nonprod/api-url",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                            for peer in (
                                "coppa-consent",
                                "identity-access",
                                "registration",
                                "health-forms",
                                "activities-achievements",
                                "payments",
                                "tenant-setup",
                            )
                        ],
                    ),
                ]
            )
        return iam.ManagedPolicy(
            self,
            f"{self._logical_id_prefix(service)}LiveCheckPolicy",
            managed_policy_name=f"campps-{service}-nonprod-gha-live-check-policy",
            description="Scoped nonprod fee and parent-data-rights proof access",
            statements=statements,
        )

    def _create_coppa_horizon_proof_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.ManagedPolicy | None:
        """Allow the consent CI proof to manage only its synthetic timers."""
        if (
            service_repository.name != "coppa-consent"
            or target_environment != "nonprod"
        ):
            return None

        schedule_prefix = (
            "arn:aws:scheduler:us-east-1:477152411873:schedule/"
            "campps-coppa-consent-nonprod-child-retention/ci-retention-horizon-*"
        )
        return iam.ManagedPolicy(
            self,
            "CoppaConsentHorizonProofPolicy",
            managed_policy_name=COPPA_HORIZON_PROOF_POLICY_NAME,
            statements=[
                iam.PolicyStatement(
                    sid="SyntheticSchedules",
                    actions=[
                        "scheduler:CreateSchedule",
                        "scheduler:GetSchedule",
                        "scheduler:DeleteSchedule",
                    ],
                    resources=[f"{schedule_prefix}-short", f"{schedule_prefix}-long"],
                ),
                # Neither list operation supports a resource ARN. The script
                # bounds pagination and emits counts, not schedule names.
                iam.PolicyStatement(
                    sid="Inventory",
                    actions=[
                        "scheduler:ListSchedules",
                        "servicequotas:ListServiceQuotas",
                    ],
                    resources=["*"],
                    conditions={"StringEquals": {"aws:RequestedRegion": "us-east-1"}},
                ),
                iam.PolicyStatement(
                    sid="SchedulerRole",
                    actions=["iam:PassRole"],
                    resources=[
                        self.format_arn(
                            service="iam",
                            region="",
                            account=CAMPPS_NONPROD_ACCOUNT_ID,
                            resource="role",
                            resource_name=(
                                "campps-coppa-consent-nonprod-child-retention-scheduler"
                            ),
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                    conditions={
                        "StringEquals": {
                            "iam:PassedToService": "scheduler.amazonaws.com"
                        }
                    },
                ),
            ],
        )

    def _create_tenant_fixture_repair_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.ManagedPolicy | None:
        """Allow the guarded CI repair to touch one verified synthetic tenant."""
        if service_repository.name != "tenant-setup" or target_environment != "nonprod":
            return None

        tenant_key = f"TENANT#{TENANT_SCOPED_SESSION_FIXTURE_ID}"
        table_arn = (
            "arn:aws:dynamodb:us-east-1:477152411873:table/campps-tenant-setup-nonprod"
        )

        def leading_keys(*keys: str, transactional: bool = False) -> dict[str, Any]:
            condition: dict[str, Any] = {
                "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": list(keys)},
                # ForAllValues alone matches a missing multivalue context key.
                "Null": {"dynamodb:LeadingKeys": "false"},
            }
            if transactional:
                condition["StringEquals"] = {
                    "dynamodb:EnclosingOperation": "TransactWriteItems"
                }
            return condition

        return iam.ManagedPolicy(
            self,
            "TenantFixtureRepairPolicy",
            managed_policy_name=TENANT_FIXTURE_REPAIR_POLICY_NAME,
            statements=[
                iam.PolicyStatement(
                    sid="FixtureReads",
                    actions=["dynamodb:GetItem", "dynamodb:Query"],
                    resources=[table_arn],
                    conditions=leading_keys(tenant_key),
                ),
                # DynamoDB authorizes transactional puts and updates with the
                # corresponding item actions, not a TransactWriteItems action.
                iam.PolicyStatement(
                    sid="FixturePuts",
                    actions=["dynamodb:PutItem"],
                    resources=[table_arn],
                    conditions=leading_keys(
                        tenant_key, f"{tenant_key}#ADMIN_AUDIT", transactional=True
                    ),
                ),
                iam.PolicyStatement(
                    sid="FixtureUpdates",
                    actions=["dynamodb:UpdateItem"],
                    resources=[table_arn],
                    conditions=leading_keys(tenant_key, transactional=True),
                ),
                # The table uses the platform customer-managed key. Keep access
                # service-mediated and bound to this table and account.
                iam.PolicyStatement(
                    sid="TableKey",
                    actions=["kms:Decrypt", "kms:GenerateDataKey"],
                    resources=["*"],
                    conditions={
                        "StringEquals": {
                            "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
                            "kms:EncryptionContext:aws:dynamodb:tableName": (
                                "campps-tenant-setup-nonprod"
                            ),
                            "kms:EncryptionContext:aws:dynamodb:subscriberId": (
                                CAMPPS_NONPROD_ACCOUNT_ID
                            ),
                        },
                        "ForAnyValue:StringEquals": {
                            "kms:ResourceAliases": "alias/campps-platform-nonprod-pii"
                        },
                    },
                ),
            ],
        )

    def _create_deploy_role(
        self,
        *,
        oidc_provider: iam.CfnOIDCProvider,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.Role:
        return iam.Role(
            self,
            f"{self._logical_id_prefix(service_repository.name)}DeployRole",
            role_name=service_repository.role_name(target_environment),
            assumed_by=iam.FederatedPrincipal(
                federated=oidc_provider.attr_arn,
                conditions={
                    "StringEquals": {
                        f"{GITHUB_OIDC_HOST}:aud": GITHUB_OIDC_AUDIENCE,
                        f"{GITHUB_OIDC_HOST}:sub": service_repository.github_subject(
                            target_environment
                        ),
                    }
                },
                assume_role_action="sts:AssumeRoleWithWebIdentity",
            ),
            max_session_duration=Duration.hours(2),
            description=(
                f"GitHub Actions deploy role for {service_repository.repository} "
                f"{target_environment}"
            ),
        )

    def _create_app_permissions_boundary(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.ManagedPolicy:
        prefix = f"campps-{service_repository.name}-{target_environment}"
        return iam.ManagedPolicy(
            self,
            f"{self._logical_id_prefix(service_repository.name)}AppPermissionsBoundary",
            managed_policy_name=service_repository.permissions_boundary_name(
                target_environment
            ),
            description=(
                f"Maximum app role permissions for {service_repository.repository} "
                f"{target_environment}"
            ),
            statements=[
                iam.PolicyStatement(
                    actions=["cloudwatch:PutMetricData"],
                    resources=["*"],
                ),
                iam.PolicyStatement(
                    actions=[
                        "dynamodb:BatchGetItem",
                        "dynamodb:BatchWriteItem",
                        "dynamodb:DeleteItem",
                        "dynamodb:GetItem",
                        "dynamodb:PutItem",
                        "dynamodb:Query",
                        "dynamodb:Scan",
                        "dynamodb:UpdateItem",
                    ],
                    resources=[
                        self.format_arn(
                            service="dynamodb",
                            resource="table",
                            resource_name=f"{prefix}-*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    actions=["events:PutEvents"],
                    resources=[
                        self.format_arn(
                            service="events",
                            resource="event-bus",
                            resource_name=f"{prefix}-*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    actions=[
                        "kms:Decrypt",
                        "kms:DescribeKey",
                        "kms:Encrypt",
                        "kms:GenerateDataKey",
                    ],
                    resources=[
                        self.format_arn(
                            service="kms",
                            resource="key",
                            resource_name="*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                    conditions={
                        "StringEquals": {
                            "aws:ResourceTag/Service": service_repository.name,
                            "aws:ResourceTag/Environment": target_environment,
                        }
                    },
                ),
                iam.PolicyStatement(
                    actions=[
                        "logs:CreateLogStream",
                        "logs:PutLogEvents",
                    ],
                    resources=[
                        self.format_arn(
                            service="logs",
                            resource="log-group",
                            resource_name=f"/aws/lambda/{prefix}-*:log-stream:*",
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[
                        self.format_arn(
                            service="secretsmanager",
                            resource="secret",
                            resource_name=(
                                f"campps/{service_repository.name}/{target_environment}/*"
                            ),
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    actions=[
                        "sqs:ChangeMessageVisibility",
                        "sqs:DeleteMessage",
                        "sqs:GetQueueAttributes",
                        "sqs:ReceiveMessage",
                        "sqs:SendMessage",
                    ],
                    resources=[
                        self.format_arn(
                            service="sqs",
                            resource=f"{prefix}-*",
                            arn_format=ArnFormat.NO_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    actions=["ssm:GetParameter", "ssm:GetParameters"],
                    resources=[
                        self.format_arn(
                            service="ssm",
                            resource="parameter",
                            resource_name=(
                                f"campps/{service_repository.name}/{target_environment}/*"
                            ),
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
            ],
        )

    def _create_deploy_policies(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
        permissions_boundary: iam.ManagedPolicy,
    ) -> tuple[iam.ManagedPolicy, ...]:
        """Select the deploy policy builder for the service deploy profile.

        ``serverless-api`` and ``platform-foundation`` each return a split set
        of managed policies to stay under the IAM managed-policy size limit.
        The ``codeartifact-publish`` and ``web-app`` profiles each return a
        single managed policy.

        Every recognized profile is matched explicitly; an unknown profile
        raises rather than falling back to ``serverless-api``, so a typo can
        never silently mint an over-privileged serverless-api role.
        """
        profile = service_repository.deploy_profile
        if profile == "serverless-api":
            return self._create_serverless_api_deploy_policies(
                service_repository=service_repository,
                target_environment=target_environment,
                permissions_boundary=permissions_boundary,
            )
        if profile == "platform-foundation":
            return self._create_platform_foundation_deploy_policies(
                service_repository=service_repository,
                target_environment=target_environment,
                permissions_boundary=permissions_boundary,
            )
        if profile == "codeartifact-publish":
            return (
                self._create_codeartifact_publish_deploy_policy(
                    service_repository=service_repository,
                    target_environment=target_environment,
                    permissions_boundary=permissions_boundary,
                ),
            )
        if profile == "web-app":
            return (
                self._create_web_app_deploy_policy(
                    service_repository=service_repository,
                    target_environment=target_environment,
                    permissions_boundary=permissions_boundary,
                ),
            )
        raise ValueError(f"unknown deploy_profile: {profile!r}")

    def _codeartifact_domain_arn(self) -> str:
        return str(
            self.format_arn(
                service="codeartifact",
                resource="domain",
                resource_name=CODEARTIFACT_DOMAIN,
                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
            )
        )

    def _codeartifact_repository_arn(self) -> str:
        return str(
            self.format_arn(
                service="codeartifact",
                resource="repository",
                resource_name=f"{CODEARTIFACT_DOMAIN}/{CODEARTIFACT_REPOSITORY}",
                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
            )
        )

    def _codeartifact_package_arn(self) -> str:
        return str(
            self.format_arn(
                service="codeartifact",
                resource="package",
                resource_name=f"{CODEARTIFACT_DOMAIN}/{CODEARTIFACT_REPOSITORY}/*",
                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
            )
        )

    def _codeartifact_consume_statements(
        self, *, projection: Literal["ci_sync", "locked_index"] = "ci_sync"
    ) -> list[iam.PolicyStatement]:
        """Read grant so CI ``uv sync`` can pull the pinned campps-contracts dep.

        ``ci_sync`` is the existing consumer projection, including metadata
        reads and an unconditioned bearer token. ``locked_index`` is the
        narrower bootstrap grant: domain token, repository read, and a
        CodeArtifact-only bearer condition. Existing callers keep ``ci_sync``.
        """
        if projection == "locked_index":
            return [
                iam.PolicyStatement(
                    sid="PrerequisiteCodeArtifactAuth",
                    actions=["codeartifact:GetAuthorizationToken"],
                    resources=[self._codeartifact_domain_arn()],
                ),
                iam.PolicyStatement(
                    sid="PrerequisiteCodeArtifactRead",
                    actions=["codeartifact:ReadFromRepository"],
                    resources=[self._codeartifact_repository_arn()],
                ),
                iam.PolicyStatement(
                    sid="PrerequisiteCodeArtifactBearerToken",
                    actions=["sts:GetServiceBearerToken"],
                    resources=["*"],
                    conditions={
                        "StringEquals": {
                            "sts:AWSServiceName": "codeartifact.amazonaws.com"
                        }
                    },
                ),
            ]
        return [
            iam.PolicyStatement(
                sid="CodeArtifactConsumeAuth",
                actions=[
                    "codeartifact:GetAuthorizationToken",
                    "codeartifact:GetRepositoryEndpoint",
                ],
                resources=[
                    self._codeartifact_domain_arn(),
                    self._codeartifact_repository_arn(),
                ],
            ),
            iam.PolicyStatement(
                sid="CodeArtifactConsumeRead",
                actions=[
                    "codeartifact:DescribePackageVersion",
                    "codeartifact:GetPackageVersionAsset",
                    "codeartifact:ListPackageVersionAssets",
                    "codeartifact:ReadFromRepository",
                ],
                resources=[
                    self._codeartifact_repository_arn(),
                    self._codeartifact_package_arn(),
                ],
            ),
            iam.PolicyStatement(
                sid="CodeArtifactBearerToken",
                actions=["sts:GetServiceBearerToken"],
                resources=["*"],
            ),
        ]

    def _cdk_bootstrap_role_statements(self) -> list[iam.PolicyStatement]:
        """Allow assuming the CDK modern-bootstrap roles + passing cfn-exec.

        CDK deploys with a restricted GitHub Actions principal by assuming the
        ``cdk-hnb659fds`` bootstrap deploy/file-publishing/image-publishing/
        lookup roles, then handing CloudFormation the bootstrap cfn-exec role.
        Without these grants CDK falls back to acting as the GitHub Actions
        deploy role directly, which then lacks ``iam:PassRole`` on the
        bootstrap cfn-exec role and the deploy fails. Scoped to the
        ``hnb659fds`` qualifier in this account and region only.
        """
        return [
            iam.PolicyStatement(
                sid="CdkBootstrapAssumeRoles",
                actions=["sts:AssumeRole"],
                resources=[
                    f"arn:aws:iam::{self.account}:role/"
                    f"cdk-hnb659fds-*-{self.account}-{self.region}",
                ],
            ),
            iam.PolicyStatement(
                sid="CdkBootstrapPassExecRole",
                actions=["iam:PassRole"],
                resources=[
                    f"arn:aws:iam::{self.account}:role/"
                    f"cdk-hnb659fds-cfn-exec-role-{self.account}-{self.region}",
                ],
            ),
        ]

    def _cloudformation_baseline_statements(
        self,
        *,
        prefix: str,
    ) -> list[iam.PolicyStatement]:
        """CloudFormation + CDK-assets S3 + cdk-bootstrap SSM read baseline."""
        return [
            iam.PolicyStatement(
                sid="CloudFormationDeployments",
                actions=[
                    "cloudformation:CancelUpdateStack",
                    "cloudformation:ContinueUpdateRollback",
                    "cloudformation:CreateChangeSet",
                    "cloudformation:CreateStack",
                    "cloudformation:DeleteChangeSet",
                    "cloudformation:DeleteStack",
                    "cloudformation:DescribeChangeSet",
                    "cloudformation:DescribeStackEvents",
                    "cloudformation:DescribeStackResource",
                    "cloudformation:DescribeStackResources",
                    "cloudformation:DescribeStacks",
                    "cloudformation:ExecuteChangeSet",
                    "cloudformation:GetTemplate",
                    "cloudformation:GetTemplateSummary",
                    "cloudformation:SetStackPolicy",
                    "cloudformation:UpdateStack",
                ],
                resources=[
                    # Services name their base stack exactly `{prefix}` (no
                    # component suffix); the `-*` pattern alone excludes it.
                    self.format_arn(
                        service="cloudformation",
                        resource="stack",
                        resource_name=f"{prefix}/*",
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    ),
                    self.format_arn(
                        service="cloudformation",
                        resource="stack",
                        resource_name=f"{prefix}-*/*",
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    ),
                    self.format_arn(
                        service="cloudformation",
                        resource="changeSet",
                        resource_name="cdk-deploy-change-set/*",
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    ),
                ],
            ),
            iam.PolicyStatement(
                sid="CloudFormationTemplateValidation",
                actions=["cloudformation:ValidateTemplate"],
                resources=["*"],
            ),
            iam.PolicyStatement(
                sid="CdkAssetsBucket",
                actions=[
                    "s3:AbortMultipartUpload",
                    "s3:GetBucketLocation",
                    "s3:GetObject",
                    "s3:ListBucket",
                    "s3:ListBucketMultipartUploads",
                    "s3:PutObject",
                ],
                resources=[
                    f"arn:aws:s3:::cdk-hnb659fds-assets-{self.account}-{self.region}",
                    f"arn:aws:s3:::cdk-hnb659fds-assets-{self.account}-{self.region}/*",
                ],
            ),
            iam.PolicyStatement(
                sid="CdkBootstrapVersion",
                actions=["ssm:GetParameter"],
                resources=[
                    self.format_arn(
                        service="ssm",
                        resource="parameter",
                        resource_name="cdk-bootstrap/hnb659fds/version",
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    )
                ],
            ),
            *self._cdk_bootstrap_role_statements(),
        ]

    def _create_codeartifact_publish_deploy_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
        permissions_boundary: iam.ManagedPolicy,
    ) -> iam.ManagedPolicy:
        prefix = f"campps-{service_repository.name}-{target_environment}"
        return iam.ManagedPolicy(
            self,
            f"{self._logical_id_prefix(service_repository.name)}DeployPolicy",
            managed_policy_name=service_repository.policy_name(target_environment),
            description=(
                f"CodeArtifact publish deployment permissions for "
                f"{service_repository.repository} {target_environment}"
            ),
            statements=[
                *self._cloudformation_baseline_statements(prefix=prefix),
                *self._codeartifact_consume_statements(),
                iam.PolicyStatement(
                    sid="CodeArtifactPublishAuth",
                    actions=[
                        "codeartifact:GetAuthorizationToken",
                        "sts:GetServiceBearerToken",
                    ],
                    resources=["*"],
                ),
                iam.PolicyStatement(
                    sid="CodeArtifactPublishPackages",
                    actions=["codeartifact:PublishPackageVersion"],
                    resources=[self._codeartifact_package_arn()],
                ),
                iam.PolicyStatement(
                    sid="CodeArtifactPublishReads",
                    actions=[
                        "codeartifact:DescribeDomain",
                        "codeartifact:DescribePackageVersion",
                        "codeartifact:DescribeRepository",
                        "codeartifact:ListPackageVersions",
                        "codeartifact:ListPackages",
                        "codeartifact:ListRepositories",
                        "codeartifact:ReadFromRepository",
                    ],
                    resources=[
                        self._codeartifact_domain_arn(),
                        self._codeartifact_repository_arn(),
                        self._codeartifact_package_arn(),
                    ],
                ),
            ],
        )

    def _create_web_app_deploy_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
        permissions_boundary: iam.ManagedPolicy,
    ) -> iam.ManagedPolicy:
        """Least-privilege static-site (S3 + CloudFront) deploy policy.

        PROVISIONAL (KTD3): ``campps-web-app`` is an empty scaffold today with
        no settled deploy target, so this profile is scoped to the standard
        static-site pattern — the shared CloudFormation + CDK-bootstrap
        baseline, S3 object/bucket ops on the service's own
        ``campps-web-app-<env>-*`` buckets, and CloudFront distribution +
        invalidation + origin-access-control management. It deliberately grants
        **no** Lambda / DynamoDB / API Gateway / EventBridge / SQS / Secrets
        Manager actions. Revisit and tighten when the real web-app CDK stack
        lands (it may be Amplify or differ). See
        docs/plans/2026-06-20-c0-3-aws-infra-service-registry-oidc-plan.md.

        CloudFront create-class actions
        (``CreateDistribution``/``CreateOriginAccessControl``) do not support
        resource-level IAM scoping, so they are granted on ``*``; everything
        that can be scoped is pinned to this account's distributions.
        """
        prefix = f"campps-{service_repository.name}-{target_environment}"
        site_bucket_arn = f"arn:aws:s3:::{prefix}-*"
        distribution_arn = self.format_arn(
            service="cloudfront",
            region="",
            resource="distribution",
            resource_name="*",
            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
        )
        return iam.ManagedPolicy(
            self,
            f"{self._logical_id_prefix(service_repository.name)}DeployPolicy",
            managed_policy_name=service_repository.policy_name(target_environment),
            description=(
                f"Static-site (S3 + CloudFront) deployment permissions for "
                f"{service_repository.repository} {target_environment} "
                f"(provisional)"
            ),
            statements=[
                *self._cloudformation_baseline_statements(prefix=prefix),
                *self._codeartifact_consume_statements(),
                iam.PolicyStatement(
                    sid="StaticSiteBucket",
                    actions=[
                        "s3:CreateBucket",
                        "s3:DeleteObject",
                        "s3:GetBucketLocation",
                        "s3:GetBucketPolicy",
                        "s3:GetBucketWebsite",
                        "s3:GetEncryptionConfiguration",
                        "s3:GetObject",
                        "s3:ListBucket",
                        "s3:PutBucketPolicy",
                        "s3:PutBucketWebsite",
                        "s3:PutEncryptionConfiguration",
                        "s3:PutObject",
                    ],
                    resources=[site_bucket_arn, f"{site_bucket_arn}/*"],
                ),
                iam.PolicyStatement(
                    sid="CloudFrontDistributionManagement",
                    actions=[
                        "cloudfront:CreateInvalidation",
                        "cloudfront:GetDistribution",
                        "cloudfront:GetDistributionConfig",
                        "cloudfront:TagResource",
                        "cloudfront:UntagResource",
                        "cloudfront:UpdateDistribution",
                    ],
                    resources=[distribution_arn],
                ),
                iam.PolicyStatement(
                    sid="CloudFrontCreateAndOriginAccessControl",
                    actions=[
                        "cloudfront:CreateDistribution",
                        "cloudfront:CreateDistributionWithTags",
                        "cloudfront:CreateOriginAccessControl",
                        "cloudfront:GetOriginAccessControl",
                    ],
                    # CloudFront create-class actions have no resource-level
                    # IAM support; "*" is the AWS-documented requirement here.
                    resources=["*"],
                ),
            ],
        )

    def _create_platform_foundation_deploy_policies(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
        permissions_boundary: iam.ManagedPolicy,
    ) -> tuple[iam.ManagedPolicy, ...]:
        """Split platform-foundation grants across core/runtime/data policies.

        The combined platform-foundation document exceeds IAM's 6144-byte
        managed-policy size quota, so the identical set of permissions is
        partitioned into three managed policies, mirroring the
        ``serverless-api`` core/runtime/data split:

        * core: CloudFormation + CDK assets + CodeArtifact consume baseline
        * runtime: EventBridge bus + KMS keys/aliases + SSM platform params
        * data: IAM (bounded roles/policies) + CloudWatch + log groups +
          CodeArtifact domain/repository creation
        """
        prefix = f"campps-{service_repository.name}-{target_environment}"
        scoped_path = f"campps/{service_repository.name}/{target_environment}"
        permissions_boundary_arn = permissions_boundary.managed_policy_arn
        logical_prefix = self._logical_id_prefix(service_repository.name)
        core_policy = iam.ManagedPolicy(
            self,
            f"{logical_prefix}DeployPolicy",
            managed_policy_name=service_repository.policy_name(target_environment),
            description=(
                f"Platform foundation core deployment permissions for "
                f"{service_repository.repository} {target_environment}"
            ),
            statements=[
                *self._cloudformation_baseline_statements(prefix=prefix),
                *self._codeartifact_consume_statements(),
            ],
        )
        runtime_policy = iam.ManagedPolicy(
            self,
            f"{logical_prefix}RuntimeDeployPolicy",
            managed_policy_name=f"{prefix}-gha-runtime-policy",
            description=(
                f"Platform foundation runtime deployment permissions for "
                f"{service_repository.repository} {target_environment}"
            ),
            statements=[
                iam.PolicyStatement(
                    sid="PlatformEventBuses",
                    actions=[
                        "events:CreateEventBus",
                        "events:DeleteEventBus",
                        "events:DescribeEventBus",
                        "events:ListTagsForResource",
                        "events:TagResource",
                        "events:UntagResource",
                    ],
                    resources=[
                        self.format_arn(
                            service="events",
                            resource="event-bus",
                            resource_name=f"{prefix}-*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="PlatformKmsKeyCreation",
                    actions=["kms:CreateKey"],
                    resources=["*"],
                    conditions={
                        "StringEquals": {
                            "aws:RequestTag/Service": service_repository.name,
                            "aws:RequestTag/Environment": target_environment,
                        },
                        "ForAllValues:StringEquals": {
                            "aws:TagKeys": ["Service", "Environment"]
                        },
                    },
                ),
                iam.PolicyStatement(
                    sid="PlatformKmsAliases",
                    actions=[
                        "kms:CreateAlias",
                        "kms:DeleteAlias",
                        "kms:UpdateAlias",
                    ],
                    resources=[
                        self.format_arn(
                            service="kms",
                            resource="alias",
                            resource_name=f"{prefix}-*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="PlatformTaggedKmsKeys",
                    actions=[
                        "kms:DescribeKey",
                        "kms:EnableKeyRotation",
                        "kms:GetKeyPolicy",
                        "kms:GetKeyRotationStatus",
                        "kms:ListResourceTags",
                        "kms:PutKeyPolicy",
                        "kms:ScheduleKeyDeletion",
                        "kms:TagResource",
                        "kms:UntagResource",
                    ],
                    resources=[
                        self.format_arn(
                            service="kms",
                            resource="key",
                            resource_name="*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                    conditions={
                        "StringEquals": {
                            "aws:ResourceTag/Service": service_repository.name,
                            "aws:ResourceTag/Environment": target_environment,
                        }
                    },
                ),
                iam.PolicyStatement(
                    sid="PlatformSsmParameters",
                    actions=[
                        "ssm:AddTagsToResource",
                        "ssm:DeleteParameter",
                        "ssm:GetParameter",
                        "ssm:GetParameters",
                        "ssm:GetParametersByPath",
                        "ssm:ListTagsForResource",
                        "ssm:PutParameter",
                        "ssm:RemoveTagsFromResource",
                    ],
                    resources=[
                        self.format_arn(
                            service="ssm",
                            resource="parameter",
                            resource_name=f"{scoped_path}/*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="PlatformSsmParameterDiscovery",
                    actions=["ssm:DescribeParameters"],
                    resources=["*"],
                    conditions={"StringLike": {"ssm:Name": f"/{scoped_path}/*"}},
                ),
                iam.PolicyStatement(
                    sid="PlatformSsmParameterPathRead",
                    actions=["ssm:GetParametersByPath"],
                    resources=[
                        self.format_arn(
                            service="ssm",
                            resource="parameter",
                            resource_name=scoped_path,
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
            ],
        )
        data_policy = iam.ManagedPolicy(
            self,
            f"{logical_prefix}DataDeployPolicy",
            managed_policy_name=f"{prefix}-gha-data-policy",
            description=(
                f"Platform foundation data and configuration deployment "
                f"permissions for {service_repository.repository} "
                f"{target_environment}"
            ),
            statements=[
                iam.PolicyStatement(
                    sid="PlatformCreateBoundedRoles",
                    actions=["iam:CreateRole"],
                    resources=[
                        self.format_arn(
                            service="iam",
                            region="",
                            resource="role",
                            resource_name=f"{prefix}-*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                    conditions={
                        "StringEquals": {
                            "iam:PermissionsBoundary": permissions_boundary_arn
                        }
                    },
                ),
                iam.PolicyStatement(
                    sid="PlatformManageRoles",
                    actions=[
                        "iam:DeleteRole",
                        "iam:DeleteRolePolicy",
                        "iam:DetachRolePolicy",
                        "iam:GetRole",
                        "iam:GetRolePolicy",
                        "iam:ListAttachedRolePolicies",
                        "iam:ListRolePolicies",
                        "iam:PutRolePolicy",
                        "iam:TagRole",
                        "iam:UntagRole",
                        "iam:UpdateAssumeRolePolicy",
                        "iam:UpdateRole",
                    ],
                    resources=[
                        self.format_arn(
                            service="iam",
                            region="",
                            resource="role",
                            resource_name=f"{prefix}-*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="PlatformManagePolicies",
                    actions=[
                        "iam:CreatePolicy",
                        "iam:CreatePolicyVersion",
                        "iam:DeletePolicy",
                        "iam:DeletePolicyVersion",
                        "iam:GetPolicy",
                        "iam:GetPolicyVersion",
                        "iam:ListPolicyVersions",
                        "iam:SetDefaultPolicyVersion",
                        "iam:TagPolicy",
                        "iam:UntagPolicy",
                    ],
                    resources=[
                        self.format_arn(
                            service="iam",
                            region="",
                            resource="policy",
                            resource_name=f"{prefix}-*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="PlatformAttachPolicies",
                    actions=["iam:AttachRolePolicy"],
                    resources=[
                        self.format_arn(
                            service="iam",
                            region="",
                            resource="role",
                            resource_name=f"{prefix}-*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                    conditions={
                        "ArnLike": {
                            "iam:PolicyARN": self.format_arn(
                                service="iam",
                                region="",
                                resource="policy",
                                resource_name=f"{prefix}-*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        }
                    },
                ),
                iam.PolicyStatement(
                    sid="PlatformCloudWatchDashboards",
                    actions=[
                        "cloudwatch:DeleteDashboards",
                        "cloudwatch:GetDashboard",
                        "cloudwatch:PutDashboard",
                    ],
                    resources=[
                        self.format_arn(
                            service="cloudwatch",
                            region="",
                            resource="dashboard",
                            resource_name=f"{prefix}-*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="PlatformCloudWatchAlarms",
                    actions=[
                        "cloudwatch:DeleteAlarms",
                        "cloudwatch:DescribeAlarms",
                        "cloudwatch:PutMetricAlarm",
                    ],
                    resources=[
                        self.format_arn(
                            service="cloudwatch",
                            resource="alarm",
                            resource_name=f"{prefix}-*",
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="PlatformLogGroups",
                    actions=[
                        "logs:CreateLogGroup",
                        "logs:DeleteLogGroup",
                        "logs:DescribeLogGroups",
                        "logs:ListTagsForResource",
                        "logs:PutRetentionPolicy",
                        "logs:TagResource",
                        "logs:UntagResource",
                    ],
                    resources=[
                        self.format_arn(
                            service="logs",
                            resource="log-group",
                            resource_name=f"/campps/{service_repository.name}/"
                            f"{target_environment}-*",
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        ),
                        self.format_arn(
                            service="logs",
                            resource="log-group",
                            resource_name=f"/campps/{service_repository.name}/"
                            f"{target_environment}-*:log-stream:*",
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        ),
                    ],
                ),
                iam.PolicyStatement(
                    sid="PlatformCodeArtifactDomain",
                    actions=[
                        "codeartifact:CreateDomain",
                        "codeartifact:DescribeDomain",
                        "codeartifact:PutDomainPermissionsPolicy",
                    ],
                    resources=[self._codeartifact_domain_arn()],
                ),
                iam.PolicyStatement(
                    sid="PlatformCodeArtifactRepository",
                    actions=[
                        "codeartifact:CreateRepository",
                        "codeartifact:DescribeRepository",
                        "codeartifact:PutRepositoryPermissionsPolicy",
                        "codeartifact:ReadFromRepository",
                    ],
                    resources=[self._codeartifact_repository_arn()],
                ),
            ],
        )
        return (core_policy, runtime_policy, data_policy)

    def _shared_platform_ssm_read_statements(
        self, *, target_environment: DeployEnvironment
    ) -> list[iam.PolicyStatement]:
        """Allow service deploy workflows to read shared platform discovery params."""
        platform_path = f"campps/platform/{target_environment}"
        return [
            iam.PolicyStatement(
                sid="SharedPlatformSsmParameterReads",
                actions=["ssm:GetParameter", "ssm:GetParameters"],
                resources=[
                    self.format_arn(
                        service="ssm",
                        resource="parameter",
                        resource_name=f"{platform_path}/*",
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    )
                ],
            ),
            iam.PolicyStatement(
                sid="SharedPlatformSsmParameterPathRead",
                actions=["ssm:GetParametersByPath"],
                resources=[
                    self.format_arn(
                        service="ssm",
                        resource="parameter",
                        resource_name=platform_path,
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    ),
                    self.format_arn(
                        service="ssm",
                        resource="parameter",
                        resource_name=f"{platform_path}/*",
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    ),
                ],
            ),
        ]

    def _create_serverless_api_deploy_policies(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
        permissions_boundary: iam.ManagedPolicy,
    ) -> tuple[iam.ManagedPolicy, ...]:
        prefix = f"campps-{service_repository.name}-{target_environment}"
        app_iam_prefix = f"{prefix}-app"
        permissions_boundary_arn = permissions_boundary.managed_policy_arn
        return (
            iam.ManagedPolicy(
                self,
                f"{self._logical_id_prefix(service_repository.name)}DeployPolicy",
                managed_policy_name=service_repository.policy_name(target_environment),
                description=(
                    f"Core deployment permissions for "
                    f"{service_repository.repository} {target_environment}"
                ),
                statements=[
                    *self._codeartifact_consume_statements(),
                    iam.PolicyStatement(
                        sid="CloudFormationDeployments",
                        actions=[
                            "cloudformation:CancelUpdateStack",
                            "cloudformation:ContinueUpdateRollback",
                            "cloudformation:CreateChangeSet",
                            "cloudformation:CreateStack",
                            "cloudformation:DeleteChangeSet",
                            "cloudformation:DeleteStack",
                            "cloudformation:DescribeChangeSet",
                            "cloudformation:DescribeStackEvents",
                            "cloudformation:DescribeStackResource",
                            "cloudformation:DescribeStackResources",
                            "cloudformation:DescribeStacks",
                            "cloudformation:ExecuteChangeSet",
                            "cloudformation:GetTemplate",
                            "cloudformation:GetTemplateSummary",
                            "cloudformation:SetStackPolicy",
                            "cloudformation:UpdateStack",
                        ],
                        resources=[
                            # Services name their base stack exactly
                            # `{prefix}` (no component suffix); the `-*`
                            # pattern alone excludes it.
                            self.format_arn(
                                service="cloudformation",
                                resource="stack",
                                resource_name=f"{prefix}/*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            ),
                            self.format_arn(
                                service="cloudformation",
                                resource="stack",
                                resource_name=f"{prefix}-*/*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            ),
                            self.format_arn(
                                service="cloudformation",
                                resource="changeSet",
                                resource_name="cdk-deploy-change-set/*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            ),
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="CloudFormationTemplateValidation",
                        actions=["cloudformation:ValidateTemplate"],
                        resources=["*"],
                    ),
                    iam.PolicyStatement(
                        sid="CdkAssetsBucket",
                        actions=[
                            "s3:AbortMultipartUpload",
                            "s3:GetBucketLocation",
                            "s3:GetObject",
                            "s3:ListBucket",
                            "s3:ListBucketMultipartUploads",
                            "s3:PutObject",
                        ],
                        resources=[
                            f"arn:aws:s3:::cdk-hnb659fds-assets-{self.account}-{self.region}",
                            f"arn:aws:s3:::cdk-hnb659fds-assets-{self.account}-{self.region}/*",
                        ],
                    ),
                    *self._cdk_bootstrap_role_statements(),
                    iam.PolicyStatement(
                        sid="CreateBoundedServerlessRoles",
                        actions=["iam:CreateRole"],
                        resources=[
                            self.format_arn(
                                service="iam",
                                region="",
                                resource="role",
                                resource_name=f"{app_iam_prefix}-*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                        conditions={
                            "StringEquals": {
                                "iam:PermissionsBoundary": permissions_boundary_arn
                            }
                        },
                    ),
                    iam.PolicyStatement(
                        sid="ManageServerlessRoles",
                        actions=[
                            "iam:DeleteRole",
                            "iam:DeleteRolePolicy",
                            "iam:DetachRolePolicy",
                            "iam:GetRole",
                            "iam:GetRolePolicy",
                            "iam:ListAttachedRolePolicies",
                            "iam:ListRolePolicies",
                            "iam:PutRolePolicy",
                            "iam:TagRole",
                            "iam:UntagRole",
                            "iam:UpdateAssumeRolePolicy",
                            "iam:UpdateRole",
                        ],
                        resources=[
                            self.format_arn(
                                service="iam",
                                region="",
                                resource="role",
                                resource_name=f"{app_iam_prefix}-*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="ManageServerlessPolicies",
                        actions=[
                            "iam:CreatePolicy",
                            "iam:CreatePolicyVersion",
                            "iam:DeletePolicy",
                            "iam:DeletePolicyVersion",
                            "iam:GetPolicy",
                            "iam:GetPolicyVersion",
                            "iam:ListPolicyVersions",
                            "iam:SetDefaultPolicyVersion",
                            "iam:TagPolicy",
                            "iam:UntagPolicy",
                        ],
                        resources=[
                            self.format_arn(
                                service="iam",
                                region="",
                                resource="policy",
                                resource_name=f"{app_iam_prefix}-*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="AttachServerlessPolicies",
                        actions=["iam:AttachRolePolicy"],
                        resources=[
                            self.format_arn(
                                service="iam",
                                region="",
                                resource="role",
                                resource_name=f"{app_iam_prefix}-*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                        conditions={
                            "ArnLike": {
                                "iam:PolicyARN": self.format_arn(
                                    service="iam",
                                    region="",
                                    resource="policy",
                                    resource_name=f"{app_iam_prefix}-*",
                                    arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                                )
                            }
                        },
                    ),
                    iam.PolicyStatement(
                        sid="PassServerlessRoles",
                        actions=["iam:PassRole"],
                        resources=[
                            self.format_arn(
                                service="iam",
                                region="",
                                resource="role",
                                resource_name=f"{app_iam_prefix}-*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                        conditions={
                            "StringEquals": {
                                "iam:PassedToService": [
                                    "apigateway.amazonaws.com",
                                    "cloudformation.amazonaws.com",
                                    "events.amazonaws.com",
                                    "lambda.amazonaws.com",
                                ]
                            }
                        },
                    ),
                ],
            ),
            iam.ManagedPolicy(
                self,
                f"{self._logical_id_prefix(service_repository.name)}RuntimeDeployPolicy",
                managed_policy_name=f"{prefix}-gha-runtime-policy",
                description=(
                    f"Runtime deployment permissions for "
                    f"{service_repository.repository} {target_environment}"
                ),
                statements=[
                    iam.PolicyStatement(
                        sid="LambdaApiRuntimeResources",
                        actions=[
                            "lambda:CreateAlias",
                            "lambda:CreateEventSourceMapping",
                            "lambda:CreateFunction",
                            "lambda:DeleteAlias",
                            "lambda:DeleteEventSourceMapping",
                            "lambda:DeleteFunction",
                            "lambda:GetAlias",
                            "lambda:GetEventSourceMapping",
                            "lambda:GetFunction",
                            "lambda:GetFunctionConfiguration",
                            "lambda:ListAliases",
                            "lambda:ListEventSourceMappings",
                            "lambda:ListTags",
                            "lambda:ListVersionsByFunction",
                            "lambda:PublishVersion",
                            "lambda:RemovePermission",
                            "lambda:TagResource",
                            "lambda:UntagResource",
                            "lambda:UpdateAlias",
                            "lambda:UpdateEventSourceMapping",
                            "lambda:UpdateFunctionCode",
                            "lambda:UpdateFunctionConfiguration",
                        ],
                        resources=[
                            self.format_arn(
                                service="lambda",
                                resource="function",
                                resource_name=f"{prefix}-*",
                                arn_format=ArnFormat.COLON_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="GrantServerlessInvokePermissions",
                        actions=["lambda:AddPermission"],
                        resources=[
                            self.format_arn(
                                service="lambda",
                                resource="function",
                                resource_name=f"{prefix}-*",
                                arn_format=ArnFormat.COLON_RESOURCE_NAME,
                            )
                        ],
                        conditions={
                            "StringEquals": {
                                "lambda:Principal": [
                                    "apigateway.amazonaws.com",
                                    "events.amazonaws.com",
                                ]
                            }
                        },
                    ),
                    iam.PolicyStatement(
                        sid="LambdaLayerReads",
                        actions=["lambda:GetLayerVersion"],
                        resources=[
                            self.format_arn(
                                service="lambda",
                                resource="layer",
                                resource_name="*:*",
                                arn_format=ArnFormat.COLON_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="ApiGatewayReadDeployments",
                        actions=["apigateway:GET"],
                        resources=[
                            self.format_arn(
                                service="apigateway",
                                account="",
                                resource="/restapis",
                                arn_format=ArnFormat.NO_RESOURCE_NAME,
                            ),
                            self.format_arn(
                                service="apigateway",
                                account="",
                                resource="/restapis",
                                resource_name="*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            ),
                            self.format_arn(
                                service="apigateway",
                                account="",
                                resource="/tags",
                                resource_name="*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            ),
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="ApiGatewayCreateDeployments",
                        actions=["apigateway:POST"],
                        resources=[
                            self.format_arn(
                                service="apigateway",
                                account="",
                                resource="/restapis",
                                arn_format=ArnFormat.NO_RESOURCE_NAME,
                            )
                        ],
                        conditions={
                            "StringEquals": {
                                "aws:RequestTag/Service": service_repository.name,
                                "aws:RequestTag/Environment": target_environment,
                            },
                            "ForAllValues:StringEquals": {
                                "aws:TagKeys": ["Service", "Environment"]
                            },
                        },
                    ),
                    iam.PolicyStatement(
                        sid="ApiGatewayWriteDeployments",
                        actions=[
                            "apigateway:DELETE",
                            "apigateway:PATCH",
                            "apigateway:POST",
                            "apigateway:PUT",
                        ],
                        resources=[
                            self.format_arn(
                                service="apigateway",
                                account="",
                                resource="/restapis",
                                resource_name="*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            ),
                            self.format_arn(
                                service="apigateway",
                                account="",
                                resource="/tags",
                                resource_name="*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            ),
                        ],
                        conditions={
                            "StringEquals": {
                                "aws:ResourceTag/Service": service_repository.name,
                                "aws:ResourceTag/Environment": target_environment,
                            }
                        },
                    ),
                    iam.PolicyStatement(
                        sid="DynamoDbTables",
                        actions=[
                            "dynamodb:CreateTable",
                            "dynamodb:DeleteTable",
                            "dynamodb:DescribeContinuousBackups",
                            "dynamodb:DescribeTable",
                            "dynamodb:DescribeTimeToLive",
                            "dynamodb:ListTagsOfResource",
                            "dynamodb:TagResource",
                            "dynamodb:UntagResource",
                            "dynamodb:UpdateContinuousBackups",
                            "dynamodb:UpdateTable",
                            "dynamodb:UpdateTimeToLive",
                        ],
                        resources=[
                            # Services name their base table exactly
                            # `{prefix}` (no component suffix); the `-*`
                            # pattern alone excludes it.
                            self.format_arn(
                                service="dynamodb",
                                resource="table",
                                resource_name=prefix,
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            ),
                            self.format_arn(
                                service="dynamodb",
                                resource="table",
                                resource_name=f"{prefix}-*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            ),
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="PlatformKmsDescribe",
                        actions=["kms:DescribeKey"],
                        resources=[
                            self.format_arn(
                                service="kms",
                                resource="key",
                                resource_name="*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                        conditions={
                            "StringEquals": {
                                "aws:ResourceTag/Service": "platform",
                                "aws:ResourceTag/Environment": target_environment,
                            }
                        },
                    ),
                    iam.PolicyStatement(
                        sid="EventBridgeRules",
                        actions=[
                            "events:DeleteRule",
                            "events:DescribeRule",
                            "events:ListTagsForResource",
                            "events:ListTargetsByRule",
                            "events:PutRule",
                            "events:PutTargets",
                            "events:RemoveTargets",
                            "events:TagResource",
                            "events:UntagResource",
                        ],
                        resources=[
                            self.format_arn(
                                service="events",
                                resource="rule",
                                resource_name=f"{prefix}-*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="SqsQueues",
                        actions=[
                            "sqs:CreateQueue",
                            "sqs:DeleteQueue",
                            "sqs:GetQueueAttributes",
                            "sqs:GetQueueUrl",
                            "sqs:ListQueueTags",
                            "sqs:SetQueueAttributes",
                            "sqs:TagQueue",
                            "sqs:UntagQueue",
                        ],
                        resources=[
                            self.format_arn(
                                service="sqs",
                                resource=f"{prefix}-*",
                                arn_format=ArnFormat.NO_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="CloudWatchAlarms",
                        actions=[
                            "cloudwatch:DeleteAlarms",
                            "cloudwatch:DescribeAlarms",
                            "cloudwatch:PutMetricAlarm",
                        ],
                        resources=[
                            self.format_arn(
                                service="cloudwatch",
                                resource="alarm",
                                resource_name=f"{prefix}-*",
                                arn_format=ArnFormat.COLON_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="LambdaLogGroups",
                        actions=[
                            "logs:CreateLogGroup",
                            "logs:DeleteLogGroup",
                            "logs:DescribeLogGroups",
                            "logs:ListTagsForResource",
                            "logs:PutRetentionPolicy",
                            "logs:TagResource",
                            "logs:UntagResource",
                        ],
                        resources=[
                            self.format_arn(
                                service="logs",
                                resource="log-group",
                                resource_name=f"/aws/lambda/{prefix}-*",
                                arn_format=ArnFormat.COLON_RESOURCE_NAME,
                            ),
                            self.format_arn(
                                service="logs",
                                resource="log-group",
                                resource_name=f"/aws/lambda/{prefix}-*:log-stream:*",
                                arn_format=ArnFormat.COLON_RESOURCE_NAME,
                            ),
                        ],
                    ),
                ],
            ),
            iam.ManagedPolicy(
                self,
                f"{self._logical_id_prefix(service_repository.name)}DataDeployPolicy",
                managed_policy_name=f"{prefix}-gha-data-policy",
                description=(
                    f"Data and configuration deployment permissions for "
                    f"{service_repository.repository} {target_environment}"
                ),
                statements=[
                    iam.PolicyStatement(
                        sid="KmsKeyCreation",
                        actions=["kms:CreateKey"],
                        resources=["*"],
                        conditions={
                            "StringEquals": {
                                "aws:RequestTag/Service": service_repository.name,
                                "aws:RequestTag/Environment": target_environment,
                            },
                            "ForAllValues:StringEquals": {
                                "aws:TagKeys": ["Service", "Environment"]
                            },
                        },
                    ),
                    iam.PolicyStatement(
                        sid="KmsAliases",
                        actions=[
                            "kms:CreateAlias",
                            "kms:DeleteAlias",
                            "kms:UpdateAlias",
                        ],
                        resources=[
                            self.format_arn(
                                service="kms",
                                resource="alias",
                                resource_name=f"{prefix}-*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="TaggedKmsKeys",
                        actions=[
                            "kms:DescribeKey",
                            "kms:EnableKeyRotation",
                            "kms:GetKeyPolicy",
                            "kms:GetKeyRotationStatus",
                            "kms:ListResourceTags",
                            "kms:PutKeyPolicy",
                            "kms:ScheduleKeyDeletion",
                            "kms:TagResource",
                            "kms:UntagResource",
                        ],
                        resources=[
                            self.format_arn(
                                service="kms",
                                resource="key",
                                resource_name="*",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                        conditions={
                            "StringEquals": {
                                "aws:ResourceTag/Service": service_repository.name,
                                "aws:ResourceTag/Environment": target_environment,
                            }
                        },
                    ),
                    iam.PolicyStatement(
                        sid="SecretsManagerSecrets",
                        actions=[
                            "secretsmanager:CreateSecret",
                            "secretsmanager:DeleteSecret",
                            "secretsmanager:DescribeSecret",
                            "secretsmanager:GetResourcePolicy",
                            "secretsmanager:PutSecretValue",
                            "secretsmanager:TagResource",
                            "secretsmanager:UntagResource",
                            "secretsmanager:UpdateSecret",
                        ],
                        resources=[
                            self.format_arn(
                                service="secretsmanager",
                                resource="secret",
                                resource_name=(
                                    f"campps/{service_repository.name}/{target_environment}/*"
                                ),
                                arn_format=ArnFormat.COLON_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="SsmParameters",
                        actions=[
                            "ssm:AddTagsToResource",
                            "ssm:DeleteParameter",
                            "ssm:GetParameter",
                            "ssm:GetParameters",
                            "ssm:ListTagsForResource",
                            "ssm:PutParameter",
                            "ssm:RemoveTagsFromResource",
                        ],
                        resources=[
                            self.format_arn(
                                service="ssm",
                                resource="parameter",
                                resource_name=(
                                    f"campps/{service_repository.name}/{target_environment}/*"
                                ),
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                    ),
                    *self._shared_platform_ssm_read_statements(
                        target_environment=target_environment
                    ),
                    iam.PolicyStatement(
                        sid="CdkBootstrapVersion",
                        actions=["ssm:GetParameter"],
                        resources=[
                            self.format_arn(
                                service="ssm",
                                resource="parameter",
                                resource_name="cdk-bootstrap/hnb659fds/version",
                                arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                            )
                        ],
                    ),
                    iam.PolicyStatement(
                        sid="SsmParameterDiscovery",
                        actions=["ssm:DescribeParameters"],
                        resources=["*"],
                        conditions={
                            "StringLike": {
                                "ssm:Name": (
                                    f"/campps/{service_repository.name}/{target_environment}/*"
                                )
                            }
                        },
                    ),
                ],
            ),
        )

    def _create_scope_seam_proof_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.ManagedPolicy | None:
        """Cross-service grant for the deploy-gated scope-origination seam proof.

        campps-tenant-setup's nonprod deploy lane runs
        ``tests/integration/test_scope_origination_seam_deployed.py`` (PR #67):
        it emits a real ``CampDefinitionChanged`` to the shared platform bus and
        reads back the ``ResourceScope`` row that identity-access projects,
        proving the producer -> bus -> consumer seam end-to-end against deployed
        infrastructure. The deploy role needs ``events:PutEvents`` on the platform
        bus, ``dynamodb:GetItem`` on identity's table, and ``kms:Decrypt`` through
        DynamoDB for that table's customer-managed platform PII key.

        Scoped to tenant-setup + nonprod only: the proof runs only in the nonprod
        lane, and granting a staging/production deploy role read access into
        identity's table would be speculative privilege. Extend per environment
        only when those lanes also run the proof.
        """
        if service_repository.name != "tenant-setup" or target_environment != "nonprod":
            return None
        return iam.ManagedPolicy(
            self,
            f"{self._logical_id_prefix(service_repository.name)}ScopeSeamProofPolicy",
            managed_policy_name=(
                f"campps-{service_repository.name}-{target_environment}"
                "-gha-seam-proof-policy"
            ),
            description=(
                "Cross-service deploy-gated scope-origination seam proof grant "
                f"for {service_repository.repository} {target_environment} "
                "(campps-tenant-setup PR #67)"
            ),
            statements=[
                iam.PolicyStatement(
                    sid="ScopeSeamProducerEmit",
                    actions=["events:PutEvents"],
                    resources=[
                        self.format_arn(
                            service="events",
                            resource="event-bus",
                            resource_name=f"campps-platform-{target_environment}",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="ScopeSeamConsumerReadback",
                    actions=["dynamodb:GetItem"],
                    resources=[
                        self.format_arn(
                            service="dynamodb",
                            resource="table",
                            resource_name=f"campps-identity-access-{target_environment}",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                # Identity #134 switched campps-identity-access-nonprod to the
                # platform PII CMK. The existing GetItem is otherwise unused
                # without Decrypt through DynamoDB for that one table.
                iam.PolicyStatement(
                    sid="ScopeSeamConsumerTableKeyDecrypt",
                    actions=["kms:Decrypt"],
                    resources=["*"],
                    conditions={
                        "StringEquals": {
                            "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
                            "kms:EncryptionContext:aws:dynamodb:tableName": (
                                "campps-identity-access-nonprod"
                            ),
                            "kms:EncryptionContext:aws:dynamodb:subscriberId": (
                                self.account
                            ),
                        },
                        "ForAnyValue:StringEquals": {
                            "kms:ResourceAliases": (
                                "alias/campps-platform-nonprod-pii"
                            ),
                        },
                    },
                ),
            ],
        )

    def _create_tenant_read_deny_gate_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.ManagedPolicy | None:
        """Invoke grant for the deploy-gated ``tenant.read`` denial proof.

        campps-tenant-setup's nonprod deploy lane runs a go-live gate that signs
        ``GET /tenants/{tenantId}`` with SigV4 as *this deploy role* and asserts a
        typed ``403 AUTHZ_DENIED``. The point is not that a stranger is refused —
        it is that a **registered** service caller is refused. This role is in
        identity-access's ``SERVICE_PRINCIPAL_ALLOWLIST`` under ``tenant-setup``
        with ``actions: ["authorization:evaluate"]`` and **no** ``subject_actions``,
        so a deny here proves the registry keeps those two lists separate. Merging
        them would let every registered caller read every peer's tenants,
        tenant-wildcarded; this gate fails the deploy if that ever happens.

        Without this grant the request never reaches the handler: API Gateway
        rejects it at layer 1 with a bare ``{"message": ...}`` body, which the gate
        deliberately treats as a failure rather than a pass, because a layer-1
        rejection cannot demonstrate anything about layer-2 policy.

        **Scoping.** Exact stage, exact method, and a path that terminates in the
        literal out-of-scope tenant id the gate reads — no trailing wildcard, so
        this cannot reach ``/seed-runs`` or any other sub-resource. The API id is
        the one wildcard: this stack deliberately holds no service's API id, and
        the privilege being wildcarded is "GET one tenant that does not exist",
        which is worth nothing on any API in the account.

        **Cross-repo coupling, stated on purpose.** The tenant id below must match
        ``CAMPPS_GOLIVE_OUT_OF_SCOPE_TENANT_ID`` in campps-tenant-setup's
        deploy-nonprod workflow (currently its default). If that value is changed
        without changing this one, the gate fails loudly with a layer-1 gateway
        rejection — the assertion is written to catch exactly that, so the coupling
        cannot rot silently into a vacuous pass.

        Scoped to tenant-setup + nonprod only: the gate runs only in the nonprod
        lane, and a staging or production deploy role has no business holding an
        invoke grant it never exercises.
        """
        if service_repository.name != "tenant-setup" or target_environment != "nonprod":
            return None
        return iam.ManagedPolicy(
            self,
            f"{self._logical_id_prefix(service_repository.name)}TenantReadDenyGatePolicy",
            managed_policy_name=(
                f"campps-{service_repository.name}-{target_environment}"
                "-gha-tenant-read-deny-gate-policy"
            ),
            description=(
                "Deploy-gated tenant.read denial proof grant for "
                f"{service_repository.repository} {target_environment} "
                "(campps-tenant-setup go-live gate)"
            ),
            statements=[
                iam.PolicyStatement(
                    sid="TenantReadDenyGateInvoke",
                    actions=["execute-api:Invoke"],
                    resources=[
                        self.format_arn(
                            service="execute-api",
                            resource="*",
                            resource_name=(
                                f"{target_environment}/GET/tenants/"
                                f"{TENANT_READ_DENY_GATE_TENANT_ID}"
                            ),
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
            ],
        )

    def _create_e2e_canary_identity_scope_readback_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.ManagedPolicy | None:
        """Nonprod-only readback grant for the e2e canary identity-scope proof."""
        if service_repository.name != "e2e-canary" or target_environment != "nonprod":
            return None
        return iam.ManagedPolicy(
            self,
            (
                f"{self._logical_id_prefix(service_repository.name)}"
                "IdentityScopeReadbackPolicy"
            ),
            managed_policy_name=(
                f"campps-{service_repository.name}-{target_environment}"
                "-gha-identity-scope-readback-policy"
            ),
            description=(
                "Identity scope readback grant for "
                f"{service_repository.repository} {target_environment}"
            ),
            statements=[
                iam.PolicyStatement(
                    sid="IdentityScopeReadback",
                    actions=["dynamodb:GetItem"],
                    resources=[
                        self.format_arn(
                            service="dynamodb",
                            resource="table",
                            resource_name=f"campps-identity-access-{target_environment}",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
            ],
        )

    def _create_platform_e2e_canary_health_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.ManagedPolicy | None:
        """Nonprod-only grant so campps-platform can probe the e2e canary.

        campps-platform's enforced e2e gate describes
        ``campps-e2e-canary-nonprod``, reads the ``HealthUrl`` output, then
        SigV4-GETs the IAM-authenticated Function URL. Without this grant both
        calls are ``implicitDeny``; the test catches ``ClientError`` and skips,
        so the gate reports green while proving nothing (infiquetra-aws-infra
        #156 / campps-platform #43).

        The canary function's resource policy names
        ``campps-e2e-canary-nonprod-gha-deploy-role``, not this role, so an
        identity-based grant is required. Resource names are nonprod literals
        so a forgotten environment check cannot name staging or production.

        Scoped to platform + nonprod only. The registry name is ``platform``,
        not ``campps-platform``.
        """
        if service_repository.name != "platform" or target_environment != "nonprod":
            return None
        return iam.ManagedPolicy(
            self,
            (
                f"{self._logical_id_prefix(service_repository.name)}"
                "E2eCanaryHealthPolicy"
            ),
            managed_policy_name=(
                f"campps-{service_repository.name}-{target_environment}"
                "-gha-e2e-canary-health-policy"
            ),
            description=(
                "E2E canary HealthUrl describe+invoke grant for "
                f"{service_repository.repository} {target_environment} "
                "(infiquetra-aws-infra #156)"
            ),
            statements=[
                iam.PolicyStatement(
                    sid="E2eCanaryStackDescribe",
                    actions=["cloudformation:DescribeStacks"],
                    resources=[
                        self.format_arn(
                            service="cloudformation",
                            resource="stack",
                            resource_name=f"{PLATFORM_E2E_CANARY_STACK_NAME}/*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="E2eCanaryHealthInvoke",
                    actions=["lambda:InvokeFunctionUrl"],
                    resources=[
                        self.format_arn(
                            service="lambda",
                            resource="function",
                            resource_name=PLATFORM_E2E_CANARY_HEALTH_FUNCTION_NAME,
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        )
                    ],
                ),
                # Invoking an IAM-authed Function URL needs BOTH actions:
                # ``lambda:InvokeFunctionUrl`` authorises the URL, and
                # ``lambda:InvokeFunction`` performs the invocation. Granting
                # only the first yields HTTP 403 Forbidden at the SigV4 GET —
                # measured on campps-platform deploy run 32433395232. The
                # canary's own resource policy emits both for its own deploy
                # role; this is the identity-side equivalent for the platform
                # role. The condition keeps the grant to the Function URL path
                # only: it does not permit a direct ``lambda:Invoke`` call.
                iam.PolicyStatement(
                    sid="E2eCanaryHealthInvokeViaFunctionUrl",
                    actions=["lambda:InvokeFunction"],
                    resources=[
                        self.format_arn(
                            service="lambda",
                            resource="function",
                            resource_name=PLATFORM_E2E_CANARY_HEALTH_FUNCTION_NAME,
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        )
                    ],
                    conditions={"Bool": {"lambda:InvokedViaFunctionUrl": "true"}},
                ),
            ],
        )

    def _create_tenant_setup_e2e_credentials_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.ManagedPolicy | None:
        """Allow Tenant Setup's nonprod gate to read the consolidated e2e test store
        (OD-13) and the WorkOS API key.

        The old tenant-setup test-user secret stays granted until it is deleted
        (add, do not replace), so no deploy window breaks the gate. The ``-??????``
        suffix matches exactly the six random characters Secrets Manager appends,
        so ``campps/web-app/e2e/fixture-previous-*`` never matches.
        """
        if service_repository.name != "tenant-setup" or target_environment != "nonprod":
            return None

        secret_names = (
            "campps/web-app/e2e/fixture-??????",
            "campps/tenant-setup/nonprod/workos-test-user-??????",
            "campps/identity-access/nonprod/workos/api-key-??????",
        )
        return iam.ManagedPolicy(
            self,
            (f"{self._logical_id_prefix(service_repository.name)}E2eCredentialsPolicy"),
            managed_policy_name=(
                f"campps-{service_repository.name}-{target_environment}"
                "-gha-e2e-credentials-policy"
            ),
            description=(
                "Credential reads for memory-only WorkOS token minting in "
                f"{service_repository.repository} {target_environment}"
            ),
            statements=[
                iam.PolicyStatement(
                    sid="WorkOsTestUserCredentialRead",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[
                        self.format_arn(
                            service="secretsmanager",
                            resource="secret",
                            resource_name=secret_name,
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        )
                        for secret_name in secret_names
                    ],
                )
            ],
        )

    def _create_web_app_e2e_credentials_policy(
        self,
        *,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.ManagedPolicy | None:
        """Allow web-app's nonprod gate to mint a short-lived OIDC test token."""
        if service_repository.name != "web-app" or target_environment != "nonprod":
            return None

        secret_names = (
            "campps/web-app/nonprod/workos-test-user-??????",
            "campps/identity-access/nonprod/workos/api-key-??????",
        )
        return iam.ManagedPolicy(
            self,
            (f"{self._logical_id_prefix(service_repository.name)}E2eCredentialsPolicy"),
            managed_policy_name=(
                f"campps-{service_repository.name}-{target_environment}"
                "-gha-e2e-credentials-policy"
            ),
            description=(
                "Credential reads for memory-only WorkOS token minting in "
                f"{service_repository.repository} {target_environment}"
            ),
            statements=[
                iam.PolicyStatement(
                    sid="WorkOsTestUserCredentialRead",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[
                        self.format_arn(
                            service="secretsmanager",
                            resource="secret",
                            resource_name=secret_name,
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        )
                        for secret_name in secret_names
                    ],
                )
            ],
        )

    def _create_coppa_consent_ci_readonly_role(
        self,
        *,
        oidc_provider: iam.CfnOIDCProvider,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.Role | None:
        """Mint the coppa-consent CI CodeArtifact-read role (nonprod only).

        Placement: this stack, beside the e2e-canary live-proof role — a
        second GitHub OIDC role in the workload account, not a policy on the
        deploy role. CI has no ``environment:`` binding (#124), so it cannot
        assume ``campps-coppa-consent-nonprod-gha-deploy-role``.
        """
        if (
            service_repository.name != "coppa-consent"
            or target_environment != "nonprod"
        ):
            return None

        role = iam.Role(
            self,
            "CoppaConsentCiReadonlyRole",
            role_name=COPPA_CONSENT_CI_READONLY_ROLE_NAME,
            assumed_by=iam.FederatedPrincipal(
                federated=oidc_provider.attr_arn,
                conditions={
                    "StringEquals": {
                        f"{GITHUB_OIDC_HOST}:aud": GITHUB_OIDC_AUDIENCE,
                        f"{GITHUB_OIDC_HOST}:sub": list(
                            COPPA_CONSENT_CI_READONLY_SUBJECTS
                        ),
                    }
                },
                assume_role_action="sts:AssumeRoleWithWebIdentity",
            ),
            max_session_duration=Duration.hours(1),
            description=(
                "CodeArtifact-read GitHub Actions role for campps-coppa-consent CI"
            ),
        )
        # ``locked_index`` is the narrow consume projection: domain token,
        # repository read, and GetServiceBearerToken conditioned on
        # codeartifact.amazonaws.com. That bearer action does not accept a
        # resource ARN; the ``*`` is the AWS-required form, not a wildcard
        # grant. No deploy / DynamoDB / Secrets Manager.
        policy = iam.ManagedPolicy(
            self,
            "CoppaConsentCiReadonlyPolicy",
            managed_policy_name=COPPA_CONSENT_CI_READONLY_POLICY_NAME,
            description="CodeArtifact package-read for campps-coppa-consent CI",
            statements=self._codeartifact_consume_statements(projection="locked_index"),
        )
        role.add_managed_policy(policy)
        return role

    def _create_e2e_canary_live_proof_role(
        self,
        *,
        oidc_provider: iam.CfnOIDCProvider,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.Role | None:
        """Create the least-privilege nonprod role used by the protected live proof."""
        if service_repository.name != "e2e-canary" or target_environment != "nonprod":
            return None

        role = iam.Role(
            self,
            "E2eCanaryLiveProofRole",
            role_name="campps-e2e-canary-nonprod-gha-live-proof-role",
            assumed_by=iam.FederatedPrincipal(
                federated=oidc_provider.attr_arn,
                conditions={
                    "StringEquals": {
                        f"{GITHUB_OIDC_HOST}:aud": GITHUB_OIDC_AUDIENCE,
                        f"{GITHUB_OIDC_HOST}:sub": (
                            "repo:infiquetra/campps-e2e-canary:environment:nonprod"
                        ),
                    }
                },
                assume_role_action="sts:AssumeRoleWithWebIdentity",
            ),
            max_session_duration=Duration.hours(1),
            description=(
                "Read-only credential and identity-scope access for the protected "
                "campps-e2e-canary nonprod live proof"
            ),
        )
        policy = iam.ManagedPolicy(
            self,
            "E2eCanaryLiveProofPolicy",
            managed_policy_name="campps-e2e-canary-nonprod-gha-live-proof-policy",
            # Deployed description is frozen: AWS::IAM::ManagedPolicy replaces
            # the resource on a Description change, and the pinned
            # managed_policy_name makes create-before-delete collide (409
            # AlreadyExists -> UPDATE_ROLLBACK_COMPLETE). Statement changes
            # update in place; the description cannot without a rename.
            description=(
                "Two-read policy for the protected campps-e2e-canary nonprod live proof"
            ),
            statements=[
                iam.PolicyStatement(
                    sid="WorkOsProviderSecretRead",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[
                        self.format_arn(
                            service="secretsmanager",
                            resource="secret",
                            resource_name=(
                                "campps/identity-access/nonprod/workos/api-key-??????"
                            ),
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="IdentityScopeReadback",
                    actions=["dynamodb:GetItem"],
                    resources=[
                        self.format_arn(
                            service="dynamodb",
                            resource="table",
                            resource_name="campps-identity-access-nonprod",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                # Payments-emitter harness (campps-context-library#39): the
                # run_live-guarded canary lane emits the three payments contract
                # events (PaymentSucceeded / PaymentFailed / RefundIssued) onto the
                # shared platform bus so registration's payments-event consumer
                # (C2.7b) and the [E2E] combine slice stop being producer-blocked.
                # Scoped to Source=campps.payments only -- the canary cannot spoof
                # any other producer's events. Nonprod bus only (staging/prod are
                # separate accounts and untouched). See the approved seed-payload
                # doc, section 1 (IAM delta).
                iam.PolicyStatement(
                    sid="PaymentsEmitterPutEvents",
                    actions=["events:PutEvents"],
                    resources=[
                        self.format_arn(
                            service="events",
                            resource="event-bus",
                            resource_name="campps-platform-nonprod",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                    conditions={
                        "StringEquals": {"events:source": "campps.payments"},
                    },
                ),
                # Waitlist extended-legs live proof (registration#40): the canary
                # verifies SessionCapacity counter handoff (confirmed -> pending
                # promotion, no open-capacity blip), strict FIFO offer order, and
                # the 48-hour offer window by reading exact-keyed items from the
                # registration table. GetItem only -- no Query/Scan, no writes;
                # offer aging stays an operator-run update outside this role.
                iam.PolicyStatement(
                    sid="RegistrationCounterReadback",
                    actions=["dynamodb:GetItem"],
                    resources=[
                        self.format_arn(
                            service="dynamodb",
                            resource="table",
                            resource_name="campps-registration-nonprod",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                # The registration table is SSE-encrypted with the shared
                # customer-managed platform PII key, so the GetItem above dies
                # with kms:Decrypt AccessDenied without this. Pinned by alias
                # (survives key rotation/recreation, no hardcoded key UUID) and
                # by ViaService so the grant works only through DynamoDB reads,
                # never as a direct kms:Decrypt call.
                iam.PolicyStatement(
                    sid="RegistrationTableKeyDecrypt",
                    actions=["kms:Decrypt"],
                    resources=["*"],
                    conditions={
                        "StringEquals": {
                            "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
                        },
                        # kms:ResourceAliases is multivalued -- a plain
                        # StringEquals never matches; ForAnyValue is required.
                        "ForAnyValue:StringEquals": {
                            "kms:ResourceAliases": "alias/campps-platform-nonprod-pii",
                        },
                    },
                ),
            ],
        )
        role.add_managed_policy(policy)
        return role

    def _create_web_app_live_test_role(
        self,
        *,
        oidc_provider: iam.CfnOIDCProvider,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.Role | None:
        """Least-privilege role for the campps-web-app nonprod live suites.

        Gate B and Gate A assume this role from the ``nonprod-live-tests``
        GitHub environment. It is not attached to the web-app deploy role:
        that role's trust subject is ``environment:nonprod``.
        """
        if service_repository.name != "web-app" or target_environment != "nonprod":
            return None

        def secret_arn(resource_name: str) -> Any:
            return self.format_arn(
                service="secretsmanager",
                resource="secret",
                resource_name=resource_name,
                arn_format=ArnFormat.COLON_RESOURCE_NAME,
            )

        # Standing secrets. The six ``?`` are the Secrets Manager suffix.
        # ``campps/web-app/nonprod/workos-test-user`` is the deploy role's
        # credential, and these suites do not read it.
        read_secret_names = (
            "campps/web-app/e2e/fixture-??????",
            "campps/web-app/e2e/director-??????",
            "campps/web-app/e2e/office-??????",
            "campps/web-app/e2e/unit-leader-??????",
            "campps/web-app/e2e/activity-leader-??????",
            "campps/web-app/e2e/health-officer-??????",
            "campps/web-app/e2e/parent-??????",
            "campps/web-app/e2e/support-??????",
            "campps/identity-access/nonprod/workos/api-key-??????",
        )
        # Founder numbers grow (``founder-1``, ``founder-12``). IAM has no
        # digit class, so ``*`` is that number. The six ``?`` stay the
        # generated suffix, which keeps ``founder`` itself unmatched.
        founder_resource_name = "campps/web-app/e2e/founder-*-??????"
        writable_secret_names = (
            "campps/web-app/e2e/fixture-??????",
            "campps/web-app/e2e/activity-leader-??????",
        )

        role = iam.Role(
            self,
            "WebAppLiveTestRole",
            role_name=WEB_APP_LIVE_TEST_ROLE_NAME,
            assumed_by=iam.FederatedPrincipal(
                federated=oidc_provider.attr_arn,
                conditions={
                    "StringEquals": {
                        f"{GITHUB_OIDC_HOST}:aud": GITHUB_OIDC_AUDIENCE,
                        f"{GITHUB_OIDC_HOST}:sub": WEB_APP_LIVE_TEST_SUBJECT,
                    }
                },
                assume_role_action="sts:AssumeRoleWithWebIdentity",
            ),
            max_session_duration=Duration.hours(2),
            description=(
                "Secrets, identity-grant reads, and expiry-sweep invoke for "
                "campps-web-app nonprod live tests"
            ),
        )
        policy = iam.ManagedPolicy(
            self,
            "WebAppLiveTestPolicy",
            managed_policy_name=WEB_APP_LIVE_TEST_POLICY_NAME,
            description=(
                "Live-test grants for campps-web-app nonprod Gate A and Gate B"
            ),
            statements=[
                iam.PolicyStatement(
                    sid="LiveTestSecretRead",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[
                        secret_arn(secret_name) for secret_name in read_secret_names
                    ],
                ),
                iam.PolicyStatement(
                    sid="LiveTestFounderSecretRead",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[secret_arn(founder_resource_name)],
                ),
                iam.PolicyStatement(
                    sid="LiveTestFixtureAndLeaderSecretWrite",
                    actions=["secretsmanager:PutSecretValue"],
                    resources=[
                        secret_arn(secret_name) for secret_name in writable_secret_names
                    ],
                ),
                # CreateSecret with Tags also requires TagResource. The
                # standing fixture and activity-leader secrets are written
                # with PutSecretValue; CreateSecret is the founder path only.
                iam.PolicyStatement(
                    sid="LiveTestFounderSecretCreate",
                    actions=[
                        "secretsmanager:CreateSecret",
                        "secretsmanager:TagResource",
                    ],
                    resources=[secret_arn(founder_resource_name)],
                ),
                # ListSecrets has no resource-level permission. AWS authorizes
                # it only against "*". The call filters names by the prefix
                # campps/web-app/e2e/founder-; IAM cannot express that filter.
                iam.PolicyStatement(
                    sid="LiveTestFounderSecretList",
                    actions=["secretsmanager:ListSecrets"],
                    resources=["*"],
                ),
                iam.PolicyStatement(
                    sid="LiveTestIdentityGrantQuery",
                    actions=["dynamodb:Query"],
                    resources=[
                        self.format_arn(
                            service="dynamodb",
                            resource="table",
                            resource_name="campps-identity-access-nonprod",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                ),
                # Same conditions as ScopeSeamConsumerTableKeyDecrypt
                # (this file, the tenant-setup seam-proof statement). Decrypt
                # works only through DynamoDB, only for the identity table,
                # and only the platform PII alias.
                iam.PolicyStatement(
                    sid="LiveTestIdentityTableKeyDecrypt",
                    actions=["kms:Decrypt"],
                    resources=["*"],
                    conditions={
                        "StringEquals": {
                            "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
                            "kms:EncryptionContext:aws:dynamodb:tableName": (
                                "campps-identity-access-nonprod"
                            ),
                            "kms:EncryptionContext:aws:dynamodb:subscriberId": (
                                self.account
                            ),
                        },
                        "ForAnyValue:StringEquals": {
                            "kms:ResourceAliases": (
                                "alias/campps-platform-nonprod-pii"
                            ),
                        },
                    },
                ),
                iam.PolicyStatement(
                    sid="LiveTestExpirySweepInvoke",
                    actions=["lambda:InvokeFunction"],
                    resources=[
                        self.format_arn(
                            service="lambda",
                            resource="function",
                            resource_name=WEB_APP_LIVE_TEST_EXPIRY_SWEEP_FUNCTION,
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        )
                    ],
                ),
            ],
        )
        role.add_managed_policy(policy)
        return role

    def _create_payments_live_check_role(
        self,
        *,
        oidc_provider: iam.CfnOIDCProvider,
        service_repository: ServiceRepository,
        target_environment: DeployEnvironment,
    ) -> iam.Role | None:
        """Least-privilege role for the campps-payments platform-fee live check.

        ``platform-fee-live-nonprod.yml`` assumes it from the
        ``nonprod-live-tests`` GitHub environment and runs the payments handlers
        in the runner. The grants are the calls that run makes, limited to the
        seeded Connect test camp's rows. There is no ``events:PutEvents``: the
        harness records events in memory (campps-payments#308).
        """
        if service_repository.name != "payments" or target_environment != "nonprod":
            return None

        table_name = "campps-payments-nonprod"
        tenant = PAYMENTS_LIVE_CHECK_TENANT

        def table_arn(resource_name: str = table_name) -> str:
            return str(
                self.format_arn(
                    service="dynamodb",
                    resource="table",
                    resource_name=resource_name,
                    arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                )
            )

        def leading_keys(*keys: str) -> dict[str, Any]:
            return {
                "ForAllValues:StringLike": {"dynamodb:LeadingKeys": list(keys)},
                # ForAllValues alone matches a missing multivalue context key.
                "Null": {"dynamodb:LeadingKeys": "false"},
            }

        # Processor references are keyed by Stripe id and the Stripe-event
        # dedup rows by the harness's own ``evt_fee_`` ids, so neither can name
        # the camp.
        row_keys = (
            f"TENANT#{tenant}",
            f"IDEM#{tenant}#*",
            "PROCREF#stripe#*",
            "STRIPE_EVENT#evt_fee_*",
        )

        role = iam.Role(
            self,
            "PaymentsLiveCheckRole",
            role_name=PAYMENTS_LIVE_CHECK_ROLE_NAME,
            assumed_by=iam.FederatedPrincipal(
                federated=oidc_provider.attr_arn,
                conditions={
                    "StringEquals": {
                        f"{GITHUB_OIDC_HOST}:aud": GITHUB_OIDC_AUDIENCE,
                        f"{GITHUB_OIDC_HOST}:sub": PAYMENTS_LIVE_CHECK_SUBJECT,
                    }
                },
                assume_role_action="sts:AssumeRoleWithWebIdentity",
            ),
            max_session_duration=Duration.hours(1),
            description=(
                "Stripe test secrets and test-camp rows for the campps-payments "
                "nonprod platform-fee live check"
            ),
        )
        policy = iam.ManagedPolicy(
            self,
            "PaymentsLiveCheckRolePolicy",
            managed_policy_name=PAYMENTS_LIVE_CHECK_ROLE_POLICY_NAME,
            description="Grants for the campps-payments nonprod platform-fee check",
            statements=[
                iam.PolicyStatement(
                    sid="LiveCheckStripeTestSecretRead",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[
                        self.format_arn(
                            service="secretsmanager",
                            resource="secret",
                            resource_name=f"campps/payments/nonprod/stripe/{name}-??????",
                            arn_format=ArnFormat.COLON_RESOURCE_NAME,
                        )
                        for name in (
                            "restricted-key",
                            "connect-webhook-signing-secret",
                        )
                    ],
                ),
                iam.PolicyStatement(
                    sid="LiveCheckTestCampRead",
                    actions=["dynamodb:GetItem", "dynamodb:Query"],
                    resources=[table_arn()],
                    conditions=leading_keys(*row_keys, "CONNECTACCT#acct_*"),
                ),
                # TransactWriteItems is authorized by the item actions it
                # contains. Every checkout handoff carries condition checks.
                iam.PolicyStatement(
                    sid="LiveCheckTestCampWrite",
                    actions=[
                        "dynamodb:PutItem",
                        "dynamodb:UpdateItem",
                        "dynamodb:DeleteItem",
                        "dynamodb:ConditionCheckItem",
                    ],
                    resources=[table_arn()],
                    conditions=leading_keys(*row_keys, f"OUTBOX#{tenant}"),
                ),
                # A refund reads the registration's payments through GSI2. An
                # index query is authorized on the index ARN and its own key.
                iam.PolicyStatement(
                    sid="LiveCheckTestCampRegistrationIndex",
                    actions=["dynamodb:Query"],
                    resources=[table_arn(f"{table_name}/index/GSI2")],
                    conditions=leading_keys(f"REG#{tenant}#*"),
                ),
                iam.PolicyStatement(
                    sid="LiveCheckTableKey",
                    actions=["kms:Decrypt", "kms:GenerateDataKey"],
                    resources=[
                        self.format_arn(
                            service="kms",
                            resource="key",
                            resource_name="*",
                            arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                        )
                    ],
                    conditions={
                        "StringEquals": {
                            "kms:ViaService": "dynamodb.us-east-1.amazonaws.com",
                            "kms:EncryptionContext:aws:dynamodb:tableName": table_name,
                            "kms:EncryptionContext:aws:dynamodb:subscriberId": (
                                self.account
                            ),
                        },
                        "ForAnyValue:StringEquals": {
                            "kms:ResourceAliases": "alias/campps-platform-nonprod-pii",
                        },
                    },
                ),
                # ``uv sync`` pulls the pinned campps-contracts.
                *self._codeartifact_consume_statements(projection="locked_index"),
            ],
        )
        role.add_managed_policy(policy)
        return role

    def _same_account_role_arn(self, role_name: str) -> str:
        return f"arn:{self.partition}:iam::{self.account}:role/{role_name}"

    @staticmethod
    def _logical_id_prefix(service_name: str) -> str:
        return "".join(part.capitalize() for part in service_name.split("-"))
