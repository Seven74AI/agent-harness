"""Command line: `python -m harness -c harness.toml run | tick | status`."""

import argparse
import json
import os
import signal
import time

from . import config, providers
from .costs import format_usd
from .engine import Engine
from .github import AppApprover, GitHub
from .store import Store


def _age(now, ts):
    if not ts:
        return "-"
    minutes = int((now - ts) / 60)
    return f"{minutes}m" if minutes < 120 else f"{minutes // 60}h"


def paused_providers(store, now):
    """(provider, seconds left, reason) for each provider whose launches are paused."""
    out = []
    for key, until in sorted(store.meta_with_prefix("paused_until:").items()):
        name = key.split(":", 1)[1]
        if float(until) > now:
            out.append((name, float(until) - now, store.get_meta(f"pause_reason:{name}")))
    return out


def status(cfgs, store, events):
    cfg = cfgs[0]
    now = time.time()
    last = float(store.get_meta("last_tick", "0"))
    print(f"{len(cfgs)} repo(s): {', '.join(c.repo for c in cfgs)}")
    print(f"last tick {_age(now, last)} ago" if last else "never ticked")
    for name, left, reason in paused_providers(store, now):
        print(f"PAUSED: {name} for {_age(now, now - left)} more: {reason}")
    active = store.active_runs()
    print(f"\nActive ({len(active)}/{cfg.max_concurrent}):")
    for r in active:
        pr = f"PR #{r['pr']}" if r["pr"] else "no PR yet"
        print(f"  {r['repo']}#{r['issue']:<5} {r['provider']:<7} {r['state']:<9} {pr:<10} "
              f"{_age(now, r['launched_at']):>5}  {r['note']}")
        if r["url"]:
            print(f"         {r['url']}")
    print("\nRecent:")
    for r in store.recent_runs(10):
        print(f"  {r['repo']}#{r['issue']:<5} {r['provider']:<7} {r['state']:<11} "
              f"{_age(now, r['updated_at']):>5} ago  {r['error'] or r['title']}")
    visible = [r for r in store.costs() if r["status"] != "agent"]
    charged = [r["charged_usd"] for r in visible if r["charged_usd"] is not None]
    listed = [r["list_usd"] for r in visible if r["list_usd"] is not None]
    unreported = sum(r["status"] == "unreported" for r in visible)
    print(f"\nCosts ({len(visible)}): charged {format_usd(sum(charged) if charged else None)}, "
          f"list {format_usd(sum(listed) if listed else None)}, {unreported} not reported")
    for r in visible:
        if r["status"] == "unreported":
            money = "not reported"
        else:
            money = f"charged {format_usd(r['charged_usd'])}  list {format_usd(r['list_usd'])}"
        issue = f"{r['repo']}#{r['issue']}" if r["issue"] else (r["repo"] or "-")
        print(f"  {issue:<16} {r['role']:<14} {r['provider']:<7} {money}")
    plan = store.get_meta("subscription_usage")
    if plan:
        try:
            windows = json.loads(plan).get("windows") or []
        except ValueError:
            windows = []
        if windows:
            bars = ", ".join(f"{w['label']} {w['percent']}%" for w in windows if isinstance(w, dict))
            print(f"\nClaude plan: {bars}")
    if events:
        print("\nEvents:")
        for e in store.events(events):
            stamp = time.strftime("%m-%d %H:%M", time.localtime(e["ts"]))
            issue = f"{e['repo']}#{e['issue']} " if e["issue"] else ""
            print(f"  {stamp}  {issue}{e['message']}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness")
    parser.add_argument("-c", "--config", default=os.environ.get("HARNESS_CONFIG", "harness.toml"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="run the dispatcher loop")
    sub.add_parser("tick", help="run one dispatcher pass and exit")
    rs = sub.add_parser("resume", help="lift provider pauses now, after fixing their cause")
    rs.add_argument("provider", nargs="?", help="only this provider (default: all)")
    web = sub.add_parser("web", help="serve the read-only dashboard")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8787)
    st = sub.add_parser("status", help="show runs and recent events")
    st.add_argument("-e", "--events", type=int, default=15)
    args = parser.parse_args(argv)

    cfgs = config.load(args.config)
    cfg = cfgs[0]
    os.makedirs(cfg.state_dir, exist_ok=True)
    store = Store(cfg.db_path)
    if args.command == "status":
        status(cfgs, store, args.events)
        return 0

    def approver(c):
        a = c.approval
        return AppApprover(a["app_id"], a["installation_id"], a["key_path"]) if a else None

    if args.command == "web":
        from . import web as dashboard
        dashboard.serve(cfgs, args.host, args.port)
        return 0
    if args.command == "resume":
        lifted = store.lift_pauses(args.provider)
        print(f"pause lifted for {', '.join(lifted)}" if lifted else "nothing was paused")
        return 0

    engines = [Engine(c, store, GitHub(c.repo), providers.build_all(c), approver=approver(c))
               for c in cfgs]

    def tick_all():
        for engine in engines:
            try:
                engine.tick()
            except Exception as e:  # keep going; state is persisted per step
                print(f"harness: {engine.cfg.repo}: tick failed: {e!r}", flush=True)
        engines.append(engines.pop(0))  # rotate so no repo always gets first pick of capacity

    if args.command == "tick":
        tick_all()
        return 0

    stop = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.append(1))
    print(f"harness: dispatching {len(engines)} repo(s) every {cfg.poll_seconds}s", flush=True)
    while not stop:
        tick_all()
        for _ in range(cfg.poll_seconds):
            if stop:
                break
            time.sleep(1)
    return 0
