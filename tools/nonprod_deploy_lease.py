"""Hold a deploy lease on nonprod CloudFormation stacks while a command runs.

Workstations share two nonprod accounts, so two deployments could collide on one
stack. This tool reserves every target stack in DynamoDB, proves each one idle,
runs the command, and keeps the lease alive until the command ends. AWS_CONFIG_FILE
and AWS_PROFILE select the credentials:

    python tools/nonprod_deploy_lease.py \\
        --certificate workstation-nonprod-deploy.crt \\
        --account 477152411873 --stack CamppsSampleStack -- \\
        npx cdk deploy --method=direct --exclusively CamppsSampleStack

Every acquisition goes CHECKING, idle probe, ACTIVE. A missing or expired row
proves nothing about the stack, because an interrupted deployment keeps running in
AWS after its lease is gone. If the command is stopped, or its lease is lost, the
row is released only once the stack is idle again; otherwise it stays ABORTING
until it expires, and the next holder repeats the idle probe.

The lease is advisory: it coordinates cooperating workstations. The IAM policy on
WorkstationNonprodDeployRole, not this tool, limits what a deployment can do.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import signal
import socket
import subprocess  # nosec B404
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any, Protocol

TABLE_NAME = "infiquetra-nonprod-deploy-leases"
REGION = "us-east-1"
CAMPPS_NONPROD_ACCOUNT_ID = "477152411873"
FORBIDDEN_ACCOUNT_IDS = ("050922968859", "431643435299", "645166163764")
# Families and protected stacks match the NonprodTarget definitions in
# workstation_nonprod_rolesanywhere_stack.py; tests keep the two equal. The
# protected lists also name the workstation access stack of each account.
CAMPPS_FAMILIES: tuple[str, ...] = ("Campps", "CAMPPS", "campps-")
CALIBER_FAMILIES: tuple[str, ...] = ("Caliber", "caliber-")
CAMPPS_PROTECTED_STACKS: tuple[str, ...] = (
    "CamppsNonprodWorkstationRolesAnywhereStack",
    "CamppsNonProdDeployRolesStack",
    "CamppsQaMailStack",
    "campps-platform-nonprod-iam-baseline",
    "campps-platform-nonprod-codeartifact",
    "campps-platform-nonprod-observability",
    "campps-platform-nonprod-api-gateway-account",
)
CALIBER_PROTECTED_STACKS: tuple[str, ...] = (
    "CaliberNonprodWorkstationRolesAnywhereStack",
)
STACK_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,127}")

LEASE_SECONDS = 900
HEARTBEAT_SECONDS = 120
POLL_SECONDS = 0.5
TERMINATE_GRACE_SECONDS = 20.0

CHECKING, ACTIVE, ABORTING = "CHECKING", "ACTIVE", "ABORTING"
STACK_NOT_FOUND = "StackNotFound"
IDLE_STATUSES = frozenset(
    {
        "CREATE_COMPLETE",
        "UPDATE_COMPLETE",
        "UPDATE_ROLLBACK_COMPLETE",
        "ROLLBACK_COMPLETE",
        "IMPORT_COMPLETE",
        STACK_NOT_FOUND,
    }
)

EXIT_BAD_TARGET = 64
EXIT_REFUSED = 69
EXIT_LEASE_LOST = 70
EXIT_CONTENTION = 75
EXIT_CANNOT_RUN = 127


class LeaseError(Exception):
    """Refusal to run, with the exit code that reports it."""

    exit_code = EXIT_REFUSED


class TargetError(LeaseError):
    exit_code = EXIT_BAD_TARGET


class ContentionError(LeaseError):
    exit_code = EXIT_CONTENTION


class LeaseLostError(LeaseError):
    exit_code = EXIT_LEASE_LOST


# Targets ---------------------------------------------------------------------


@dataclass(frozen=True, order=True)
class StackTarget:
    account: str
    region: str
    stack: str

    @property
    def key(self) -> str:
        return f"{self.account}:{self.region}:{self.stack}"


def resolve_targets(
    account: str, region: str, stacks: Sequence[str], expected_caliber: str | None
) -> list[StackTarget]:
    """Canonical targets in lock order; refuse a stack outside its own account."""

    if region != REGION:
        raise TargetError(f"nonprod stacks deploy to {REGION}, not {region!r}")
    if not re.fullmatch(r"[0-9]{12}", account) or account in FORBIDDEN_ACCOUNT_IDS:
        raise TargetError(f"{account!r} is not a nonprod account")
    if account == CAMPPS_NONPROD_ACCOUNT_ID:
        families, protected = CAMPPS_FAMILIES, CAMPPS_PROTECTED_STACKS
    elif account == expected_caliber:
        families, protected = CALIBER_FAMILIES, CALIBER_PROTECTED_STACKS
    else:
        raise TargetError(
            f"{account} is neither campps-nonprod nor "
            "EXPECTED_CALIBER_NONPROD_ACCOUNT_ID"
        )
    if not stacks:
        raise TargetError("name at least one stack")
    for stack in stacks:
        if not STACK_NAME_RE.fullmatch(stack) or not stack.startswith(families):
            raise TargetError(f"stack {stack!r} does not belong to account {account}")
        if stack in protected:
            raise TargetError(f"stack {stack!r} is deployed by an administrator only")
    # One global order, so two overlapping deployments cannot deadlock.
    return sorted({StackTarget(account, region, stack) for stack in stacks})


def check_command_targets(
    command: Sequence[str], targets: Sequence[StackTarget]
) -> None:
    """Refuse a command that would touch stacks other than the leased ones."""

    if not command:
        raise TargetError("no deploy command given after --")
    leased = {target.stack for target in targets}
    words = [
        part for word in command for part in (word, word.partition("=")[2]) if part
    ]
    named = {
        word
        for word in words
        if STACK_NAME_RE.fullmatch(word)
        and word.startswith(CAMPPS_FAMILIES + CALIBER_FAMILIES)
    }
    if named != leased:
        raise TargetError(
            f"command names stacks {sorted(named)}, lease covers {sorted(leased)}"
        )
    if "--all" in command or any("*" in word for word in command):
        raise TargetError("--all and wildcards can deploy stacks without a lease")
    if any(word.split("=")[0] == "--profile" for word in command):
        raise TargetError("set AWS_PROFILE instead of --profile, so the lease agrees")
    for index, word in enumerate(command):
        option, _, value = word.partition("=")
        if option == "--region":
            value = value or next(iter(command[index + 1 : index + 2]), "")
            if value != targets[0].region:
                raise TargetError(f"command region {value!r} is not the leased region")
    is_cdk = any(
        Path(word).name in ("cdk", "aws-cdk", "locked_cdk.py") for word in command
    )
    if is_cdk and not {"--exclusively", "-e"} & set(command):
        raise TargetError("cdk needs --exclusively, or it also deploys dependencies")


# AWS adapters ------------------------------------------------------------------


def _error_code(error: Exception) -> str:
    response = getattr(error, "response", None) or {}
    return str(response.get("Error", {}).get("Code", ""))


def _error_message(error: Exception) -> str:
    response = getattr(error, "response", None) or {}
    return str(response.get("Error", {}).get("Message", ""))


@dataclass(frozen=True)
class Holder:
    lease_id: str
    cn: str
    status: str
    expires_at: int

    @classmethod
    def from_item(cls, item: Mapping[str, Any]) -> Holder:
        def text(name: str) -> str:
            return str(item.get(name, {}).get("S", "unknown"))

        expires = str(item.get("expires_at_epoch", {}).get("N", "0"))
        return cls(
            lease_id=text("lease_id"),
            cn=text("holder_cn"),
            status=text("status"),
            expires_at=int(expires),
        )

    def describe(self) -> str:
        expiry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.expires_at))
        return f"{self.status} lease held by {self.cn}, expires {expiry}"


class LeaseStore:
    """Conditional writes on the lease table. Only the row's owner changes it."""

    def __init__(self, dynamodb: Any, now: Callable[[], float]) -> None:
        self._dynamodb = dynamodb
        self._now = now

    def reserve(self, target: StackTarget, lease_id: str, holder_cn: str) -> None:
        """Write CHECKING if the row is absent or expired."""

        now = int(self._now())
        try:
            self._dynamodb.put_item(
                TableName=TABLE_NAME,
                Item={
                    "stack_key": {"S": target.key},
                    "lease_id": {"S": lease_id},
                    "holder_cn": {"S": holder_cn},
                    "status": {"S": CHECKING},
                    "expires_at_epoch": {"N": str(now + LEASE_SECONDS)},
                },
                ConditionExpression=(
                    "attribute_not_exists(stack_key) OR expires_at_epoch < :now"
                ),
                ExpressionAttributeValues={":now": {"N": str(now)}},
            )
        except Exception as error:
            if _error_code(error) != "ConditionalCheckFailedException":
                raise
            holder = self.holder(target)
            # A retried request can find the row its first attempt wrote.
            if holder is not None and holder.lease_id == lease_id:
                return
            detail = holder.describe() if holder else "lease changed hands; retry"
            raise ContentionError(f"{target.key}: {detail}") from error

    def holder(self, target: StackTarget) -> Holder | None:
        item = self._dynamodb.get_item(
            TableName=TABLE_NAME,
            Key={"stack_key": {"S": target.key}},
            ConsistentRead=True,
        ).get("Item")
        return Holder.from_item(item) if item else None

    def set_status(self, target: StackTarget, lease_id: str, status: str) -> bool:
        """Set the status and extend the lease; False if it is no longer ours."""

        expires = int(self._now()) + LEASE_SECONDS
        return self._if_mine(
            self._dynamodb.update_item,
            target,
            lease_id,
            {":status": {"S": status}, ":expires": {"N": str(expires)}},
            UpdateExpression="SET #status = :status, expires_at_epoch = :expires",
            ExpressionAttributeNames={"#status": "status"},
        )

    def release(self, target: StackTarget, lease_id: str) -> bool:
        return self._if_mine(self._dynamodb.delete_item, target, lease_id, {})

    def _if_mine(
        self,
        operation: Callable[..., Any],
        target: StackTarget,
        lease_id: str,
        values: Mapping[str, Any],
        **arguments: Any,
    ) -> bool:
        try:
            operation(
                TableName=TABLE_NAME,
                Key={"stack_key": {"S": target.key}},
                ConditionExpression="lease_id = :mine",
                ExpressionAttributeValues={":mine": {"S": lease_id}, **values},
                **arguments,
            )
        except Exception as error:
            if _error_code(error) == "ConditionalCheckFailedException":
                return False
            raise
        return True


