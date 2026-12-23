#!/usr/bin/env python3

from typing import Any

import aws_cdk as cdk
from aws_cdk import CfnCondition, CfnOutput, CfnParameter, Fn, Stack
from aws_cdk import aws_sso as sso
from constructs import Construct

from .campps_deploy_roles_stack import CODEARTIFACT_DOMAIN, CODEARTIFACT_REPOSITORY
from .campps_qa_mail_stack import (
    QA_MAIL_ACCOUNT_ID,
    QA_MAIL_BUCKET_NAME,
    QA_MAIL_READER_FUNCTION_NAME,
    QA_MAIL_REGION,
)
from .organization_stack import OrganizationStack

MANAGEMENT_ACCOUNT_ID = "645166163764"
CAMPPS_NONPROD_ACCOUNT_ID = "477152411873"
CAMPPS_PROD_ACCOUNT_ID = "431643435299"
# team-hermod-qa Identity Center group (created manually; group IDs are not secret)
CAMPPS_QA_GROUP_ID = "5458e4b8-2051-700c-0959-b2b12771a084"
# Operator Identity Center admin user and AdministratorAccess permission set
# (non-secret Identity Center identifiers matching infiquetra-root and campps-nonprod).
OPERATOR_ADMIN_USER_ID = "90676975b4-c8e7f90d-ea45-4f5e-9715-bb483f59c11c"
ADMINISTRATOR_ACCESS_PERMISSION_SET_ARN = (
    "arn:aws:sso:::permissionSet/ssoins-7223f05fc9da6e24/ps-4908f02414180aa1"
)
# An https URL with no user, query or fragment, or empty. The narrow shape keeps
# a pasted SCIM access token or certificate out of parameters and outputs.
FEDERATION_URL_PATTERN = (
    r"^(https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?)?$"
)
# (parameter, output, description). Public federation metadata only.
WORKOS_FEDERATION_VALUES = (
    (
        "WorkOsSamlIdpIssuerUrl",
        "WorkOsSamlIssuer",
        "WorkOS SAML 2.0 identity provider issuer (entity ID) URL",
    ),
    (
        "WorkOsSamlIdpSignInUrl",
        "WorkOsSamlSignInUrl",
        "WorkOS SAML 2.0 identity provider sign-in URL",
    ),
    (
        "IdentityCenterScimEndpointUrl",
        "WorkOsScimTargetEndpoint",
        "Identity Center SCIM endpoint URL for WorkOS provisioning, never the token",
    ),
)
WORKOS_FEDERATION_PREREQUISITE = (
    "Verify SAML 2.0 sign-in and SCIM provisioning before any identity provider "
    "cutover. WorkOS Connect is OAuth/OIDC, not SAML."
)


