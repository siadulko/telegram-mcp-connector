"""Logging to stderr only.

The MCP stdio transport owns stdout: anything else printed there corrupts the
protocol stream. So every log line goes to stderr.
"""

from __future__ import annotations

import logging
import sys


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # Libraries are chatty at INFO (every HTTP request); keep them quiet unless
    # we're debugging. Our own modules log what matters, including token usage.
    if level != "DEBUG":
        for name in ("telethon", "httpx", "httpx2", "anthropic"):
            logging.getLogger(name).setLevel(logging.WARNING)