def stack_status(cloudformation: Any, target: StackTarget) -> str:
    """The stack's status, or StackNotFound only when AWS says exactly that.

    CloudFormation reports a missing stack as a generic ValidationError, the same
    code it uses for malformed requests, so the message must name this stack.
    """

    try:
        stacks = cloudformation.describe_stacks(StackName=target.stack)["Stacks"]
    except Exception as error:
        missing = f"Stack with id {target.stack} does not exist"
        if _error_code(error) == "ValidationError" and _error_message(error) == missing:
            return STACK_NOT_FOUND
        raise
    if len(stacks) != 1:
        raise LeaseError(f"{target.key}: expected one stack, got {len(stacks)}")
    arn = (
        f"arn:aws:cloudformation:{target.region}:{target.account}:stack/{target.stack}/"
    )
    if not str(stacks[0]["StackId"]).startswith(arn):
        raise TargetError(f"{target.key}: credentials reach {stacks[0]['StackId']}")
    return str(stacks[0]["StackStatus"])


# Deploy command ------------------------------------------------------------------


class Child(Protocol):
    def wait(self, timeout: float) -> int | None:
        """The exit code, or None if the command is still running."""

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


class ProcessGroup:
    """The command in a session of its own, so its helpers stop with it."""

    def __init__(self, command: Sequence[str], env: Mapping[str, str]) -> None:
        self._process = subprocess.Popen(  # nosec B603
            list(command), env=dict(env), start_new_session=True
        )

    def wait(self, timeout: float) -> int | None:
        try:
            return self._process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self) -> None:
        self._signal(signal.SIGTERM)

    def kill(self) -> None:
        self._signal(signal.SIGKILL)

    def _signal(self, signum: signal.Signals) -> None:
        # The group's id is the child's PID: start_new_session made it the leader.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self._process.pid, signum)


