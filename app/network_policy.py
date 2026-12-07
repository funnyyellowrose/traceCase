"""B15 project policy and per-execution, DNS-pinned browser egress proxy."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import secrets
import socket
from contextlib import suppress
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import h11
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.config import get_settings

_PRIVATE = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "fc00::/7", "::1/128"))
KEY_PREFIX = "browser_network_policy:"


class NetworkPolicyError(RuntimeError):
    def __init__(self, code="BROWSER_NETWORK_POLICY_INVALID"):
        super().__init__(code)


def origin(url: str) -> str:
    """Canonical exact scheme/host/port; patterns and userinfo are never accepted."""
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() or ord(c) < 32 for c in url):
        raise ValueError("invalid HTTP(S) origin")
    parsed = urlsplit(url)
    scheme = {"ws": "http", "wss": "https"}.get(parsed.scheme, parsed.scheme)
    if (scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or any(c in parsed.hostname for c in "*%\\")):
        raise ValueError("invalid HTTP(S) origin")
    host = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    if not host or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789.-:" for c in host):
        raise ValueError("invalid hostname")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    if not 1 <= port <= 65535:
        raise ValueError("invalid port")
    if ":" in host:
        ipaddress.IPv6Address(host)
        host = f"[{host}]"
    return f"{scheme}://{host}" + (f":{port}" if port != (443 if scheme == "https" else 80) else "")


class PolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowed_origins: list[str] = Field(default_factory=list, max_length=32)
    allowed_private_networks: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("allowed_origins")
    @classmethod
    def origins(cls, values):
        result = []
        for value in values:
            parsed = urlsplit(value)
            if parsed.scheme not in ("http", "https") or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
                raise ValueError("origins must contain only HTTP(S) scheme, host and optional port")
            result.append(origin(value))
        return sorted(set(result))

    @field_validator("allowed_private_networks")
    @classmethod
    def networks(cls, values):
        result = []
        for value in values:
            network = ipaddress.ip_network(value, strict=True)
            if not any(network.version == parent.version and network.subnet_of(parent)
                       for parent in _PRIVATE):
                raise ValueError("only explicit RFC1918, loopback and ULA subnets may be authorized")
            result.append(str(network))
        return sorted(set(result))


async def load_policy(session, project_id):
    from app.settings_store import get_setting

    raw = await get_setting(session, f"{KEY_PREFIX}{project_id}")
    try:
        return PolicyInput.model_validate_json(raw).model_dump() if raw else PolicyInput().model_dump()
    except ValueError:
        raise NetworkPolicyError() from None


class RuntimePolicy(PolicyInput):
    # The configured base target is added to at most 32 explicitly granted origins.
    allowed_origins: list[str] = Field(default_factory=list, max_length=33)


def compile_policy(base_url, policy=None):
    try:
        data = RuntimePolicy.model_validate(policy or {}).model_dump()
        if base_url:
            data["allowed_origins"] = sorted(set([*data["allowed_origins"], origin(base_url)]))
        return RuntimePolicy.model_validate(data).model_dump()
    except ValueError:
        raise NetworkPolicyError() from None


def policy_hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def allowed_address(address, networks):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_unspecified or ip.is_link_local or ip.is_multicast or (ip.is_reserved and not ip.is_loopback):
        return False
    if ip.is_global:
        return True
    return any(ip.version == net.version and ip in net for net in networks)


@dataclass
class EgressProxy:
    policy: dict
    enabled: bool = True
    server: asyncio.Server | None = None
    tasks: set = field(default_factory=set)
    writers: set = field(default_factory=set)
    blocked: list = field(default_factory=list)
    blocked_count: int = 0
    connected: int = 0
    _token: str = field(default_factory=lambda: secrets.token_urlsafe(24), repr=False)
    _closing: bool = False

    def __post_init__(self):
        self.policy = compile_policy(None, self.policy)
        self.origins = frozenset(self.policy["allowed_origins"])
        self.networks = tuple(ipaddress.ip_network(n) for n in self.policy["allowed_private_networks"])

    def permits(self, url):
        try:
            return origin(url) in self.origins
        except ValueError:
            return False

    def deny(self, reason, url=""):
        self.blocked_count += 1
        if len(self.blocked) < 24:
            try:
                target = origin(url)
            except ValueError:
                target = "[invalid target]"
            event = {"reason": reason, "origin": target}
            if event not in self.blocked:
                self.blocked.append(event)

    def summary(self):
        return {"mode": "enforce" if self.enabled else "development", "policy_hash": policy_hash(self.policy),
                "policy": {key: list(values) for key, values in self.policy.items()},
                "connected": self.connected, "blocked_count": self.blocked_count,
                "blocked": list(self.blocked)}

    async def start(self):
        if self.enabled:
            self.server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=32768)
        return self

    def browser_options(self):
        if not self.enabled:
            return {}
        port = self.server.sockets[0].getsockname()[1]
        return {"proxy": {"server": f"http://127.0.0.1:{port}", "bypass": "<-loopback>",
                          "username": "tracecase", "password": self._token},
                "allowed_domains": list(self.origins) or ["https://no-target.invalid"],
                "args": ["--proxy-bypass-list=<-loopback>", "--disable-quic", "--disable-http2", "--dns-prefetch-disable",
                         "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]}

    async def close(self):
        self._closing = True
        if self.server:
            self.server.close()
        for writer in list(self.writers):
            writer.close()
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
        if self.server:
            await self.server.wait_closed()
        self.tasks.clear()
        self.writers.clear()

    def _accept(self, reader, writer):
        if self._closing or len(self.tasks) >= 64:
            writer.close()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _open(self, url):
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
        infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM), 5)
        addresses = list(dict.fromkeys(info[4][0] for info in infos))
        # Reject the entire mixed answer; never fall back to a disallowed DNS address.
        if not addresses or any(not allowed_address(ip, self.networks) for ip in addresses):
            self.deny("address_denied", url)
            raise NetworkPolicyError("BROWSER_NETWORK_POLICY_BLOCKED")
        if self.server and port == self.server.sockets[0].getsockname()[1] and any(
                ipaddress.ip_address(ip).is_loopback for ip in addresses):
            self.deny("proxy_recursion_denied", url)
            raise NetworkPolicyError("BROWSER_NETWORK_POLICY_BLOCKED")
        last = None
        for address in addresses:
            try:
                # Numeric IP prevents a second DNS lookup / DNS rebinding at connect.
                reader, writer = await asyncio.wait_for(asyncio.open_connection(address, port), 5)
                self.writers.add(writer)
                self.connected += 1
                return reader, writer
            except OSError as exc:
                last = exc
        raise OSError("authorized target unavailable") from last

    async def _handle(self, reader, writer):
        self.writers.add(writer)
        upstream = None
        conn = h11.Connection(h11.SERVER, max_incomplete_event_size=16384)
        try:
            async with asyncio.timeout(10):
                event = await self._event(reader, conn)
            if not isinstance(event, h11.Request):
                return
            headers = {key.lower(): val for key, val in event.headers}
            expected = b"Basic " + base64.b64encode(f"tracecase:{self._token}".encode())
            if not secrets.compare_digest(headers.get(b"proxy-authorization", b""), expected):
                writer.write(b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="TraceCase"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                await writer.drain()
                return
            connect = event.method == b"CONNECT"
            target = event.target.decode("ascii")
            url = f"https://{target}" if connect else target
            http_connect = f"http://{target}" if connect else ""
            if not self.permits(url) and not (connect and self.permits(http_connect)):
                self.deny("origin_denied", url)
                raise NetworkPolicyError("BROWSER_NETWORK_POLICY_BLOCKED")
            normalized = origin(url)
            if connect and target != urlsplit(normalized).netloc and target != urlsplit(normalized).netloc + ":443":
                raise ValueError("invalid CONNECT authority")
            if connect:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                buffered = conn.trailing_data[0]
                async with asyncio.timeout(10):
                    while len(buffered) < 3:
                        more = await reader.read(16384)
                        if not more:
                            raise ValueError("empty CONNECT tunnel")
                        buffered += more
                tls = buffered[:2] == b"\x16\x03"
                tunnel_url = normalized if tls else origin(http_connect)
                if not self.permits(tunnel_url):
                    self.deny("tunnel_protocol_denied", tunnel_url)
                    raise NetworkPolicyError("BROWSER_NETWORK_POLICY_BLOCKED")
                if not tls:
                    # Chromium also uses CONNECT for ws://. Validate the HTTP upgrade
                    # before opening the target; arbitrary plaintext tunnels are denied.
                    ws_conn = h11.Connection(h11.SERVER, max_incomplete_event_size=16384)
                    ws_conn.receive_data(buffered)
                    async with asyncio.timeout(10):
                        request = await self._event(reader, ws_conn)
                    if not isinstance(request, h11.Request):
                        raise ValueError("invalid WebSocket request")
                    ws_headers = {k.lower(): v for k, v in request.headers}
                    if (request.method != b"GET" or ws_headers.get(b"upgrade", b"").lower() != b"websocket"
                            or origin("http://" + ws_headers.get(b"host", b"").decode("ascii")) != tunnel_url
                            or not request.target.startswith(b"/") or request.target.startswith(b"//")):
                        self.deny("plaintext_tunnel_denied", tunnel_url)
                        raise NetworkPolicyError("BROWSER_NETWORK_POLICY_BLOCKED")
                    ws_client = h11.Connection(h11.CLIENT)
                    ws_filtered = [(k, v) for k, v in request.headers
                                   if k.lower() not in (b"proxy-authorization", b"proxy-connection")]
                    buffered = ws_client.send(h11.Request(method=b"GET", target=request.target, headers=ws_filtered))
                    async with asyncio.timeout(10):
                        ending = await self._event(reader, ws_conn)
                    if not isinstance(ending, h11.EndOfMessage):
                        raise ValueError("WebSocket request body denied")
                    buffered += ws_client.send(ending) + ws_conn.trailing_data[0]
                remote_reader, upstream = await self._open(tunnel_url)
                if buffered:
                    upstream.write(buffered)
                    await upstream.drain()
                await self._tunnel(reader, writer, remote_reader, upstream)
            else:
                remote_reader, upstream = await self._open(normalized)
                parsed = urlsplit(url)
                # Parse and re-encode HTTP using h11; never forward proxy credentials.
                client = h11.Connection(h11.CLIENT)
                filtered = [(k, v) for k, v in event.headers if k.lower() not in (
                    b"proxy-authorization", b"proxy-connection", b"connection", b"host")]
                websocket = headers.get(b"upgrade", b"").lower() == b"websocket"
                filtered.extend([(b"host", urlsplit(normalized).netloc.encode()),
                                 (b"connection", b"Upgrade" if websocket else b"close")])
                path = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
                upstream.write(client.send(h11.Request(method=event.method, target=path.encode("ascii"), headers=filtered)))
                await upstream.drain()
                while True:
                    async with asyncio.timeout(30):
                        body = await self._event(reader, conn)
                    if isinstance(body, (h11.Data, h11.EndOfMessage)):
                        upstream.write(client.send(body))
                        await upstream.drain()
                    else:
                        raise ValueError("invalid request body")
                    if isinstance(body, h11.EndOfMessage):
                        break
                # One HTTP message per upstream connection; pipelined requests cannot escape ACLs.
                if websocket:
                    await self._tunnel(reader, writer, remote_reader, upstream)
                else:
                    await self._copy(remote_reader, writer)
        except NetworkPolicyError:
            with suppress(Exception):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
        except (OSError, ValueError, TimeoutError, h11.ProtocolError, UnicodeError):
            with suppress(Exception):
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
        finally:
            for stream in (upstream, writer):
                if stream:
                    stream.close()
                    self.writers.discard(stream)
                    with suppress(Exception):
                        await stream.wait_closed()

    @staticmethod
    async def _event(reader, conn):
        while True:
            event = conn.next_event()
            if event is not h11.NEED_DATA:
                return event
            data = await reader.read(16384)
            conn.receive_data(data)
            if not data:
                event = conn.next_event()
                if event is h11.NEED_DATA:
                    raise ValueError("incomplete request")
                return event

    @staticmethod
    async def _copy(reader, writer):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()

    async def _tunnel(self, reader, writer, remote_reader, upstream):
        tasks = [asyncio.create_task(self._copy(reader, upstream)),
                 asyncio.create_task(self._copy(remote_reader, writer))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def make_proxy(base_url, policy=None):
    return EgressProxy(compile_policy(base_url, policy),
                       enabled=get_settings().browser_network_mode == "enforce")
