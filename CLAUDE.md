# Notes for coding agents

- All code is in `src/beszel_mcp_af/server.py`; tests in `tests/test_server.py` use an in-memory hub.
- Keep it read-only: no tool may write to the hub. The only POST is the sign-in.
- Keep the bind address loopback. Do not add setting fallbacks; a missing setting is an error.
- Never place an unchecked string in a PocketBase filter: only an allow-listed `type` and a validated record id.
- Check: `uv run --locked --extra dev pytest -q`, then `ruff check .` and `mypy` the same way.
- Never commit `config.toml`.
