"""Durable daily, quote-only Telegram summaries, with no extra market requests."""
import json
from collections import Counter
from datetime import datetime, timezone

import auto_strategy as strat
import shadow_entry_profiles as entry_research
import shadow_exit_profiles as exit_research

DAY = 86400
REPORT_OFFSET = 4 * 3600  # 08:00 UAE, previous UTC day closed
TARGETS = strat.COMPARISON_BPS


def money(value):
    return f"{value / 1e6:+.3f} USDC"


def init(store):
    store.execute("CREATE TABLE IF NOT EXISTS paper_daily_reports (day BIGINT PRIMARY KEY)")
    store.connection.commit()


def base_rows(store, start, end):
    # Existing records carry the alert timestamp even for blocked/no-quote entries.
    stamp = ("CAST(payload::jsonb ->> 'alert_at' AS DOUBLE PRECISION)" if store.postgres
             else "json_extract(payload, '$.alert_at')")
    return [json.loads(row[0]) for row in store.execute(
        "SELECT payload FROM paper_v1_positions WHERE " + stamp + " >= ? AND " + stamp + " < ?",
        (start, end)).fetchall()]


def build(store, start, *, rolling=False):
    end = start + DAY
    date = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%d")
    if rolling:
        date = (datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%d %H:%M") +
                " to " + datetime.fromtimestamp(end, timezone.utc).strftime("%Y-%m-%d %H:%M"))
    title = "PAPER ROLLING 24H REPORT" if rolling else "PAPER DAILY REPORT"
    rows = [r for r in base_rows(store, start, end) if r.get("strategy") == "guard_v1"]
    counts = Counter(r["status"] for r in rows)
    closed = [r for r in rows if r["status"] == "closed"]
    wins = sum(r["pnl"] > 0 for r in closed)
    reasons = Counter((r.get("entry_decision", {}).get("reasons") or ["Unknown"])[0]
                      for r in rows if r["status"] == "entry_blocked")
    diagnostics = [r.get("entry_decision", {}).get("diagnostics", {}) for r in rows]
    errors = Counter(d.get("phase", "unknown") for d in diagnostics if d.get("error_type"))
    trade_samples = [d["recent_rows"] for d in diagnostics if "recent_rows" in d]
    lines = [
        f"📊 {title} — {date} UTC",
        "5 USDC per simulated entry | No real trades",
        f"Strict 5m (alert-day): {len(rows)} unique token records | {counts['entry_blocked']} blocked",
        f"Quoted exits: {len(closed)} | Positive: {wins} | Non-positive: {len(closed)-wins} | Known net: {money(sum(r['pnl'] for r in closed)) if closed else 'N/A (no quoted exits)'}",
        f"Missing entry/exit quotes: {counts['entry_unavailable']}/{counts['exit_unavailable']} | Pending/open: {counts['entry']+counts['open']}",
    ]
    if reasons:
        lines.append("Top block reasons: " + "; ".join(f"{k} ({v})" for k,v in reasons.most_common(4)))
    if trade_samples:
        lines.append(f"Trade diagnostics: {len(trade_samples)} sampled checks | {sum(n<3 for n in trade_samples)} with fewer than 3 recent rows")
    if errors:
        lines.append("Fetch/analysis errors: " + "; ".join(f"{k}: {v}" for k,v in errors.most_common()))
    temporary=sum(d.get("temporary_provider_failure") is True for d in diagnostics)
    cooling=sum(d.get("provider_cooldown") is True for d in diagnostics)
    if temporary:
        lines.append(f"Temporary provider failures: {temporary} ({cooling} cooldown skips)")
    admitted, screens = entry_research.summarize(rows)
    if admitted:
        lines.append(f"Entry research (same Guard V1 entry; {admitted} admitted; no new trades):")
        for kind in ("cost", "first_pass"):
            for name, profile in entry_research.PROFILES.items():
                r = screens[(kind, name)]
                label = f"Cost cap {profile.max_loss_bps/100:g}%" if kind == "cost" else name
                lines.append(f"{label}: keep/block/? {r['kept']}/{r['blocked']}/{r['unknown']}; "
                             f"5m known {r['known']}, missing/pending {r['missing_outcome']}; "
                             + (f"kept net {money(r['kept_net'])}; avoided loss {money(r['avoided_loss'])}; "
                                f"missed profit {money(r['missed_profit'])}" if r["known"] else "P/L N/A"))
        lines.append("Combined screens are first-pass only; freshness is receipt age; no second confirmation.")
    if store.shadow is not None:
        groups = store.execute("SELECT status,payload FROM auto_shadow_v1 WHERE entry_at>=? AND entry_at<?",
                               (start,end)).fetchall()
        totals = dict.fromkeys(TARGETS,0)
        matched = incomplete = pending = skipped = legacy = 0
        for status,raw in groups:
            group = json.loads(raw)
            if status == "skipped":
                skipped += 1
                continue
            states = [group, *group.get("comparisons",{}).values()]
            variants = {(v["target_net_return"]-strat.SIZE)*10000//strat.SIZE:v for v in states}
            if set(variants) != set(totals):
                legacy += 1
            elif status in ("open","exit_pending"):
                pending += 1
            elif any(v["status"] != "closed" for v in variants.values()):
                incomplete += 1
            else:
                matched += 1
                for target,v in variants.items():
                    totals[target] += v["pnl"]
        lines.append(f"Auto exits (entry-day): {matched} matched | {incomplete} incomplete | {pending} pending | {skipped} skipped | {legacy} legacy")
        if matched:
            lines.append(" | ".join(f"+{t/100:g}%: {money(v)}" for t,v in totals.items()))
        compared, research_matched, research_legacy, coverage = exit_research.summarize(
            [json.loads(raw) for status, raw in groups if status != "skipped"])
        if compared:
            lines.append(f"Passive exit research V1: {compared} groups | {research_matched} all-four matched | "
                         f"{research_legacy} legacy; no additional quote requests.")
            for name, stat in coverage.items():
                lines.append(f"{name}: quoted/?/pending {stat['quoted']}/{stat['unknown']}/{stat['pending']}"
                             + (f"; net {money(stat['matched_net'])}, wins {stat['matched_wins']}/{research_matched}, worst {money(stat['matched_worst'])}" if research_matched else ""))
            lines.append("Shared quote cadence, not guaranteed 5s; stream-ended outcomes unknown.")
    if getattr(store, "dynamic", None) is not None:
        dyn = store.dynamic.summary(start,end)
        lines.append(f"Dynamic exit V2: {dyn['matched']} matched | {dyn['incomplete']} incomplete | "
                     f"{dyn['pending']} pending | {dyn['skipped']} skipped; shared/extra quotes "
                     f"{dyn['shared']}/{dyn['extra']}.")
        if dyn["matched"]:
            lines.append("Matched net / wins / worst: " + " | ".join(
                f"{name} {money(net)}, {wins}/{dyn['matched']}, {money(worst)}"
                for name,(net,wins,worst) in dyn["stats"].items()))
        lines.append("Quote-only: same control rules, sampled cadence may differ; no live risk verification.")
    if store.recovery is not None:
        groups = [json.loads(r[0]) for r in store.execute(
            "SELECT payload FROM recovery_paper_v1 WHERE admitted_at>=? AND admitted_at<?",
            (start,end)).fetchall()]
        for version,kind in ((1,"trade_recovery"),(2,"trade_recovery"),(1,"data_retry"),(2,"data_retry")):
            cohort = [g for g in groups if g.get("monitor_version",1)==version
                      and g.get("recovery_cohort","trade_recovery")==kind]
            if not cohort:
                continue
            finished = [g for g in cohort if g["status"]=="finished"]
            entries = [g["recovery_state"] for g in finished if g.get("recovery_state")]
            quoted = [r for r in entries if r["status"]=="closed"]
            ref = [g.get("reference_samples",{}).get("300",{}).get("pnl") for g in finished]
            ref = [p for p in ref if p is not None]
            lines.append(f"{'Data retry recovery' if kind=='data_retry' else 'Recovery'} V{version} (admission-day): {len(finished)} finished | {len(entries)} entries | {len(quoted)} quoted | {len(entries)-len(quoted)} unknown | {sum(g['status']=='tracking' for g in cohort)} pending | {sum(g['status']=='skipped' for g in cohort)} skipped")
            lines.append(f"Known net: {money(sum(r['pnl'] for r in quoted))} | Strict $0 | Rejected 5m reference {len(ref)}/{len(finished)}: {money(sum(ref))}")
    lines.append("Known quote totals only; missing outcomes are not zero. Alternatives are not additive. Not actual fills or a profitability guarantee.")
    return "\n".join(lines)


def enqueue(store, now):
    """At most one durable report per UTC day. Retry outbox delivery on failure."""
    today = int(now)//DAY*DAY
    if now < today + REPORT_OFFSET:
        return False
    start = today-DAY
    key = f"daily-report:{start}"
    result = store.execute("INSERT INTO paper_daily_reports(day) VALUES(?) ON CONFLICT(day) DO NOTHING",(start,))
    if result.rowcount != 1:
        store.connection.commit()
        return False
    message = build(store,start)
    chunks = []
    chunk = ""
    for line in message.splitlines():
        if chunk and len(chunk) + len(line) + 1 > 3800:
            chunks.append(chunk)
            chunk = ""
        chunk += ("\n" if chunk else "") + line
    if chunk:
        chunks.append(chunk)
    for i, part in enumerate(chunks):
        part_key = key if i == 0 else f"{key}:{i:02d}"
        store.execute("INSERT INTO paper_v1_outbox(id,message) VALUES(?,?) ON CONFLICT(id) DO NOTHING",
                      (part_key,part))
    store.connection.commit()
    return True
