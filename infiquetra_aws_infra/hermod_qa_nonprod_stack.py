"""Unattended team-hermod QA access to CAMPPS nonprod (477152411873 only).

IAM Roles Anywhere replaces the 4-hour CAMPPSQAReadOnly Identity Center session
for the QA hosts. The trust anchor is the Home Lab step-ca root, supplied as a
public certificate bundle (CERTIFICATE_BUNDLE source; no AWS Private CA). Two
roles trust it, each pinned to the trust anchor ARN and to the X.509 subject
CN and OU of the QA host certificates:

* HermodQaNonprodVerifierRole: the CAMPPSQAReadOnly view, plus consuming the
  campps-qa-mail-events queue and writing (never deleting) QA evidence.
* HermodQaCognitoSeederRole: may only invoke hermod-qa-cognito-seeder, which
  refuses any user outside qa.infiquetra.com and any user pool not in
  APPROVED_COGNITO_USER_POOL_IDS. IAM cannot express the domain rule: the
  Cognito admin actions support only resource-tag condition keys. The list is
  empty (the nonprod Cognito test pools were retired on 2026-11-29), so the
  seeder can change nothing until a reviewed change names a pool.

The stack also owns the QA evidence vault, infiquetra-qa-artifacts-477152411873.
Its bucket policy requires ``If-None-Match: *`` on every object-creating write,
so an existing object cannot be overwritten.
"""

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from aws_cdk import CfnOutput, CfnParameter, Duration, RemovalPolicy, Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_rolesanywhere as rolesanywhere
from aws_cdk import aws_s3 as s3
from constructs import Construct

from .campps_qa_mail_stack import (
    QA_MAIL_ACCOUNT_ID,
    QA_MAIL_BUCKET_NAME,
    QA_MAIL_EVENTS_DLQ_NAME,
    QA_MAIL_EVENTS_NAME,
    QA_MAIL_READER_FUNCTION_NAME,
    QA_MAIL_REGION,
    require_qa_nonprod_env,
)

HERMOD_QA_ACCOUNT_ID = QA_MAIL_ACCOUNT_ID  # campps-nonprod
HERMOD_QA_REGION = QA_MAIL_REGION

TRUST_ANCHOR_NAME = "hermod-qa-nonprod-step-ca"
PROFILE_NAME = "hermod-qa-nonprod"
VERIFIER_ROLE_NAME = "HermodQaNonprodVerifierRole"
SEEDER_ROLE_NAME = "HermodQaCognitoSeederRole"
SEEDER_FUNCTION_NAME = "hermod-qa-cognito-seeder"
SEEDER_SRC = Path(__file__).parent / "lambda_src" / "qa_cognito_seeder"

# One hour; aws_signing_helper renews the session transparently.
SESSION_DURATION_SECONDS = 3600
MAX_SESSION_DURATION_SECONDS = 3600
MIN_SESSION_DURATION_SECONDS = 900

# The step-ca client certificates issued to the QA hosts must carry these.
ALLOWED_SUBJECT_CNS = ("hermod.infiquetra.com", "jeffs-mac-mini.infiquetra.com")
ALLOWED_SUBJECT_OU = "team-hermod-qa"

# Public PEM certificates only: one or more CERTIFICATE blocks and nothing else,
# so a private key cannot be pasted in. CloudFormation matches the whole value.
PEM_BUNDLE_PATTERN = (
    r"^(-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+"
    r"-----END CERTIFICATE-----\s*)+$"
)
PEM_BUNDLE_MAX_LENGTH = 4096  # CloudFormation parameter value limit

QA_ARTIFACTS_BUCKET_NAME = f"infiquetra-qa-artifacts-{HERMOD_QA_ACCOUNT_ID}"
QA_ARTIFACTS_RETENTION_DAYS = 30
QA_ARTIFACTS_NONCURRENT_DAYS = 7

ROLES_ANYWHERE_PRINCIPAL = "rolesanywhere.amazonaws.com"
SUBJECT_CN_KEY = "aws:PrincipalTag/x509Subject/CN"
SUBJECT_OU_KEY = "aws:PrincipalTag/x509Subject/OU"
# Default deny: no pool is approved. Add a pool ID here in a reviewed change.
APPROVED_COGNITO_USER_POOL_IDS: tuple[str, ...] = ()
USER_POOL_ID_RE = re.compile(r"us-east-1_[0-9A-Za-z]{1,55}")
SEEDER_COGNITO_ACTIONS = (
    "cognito-idp:AdminCreateUser",
    "cognito-idp:AdminSetUserPassword",
    "cognito-idp:AdminGetUser",
    "cognito-idp:AdminDeleteUser",
)

