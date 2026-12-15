"""Unit tests for the QA mail reader Lambda handler (no AWS calls)."""

import importlib.util
import io
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

_HANDLER_PATH = (
    Path(__file__).resolve().parents[2]
    / "infiquetra_aws_infra"
    / "lambda_src"
    / "qa_mail_reader"
    / "handler.py"
)
_spec = importlib.util.spec_from_file_location("qa_mail_reader_handler", _HANDLER_PATH)
assert _spec is not None and _spec.loader is not None
handler: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(handler)

RAW = (
    b"Received: from mail.example.com by inbound-smtp for probe@qa.infiquetra.com;\r\n"
    b"From: Camp <noreply@example.com>\r\n"
    b"To: director+run1@qa.infiquetra.com\r\n"
    b"Subject: You're invited\r\n"
    b"MIME-Version: 1.0\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
    b"Accept: https://nonprod.campps.infiquetra.com/invite?t=abc&x=1.\r\n"
)


class FakeS3:
    class exceptions:  # noqa: N801
        class NoSuchKey(Exception):  # noqa: N818 - mirrors boto3
            pass

    def __init__(self, objects: dict[str, tuple[bytes, datetime]]) -> None:
        self.objects = objects
        self.tags: dict[str, list[dict[str, str]]] = {}
        self.requested: list[str] = []
        self.ranges: list[str] = []
        self.honor_range = True

    def get_paginator(self, _name: str) -> Any:
        fake = self

        class Paginator:
            def paginate(self, Bucket: str, Prefix: str) -> Any:  # noqa: N803
                yield {
                    "Contents": [
                        {"Key": k, "LastModified": m}
                        for k, (_, m) in fake.objects.items()
                        if k.startswith(Prefix)
                    ]
                }

        return Paginator()

    def get_object(self, Bucket: str, Key: str, Range: str = "") -> Any:  # noqa: N803
        self.requested.append(Key)
        self.ranges.append(Range)
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey()
        body, modified = self.objects[Key]
        if not (Range and self.honor_range):
            return {
                "Body": io.BytesIO(body),
                "ContentLength": len(body),
                "LastModified": modified,
            }
        # Like S3: a range past the end returns what exists, with the total size.
        start, end = (int(n) for n in Range.removeprefix("bytes=").split("-"))
        part = body[start : end + 1]
        return {
            "Body": io.BytesIO(part),
            "ContentLength": len(part),
            "ContentRange": f"bytes {start}-{start + len(part) - 1}/{len(body)}",
            "LastModified": modified,
        }

    def get_object_tagging(self, Bucket: str, Key: str) -> Any:  # noqa: N803
        return {"TagSet": self.tags.get(Key, [])}

    def put_object_tagging(self, Bucket: str, Key: str, Tagging: Any) -> None:  # noqa: N803
        self.tags[Key] = Tagging["TagSet"]


OTP_HTML = (
    b"From: CAMPPS <no-reply@example.com>\r\n"
    b"To: qa-hermes-embla-r1@qa.infiquetra.com\r\n"
    b"Subject: Your sign-in code\r\n"
    b"MIME-Version: 1.0\r\n"
    b'Content-Type: multipart/alternative; boundary="b1"\r\n\r\n'
    b"--b1\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
    b"Order 2026-12 for 3 campers.\r\n"
    b"Your verification code is 482913. It expires in 10 minutes.\r\n"
    b"--b1\r\n"
    b"Content-Type: text/html; charset=utf-8\r\n\r\n"
    b"<p>Sign in:</p><table><tr><td>482913</td></tr></table>"
    b'<a href="https://nonprod.campps.infiquetra.com/auth/magic?token=t0k&amp;u=1">'
    b"Sign in</a>"
    b'<a href="https://nonprod.campps.infiquetra.com/unsubscribe?token=zz">x</a>'
    b'<a href="https://www.infiquetra.com/about">About</a>\r\n'
    b"--b1--\r\n"
)

HTML_ONLY_CODE = (
    b"From: CAMPPS <no-reply@example.com>\r\n"
    b"To: qa-hermes-ran-r1@qa.infiquetra.com\r\n"
    b"Subject: Code\r\n"
    b"Content-Type: text/html; charset=utf-8\r\n\r\n"
    b"<div>Use this:</div><div><b>731590</b></div><div>Boise, ID 83702</div>\r\n"
)

BAD_CHARSET = (
    b"From: CAMPPS <no-reply@example.com>\r\n"
    b"To: qa-hermes-elli-r1@qa.infiquetra.com\r\n"
    b"Subject: Verify your email\r\n"
    b"Content-Type: text/plain; charset=x-not-a-charset\r\n\r\n"
    b"Your one-time passcode: 550012\r\n"
    b"https://nonprod.campps.infiquetra.com/verify?code=abc\r\n"
)

OVERSIZED = (
    b"From: CAMPPS <no-reply@example.com>\r\n"
    b"To: qa-hermes-sinmara-r1@qa.infiquetra.com\r\n"
    b"Subject: Big\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
    b"Your code is 246810\r\n" + b"A" * 7_000_000 + b"\r\n"
)

