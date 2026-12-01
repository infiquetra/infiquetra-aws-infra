"""Verify that the approved CAMPPS template has reached the selected workload."""

import os
from pathlib import Path
from typing import Any

import boto3

from tools.nonprod_deploy_roles_ci import (
    GuardError,
    _document,
    _template_equal,
    preserve_deployed_cdk_metadata,
)


def verify_stack(cfn: Any, account: str, stack: str, template: str) -> None:
    prefix = f"arn:aws:cloudformation:us-east-1:{account}:stack/{stack}/"
    [deployed] = cfn.describe_stacks(StackName=stack)["Stacks"]
    if not deployed["StackId"].startswith(prefix) or deployed["StackStatus"] not in {
        "CREATE_COMPLETE",
        "UPDATE_COMPLETE",
        "UPDATE_ROLLBACK_COMPLETE",
    }:
        raise GuardError(f"{stack} did not resolve to a stable target stack")
    live = _document(
        cfn.get_template(StackName=deployed["StackId"], TemplateStage="Original")[
            "TemplateBody"
        ]
    )
    expected = _document(template)
    if not _template_equal(live, expected) and not _template_equal(
        live, preserve_deployed_cdk_metadata(live, expected)
    ):
        raise GuardError(
            f"{stack} differs from this revision. Review the workload change set, "
            "apply it with operator approval, then dispatch a fresh promotion check."
        )


if __name__ == "__main__":
    stack = os.environ["STACK"]
    verify_stack(
        boto3.client("cloudformation", region_name="us-east-1"),
        os.environ["ACCOUNT"],
        stack,
        Path(f"cdk.out/{stack}.template.json").read_text(),
    )
    print(f"{stack} matches the approved revision {os.environ['GITHUB_SHA']}")
