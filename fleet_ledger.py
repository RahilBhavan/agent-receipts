#!/usr/bin/env python3
"""fleet-ledger: aggregate facts about running many agent sessions at once on one machine.

Joins three local sources by day: session logs (how many Claude Code and Codex sessions
were active each hour), workload-gate receipts (how long heavy jobs waited, how they
exited) and host samples (memory headroom). Output is counts and means only. It never
prints project names, paths, commands or session ids. Standard library only, Python 3.11+.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import statistics
import sys
from zoneinfo import ZoneInfo

from agent_receipts import iter_files, iter_lines, local_tz, parse_date, parse_ts

QUEUED_SECONDS = 1.0  # a job that waited at least this long for admission counts as queued
MIN_DAYS = 7


def session_key(path: str, root: str) -> str:
    """Claude Code keeps subagent logs in <session>/subagents/; fold them into the parent
    session. Everything else is one file per session. The key is never printed."""
    rel = os.path.relpath(path, root)
    parts = rel.split(os.sep)
    if "subagents" in parts:
        return os.path.join(*parts[: parts.index("subagents")])
    return os.path.splitext(rel)[0]


def scan_sessions(claude_dir, codex_dir, tz):
    """Return {(date, hour): set of session keys with at least one assistant reply in that hour}."""
    active: dict[tuple, set] = {}

    def mark(t, key):
        active.setdefault((t.date(), t.hour), set()).add(key)

    for path in iter_files(claude_dir):
        key = "claude:" + session_key(path, claude_dir)
        for j in iter_lines(path):
            if j.get("type") == "assistant":
                t = parse_ts(j.get("timestamp"), tz)
                if t is not None:
                    mark(t, key)
    for path in iter_files(codex_dir):
        key = "codex:" + os.path.relpath(path, codex_dir)
        for j in iter_lines(path):
            p = j.get("payload")
            if j.get("type") == "response_item" and isinstance(p, dict) \
                    and p.get("type") == "message" and p.get("role") == "assistant":
                t = parse_ts(j.get("timestamp"), tz)
                if t is not None:
                    mark(t, key)
    return active


def _ns_to_dt(v, tz):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        return None
    return dt.datetime.fromtimestamp(v / 1e9, tz)


def read_receipts(state_dir, tz):
    """Workload-gate receipts, one JSON file each. Only the queue time, the exit code and
    the request time are read. A job that timed out or was cancelled while queued writes no
    receipt, so refusals are not observable here."""
    rows = []
    for path in sorted(glob.glob(os.path.join(state_dir, "receipts", "*.json"))):
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        t = _ns_to_dt(d.get("queued_at"), tz)
        q = d.get("queue_seconds")
        code = d.get("exit_code")
        if t is None or isinstance(q, bool) or not isinstance(q, (int, float)):
            continue
        rows.append({"t": t, "queue_seconds": float(q),
                     "exit_code": code if isinstance(code, int) and not isinstance(code, bool) else None})
    return rows


def read_steward(path, tz):
    """Host samples: {t, mem_available_share}. The history has memory and health fields but no load average."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    rows = []
    for d in data if isinstance(data, list) else []:
        if not isinstance(d, dict) or not isinstance(d.get("memory_kib"), dict):
            continue
        m, ts = d["memory_kib"], d.get("observed_at")
        a, total = m.get("MemAvailable"), m.get("MemTotal")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            continue
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (a, total)) or total <= 0:
            continue
        rows.append({"t": dt.datetime.fromtimestamp(ts, tz), "mem_available_share": a / total})
    return rows


def days_between(since, until):
    return [since + dt.timedelta(days=i) for i in range((until - since).days + 1)]


def longest_run(days):
    best = run = 0
    prev = None
    for d in sorted(set(days)):
        run = run + 1 if prev is not None and d == prev + dt.timedelta(days=1) else 1
        best, prev = max(best, run), d
    return best