NO_TEXT_PART = (
    b"From: CAMPPS <no-reply@example.com>\r\n"
    b"To: qa-hermes-lodurr-r1@qa.infiquetra.com\r\n"
    b"Subject: Code attached\r\n"
    b"Content-Type: application/octet-stream\r\n\r\n"
    b"security code 9087\r\n"
)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    now = datetime.now(UTC)
    s3 = FakeS3(
        {
            "inbound/new1": (RAW, now - timedelta(minutes=5)),
            "inbound/old1": (RAW, now - timedelta(hours=30)),
            "inbound/otp1": (OTP_HTML, now - timedelta(minutes=1)),
            "inbound/htmlcode": (HTML_ONLY_CODE, now - timedelta(minutes=1)),
            "inbound/badcharset": (BAD_CHARSET, now - timedelta(minutes=1)),
            "inbound/notext": (NO_TEXT_PART, now - timedelta(minutes=1)),
            "inbound/oversized": (OVERSIZED, now - timedelta(minutes=1)),
            "other/secret": (RAW, now),
        }
    )
    monkeypatch.setattr(handler, "_s3", s3)
    return s3


def call(**params: str) -> tuple[int, Any]:
    out = handler.handler({"queryStringParameters": params}, None)
    return out["statusCode"], json.loads(out["body"])


@pytest.mark.parametrize("bad", ["../other/secret", "a/b", "", "x" * 200, "%2e%2e"])
def test_get_rejects_ids_that_could_leave_inbound(fake: FakeS3, bad: str) -> None:
    status, _ = call(action="get", id=bad)
    assert status == 400
    assert all(k.startswith("inbound/") for k in fake.requested)


def test_list_filters_by_recipient_and_window(fake: FakeS3) -> None:
    status, body = call(action="list", to="Director+run1@qa.infiquetra.com", hours="2")
    assert status == 200
    assert [m["id"] for m in body["messages"]] == ["new1"]
    assert all(k.startswith("inbound/") for k in fake.requested)

    _, body = call(action="list", to="probe@qa.infiquetra.com", hours="48")
    assert [m["id"] for m in body["messages"]] == ["new1", "old1"]

    _, body = call(action="list", to="nobody@qa.infiquetra.com", hours="48")
    assert body["messages"] == []


def test_get_parses_body_links_and_marks_read(fake: FakeS3) -> None:
    status, body = call(action="get", id="new1", mark_read="1")
    assert status == 200
    assert body["subject"] == "You're invited"
    assert body["links"] == ["https://nonprod.campps.infiquetra.com/invite?t=abc&x=1"]
    assert body["magic_links"] == body["links"]
    assert body["otp_codes"] == []
    assert body["extraction"] == "mime"
    assert body["parse_error"] is None
    assert body["untrusted_content"] is True
    assert body["truncated"] is False and body["size"] == len(RAW)
    assert body["read"] is True
    assert fake.tags["inbound/new1"] == [{"Key": "qa-read", "Value": "true"}]


def test_get_missing_is_404(fake: FakeS3) -> None:
    status, _ = call(action="get", id="nope")
    assert status == 404


def test_get_extracts_announced_otp_and_sign_in_links_only(fake: FakeS3) -> None:
    status, body = call(action="get", id="otp1")
    assert status == 200
    assert body["extraction"] == "mime"
    # The announced code, not the order number or year.
    assert body["otp_codes"] == ["482913"]
    assert body["magic_links"] == [
        "https://nonprod.campps.infiquetra.com/auth/magic?token=t0k&u=1"
    ]
    assert "https://www.infiquetra.com/about" in body["links"]
    assert all("unsubscribe" not in link for link in body["magic_links"])


def test_get_finds_a_lone_code_in_html_when_none_is_announced(fake: FakeS3) -> None:
    _, body = call(action="get", id="htmlcode")
    assert body["otp_codes"] == ["731590"]
    assert body["text"] is None and body["html"] is not None


def test_malformed_charset_falls_back_to_raw_text_and_keeps_headers(
    fake: FakeS3,
) -> None:
    status, body = call(action="get", id="badcharset")
    assert status == 200
    assert body["extraction"] == "raw_fallback"
    assert body["parse_error"] == "LookupError"
    assert body["to"] == ["qa-hermes-elli-r1@qa.infiquetra.com"]
    assert body["subject"] == "Verify your email"
    assert body["otp_codes"] == ["550012"]
    assert body["magic_links"] == [
        "https://nonprod.campps.infiquetra.com/verify?code=abc"
    ]


def test_message_without_text_parts_falls_back_to_raw_body(fake: FakeS3) -> None:
    _, body = call(action="get", id="notext")
    assert body["extraction"] == "raw_fallback"
    assert body["parse_error"] is None
    assert body["otp_codes"] == ["9087"]


