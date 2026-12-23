"""Home-lab public DNS access for Route 53 DDNS and ACME automation.

Two kinds of principal can write the webhook records:

* the legacy IAM users, whose access keys are created by hand and kept in the
  home-lab Ansible vault; and
* two IAM Roles Anywhere roles for the redis-bus edge host, one per service,
  each pinned to one certificate CN in OU ``homelab-edge``.

The Roles Anywhere resources exist only when ``TrustAnchorCertificateBundle``
is supplied. A deployment without it creates no trust anchor and no role.
"""

from typing import Any

from aws_cdk import (
    CfnCondition,
    CfnOutput,
    CfnParameter,
    CfnResource,
    Duration,
    Fn,
    Stack,
)
from aws_cdk import aws_iam as iam
from aws_cdk import aws_rolesanywhere as rolesanywhere
from constructs import Construct

OLYMPUS_HOSTED_ZONE_ID = "Z0074496WS5CEFE97RIR"
DDNS_USER_NAME = "home-lab-route53-ddns"
CERTBOT_USER_NAME = "letsencrypt-route53"
RECORD_NAMES_CONDITION_KEY = "route53:ChangeResourceRecordSetsNormalizedRecordNames"

PUBLIC_WEBHOOK_RECORD = "webhooks.infiquetra.com"
PUBLIC_WEBHOOK_ACME_RECORD = f"_acme-challenge.{PUBLIC_WEBHOOK_RECORD}"
LEGACY_OLYMPUS_RECORDS = (
    "webhook.olympus.infiquetra.com",
    "olympus.infiquetra.com",
)

TRUST_ANCHOR_NAME = "homelab-edge-step-ca"
PROFILE_NAME = "homelab-edge"
DDNS_ROLE_NAME = "HomeLabRoute53DdnsRolesAnywhereRole"
CERTBOT_ROLE_NAME = "HomeLabWebhookCertbotRolesAnywhereRole"
DDNS_SUBJECT_CN = "ddns.redis-bus.infiquetra.com"
CERTBOT_SUBJECT_CN = "acme.redis-bus.infiquetra.com"
EDGE_SUBJECT_OU = "homelab-edge"
SESSION_DURATION_SECONDS = 3600

ROLES_ANYWHERE_PRINCIPAL = "rolesanywhere.amazonaws.com"
SUBJECT_CN_KEY = "aws:PrincipalTag/x509Subject/CN"
SUBJECT_OU_KEY = "aws:PrincipalTag/x509Subject/OU"

# Empty, or public PEM certificate blocks and nothing else, so a private key
# cannot be pasted in. CloudFormation matches the whole value.
OPTIONAL_PEM_BUNDLE_PATTERN = (
    r"^(-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+"
    r"-----END CERTIFICATE-----\s*)*$"
)
PEM_BUNDLE_MAX_LENGTH = 4096  # CloudFormation parameter value limit


def _record_conditions(values: dict[str, list[str]]) -> dict[str, dict[str, Any]]:
    """Allow only the listed values, on a request that carries every key.

    ``ForAllValues`` is also true when the key is absent from the request, so
    each key has a matching ``Null: false``.
    """

    return {
        "ForAllValues:StringEquals": values,
        "Null": dict.fromkeys(values, "false"),
    }


