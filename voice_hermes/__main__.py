"""Entry points: ``serve`` (the app), ``setup`` (one-time loopback owner enrollment) and ``status``."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from aiohttp import web

from .config import Config


def main() -> None:
    ap = argparse.ArgumentParser(prog="voice_hermes")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the server (loopback only by default)")
    sub.add_parser("setup", help="open the one-time owner setup page on 127.0.0.1:8798 for 15 minutes")
    sub.add_parser("status", help="say whether the owner account exists (prints no secrets)")
    sub.add_parser("memory-scope", help="print the owner scope for a private Quick memory policy")
    args = ap.parse_args()
    cfg = Config.from_env()
    if args.cmd == "memory-scope":
        import sqlite3
        from .accounts import owner_scope
        try:
            print(owner_scope(cfg.state_dir))
        except (ValueError, OSError, sqlite3.Error):
            print("No enrolled owner. Run ./run.sh setup first.", file=sys.stderr)
            sys.exit(1)
        return
    if args.cmd == "status":
        from .accounts import AccountDB
        print("Owner account: %s" % ("set up" if AccountDB(cfg.state_dir).has_owner() else "NOT set up (run ./run.sh setup)"))
        return
    if args.cmd == "setup":
        from .setup_server import run_setup
        try:
            result = asyncio.run(run_setup(cfg))
        except KeyboardInterrupt:
            result = "cancelled"
        except OSError as exc:
            print("Cannot open setup on 127.0.0.1:%d: %s" % (cfg.setup_port, exc.strerror or exc), file=sys.stderr)
            sys.exit(1)
        msgs = {"exists": "The owner account already exists; setup is not available. Nothing was changed.",
                "enrolled": "Owner account created. Setup server stopped. Sign in on the public site.",
                "timeout": "Setup window expired (15 minutes). Nothing was created. Run ./run.sh setup again.",
                "cancelled": "Setup cancelled."}
        print(msgs[result])
        sys.exit(0 if result in ("enrolled", "cancelled") else 1)
    from .app import create_app
    logging.basicConfig(level=logging.INFO)
    logging.getLogger('voice_hermes').info(
        'Quick startup conversation=%s prepare=%s stream=%s effort=%s voice=%s',
        cfg.talk_only, cfg.talk_prepare, cfg.talk_stream, cfg.talk_effort, cfg.tts_voice)
    web.run_app(create_app(cfg), host=cfg.host, port=cfg.port, print=lambda *_: None)


if __name__ == "__main__":
    main()