def test_unparseable_headers_still_return_raw_body(
    fake: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        def __init__(self, **_: Any) -> None:
            pass

        def parsebytes(self, _raw: bytes, headersonly: bool = False) -> Any:
            raise IndexError("header parser bug")

    monkeypatch.setattr(handler, "BytesParser", Broken)
    status, body = call(action="get", id="badcharset")
    assert status == 200
    assert body["parse_error"] == "IndexError"
    assert body["extraction"] == "raw_fallback"
    assert body["headers"] == {} and body["to"] == []
    assert body["otp_codes"] == ["550012"]


@pytest.mark.parametrize(
    ("text", "html", "expected"),
    [
        ("Your code: 123456", None, ["123456"]),
        ("PIN 0042 then OTP 998877", None, ["0042", "998877"]),
        ("Invoice 20261215 total 45", None, []),
        ("Call 555-0100 today", None, []),
        (None, "<td>654321</td>", ["654321"]),
        ("verification code is 112233", "<td>112233</td>", ["112233"]),
        ("", "", []),
    ],
)
def test_otp_extraction_cases(
    text: str | None, html: str | None, expected: list[str]
) -> None:
    assert handler.extract_otp_codes(text, html) == expected


LAMBDA_RESPONSE_LIMIT = 6 * 1024 * 1024


def test_oversized_mail_is_read_only_up_to_the_cap(fake: FakeS3) -> None:
    out = handler.handler(
        {"queryStringParameters": {"action": "get", "id": "oversized"}}, None
    )
    assert out["statusCode"] == 200
    assert len(json.dumps(out)) < LAMBDA_RESPONSE_LIMIT
    body = json.loads(out["body"])
    get_ranges = [
        r
        for k, r in zip(fake.requested, fake.ranges, strict=True)
        if k == "inbound/oversized"
    ]
    assert get_ranges == [f"bytes=0-{handler.MAX_MESSAGE_BYTES - 1}"]
    assert body["size"] == len(OVERSIZED) > 6_000_000
    assert body["truncated"] is True
    assert len(body["text"]) <= handler.MAX_BODY_CHARS
    assert body["otp_codes"] == ["246810"]


def test_read_stays_bounded_if_the_range_is_ignored(
    fake: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.honor_range = False
    parsed_sizes: list[int] = []
    real_parse = handler.parse_message

    def spy(raw: bytes) -> Any:
        parsed_sizes.append(len(raw))
        return real_parse(raw)

    monkeypatch.setattr(handler, "parse_message", spy)
    out = handler.handler(
        {"queryStringParameters": {"action": "get", "id": "oversized"}}, None
    )
    assert out["statusCode"] == 200
    assert len(json.dumps(out)) < LAMBDA_RESPONSE_LIMIT
    assert parsed_sizes == [handler.MAX_MESSAGE_BYTES]
    body = json.loads(out["body"])
    assert body["size"] == len(OVERSIZED) and body["truncated"] is True


def test_oversized_result_is_trimmed_then_refused(
    fake: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handler, "MAX_RESPONSE_BYTES", 20_000)
    out = handler.handler(
        {"queryStringParameters": {"action": "get", "id": "oversized"}}, None
    )
    body = json.loads(out["body"])
    assert out["statusCode"] == 200 and len(out["body"]) <= 20_000
    assert body["trimmed"] is True
    assert body["text"] is None and body["html"] is None and body["headers"] == {}
    assert body["otp_codes"] == ["246810"]

    monkeypatch.setattr(handler, "MAX_RESPONSE_BYTES", 300)
    status, body = call(action="get", id="oversized")
    assert status == 413
    assert body == {"error": "response too large", "limit_bytes": 300}


ADVERSARIAL = 200_000


@pytest.mark.parametrize(
    ("text", "html"),
    [
        ("\n" * ADVERSARIAL, None),
        (" \n" * ADVERSARIAL, None),
        (None, "<" * ADVERSARIAL),
        (None, "<a" * ADVERSARIAL),
        ("code " * ADVERSARIAL, None),
        ("https://" * ADVERSARIAL, None),
        ("".join(f"http://a/{i} " for i in range(ADVERSARIAL // 4)), None),
        ("1234\n" * ADVERSARIAL, "<td>1234</td>" * (ADVERSARIAL // 10)),
    ],
)
def test_extraction_is_linear_and_bounded_on_adversarial_input(
    text: str | None, html: str | None
) -> None:
    # A quadratic scan of 200,000 characters takes minutes; linear takes ms.
    started = time.perf_counter()
    links = handler.extract_links(text, html)
    codes = handler.extract_otp_codes(text, html)
    magic = handler.extract_magic_links(links)
    assert time.perf_counter() - started < 2.0
    assert len(links) <= handler.MAX_LINKS
    assert all(len(link) <= handler.MAX_LINK_CHARS for link in links)
    assert len(codes) <= handler.MAX_CODES
    assert len(magic) <= len(links)


def test_links_stop_at_control_characters() -> None:
    links = handler.extract_links(
        "see https://a.example/x\x00evil and https://b.example/y\x1b"
    )
    assert links == ["https://a.example/x", "https://b.example/y"]
