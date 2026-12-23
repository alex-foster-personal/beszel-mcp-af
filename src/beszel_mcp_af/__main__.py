"""`python -m beszel_mcp_af --config config.toml`."""

from __future__ import annotations

import sys

from beszel_mcp_af.server import main

if __name__ == "__main__":
    sys.exit(main())