@dataclass
class Interruption:
    """The first stop signal received; later ones change nothing."""

    signum: int | None = None

    def __call__(self, signum: int, _frame: FrameType | None) -> None:
        if self.signum is None:
            self.signum = signum

    @contextlib.contextmanager
    def installed(self) -> Iterator[None]:
        signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        previous = {signum: signal.signal(signum, self) for signum in signals}
        try:
            yield
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)


# Lease lifecycle -------------------------------------------------------------------


@dataclass
class DeployLease:
    """Reserve, prove idle, run, and release a fixed set of stacks."""

    store: LeaseStore
    stack_idle_checker: Callable[[StackTarget], str]
    launch: Callable[[Sequence[str]], Child]
    now: Callable[[], float]
    targets: Sequence[StackTarget]
    holder_cn: str
    lease_id: str
    interruption: Interruption
    report: Callable[[str], None]

    def run(self, command: Sequence[str]) -> int:
        self._acquire()
        try:
            child = self.launch(command)
        except OSError as error:
            self._release_if_idle()
            self.report(f"cannot run {command[0]}: {error}")
            return EXIT_CANNOT_RUN
        try:
            exit_code = self._supervise(child)
        except BaseException:
            self._stop(child)
            self._release_if_idle()
            raise
        self._release_if_idle()
        return exit_code

    def _acquire(self) -> None:
        reserved: list[StackTarget] = []
        try:
            for target in self.targets:
                # Listed first: a write whose reply was lost may still have landed.
                reserved.append(target)
                self.store.reserve(target, self.lease_id, self.holder_cn)
            for target in self.targets:
                status = self.stack_idle_checker(target)
                if status not in IDLE_STATUSES:
                    raise LeaseError(f"{target.key}: stack is {status}, not idle")
            for target in self.targets:
                self._refuse_if_interrupted()
                if not self.store.set_status(target, self.lease_id, ACTIVE):
                    raise LeaseLostError(f"{target.key}: lease lost during the check")
            self._refuse_if_interrupted()
        except BaseException as error:
            # Nothing was launched, so the rows can go whatever the stacks do.
            for target in reserved:
                self._try(target, "release", self.store.release)
            if isinstance(error, LeaseError) or not isinstance(error, Exception):
                raise
            raise LeaseError(f"lease check failed: {_summary(error)}") from error

    def _refuse_if_interrupted(self) -> None:
        if self.interruption.signum is not None:
            error = LeaseError("interrupted before the command started")
            error.exit_code = 128 + self.interruption.signum
            raise error

    def _supervise(self, child: Child) -> int:
        """Wait for the command, renewing the lease; stop it if the lease goes."""

        renewed_at = self.now()
        next_attempt = renewed_at + HEARTBEAT_SECONDS
        while True:
            exit_code = child.wait(POLL_SECONDS)
            if exit_code is not None:
                return exit_code if exit_code >= 0 else 128 - exit_code
            if self.interruption.signum is not None:
                self.report("interrupted; stopping the deploy command")
                self._stop(child)
                return 128 + self.interruption.signum
            if self.now() < next_attempt:
                continue
            attempted_at = self.now()
            if self._renew():
                renewed_at = attempted_at
            # An unreachable store is retried while the rows are certainly still
            # ours, leaving time to stop the command before they expire.
            elif self.now() - renewed_at > LEASE_SECONDS - 2 * HEARTBEAT_SECONDS:
                raise LeaseLostError("lease could not be renewed; command stopped")
            next_attempt = attempted_at + HEARTBEAT_SECONDS

    def _renew(self) -> bool:
        """True if renewed, False if the store failed; raise if the lease is gone."""

        for target in self.targets:
            try:
                mine = self.store.set_status(target, self.lease_id, ACTIVE)
            except Exception as error:
                self.report(f"{target.key}: renewal failed: {_summary(error)}")
                return False
            if not mine:
                raise LeaseLostError(f"{target.key}: lease lost; command stopped")
        return True

    def _stop(self, child: Child) -> None:
        child.terminate()
        child.wait(TERMINATE_GRACE_SECONDS)
        # Also reaches helpers that outlived a command which did exit.
        child.kill()
        child.wait(TERMINATE_GRACE_SECONDS)

    def _release_if_idle(self) -> None:
        """Release each stack proven idle; leave the others marked ABORTING."""

        for target in self.targets:
            try:
                status = self.stack_idle_checker(target)
            except Exception as error:
                status = f"unknown ({_summary(error)})"
            if status in IDLE_STATUSES:
                self._try(target, "release", self.store.release)
                continue
            self.report(f"{target.key}: stack is {status}; lease left {ABORTING}")
            self._try(
                target,
                "abort",
                lambda row, mine: self.store.set_status(row, mine, ABORTING),
            )

    def _try(
        self, target: StackTarget, what: str, change: Callable[[StackTarget, str], bool]
    ) -> None:
        """Best effort: a row that cannot be changed expires, then is re-checked."""

        try:
            change(target, self.lease_id)
        except Exception as error:
            self.report(f"{target.key}: {what} failed: {_summary(error)}")


