"""Optional always-on runner for a VM or laptop; do not run alongside scheduled Actions."""
import argparse
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from threading import Event, Thread
import paper_tracker
import live_coin_tracker
import launch_probe
import runtime_health

ROOT = Path(__file__).resolve().parent
QUEUE_NAMES = ("developer_queue.json", "whale_queue.json")
MAX_PENDING_ENRICHMENTS = 4


def configure_env(source):
    env = dict(source)
    required = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
    problems = [
        f"{name} ({'missing' if name not in env else 'empty'})"
        for name in required if not env.get(name, "").strip()
    ]
    if problems:
        raise ValueError("Runtime variables not available: " + ", ".join(problems)
                         + ". Set them in the service runtime environment.")
    dev_token = env.get("DEV_TELEGRAM_BOT_TOKEN", "").strip()
    if not env.get("DEV_TELEGRAM_CHAT_ID", "").strip():
        env["DEV_TELEGRAM_CHAT_ID"] = env["TELEGRAM_CHAT_ID"]
    enabled = bool(dev_token and dev_token != env["TELEGRAM_BOT_TOKEN"].strip())
    env["DEV_TELEGRAM_ENABLED"] = str(enabled).lower()
    env["RUGCHECK_TEST_MODE"] = "false"
    if paper_tracker.enabled(env):
        missing = [key for key in ("PAPER_DATABASE_URL", "JUPITER_API_KEY")
                   if not env.get(key, "").strip()]
        if not enabled:
            missing.append("valid separate developer bot credentials")
        if missing:
            print("Paper tracker disabled; configuration needed: " + ", ".join(missing), flush=True)
            env["PAPER_TRACKER_ENABLED"] = "false"
    return env


def run_script(script, cwd, env, timeout):
    try:
        return subprocess.run([sys.executable, str(ROOT / script)], cwd=cwd,
                              env=env, timeout=timeout, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"{script}: {type(exc).__name__}", flush=True)
        return False


def enrich(snapshot, env):
    # Immutable copy of run-local queues prevents the next scan from overwriting them.
    with tempfile.TemporaryDirectory(prefix="scanner-enrichment-") as directory:
        cwd = Path(directory)
        for name, data in snapshot.items():
            (cwd / name).write_bytes(data)
        run_script("whale_tracker.py", cwd, env, 60)
        run_script("developer_followup.py", cwd, env, 60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=int, default=30,
                        help="Minimum seconds between scans (minimum 30)")
    args = parser.parse_args()
    if args.interval < 30:
        parser.error("Use at least 30 seconds for the public market API.")
    try:
        env = configure_env(os.environ)
    except ValueError as exc:
        parser.error(str(exc))
    cwd = Path.cwd()
    print("Continuous scanner started. Do not run scheduled Actions at the same time.", flush=True)
    print("Polling cadence is not an alert-latency guarantee.", flush=True)
    pending = set()
    paper_stop = Event()
    paper_thread = None
    live_thread = None
    discovery_thread = None
    discovery_db = None
    verification_thread = None
    health = runtime_health.Health()
    health_thread = None
    consecutive_failures = 0
    if launch_probe.enabled(env):
        try:
            discovery_db = cwd / "early_discovery_v1.sqlite3"
            launch_probe.init_db(discovery_db)
            env["EARLY_DISCOVERY_DB"] = str(discovery_db.resolve())
            discovery_thread = Thread(target=launch_probe.worker,
                args=(env, discovery_db, paper_stop), kwargs={"health":health}, daemon=True, name="early-discovery")
            discovery_thread.start()
            verification_thread = Thread(target=launch_probe.verification_worker,
                args=(env, discovery_db, paper_stop), kwargs={"health":health}, daemon=True, name="launch-verification")
            verification_thread.start()
        except Exception as exc:
            env["EARLY_DISCOVERY_ENABLED"] = "false"
            health.discovery("initialization failed")
            print(f"Early discovery disabled: {type(exc).__name__}", flush=True)
    if paper_tracker.enabled(env):
        paper_thread = Thread(target=paper_tracker.worker_loop,
                              args=(env, cwd, paper_stop), daemon=True, name="paper-tracker")
        paper_thread.start()
    if env.get("LIVE_TRACKER_ENABLED", "false").strip().lower() == "true":
        live_thread = Thread(target=live_coin_tracker.worker, args=(env, paper_stop),
                             daemon=True, name="live-coin-tracker")
        live_thread.start()
    if runtime_health.enabled(env):
        health_thread = Thread(target=runtime_health.worker,
                               args=(env,health,paper_thread,discovery_thread,paper_stop),
                               kwargs={"discovery_db": discovery_db if discovery_thread else None,
                                       "verification_thread":verification_thread},
                               daemon=True,name="scanner-health")
        health_thread.start()
    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            while True:
                started = time.monotonic()
                pending = {job for job in pending if not job.done()}
                ok = run_script("scanner.py", cwd, env, 150)
                health.scan(ok)
                consecutive_failures = 0 if ok else min(4,consecutive_failures+1)
                if ok and env["DEV_TELEGRAM_ENABLED"] == "true":
                    snapshot = {name: (cwd/name).read_bytes() for name in QUEUE_NAMES
                                if (cwd/name).is_file()}
                    if snapshot:
                        if len(pending) < MAX_PENDING_ENRICHMENTS:
                            pending.add(worker.submit(enrich, snapshot, env))
                        else:
                            print("Enrichment backlog full: supplemental checks skipped for this run; primary alerts unaffected.", flush=True)
                interval = args.interval if ok else max(args.interval, min(300,60*2**(consecutive_failures-1)))
                time.sleep(max(0, interval - (time.monotonic() - started)))
        except KeyboardInterrupt:
            print("Stopping continuous scanner; finishing pending enrichment.", flush=True)
        finally:
            paper_stop.set()
            if paper_thread:
                paper_thread.join(timeout=5)
            if live_thread:
                live_thread.join(timeout=5)
            if discovery_thread:
                discovery_thread.join(timeout=5)
            if verification_thread:
                verification_thread.join(timeout=5)
            if health_thread:
                health_thread.join(timeout=5)


if __name__ == "__main__":
    main()


