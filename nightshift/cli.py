"""Command line: nightshift kill | resume | status | log"""
from __future__ import annotations

import argparse
import json
import sys

from .config import load_config


def cmd_kill(args: argparse.Namespace) -> int:
    cfg = load_config()
    reason = " ".join(args.reason) or "manual kill from CLI"
    cfg.kill_file.write_text(f"cli: {reason}\n", encoding="utf-8")
    print(f"KILL engaged ({cfg.kill_file}). Running agents stop within a second. Resume with: nightshift resume")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    cfg = load_config()
    if cfg.kill_file.exists():
        cfg.kill_file.unlink()
        print("Kill switch released. New events will be accepted again.")
    else:
        print("Kill switch was not engaged.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    print(f"kill switch: {'ENGAGED' if cfg.kill_file.exists() else 'off'}")
    print(f"allowed repos: {', '.join(cfg.policy.allowed_repos) or '(none)'}")
    keys = [k for k, v in cfg.secrets.items() if v]
    print(f"configured keys: {', '.join(keys) or '(none)'}")
    print(f"llm mock mode: {cfg.llm.mock}")
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    cfg = load_config()
    path = cfg.data_dir / "audit.jsonl"
    if not path.exists():
        print("(audit log is empty)")
        return 0
    lines = path.read_text(encoding="utf-8").splitlines()[-args.n :]
    for ln in lines:
        rec = json.loads(ln)
        if args.kind and rec.get("kind") != args.kind:
            continue
        print(ln)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="nightshift")
    sub = p.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("kill", help="stop everything now")
    k.add_argument("reason", nargs="*")
    k.set_defaults(fn=cmd_kill)
    sub.add_parser("resume", help="release the kill switch").set_defaults(fn=cmd_resume)
    sub.add_parser("status", help="show config and kill state").set_defaults(fn=cmd_status)
    lg = sub.add_parser("log", help="print the audit log")
    lg.add_argument("-n", type=int, default=50)
    lg.add_argument("--kind")
    lg.set_defaults(fn=cmd_log)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
