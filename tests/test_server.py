"""The MCP tools against an in-memory stand-in for the Beszel hub API. No network, no real hub."""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.client.client import Client
from starlette.testclient import TestClient

from beszel_mcp_af import server as srv

ROOT = Path(__file__).parent.parent
PASSWORD = secrets.token_hex(16)  # made up on each run
CFG = srv.Cfg("http://hub.example.com", "monitor@example.com", PASSWORD, 8765, ("127.0.0.1:*",))
SYSTEM = {"id": "abc123", "name": "Example Server", "status": "up", "info": {"cpu": 1.5}}


class FakeHub:
    """Answers the sign-in and record-list requests, and remembers what it was asked."""

    def __init__(self, sign_in: int = 200, listing: httpx.Response | None = None) -> None:
        self.sign_in, self.listing = sign_in, listing
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == srv.AUTH_PATH:
            return httpx.Response(self.sign_in, json={"token": "test-token"})
        if self.listing is not None:
            return self.listing
        collection = request.url.path.split("/")[3]
        items = [SYSTEM] if collection == "systems" else [{"id": "r1", "collection": collection}]
        return httpx.Response(200, json={"items": items})

    def hub(self) -> srv.Hub:
        return srv.Hub(CFG, transport=httpx.MockTransport(self))


def _calls(fake: FakeHub, *calls: tuple[str, dict[str, Any]]) -> list[Any]:
    async def run() -> list[Any]:
        async with Client(srv.create_server(CFG, srv.TtlCache(), fake.hub())) as client:
            return [await client.call_tool(name, args) for name, args in calls]

    return asyncio.run(run())


def test_systems_are_returned_with_the_token_and_cached() -> None:
    fake = FakeHub()
    first, second = _calls(fake, ("beszel_systems", {}), ("beszel_systems", {}))
    assert first.structured_content == second.structured_content == {"systems": [SYSTEM]}
    assert [r.method for r in fake.requests] == ["POST", "GET"]
    assert fake.requests[1].headers["Authorization"] == "test-token"


@pytest.mark.parametrize(("tool", "collection"), [("beszel_system_stats", "system_stats"),
                                                  ("beszel_container_stats", "container_stats")])
def test_stats_filter_by_system_id_and_window(tool: str, collection: str) -> None:
    fake = FakeHub()
    (result,) = _calls(fake, (tool, {"system": "Example Server", "type": "10m", "limit": 5}))
    assert not result.is_error
    assert result.structured_content["records"] == [{"id": "r1", "collection": collection}]
    params = fake.requests[-1].url.params
    assert params["filter"] == "system='abc123' && type='10m'"
    assert (params["sort"], params["perPage"]) == ("-created", "5")


def test_alerts_return_rules_and_history() -> None:
    fake = FakeHub()
    (result,) = _calls(fake, ("beszel_alerts", {"limit": 3}))
    assert result.structured_content == {"alerts": [{"id": "r1", "collection": "alerts"}],
                                         "history": [{"id": "r1", "collection": "alerts_history"}]}
    history = fake.requests[-1].url.params
    assert (history["sort"], history["perPage"]) == ("-created", "3")


def test_a_hostile_name_never_reaches_a_filter() -> None:
    fake = FakeHub()
    (result,) = _calls(fake, ("beszel_system_stats", {"system": "x' || system!='", "type": "1m", "limit": 1}))
    assert result.is_error and "Example Server" in result.content[0].text
    assert all("filter" not in r.url.params for r in fake.requests)


@pytest.mark.parametrize(("args", "message"), [
    ({"system": "Example Server", "type": "1m", "limit": 0}, "outside"),
    ({"system": "Example Server", "type": "1m", "limit": srv.MAX_LIMIT + 1}, "outside"),
    ({"system": "Example Server", "type": "5m", "limit": 1}, "type"),
])
def test_bad_arguments_are_refused(args: dict[str, Any], message: str) -> None:
    (result,) = _calls(FakeHub(), ("beszel_system_stats", args))
    assert result.is_error and message in result.content[0].text


def test_a_refused_sign_in_names_the_account_never_the_password() -> None:
    (result,) = _calls(FakeHub(sign_in=400), ("beszel_systems", {}))
    text = result.content[0].text
    assert result.is_error and CFG.email in text and PASSWORD not in text


@pytest.mark.parametrize("answer", [httpx.Response(500, text="boom"), httpx.Response(200, text="<html>")])
def test_a_bad_hub_answer_is_an_error_naming_the_path(answer: httpx.Response) -> None:
    (result,) = _calls(FakeHub(listing=answer), ("beszel_systems", {}))
    assert result.is_error and "/api/collections/systems/records" in result.content[0].text


def _filled_example() -> str:
    """config.example.toml as a user would complete it."""
    text = (ROOT / "config.example.toml").read_text(encoding="utf-8")
    return text.replace('password = ""', f'password = "{PASSWORD}"')


def test_the_completed_example_config_loads(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(_filled_example(), encoding="utf-8")
    cfg = srv.Cfg.from_file(path)
    assert (cfg.port, cfg.password) == (8765, PASSWORD) and PASSWORD not in repr(cfg)


def test_the_unedited_example_config_is_refused() -> None:
    with pytest.raises(srv.ConfigError, match="missing password"):
        srv.Cfg.from_file(ROOT / "config.example.toml")


@pytest.mark.parametrize(("old", "new", "message"), [
    ('email = "monitor@example.com"', "", "email"),
    ("port = 8765", 'port = "8765"', "port"),
    ("port = 8765", "port = 8765\nbind = 1", "unknown"),
    ('"http://127.0.0.1:8090"', '"127.0.0.1:8090"', "hub_url"),
    ('"http://127.0.0.1:8090"', '"http://"', "hub_url"),
    ('"http://127.0.0.1:8090"', '"http://hub.example.com:port"', "hub_url"),
    ('"http://127.0.0.1:8090"', '"http://hub.example.com:99999"', "hub_url"),
])
def test_a_bad_config_exits_2_naming_the_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], old: str, new: str, message: str
) -> None:
    path = tmp_path / "config.toml"
    assert old in _filled_example()
    path.write_text(_filled_example().replace(old, new), encoding="utf-8")
    assert srv.main(["--config", str(path)]) == 2
    assert message in capsys.readouterr().err


def test_http_app_serves_health_and_mcp_and_rejects_foreign_hosts() -> None:
    fake = FakeHub()
    headers = {"accept": "application/json, text/event-stream"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "beszel_systems", "arguments": {}}}
    with TestClient(srv.build_app(CFG, hub=fake.hub()), base_url="http://127.0.0.1:8765") as client:
        assert client.get("/healthz").text == "ok" and fake.requests == []
        good = client.post("/mcp", headers=headers, json=body)
        assert good.status_code == 200 and good.json()["result"]["structuredContent"] == {"systems": [SYSTEM]}
        foreign = {**headers, "host": "other.example.com"}
        assert client.post("/mcp", headers=foreign, json=body).status_code == 421
        assert client.get("/healthz", headers=foreign).text == "ok"
