"""Bounded public HTTP downloads with pinned DNS, TLS hostname validation and redirect checks."""
from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

from chatcopilot.contracts.resources import DOWNLOAD_BATCH_TIMEOUT_SECONDS, DOWNLOAD_IO_TIMEOUT_SECONDS
from chatcopilot.core.download_deadline import apply_download_timeout, remaining_download_seconds

_TIMEOUT_SECONDS = DOWNLOAD_IO_TIMEOUT_SECONDS
_MAX_REDIRECTS = 5
_FAKE_IP_NETWORK = ipaddress.ip_network("198.18." + "0.0/15")
_DOH_HOST = "cloudflare-dns.com"
_DOH_BOOTSTRAP_ADDRESSES = ("1.1.1.1", "1.0.0.1")
_DOH_TIMEOUT_SECONDS = 5
_DOH_MAX_BYTES = 64 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_REQUEST_HEADERS = {
    "User-Agent": "AgentStrata/1.0",
    "Accept": "*/*",
    "Accept-Encoding": "identity",
}


@dataclass(frozen=True)
class _ResolvedPublicUrl:
    parsed: urllib.parse.SplitResult
    host: str
    port: int
    addresses: tuple[str, ...]


@dataclass(frozen=True)
class _HttpResponse:
    status: int
    content_type: str = ""
    content_length: str = ""
    location: str = ""
    data: bytes = b""


def _resolve_dns(host: str, port: int):
    """Network dependency seam; public-address validation remains with the downloader."""
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str) -> None:
        super().__init__(host, port=port, timeout=_TIMEOUT_SECONDS)
        self._resolved_address = address

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._resolved_address, self.port),
            self.timeout,
            self.source_address,
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str) -> None:
        super().__init__(
            host,
            port=port,
            timeout=_TIMEOUT_SECONDS,
            context=ssl.create_default_context(),
        )
        self._resolved_address = address

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._resolved_address, self.port),
            self.timeout,
            self.source_address,
        )
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def fetch_public_bytes(url: str, *, max_bytes: int, deadline: float, accept: str = "*/*") -> tuple[bytes, str]:
    current_url = url
    visited: set[str] = set()
    for redirect_count in range(_MAX_REDIRECTS + 1):
        remaining_download_seconds(deadline)
        if current_url in visited:
            raise ValueError("资源 URL 重定向形成循环")
        visited.add(current_url)
        resolved = _resolve_public_url(current_url)
        response = _request_once(resolved, max_bytes=max_bytes, deadline=deadline, accept=accept)
        if response.status in _REDIRECT_STATUSES:
            if redirect_count >= _MAX_REDIRECTS:
                raise ValueError(f"资源 URL 重定向超过 {_MAX_REDIRECTS} 次")
            if not response.location:
                raise ValueError("资源 URL 重定向缺少 Location")
            current_url = urllib.parse.urljoin(current_url, response.location)
            continue
        if response.status == 206:
            raise ValueError("服务器仅返回部分资源")
        if response.status < 200 or response.status >= 300:
            raise ValueError(f"资源请求返回 HTTP {response.status}")
        return response.data, response.content_type
    raise ValueError(f"资源 URL 重定向超过 {_MAX_REDIRECTS} 次")


