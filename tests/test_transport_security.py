from __future__ import annotations

import pytest

from say_pilot.transport_security import (
    LoopbackPolicyError,
    validate_loopback_request,
)


def local_resolver(hostname, port, **kwargs):
    del hostname, port, kwargs
    return [(2, 1, 6, "", ("127.0.0.1", 0))]


def test_loopback_http_request_accepts_matching_headers():
    result = validate_loopback_request(
        remote_addr=("127.0.0.1", 4321),
        headers={
            "Host": "localhost:8765",
            "Origin": "http://localhost:8765",
            "Sec-Fetch-Site": "same-origin",
        },
        resolver=local_resolver,
    )

    assert result.host == "localhost:8765"
    assert result.origin == "http://localhost:8765"
    assert result.websocket is False


@pytest.mark.parametrize("remote", ["192.168.1.2", "::ffff:127.0.0.1", None])
def test_non_loopback_clients_are_rejected(remote):
    with pytest.raises(LoopbackPolicyError):
        validate_loopback_request(
            remote_addr=remote,
            host="127.0.0.1:1",
            resolver=local_resolver,
        )


@pytest.mark.parametrize("host", ["0.0.0.0:1", "10.0.0.1:1", "evil.example:1"])
def test_non_loopback_hosts_are_rejected(host):
    with pytest.raises(LoopbackPolicyError):
        validate_loopback_request(
            remote_addr="127.0.0.1",
            host=host,
            resolver=local_resolver,
        )


def test_dns_rebinding_result_is_rejected():
    def rebinding_resolver(hostname, port, **kwargs):
        del hostname, port, kwargs
        return [(2, 1, 6, "", ("203.0.113.8", 0))]

    with pytest.raises(LoopbackPolicyError, match="DNS rebinding"):
        validate_loopback_request(
            remote_addr="127.0.0.1",
            host="localhost",
            resolver=rebinding_resolver,
        )


@pytest.mark.parametrize("site", ["cross-site", "cross-origin", "unknown"])
def test_cross_site_fetch_is_rejected(site):
    with pytest.raises(LoopbackPolicyError, match="跨站"):
        validate_loopback_request(
            remote_addr="127.0.0.1",
            host="127.0.0.1",
            sec_fetch_site=site,
            resolver=local_resolver,
        )


def test_origin_mismatch_and_forwarded_headers_are_rejected():
    with pytest.raises(LoopbackPolicyError, match="Origin"):
        validate_loopback_request(
            remote_addr="127.0.0.1",
            host="127.0.0.1:8765",
            origin="http://localhost:8765",
            resolver=local_resolver,
        )

    with pytest.raises(LoopbackPolicyError, match="转发"):
        validate_loopback_request(
            remote_addr="127.0.0.1",
            host="localhost",
            headers={"X-Forwarded-Host": "evil.example"},
            resolver=local_resolver,
        )


def test_websocket_requires_same_loopback_origin():
    with pytest.raises(LoopbackPolicyError, match="Origin"):
        validate_loopback_request(
            remote_addr="::1",
            host="[::1]:8765",
            websocket=True,
            resolver=lambda *args, **kwargs: [(10, 1, 6, "", ("::1", 0, 0, 0))],
        )

    result = validate_loopback_request(
        remote_addr=("::1", 4321, 0, 0),
        host="[::1]:8765",
        origin="http://[::1]:8765",
        websocket=True,
        resolver=lambda *args, **kwargs: [(10, 1, 6, "", ("::1", 0, 0, 0))],
    )
    assert result.websocket is True


@pytest.mark.parametrize(
    ("headers", "websocket"),
    [
        ([("Host", "localhost"), ("Host", "localhost")], False),
        ([("Origin", "http://localhost"), ("Origin", "http://localhost")], True),
        ([("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "same-origin")], False),
    ],
)
def test_sensitive_duplicate_headers_are_rejected(headers, websocket):
    with pytest.raises(LoopbackPolicyError, match="重复"):
        validate_loopback_request(
            remote_addr="127.0.0.1",
            headers=headers,
            websocket=websocket,
            resolver=local_resolver,
        )


@pytest.mark.parametrize(
    ("host", "origin"),
    [
        ("localhost:80", "http://localhost"),
        ("localhost", "http://localhost:80"),
        ("localhost:443", "https://localhost"),
        ("localhost", "https://localhost:443"),
    ],
)
def test_default_http_and_https_ports_match(host, origin):
    result = validate_loopback_request(
        remote_addr="127.0.0.1",
        host=host,
        origin=origin,
        resolver=local_resolver,
    )
    assert result.origin == origin


def test_non_default_ports_remain_strict():
    with pytest.raises(LoopbackPolicyError, match="Origin"):
        validate_loopback_request(
            remote_addr="127.0.0.1",
            host="localhost:8080",
            origin="http://localhost",
            resolver=local_resolver,
        )


def test_expected_service_port_is_checked_when_provided():
    accepted = validate_loopback_request(
        remote_addr="127.0.0.1",
        host="localhost:8765",
        origin="http://localhost:8765",
        expected_port=8765,
        scheme="http",
        resolver=local_resolver,
    )
    assert accepted.host == "localhost:8765"

    with pytest.raises(LoopbackPolicyError, match="监听端口"):
        validate_loopback_request(
            remote_addr="127.0.0.1",
            host="localhost:8764",
            origin="http://localhost:8764",
            expected_port=8765,
            scheme="http",
            resolver=local_resolver,
        )
