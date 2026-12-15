"""Seed and clean up CAMPPS nonprod Cognito test users for team-hermod.

Invoked directly (``lambda:InvokeFunction``) by HermodQaCognitoSeederRole with:
  {"action": "create", "user_pool_id": "us-east-1_X", "email": "...",
   "password": "...", "permanent": true}
  {"action": "set_password", "user_pool_id": ..., "email": ..., "password": ...,
   "permanent": true}
  {"action": "delete", "user_pool_id": ..., "email": ...}

This function is the enforcement point for the ``*@qa.infiquetra.com`` rule:
the Cognito admin actions accept only resource-tag IAM condition keys, so no
IAM policy can limit them to one email domain. Every request is refused unless
the email is at qa.infiquetra.com and the user pool is listed in
``APPROVED_USER_POOL_IDS`` (set from the stack; empty means every pool is
refused). set_password and delete also re-check the stored ``email``
attribute before acting. Passwords are passed through to
Cognito only: never logged, never returned. Errors return the Cognito error
code, not its message.
"""

from __future__ import annotations

import os
import re
from typing import Any

import boto3
from botocore.exceptions import ClientError

QA_EMAIL_DOMAIN = "qa.infiquetra.com"
EMAIL_RE = re.compile(r"[a-z0-9](?:[a-z0-9._+\-]{0,62}[a-z0-9])?@qa\.infiquetra\.com")
USER_POOL_ID_RE = re.compile(r"us-east-1_[0-9A-Za-z]{1,55}")
ACTIONS = ("create", "set_password", "delete")
MAX_PASSWORD_LENGTH = 256

_cognito: Any = None


def _client() -> Any:
    global _cognito
    if _cognito is None:
        _cognito = boto3.client("cognito-idp")
    return _cognito


class RefusedError(ValueError):
    """A request outside the QA test-user boundary."""


def qa_email(value: Any) -> str:
    email = str(value or "").strip().lower()
    if not EMAIL_RE.fullmatch(email):
        raise RefusedError(f"email must be an address at {QA_EMAIL_DOMAIN}")
    return email


def approved_pools() -> set[str]:
    """Pools the stack approved; read per call so an empty list refuses all."""
    raw = os.environ.get("APPROVED_USER_POOL_IDS", "")
    return {p for p in (part.strip() for part in raw.split(",")) if p}


def user_pool_id(value: Any) -> str:
    pool = str(value or "").strip()
    if not USER_POOL_ID_RE.fullmatch(pool):
        raise RefusedError("user_pool_id must be a us-east-1 user pool ID")
    if pool not in approved_pools():
        raise RefusedError("user_pool_id is not an approved QA user pool")
    return pool


def password(value: Any) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_PASSWORD_LENGTH:
        raise RefusedError("password is required")
    return value


def stored_email(pool: str, email: str) -> str:
    """The user's stored email attribute, which must be the requested QA address."""
    user = _client().admin_get_user(UserPoolId=pool, Username=email)
    attributes = {a["Name"]: a["Value"] for a in user.get("UserAttributes", [])}
    stored = str(attributes.get("email", "")).lower()
    if stored != email:
        raise RefusedError("stored email is not the requested QA address")
    return stored


def create(pool: str, email: str, secret: str, permanent: bool) -> dict[str, Any]:
    client = _client()
    client.admin_create_user(
        UserPoolId=pool,
        Username=email,
        UserAttributes=[
            {"Name": "email", "Value": email},
            {"Name": "email_verified", "Value": "true"},
        ],
        MessageAction="SUPPRESS",
    )
    try:
        client.admin_set_user_password(
            UserPoolId=pool, Username=email, Password=secret, Permanent=permanent
        )
    except ClientError:
        # e.g. InvalidPasswordException: do not leave a user nobody can sign in as.
        client.admin_delete_user(UserPoolId=pool, Username=email)
        raise
    return {"status": "created", "permanent": permanent}


def set_password(pool: str, email: str, secret: str, permanent: bool) -> dict[str, Any]:
    stored_email(pool, email)
    _client().admin_set_user_password(
        UserPoolId=pool, Username=email, Password=secret, Permanent=permanent
    )
    return {"status": "password_set", "permanent": permanent}


def delete(pool: str, email: str) -> dict[str, Any]:
    stored_email(pool, email)
    _client().admin_delete_user(UserPoolId=pool, Username=email)
    return {"status": "deleted"}


def handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    action = str((event or {}).get("action", ""))
    try:
        if action not in ACTIONS:
            raise RefusedError(f"action must be one of {', '.join(ACTIONS)}")
        pool = user_pool_id(event.get("user_pool_id"))
        email = qa_email(event.get("email"))
        permanent = event.get("permanent", True) is True
        if action == "create":
            outcome = create(pool, email, password(event.get("password")), permanent)
        elif action == "set_password":
            outcome = set_password(
                pool, email, password(event.get("password")), permanent
            )
        else:
            outcome = delete(pool, email)
    except RefusedError as exc:
        return {"ok": False, "action": action, "error": "refused", "reason": str(exc)}
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "ClientError")
        return {"ok": False, "action": action, "error": code}
    return {
        "ok": True,
        "action": action,
        "user_pool_id": pool,
        "email": email,
        **outcome,
    }
