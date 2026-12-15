"""Unit tests for the QA Cognito seeder Lambda handler (no AWS calls)."""

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

_HANDLER_PATH = (
    Path(__file__).resolve().parents[2]
    / "infiquetra_aws_infra"
    / "lambda_src"
    / "qa_cognito_seeder"
    / "handler.py"
)
_spec = importlib.util.spec_from_file_location(
    "qa_cognito_seeder_handler", _HANDLER_PATH
)
assert _spec is not None and _spec.loader is not None
handler: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(handler)

POOL = "us-east-1_AbC123"
EMAIL = "qa-hermes-embla-r1@qa.infiquetra.com"
SECRET = "Test-Only-Pw-9f3!"  # noqa: S105 - fake value for a fake client


class FakeCognito:
    def __init__(self, users: dict[str, str] | None = None) -> None:
        self.users = dict(users or {})  # username -> stored email attribute
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_set_password = False

    def _error(self, code: str, op: str) -> ClientError:
        return ClientError({"Error": {"Code": code, "Message": f"{op} failed"}}, op)

    def admin_create_user(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("admin_create_user", kwargs))
        if kwargs["Username"] in self.users:
            raise self._error("UsernameExistsException", "AdminCreateUser")
        self.users[kwargs["Username"]] = kwargs["UserAttributes"][0]["Value"]
        return {}

    def admin_set_user_password(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("admin_set_user_password", kwargs))
        if self.fail_set_password:
            raise self._error("InvalidPasswordException", "AdminSetUserPassword")
        return {}

    def admin_get_user(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("admin_get_user", kwargs))
        if kwargs["Username"] not in self.users:
            raise self._error("UserNotFoundException", "AdminGetUser")
        return {
            "Username": kwargs["Username"],
            "UserAttributes": [
                {"Name": "email", "Value": self.users[kwargs["Username"]]}
            ],
        }

    def admin_delete_user(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("admin_delete_user", kwargs))
        self.users.pop(kwargs["Username"], None)
        return {}

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


@pytest.fixture
def cognito(monkeypatch: pytest.MonkeyPatch) -> FakeCognito:
    fake = FakeCognito()
    monkeypatch.setattr(handler, "_cognito", fake)
    monkeypatch.setenv("APPROVED_USER_POOL_IDS", f"{POOL}, us-east-1_Other9")
    return fake


def invoke(**event: Any) -> dict[str, Any]:
    result: dict[str, Any] = handler.handler(event, None)
    return result


@pytest.mark.parametrize(
    "email",
    [
        "someone@gmail.com",
        "x@qa.infiquetra.com.evil.example",
        "x@sub.qa.infiquetra.com",
        "x@qa-infiquetra.com",
        "x@infiquetra.com",
        "@qa.infiquetra.com",
        "a b@qa.infiquetra.com",
        "x@qa.infiquetra.com,real@example.com",
        "",
        None,
    ],
)
@pytest.mark.parametrize("action", ["create", "set_password", "delete"])
def test_refuses_every_address_outside_qa_domain(
    cognito: FakeCognito, action: str, email: str | None
) -> None:
    out = invoke(action=action, user_pool_id=POOL, email=email, password=SECRET)
    assert out == {
        "ok": False,
        "action": action,
        "error": "refused",
        "reason": "email must be an address at qa.infiquetra.com",
    }
    assert cognito.calls == []


@pytest.mark.parametrize(
    "pool", ["us-west-2_AbC123", "us-east-1_", "us-east-1_Ab/../x", "", None, "*"]
)
def test_refuses_user_pools_outside_us_east_1(cognito: FakeCognito, pool: Any) -> None:
    out = invoke(action="create", user_pool_id=pool, email=EMAIL, password=SECRET)
    assert out["ok"] is False and out["error"] == "refused"
    assert cognito.calls == []


def test_refuses_unknown_action_and_missing_password(cognito: FakeCognito) -> None:
    assert invoke(action="list", user_pool_id=POOL, email=EMAIL)["error"] == "refused"
    assert invoke(user_pool_id=POOL, email=EMAIL)["error"] == "refused"
    for password in (None, "", 7, "x" * 257):
        out = invoke(action="create", user_pool_id=POOL, email=EMAIL, password=password)
        assert out["error"] == "refused"
    assert cognito.calls == []


