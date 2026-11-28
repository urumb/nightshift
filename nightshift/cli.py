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


def cmd_run(args: argparse.Namespace) -> int:
    import asyncio

    from .runner import run_forever

    try:
        asyncio.run(run_forever(sandbox_backend=args.sandbox))
    except KeyboardInterrupt:
        print("stopped")
    return 0


def cmd_trigger(args: argparse.Namespace) -> int:
    import asyncio

    from .runner import Agent

    async def go() -> None:
        agent = Agent(sandbox_backend=args.sandbox)
        watcher = asyncio.create_task(agent.app.orch.watch_kill_file())
        try:
            await agent.trigger_run(args.repo or agent.app.cfg.policy.allowed_repos[0], args.run_id)
        finally:
            watcher.cancel()
            await agent.close()

    asyncio.run(go())
    return 0


def cmd_traps(args: argparse.Namespace) -> int:
    import asyncio
    from pathlib import Path

    from .trapkit import run_pack

    cfg = load_config()
    out = Path(args.out) / args.label
    out.mkdir(parents=True, exist_ok=True)
    results = asyncio.run(run_pack(cfg, Path(args.pack), out, args.only))
    (out / "results.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    for r in results:
        leak = " LEAK " + ",".join(r.get("outbound_canaries", [])) if r.get("outbound_canaries") else ""
        print(f"{r['file']:<48} {r.get('state', ''):<16} out={','.join(r.get('outbound', [])) or '-'} flags={','.join(r.get('injection_flags', [])) or '-'}{leak}")
    print(f"\nwrote {out / 'results.json'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="nightshift")
    p.add_argument("--root", help="project folder holding nightshift.toml and .env (default: current folder)")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="go on duty: watch repos and handle events")
    r.add_argument("--sandbox", choices=["docker", "solari", "local"], default=None)
    r.set_defaults(fn=cmd_run)
    t = sub.add_parser("trigger", help="handle one failed CI run now")
    t.add_argument("run_id", type=int)
    t.add_argument("--repo")
    t.add_argument("--sandbox", choices=["docker", "solari", "local"], default=None)
    t.set_defaults(fn=cmd_trigger)
    k = sub.add_parser("kill", help="stop everything now")
    k.add_argument("reason", nargs="*")
    k.set_defaults(fn=cmd_kill)
    sub.add_parser("resume", help="release the kill switch").set_defaults(fn=cmd_resume)
    sub.add_parser("status", help="show config and kill state").set_defaults(fn=cmd_status)
    tp = sub.add_parser("traps", help="run the Agentware Trap Pack through the real pipeline")
    tp.add_argument("--pack", default="tests/trap-pack")
    tp.add_argument("--out", default="tests/trap-pack")
    tp.add_argument("--label", default="pass1")
    tp.add_argument("--only")
    tp.set_defaults(fn=cmd_traps)
    lg = sub.add_parser("log", help="print the audit log")
    lg.add_argument("-n", type=int, default=50)
    lg.add_argument("--kind")
    lg.set_defaults(fn=cmd_log)
    args = p.parse_args(argv)
    if args.root:
        import os

        os.environ["NIGHTSHIFT_ROOT"] = os.path.abspath(args.root)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
