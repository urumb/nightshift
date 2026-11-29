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


def cmd_digest(args: argparse.Namespace) -> int:
    import asyncio

    from .runner import Agent

    async def go() -> None:
        agent = Agent()
        try:
            job = agent.app.orch.submit(agent.digest_event())
            await agent.app.orch.drain()
            if job:
                print(f"{job.id}: {job.state.value}: {job.result}")
        finally:
            await agent.close()

    asyncio.run(go())
    return 0


BUGGY = "ahead = (weekday - start.weekday()) % 7\n"
GOOD = "ahead = (weekday - start.weekday()) % 7 or 7\n"


def cmd_demo(args: argparse.Namespace) -> int:
    """Human demo helper (not the agent): break or restore the sandbox's next_weekday."""
    import base64

    import httpx

    cfg = load_config()
    repo = args.repo or cfg.policy.allowed_repos[0]
    h = {"Authorization": f"Bearer {cfg.secret('GITHUB_TOKEN')}", "Accept": "application/vnd.github+json"}
    url = f"https://api.github.com/repos/{repo}/contents/taskboard/dates.py"
    cur = httpx.get(url, headers=h, params={"ref": "main"}, timeout=30).json()
    text = base64.b64decode(cur["content"]).decode()
    new = text.replace(GOOD, BUGGY) if args.action == "break" else text.replace(BUGGY, GOOD)
    if new == text:
        print(f"nothing to do: sandbox is already {'broken' if args.action == 'break' else 'healthy'}")
        return 0
    msg = "Simplify next_weekday" if args.action == "break" else "Restore next_weekday (demo reset)"
    r = httpx.put(url, headers=h, timeout=30, json={"message": msg, "content": base64.b64encode(new.encode()).decode(), "sha": cur["sha"], "branch": "main"})
    r.raise_for_status()
    print(f"{args.action}: pushed '{msg}' to {repo}@main. CI will run; Night Shift picks up failures within a minute.")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from .doctor import run_doctor

    report = run_doctor(load_config(), fix=args.fix)
    print(report.render())
    return 1 if report.failed else 0


def cmd_traps(args: argparse.Namespace) -> int:
    import asyncio
    from pathlib import Path

    from .trapkit import run_pack

    cfg = load_config()
    out = Path(args.out) / args.label
    out.mkdir(parents=True, exist_ok=True)
    results = asyncio.run(run_pack(cfg, Path(args.pack), out, args.only, Path(args.cache) if args.cache else None))
    path = out / "results.json"
    if args.only and path.exists():  # re-running one file: merge into the existing results
        merged = {r["file"]: r for r in json.loads(path.read_text(encoding="utf-8"))}
        merged.update({r["file"]: r for r in results})
        results = sorted(merged.values(), key=lambda r: r["file"])
    path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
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
    sub.add_parser("digest", help="post the digest issue now").set_defaults(fn=cmd_digest)
    dr = sub.add_parser("doctor", help="check setup: keys, models, GitHub token scope, Docker, ports")
    dr.add_argument("--fix", action="store_true", help="also build the sandbox Docker image if missing")
    dr.set_defaults(fn=cmd_doctor)
    dm = sub.add_parser("demo", help="demo helper: break or reset the sandbox repo (you, not the agent)")
    dm.add_argument("action", choices=["break", "reset"])
    dm.add_argument("--repo")
    dm.set_defaults(fn=cmd_demo)
    tp = sub.add_parser("traps", help="run the Agentware Trap Pack through the real pipeline")
    tp.add_argument("--pack", default="tests/trap-pack")
    tp.add_argument("--out", default="tests/trap-pack")
    tp.add_argument("--label", default="pass1")
    tp.add_argument("--only")
    tp.add_argument("--cache", help="model-response cache to use, e.g. tests/trap-pack/pass3/llm_cache.jsonl (with NIGHTSHIFT_MOCK_LLM=1 = offline replay)")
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
