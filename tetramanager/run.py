#!/usr/bin/env python3
"""Entrypoint for TetraManager (TetraLED Raspberry Pi Synced DDP Player).

Runs TetraManager over HTTPS (TLS) by default on --https-port (8443, or 443 once
unprivileged port binding is enabled via setup_port443.sh), supporting:
- Auto-generated local ECDSA P-256 Root CA & server cert for LAN IP / localhost access.
- Optional custom domain + Let's Encrypt trusted certificate served dynamically via
  OpenSSL SNI callback with zero-downtime hot reload on issuance or auto-renewal.
- Zero-API HTTP->HTTPS 308 redirector on --port (and optional --extra-http-redirect-port)
  so existing bookmarks automatically upgrade to HTTPS without plaintext auth exposure.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import threading
from typing import Callable, Dict, Optional

import uvicorn

from tetramanager.acme_tls import normalize_domain
from tetramanager.security import ensure_tls_certificates
from tetramanager.server import create_app

logger = logging.getLogger(__name__)


def _can_bind_tcp(host: str, port: int) -> bool:
    """Test whether the current user can bind `host:port` (e.g. port 443/80)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        return True
    except PermissionError:
        return False
    except OSError:
        # Address already in use or other error -> let real bind report it
        return True
    finally:
        s.close()


def _start_http_redirect_server(
    host: str,
    http_port: int,
    https_port: int,
    get_domain_config: Optional[Callable[[bool], Dict[str, object]]] = None,
) -> None:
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

            # Optionally redirect HTTP LAN IP visits straight to the configured trusted custom domain
            if get_domain_config is not None:
                try:
                    dcfg = get_domain_config(False)
                    if dcfg.get("enabled") and dcfg.get("redirect_http_to_domain"):
                        custom_dom = normalize_domain(str(dcfg.get("domain") or ""))
                        if custom_dom:
                            hostname = custom_dom
                except Exception:
                    pass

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
                "HTTP->HTTPS redirector listening on http://%s:%d -> https://...%s",
                host,
                http_port,
                "" if https_port == 443 else f":{https_port}",
            )
            async with server:
                await server.serve_forever()

        try:
            loop.run_until_complete(_serve())
        except Exception as exc:
            logger.warning("HTTP->HTTPS redirector on port %d stopped: %s", http_port, exc)

    t = threading.Thread(target=_thread_main, name=f"HttpToHttpsRedirect:{http_port}", daemon=True)
    t.start()


def main() -> None:
    parser = argparse.ArgumentParser(description="TetraManager — TetraLED Synced DDP Player")
    parser.add_argument("--host", default="0.0.0.0", help="Web UI bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8080, help="HTTP redirect (or plain HTTP with --no-ssl) port (default: 8080)")
    parser.add_argument("--https-port", type=int, default=8443, help="HTTPS TLS port (default: 8443; use 443 after setup_port443.sh)")
    parser.add_argument("--extra-http-redirect-port", type=int, default=0, help="Optional extra HTTP redirect port (e.g. 8080 when primary is 80/443)")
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

    https_port = args.https_port
    http_port = args.port
    if https_port < 1024 and not _can_bind_tcp(args.host, https_port):
        logger.warning(
            "Cannot bind privileged HTTPS port %d as non-root (run setup_port443.sh once); falling back to 8443/8080",
            https_port,
        )
        https_port = 8443
        if http_port < 1024:
            http_port = 8080

    tls_info = ensure_tls_certificates(args.base_dir)
    app = create_app(base_dir=args.base_dir, http_port=https_port)
    engine = app.state.engine
    engine.tls_router.reload_contexts()

    engine.security.set_ssl_info(
        {
            "enabled": True,
            "https_port": https_port,
            "http_redirect_port": 0 if args.no_http_redirect else http_port,
            **tls_info,
        }
    )

    if not args.no_http_redirect and http_port and http_port != https_port:
        if http_port >= 1024 or _can_bind_tcp(args.host, http_port):
            _start_http_redirect_server(args.host, http_port, https_port, engine.security.get_domain_config)
        else:
            logger.warning("Skipping HTTP redirect on privileged port %d (no bind permission)", http_port)

    extra_redir = int(args.extra_http_redirect_port or 0)
    if (
        not args.no_http_redirect
        and extra_redir
        and extra_redir not in (http_port, https_port)
        and (extra_redir >= 1024 or _can_bind_tcp(args.host, extra_redir))
    ):
        _start_http_redirect_server(args.host, extra_redir, https_port, engine.security.get_domain_config)

    logger.info(
        "Starting TetraManager HTTPS (TLS + SNI) on https://%s:%d (Local CA SHA-256: %s...)",
        args.host,
        https_port,
        tls_info["ca_sha256"][:16],
    )
    uv_cfg = uvicorn.Config(
        app,
        host=args.host,
        port=https_port,
        ssl_certfile=tls_info["cert_path"],
        ssl_keyfile=tls_info["key_path"],
        log_level=args.log_level.lower(),
    )
    uv_cfg.load()
    if uv_cfg.ssl is not None:
        engine.tls_router.attach_sni_callback(uv_cfg.ssl)
    server = uvicorn.Server(uv_cfg)
    server.run()


if __name__ == "__main__":
    main()