class SSOStack(Stack):
    """
    AWS SSO (Identity Center) stack for Infiquetra LLC business structure.

    Creates permission sets and access patterns for:
    - Core services (Security, Logging, Shared Services)
    - Media business unit (Infiquetra Media, LLC)
    - Apps business unit (Infiquetra Apps, LLC)
    - Consulting business unit (Infiquetra Consulting, LLC)
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        organization_stack: OrganizationStack,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.organization_stack = organization_stack

        # SSO Instance ARN from audit
        self.sso_instance_arn = "arn:aws:sso:::instance/ssoins-7223f05fc9da6e24"

        # Create permission sets for different roles and business units
        self.create_permission_sets()

        # Create optional SSO account assignments
        self.create_assignment_parameters()
        self.create_account_assignments()

        # Create outputs
        self.create_outputs()

        self.create_workos_federation_readiness()

    def create_permission_sets(self) -> None:
        """Create permission sets for role-based access across business units."""

        # Core Administrator - Full access for core infrastructure management
        self.core_admin_permission_set = sso.CfnPermissionSet(
            self,
            "CoreAdminPermissionSet",
            name="CoreAdministrator",
            description="Full administrative access for core infrastructure",
            instance_arn=self.sso_instance_arn,
            session_duration="PT4H",  # 4 hours
            managed_policies=["arn:aws:iam::aws:policy/AdministratorAccess"],
            tags=[
                cdk.CfnTag(key="Role", value="CoreAdministrator"),
                cdk.CfnTag(key="BusinessUnit", value="Core"),
                cdk.CfnTag(key="AccessLevel", value="Full"),
            ],
        )

        # Security Auditor - Read-only access for security auditing
        self.security_auditor_permission_set = sso.CfnPermissionSet(
            self,
            "SecurityAuditorPermissionSet",
            name="SecurityAuditor",
            description="Read-only access for security auditing and compliance",
            instance_arn=self.sso_instance_arn,
            session_duration="PT8H",  # 8 hours
            managed_policies=[
                "arn:aws:iam::aws:policy/SecurityAudit",
                "arn:aws:iam::aws:policy/ReadOnlyAccess",
            ],
            tags=[
                cdk.CfnTag(key="Role", value="SecurityAuditor"),
                cdk.CfnTag(key="BusinessUnit", value="Core"),
                cdk.CfnTag(key="AccessLevel", value="ReadOnly"),
            ],
        )

        # Billing Manager - Billing and cost management access
        self.billing_manager_permission_set = sso.CfnPermissionSet(
            self,
            "BillingManagerPermissionSet",
            name="BillingManager",
            description="Billing and cost management access",
            instance_arn=self.sso_instance_arn,
            # Longer than the 1h-8h target for role sessions; shortening it is
            # deferred (DECISIONS.md, 2026-12-22).
            session_duration="PT12H",  # 12 hours
            managed_policies=["arn:aws:iam::aws:policy/job-function/Billing"],
            tags=[
                cdk.CfnTag(key="Role", value="BillingManager"),
                cdk.CfnTag(key="BusinessUnit", value="Core"),
                cdk.CfnTag(key="AccessLevel", value="Billing"),
            ],
        )

        # Media Developer - Development access for media workloads
        self.media_developer_permission_set = sso.CfnPermissionSet(
            self,
            "MediaDeveloperPermissionSet",
            name="MediaDeveloper",
            description="Development access for media content and branding workloads",
            instance_arn=self.sso_instance_arn,
            session_duration="PT8H",  # 8 hours
            managed_policies=["arn:aws:iam::aws:policy/PowerUserAccess"],
            tags=[
                cdk.CfnTag(key="Role", value="Developer"),
                cdk.CfnTag(key="BusinessUnit", value="Media"),
                cdk.CfnTag(key="AccessLevel", value="PowerUser"),
            ],
        )

        # Media Admin - Administrative access for media business unit
        self.media_admin_permission_set = sso.CfnPermissionSet(
            self,
            "MediaAdminPermissionSet",
            name="MediaAdministrator",
            description="Administrative access for Infiquetra Media, LLC resources",
            instance_arn=self.sso_instance_arn,
            session_duration="PT4H",  # 4 hours
            managed_policies=["arn:aws:iam::aws:policy/AdministratorAccess"],
            tags=[
                cdk.CfnTag(key="Role", value="Administrator"),
                cdk.CfnTag(key="BusinessUnit", value="Media"),
                cdk.CfnTag(key="AccessLevel", value="Full"),
            ],
        )

        # Apps Developer - Development access for software products
        self.apps_developer_permission_set = sso.CfnPermissionSet(
            self,
            "AppsDeveloperPermissionSet",
            name="AppsDeveloper",
            description="Development access for software product development",
            instance_arn=self.sso_instance_arn,
            session_duration="PT8H",  # 8 hours
            managed_policies=["arn:aws:iam::aws:policy/PowerUserAccess"],
            tags=[
                cdk.CfnTag(key="Role", value="Developer"),
                cdk.CfnTag(key="BusinessUnit", value="Apps"),
                cdk.CfnTag(key="AccessLevel", value="PowerUser"),
            ],
        )

        # Apps Admin - Administrative access for apps business unit
        self.apps_admin_permission_set = sso.CfnPermissionSet(
            self,
            "AppsAdminPermissionSet",
            name="AppsAdministrator",
            description="Administrative access for Infiquetra Apps, LLC resources",
            instance_arn=self.sso_instance_arn,
            session_duration="PT4H",  # 4 hours
            managed_policies=["arn:aws:iam::aws:policy/AdministratorAccess"],
            tags=[
                cdk.CfnTag(key="Role", value="Administrator"),
                cdk.CfnTag(key="BusinessUnit", value="Apps"),
                cdk.CfnTag(key="AccessLevel", value="Full"),
            ],
        )

        # CAMPPS Developer - Specific access for CAMPPS workloads
        self.campps_developer_permission_set = sso.CfnPermissionSet(
            self,
            "CamppsDeveloperPermissionSet",
            name="CAMPPSDeveloper",
            description="Inspect CAMPPS workloads, query logs, and download packages",
            instance_arn=self.sso_instance_arn,
            session_duration="PT8H",  # 8 hours
            inline_policy=self.create_campps_developer_policy(),
            tags=[
                cdk.CfnTag(key="Role", value="Developer"),
                cdk.CfnTag(key="BusinessUnit", value="Apps"),
                cdk.CfnTag(key="Project", value="CAMPPS"),
                cdk.CfnTag(key="AccessLevel", value="ReadOnly"),
            ],
        )

        # CAMPPS Production Break-Glass Admin - Emergency production access
        self.campps_prod_breakglass_permission_set = sso.CfnPermissionSet(
            self,
            "CamppsProductionBreakGlassAdministratorPermissionSet",
            name="CAMPPSProdBreakGlassAdmin",
            description=(
                "Emergency administrative access for CAMPPS production workloads"
            ),
            instance_arn=self.sso_instance_arn,
            session_duration="PT4H",  # 4 hours
            managed_policies=["arn:aws:iam::aws:policy/AdministratorAccess"],
            tags=[
                cdk.CfnTag(key="Role", value="BreakGlassAdministrator"),
                cdk.CfnTag(key="BusinessUnit", value="Apps"),
                cdk.CfnTag(key="Project", value="CAMPPS"),
                cdk.CfnTag(key="Environment", value="Production"),
                cdk.CfnTag(key="AccessLevel", value="Full"),
            ],
        )

        # Consulting Developer - Development access for consulting projects
        self.consulting_developer_permission_set = sso.CfnPermissionSet(
            self,
            "ConsultingDeveloperPermissionSet",
            name="ConsultingDeveloper",
            description="Development access for consulting and contracting projects",
            instance_arn=self.sso_instance_arn,
            session_duration="PT8H",  # 8 hours
            managed_policies=["arn:aws:iam::aws:policy/PowerUserAccess"],
            tags=[
                cdk.CfnTag(key="Role", value="Developer"),
                cdk.CfnTag(key="BusinessUnit", value="Consulting"),
                cdk.CfnTag(key="AccessLevel", value="PowerUser"),
            ],
        )

        # Consulting Admin - Administrative access for consulting business unit
        self.consulting_admin_permission_set = sso.CfnPermissionSet(
            self,
            "ConsultingAdminPermissionSet",
            name="ConsultingAdministrator",
            description="Administrative access for Infiquetra Consulting, LLC",
            instance_arn=self.sso_instance_arn,
            session_duration="PT4H",  # 4 hours
            managed_policies=["arn:aws:iam::aws:policy/AdministratorAccess"],
            tags=[
                cdk.CfnTag(key="Role", value="Administrator"),
                cdk.CfnTag(key="BusinessUnit", value="Consulting"),
                cdk.CfnTag(key="AccessLevel", value="Full"),
            ],
        )

        # CAMPPS QA - nonprod read-only for the team-hermod QA agents
        self.campps_qa_permission_set = sso.CfnPermissionSet(
            self,
            "CamppsQaPermissionSet",
            name="CAMPPSQAReadOnly",
            description="Read-only nonprod access for team-hermod QA verification",
            instance_arn=self.sso_instance_arn,
            session_duration="PT4H",  # 4 hours: covers a full QA run; logged out after
            managed_policies=["arn:aws:iam::aws:policy/job-function/ViewOnlyAccess"],
            inline_policy=self.create_campps_qa_policy(),
            tags=[
                cdk.CfnTag(key="Role", value="QA"),
                cdk.CfnTag(key="BusinessUnit", value="Apps"),
                cdk.CfnTag(key="Project", value="CAMPPS"),
                cdk.CfnTag(key="Environment", value="NonProd"),
                cdk.CfnTag(key="AccessLevel", value="ReadOnly"),
            ],
        )

        # Read-Only Access - For contractors and temporary access
        self.readonly_permission_set = sso.CfnPermissionSet(
            self,
            "ReadOnlyPermissionSet",
            name="ReadOnlyAccess",
            description="Read-only access for contractors and temporary users",
            instance_arn=self.sso_instance_arn,
            session_duration="PT4H",  # 4 hours
            managed_policies=["arn:aws:iam::aws:policy/ReadOnlyAccess"],
            tags=[
                cdk.CfnTag(key="Role", value="ReadOnly"),
                cdk.CfnTag(key="AccessLevel", value="ReadOnly"),
            ],
        )

    def create_assignment_parameters(self) -> None:
        """Create optional group ID parameters for SSO assignments."""

        self.infiquetra_admins_group_id = CfnParameter(
            self,
            "InfiquetraAdminsGroupId",
            type="String",
            default="",
            description=(
                "Optional Identity Center group ID for Infiquetra administrators"
            ),
        )
        self.campps_developers_group_id = CfnParameter(
            self,
            "CamppsDevelopersGroupId",
            type="String",
            default="",
            description="Optional Identity Center group ID for CAMPPS developers",
        )
        self.campps_prod_readonly_group_id = CfnParameter(
            self,
            "CamppsProdReadOnlyGroupId",
            type="String",
            default="",
            description=(
                "Optional Identity Center group ID for CAMPPS production read-only "
                "access"
            ),
        )
        self.campps_prod_breakglass_admins_group_id = CfnParameter(
            self,
            "CamppsProdBreakGlassAdminsGroupId",
            type="String",
            default="",
            description=(
                "Optional Identity Center group ID for CAMPPS production break-glass "
                "administrators"
            ),
        )

        self.infiquetra_admins_group_id_provided = self.create_group_id_condition(
            "InfiquetraAdminsGroupIdProvided",
            self.infiquetra_admins_group_id,
        )
        self.campps_developers_group_id_provided = self.create_group_id_condition(
            "CamppsDevelopersGroupIdProvided",
            self.campps_developers_group_id,
        )
        self.campps_prod_readonly_group_id_provided = self.create_group_id_condition(
            "CamppsProdReadOnlyGroupIdProvided",
            self.campps_prod_readonly_group_id,
        )
        self.campps_prod_breakglass_admins_group_id_provided = (
            self.create_group_id_condition(
                "CamppsProdBreakGlassAdminsGroupIdProvided",
                self.campps_prod_breakglass_admins_group_id,
            )
        )

    def create_group_id_condition(
        self,
        condition_id: str,
        group_id_parameter: CfnParameter,
    ) -> CfnCondition:
        """Create condition for checking whether a group ID parameter was supplied."""

        return CfnCondition(
            self,
            condition_id,
            expression=Fn.condition_not(
                Fn.condition_equals(group_id_parameter.value_as_string, "")
            ),
        )

    def create_account_assignments(self) -> None:
        """Create optional SSO account assignments for configured groups."""

        assignments = [
            (
                "InfiquetraAdminsManagementAssignment",
                self.infiquetra_admins_group_id,
                MANAGEMENT_ACCOUNT_ID,
                self.core_admin_permission_set.attr_permission_set_arn,
                self.infiquetra_admins_group_id_provided,
            ),
            (
                "CamppsDevelopersDevAssignment",
                self.campps_developers_group_id,
                CAMPPS_NONPROD_ACCOUNT_ID,
                self.campps_developer_permission_set.attr_permission_set_arn,
                self.campps_developers_group_id_provided,
            ),
            (
                "CamppsDevelopersStagingAssignment",
                self.campps_developers_group_id,
                self.organization_stack.campps_staging_account.attr_account_id,
                self.campps_developer_permission_set.attr_permission_set_arn,
                self.campps_developers_group_id_provided,
            ),
            (
                "CamppsProdReadOnlyAssignment",
                self.campps_prod_readonly_group_id,
                CAMPPS_PROD_ACCOUNT_ID,
                self.readonly_permission_set.attr_permission_set_arn,
                self.campps_prod_readonly_group_id_provided,
            ),
            (
                "CamppsProdBreakGlassAdminAssignment",
                self.campps_prod_breakglass_admins_group_id,
                CAMPPS_PROD_ACCOUNT_ID,
                self.campps_prod_breakglass_permission_set.attr_permission_set_arn,
                self.campps_prod_breakglass_admins_group_id_provided,
            ),
        ]

        for (
            assignment_id,
            group_id,
            account_id,
            permission_set_arn,
            condition,
        ) in assignments:
            assignment = sso.CfnAssignment(
                self,
                assignment_id,
                instance_arn=self.sso_instance_arn,
                permission_set_arn=permission_set_arn,
                principal_id=group_id.value_as_string,
                principal_type="GROUP",
                target_id=account_id,
                target_type="AWS_ACCOUNT",
            )
            assignment.cfn_options.condition = condition

        # team-hermod QA: fixed group, unconditional, nonprod only. Not a
        # CfnParameter: CI deploys reuse stored parameter values, so a changed
        # default never takes effect (see #172).
        sso.CfnAssignment(
            self,
            "CamppsQaNonprodAssignment",
            instance_arn=self.sso_instance_arn,
            permission_set_arn=self.campps_qa_permission_set.attr_permission_set_arn,
            principal_id=CAMPPS_QA_GROUP_ID,
            principal_type="GROUP",
            target_id=CAMPPS_NONPROD_ACCOUNT_ID,
            target_type="AWS_ACCOUNT",
        )

        # Operator admin access on caliber-nonprod, matching infiquetra-root and
        # campps-nonprod so get_caliber_aws_creds.sh works immediately after deploy.
        sso.CfnAssignment(
            self,
            "CaliberNonProdOperatorAdminAssignment",
            instance_arn=self.sso_instance_arn,
            permission_set_arn=ADMINISTRATOR_ACCESS_PERMISSION_SET_ARN,
            principal_id=OPERATOR_ADMIN_USER_ID,
            principal_type="USER",
            target_id=self.organization_stack.caliber_nonprod_account.attr_account_id,
            target_type="AWS_ACCOUNT",
        )

    def create_campps_developer_policy(self) -> dict:
        """Create inline policy for CAMPPS developers."""

        regions = ["us-east-1", "us-west-2"]
        package_registry = f"arn:aws:codeartifact:us-east-1:{CAMPPS_NONPROD_ACCOUNT_ID}"
        return {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "DiscoverWorkloadsAndReadMetrics",
                    "Effect": "Allow",
                    "Action": [
                        "cloudformation:ListStacks",
                        "cloudwatch:GetMetricData",
                        "cloudwatch:GetMetricStatistics",
                        "cloudwatch:ListMetrics",
                        "dynamodb:ListTables",
                        "logs:DescribeLogGroups",
                    ],
                    "Resource": "*",
                    "Condition": {"StringEquals": {"aws:RequestedRegion": regions}},
                },
                {
                    "Sid": "InspectCamppsWorkloads",
                    "Effect": "Allow",
                    "Action": [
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
                    ],
                    "Resource": [
                        "arn:aws:cloudformation:*:*:stack/campps-*/*",
                        "arn:aws:dynamodb:*:*:table/campps-*",
                        "arn:aws:lambda:*:*:function:campps-*",
                        "arn:aws:logs:*:*:log-group:/aws/apigateway/campps-*",
                        "arn:aws:logs:*:*:log-group:/aws/lambda/campps-*",
                    ],
                    "Condition": {
                        "StringEquals": {
                            "aws:RequestedRegion": regions,
                            "aws:ResourceAccount": "${aws:PrincipalAccount}",
                        }
                    },
                },
                {
                    "Sid": "GetPackageDomainToken",
                    "Effect": "Allow",
                    "Action": ["codeartifact:GetAuthorizationToken"],
                    "Resource": f"{package_registry}:domain/{CODEARTIFACT_DOMAIN}",
                },
                {
                    "Sid": "ReadPackageIndex",
                    "Effect": "Allow",
                    "Action": [
                        "codeartifact:GetRepositoryEndpoint",
                        "codeartifact:ReadFromRepository",
                    ],
                    "Resource": (
                        f"{package_registry}:repository/"
                        f"{CODEARTIFACT_DOMAIN}/{CODEARTIFACT_REPOSITORY}"
                    ),
                },
                {
                    "Sid": "GetCodeArtifactBearerToken",
                    "Effect": "Allow",
                    "Action": ["sts:GetServiceBearerToken"],
                    "Resource": "*",
                    "Condition": {
                        "StringEquals": {
                            "sts:AWSServiceName": "codeartifact.amazonaws.com"
                        }
                    },
                },
                {
                    "Sid": "ReserveIdentityFunctionInvocation",
                    "Effect": "Deny",
                    "Action": ["lambda:InvokeFunction", "lambda:InvokeFunctionUrl"],
                    "Resource": "arn:aws:lambda:*:*:function:campps-identity-access-*",
                },
                {
                    "Sid": "ReserveIdentityTableOperations",
                    "Effect": "Deny",
                    "NotAction": "dynamodb:DescribeTable",
                    "Resource": "arn:aws:dynamodb:*:*:table/campps-identity-access-*",
                },
            ],
        }

    def create_campps_qa_policy(self) -> dict:
        """Create inline policy for the team-hermod CAMPPS QA permission set.

        Account scoping comes from the nonprod-only assignment, not from a
        policy condition (aws:ResourceAccount is absent on many List/Describe
        calls and would deny most of ViewOnlyAccess).
        """

        qa_mail_bucket_arn = f"arn:aws:s3:::{QA_MAIL_BUCKET_NAME}"
        qa_mail_reader_arn = (
            f"arn:aws:lambda:{QA_MAIL_REGION}:{QA_MAIL_ACCOUNT_ID}:"
            f"function:{QA_MAIL_READER_FUNCTION_NAME}"
        )
        # Function URL invocations are authorized against the qualified ARN
        # (e.g. ...:campps-qa-mail-reader:$LATEST), so cover both forms.
        qa_mail_reader_arns = [qa_mail_reader_arn, f"{qa_mail_reader_arn}:*"]

        return {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "CloudWatchLogsAndMetricsRead",
                    "Effect": "Allow",
                    "Action": [
                        "logs:DescribeLogGroups",
                        "logs:DescribeLogStreams",
                        "logs:DescribeQueries",
                        "logs:DescribeMetricFilters",
                        "logs:GetLogEvents",
                        "logs:FilterLogEvents",
                        "logs:GetLogGroupFields",
                        "logs:GetLogRecord",
                        "logs:GetQueryResults",
                        "logs:StartQuery",
                        "logs:StopQuery",
                        "logs:StartLiveTail",
                        "logs:StopLiveTail",
                        "cloudwatch:GetMetricData",
                        "cloudwatch:GetMetricStatistics",
                        "cloudwatch:ListMetrics",
                        "cloudwatch:DescribeAlarms",
                        "xray:GetTraceSummaries",
                        "xray:BatchGetTraces",
                        "xray:GetServiceGraph",
                    ],
                    "Resource": "*",
                },
                {
                    "Sid": "DenyIAMAndIdentityChanges",
                    "Effect": "Deny",
                    "Action": [
                        "iam:*",
                        "sso:*",
                        "sso-directory:*",
                        "identitystore:*",
                        "organizations:*",
                        "account:*",
                        "sts:AssumeRole",
                        "sts:AssumeRoleWithSAML",
                        "sts:AssumeRoleWithWebIdentity",
                        "sts:GetFederationToken",
                        "sts:GetSessionToken",
                    ],
                    "Resource": "*",
                },
                {
                    "Sid": "QaMailBucketRead",
                    "Effect": "Allow",
                    "Action": ["s3:GetObject", "s3:ListBucket"],
                    "Resource": [qa_mail_bucket_arn, f"{qa_mail_bucket_arn}/*"],
                },
                {
                    "Sid": "QaMailReaderUrlInvoke",
                    "Effect": "Allow",
                    "Action": ["lambda:InvokeFunctionUrl"],
                    "Resource": qa_mail_reader_arns,
                    "Condition": {
                        "StringEquals": {"lambda:FunctionUrlAuthType": "AWS_IAM"}
                    },
                },
                {
                    "Sid": "QaMailReaderInvokeViaUrlOnly",
                    "Effect": "Allow",
                    "Action": ["lambda:InvokeFunction"],
                    "Resource": qa_mail_reader_arns,
                    "Condition": {"Bool": {"lambda:InvokedViaFunctionUrl": "true"}},
                },
                {
                    "Sid": "DenyLambdaInvokeExceptQaMailReader",
                    "Effect": "Deny",
                    "Action": ["lambda:InvokeFunction"],
                    "NotResource": qa_mail_reader_arns,
                },
                {
                    "Sid": "DenyS3ObjectReadsExceptQaMail",
                    "Effect": "Deny",
                    "Action": ["s3:GetObject*"],
                    "NotResource": [f"{qa_mail_bucket_arn}/*"],
                },
                {
                    "Sid": "DenyDataPlaneReadsAndWrites",
                    "Effect": "Deny",
                    "Action": [
                        "s3:PutObject*",
                        "s3:DeleteObject*",
                        "s3:RestoreObject",
                        "dynamodb:GetItem",
                        "dynamodb:BatchGetItem",
                        "dynamodb:Query",
                        "dynamodb:Scan",
                        "dynamodb:PartiQL*",
                        "dynamodb:PutItem",
                        "dynamodb:UpdateItem",
                        "dynamodb:DeleteItem",
                        "dynamodb:BatchWriteItem",
                        "dynamodb:ExportTableToPointInTime",
                        "secretsmanager:GetSecretValue",
                        "secretsmanager:PutSecretValue",
                        "ssm:GetParameter*",
                        "ssm:PutParameter",
                        "ssm:SendCommand",
                        "ssm:StartSession",
                        "kms:Decrypt",
                        "kms:Encrypt",
                        "kms:GenerateDataKey*",
                        "lambda:UpdateFunction*",
                        "lambda:PutFunction*",
                        "lambda:AddPermission",
                        "apigateway:PUT",
                        "apigateway:POST",
                        "apigateway:PATCH",
                        "apigateway:DELETE",
                        "sqs:SendMessage*",
                        "sqs:ReceiveMessage",
                        "sqs:DeleteMessage*",
                        "sqs:PurgeQueue",
                        "sns:Publish",
                        "events:PutEvents",
                        "events:PutRule",
                        "events:PutTargets",
                        "states:StartExecution",
                        "cognito-idp:Admin*",
                        "ses:Send*",
                        "cloudformation:CreateStack",
                        "cloudformation:UpdateStack",
                        "cloudformation:DeleteStack",
                        "cloudformation:ExecuteChangeSet",
                        "logs:PutLogEvents",
                        "logs:DeleteLogGroup",
                        "logs:DeleteLogStream",
                        "logs:PutRetentionPolicy",
                        "logs:CreateExportTask",
                    ],
                    "Resource": "*",
                },
            ],
        }

    def create_workos_federation_readiness(self) -> None:
        """Record the public values needed to federate sign-in to WorkOS.

        CloudFormation cannot change the Identity Center identity source, so
        nothing here alters how anyone signs in. Every parameter defaults to
        empty because the main-branch deploy supplies none.
        """

        CfnOutput(
            self,
            "IdentityCenterInstanceArn",
            value=self.sso_instance_arn,
            description="Identity Center instance that would trust WorkOS",
        )
        CfnOutput(
            self,
            "WorkOsFederationPrerequisite",
            value=WORKOS_FEDERATION_PREREQUISITE,
            description="Required before changing the identity source",
        )
        for parameter_id, output_id, description in WORKOS_FEDERATION_VALUES:
            parameter = CfnParameter(
                self,
                parameter_id,
                type="String",
                default="",
                description=f"Optional. {description}.",
                allowed_pattern=FEDERATION_URL_PATTERN,
                constraint_description="must be empty or a plain https URL",
            )
            provided = CfnCondition(
                self,
                f"{parameter_id}Provided",
                expression=Fn.condition_not(
                    Fn.condition_equals(parameter.value_as_string, "")
                ),
            )
            CfnOutput(
                self,
                output_id,
                value=parameter.value_as_string,
                description=description,
                condition=provided,
            )

    def create_outputs(self) -> None:
        """Create CloudFormation outputs for permission sets."""

        CfnOutput(
            self,
            "CoreAdminPermissionSetArn",
            value=self.core_admin_permission_set.attr_permission_set_arn,
            description="Core Administrator Permission Set ARN",
        )

        CfnOutput(
            self,
            "SecurityAuditorPermissionSetArn",
            value=self.security_auditor_permission_set.attr_permission_set_arn,
            description="Security Auditor Permission Set ARN",
        )

        CfnOutput(
            self,
            "BillingManagerPermissionSetArn",
            value=self.billing_manager_permission_set.attr_permission_set_arn,
            description="Billing Manager Permission Set ARN",
        )

        CfnOutput(
            self,
            "MediaDeveloperPermissionSetArn",
            value=self.media_developer_permission_set.attr_permission_set_arn,
            description="Media Developer Permission Set ARN",
        )

        CfnOutput(
            self,
            "MediaAdminPermissionSetArn",
            value=self.media_admin_permission_set.attr_permission_set_arn,
            description="Media Administrator Permission Set ARN",
        )

        CfnOutput(
            self,
            "AppsDeveloperPermissionSetArn",
            value=self.apps_developer_permission_set.attr_permission_set_arn,
            description="Apps Developer Permission Set ARN",
        )

        CfnOutput(
            self,
            "AppsAdminPermissionSetArn",
            value=self.apps_admin_permission_set.attr_permission_set_arn,
            description="Apps Administrator Permission Set ARN",
        )

        CfnOutput(
            self,
            "CamppsDeveloperPermissionSetArn",
            value=self.campps_developer_permission_set.attr_permission_set_arn,
            description="CAMPPS Developer Permission Set ARN",
        )

        CfnOutput(
            self,
            "CamppsProdBreakGlassPermissionSetArn",
            value=self.campps_prod_breakglass_permission_set.attr_permission_set_arn,
            description="CAMPPS Production Break-Glass Permission Set ARN",
        )

        CfnOutput(
            self,
            "ConsultingDeveloperPermissionSetArn",
            value=self.consulting_developer_permission_set.attr_permission_set_arn,
            description="Consulting Developer Permission Set ARN",
        )

        CfnOutput(
            self,
            "ConsultingAdminPermissionSetArn",
            value=self.consulting_admin_permission_set.attr_permission_set_arn,
            description="Consulting Administrator Permission Set ARN",
        )

        CfnOutput(
            self,
            "CamppsQaPermissionSetArn",
            value=self.campps_qa_permission_set.attr_permission_set_arn,
            description="CAMPPS QA (nonprod read-only) Permission Set ARN",
        )

        CfnOutput(
            self,
            "ReadOnlyPermissionSetArn",
            value=self.readonly_permission_set.attr_permission_set_arn,
            description="Read-Only Permission Set ARN",
        )

    @property
    def permission_sets(self) -> dict[str, str]:
        """Return permission set ARNs for use by other resources."""
        return {
            "core_admin": self.core_admin_permission_set.attr_permission_set_arn,
            "security_auditor": (
                self.security_auditor_permission_set.attr_permission_set_arn
            ),
            "billing_manager": (
                self.billing_manager_permission_set.attr_permission_set_arn
            ),
            "media_developer": (
                self.media_developer_permission_set.attr_permission_set_arn
            ),
            "media_admin": self.media_admin_permission_set.attr_permission_set_arn,
            "apps_developer": (
                self.apps_developer_permission_set.attr_permission_set_arn
            ),
            "apps_admin": self.apps_admin_permission_set.attr_permission_set_arn,
            "campps_developer": (
                self.campps_developer_permission_set.attr_permission_set_arn
            ),
            "campps_prod_breakglass": (
                self.campps_prod_breakglass_permission_set.attr_permission_set_arn
            ),
            "consulting_developer": (
                self.consulting_developer_permission_set.attr_permission_set_arn
            ),
            "consulting_admin": (
                self.consulting_admin_permission_set.attr_permission_set_arn
            ),
            "campps_qa": self.campps_qa_permission_set.attr_permission_set_arn,
            "readonly": self.readonly_permission_set.attr_permission_set_arn,
        }