class HomeLabDnsStack(Stack):
    """Least-privilege IAM for home-lab Route 53 dynamic DNS updates."""

    def __init__(self, scope: Construct, construct_id: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)

        public_hosted_zone_id = CfnParameter(
            self,
            "PublicHostedZoneId",
            type="String",
            description=(
                "Hosted zone ID for infiquetra.com. Used only in the IAM "
                "policy resource ARN; the live A record value is owned by "
                "the home-lab DDNS updater."
            ),
        )

        ddns_user = iam.User(
            self,
            "HomeLabRoute53DdnsUser",
            user_name=DDNS_USER_NAME,
        )

        public_zone_arn = self._hosted_zone_arn(public_hosted_zone_id.value_as_string)
        olympus_zone_arn = self._hosted_zone_arn(OLYMPUS_HOSTED_ZONE_ID)

        ddns_user.attach_inline_policy(
            iam.Policy(
                self,
                "HomeLabRoute53DdnsPolicy",
                policy_name="home-lab-route53-ddns",
                statements=[
                    iam.PolicyStatement(
                        actions=["route53:ListResourceRecordSets"],
                        resources=[public_zone_arn, olympus_zone_arn],
                    ),
                    self._get_change_statement(),
                    self._change_record_statement(
                        zone_arn=public_zone_arn,
                        record_names=(PUBLIC_WEBHOOK_RECORD,),
                    ),
                    self._change_record_statement(
                        zone_arn=olympus_zone_arn,
                        record_names=LEGACY_OLYMPUS_RECORDS,
                    ),
                ],
            )
        )

        iam.CfnPolicy(
            self,
            "HomeLabWebhookCertbotRoute53Policy",
            policy_name="home-lab-webhook-certbot-route53",
            users=[CERTBOT_USER_NAME],
            policy_document={
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "route53:ChangeResourceRecordSets",
                        "Resource": public_zone_arn,
                        "Condition": _record_conditions(
                            {
                                "route53:ChangeResourceRecordSetsRecordTypes": ["TXT"],
                                RECORD_NAMES_CONDITION_KEY: [
                                    PUBLIC_WEBHOOK_ACME_RECORD
                                ],
                            }
                        ),
                    }
                ],
            },
        )

        CfnOutput(
            self,
            "HomeLabRoute53DdnsUserName",
            value=ddns_user.user_name,
            description=(
                "IAM user for home-lab Route 53 DDNS. Create access keys "
                "manually and store them in the home-lab Ansible vault."
            ),
        )
        CfnOutput(
            self,
            "HomeLabRoute53DdnsPublicRecord",
            value=PUBLIC_WEBHOOK_RECORD,
            description="Primary public webhook ingress record updated by DDNS.",
        )

        self._create_edge_roles(public_zone_arn)

    def _create_edge_roles(self, public_zone_arn: str) -> None:
        """Roles Anywhere trust and one role per redis-bus edge service."""

        certificate_bundle = CfnParameter(
            self,
            "TrustAnchorCertificateBundle",
            type="String",
            default="",
            description=(
                "Home Lab step-ca root (and intermediate) certificates, PEM. "
                "Public certificates only; never a private key. Empty creates "
                "no Roles Anywhere resources."
            ),
            allowed_pattern=OPTIONAL_PEM_BUNDLE_PATTERN,
            max_length=PEM_BUNDLE_MAX_LENGTH,
            constraint_description="must be empty or PEM CERTIFICATE blocks",
        )
        provided = CfnCondition(
            self,
            "TrustAnchorCertificateBundleProvided",
            expression=Fn.condition_not(
                Fn.condition_equals(certificate_bundle.value_as_string, "")
            ),
        )

        # Every resource created under this scope gets the condition below.
        edge = Construct(self, "EdgeRolesAnywhere")
        trust_anchor = rolesanywhere.CfnTrustAnchor(
            edge,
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
        ddns_role = self._edge_role(
            edge,
            "DdnsRole",
            role_name=DDNS_ROLE_NAME,
            description="Home-lab DDNS: upsert the public webhook A record only",
            subject_cn=DDNS_SUBJECT_CN,
            trust_anchor_arn=trust_anchor.attr_trust_anchor_arn,
            statements=[
                iam.PolicyStatement(
                    actions=["route53:ListResourceRecordSets"],
                    resources=[public_zone_arn],
                ),
                self._get_change_statement(),
                self._change_record_statement(
                    zone_arn=public_zone_arn,
                    record_names=(PUBLIC_WEBHOOK_RECORD,),
                ),
            ],
        )
        certbot_role = self._edge_role(
            edge,
            "CertbotRole",
            role_name=CERTBOT_ROLE_NAME,
            description="Home-lab certbot: webhook ACME DNS-01 TXT record only",
            subject_cn=CERTBOT_SUBJECT_CN,
            trust_anchor_arn=trust_anchor.attr_trust_anchor_arn,
            statements=[
                # ListHostedZones has no resource-level permissions.
                iam.PolicyStatement(
                    actions=["route53:ListHostedZones"],
                    resources=["*"],
                ),
                self._get_change_statement(),
                iam.PolicyStatement(
                    actions=["route53:ChangeResourceRecordSets"],
                    resources=[public_zone_arn],
                    conditions=_record_conditions(
                        {
                            "route53:ChangeResourceRecordSetsActions": [
                                "UPSERT",
                                "DELETE",
                            ],
                            "route53:ChangeResourceRecordSetsRecordTypes": ["TXT"],
                            RECORD_NAMES_CONDITION_KEY: [PUBLIC_WEBHOOK_ACME_RECORD],
                        }
                    ),
                ),
            ],
        )
        profile = rolesanywhere.CfnProfile(
            edge,
            "Profile",
            name=PROFILE_NAME,
            enabled=True,
            duration_seconds=SESSION_DURATION_SECONDS,
            require_instance_properties=False,
            role_arns=[ddns_role.role_arn, certbot_role.role_arn],
        )
        for child in edge.node.find_all():
            if isinstance(child, CfnResource):
                child.cfn_options.condition = provided

        for output_name, value in (
            ("TrustAnchorArn", trust_anchor.attr_trust_anchor_arn),
            ("ProfileArn", profile.attr_profile_arn),
            ("HomeLabRoute53DdnsRolesAnywhereRoleArn", ddns_role.role_arn),
            ("HomeLabWebhookCertbotRolesAnywhereRoleArn", certbot_role.role_arn),
        ):
            CfnOutput(self, output_name, value=value, condition=provided)

    def _edge_role(
        self,
        scope: Construct,
        construct_id: str,
        *,
        role_name: str,
        description: str,
        subject_cn: str,
        trust_anchor_arn: str,
        statements: list[iam.PolicyStatement],
    ) -> iam.Role:
        conditions = {
            "ArnEquals": {"aws:SourceArn": trust_anchor_arn},
            "StringEquals": {
                SUBJECT_CN_KEY: subject_cn,
                SUBJECT_OU_KEY: EDGE_SUBJECT_OU,
            },
        }
        principal = iam.ServicePrincipal(ROLES_ANYWHERE_PRINCIPAL)
        role = iam.Role(
            scope,
            construct_id,
            role_name=role_name,
            description=description,
            assumed_by=principal.with_conditions(conditions).with_session_tags(),
            max_session_duration=Duration.seconds(SESSION_DURATION_SECONDS),
        )
        trust = role.assume_role_policy
        if trust is None:
            raise RuntimeError(f"{role_name} has no trust policy")
        trust.add_statements(
            iam.PolicyStatement(
                actions=["sts:SetSourceIdentity"],
                principals=[principal],
                conditions=conditions,
            )
        )
        for statement in statements:
            role.add_to_policy(statement)
        return role

    def _get_change_statement(self) -> iam.PolicyStatement:
        return iam.PolicyStatement(
            actions=["route53:GetChange"],
            resources=[f"arn:{self.partition}:route53:::change/*"],
        )

    def _hosted_zone_arn(self, hosted_zone_id: str) -> str:
        return f"arn:{self.partition}:route53:::hostedzone/{hosted_zone_id}"

    def _change_record_statement(
        self,
        *,
        zone_arn: str,
        record_names: tuple[str, ...],
    ) -> iam.PolicyStatement:
        return iam.PolicyStatement(
            actions=["route53:ChangeResourceRecordSets"],
            resources=[zone_arn],
            conditions=_record_conditions(
                {
                    "route53:ChangeResourceRecordSetsActions": ["UPSERT"],
                    "route53:ChangeResourceRecordSetsRecordTypes": ["A"],
                    RECORD_NAMES_CONDITION_KEY: list(record_names),
                }
            ),
        )
