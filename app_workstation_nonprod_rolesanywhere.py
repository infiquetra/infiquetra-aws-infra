#!/usr/bin/env python3
"""CDK app for workstation access to campps-nonprod and caliber-nonprod.

Creates one stack per account: Roles Anywhere trust, the workstation read and
deploy roles, the CloudFormation execution role and its permissions boundary,
and the deploy lease table. The Caliber stack also holds the QA verifier role.

Synthesis needs the Caliber account ID twice, from two independent sources:
CALIBER_NONPROD_ACCOUNT_ID, and EXPECTED_CALIBER_NONPROD_ACCOUNT_ID copied from
the CaliberNonProdAccountId output of InfiquetraOrganizationStack. This app reads
no .env file, so a value from a parent directory cannot select an account.

deploy-infrastructure.yml (management account only) ignores this app's files.
An administrator deploys it manually from a reviewed commit:
    cdk -a "python3 app_workstation_nonprod_rolesanywhere.py" deploy \
        CamppsNonprodWorkstationRolesAnywhereStack --profile campps-nonprod \
        --parameters "TrustAnchorCertificateBundle=$(cat step-ca-root.pem)"
"""

import os
from collections.abc import Mapping

from aws_cdk import App, Environment

from infiquetra_aws_infra.workstation_nonprod_rolesanywhere_stack import (
    CALIBER_NONPROD,
    CAMPPS_NONPROD,
    CAMPPS_NONPROD_ACCOUNT_ID,
    NONPROD_REGION,
    WorkstationNonprodRolesAnywhereStack,
    bind_caliber_account,
)


def add_stacks(app: App, environ: Mapping[str, str]) -> None:
    caliber_account = bind_caliber_account(
        environ.get("CALIBER_NONPROD_ACCOUNT_ID"),
        environ.get("EXPECTED_CALIBER_NONPROD_ACCOUNT_ID"),
    )
    for stack_name, target, account in (
        (
            "CamppsNonprodWorkstationRolesAnywhereStack",
            CAMPPS_NONPROD,
            CAMPPS_NONPROD_ACCOUNT_ID,
        ),
        (
            "CaliberNonprodWorkstationRolesAnywhereStack",
            CALIBER_NONPROD,
            caliber_account,
        ),
    ):
        WorkstationNonprodRolesAnywhereStack(
            app,
            stack_name,
            target=target,
            expected_account_id=account,
            env=Environment(account=account, region=NONPROD_REGION),
            description=f"Workstation Roles Anywhere access to {target.name}",
        )


if __name__ == "__main__":
    app = App()
    add_stacks(app, os.environ)
    app.synth()
