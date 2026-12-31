"""Unattended developer-workstation access to the two nonprod AWS accounts.

One stack per account (campps-nonprod and caliber-nonprod). IAM Roles Anywhere
trusts the Home Lab step-ca root, supplied as a public certificate bundle, and
each role is pinned to the trust anchor and to exact X.509 subject CN and OU
values:

* WorkstationDevReadRole: stack, log, metric and trace reads, plus package
  downloads from the account's CodeArtifact repository, if it has one.
* WorkstationNonprodDeployRole: starts CloudFormation operations on the approved
  stack families, and only when the request names WorkstationNonprodCfnExecRole.
  It holds no change-set actions and cannot assume any role, so neither the CDK
  bootstrap roles nor a change set prepared by another role is reachable.
* CaliberQaNonprodVerifierRole (caliber-nonprod only): team-hermod QA reads and
  write-once QA evidence uploads.

WorkstationNonprodCfnExecRole is assumable only by CloudFormation. It creates
workload roles only under the account's workload path and only with
NonprodDeployPermissionsBoundary attached. The same policy is its own boundary,
so nothing a deployment creates can exceed it.

In campps-nonprod (``operator_access``) the read role also holds AWS
ReadOnlyAccess, so it reads application data, and the deploy role can read and
change data on CAMPPS-named resources. The identity, audit, IAM, deployment and
guardrail denies still apply. Caliber has neither.

Workloads deploy with ``cdk deploy --method=direct`` and this synthesizer::

    DefaultStackSynthesizer(
        deploy_role_arn=<WorkstationNonprodDeployRole ARN>,
        file_asset_publishing_role_arn=<WorkstationNonprodDeployRole ARN>,
        image_asset_publishing_role_arn=<WorkstationNonprodDeployRole ARN>,
        lookup_role_arn=<WorkstationNonprodDeployRole ARN>,
        cloud_formation_execution_role=<WorkstationNonprodCfnExecRole ARN>,
        bucket_prefix="workstation/",
    )

The caller already holds the deploy role, so the CDK CLI warns that it cannot
assume it again and continues with the same credentials. The prefix is required:
pipelines reuse an asset that already exists in the shared bootstrap bucket, so
a workstation must not be able to write the keys that pipelines read.

The stack also owns the lease table used by tools/nonprod_deploy_lease.py.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from aws_cdk import (
    CfnOutput,
    CfnParameter,
    Duration,
    RemovalPolicy,
    Stack,
    Tags,
    Token,
)
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_rolesanywhere as rolesanywhere
from aws_cdk import aws_s3 as s3
from constructs import Construct

from .campps_qa_mail_stack import (
    QA_MAIL_BUCKET_NAME,
    QA_MAIL_EVENTS_NAME,
    QA_MAIL_READER_FUNCTION_NAME,
)
from .hermod_qa_nonprod_stack import (
    ALLOWED_SUBJECT_CNS as QA_SUBJECT_CNS,
)
from .hermod_qa_nonprod_stack import (
    ALLOWED_SUBJECT_OU as QA_SUBJECT_OU,
)
from .hermod_qa_nonprod_stack import (
    PEM_BUNDLE_MAX_LENGTH,
    PEM_BUNDLE_PATTERN,
    QA_ARTIFACTS_NONCURRENT_DAYS,
    QA_ARTIFACTS_RETENTION_DAYS,
    ROLES_ANYWHERE_PRINCIPAL,
    SEEDER_FUNCTION_NAME,
    SUBJECT_CN_KEY,
    SUBJECT_OU_KEY,
    VERIFIER_DENIED_DATA_ACTIONS,
    validate_subject_conditions,
)

NONPROD_REGION = "us-east-1"
CAMPPS_NONPROD_ACCOUNT_ID = "477152411873"
FORBIDDEN_ACCOUNT_IDS = {
    "050922968859": "campps-staging",
    "431643435299": "campps-prod",
    "645166163764": "infiquetra management",
}

TRUST_ANCHOR_NAME = "workstation-nonprod-step-ca"
PROFILE_NAME = "workstation-nonprod"
SESSION_DURATION_SECONDS = 3600

WORKSTATION_ROLE_PATH = "/workstation/"
QA_ROLE_PATH = "/hermod-qa/"
READ_ROLE_NAME = "WorkstationDevReadRole"
DEPLOY_ROLE_NAME = "WorkstationNonprodDeployRole"
CFN_EXEC_ROLE_NAME = "WorkstationNonprodCfnExecRole"
CALIBER_QA_ROLE_NAME = "CaliberQaNonprodVerifierRole"
BOUNDARY_NAME = "NonprodDeployPermissionsBoundary"

READ_SUBJECT_OU = "workstation-dev"
DEPLOY_SUBJECT_OU = "workstation-nonprod-deploy"
# jeffs-mac-mini is the inventory name; the raw OS hostname is not accepted.
WORKSTATION_SUBJECT_CNS = (
    "jeffs-mac-mini.infiquetra.com",
    "jeff-mac-studio.infiquetra.com",
    *(f"dev-{number}.infiquetra.com" for number in range(1, 7)),
)

LEASE_TABLE_NAME = "infiquetra-nonprod-deploy-leases"
LEASE_PARTITION_KEY = "stack_key"
LEASE_TTL_ATTRIBUTE = "expires_at_epoch"

# Only this part of the shared CDK bootstrap bucket is open to workstations.
ASSET_PREFIX = "workstation/"
BOOTSTRAP_VERSION_PARAMETER = "cdk-bootstrap/hnb659fds/version"

# Resources with this tag are off limits to deployments and workloads, and no
# deployment may set or remove it. IAM matches tag keys without regard to case.
GUARDRAIL_TAG_KEY = "infiquetra:nonprod-guardrail"

DIRECT_STACK_ACTIONS = [
    "cloudformation:CreateStack",
    "cloudformation:UpdateStack",
    "cloudformation:DeleteStack",
    "cloudformation:ContinueUpdateRollback",
]
# Execution and deletion cannot be tied to a service role by any condition key.
CHANGE_SET_ACTIONS = [
    "cloudformation:CreateChangeSet",
    "cloudformation:ExecuteChangeSet",
    "cloudformation:DeleteChangeSet",
]
PASSABLE_WORKLOAD_SERVICES = [
    "lambda.amazonaws.com",
    "ecs-tasks.amazonaws.com",
    "apigateway.amazonaws.com",
    "states.amazonaws.com",
]

IDENTITY_AND_AUDIT_DENIES = [
    "organizations:*",
    "sso:*",
    "sso-directory:*",
    "identitystore:*",
    "account:*",
    "rolesanywhere:*",
    "cloudtrail:DeleteTrail",
    "cloudtrail:StopLogging",
    "cloudtrail:UpdateTrail",
    "cloudtrail:PutEventSelectors",
    "kms:ScheduleKeyDeletion",
    "kms:DisableKey",
    "iam:*User*",
    "iam:*AccessKey*",
    "iam:*LoginProfile*",
    "iam:DeleteRolePermissionsBoundary",
    "sts:AssumeRole*",
    "sts:GetFederationToken",
    "sts:GetSessionToken",
]
# Writes to roles and policies. Passing a role is not among them.
IAM_WRITE_ACTIONS = [
    f"iam:{verb}*"
    for verb in (
        "Add",
        "Attach",
        "Create",
        "Delete",
        "Detach",
        "Put",
        "Remove",
        "Set",
        "Tag",
        "Untag",
        "Update",
        "Upload",
    )
]
STACK_READ_ACTIONS = [
    "cloudformation:DescribeStackEvents",
    "cloudformation:DescribeStackResource",
    "cloudformation:DescribeStackResources",
    "cloudformation:DescribeStacks",
    "cloudformation:GetTemplate",
    "cloudformation:GetTemplateSummary",
    "cloudformation:ListStackResources",
]
OBSERVABILITY_READ_ACTIONS = [
    "logs:DescribeLogGroups",
    "logs:DescribeLogStreams",
    "logs:DescribeMetricFilters",
    "logs:DescribeQueries",
    "logs:FilterLogEvents",
    "logs:GetLogEvents",
    "logs:GetLogGroupFields",
    "logs:GetLogRecord",
    "logs:GetQueryResults",
    "logs:StartQuery",
    "logs:StopQuery",
    "cloudwatch:DescribeAlarms",
    "cloudwatch:GetMetricData",
    "cloudwatch:GetMetricStatistics",
    "cloudwatch:ListMetrics",
    "xray:BatchGetTraces",
    "xray:GetServiceGraph",
    "xray:GetTraceGraph",
    "xray:GetTraceSummaries",
]
READ_ROLE_DENIED_WRITES = [
    "cloudformation:Create*",
    "cloudformation:Update*",
    "cloudformation:Delete*",
    "cloudformation:Execute*",
    "cloudformation:ContinueUpdateRollback",
    "cloudformation:RollbackStack",
    "codeartifact:PublishPackageVersion",
    "codeartifact:PutPackageMetadata",
    "codeartifact:CopyPackageVersions",
    "codeartifact:Delete*",
]


# Data-plane actions on workload resources. Workload roles are bounded to these,
# and an operator account grants most of them to the deploy role.
WORKLOAD_DATA_ACTIONS = [
    "dynamodb:BatchGetItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:ConditionCheckItem",
    "dynamodb:DeleteItem",
    "dynamodb:DescribeStream",
    "dynamodb:DescribeTable",
    "dynamodb:GetItem",
    "dynamodb:GetRecords",
    "dynamodb:GetShardIterator",
    "dynamodb:PutItem",
    "dynamodb:Query",
    "dynamodb:Scan",
    "dynamodb:UpdateItem",
    "events:PutEvents",
    "lambda:InvokeFunction",
    "logs:CreateLogStream",
    "logs:PutLogEvents",
    "s3:AbortMultipartUpload",
    "s3:DeleteObject",
    "s3:GetObject",
    "s3:ListBucket",
    "s3:PutObject",
    "secretsmanager:DescribeSecret",
    "secretsmanager:GetSecretValue",
    "sns:Publish",
    "sqs:ChangeMessageVisibility",
    "sqs:DeleteMessage",
    "sqs:GetQueueAttributes",
    "sqs:GetQueueUrl",
    "sqs:ReceiveMessage",
    "sqs:SendMessage",
    "ssm:GetParameter*",
    "states:StartExecution",
]
# Held back from operators. CloudTrail evidence lives in campps-named buckets, so
# writing or deleting objects there by hand would change the audit record.
OPERATOR_WITHHELD_ACTIONS = {
    "logs:CreateLogStream",
    "logs:PutLogEvents",
    "s3:AbortMultipartUpload",
    "s3:DeleteObject",
    "s3:PutObject",
}
OPERATOR_DATA_ACTIONS = [
    action
    for action in WORKLOAD_DATA_ACTIONS
    if action not in OPERATOR_WITHHELD_ACTIONS
]


@dataclass(frozen=True)
class NonprodTarget:
    """What differs between the two nonprod accounts."""

    name: str
    stack_families: tuple[str, ...]
    resource_prefixes: tuple[str, ...]
    # None denies the account's workstation and workload roles all CodeArtifact.
    codeartifact_repository: str | None = None
    # Stacks inside an approved family that hold identities or QA mail.
    protected_stacks: tuple[str, ...] = ()
    protected_functions: tuple[str, ...] = ()
    protected_queues: tuple[str, ...] = ()
    protected_topics: tuple[str, ...] = ()
    protected_log_groups: tuple[str, ...] = ()
    protected_buckets: tuple[str, ...] = ()
    qa_verifier: bool = False
    # Workstations may read the whole account, and the deploy role may also
    # read and change workload data.
    operator_access: bool = False

    def __post_init__(self) -> None:
        repository = self.codeartifact_repository
        if repository is not None and not repository.strip():
            raise ValueError(
                "codeartifact_repository must be None or a repository name, "
                f"got {repository!r}"
            )

    @property
    def workload_path(self) -> str:
        return f"/{self.name}/"


CAMPPS_NONPROD = NonprodTarget(
    name="campps-nonprod",
    stack_families=("Campps*", "CAMPPS*", "campps-*"),
    resource_prefixes=("Campps*", "CAMPPS*", "campps*"),
    codeartifact_repository="campps",
    protected_stacks=(
        "CamppsNonProdDeployRolesStack",
        "CamppsQaMailStack",
        # The campps-platform foundation: the IAM baseline, the two stacks with
        # GitHub OIDC roles, and the account's API Gateway logging role.
        "campps-platform-nonprod-iam-baseline",
        "campps-platform-nonprod-codeartifact",
        "campps-platform-nonprod-observability",
        "campps-platform-nonprod-api-gateway-account",
    ),
    protected_functions=(QA_MAIL_READER_FUNCTION_NAME, SEEDER_FUNCTION_NAME),
    protected_queues=(f"{QA_MAIL_EVENTS_NAME}*",),
    protected_topics=(QA_MAIL_EVENTS_NAME,),
    protected_log_groups=(f"/aws/lambda/{QA_MAIL_READER_FUNCTION_NAME}",),
    protected_buckets=(QA_MAIL_BUCKET_NAME,),
    operator_access=True,
)
CALIBER_NONPROD = NonprodTarget(
    name="caliber-nonprod",
    stack_families=("Caliber*", "caliber-*"),
    resource_prefixes=("Caliber*", "caliber*"),
    # Caliber's cost rules ban CodeArtifact resources.
    codeartifact_repository=None,
    qa_verifier=True,
)


def bind_caliber_account(configured: str | None, expected: str | None) -> str:
    """Return the Caliber account only when two independent sources agree.

    ``expected`` comes from OrganizationStack's CaliberNonProdAccountId output.
    """

    for label, value in (
        ("CALIBER_NONPROD_ACCOUNT_ID", configured),
        ("EXPECTED_CALIBER_NONPROD_ACCOUNT_ID", expected),
    ):
        if not value:
            raise ValueError(f"{label} is required")
        if Token.is_unresolved(value) or not re.fullmatch(r"[0-9]{12}", value):
            raise ValueError(f"{label} must be a 12-digit account ID, got {value!r}")
        if value in FORBIDDEN_ACCOUNT_IDS:
            raise ValueError(
                f"{label} must not be {FORBIDDEN_ACCOUNT_IDS[value]} ({value})"
            )
        if value == CAMPPS_NONPROD_ACCOUNT_ID:
            raise ValueError(f"{label} duplicates campps-nonprod ({value})")
    if configured != expected:
        raise ValueError(
            "CALIBER_NONPROD_ACCOUNT_ID does not match "
            f"EXPECTED_CALIBER_NONPROD_ACCOUNT_ID: {configured} != {expected}"
        )
    return str(configured)


class WorkstationNonprodRolesAnywhereStack(Stack):
    """Roles Anywhere trust, workstation roles, boundary and lease table."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        target: NonprodTarget,
        expected_account_id: str,
        workstation_cns: Sequence[str] = WORKSTATION_SUBJECT_CNS,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        self.target = target
        self._require_target_environment(expected_account_id)
        Tags.of(self).add(GUARDRAIL_TAG_KEY, "true")

        self.boundary_arn = self._iam_arn("policy", f"/{BOUNDARY_NAME}")
        self.cfn_exec_role_arn = self._iam_arn(
            "role", f"{WORKSTATION_ROLE_PATH}{CFN_EXEC_ROLE_NAME}"
        )
        self.workload_role_arns = self._iam_arn("role", f"{target.workload_path}*")
        self.workload_policy_arns = self._iam_arn("policy", f"{target.workload_path}*")
        self.assets_bucket_arn = (
            f"arn:{self.partition}:s3:::"
            f"cdk-hnb659fds-assets-{self.account}-{self.region}"
        )
        self.bootstrap_version_arn = self._arn(
            "ssm", f"parameter/{BOOTSTRAP_VERSION_PARAMETER}"
        )

        certificate_bundle = CfnParameter(
            self,
            "TrustAnchorCertificateBundle",
            type="String",
            description=(
                "Home Lab step-ca root (and intermediate) certificates, PEM. "
                "Public certificates only; never a private key."
            ),
            allowed_pattern=PEM_BUNDLE_PATTERN,
            max_length=PEM_BUNDLE_MAX_LENGTH,
            constraint_description="must be one or more PEM CERTIFICATE blocks",
        )
        self.trust_anchor = rolesanywhere.CfnTrustAnchor(
            self,
            "StepCaTrustAnchor",
            name=TRUST_ANCHOR_NAME,
            enabled=True,
            source=rolesanywhere.CfnTrustAnchor.SourceProperty(
                source_type="CERTIFICATE_BUNDLE",
                source_data=rolesanywhere.CfnTrustAnchor.SourceDataProperty(
                    x509_certificate_data=certificate_bundle.value_as_string
                ),
            ),
        )

        self.lease_table = self._create_lease_table()
        self.boundary = self._create_boundary()
        self.cfn_exec_role = self._create_cfn_exec_role()
        self.read_role = self._create_read_role(workstation_cns)
        self.deploy_role = self._create_deploy_role(workstation_cns)
        profile_roles = [self.read_role, self.deploy_role]
        if target.qa_verifier:
            self.qa_verifier_role = self._create_qa_verifier_role()
            profile_roles.append(self.qa_verifier_role)

        profile = rolesanywhere.CfnProfile(
            self,
            "WorkstationProfile",
            name=PROFILE_NAME,
            enabled=True,
            duration_seconds=SESSION_DURATION_SECONDS,
            require_instance_properties=False,
            role_arns=[role.role_arn for role in profile_roles],
        )

        outputs = {
            "TrustAnchorArn": self.trust_anchor.attr_trust_anchor_arn,
            "ProfileArn": profile.attr_profile_arn,
            "WorkstationDevReadRoleArn": self.read_role.role_arn,
            "WorkstationNonprodDeployRoleArn": self.deploy_role.role_arn,
            "WorkstationNonprodCfnExecRoleArn": self.cfn_exec_role.role_arn,
            "DeployLeaseTableName": self.lease_table.table_name,
        }
        if target.qa_verifier:
            outputs["CaliberQaVerifierRoleArn"] = self.qa_verifier_role.role_arn
        for name, value in outputs.items():
            CfnOutput(self, name, value=value)

    def _require_target_environment(self, expected_account_id: str) -> None:
        account, region = self.account, self.region
        if self.target.name == CAMPPS_NONPROD.name:
            required = CAMPPS_NONPROD_ACCOUNT_ID
            if expected_account_id != required:
                raise ValueError(f"campps-nonprod is {required}")
        else:
            required = bind_caliber_account(expected_account_id, expected_account_id)
        if Token.is_unresolved(account) or account != required:
            raise ValueError(
                f"{self.node.id} is nonprod-only: env account must be {required} "
                f"({self.target.name}), got {account!r}"
            )
        if Token.is_unresolved(region) or region != NONPROD_REGION:
            raise ValueError(
                f"{self.node.id} must deploy to {NONPROD_REGION}, got {region!r}"
            )

    def _arn(self, service: str, resource: str) -> str:
        return f"arn:{self.partition}:{service}:{self.region}:{self.account}:{resource}"

    def _iam_arn(self, kind: str, path_and_name: str) -> str:
        return f"arn:{self.partition}:iam::{self.account}:{kind}{path_and_name}"

    def _named(self, service: str, resource: str = "") -> list[str]:
        """ARNs of this account's workload resources of one kind."""

        return [
            self._arn(service, f"{resource}{prefix}")
            for prefix in self.target.resource_prefixes
        ]

    def _bucket_arns(self) -> list[str]:
        """Bucket names are always lower case."""

        prefixes = {prefix.lower() for prefix in self.target.resource_prefixes}
        return [f"arn:{self.partition}:s3:::{prefix}" for prefix in sorted(prefixes)]

    def _workload_data_arns(self) -> list[str]:
        """Where WORKLOAD_DATA_ACTIONS apply."""

        return [
            *self._named("dynamodb", "table/"),
            *self._named("events", "event-bus/"),
            *self._named("lambda", "function:"),
            *self._named("logs", "log-group:/aws/lambda/"),
            *self._named("logs", "log-group:"),
            *self._named("secretsmanager", "secret:"),
            *self._named("sns"),
            *self._named("sqs"),
            *self._named("ssm", "parameter/"),
            *self._named("states", "stateMachine:"),
            *self._bucket_arns(),
        ]

    def _use_keys_through(
        self, sid: str, actions: list[str], services: tuple[str, ...]
    ) -> iam.PolicyStatement:
        """Customer-managed keys, only as part of a call to one of ``services``."""

        return iam.PolicyStatement(
            sid=sid,
            actions=actions,
            resources=[self._arn("kms", "key/*")],
            conditions={
                "StringEquals": {
                    "kms:ViaService": [
                        f"{service}.{self.region}.amazonaws.com" for service in services
                    ]
                }
            },
        )

    def _operate_data_statements(self) -> list[iam.PolicyStatement]:
        """Read and change workload data by hand, never the guardrail resources."""

        table = self._arn("dynamodb", f"table/{LEASE_TABLE_NAME}")
        lease = [table, f"{table}/*"]
        guardrails = [
            arn for arn in self._guardrail_resource_arns() if arn not in lease
        ]
        return [
            iam.PolicyStatement(
                sid="OperateWorkloadData",
                actions=OPERATOR_DATA_ACTIONS,
                resources=self._workload_data_arns(),
            ),
            self._use_keys_through(
                "UseKeysForWorkloadData",
                ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey*"],
                ("dynamodb", "s3", "secretsmanager", "sqs"),
            ),
            _deny("DenyGuardrailData", ["*"], resources=guardrails),
            # The lease table carries the guardrail tag, and leases must work.
            _deny(
                "DenyTaggedGuardrailData",
                sorted({f"{a.split(':')[0]}:*" for a in OPERATOR_DATA_ACTIONS}),
                not_resources=lease,
                conditions={
                    "StringEqualsIgnoreCase": {
                        f"aws:ResourceTag/{GUARDRAIL_TAG_KEY}": "true"
                    }
                },
            ),
        ]

    # Shared deny statements -------------------------------------------------

    def _guardrail_resource_arns(self) -> list[str]:
        """Resources that match a workload prefix, or hold leases, but are not ours
        to deploy over. Their stacks are managed by an administrator."""

        target = self.target
        functions = [
            self._arn("lambda", f"function:{name}{suffix}")
            for name in target.protected_functions
            for suffix in ("", ":*")
        ]
        queues = [self._arn("sqs", name) for name in target.protected_queues]
        # The suffix covers a topic's subscriptions and a log group's streams.
        topics = [
            self._arn("sns", f"{name}{suffix}")
            for name in target.protected_topics
            for suffix in ("", ":*")
        ]
        log_groups = [
            self._arn("logs", f"log-group:{name}{suffix}")
            for name in target.protected_log_groups
            for suffix in ("", ":*")
        ]
        buckets = [
            f"arn:{self.partition}:s3:::{name}{suffix}"
            for name in target.protected_buckets
            for suffix in ("", "/*")
        ]
        table = self._arn("dynamodb", f"table/{LEASE_TABLE_NAME}")
        return [
            table,
            f"{table}/*",
            *functions,
            *queues,
            *topics,
            *log_groups,
            *buckets,
        ]

    def _deny_codeartifact(self) -> list[iam.PolicyStatement]:
        """Deny all of CodeArtifact in an account that has no repository."""

        if self.target.codeartifact_repository is not None:
            return []
        return [_deny("DenyCodeArtifact", ["codeartifact:*"])]

    def _deny_guardrail_tag_changes(self) -> iam.PolicyStatement:
        return _deny(
            "DenyGuardrailTagChanges",
            ["*"],
            conditions={
                "ForAnyValue:StringEqualsIgnoreCase": {
                    "aws:TagKeys": [GUARDRAIL_TAG_KEY]
                }
            },
        )

    # Lease table ------------------------------------------------------------

    def _create_lease_table(self) -> dynamodb.Table:
        return dynamodb.Table(
            self,
            "DeployLeases",
            table_name=LEASE_TABLE_NAME,
            partition_key=dynamodb.Attribute(
                name=LEASE_PARTITION_KEY, type=dynamodb.AttributeType.STRING
            ),
            time_to_live_attribute=LEASE_TTL_ATTRIBUTE,
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=(
                dynamodb.PointInTimeRecoverySpecification(
                    point_in_time_recovery_enabled=True
                )
            ),
            deletion_protection=True,
            removal_policy=RemovalPolicy.RETAIN,
        )

    # Permissions boundary and CloudFormation execution role -----------------

    def _create_boundary(self) -> iam.ManagedPolicy:
        """The most a deployment, or any role it creates, can ever do.

        Control-plane access is limited to the execution role itself, so a
        workload role with a broad inline policy still gets only the runtime
        actions on this account's workload resources.
        """

        return iam.ManagedPolicy(
            self,
            "NonprodDeployPermissionsBoundary",
            managed_policy_name=BOUNDARY_NAME,
            description=f"Maximum permissions for {self.target.name} deployments",
            statements=[
                iam.PolicyStatement(
                    sid="DeploymentCeiling",
                    actions=[
                        "apigateway:*",
                        "cloudwatch:*",
                        "dynamodb:*",
                        "events:*",
                        "iam:*",
                        "kms:*",
                        "lambda:*",
                        "logs:*",
                        "s3:*",
                        "secretsmanager:*",
                        "sns:*",
                        "sqs:*",
                        "ssm:*",
                        "states:*",
                    ],
                    resources=["*"],
                    conditions={
                        "ArnEquals": {"aws:PrincipalArn": self.cfn_exec_role_arn}
                    },
                ),
                iam.PolicyStatement(
                    sid="WorkloadRuntime",
                    actions=WORKLOAD_DATA_ACTIONS,
                    resources=self._workload_data_arns(),
                ),
                iam.PolicyStatement(
                    sid="WorkloadKeys",
                    actions=[
                        "kms:Decrypt",
                        "kms:DescribeKey",
                        "kms:Encrypt",
                        "kms:GenerateDataKey*",
                    ],
                    resources=[self._arn("kms", "key/*")],
                ),
                iam.PolicyStatement(
                    sid="WorkloadTelemetry",
                    actions=[
                        "cloudwatch:PutMetricData",
                        "xray:PutTelemetryRecords",
                        "xray:PutTraceSegments",
                    ],
                    resources=["*"],
                    conditions={"StringEquals": {"aws:RequestedRegion": self.region}},
                ),
                _deny("DenyIdentityAndAuditChanges", IDENTITY_AND_AUDIT_DENIES),
                _deny(
                    "DenyIamOutsideWorkloadPath",
                    ["iam:*"],
                    not_resources=[self.workload_role_arns, self.workload_policy_arns],
                ),
                _deny(
                    "DenyUnboundedRoles",
                    ["iam:CreateRole", "iam:PutRolePermissionsBoundary"],
                    conditions={
                        "StringNotEquals": {
                            "iam:PermissionsBoundary": self.boundary_arn
                        }
                    },
                ),
                _deny(
                    "DenyGuardrailResources",
                    ["*"],
                    resources=self._guardrail_resource_arns(),
                ),
                _deny(
                    "DenyTaggedGuardrails",
                    ["*"],
                    conditions={
                        "StringEqualsIgnoreCase": {
                            f"aws:ResourceTag/{GUARDRAIL_TAG_KEY}": "true"
                        }
                    },
                ),
                self._deny_guardrail_tag_changes(),
                *self._deny_codeartifact(),
            ],
        )

    def _create_cfn_exec_role(self) -> iam.Role:
        role = iam.Role(
            self,
            "WorkstationNonprodCfnExecRole",
            role_name=CFN_EXEC_ROLE_NAME,
            path=WORKSTATION_ROLE_PATH,
            description="CloudFormation service role for workstation nonprod deploys",
            assumed_by=iam.ServicePrincipal(
                "cloudformation.amazonaws.com",
                conditions={"StringEquals": {"aws:SourceAccount": self.account}},
            ),
            permissions_boundary=self.boundary,
            max_session_duration=Duration.seconds(SESSION_DURATION_SECONDS),
        )
        for statement in (
            *self._workload_resource_statements(),
            *self._workload_role_statements(),
            _deny("DenyIdentityAndAuditChanges", IDENTITY_AND_AUDIT_DENIES),
            *self._deny_codeartifact(),
        ):
            role.add_to_policy(statement)
        return role

    def _workload_resource_statements(self) -> list[iam.PolicyStatement]:
        """Create, change and delete serverless workload resources by name."""

        functions = self._named("lambda", "function:")
        api_root = f"arn:{self.partition}:apigateway:{self.region}::"
        return [
            iam.PolicyStatement(
                sid="ManageNamedWorkloadResources",
                actions=[
                    "cloudwatch:DeleteAlarms",
                    "cloudwatch:DescribeAlarms",
                    "cloudwatch:ListTagsForResource",
                    "cloudwatch:PutMetricAlarm",
                    "cloudwatch:TagResource",
                    "cloudwatch:UntagResource",
                    "dynamodb:*Table",
                    "dynamodb:*TagsOfResource",
                    "dynamodb:Describe*",
                    "dynamodb:TagResource",
                    "dynamodb:UntagResource",
                    "dynamodb:UpdateContinuousBackups",
                    "dynamodb:UpdateTimeToLive",
                    "events:*EventBus",
                    "events:*Rule",
                    "events:*Targets*",
                    "events:ListTagsForResource",
                    "events:TagResource",
                    "events:UntagResource",
                    "lambda:*",
                    "logs:CreateLogGroup",
                    "logs:DeleteLogGroup",
                    "logs:DeleteRetentionPolicy",
                    "logs:ListTagsForResource",
                    "logs:PutRetentionPolicy",
                    "logs:TagResource",
                    "logs:UntagResource",
                    "s3:*Bucket*",
                    "s3:*Configuration",
                    "secretsmanager:CreateSecret",
                    "secretsmanager:DeleteSecret",
                    "secretsmanager:DescribeSecret",
                    "secretsmanager:TagResource",
                    "secretsmanager:UntagResource",
                    "secretsmanager:UpdateSecret",
                    "sns:*Topic*",
                    "sns:*Subscri*",
                    "sns:*Resource",
                    "sqs:*Queue*",
                    "ssm:*Parameter*",
                    "ssm:*TagsForResource",
                    "ssm:*TagsToResource",
                    "ssm:*TagsFromResource",
                    "states:*Resource",
                    "states:*StateMachine*",
                ],
                resources=[
                    *self._named("cloudwatch", "alarm:"),
                    *self._named("dynamodb", "table/"),
                    *self._named("events", "event-bus/"),
                    *self._named("events", "rule/"),
                    *functions,
                    *self._named("lambda", "layer:"),
                    *self._named("logs", "log-group:/aws/lambda/"),
                    *self._named("logs", "log-group:"),
                    *self._named("secretsmanager", "secret:"),
                    *self._named("sns"),
                    *self._named("sqs"),
                    *self._named("ssm", "parameter/"),
                    *self._named("states", "stateMachine:"),
                    *self._bucket_arns(),
                ],
            ),
            iam.PolicyStatement(
                sid="ManageEventSourceMappings",
                actions=[
                    "lambda:CreateEventSourceMapping",
                    "lambda:DeleteEventSourceMapping",
                    "lambda:GetEventSourceMapping",
                    "lambda:UpdateEventSourceMapping",
                ],
                resources=["*"],
                conditions={"ArnLike": {"lambda:FunctionArn": functions}},
            ),
            # API Gateway ARNs carry no account or name, so these cover the region.
            iam.PolicyStatement(
                sid="ManageHttpApis",
                actions=[
                    "apigateway:DELETE",
                    "apigateway:GET",
                    "apigateway:PATCH",
                    "apigateway:POST",
                    "apigateway:PUT",
                ],
                resources=[
                    f"{api_root}/{collection}{suffix}"
                    for collection in ("restapis", "apis", "tags")
                    for suffix in ("", "/*")
                ],
            ),
            iam.PolicyStatement(
                sid="ManageWorkloadKeys",
                actions=[
                    "kms:CreateAlias",
                    "kms:DeleteAlias",
                    "kms:DescribeKey",
                    "kms:EnableKeyRotation",
                    "kms:GetKeyPolicy",
                    "kms:GetKeyRotationStatus",
                    "kms:ListResourceTags",
                    "kms:PutKeyPolicy",
                    "kms:TagResource",
                    "kms:UntagResource",
                    "kms:UpdateAlias",
                    "kms:UpdateKeyDescription",
                ],
                resources=[self._arn("kms", "key/*"), *self._named("kms", "alias/")],
            ),
            # Encrypted resources use the key through their own service only.
            iam.PolicyStatement(
                sid="UseKeysThroughWorkloadServices",
                actions=[
                    "kms:CreateGrant",
                    "kms:Decrypt",
                    "kms:Encrypt",
                    "kms:GenerateDataKey*",
                    "kms:ReEncrypt*",
                ],
                resources=[self._arn("kms", "key/*")],
                conditions={
                    "StringEquals": {
                        "kms:ViaService": [
                            f"{service}.{self.region}.amazonaws.com"
                            for service in (
                                "dynamodb",
                                "lambda",
                                "secretsmanager",
                                "sqs",
                            )
                        ]
                    }
                },
            ),
            iam.PolicyStatement(
                sid="ActionsWithoutResourceScope",
                actions=[
                    "kms:CreateKey",
                    "logs:DescribeLogGroups",
                    "secretsmanager:GetRandomPassword",
                    "ssm:DescribeParameters",
                    "states:ValidateStateMachineDefinition",
                ],
                resources=["*"],
            ),
            iam.PolicyStatement(
                sid="ReadWorkstationAssets",
                actions=["s3:GetObject"],
                resources=[f"{self.assets_bucket_arn}/{ASSET_PREFIX}*"],
                conditions={"StringEquals": {"aws:ResourceAccount": self.account}},
            ),
            iam.PolicyStatement(
                sid="ReadBootstrapVersion",
                actions=["ssm:GetParameters"],
                resources=[self.bootstrap_version_arn],
            ),
        ]

    def _workload_role_statements(self) -> list[iam.PolicyStatement]:
        """Workload roles: under the approved path, always with the boundary."""

        bounded = {
            "StringEquals": {"iam:PermissionsBoundary": self.boundary_arn},
            "Null": {"iam:PermissionsBoundary": "false"},
        }
        return [
            iam.PolicyStatement(
                sid="ChangeBoundedWorkloadRoles",
                actions=[
                    "iam:CreateRole",
                    "iam:DeleteRole",
                    "iam:DeleteRolePolicy",
                    "iam:DetachRolePolicy",
                    "iam:PutRolePermissionsBoundary",
                    "iam:PutRolePolicy",
                    "iam:UpdateAssumeRolePolicy",
                    "iam:UpdateRole",
                    "iam:UpdateRoleDescription",
                ],
                resources=[self.workload_role_arns],
                conditions=bounded,
            ),
            iam.PolicyStatement(
                sid="AttachWorkloadPolicies",
                actions=["iam:AttachRolePolicy"],
                resources=[self.workload_role_arns],
                conditions={
                    **bounded,
                    "ArnLike": {
                        "iam:PolicyARN": [
                            f"arn:{self.partition}:iam::aws:policy/service-role/*",
                            self.workload_policy_arns,
                        ]
                    },
                },
            ),
            # These actions do not support the boundary condition key.
            iam.PolicyStatement(
                sid="ReadAndTagWorkloadRoles",
                actions=[
                    "iam:GetRole",
                    "iam:GetRolePolicy",
                    "iam:ListAttachedRolePolicies",
                    "iam:ListRolePolicies",
                    "iam:ListRoleTags",
                    "iam:TagRole",
                    "iam:UntagRole",
                ],
                resources=[self.workload_role_arns],
            ),
            iam.PolicyStatement(
                sid="ManageWorkloadPolicies",
                actions=[
                    "iam:CreatePolicy",
                    "iam:CreatePolicyVersion",
                    "iam:DeletePolicy",
                    "iam:DeletePolicyVersion",
                    "iam:GetPolicy",
                    "iam:GetPolicyVersion",
                    "iam:ListEntitiesForPolicy",
                    "iam:ListPolicyVersions",
                    "iam:TagPolicy",
                    "iam:UntagPolicy",
                ],
                resources=[self.workload_policy_arns],
            ),
            self._pass_workload_roles(),
        ]

    def _pass_workload_roles(self) -> iam.PolicyStatement:
        return iam.PolicyStatement(
            sid="PassWorkloadRoles",
            actions=["iam:PassRole"],
            resources=[self.workload_role_arns],
            conditions={
                "StringEquals": {"iam:PassedToService": PASSABLE_WORKLOAD_SERVICES}
            },
        )

    # Roles Anywhere roles ---------------------------------------------------

    def _roles_anywhere_role(
        self,
        construct_id: str,
        role_name: str,
        path: str,
        description: str,
        subject_cns: Sequence[str],
        subject_ou: str,
    ) -> iam.Role:
        cns, ou = validate_subject_conditions(subject_cns, subject_ou)
        conditions = {
            "ArnEquals": {"aws:SourceArn": self.trust_anchor.attr_trust_anchor_arn},
            "StringEquals": {SUBJECT_CN_KEY: cns, SUBJECT_OU_KEY: ou},
        }
        role = iam.Role(
            self,
            construct_id,
            role_name=role_name,
            path=path,
            description=description,
            assumed_by=iam.ServicePrincipal(ROLES_ANYWHERE_PRINCIPAL)
            .with_conditions(conditions)
            .with_session_tags(),
            max_session_duration=Duration.seconds(SESSION_DURATION_SECONDS),
        )
        trust = role.assume_role_policy
        if trust is None:
            raise RuntimeError(f"{role_name} has no trust policy")
        trust.add_statements(
            iam.PolicyStatement(
                actions=["sts:SetSourceIdentity"],
                principals=[iam.ServicePrincipal(ROLES_ANYWHERE_PRINCIPAL)],
                conditions=conditions,
            )
        )
        return role

    def _codeartifact_read_statements(self) -> list[iam.PolicyStatement]:
        """Downloads from the account's one repository, or no access at all."""

        repository = self.target.codeartifact_repository
        if repository is None:
            return self._deny_codeartifact()
        domain_arn = self._arn("codeartifact", "domain/infiquetra")
        repository_arn = self._arn(
            "codeartifact", f"repository/infiquetra/{repository}"
        )
        return [
            iam.PolicyStatement(
                sid="CodeArtifactAuth",
                actions=["codeartifact:GetAuthorizationToken"],
                resources=[domain_arn],
            ),
            iam.PolicyStatement(
                sid="CodeArtifactBearerToken",
                actions=["sts:GetServiceBearerToken"],
                resources=["*"],
                conditions={
                    "StringEquals": {"sts:AWSServiceName": "codeartifact.amazonaws.com"}
                },
            ),
            iam.PolicyStatement(
                sid="CodeArtifactRead",
                actions=[
                    "codeartifact:GetRepositoryEndpoint",
                    "codeartifact:ReadFromRepository",
                ],
                resources=[repository_arn],
            ),
            # A domain or repository policy could otherwise widen these.
            _deny(
                "DenyOtherCodeArtifactResources",
                ["codeartifact:*"],
                not_resources=[domain_arn, repository_arn],
            ),
        ]

    def _create_read_role(self, cns: Sequence[str]) -> iam.Role:
        downloads = (
            " and CodeArtifact downloads"
            if self.target.codeartifact_repository is not None
            else ""
        )
        role = self._roles_anywhere_role(
            "WorkstationDevReadRole",
            READ_ROLE_NAME,
            WORKSTATION_ROLE_PATH,
            f"Workstation nonprod inspection{downloads}",
            cns,
            READ_SUBJECT_OU,
        )
        for statement in (
            iam.PolicyStatement(
                sid="InspectStacksLogsMetricsAndTraces",
                actions=[
                    *STACK_READ_ACTIONS,
                    "cloudformation:ListStacks",
                    *OBSERVABILITY_READ_ACTIONS,
                ],
                resources=["*"],
            ),
            *self._codeartifact_read_statements(),
            _deny("DenyIdentityAndAuditChanges", IDENTITY_AND_AUDIT_DENIES),
            _deny("DenyIam", ["iam:*"]),
            _deny("DenyDeploymentsAndPublishing", READ_ROLE_DENIED_WRITES),
        ):
            role.add_to_policy(statement)
        if self.target.operator_access:
            # The explicit denies above still apply to everything it grants.
            role.add_managed_policy(
                iam.ManagedPolicy.from_aws_managed_policy_name("ReadOnlyAccess")
            )
            role.add_to_policy(
                self._use_keys_through(
                    "DecryptWhileReading",
                    ["kms:Decrypt"],
                    ("dynamodb", "s3", "sqs"),
                )
            )
        return role

    def _create_deploy_role(self, cns: Sequence[str]) -> iam.Role:
        role = self._roles_anywhere_role(
            "WorkstationNonprodDeployRole",
            DEPLOY_ROLE_NAME,
            WORKSTATION_ROLE_PATH,
            "Workstation nonprod direct CloudFormation deployments",
            cns,
            DEPLOY_SUBJECT_OU,
        )
        stacks = [
            self._arn("cloudformation", f"stack/{family}/*")
            for family in self.target.stack_families
        ]
        protected_stacks = [
            self._arn("cloudformation", f"stack/{name}/*")
            for name in (self.stack_name, *self.target.protected_stacks)
        ]
        lease_keys = [
            f"{self.account}:{self.region}:{family}"
            for family in self.target.stack_families
        ]
        assets = self.assets_bucket_arn
        # Bucket names are global: refuse the name if another account holds it.
        own_account = {"StringEquals": {"aws:ResourceAccount": self.account}}
        for statement in (
            # Null is required as well as StringEquals. Without a role in the
            # request, CloudFormation silently reuses the stack's previous one.
            iam.PolicyStatement(
                sid="DirectStackOperationsWithExecRole",
                actions=DIRECT_STACK_ACTIONS,
                resources=stacks,
                conditions={
                    "StringEquals": {"cloudformation:RoleArn": self.cfn_exec_role_arn},
                    "Null": {"cloudformation:RoleArn": "false"},
                },
            ),
            # Creating or updating a stack with tags also authorizes this action.
            iam.PolicyStatement(
                sid="TagStacksDuringDeployment",
                actions=["cloudformation:TagResource"],
                resources=stacks,
                conditions={
                    "StringEquals": {
                        "cloudformation:CreateAction": ["CreateStack", "UpdateStack"]
                    }
                },
            ),
            iam.PolicyStatement(
                sid="ReadApprovedStacks",
                actions=STACK_READ_ACTIONS,
                resources=stacks,
            ),
            iam.PolicyStatement(
                sid="PublishWorkstationAssets",
                # CloudFormation fetches the template with the caller's access.
                actions=["s3:AbortMultipartUpload", "s3:GetObject", "s3:PutObject"],
                resources=[f"{assets}/{ASSET_PREFIX}*"],
                conditions=own_account,
            ),
            iam.PolicyStatement(
                sid="InspectAssetsBucket",
                actions=["s3:GetBucketLocation", "s3:GetEncryptionConfiguration"],
                resources=[assets],
                conditions=own_account,
            ),
            iam.PolicyStatement(
                sid="FindWorkstationAssets",
                actions=["s3:ListBucket"],
                resources=[assets],
                conditions={
                    **own_account,
                    "StringLike": {"s3:prefix": f"{ASSET_PREFIX}*"},
                },
            ),
            iam.PolicyStatement(
                sid="ReadBootstrapVersion",
                actions=["ssm:GetParameter", "ssm:GetParameters"],
                resources=[self.bootstrap_version_arn],
            ),
            iam.PolicyStatement(
                sid="PassExecRoleToCloudFormation",
                actions=["iam:PassRole"],
                resources=[self.cfn_exec_role_arn],
                conditions={
                    "StringEquals": {
                        "iam:PassedToService": "cloudformation.amazonaws.com"
                    }
                },
            ),
            self._pass_workload_roles(),
            iam.PolicyStatement(
                sid="HoldDeployLeases",
                actions=[
                    "dynamodb:DeleteItem",
                    "dynamodb:GetItem",
                    "dynamodb:PutItem",
                    "dynamodb:UpdateItem",
                ],
                resources=[self._arn("dynamodb", f"table/{LEASE_TABLE_NAME}")],
                conditions={
                    "ForAllValues:StringLike": {"dynamodb:LeadingKeys": lease_keys},
                    "Null": {"dynamodb:LeadingKeys": "false"},
                },
            ),
            _deny("DenyChangeSets", CHANGE_SET_ACTIONS),
            # This stack's own name is inside an approved family.
            _deny(
                "DenyGuardrailStackChanges",
                [*DIRECT_STACK_ACTIONS, "cloudformation:TagResource"],
                resources=protected_stacks,
            ),
            _deny("DenyIdentityAndAuditChanges", IDENTITY_AND_AUDIT_DENIES),
            # Passing the two approved kinds of role is the only IAM access left.
            _deny("DenyIamWrites", IAM_WRITE_ACTIONS),
            _deny(
                "DenyIamOnOtherResources",
                ["iam:*"],
                not_resources=[self.cfn_exec_role_arn, self.workload_role_arns],
            ),
            self._deny_guardrail_tag_changes(),
            *self._deny_codeartifact(),
        ):
            role.add_to_policy(statement)
        if self.target.operator_access:
            for statement in self._operate_data_statements():
                role.add_to_policy(statement)
        return role

    def _create_qa_verifier_role(self) -> iam.Role:
        evidence = self._create_evidence_bucket()
        role = self._roles_anywhere_role(
            "CaliberQaVerifierRole",
            CALIBER_QA_ROLE_NAME,
            QA_ROLE_PATH,
            "team-hermod QA: caliber-nonprod reads and QA evidence writes",
            QA_SUBJECT_CNS,
            QA_SUBJECT_OU,
        )
        objects = evidence.arn_for_objects("*")
        for statement in (
            iam.PolicyStatement(
                sid="VerifyWorkloads",
                actions=[
                    *STACK_READ_ACTIONS,
                    "cloudformation:ListStacks",
                    *OBSERVABILITY_READ_ACTIONS,
                    "dynamodb:DescribeTable",
                    "dynamodb:ListTables",
                    "events:DescribeRule",
                    "events:ListRules",
                    "events:ListTargetsByRule",
                    "lambda:GetFunctionConfiguration",
                    "lambda:ListAliases",
                    "lambda:ListEventSourceMappings",
                    "lambda:ListFunctions",
                    "sqs:GetQueueAttributes",
                    "sqs:ListQueues",
                    "states:DescribeExecution",
                    "states:DescribeStateMachine",
                    "states:ListExecutions",
                    "states:ListStateMachines",
                ],
                resources=["*"],
            ),
            iam.PolicyStatement(
                sid="VerifyApis",
                actions=["apigateway:GET"],
                resources=[
                    f"arn:{self.partition}:apigateway:{self.region}::/{path}"
                    for path in ("restapis", "restapis/*", "apis", "apis/*")
                ],
            ),
            iam.PolicyStatement(
                sid="QaEvidenceWrite",
                actions=["s3:PutObject", "s3:GetObject"],
                resources=[objects],
            ),
            iam.PolicyStatement(
                sid="QaEvidenceList",
                actions=["s3:ListBucket", "s3:GetBucketLocation"],
                resources=[evidence.bucket_arn],
            ),
            _deny("DenyOverwritingQaEvidence", ["s3:PutObject"], **_overwrite_of()),
            _deny("DenyIdentityAndAuditChanges", IDENTITY_AND_AUDIT_DENIES),
            _deny("DenyIam", ["iam:*"]),
            _deny(
                "DenyS3ObjectsExceptQaEvidence",
                ["s3:GetObject*", "s3:PutObject*"],
                not_resources=[objects],
            ),
            _deny(
                "DenyS3DeletesAndBucketChanges",
                [
                    "s3:DeleteObject*",
                    "s3:DeleteBucket*",
                    "s3:PutBucket*",
                    "s3:PutLifecycleConfiguration",
                ],
            ),
            _deny(
                "DenyInvokeAndQueueConsumption",
                [
                    "lambda:InvokeFunction*",
                    "sqs:ReceiveMessage",
                    "sqs:DeleteMessage*",
                    "sqs:ChangeMessageVisibility*",
                ],
            ),
            _deny("DenyDataPlaneReadsAndWrites", VERIFIER_DENIED_DATA_ACTIONS),
        ):
            role.add_to_policy(statement)
        return role

    def _create_evidence_bucket(self) -> s3.Bucket:
        """Private, TLS-only, write-once QA evidence that expires on its own."""

        bucket = s3.Bucket(
            self,
            "QaArtifactsBucket",
            bucket_name=f"infiquetra-qa-artifacts-{self.account}",
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            enforce_ssl=True,
            versioned=True,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="ExpireQaEvidence",
                    enabled=True,
                    expiration=Duration.days(QA_ARTIFACTS_RETENTION_DAYS),
                    noncurrent_version_expiration=Duration.days(
                        QA_ARTIFACTS_NONCURRENT_DAYS
                    ),
                    abort_incomplete_multipart_upload_after=Duration.days(1),
                )
            ],
        )
        bucket.add_to_resource_policy(
            iam.PolicyStatement(
                sid="DenyOverwritingQaEvidence",
                effect=iam.Effect.DENY,
                principals=[iam.AnyPrincipal()],
                actions=["s3:PutObject"],
                resources=[bucket.arn_for_objects("*")],
                **_overwrite_of(),
            )
        )
        return bucket


def _overwrite_of() -> dict[str, Any]:
    """Match object-creating writes that omit ``If-None-Match``.

    UploadPart and CreateMultipartUpload cannot send the header, so
    ``s3:ObjectCreationOperation`` exempts them; completing the upload must.
    """

    return {
        "conditions": {
            "Null": {"s3:if-none-match": "true"},
            "Bool": {"s3:ObjectCreationOperation": "true"},
        }
    }


def _deny(
    sid: str,
    actions: list[str],
    *,
    resources: list[str] | None = None,
    not_resources: list[str] | None = None,
    conditions: dict[str, Any] | None = None,
) -> iam.PolicyStatement:
    scope: dict[str, Any] = (
        {"not_resources": not_resources}
        if not_resources
        else {"resources": resources or ["*"]}
    )
    return iam.PolicyStatement(
        sid=sid,
        effect=iam.Effect.DENY,
        actions=actions,
        conditions=conditions,
        **scope,
    )
