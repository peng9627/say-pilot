"""本地 HTTP / WebSocket transport 的 loopback 安全边界。"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import socket
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit


_ALLOWED_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_ALLOWED_FETCH_SITES = frozenset({"", "none", "same-origin", "same-site"})
_FORWARDED_HEADERS = frozenset({"forwarded", "x-forwarded-for", "x-forwarded-host"})
_DUPLICATE_SENSITIVE_HEADERS = frozenset({
    "host", "origin", "sec-fetch-site", *_FORWARDED_HEADERS,
})
_DEFAULT_PORTS = {"http": 80, "https": 443}
HeaderInput = Mapping[str, str] | Iterable[tuple[str | bytes, str | bytes]]


class LoopbackPolicyError(ValueError):
    """请求不满足本地 transport 的 fail-closed 约束。"""


@dataclass(frozen=True)
class LoopbackRequest:
    host: str
    origin: str | None
    websocket: bool


def _header_values(headers: HeaderInput | None, name: str) -> list[str]:
    if not headers:
        return []
    wanted = name.lower()
    items = headers.items() if isinstance(headers, Mapping) else headers
    values: list[str] = []
    for key, value in items:
        if isinstance(key, bytes):
            key = key.decode("latin-1")
        if str(key).lower() == wanted:
            if isinstance(value, bytes):
                value = value.decode("latin-1")
            values.append(str(value or "").strip())
    return values


def _header(headers: HeaderInput | None, name: str) -> str:
    values = _header_values(headers, name)
    return values[0] if values else ""


def _host_port(value: str) -> tuple[str, int | None]:
    raw = str(value or "").strip()
    if not raw or any(char in raw for char in "/?#@"):
        raise LoopbackPolicyError("Host 头格式无效")
    parsed = urlsplit(f"//{raw}")
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if not hostname:
        raise LoopbackPolicyError("Host 头缺少主机名")
    try:
        port = parsed.port
    except ValueError as exc:
        raise LoopbackPolicyError("Host 头端口无效") from exc
    return hostname, port


def _resolve_localhost(hostname: str, resolver: Callable[..., list] | None) -> None:
    if hostname not in _ALLOWED_HOSTNAMES:
        raise LoopbackPolicyError("Host 只允许 localhost、127.0.0.1 或 ::1")
    if resolver is None:
        resolver = socket.getaddrinfo
    try:
        entries = resolver(hostname, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise LoopbackPolicyError("无法解析本地 Host") from exc
    addresses = []
    for entry in entries:
        sockaddr = entry[4]
        if sockaddr:
            addresses.append(str(sockaddr[0]))
    if not addresses or any(not ipaddress.ip_address(address).is_loopback for address in addresses):
        raise LoopbackPolicyError("Host 解析结果包含非 loopback 地址，拒绝 DNS rebinding")


def validate_loopback_request(
    *,
    remote_addr: str | tuple | None,
    host: str | None = None,
    origin: str | None = None,
    sec_fetch_site: str | None = None,
    headers: HeaderInput | None = None,
    websocket: bool = False,
    resolver: Callable[..., list] | None = None,
    expected_port: int | None = None,
    scheme: str | None = None,
) -> LoopbackRequest:
    """校验一次未来 HTTP / WebSocket 请求，失败时抛出 LoopbackPolicyError。

    remote_addr 必须是真正的 loopback IP。Host、Origin 与 DNS 解析结果都
    需要保持在同一组允许值内，跨站 fetch 和转发头会被拒绝。
    """
    remote = remote_addr[0] if isinstance(remote_addr, tuple) else remote_addr
    try:
        remote_ip = ipaddress.ip_address(str(remote or "").strip())
    except ValueError as exc:
        raise LoopbackPolicyError("远端地址不是有效的 loopback IP") from exc
    if isinstance(remote_ip, ipaddress.IPv6Address) and remote_ip.ipv4_mapped is not None:
        raise LoopbackPolicyError("不接受 IPv4-mapped IPv6 客户端地址")
    if not remote_ip.is_loopback:
        raise LoopbackPolicyError("只允许 loopback 客户端")

    for name in _DUPLICATE_SENSITIVE_HEADERS:
        if len(_header_values(headers, name)) > 1:
            raise LoopbackPolicyError(f"不接受重复的 {name} 头")

    header_host = _header(headers, "Host")
    if host is not None and header_host:
        explicit_name, explicit_port = _host_port(str(host))
        header_name, header_port = _host_port(header_host)
        if explicit_name != header_name or explicit_port != header_port:
            raise LoopbackPolicyError("显式 Host 与请求 Host 头不匹配")
    actual_host = str(host or header_host).strip()
    if not actual_host:
        raise LoopbackPolicyError("缺少 Host 头")
    host_name, host_port = _host_port(actual_host)
    _resolve_localhost(host_name, resolver)
    if expected_port is not None:
        if type(expected_port) is not int or not 1 <= expected_port <= 65535:
            raise LoopbackPolicyError("服务监听端口无效")
        expected_scheme = str(scheme or "").lower()
        if expected_scheme not in {"http", "https"}:
            expected_scheme = "https" if str(origin or "").lower().startswith("https://") else "http"
        effective_host_port = host_port or _DEFAULT_PORTS[expected_scheme]
        if effective_host_port != expected_port:
            raise LoopbackPolicyError("Host 端口与服务监听端口不匹配")

    fetch_site = str(sec_fetch_site or _header(headers, "Sec-Fetch-Site")).strip().lower()
    if fetch_site not in _ALLOWED_FETCH_SITES:
        raise LoopbackPolicyError("跨站请求被拒绝")
    if any(_header(headers, name) for name in _FORWARDED_HEADERS):
        raise LoopbackPolicyError("不接受代理转发头")

    origin_value = str(origin or _header(headers, "Origin")).strip() or None
    if websocket and origin_value is None:
        raise LoopbackPolicyError("WebSocket 握手必须携带 Origin")
    if origin_value is not None:
        parsed = urlsplit(origin_value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise LoopbackPolicyError("Origin 格式无效")
        origin_name, origin_port = _host_port(parsed.netloc)
        _resolve_localhost(origin_name, resolver)
        effective_origin_port = origin_port or _DEFAULT_PORTS[parsed.scheme.lower()]
        effective_host_port = host_port or _DEFAULT_PORTS[parsed.scheme.lower()]
        if origin_name != host_name or effective_origin_port != effective_host_port:
            raise LoopbackPolicyError("Origin 与 Host 不匹配")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise LoopbackPolicyError("Origin 不得包含路径或查询参数")

    return LoopbackRequest(host=actual_host, origin=origin_value, websocket=bool(websocket))


__all__ = [
    "LoopbackASGIMiddleware", "LoopbackPolicyError", "LoopbackRequest",
    "validate_loopback_request",
]


class LoopbackASGIMiddleware:
    """对 HTTP 与 WebSocket 握手执行同一套 loopback 校验。"""

    def __init__(self, app: Any, *, resolver: Callable[..., list] | None = None) -> None:
        self.app = app
        self.resolver = resolver

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") in ("http", "websocket"):
            headers = tuple(scope.get("headers", []))
            server = scope.get("server")
            server_host = (
                str(server[0]).rstrip(".").lower()
                if isinstance(server, (tuple, list)) and server else ""
            )
            try:
                validate_loopback_request(
                    remote_addr=scope.get("client"),
                    host=None,
                    origin=None,
                    sec_fetch_site=None,
                    headers=headers,
                    websocket=scope.get("type") == "websocket",
                    resolver=self.resolver,
                    expected_port=(
                        server[1]
                        if server_host in _ALLOWED_HOSTNAMES
                        and isinstance(server, (tuple, list))
                        and len(server) > 1
                        else None
                    ),
                    scheme=scope.get("scheme"),
                )
            except LoopbackPolicyError as exc:
                if scope.get("type") == "websocket":
                    await send({"type": "websocket.close", "code": 1008, "reason": str(exc)})
                else:
                    await send({"type": "http.response.start", "status": 403,
                                "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                    await send({"type": "http.response.body", "body": str(exc).encode("utf-8")})
                return
        await self.app(scope, receive, send)
