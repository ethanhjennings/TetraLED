#!/usr/bin/env python3
"""Entrypoint for TetraManager (TetraLED Raspberry Pi Synced DDP Player).

Runs TetraManager over HTTPS (TLS with an auto-generated local ECDSA P-256 Root CA
and server certificate) by default on --https-port (8443), and optionally runs a
minimal zero-API HTTP->HTTPS redirector on --port (8080) so existing bookmarks
automatically upgrade to HTTPS without ever accepting credentials over plaintext HTTP.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import threading

import uvicorn

from tetramanager.security import ensure_tls_certificates
from tetramanager.server import create_app

logger = logging.getLogger(__name__)


def _start_http_redirect_server(host: str, http_port: int, https_port: int) -> None:
    """Run a tiny HTTP->HTTPS 308 redirector (serves ZERO app/API routes over plaintext)."""

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.read(4096), timeout=3.0)
            req = raw.decode("latin-1", errors="ignore")
            lines = req.split("\r\n")
            req_line = lines[0] if lines else ""
            parts = req_line.split(" ")
            path = parts[1] if len(parts) >= 2 and parts[1].startswith("/") else "/"
            host_hdr = ""
            for ln in lines[1:]:
                if ln.lower().startswith("host:"):
                    host_hdr = ln.split(":", 1)[1].strip()
                    break
            # Strip any port from Host header cleanly (IPv4/hostname or [IPv6])
            if host_hdr.startswith("["):
                hostname = host_hdr.split("]", 1)[0] + "]"
            elif ":" in host_hdr:
                hostname = host_hdr.rsplit(":", 1)[0]
            else:
                hostname = host_hdr or "localhost"
            port_suffix = "" if https_port == 443 else f":{https_port}"
            location = f"https://{hostname}{port_suffix}{path}"
            resp = (
                "HTTP/1.1 308 Permanent Redirect\r\n"
                f"Location: {location}\r\n"
                "Content-Length: 0\r\n"
                "Connection: close\r\n"
                "Cache-Control: no-store\r\n"
                "\r\n"
            )
            writer.write(resp.encode("latin-1"))
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    def _thread_main() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _serve() -> None:
            server = await asyncio.start_server(handle_client, host=host, port=http_port)
            logger.info(
                "HTTP->HTTPS redirector listening on http://%s:%d -> https://...:%d",
                host,
                http_port,
                https_port,
            )
            async with server:
                await server.serve_forever()

        try:
            loop.run_until_complete(_serve())
        except Exception as exc:
            logger.warning("HTTP->HTTPS redirector on port %d stopped: %s", http_port, exc)

    t = threading.Thread(target=_thread_main, name="HttpToHttpsRedirect", daemon=True)
    t.start()


def main() -> None:
    parser = argparse.ArgumentParser(description="TetraManager — TetraLED Synced DDP Player")
    parser.add_argument("--host", default="0.0.0.0", help="Web UI bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8080, help="HTTP redirect (or plain HTTP with --no-ssl) port (default: 8080)")
    parser.add_argument("--https-port", type=int, default=8443, help="HTTPS TLS port (default: 8443)")
    parser.add_argument("--no-ssl", action="store_true", help="Disable HTTPS/TLS and serve plain HTTP on --port")
    parser.add_argument("--no-http-redirect", action="store_true", help="Do not run the HTTP->HTTPS redirector on --port")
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

    if args.no_ssl:
        app = create_app(base_dir=args.base_dir, http_port=args.port)
        app.state.engine.security.set_ssl_info({"enabled": False, "https_port": args.port})
        uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level.lower())
        return

    tls_info = ensure_tls_certificates(args.base_dir)
    app = create_app(base_dir=args.base_dir, http_port=args.https_port)
    app.state.engine.security.set_ssl_info(
        {
            "enabled": True,
            "https_port": args.https_port,
            "http_redirect_port": 0 if args.no_http_redirect else args.port,
            **tls_info,
        }
    )

    if not args.no_http_redirect and args.port and args.port != args.https_port:
        _start_http_redirect_server(args.host, args.port, args.https_port)

    logger.info(
        "Starting TetraManager HTTPS (TLS) on https://%s:%d (CA SHA-256: %s...)",
        args.host,
        args.https_port,
        tls_info["ca_sha256"][:16],
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.https_port,
        ssl_certfile=tls_info["cert_path"],
        ssl_keyfile=tls_info["key_path"],
        log_level=args.log_level.lower(),
    )


if __name__ == "__main__":
    main()
