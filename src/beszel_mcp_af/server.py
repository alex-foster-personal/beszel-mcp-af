"""Read-only Beszel hub reads (systems, stats, containers, alerts) as MCP tools over streamable HTTP.

Every tool reads the hub's PocketBase REST API with GET, signed in as a regular (non-superuser) account,
so the hub's own access rules bound what it can see. The only POST is the sign-in. No tool writes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from starlette.requests import Request
from starlette.responses import PlainTextResponse

# ----- config
BIND_HOST = "127.0.0.1"  # the server has no authentication of its own, so loopback only
CACHE_TTL_S = 30.0  # identical reads inside this window share one hub request
HUB_TIMEOUT_S = 20.0
TOKEN_TTL_S = 3600.0  # re-sign-in well before PocketBase's auth token expires
SERVER_NAME = "beszel"
HEALTH_PATH = "/healthz"  # liveness only: never reaches the hub
AUTH_PATH = "/api/collections/users/auth-with-password"  # the regular account, never _superusers
STAT_TYPES = ("1m", "10m", "20m", "120m", "480m")  # Beszel's record windows
StatType = Literal["1m", "10m", "20m", "120m", "480m"]
MAX_LIMIT = 100
MAX_SYSTEMS = 500
ID_PATTERN = re.compile(r"[A-Za-z0-9]+")  # a record id, the only hub value placed in a filter
CONFIG_KEYS = ("hub_url", "email", "password", "port", "allowed_hosts")
SYSTEM_FIELDS = "id,name,status,host,port,info,updated"
INFO_GLOSSARY = ("info keys: cpu %, mp memory %, dp disk %, la load average (1/5/15 min), u uptime s, "
                 "t CPU threads, v agent version")
READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)


class ConfigError(Exception):
    """A missing or invalid setting: the server refuses to start (exit 2)."""


def _is_http_url(value: str) -> bool:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        return False
    return url.scheme in ("http", "https") and bool(url.host) and (url.port is None or 1 <= url.port <= 65535)


@dataclass(frozen=True)
class Cfg:
    hub_url: str  # Beszel hub base URL, e.g. http://127.0.0.1:8090
    email: str  # a regular hub user, not a superuser
    password: str = field(repr=False)
    port: int
    allowed_hosts: tuple[str, ...]  # Host header values the transport accepts

    @classmethod
    def from_file(cls, path: Path) -> Cfg:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read {path}: {exc}") from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path} is not valid TOML: {exc}") from exc
        missing = [key for key in CONFIG_KEYS if data.get(key) in (None, "", [])]
        if missing:
            raise ConfigError(f"{path} is missing {', '.join(missing)} (see config.example.toml)")
        unknown = sorted(set(data) - set(CONFIG_KEYS))
        if unknown:
            raise ConfigError(f"{path} has unknown settings: {', '.join(unknown)}")
        for key in ("hub_url", "email", "password"):
            if not isinstance(data[key], str):
                raise ConfigError(f"{path}: {key} must be a string")
        if not _is_http_url(data["hub_url"]):
            raise ConfigError(f"{path}: hub_url must be an http:// or https:// URL with a host")
        port, hosts = data["port"], data["allowed_hosts"]
        if type(port) is not int or not 1 <= port <= 65535:
            raise ConfigError(f"{path}: port must be a whole number from 1 to 65535")
        if not isinstance(hosts, list) or not all(isinstance(h, str) and h for h in hosts):
            raise ConfigError(f"{path}: allowed_hosts must be a list of strings")
        return cls(data["hub_url"].rstrip("/"), data["email"], data["password"], port, tuple(hosts))


# ----- hub reads
class HubError(Exception):
    """The hub refused or answered something that is not a record list."""


@dataclass
class Hub:
    """Signs in once per TOKEN_TTL_S and GETs PocketBase record lists."""

    cfg: Cfg
    clock: Callable[[], float] = time.monotonic
    transport: httpx.AsyncBaseTransport | None = None  # tests pass an in-memory hub
    _token: tuple[float, str] | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def _sign_in(self, client: httpx.AsyncClient) -> str:
        async with self._lock:
            if self._token is None or self.clock() - self._token[0] >= TOKEN_TTL_S:
                response = await client.post(self.cfg.hub_url + AUTH_PATH,
                                             json={"identity": self.cfg.email, "password": self.cfg.password})
                if response.status_code != 200:
                    raise HubError(f"hub refused the sign-in of {self.cfg.email} (HTTP {response.status_code})")
                try:
                    token = str(response.json()["token"])
                except (ValueError, KeyError, TypeError) as exc:
                    raise HubError(f"hub {AUTH_PATH} answered 200 but without a token") from exc
                self._token = (self.clock(), token)
            return self._token[1]

    async def records(self, collection: str, params: dict[str, str]) -> list[dict[str, Any]]:
        path = f"/api/collections/{collection}/records"
        try:
            async with httpx.AsyncClient(timeout=HUB_TIMEOUT_S, transport=self.transport) as client:
                token = await self._sign_in(client)
                response = await client.get(self.cfg.hub_url + path, params=params,
                                            headers={"Authorization": token})
        except httpx.HTTPError as exc:
            raise HubError(f"hub {path}: {type(exc).__name__}: {exc}") from exc
        if response.status_code != 200:
            raise HubError(f"hub {path} answered HTTP {response.status_code}: {response.text[:200]!r}")
        try:
            return list(response.json()["items"])
        except (ValueError, KeyError, TypeError) as exc:
            raise HubError(f"hub {path} answered 200 but not a record list: {response.text[:200]!r}") from exc


# ----- cache
@dataclass
class TtlCache:
    """Serialises reads per key and reuses one outcome (records or HubError) for ttl_s seconds."""

    ttl_s: float = CACHE_TTL_S
    clock: Callable[[], float] = time.monotonic
    _locks: dict[tuple[str, ...], asyncio.Lock] = field(default_factory=dict)
    _held: dict[tuple[str, ...], tuple[float, list[dict[str, Any]] | HubError]] = field(default_factory=dict)

    async def get(self, key: tuple[str, ...],
                  load: Callable[[], Awaitable[list[dict[str, Any]]]]) -> list[dict[str, Any]]:
        async with self._locks.setdefault(key, asyncio.Lock()):
            held = self._held.get(key)
            if held is None or self.clock() - held[0] >= self.ttl_s:
                try:
                    outcome: list[dict[str, Any]] | HubError = await load()
                except HubError as exc:
                    outcome = exc
                held = (self.clock(), outcome)
                self._held[key] = held
        if isinstance(held[1], HubError):
            raise ToolError(str(held[1]))
        return held[1]


# ----- server
def _limit(value: int) -> int:
    if not 1 <= value <= MAX_LIMIT:
        raise ToolError(f"limit {value} is outside 1..{MAX_LIMIT}")
    return value


def _tool_result(payload: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))], structured_content=payload)


def create_server(cfg: Cfg, cache: TtlCache, hub: Hub | None = None) -> MCPServer:
    reader = hub or Hub(cfg)
    server: MCPServer = MCPServer(SERVER_NAME, version=version("beszel-mcp-af"), instructions=(
        "Read-only view of a Beszel hub: monitored systems with live CPU, memory, disk and load, "
        f"their stats history, container stats and alerts. Results are cached {CACHE_TTL_S:.0f} s. {INFO_GLOSSARY}."))

    async def read(collection: str, **params: str) -> list[dict[str, Any]]:
        key = (collection, *(f"{k}={v}" for k, v in sorted(params.items())))
        return await cache.get(key, lambda: reader.records(collection, params))

    async def systems() -> list[dict[str, Any]]:
        return await read("systems", sort="name", perPage=str(MAX_SYSTEMS), fields=SYSTEM_FIELDS)

    async def system_id(name: str) -> str:
        known = await systems()
        for system in known:
            if system["name"] == name:
                sid = str(system["id"])
                if not ID_PATTERN.fullmatch(sid):
                    raise ToolError(f"hub returned an unexpected id for system {name!r}")
                return sid
        raise ToolError(f"no system named {name!r}; known: {', '.join(s['name'] for s in known) or '(none)'}")

    @server.tool(description=f"Every monitored system: name, status (up/down/paused/pending), host and live info. "
                             f"{INFO_GLOSSARY}.", annotations=READ_ONLY)
    async def beszel_systems() -> CallToolResult:
        return _tool_result({"systems": await systems()})

    @server.tool(description=("Stats records of one system, newest first, for one window type (1m, 10m, 20m, "
                              "120m, 480m): CPU, memory, swap, disk, disk I/O, network, load, temperatures."),
                 annotations=READ_ONLY)
    async def beszel_system_stats(system: str, type: StatType, limit: int) -> CallToolResult:
        if type not in STAT_TYPES:
            raise ToolError(f"type {type!r} is not one of {', '.join(STAT_TYPES)}")
        sid, size = await system_id(system), _limit(limit)
        records = await read("system_stats", filter=f"system='{sid}' && type='{type}'", sort="-created",
                             perPage=str(size))
        return _tool_result({"system": system, "type": type, "records": records})

    @server.tool(description="Container stats records of one system, newest first (per-container CPU, memory, "
                             "network), for one window type.", annotations=READ_ONLY)
    async def beszel_container_stats(system: str, type: StatType, limit: int) -> CallToolResult:
        if type not in STAT_TYPES:
            raise ToolError(f"type {type!r} is not one of {', '.join(STAT_TYPES)}")
        sid, size = await system_id(system), _limit(limit)
        records = await read("container_stats", filter=f"system='{sid}' && type='{type}'", sort="-created",
                             perPage=str(size))
        return _tool_result({"system": system, "type": type, "records": records})

    @server.tool(description="Alert rules the account has set, and the latest alert history (triggered and "
                             "resolved alerts), newest first.", annotations=READ_ONLY)
    async def beszel_alerts(limit: int) -> CallToolResult:
        size = _limit(limit)
        rules = await read("alerts", sort="name", perPage=str(MAX_LIMIT))
        history = await read("alerts_history", sort="-created", perPage=str(size))
        return _tool_result({"alerts": rules, "history": history})

    @server.custom_route(HEALTH_PATH, methods=["GET"])
    async def healthz(_: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    return server


def build_app(cfg: Cfg, cache: TtlCache | None = None, hub: Hub | None = None) -> Any:
    server = create_server(cfg, cache or TtlCache(), hub)
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=list(cfg.allowed_hosts))
    return server.streamable_http_app(stateless_http=True, json_response=True,
                                      transport_security=security, host=BIND_HOST)


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    parser = argparse.ArgumentParser(prog="beszel-mcp-af", description="Read-only MCP server for a Beszel hub.")
    parser.add_argument("--config", required=True, type=Path, help="TOML settings file, see config.example.toml")
    args = parser.parse_args(argv)
    try:
        cfg = Cfg.from_file(args.config)
    except ConfigError as exc:
        print(f"[ERROR] beszel-mcp-af: {exc}", file=sys.stderr, flush=True)
        return 2
    uvicorn.run(build_app(cfg), host=BIND_HOST, port=cfg.port, log_level="info")
    return 0