def test_create_suppresses_invite_verifies_email_and_never_returns_password(
    cognito: FakeCognito,
) -> None:
    out = invoke(
        action="create",
        user_pool_id=POOL,
        email="QA-Hermes-Embla-R1@QA.Infiquetra.com ",
        password=SECRET,
    )
    assert out == {
        "ok": True,
        "action": "create",
        "user_pool_id": POOL,
        "email": EMAIL,
        "status": "created",
        "permanent": True,
    }
    assert SECRET not in json.dumps(out)
    assert cognito.names() == ["admin_create_user", "admin_set_user_password"]
    create = cognito.calls[0][1]
    assert create["Username"] == EMAIL
    assert create["MessageAction"] == "SUPPRESS"
    assert {"Name": "email_verified", "Value": "true"} in create["UserAttributes"]
    assert "TemporaryPassword" not in create
    assert cognito.calls[1][1]["Permanent"] is True


def test_create_cleans_up_when_password_is_rejected(cognito: FakeCognito) -> None:
    cognito.fail_set_password = True
    out = invoke(action="create", user_pool_id=POOL, email=EMAIL, password=SECRET)
    assert out == {"ok": False, "action": "create", "error": "InvalidPasswordException"}
    assert SECRET not in json.dumps(out)
    assert cognito.names() == [
        "admin_create_user",
        "admin_set_user_password",
        "admin_delete_user",
    ]
    assert EMAIL not in cognito.users


def test_existing_user_is_reported_by_error_code(cognito: FakeCognito) -> None:
    cognito.users[EMAIL] = EMAIL
    out = invoke(action="create", user_pool_id=POOL, email=EMAIL, password=SECRET)
    assert out == {"ok": False, "action": "create", "error": "UsernameExistsException"}
    assert "failed" not in json.dumps(out)


@pytest.mark.parametrize("action", ["set_password", "delete"])
def test_changes_require_the_stored_email_to_be_the_qa_address(
    cognito: FakeCognito, action: str
) -> None:
    cognito.users[EMAIL] = "real.person@example.com"
    out = invoke(action=action, user_pool_id=POOL, email=EMAIL, password=SECRET)
    assert out["ok"] is False and out["error"] == "refused"
    assert cognito.names() == ["admin_get_user"]
    assert cognito.users[EMAIL] == "real.person@example.com"


def test_set_password_and_delete_for_a_qa_user(cognito: FakeCognito) -> None:
    cognito.users[EMAIL] = EMAIL
    out = invoke(
        action="set_password",
        user_pool_id=POOL,
        email=EMAIL,
        password=SECRET,
        permanent=False,
    )
    assert out["ok"] is True and out["status"] == "password_set"
    assert out["permanent"] is False
    assert SECRET not in json.dumps(out)

    out = invoke(action="delete", user_pool_id=POOL, email=EMAIL)
    assert out["ok"] is True and out["status"] == "deleted"
    assert EMAIL not in cognito.users
    assert cognito.names() == [
        "admin_get_user",
        "admin_set_user_password",
        "admin_get_user",
        "admin_delete_user",
    ]


def test_missing_user_is_reported_by_error_code(cognito: FakeCognito) -> None:
    out = invoke(action="delete", user_pool_id=POOL, email=EMAIL)
    assert out == {"ok": False, "action": "delete", "error": "UserNotFoundException"}


@pytest.mark.parametrize("configured", [None, "", " , ", "us-east-1_Other9"])
@pytest.mark.parametrize("action", ["create", "set_password", "delete"])
def test_pools_are_refused_unless_explicitly_approved(
    cognito: FakeCognito,
    monkeypatch: pytest.MonkeyPatch,
    configured: str | None,
    action: str,
) -> None:
    if configured is None:
        monkeypatch.delenv("APPROVED_USER_POOL_IDS", raising=False)
    else:
        monkeypatch.setenv("APPROVED_USER_POOL_IDS", configured)
    cognito.users[EMAIL] = EMAIL
    out = invoke(action=action, user_pool_id=POOL, email=EMAIL, password=SECRET)
    assert out == {
        "ok": False,
        "action": action,
        "error": "refused",
        "reason": "user_pool_id is not an approved QA user pool",
    }
    assert cognito.calls == []
