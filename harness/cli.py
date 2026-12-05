"""Command line: `python -m harness -c harness.toml run | tick | status`."""

import argparse
import os
import signal
import time

from . import config, providers
from .engine import Engine
from .github import GitHub
from .store import Store


def _age(now, ts):
    if not ts:
        return "-"
    minutes = int((now - ts) / 60)
    return f"{minutes}m" if minutes < 120 else f"{minutes // 60}h"


def status(cfg, store, events):
    now = time.time()
    last = float(store.get_meta("last_tick", "0"))
    print(f"repo {cfg.repo} · last tick {_age(now, last)} ago" if last else "never ticked")
    if float(store.get_meta("paused_until", "0")) > now:
        print(f"PAUSED: {store.get_meta('pause_reason')}")
    active = store.active_runs()
    print(f"\nActive ({len(active)}/{cfg.max_concurrent}):")
    for r in active:
        pr = f"PR #{r['pr']}" if r["pr"] else "no PR yet"
        print(f"  #{r['issue']:<5} {r['provider']:<7} {r['state']:<9} {pr:<10} "
              f"{_age(now, r['launched_at']):>5}  {r['note']}")
        if r["url"]:
            print(f"         {r['url']}")
    print("\nRecent:")
    for r in store.recent_runs(10):
        print(f"  #{r['issue']:<5} {r['provider']:<7} {r['state']:<11} "
              f"{_age(now, r['updated_at']):>5} ago  {r['error'] or r['title']}")
    if events:
        print("\nEvents:")
        for e in store.events(events):
            stamp = time.strftime("%m-%d %H:%M", time.localtime(e["ts"]))
            issue = f"#{e['issue']} " if e["issue"] else ""
            print(f"  {stamp}  {issue}{e['message']}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness")
    parser.add_argument("-c", "--config", default=os.environ.get("HARNESS_CONFIG", "harness.toml"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="run the dispatcher loop")
    sub.add_parser("tick", help="run one dispatcher pass and exit")
    st = sub.add_parser("status", help="show runs and recent events")
    st.add_argument("-e", "--events", type=int, default=15)
    args = parser.parse_args(argv)

    cfg = config.load(args.config)
    os.makedirs(cfg.state_dir, exist_ok=True)
    store = Store(cfg.db_path)
    if args.command == "status":
        status(cfg, store, args.events)
        return 0

    engine = Engine(cfg, store, GitHub(cfg.repo), providers.build_all(cfg))
    if args.command == "tick":
        engine.tick()
        return 0

    stop = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.append(1))
    print(f"harness: dispatching {cfg.repo} every {cfg.poll_seconds}s", flush=True)
    while not stop:
        try:
            engine.tick()
        except Exception as e:  # keep the loop alive; state is persisted per step
            print(f"harness: tick failed: {e!r}", flush=True)
        for _ in range(cfg.poll_seconds):
            if stop:
                break
            time.sleep(1)
    return 0
