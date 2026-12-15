#!/usr/bin/env python3
"""CDK app for team-hermod QA access to CAMPPS nonprod (477152411873 only).

CamppsQaMailStack: SES inbound catch-all for qa.infiquetra.com, the mail reader,
and the campps-qa-mail-events arrival queue.
HermodQaNonprodStack: IAM Roles Anywhere trust for the QA hosts, the verifier
and Cognito seeder roles, and the QA evidence bucket.

Both stacks refuse to synthesize for any other account or region. Neither is
part of deploy-infrastructure.yml (management account only), which ignores
this app's files; deploy manually from a reviewed commit:
    cdk -a "python3 app_campps_qa_mail.py" diff --profile campps-nonprod
    cdk -a "python3 app_campps_qa_mail.py" deploy CamppsQaMailStack \
        --profile campps-nonprod
    cdk -a "python3 app_campps_qa_mail.py" deploy HermodQaNonprodStack \
        --profile campps-nonprod \
        --parameters "TrustAnchorCertificateBundle=$(cat step-ca-root.pem)"
"""

from aws_cdk import App, Environment
from dotenv import load_dotenv

from infiquetra_aws_infra.campps_qa_mail_stack import (
    QA_MAIL_ACCOUNT_ID,
    QA_MAIL_REGION,
    CamppsQaMailStack,
)
from infiquetra_aws_infra.hermod_qa_nonprod_stack import HermodQaNonprodStack

load_dotenv()

app = App()
nonprod = Environment(account=QA_MAIL_ACCOUNT_ID, region=QA_MAIL_REGION)

CamppsQaMailStack(
    app,
    "CamppsQaMailStack",
    env=nonprod,
    description="SES inbound catch-all for qa.infiquetra.com QA test mail (nonprod)",
)
HermodQaNonprodStack(
    app,
    "HermodQaNonprodStack",
    env=nonprod,
    description="team-hermod QA Roles Anywhere access and evidence vault (nonprod)",
)

app.synth()
