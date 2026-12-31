"""Regression coverage for bounded ACE web UI requests."""

import json
import socket
import threading
from email.message import Message
from http.server import HTTPServer
from io import BytesIO
from unittest.mock import Mock

import pytest

import web_ui
from web_ui import (
    BoundedHTTPServer,
    EnhanceRequestHandler,
    HTML_TEMPLATE,
    MAX_REQUEST_BODY_BYTES,
    REQUEST_READ_TIMEOUT_SECONDS,
)


class _UnreadableBody:
    def read(self, _length):
        raise AssertionError("request body was read before validation")


def _make_handler(path, headers, body=None):
    handler = object.__new__(EnhanceRequestHandler)
    handler.path = path
    handler.headers = Message()
    for name, value in headers:
        handler.headers.add_header(name, value)
    handler.rfile = body if body is not None else _UnreadableBody()
    handler.connection = Mock()
    handler.close_connection = False
    handler._read_deadline_lock = threading.Lock()
    handler._read_deadline_timer = None
    handler._read_deadline_token = None

    responses = []
    errors = []
    handler._send_json = lambda data, status=200: responses.append((data, status))
    handler.send_error = lambda status: errors.append(status)
    return handler, responses, errors


def test_unknown_route_rejected_before_body_read():
    handler, _responses, errors = _make_handler(
        "/not-an-api",
        [("Content-Length", str(MAX_REQUEST_BODY_BYTES + 1))],
    )

    handler.do_POST()

    assert errors == [404]
    assert handler.close_connection is True


def test_unknown_session_rejected_before_body_read(monkeypatch):
    monkeypatch.setattr(web_ui, "_SESSIONS", {})
    handler, responses, _errors = _make_handler(
        "/api/submit?session=unknown",
        [("Content-Type", "application/json"), ("Content-Length", "100")],
    )

    handler.do_POST()

    assert responses == [({"error": "Session not found"}, 404)]
    assert handler.close_connection is True


def test_non_json_content_type_rejected_before_body_read(monkeypatch):
    monkeypatch.setattr(web_ui, "_SESSIONS", {"known": {}})
    handler, responses, _errors = _make_handler(
        "/api/submit?session=known",
        [("Content-Type", "text/plain"), ("Content-Length", "100")],
    )

    handler.do_POST()

    assert responses == [({"error": "Content-Type must be application/json"}, 415)]
    assert handler.close_connection is True


@pytest.mark.parametrize(
    ("body_headers", "expected_status"),
    [
        ([], 411),
        ([("Content-Length", "not-a-number")], 400),
        ([("Content-Length", "10"), ("Content-Length", "10")], 400),
        ([("Content-Length", str(MAX_REQUEST_BODY_BYTES + 1))], 413),
        ([("Transfer-Encoding", "chunked"), ("Content-Length", "10")], 400),
    ],
)
def test_unsafe_body_framing_rejected_without_read(monkeypatch, body_headers, expected_status):
    monkeypatch.setattr(web_ui, "_SESSIONS", {"known": {}})
    handler, responses, _errors = _make_handler(
        "/api/submit?session=known",
        [("Content-Type", "application/json"), *body_headers],
    )

    handler.do_POST()

    assert responses[-1][1] == expected_status
    assert handler.close_connection is True


def test_valid_json_request_reaches_existing_handler(monkeypatch):
    monkeypatch.setattr(web_ui, "_SESSIONS", {"known": {}})
    payload = {"sessionId": "known", "content": "ordinary prompt", "action": "send"}
    raw_body = json.dumps(payload).encode("utf-8")
    handler, responses, errors = _make_handler(
        "/api/submit?session=known",
        [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(raw_body))),
        ],
        BytesIO(raw_body),
    )
    dispatched = []
    handler._handle_submit = lambda data: dispatched.append(data)

    handler.do_POST()

    assert dispatched == [payload]
    assert responses == []
    assert errors == []
    assert handler._read_deadline_timer is None
    assert handler._read_deadline_token is None


def test_body_session_must_match_query_capability(monkeypatch):
    monkeypatch.setattr(web_ui, "_SESSIONS", {"known": {}, "other": {}})
    raw_body = json.dumps({"sessionId": "other", "action": "cancel"}).encode("utf-8")
    handler, responses, _errors = _make_handler(
        "/api/submit?session=known",
        [("Content-Type", "application/json"), ("Content-Length", str(len(raw_body)))],
        BytesIO(raw_body),
    )
    handler._handle_submit = lambda _data: pytest.fail("mismatched capability was dispatched")

    handler.do_POST()

    assert responses == [({"error": "Session not found"}, 404)]


@pytest.mark.parametrize("route", ["/api/submit", "/api/regenerate", "/api/refine"])
def test_frontend_posts_include_session_capability(route):
    assert f"fetch(apiUrl('{route}')" in HTML_TEMPLATE


def test_accepted_socket_receives_read_deadline(monkeypatch):
    request = Mock()
    address = ("127.0.0.1", 12345)
    monkeypatch.setattr(HTTPServer, "get_request", lambda _server: (request, address))
    server = object.__new__(BoundedHTTPServer)

    accepted, accepted_address = server.get_request()

    assert accepted is request
    assert accepted_address == address
    request.settimeout.assert_called_once_with(REQUEST_READ_TIMEOUT_SECONDS)


def test_expired_read_deadline_closes_connection():
    handler, _responses, _errors = _make_handler("/api/submit", [])
    token = object()
    handler._read_deadline_token = token
    handler._read_deadline_timer = Mock()

    handler._expire_read_deadline(token)

    assert handler.close_connection is True
    handler.connection.shutdown.assert_called_once_with(socket.SHUT_RDWR)
