"""Thread-safe, local runtime counters; reports observed state, not profitability."""
import threading
import time

INTERVAL = 1800


class Health:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"scans_ok":0,"scans_failed":0,"last_scan_ok":None,
                     "discovery_state":"off","launches":0,"lookup_errors":0,
                     "stream_errors":0,"last_launch":None, "candidates":0,
                     "signature_only":0,"last_candidate":None,"verification_state":"off"}

    def scan(self, ok, now=None):
        with self.lock:
            self.data["scans_ok" if ok else "scans_failed"] += 1
            if ok:
                self.data["last_scan_ok"] = time.time() if now is None else now

    def discovery(self, state=None, event=None, now=None, *, count=1):
        with self.lock:
            if state is not None:
                self.data["discovery_state"] = state
            if event in ("launches","lookup_errors","stream_errors","candidates","signature_only"):
                self.data[event] += count
                if event == "launches":
                    self.data["last_launch"] = time.time() if now is None else now
                if event in ("candidates","signature_only"):
                    self.data["last_candidate"] = time.time() if now is None else now

    def verification(self,state,event=None,now=None):
        with self.lock:
            self.data["verification_state"]=state
            if event in ("launches","lookup_errors"):
                self.data[event]+=1
                if event=="launches":
                    self.data["last_launch"]=time.time() if now is None else now

    def snapshot(self):
        with self.lock:
            return dict(self.data)


def enabled(env):
    return env.get("HEALTH_TELEGRAM_ENABLED","true").strip().lower() == "true"


def report(health, paper_thread, discovery_thread, now=None, *, discovery_db=None, verification_thread=None):
    now=time.time() if now is None else now
    s=health.snapshot()
    age="never" if s["last_scan_ok"] is None else f"{max(0,now-s['last_scan_ok']):.0f}s ago"
    launch_age="never" if s["last_launch"] is None else f"{max(0,now-s['last_launch']):.0f}s ago"
    state=s["discovery_state"]
    if discovery_thread is not None and not discovery_thread.is_alive():
        state="worker stopped ("+state+")"
    verify_state=s["verification_state"]
    if verification_thread is not None and not verification_thread.is_alive():
        verify_state="worker stopped ("+verify_state+")"
    candidate_age="never" if s["last_candidate"] is None else f"{max(0,now-s['last_candidate']):.0f}s ago"
    paper="worker running (DB/quotes not certified)" if paper_thread and paper_thread.is_alive() else "off/stopped"
    budget_line = ""
    if discovery_db is not None:
        try:
            from launch_probe import budget_snapshot
            b = budget_snapshot(discovery_db,now)
            budget_line = (
                f"Stream reserved: {b['bytes']/1e6:.2f}/{b['daily_bytes']/1e6:.0f} MB "
                f"(released {b['byte_allowance']/1e6:.2f}) UTC day\n"
                f"Lookup reserved: {b['lookups']}/{b['daily_lookups']} "
                f"(released {b['lookup_allowance']}) UTC day\n"
            )
        except Exception:
            budget_line = "Local discovery budget: unavailable\n"
    return (f"🩺 SCANNER HEALTH — since restart\n"
            f"Scans: {s['scans_ok']} OK | {s['scans_failed']} failed\n"
            f"Last successful scan: {age}\n"
            f"Early discovery: {state}\n"
            f"{budget_line}"
            f"Preliminary mint events (unverified): {s['candidates']} | Signature only: {s['signature_only']} | Last event: {candidate_age}\n"
            f"Verification: {verify_state}\n"
            f"Launches verified: {s['launches']} | Last: {launch_age}\n"
            f"Lookup errors: {s['lookup_errors']} | Stream errors: {s['stream_errors']}\n"
            f"Paper tracker: {paper}\n"
            "Simulation only. Working scanner does not guarantee qualifying coins.")


def worker(env, health, paper_thread, discovery_thread, stop, *, send=None, discovery_db=None, verification_thread=None):
    if send is None:
        from scanner import send_telegram
        send=send_telegram
    print("Telegram health update enabled (every 30 min).",flush=True)
    while not stop.wait(INTERVAL):
        try:
            send(report(health,paper_thread,discovery_thread,discovery_db=discovery_db,verification_thread=verification_thread),
                 token=env["TELEGRAM_BOT_TOKEN"],chat_id=env["TELEGRAM_CHAT_ID"])
        except Exception as exc:
            print(f"Health Telegram delivery failed: {type(exc).__name__}",flush=True)
