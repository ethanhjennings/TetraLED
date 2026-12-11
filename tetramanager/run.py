#!/usr/bin/env python3
"""Entrypoint for TetraManager (TetraLED Raspberry Pi Synced DDP Player)."""

from __future__ import annotations

import argparse
import logging
import os

import uvicorn

from tetramanager.server import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="TetraManager — TetraLED Synced DDP Player")
    parser.add_argument("--host", default="0.0.0.0", help="Web UI bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8080, help="Web UI HTTP port (default: 8080)")
    parser.add_argument(
        "--base-dir",
        default=os.path.dirname(os.path.abspath(__file__)),
        help="Directory for config/ and data/ folders",
    )
    parser.add_argument("--log-level", default="INFO", help="Logging level (DEBUG, INFO, WARNING)")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    app = create_app(base_dir=args.base_dir, http_port=args.port)
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level.lower())


if __name__ == "__main__":
    main()
