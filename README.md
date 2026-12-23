# beszel-mcp-af

A read-only MCP server over the API of a [Beszel](https://github.com/henrygd/beszel) monitoring hub. It is for people who already run Beszel and want an AI agent or other MCP client to read system status, stats and alerts.

Started Wed 21 Oct 2026 as a private tool. This public copy was cleaned up and published, with a fresh history, on Wed 23 Dec 2026.

![An agent's questions to a made-up Beszel hub: one of three servers is nearly out of memory, one container is using most of it, and a memory alert has fired.](docs/demo.svg)

This is an independent project, not part of Beszel.

## Requirements

- Python 3.11 or newer
- [uv](https://docs.astral.sh/uv/)
- A running Beszel hub, and the email and password of a regular (not superuser) user on it
- An MCP client that speaks streamable HTTP

## Install

```bash
git clone https://github.com/alex-foster-personal/beszel-mcp-af
cd beszel-mcp-af
uv sync --locked
```

## Use

```bash
cp config.example.toml config.toml
chmod 600 config.toml
# edit config.toml: hub_url, email, password
uv run --locked beszel-mcp-af --config config.toml
```

The server runs in the foreground. MCP endpoint: `http://127.0.0.1:8765/mcp`. Health check:

```bash
curl http://127.0.0.1:8765/healthz   # ok
```

Point your client at the endpoint. In Claude Code, for example:

```bash
claude mcp add --transport http beszel http://127.0.0.1:8765/mcp
```

| Tool | Returns |
|:--|:--|
| `beszel_systems()` | Every system the user can see: name, status, host, port, live info |
| `beszel_system_stats(system, type, limit)` | Stats records of one system, newest first |
| `beszel_container_stats(system, type, limit)` | Container stats records of one system, newest first |
| `beszel_alerts(limit)` | Alert rules, and the latest `limit` alert history rows |

`system` is the exact name shown in Beszel. `type` is `1m`, `10m`, `20m`, `120m` or `480m`. `limit` is 1 to 100.
For example, a client asking for the last hour of a system at one-minute resolution calls:

```json
{"name": "beszel_system_stats", "arguments": {"system": "Example Server", "type": "1m", "limit": 60}}
```

Keys in `info`: `cpu` CPU %, `mp` memory %, `dp` disk %, `la` load average (1, 5, 15 min), `u` uptime in seconds, `t` CPU threads, `v` agent version.

## Settings

All five are required; see `config.example.toml`. A missing, unknown or invalid setting stops the server with exit code 2.

## How it works

The server signs in to the hub's PocketBase API as your user and reuses the token for up to an hour. Each tool call is answered with GET requests to the record lists, so the hub's access rules decide what is visible. Results, including hub errors, are cached for 30 seconds. It listens on `127.0.0.1` only and rejects MCP requests whose `Host` header is not in `allowed_hosts` (`/healthz` answers any host).

## Security

The MCP endpoint has no authentication: any process on the same machine can use it. If you publish it through a proxy or private network, restrict access there and add the public host name to `allowed_hosts`.

## Test

```bash
uv run --locked --extra dev pytest -q
uv run --locked --extra dev ruff check .
uv run --locked --extra dev mypy
```

## Uninstall

Stop the server with Ctrl-C and delete the folder. It installs no service. If you added it to an MCP client, remove that entry (`claude mcp remove beszel`).

## Known gaps

- The tests use an in-memory stand-in for the hub. They do not check compatibility with any real Beszel release. The API calls were written for Beszel 0.21.0.
- No pagination: one page only, so at most 500 systems and 100 alert rules are returned.
- A password changed on the hub, or a revoked token, is only noticed when the token is renewed or the server restarts.
- The password is stored in plain text in the config file. There is no support for two-factor or single sign-on accounts.
- No stdio transport.

## Licence

Apache-2.0, see [LICENSE](LICENSE). Copyright 2026 Alex Foster. Beszel is a separate project under the MIT licence; none of its code is included here.