def _resolve_public_url(url: str) -> _ResolvedPublicUrl:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError("只允许 http/https 资源 URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("资源 URL 不允许携带用户信息")
    if not parsed.hostname:
        raise ValueError("资源 URL 缺少 host")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError("资源 URL 端口无效") from exc

    raw_host = parsed.hostname.strip()
    try:
        literal_ip = ipaddress.ip_address(raw_host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        _require_public_address(literal_ip)
        host = raw_host
        addresses = (str(literal_ip),)
    else:
        host = raw_host.encode("idna").decode("ascii")
        if host.lower() in {"localhost", "localhost.localdomain"}:
            raise ValueError("拒绝 localhost 资源 URL")
        try:
            infos = _resolve_dns(host, port)
        except socket.gaierror as exc:
            raise ValueError(f"无法解析资源 URL host: {host}") from exc
        resolved_addresses: list[str] = []
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            ip_text = str(sockaddr[0]).split("%", 1)[0]
            try:
                address = ipaddress.ip_address(ip_text)
            except ValueError as exc:
                raise ValueError("资源 URL DNS 返回无效地址") from exc
            normalized = str(address)
            if normalized not in resolved_addresses:
                resolved_addresses.append(normalized)
        if not resolved_addresses:
            raise ValueError(f"资源 URL host 未解析到地址: {host}")
        if all(_is_fake_ip_address(address) for address in resolved_addresses):
            # Transparent proxies may synthesize RFC 2544 addresses. Resolve through a
            # pinned public DoH endpoint instead of connecting to the reserved address.
            resolved_addresses = list(_resolve_hostname_via_doh(host))
        for address in resolved_addresses:
            _require_public_address(ipaddress.ip_address(address))
        addresses = tuple(resolved_addresses)
    return _ResolvedPublicUrl(parsed, host, port, addresses)


def _is_fake_ip_address(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return isinstance(parsed, ipaddress.IPv4Address) and parsed in _FAKE_IP_NETWORK


def _resolve_hostname_via_doh(host: str) -> tuple[str, ...]:
    for record_name, record_type in (("A", 1), ("AAAA", 28)):
        document = _request_doh_document(host, record_name)
        if int(document.get("Status", -1)) != 0:
            raise ValueError("安全公网 DNS 查询未成功")
        questions = document.get("Question")
        if not isinstance(questions, list) or host.lower() not in {
            str(item.get("name") or "").rstrip(".").lower()
            for item in questions
            if isinstance(item, dict)
        }:
            raise ValueError("安全公网 DNS 回应与请求不匹配")
        resolved: list[str] = []
        answers = document.get("Answer")
        if not isinstance(answers, list):
            answers = []
        for answer in answers:
            if not isinstance(answer, dict) or answer.get("type") != record_type:
                continue
            try:
                address = ipaddress.ip_address(str(answer.get("data") or ""))
            except ValueError as exc:
                raise ValueError("安全公网 DNS 返回无效地址") from exc
            _require_public_address(address)
            normalized = str(address)
            if normalized not in resolved:
                resolved.append(normalized)
            if len(resolved) >= 16:
                break
        if resolved:
            return tuple(resolved)
    raise ValueError("安全公网 DNS 未返回可用地址")


def _request_doh_document(host: str, record_type: str) -> dict[str, Any]:
    path = "/dns-query?" + urllib.parse.urlencode(
        {"name": host, "type": record_type}
    )
    last_error: Exception | None = None
    for address in _DOH_BOOTSTRAP_ADDRESSES:
        connection = _PinnedHTTPSConnection(_DOH_HOST, 443, address)
        connection.timeout = _DOH_TIMEOUT_SECONDS
        try:
            connection.request(
                "GET",
                path,
                headers={
                    "Accept": "application/dns-json",
                    "User-Agent": _REQUEST_HEADERS["User-Agent"],
                },
            )
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError(f"安全公网 DNS 返回 HTTP {response.status}")
            content_type = (
                str(response.getheader("Content-Type") or "")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            if content_type != "application/dns-json":
                raise ValueError("安全公网 DNS 返回了非 JSON 响应")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = response.read(16 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > _DOH_MAX_BYTES:
                    raise ValueError("安全公网 DNS 响应超过大小上限")
                chunks.append(chunk)
            document = json.loads(b"".join(chunks))
            if not isinstance(document, dict):
                raise ValueError("安全公网 DNS 返回格式无效")
            return document
        except (OSError, http.client.HTTPException, ValueError) as exc:
            last_error = exc
        finally:
            connection.close()
    raise ValueError("无法连接安全公网 DNS") from last_error


def _request_once(
    resolved: _ResolvedPublicUrl,
    *,
    max_bytes: int,
    deadline: float | None = None,
    accept: str = "*/*",
) -> _HttpResponse:
    deadline = time.monotonic() + DOWNLOAD_BATCH_TIMEOUT_SECONDS if deadline is None else deadline
    last_error: Exception | None = None
    for address in resolved.addresses:
        connection: http.client.HTTPConnection
        if resolved.parsed.scheme.lower() == "https":
            connection = _PinnedHTTPSConnection(resolved.host, resolved.port, address)
        else:
            connection = _PinnedHTTPConnection(resolved.host, resolved.port, address)
        try:
            apply_download_timeout(connection, deadline)
            path = urllib.parse.urlunsplit(
                ("", "", resolved.parsed.path or "/", resolved.parsed.query, "")
            )
            connection.request("GET", path, headers={**_REQUEST_HEADERS, "Accept": accept})
            apply_download_timeout(connection, deadline)
            response_socket = connection.sock
            response = connection.getresponse()
            content_type = str(response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
            content_length = str(response.getheader("Content-Length") or "").strip()
            location = str(response.getheader("Location") or "").strip()
            if response.status in _REDIRECT_STATUSES:
                return _HttpResponse(
                    status=response.status,
                    content_type=content_type,
                    content_length=content_length,
                    location=location,
                )
            if content_length:
                try:
                    announced = int(content_length)
                except ValueError:
                    raise ValueError("资源 Content-Length 无效") from None
                if announced > max_bytes:
                    raise ValueError(f"资源超过大小上限: {announced} > {max_bytes}")
            chunks: list[bytes] = []
            total = 0
            while True:
                apply_download_timeout(connection, deadline, sock=response_socket)
                chunk = response.read1(min(64 * 1024, max_bytes - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"资源超过大小上限: {total} > {max_bytes}")
                chunks.append(chunk)
            if content_length and total != announced:
                raise ValueError("资源响应长度与 Content-Length 不符")
            return _HttpResponse(
                status=response.status,
                content_type=content_type,
                content_length=content_length,
                data=b"".join(chunks),
            )
        except (OSError, http.client.HTTPException) as exc:
            last_error = exc
        finally:
            connection.close()
    raise ValueError("无法连接资源地址") from last_error


def _require_public_address(ip: ipaddress._BaseAddress) -> None:
    if not ip.is_global or ip.is_multicast:
        raise ValueError(f"拒绝非公网资源地址: {ip}")