def _summary(error: Exception) -> str:
    return _error_code(error) or str(error) or type(error).__name__


# Command line ------------------------------------------------------------------------


def certificate_cn(certificate: Path) -> str:
    """The subject CN of this host's deploy certificate."""

    result = subprocess.run(  # nosec B603 B607
        [
            "openssl",
            "x509",
            "-in",
            str(certificate),
            "-noout",
            "-subject",
            "-nameopt",
            "RFC2253",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    match = re.search(r"(?:^subject=\s*|,)CN=([A-Za-z0-9.-]+)", result.stdout)
    if result.returncode or match is None:
        raise LeaseError(f"cannot read a subject CN from {certificate}")
    return match.group(1)


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", default=REGION)
    parser.add_argument("--stack", action="append", required=True, dest="stacks")
    parser.add_argument(
        "--certificate",
        type=Path,
        required=True,
        help="this host's public deploy certificate; its CN names the lease holder",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    if options.command[:1] == ["--"]:
        options.command = options.command[1:]
    return options


def main(argv: Sequence[str] | None = None) -> int:
    options = _parse(sys.argv[1:] if argv is None else argv)

    def report(message: str) -> None:
        print(f"nonprod-deploy-lease: {message}", file=sys.stderr)

    interruption = Interruption()
    with interruption.installed():
        try:
            targets = resolve_targets(
                options.account,
                options.region,
                options.stacks,
                os.environ.get("EXPECTED_CALIBER_NONPROD_ACCOUNT_ID"),
            )
            check_command_targets(options.command, targets)
            holder_cn = certificate_cn(options.certificate)

            import boto3
            from botocore.config import Config

            # Short timeouts: a renewal must not hang for the life of the lease.
            session = boto3.Session(region_name=options.region)
            config = Config(
                connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 3}
            )
            caller = session.client("sts", config=config).get_caller_identity()
            if caller["Account"] != options.account:
                raise TargetError(
                    f"credentials are for {caller['Account']}, not {options.account}"
                )
            cloudformation = session.client("cloudformation", config=config)
            environment = {
                **os.environ,
                "AWS_REGION": options.region,
                "AWS_DEFAULT_REGION": options.region,
            }
            lease = DeployLease(
                store=LeaseStore(session.client("dynamodb", config=config), time.time),
                stack_idle_checker=lambda target: stack_status(cloudformation, target),
                launch=lambda command: ProcessGroup(command, environment),
                now=time.time,
                targets=targets,
                holder_cn=holder_cn,
                lease_id=f"{holder_cn}:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}",
                interruption=interruption,
                report=report,
            )
            return lease.run(options.command)
        except LeaseError as error:
            report(str(error))
            return error.exit_code
        except Exception as error:
            report(f"refused: {_summary(error)}")
            return EXIT_REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
