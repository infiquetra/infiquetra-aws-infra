"""SES inbound mail for team-hermod QA test inboxes (CAMPPS nonprod only)."""

from pathlib import Path
from typing import Any

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack, Token
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_ses as ses
from aws_cdk import aws_ses_actions as ses_actions
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as sns_subscriptions
from aws_cdk import aws_sqs as sqs
from constructs import Construct, IDependable

# sso_stack.py imports QA_MAIL_ACCOUNT_ID, QA_MAIL_BUCKET_NAME,
# QA_MAIL_READER_FUNCTION_NAME and QA_MAIL_REGION. deploy-infrastructure.yml
# ignores this file, so changing those four values also needs a foundation
# deploy; tests/unit/test_campps_qa_mail_stack.py pins them.
QA_MAIL_DOMAIN = "qa.infiquetra.com"
QA_MAIL_ACCOUNT_ID = "477152411873"  # campps-nonprod
QA_MAIL_REGION = "us-east-1"
QA_MAIL_BUCKET_NAME = f"infiquetra-campps-qa-mail-{QA_MAIL_ACCOUNT_ID}"
QA_MAIL_PREFIX = "inbound/"
QA_MAIL_RULE_SET_NAME = "campps-qa-inbound"
QA_MAIL_RULE_NAME = "qa-catch-all-to-s3"
QA_MAIL_RETENTION_DAYS = 7
QA_MAIL_READER_FUNCTION_NAME = "campps-qa-mail-reader"
QA_MAIL_READER_SRC = Path(__file__).parent / "lambda_src" / "qa_mail_reader"
SES_INBOUND_MX = f"inbound-smtp.{QA_MAIL_REGION}.amazonaws.com"

# Arrival signal: SES saves the message to S3, then publishes a notification
# (headers and object key, never the body) to this topic, which feeds the queue.
# The headers include the subject, which can carry a verification code, so the
# topic and queue are sensitive: encrypted queue, TLS only, one-day retention.
QA_MAIL_EVENTS_NAME = "campps-qa-mail-events"
QA_MAIL_EVENTS_DLQ_NAME = f"{QA_MAIL_EVENTS_NAME}-dlq"
QA_MAIL_EVENTS_WAIT_SECONDS = 20
QA_MAIL_EVENTS_VISIBILITY_SECONDS = 60
QA_MAIL_EVENTS_MAX_RECEIVE_COUNT = 5
QA_MAIL_EVENTS_RETENTION_DAYS = 1
QA_MAIL_EVENTS_DLQ_RETENTION_DAYS = 7


def require_qa_nonprod_env(stack: Stack) -> None:
    """Refuse to synthesize QA resources anywhere but campps-nonprod us-east-1."""

    account, region = stack.account, stack.region
    if Token.is_unresolved(account) or account != QA_MAIL_ACCOUNT_ID:
        raise ValueError(
            f"{stack.node.id} is nonprod-only: env account must be "
            f"{QA_MAIL_ACCOUNT_ID} (campps-nonprod), got {account!r}"
        )
    if Token.is_unresolved(region) or region != QA_MAIL_REGION:
        raise ValueError(
            f"{stack.node.id} must deploy to {QA_MAIL_REGION}, got {region!r}"
        )