IDENTITY_CHANGE_ACTIONS = [
    "iam:*",
    "sso:*",
    "sso-directory:*",
    "identitystore:*",
    "organizations:*",
    "account:*",
    "rolesanywhere:*",
    "cloudtrail:DeleteTrail",
    "cloudtrail:StopLogging",
    "sts:AssumeRole",
    "sts:AssumeRoleWithSAML",
    "sts:AssumeRoleWithWebIdentity",
    "sts:GetFederationToken",
    "sts:GetSessionToken",
]

# Same data-plane boundary as CAMPPSQAReadOnly (sso_stack.py), minus the queue
# and evidence actions this role is granted, which have their own scoped denies.
VERIFIER_DENIED_DATA_ACTIONS = [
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
    "sqs:PurgeQueue",
    "sqs:SetQueueAttributes",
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
]


def validate_subject_conditions(cns: Sequence[str], ou: str) -> tuple[list[str], str]:
    """Refuse a trust policy that any certificate from the CA could satisfy."""

    if isinstance(cns, str) or not isinstance(cns, Sequence):
        raise ValueError("allowed subject CNs must be a sequence of names")
    # Reject None and other non-strings before any conversion: str(None) is
    # "None", which would pass as a CN.
    if not all(isinstance(cn, str) for cn in cns):
        raise ValueError("every X.509 CN must be a string")
    if not isinstance(ou, str):
        raise ValueError("the X.509 OU must be a string")
    names = [cn.strip() for cn in cns]
    if not names or any(not cn for cn in names):
        raise ValueError("Roles Anywhere trust needs at least one non-empty X.509 CN")
    unit = ou.strip()
    if not unit:
        raise ValueError("Roles Anywhere trust needs a non-empty X.509 OU")
    for value in [*names, unit]:
        if any(ch in value for ch in "*?$"):
            raise ValueError(f"X.509 subject condition must be exact: {value!r}")
    return names, unit


def validate_user_pool_ids(pool_ids: Sequence[str]) -> list[str]:
    """Exact us-east-1 user pool IDs only; an empty list approves nothing."""

    if isinstance(pool_ids, str) or not isinstance(pool_ids, Sequence):
        raise ValueError("approved user pool IDs must be a sequence of IDs")
    for pool in pool_ids:
        if not isinstance(pool, str) or not USER_POOL_ID_RE.fullmatch(pool):
            raise ValueError(f"not an exact us-east-1 user pool ID: {pool!r}")
    return list(dict.fromkeys(pool_ids))


def validate_session_duration(seconds: int) -> int:
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise ValueError(f"session duration must be whole seconds, got {seconds!r}")
    if not MIN_SESSION_DURATION_SECONDS <= seconds <= MAX_SESSION_DURATION_SECONDS:
        raise ValueError(
            f"Roles Anywhere session must be {MIN_SESSION_DURATION_SECONDS}-"
            f"{MAX_SESSION_DURATION_SECONDS} seconds, got {seconds}"
        )
    return seconds


