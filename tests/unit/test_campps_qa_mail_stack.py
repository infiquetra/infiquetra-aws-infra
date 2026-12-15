"""Unit tests for the team-hermod QA inbound mail stack."""

import ast
import json
from pathlib import Path

from aws_cdk import App, Environment
from aws_cdk.assertions import Match, Template

from infiquetra_aws_infra import campps_qa_mail_stack
from infiquetra_aws_infra.campps_qa_mail_stack import (
    QA_MAIL_BUCKET_NAME,
    QA_MAIL_DOMAIN,
    CamppsQaMailStack,
)

ROOT = Path(__file__).resolve().parents[2]


def synth_template() -> Template:
    app = App()
    stack = CamppsQaMailStack(
        app,
        "TestCamppsQaMailStack",
        env=Environment(account="477152411873", region="us-east-1"),
    )
    return Template.from_stack(stack)


def test_bucket_is_encrypted_private_and_expires_after_7_days() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "BucketName": QA_MAIL_BUCKET_NAME,
            "BucketEncryption": {
                "ServerSideEncryptionConfiguration": [
                    {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}
                ]
            },
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
            "LifecycleConfiguration": {
                "Rules": Match.array_with(
                    [Match.object_like({"ExpirationInDays": 7, "Status": "Enabled"})]
                )
            },
        },
    )


def test_bucket_policy_is_tls_only_and_ses_scoped_to_account() -> None:
    template = synth_template()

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
                        ),
                        Match.object_like(
                            {
                                "Sid": "AllowSESPutsFromThisAccount",
                                "Principal": {"Service": "ses.amazonaws.com"},
                                "Action": "s3:PutObject",
                                "Condition": {
                                    "StringEquals": Match.object_like(
                                        {"AWS:SourceAccount": "477152411873"}
                                    )
                                },
                            }
                        ),
                    ]
                )
            }
        },
    )


def test_domain_identity_and_catch_all_receipt_rule_store_to_s3() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::SES::EmailIdentity", {"EmailIdentity": QA_MAIL_DOMAIN}
    )
    template.resource_count_is("AWS::SES::ReceiptRuleSet", 1)
    template.has_resource_properties(
        "AWS::SES::ReceiptRule",
        {
            "Rule": Match.object_like(
                {
                    "Enabled": True,
                    "Recipients": [QA_MAIL_DOMAIN],
                    "Actions": [
                        {"S3Action": Match.object_like({"ObjectKeyPrefix": "inbound/"})}
                    ],
                }
            )
        },
    )


def test_reader_function_url_requires_iam_auth() -> None:
    template = synth_template()

    template.has_resource_properties(
        "AWS::Lambda::Function",
        {"FunctionName": "campps-qa-mail-reader", "Runtime": "python3.13"},
    )
    template.resource_count_is("AWS::Lambda::Url", 1)
    template.has_resource_properties("AWS::Lambda::Url", {"AuthType": "AWS_IAM"})


def test_reader_role_reads_only_inbound_of_qa_bucket() -> None:
    template_json = synth_template().to_json()
    policies = [
        r["Properties"]["PolicyDocument"]["Statement"]
        for r in template_json["Resources"].values()
        if r["Type"] == "AWS::IAM::Policy"
    ]
    statements = [s for doc in policies for s in doc]
    s3_statements = [
        s
        for s in statements
        if any(str(a).startswith("s3:") for a in _as_list(s["Action"]))
    ]
    assert {s.get("Sid") for s in s3_statements} == {
        "ListInboundOnly",
        "ReadAndTagInboundObjects",
    }
    for s in s3_statements:
        assert s["Effect"] == "Allow"
        assert "s3:DeleteObject" not in _as_list(s["Action"])
        assert "s3:PutObject" not in _as_list(s["Action"])
    listing = next(s for s in s3_statements if s["Sid"] == "ListInboundOnly")
    assert listing["Condition"] == {"StringLike": {"s3:prefix": ["inbound/*"]}}
    objects = next(s for s in s3_statements if s["Sid"] == "ReadAndTagInboundObjects")
    resource = json.dumps(objects["Resource"])
    assert "/inbound/*" in resource


def _as_list(value: object) -> list[object]:
    return value if isinstance(value, list) else [value]


def _resource_ids(template: Template, resource_type: str) -> dict[str, dict]:
    return {
        key: r
        for key, r in template.to_json()["Resources"].items()
        if r["Type"] == resource_type
    }