def build_report(claude_dir, codex_dir, state_dir, steward_path, tz_name=None, since=None, until=None):
    tz = local_tz(tz_name)
    today = dt.datetime.now(tz).date()
    until = until or today
    since = since or until - dt.timedelta(days=MIN_DAYS - 1)
    days = days_between(since, until)
    active = scan_sessions(claude_dir, codex_dir, tz)
    receipts = [r for r in read_receipts(state_dir, tz) if since <= r["t"].date() <= until]
    host = [h for h in read_steward(steward_path, tz) if since <= h["t"].date() <= until]
    rows = []
    for d in days:
        counts = [len(s) for (day, _h), s in active.items() if day == d]
        rec = [r for r in receipts if r["t"].date() == d]
        hs = [h["mem_available_share"] for h in host if h["t"].date() == d]
        rows.append({
            "date": d.isoformat(),
            "active_hours": len(counts),
            "sessions_median": statistics.median(counts) if counts else None,
            "sessions_max": max(counts) if counts else None,
            "jobs_admitted": len(rec),
            "jobs_queued": sum(r["queue_seconds"] >= QUEUED_SECONDS for r in rec),
            "jobs_nonzero_exit": sum(r["exit_code"] not in (0, None) for r in rec),
            "host_samples": len(hs),
            "mem_available_share_mean": round(statistics.fmean(hs), 4) if hs else None,
        })
    receipt_days = sorted({r["t"].date() for r in receipts})
    warnings = []
    run = longest_run(receipt_days)
    if run < MIN_DAYS:
        warnings.append(f"kill condition: receipts cover {run} continuous day(s) in this range, fewer than {MIN_DAYS}")
    if not any(r["queue_seconds"] >= QUEUED_SECONDS for r in receipts):
        warnings.append("kill condition: no heavy job was queued in this range, and refusals are not recorded")
    return {
        "timezone": str(tz_name or dt.datetime.now().astimezone().tzname()),
        "since": since.isoformat(), "until": until.isoformat(),
        "queued_threshold_seconds": QUEUED_SECONDS,
        "receipts": len(receipts), "receipt_days": len(receipt_days), "longest_receipt_run_days": run,
        "refused": None,
        "days": rows,
        "warnings": warnings,
    }


def cell(v, fmt="{}"):
    return "-" if v is None else fmt.format(v)


def render_table(r) -> str:
    out = [f"fleet-ledger ({r['since']} to {r['until']}, timezone {r['timezone']})", "",
           "date        sessions/hour       heavy jobs (gate receipts)        host memory",
           "            median max  n_hrs   admitted queued nonzero-exit       avail  n_samples"]
    for d in r["days"]:
        out.append(f"{d['date']}  {cell(d['sessions_median']):>6} {cell(d['sessions_max']):>4} {d['active_hours']:>5}"
                   f"   {d['jobs_admitted']:>8} {d['jobs_queued']:>6} {d['jobs_nonzero_exit']:>12}"
                   f"   {cell(d['mem_available_share_mean'] and d['mem_available_share_mean'] * 100, '{:.0f}%'):>9} {d['host_samples']:>10}")
    out += ["",
            "Session: one Claude Code or Codex log; active in an hour if it has an assistant reply in it.",
            "median/max are over hours with at least one active session (n_hrs). Subagents count with their parent.",
            f"queued: waited {r['queued_threshold_seconds']:g}s or more for admission. refused: not recorded by the gate "
            "(a timed-out job writes no receipt). nonzero-exit covers all heavy jobs, not only browsers.",
            "avail: mean MemAvailable/MemTotal from steward samples; the history holds no load average.",
            f"Receipts in range: {r['receipts']} over {r['receipt_days']} day(s), longest run {r['longest_receipt_run_days']}."]
    out += [f"WARNING: {w}" for w in r["warnings"]]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Aggregate facts about running many agent sessions at once.")
    ap.add_argument("--since", type=parse_date, help="first local date, YYYY-MM-DD (default: 6 days before --until)")
    ap.add_argument("--until", type=parse_date, help="last local date, YYYY-MM-DD (default: today)")
    ap.add_argument("--tz", help="IANA timezone name (default: system local)")
    ap.add_argument("--claude-dir", default="~/.claude/projects")
    ap.add_argument("--codex-dir", default="~/.codex/sessions")
    ap.add_argument("--state-dir", default="~/.local/state/host-workload", help="workload gate state directory (read only)")
    ap.add_argument("--steward-history", default="~/.local/state/machine-steward/history.json")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    a = ap.parse_args(argv)
    if a.tz:
        try:
            ZoneInfo(a.tz)
        except Exception:
            ap.error(f"unknown timezone {a.tz!r}")
    if a.since and a.until and a.since > a.until:
        ap.error("--since is after --until")
    x = os.path.expanduser
    report = build_report(x(a.claude_dir), x(a.codex_dir), x(a.state_dir), x(a.steward_history), a.tz, a.since, a.until)
    print(json.dumps(report, indent=2) if a.json else render_table(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