class HermodQaNonprodStack(Stack):
    """Roles Anywhere trust, the two QA roles, the Cognito seeder and evidence."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        allowed_subject_cns: Sequence[str] = ALLOWED_SUBJECT_CNS,
        allowed_subject_ou: str = ALLOWED_SUBJECT_OU,
        session_duration_seconds: int = SESSION_DURATION_SECONDS,
        approved_user_pool_ids: Sequence[str] = APPROVED_COGNITO_USER_POOL_IDS,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        require_qa_nonprod_env(self)
        cns, ou = validate_subject_conditions(allowed_subject_cns, allowed_subject_ou)
        duration = validate_session_duration(session_duration_seconds)
        self.approved_user_pool_ids = validate_user_pool_ids(approved_user_pool_ids)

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
        trust_anchor = rolesanywhere.CfnTrustAnchor(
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
        trust_conditions: dict[str, Any] = {
            "ArnEquals": {"aws:SourceArn": trust_anchor.attr_trust_anchor_arn},
            "StringEquals": {SUBJECT_CN_KEY: cns, SUBJECT_OU_KEY: ou},
        }

        self.artifacts_bucket = self._create_artifacts_bucket()
        self.seeder = self._create_seeder()
        self.verifier_role = self._create_verifier_role(trust_conditions)
        self.seeder_role = self._create_seeder_role(trust_conditions)

        profile = rolesanywhere.CfnProfile(
            self,
            "HermodQaProfile",
            name=PROFILE_NAME,
            enabled=True,
            duration_seconds=duration,
            require_instance_properties=False,
            role_arns=[self.verifier_role.role_arn, self.seeder_role.role_arn],
        )

        CfnOutput(self, "TrustAnchorArn", value=trust_anchor.attr_trust_anchor_arn)
        CfnOutput(self, "ProfileArn", value=profile.attr_profile_arn)
        CfnOutput(self, "VerifierRoleArn", value=self.verifier_role.role_arn)
        CfnOutput(self, "CognitoSeederRoleArn", value=self.seeder_role.role_arn)
        CfnOutput(self, "CognitoSeederFunctionName", value=self.seeder.function_name)
        CfnOutput(
            self, "QaArtifactsBucketName", value=self.artifacts_bucket.bucket_name
        )

    def _arn(self, service: str, resource: str) -> str:
        return f"arn:{self.partition}:{service}:{self.region}:{self.account}:{resource}"

    def _roles_anywhere_role(
        self, construct_id: str, role_name: str, description: str, conditions: Any
    ) -> iam.Role:
        principal = (
            iam.ServicePrincipal(ROLES_ANYWHERE_PRINCIPAL)
            .with_conditions(conditions)
            .with_session_tags()
        )
        role = iam.Role(
            self,
            construct_id,
            role_name=role_name,
            description=description,
            assumed_by=principal,
            max_session_duration=Duration.seconds(MAX_SESSION_DURATION_SECONDS),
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

    def _create_artifacts_bucket(self) -> s3.Bucket:
        """Evidence vault: private, TLS-only, write-once, expires after 30 days.

        Every object-creating write (PutObject, CompleteMultipartUpload) must
        send ``If-None-Match: *``, which S3 rejects with 412 when a current
        version exists. CreateMultipartUpload and UploadPart cannot carry the
        header, so ``s3:ObjectCreationOperation`` exempts them (the pattern in
        "Enforce conditional writes on Amazon S3 buckets"). Copies into the
        bucket are refused. Uploads such as ``aws s3 cp`` that omit the header
        get 403 Access Denied.
        """

        bucket = s3.Bucket(
            self,
            "QaArtifactsBucket",
            bucket_name=QA_ARTIFACTS_BUCKET_NAME,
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
                conditions={
                    "Null": {"s3:if-none-match": "true"},
                    "Bool": {"s3:ObjectCreationOperation": "true"},
                },
            )
        )
        return bucket

    def _create_seeder(self) -> lambda_.Function:
        role = iam.Role(
            self,
            "CognitoSeederFunctionRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description="QA Cognito seeder: qa.infiquetra.com test users only",
        )
        pools = self.approved_user_pool_ids
        if pools:
            role.add_to_policy(
                iam.PolicyStatement(
                    sid="SeedApprovedQaUserPools",
                    actions=list(SEEDER_COGNITO_ACTIONS),
                    resources=[
                        self._arn("cognito-idp", f"userpool/{p}") for p in pools
                    ],
                )
            )
        log_group = logs.LogGroup(
            self,
            "CognitoSeederLogs",
            log_group_name=f"/aws/lambda/{SEEDER_FUNCTION_NAME}",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["logs:CreateLogStream", "logs:PutLogEvents"],
                resources=[log_group.log_group_arn],
            )
        )
        return lambda_.Function(
            self,
            "CognitoSeeder",
            function_name=SEEDER_FUNCTION_NAME,
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="handler.handler",
            code=lambda_.Code.from_asset(str(SEEDER_SRC)),
            role=role,
            timeout=Duration.seconds(30),
            memory_size=256,
            log_group=log_group,
            # The handler refuses any pool not listed here, as IAM does.
            environment={"APPROVED_USER_POOL_IDS": ",".join(pools)},
        )

    def _create_verifier_role(self, conditions: Any) -> iam.Role:
        role = self._roles_anywhere_role(
            "VerifierRole",
            VERIFIER_ROLE_NAME,
            "team-hermod QA: nonprod read-only, QA mail events, QA evidence writes",
            conditions,
        )
        role.add_managed_policy(
            iam.ManagedPolicy.from_aws_managed_policy_name(
                "job-function/ViewOnlyAccess"
            )
        )

        mail_bucket = f"arn:{self.partition}:s3:::{QA_MAIL_BUCKET_NAME}"
        artifacts = self.artifacts_bucket
        reader = self._arn("lambda", f"function:{QA_MAIL_READER_FUNCTION_NAME}")
        # Function URL calls are authorized against the qualified ARN too.
        readers = [reader, f"{reader}:*"]
        queue = self._arn("sqs", QA_MAIL_EVENTS_NAME)
        dead_letters = self._arn("sqs", QA_MAIL_EVENTS_DLQ_NAME)

        statements = [
            iam.PolicyStatement(
                sid="CloudWatchLogsAndMetricsRead",
                actions=[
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
                    "cloudwatch:GetMetricData",
                    "cloudwatch:GetMetricStatistics",
                    "cloudwatch:ListMetrics",
                    "cloudwatch:DescribeAlarms",
                    "xray:GetTraceSummaries",
                    "xray:BatchGetTraces",
                    "xray:GetServiceGraph",
                ],
                resources=["*"],
            ),
            iam.PolicyStatement(
                sid="QaMailBucketRead",
                actions=["s3:GetObject", "s3:ListBucket"],
                resources=[mail_bucket, f"{mail_bucket}/*"],
            ),
            iam.PolicyStatement(
                sid="QaMailReaderUrlInvoke",
                actions=["lambda:InvokeFunctionUrl"],
                resources=readers,
                conditions={"StringEquals": {"lambda:FunctionUrlAuthType": "AWS_IAM"}},
            ),
            iam.PolicyStatement(
                sid="QaMailReaderInvokeViaUrlOnly",
                actions=["lambda:InvokeFunction"],
                resources=readers,
                conditions={"Bool": {"lambda:InvokedViaFunctionUrl": "true"}},
            ),
            iam.PolicyStatement(
                sid="QaMailEventsConsume",
                actions=[
                    "sqs:ReceiveMessage",
                    "sqs:DeleteMessage",
                    "sqs:ChangeMessageVisibility",
                    "sqs:GetQueueAttributes",
                    "sqs:GetQueueUrl",
                ],
                resources=[queue],
            ),
            iam.PolicyStatement(
                sid="QaMailEventsDeadLetterInspect",
                actions=["sqs:GetQueueAttributes", "sqs:GetQueueUrl"],
                resources=[dead_letters],
            ),
            iam.PolicyStatement(
                sid="QaEvidenceWrite",
                actions=["s3:PutObject", "s3:GetObject"],
                resources=[artifacts.arn_for_objects("*")],
            ),
            iam.PolicyStatement(
                sid="QaEvidenceList",
                actions=["s3:ListBucket", "s3:GetBucketLocation"],
                resources=[artifacts.bucket_arn],
            ),
            _deny("DenyIdentityChanges", IDENTITY_CHANGE_ACTIONS),
            _deny(
                "DenyLambdaInvokeExceptQaMailReader",
                ["lambda:InvokeFunction"],
                not_resources=readers,
            ),
            _deny(
                "DenyS3ObjectReadsExceptQaBuckets",
                ["s3:GetObject*"],
                not_resources=[f"{mail_bucket}/*", artifacts.arn_for_objects("*")],
            ),
            _deny(
                "DenyS3WritesExceptQaEvidence",
                ["s3:PutObject*"],
                not_resources=[artifacts.arn_for_objects("*")],
            ),
            # Agents cannot delete evidence; only the lifecycle rule expires it. The
            # bucket policy stops overwrites (see _create_artifacts_bucket).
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
                "DenySqsConsumeExceptQaMailEvents",
                [
                    "sqs:ReceiveMessage",
                    "sqs:DeleteMessage*",
                    "sqs:ChangeMessageVisibility*",
                ],
                not_resources=[queue],
            ),
            _deny("DenyDataPlaneReadsAndWrites", VERIFIER_DENIED_DATA_ACTIONS),
        ]
        for statement in statements:
            role.add_to_policy(statement)
        return role

    def _create_seeder_role(self, conditions: Any) -> iam.Role:
        role = self._roles_anywhere_role(
            "CognitoSeederRole",
            SEEDER_ROLE_NAME,
            "team-hermod QA: invoke the qa.infiquetra.com Cognito seeder only",
            conditions,
        )
        seeders = [self.seeder.function_arn, f"{self.seeder.function_arn}:*"]
        for statement in (
            iam.PolicyStatement(
                sid="InvokeQaCognitoSeeder",
                actions=["lambda:InvokeFunction"],
                resources=seeders,
            ),
            _deny("DenyIdentityChanges", IDENTITY_CHANGE_ACTIONS),
            # Every Cognito change goes through the seeder's domain check.
            _deny("DenyDirectCognito", ["cognito-idp:*"]),
            _deny(
                "DenyLambdaInvokeExceptSeeder",
                ["lambda:InvokeFunction"],
                not_resources=seeders,
            ),
        ):
            role.add_to_policy(statement)
        return role


def _deny(
    sid: str, actions: list[str], *, not_resources: list[str] | None = None
) -> iam.PolicyStatement:
    if not_resources:
        return iam.PolicyStatement(
            sid=sid,
            effect=iam.Effect.DENY,
            actions=actions,
            not_resources=not_resources,
        )
    return iam.PolicyStatement(
        sid=sid, effect=iam.Effect.DENY, actions=actions, resources=["*"]
    )