class CamppsQaMailStack(Stack):
    """Catch-all SES receiving for qa.infiquetra.com, stored in a 7-day S3 bucket."""

    def __init__(self, scope: Construct, construct_id: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)
        require_qa_nonprod_env(self)

        bucket = s3.Bucket(
            self,
            "QaMailBucket",
            bucket_name=QA_MAIL_BUCKET_NAME,
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=False,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=False,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="ExpireQaMail",
                    enabled=True,
                    expiration=Duration.days(QA_MAIL_RETENTION_DAYS),
                    abort_incomplete_multipart_upload_after=Duration.days(1),
                )
            ],
        )

        rule_arn = (
            f"arn:{self.partition}:ses:{self.region}:{self.account}:"
            f"receipt-rule-set/{QA_MAIL_RULE_SET_NAME}:receipt-rule/{QA_MAIL_RULE_NAME}"
        )
        bucket_policy = bucket.add_to_resource_policy(
            iam.PolicyStatement(
                sid="AllowSESPutsFromThisAccount",
                principals=[iam.ServicePrincipal("ses.amazonaws.com")],
                actions=["s3:PutObject"],
                resources=[bucket.arn_for_objects(f"{QA_MAIL_PREFIX}*")],
                conditions={
                    "StringEquals": {
                        "AWS:SourceAccount": self.account,
                        "AWS:SourceArn": rule_arn,
                    }
                },
            )
        )

        self.events_topic, self.events_queue, topic_policy = self._create_mail_events(
            rule_arn
        )

        identity = ses.EmailIdentity(
            self,
            "QaMailDomainIdentity",
            identity=ses.Identity.domain(QA_MAIL_DOMAIN),
        )

        rule_set = ses.ReceiptRuleSet(
            self,
            "QaMailRuleSet",
            receipt_rule_set_name=QA_MAIL_RULE_SET_NAME,
        )
        rule = rule_set.add_rule(
            "QaCatchAllToS3",
            receipt_rule_name=QA_MAIL_RULE_NAME,
            recipients=[QA_MAIL_DOMAIN],
            enabled=True,
            scan_enabled=True,
            tls_policy=ses.TlsPolicy.OPTIONAL,
            actions=[
                ses_actions.S3(
                    bucket=bucket,
                    object_key_prefix=QA_MAIL_PREFIX,
                    topic=self.events_topic,
                ),
            ],
        )
        # SES validates bucket write access when the rule is created.
        if bucket_policy.policy_dependable is not None:
            rule.node.add_dependency(bucket_policy.policy_dependable)
        # The topic policy must exist before SES is told to publish to it.
        rule.node.add_dependency(topic_policy)

        self.reader = self._create_reader(bucket)

        CfnOutput(self, "QaMailBucketName", value=bucket.bucket_name)
        CfnOutput(self, "QaMailRuleSetName", value=QA_MAIL_RULE_SET_NAME)
        CfnOutput(
            self, "QaMailMxRecord", value=f"{QA_MAIL_DOMAIN} MX 10 {SES_INBOUND_MX}"
        )
        CfnOutput(self, "QaMailEventsQueueUrl", value=self.events_queue.queue_url)
        CfnOutput(self, "QaMailEventsQueueArn", value=self.events_queue.queue_arn)
        CfnOutput(self, "QaMailEventsTopicArn", value=self.events_topic.topic_arn)
        for index, record in enumerate(identity.dkim_records, start=1):
            CfnOutput(
                self,
                f"QaMailDkimCname{index}",
                value=f"{record.name} CNAME {record.value}",
            )

    def _create_mail_events(
        self, rule_arn: str
    ) -> tuple[sns.Topic, sqs.Queue, IDependable]:
        """SES-to-SNS-to-SQS arrival signal; the S3 bucket stays the source of truth.

        The topic is not KMS-encrypted: SES cannot publish to a topic that uses
        the AWS managed SNS key, and a customer managed key adds a fixed monthly
        cost. Notifications carry headers and the object key, never the body,
        but the subject header can itself contain a verification code.
        """

        topic = sns.Topic(
            self,
            "QaMailEventsTopic",
            topic_name=QA_MAIL_EVENTS_NAME,
            display_name="CAMPPS nonprod QA mail arrivals",
            enforce_ssl=True,
        )
        topic_policy = topic.add_to_resource_policy(
            iam.PolicyStatement(
                sid="AllowSESPublishFromQaReceiptRule",
                principals=[iam.ServicePrincipal("ses.amazonaws.com")],
                actions=["sns:Publish"],
                resources=[topic.topic_arn],
                conditions={
                    "StringEquals": {
                        "AWS:SourceAccount": self.account,
                        "AWS:SourceArn": rule_arn,
                    }
                },
            )
        )
        if topic_policy.policy_dependable is None:
            raise RuntimeError("QA mail events topic policy was not created")

        dead_letters = sqs.Queue(
            self,
            "QaMailEventsDeadLetterQueue",
            queue_name=QA_MAIL_EVENTS_DLQ_NAME,
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            retention_period=Duration.days(QA_MAIL_EVENTS_DLQ_RETENTION_DAYS),
            removal_policy=RemovalPolicy.DESTROY,
        )
        queue = sqs.Queue(
            self,
            "QaMailEventsQueue",
            queue_name=QA_MAIL_EVENTS_NAME,
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            receive_message_wait_time=Duration.seconds(QA_MAIL_EVENTS_WAIT_SECONDS),
            visibility_timeout=Duration.seconds(QA_MAIL_EVENTS_VISIBILITY_SECONDS),
            retention_period=Duration.days(QA_MAIL_EVENTS_RETENTION_DAYS),
            dead_letter_queue=sqs.DeadLetterQueue(
                max_receive_count=QA_MAIL_EVENTS_MAX_RECEIVE_COUNT,
                queue=dead_letters,
            ),
            removal_policy=RemovalPolicy.DESTROY,
        )
        # Raw delivery: each SQS body is the SES notification JSON itself.
        topic.add_subscription(
            sns_subscriptions.SqsSubscription(queue, raw_message_delivery=True)
        )
        return topic, queue, topic_policy.policy_dependable

    def _create_reader(self, bucket: s3.Bucket) -> lambda_.Function:
        """Read-only lookup behind an AWS_IAM function URL (inbound/ only)."""

        role = iam.Role(
            self,
            "QaMailReaderRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description="QA mail reader: read inbound/ in the QA mail bucket only",
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ListInboundOnly",
                actions=["s3:ListBucket"],
                resources=[bucket.bucket_arn],
                conditions={"StringLike": {"s3:prefix": [f"{QA_MAIL_PREFIX}*"]}},
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadAndTagInboundObjects",
                actions=[
                    "s3:GetObject",
                    "s3:GetObjectTagging",
                    "s3:PutObjectTagging",
                ],
                resources=[bucket.arn_for_objects(f"{QA_MAIL_PREFIX}*")],
            )
        )

        log_group = logs.LogGroup(
            self,
            "QaMailReaderLogs",
            log_group_name=f"/aws/lambda/{QA_MAIL_READER_FUNCTION_NAME}",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["logs:CreateLogStream", "logs:PutLogEvents"],
                resources=[log_group.log_group_arn],
            )
        )

        reader = lambda_.Function(
            self,
            "QaMailReader",
            function_name=QA_MAIL_READER_FUNCTION_NAME,
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="handler.handler",
            code=lambda_.Code.from_asset(str(QA_MAIL_READER_SRC)),
            role=role,
            timeout=Duration.seconds(30),
            memory_size=256,
            log_group=log_group,
            environment={"QA_MAIL_BUCKET": bucket.bucket_name},
        )
        url = reader.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM)
        CfnOutput(self, "QaMailReaderUrl", value=url.url)
        CfnOutput(self, "QaMailReaderFunctionName", value=reader.function_name)
        return reader