def test_ses_classic_receipt_rule_sns_sqs_and_no_mail_manager() -> None:
    template = synth_template()
    resources = template.to_json()["Resources"]

    # Classic SES receiving is kept; no Mail Manager (fixed monthly cost).
    assert not [r for r in resources.values() if "MailManager" in r["Type"]]
    assert not [r for r in resources.values() if r["Type"].startswith("AWS::ACMPCA")]
    template.resource_count_is("AWS::SES::ReceiptRuleSet", 1)
    template.has_resource_properties(
        "AWS::SES::ReceiptRuleSet", {"RuleSetName": "campps-qa-inbound"}
    )

    (topic_id,) = _resource_ids(template, "AWS::SNS::Topic")
    (rule,) = _resource_ids(template, "AWS::SES::ReceiptRule").values()
    assert rule["Properties"]["Rule"]["Name"] == "qa-catch-all-to-s3"
    assert rule["Properties"]["Rule"]["Actions"] == [
        {
            "S3Action": {
                "BucketName": {
                    "Ref": next(iter(_resource_ids(template, "AWS::S3::Bucket")))
                },
                "ObjectKeyPrefix": "inbound/",
                "TopicArn": {"Ref": topic_id},
            }
        }
    ]
    (topic_policy_id, topic_policy) = next(
        iter(_resource_ids(template, "AWS::SNS::TopicPolicy").items())
    )
    assert topic_policy_id in rule["DependsOn"]
    statements = topic_policy["Properties"]["PolicyDocument"]["Statement"]
    ses_publish = next(
        s for s in statements if s.get("Sid") == "AllowSESPublishFromQaReceiptRule"
    )
    assert ses_publish["Principal"] == {"Service": "ses.amazonaws.com"}
    assert ses_publish["Action"] == "sns:Publish"
    assert (
        ses_publish["Condition"]["StringEquals"]["AWS:SourceAccount"] == "477152411873"
    )
    assert json.dumps(
        ses_publish["Condition"]["StringEquals"]["AWS:SourceArn"]
    ).endswith(
        '":ses:us-east-1:477152411873:receipt-rule-set/campps-qa-inbound:'
        'receipt-rule/qa-catch-all-to-s3"]]}'
    )
    assert any(
        s["Effect"] == "Deny"
        and s["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
        for s in statements
    )

    queues = {
        r["Properties"]["QueueName"]: (key, r["Properties"])
        for key, r in _resource_ids(template, "AWS::SQS::Queue").items()
    }
    assert set(queues) == {"campps-qa-mail-events", "campps-qa-mail-events-dlq"}
    dlq_id, dlq = queues["campps-qa-mail-events-dlq"]
    queue_id, queue = queues["campps-qa-mail-events"]
    assert queue["ReceiveMessageWaitTimeSeconds"] == 20
    assert queue["VisibilityTimeout"] == 60
    assert queue["RedrivePolicy"] == {
        "deadLetterTargetArn": {"Fn::GetAtt": [dlq_id, "Arn"]},
        "maxReceiveCount": 5,
    }
    for props in (queue, dlq):
        assert props["SqsManagedSseEnabled"] is True

    template.has_resource_properties(
        "AWS::SNS::Subscription",
        {
            "Protocol": "sqs",
            "RawMessageDelivery": True,
            "TopicArn": {"Ref": topic_id},
            "Endpoint": {"Fn::GetAtt": [queue_id, "Arn"]},
        },
    )
    queue_policies = [
        p["Properties"]
        for p in _resource_ids(template, "AWS::SQS::QueuePolicy").values()
    ]
    assert len(queue_policies) == 2
    for policy in queue_policies:
        assert any(
            s["Effect"] == "Deny"
            and s["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
            for s in policy["PolicyDocument"]["Statement"]
        )
    sns_send = [
        s
        for policy in queue_policies
        if {"Ref": queue_id} in policy["Queues"]
        for s in policy["PolicyDocument"]["Statement"]
        if s.get("Principal") == {"Service": "sns.amazonaws.com"}
    ]
    assert len(sns_send) == 1
    assert sns_send[0]["Condition"] == {
        "ArnEquals": {"aws:SourceArn": {"Ref": topic_id}}
    }


def test_mail_bucket_and_reader_keep_their_logical_ids() -> None:
    """Existing deployed resources must update in place, not be replaced."""

    resources = synth_template().to_json()["Resources"]
    # Every resource ID of the stack as synthesized from main at 5b8a746.
    before = {
        "QaMailBucket986EFA7F",
        "QaMailBucketPolicyE6B6FD6E",
        "QaMailDomainIdentity55020D94",
        "QaMailReader4C8166AB",
        "QaMailReaderFunctionUrlE81E727A",
        "QaMailReaderLogsC9FC8FF0",
        "QaMailReaderRoleC694E9FF",
        "QaMailReaderRoleDefaultPolicy6FCE4664",
        "QaMailRuleSetE5162B60",
        "QaMailRuleSetQaCatchAllToS36770A2D4",
    }
    assert before <= set(resources), before - set(resources)


def test_sso_shared_constants_are_pinned() -> None:
    """deploy-infrastructure.yml ignores this stack's file, but sso_stack.py
    imports these four values. Changing one also needs a manual foundation
    deploy (Deploy Infrastructure, workflow_dispatch) of InfiquetraSSOStack.
    """

    tree = ast.parse((ROOT / "infiquetra_aws_infra/sso_stack.py").read_text())
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "campps_qa_mail_stack"
        for alias in node.names
    }
    pinned = {
        "QA_MAIL_ACCOUNT_ID": "477152411873",
        "QA_MAIL_BUCKET_NAME": "infiquetra-campps-qa-mail-477152411873",
        "QA_MAIL_READER_FUNCTION_NAME": "campps-qa-mail-reader",
        "QA_MAIL_REGION": "us-east-1",
    }
    assert imported == set(pinned)
    for name, value in pinned.items():
        assert getattr(campps_qa_mail_stack, name) == value, name
