#!/usr/bin/env python3
"""agent-receipts: aggregate numbers about your own coding-agent usage from local logs.

Reads only usage counters, timestamps, message ids and the sidechain marker.
It never reads, stores or prints message content, paths, project names or prompts.
Standard library only, Python 3.11+.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import sys
from zoneinfo import ZoneInfo

CLAUDE_FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
CODEX_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def local_tz(name: str | None):
    if name:
        return ZoneInfo(name)
    return dt.datetime.now().astimezone().tzinfo


def parse_ts(value, tz):
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(tz)
    except ValueError:
        return None


def parse_date(text: str) -> dt.date:
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {text!r}")


def in_range(t, since, until):
    d = t.date()
    return (since is None or d >= since) and (until is None or d <= until)


def iter_files(root: str):
    if not root or not os.path.isdir(root):
        return []
    return sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True))


def iter_lines(path: str):
    """Yield parsed JSON objects, skipping unreadable files and bad lines."""
    try:
        fh = open(path, encoding="utf-8", errors="ignore")
    except OSError:
        return
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def num(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def scan_claude(root, tz, since, until):
    """Dedupe assistant lines by message.id. Usage is the per-field maximum seen
    for that id (streamed copies grow), the timestamp is the first copy's."""
    msgs = {}
    files = iter_files(root)
    for path in files:
        in_sub_dir = f"{os.sep}subagents{os.sep}" in path
        for j in iter_lines(path):
            if j.get("type") != "assistant":
                continue
            m = j.get("message")
            if not isinstance(m, dict) or not isinstance(m.get("id"), str):
                continue
            usage = m.get("usage") if isinstance(m.get("usage"), dict) else {}
            vals = {f: num(usage.get(f)) for f in CLAUDE_FIELDS}
            side = j.get("isSidechain") is True or in_sub_dir
            t = parse_ts(j.get("timestamp"), tz)
            cur = msgs.get(m["id"])
            if cur is None:
                msgs[m["id"]] = {"t": t, "side": side, "u": vals}
            else:
                if cur["t"] is None:
                    cur["t"] = t
                cur["side"] = cur["side"] or side
                for f in CLAUDE_FIELDS:
                    cur["u"][f] = max(cur["u"][f], vals[f])
    tokens = dict.fromkeys(CLAUDE_FIELDS, 0)
    cr = {"main": 0, "subagent": 0}
    hours = [0] * 24
    replies = 0
    for rec in msgs.values():
        t = rec["t"]
        if t is None or not in_range(t, since, until):
            continue
        replies += 1
        hours[t.hour] += 1
        for f in CLAUDE_FIELDS:
            tokens[f] += rec["u"][f]
        cr["subagent" if rec["side"] else "main"] += rec["u"]["cache_read_input_tokens"]
    total = sum(tokens.values())
    return {
        "files": len(files),
        "replies": replies,
        "tokens": dict(tokens, total=total),
        "cache_read_share": round(tokens["cache_read_input_tokens"] / total, 4) if total else None,
        "cache_read_by_role": cr,
        "replies_by_hour": hours,
    }


def scan_codex(root, tz, since, until):
    """Count assistant replies by hour; turn cumulative token_count totals into
    per-event deltas and attribute each delta to the event's timestamp."""
    hours = [0] * 24
    replies = 0
    tokens = dict.fromkeys(CODEX_FIELDS, 0)
    token_events = 0
    files = iter_files(root)
    for path in files:
        prev = None
        for j in iter_lines(path):
            p = j.get("payload")
            if not isinstance(p, dict):
                continue
            t = parse_ts(j.get("timestamp"), tz)
            if t is None:
                continue
            if j.get("type") == "response_item" and p.get("type") == "message" and p.get("role") == "assistant":
                if in_range(t, since, until):
                    replies += 1
                    hours[t.hour] += 1
            elif p.get("type") == "token_count":
                info = p.get("info")
                u = info.get("total_token_usage") if isinstance(info, dict) else None
                if not isinstance(u, dict):
                    continue
                cur = {f: num(u.get(f)) for f in CODEX_FIELDS}
                if prev is None or cur["input_tokens"] < prev["input_tokens"]:
                    delta = cur  # first event, or the counter was reset
                else:
                    delta = {f: max(0, cur[f] - prev[f]) for f in CODEX_FIELDS}
                prev = cur
                if in_range(t, since, until):
                    token_events += 1
                    for f in CODEX_FIELDS:
                        tokens[f] += delta[f]
    tokens["total"] = tokens["input_tokens"] + tokens["output_tokens"]
    return {
        "files": len(files),
        "replies": replies,
        "tokens": tokens,
        "token_events": token_events,
        "replies_by_hour": hours,
    }


def derive(hours):
    total = sum(hours)
    if not total:
        return {"replies": 0, "overnight_share": None, "quietest_hour": None, "busiest_hour": None}
    return {
        "replies": total,
        "overnight_share": round(sum(hours[:6]) / total, 4),
        "quietest_hour": min(range(24), key=lambda h: (hours[h], h)),
        "busiest_hour": max(range(24), key=lambda h: (hours[h], -h)),
    }


def build_report(claude_dir, codex_dir, tz_name=None, since=None, until=None):
    tz = local_tz(tz_name)
    claude = scan_claude(claude_dir, tz, since, until)
    codex = scan_codex(codex_dir, tz, since, until)
    combined = [a + b for a, b in zip(claude["replies_by_hour"], codex["replies_by_hour"])]
    return {
        "timezone": str(tz_name or dt.datetime.now().astimezone().tzname()),
        "since": since.isoformat() if since else None,
        "until": until.isoformat() if until else None,
        "claude": claude,
        "codex": codex,
        "combined": {"replies_by_hour": combined, **derive(combined)},
    }


def n(v):
    return f"{v:,}"


def pct(v):
    return "n/a" if v is None else f"{v * 100:.1f}%"


def hr(h):
    return "n/a" if h is None else f"{h:02d}:00"


def render_table(r) -> str:
    c, x, b = r["claude"], r["codex"], r["combined"]
    rng = f"{r['since'] or 'start'} to {r['until'] or 'now'}, timezone {r['timezone']}"
    out = [f"agent-receipts ({rng})", "", f"Claude Code: {n(c['files'])} log files, {n(c['replies'])} replies"]
    for label, key in (("input", "input_tokens"), ("cache write", "cache_creation_input_tokens"),
                       ("cache read", "cache_read_input_tokens"), ("output", "output_tokens"), ("total", "total")):
        out.append(f"  {label:<12}{n(c['tokens'][key]):>18}")
    out.append(f"  {'cache-read share':<16}{pct(c['cache_read_share']):>14}")
    cr = c["cache_read_by_role"]
    out.append(f"  cache read, main {n(cr['main'])}; subagent {n(cr['subagent'])}")
    out += ["", f"Codex: {n(x['files'])} log files, {n(x['replies'])} replies"]
    if x["token_events"]:
        t = x["tokens"]
        out.append(f"  tokens: input {n(t['input_tokens'])} (cached {n(t['cached_input_tokens'])}), "
                   f"output {n(t['output_tokens'])}, total {n(t['total'])}")
    else:
        out.append("  tokens: no token_count events found")
    out += ["", "Replies by local hour (Claude Code + Codex)", "  hour  claude   codex"]
    for h in range(24):
        out.append(f"  {h:02d}:00 {c['replies_by_hour'][h]:>7} {x['replies_by_hour'][h]:>7}")
    out += ["", f"Overnight share (00:00-05:59): {pct(b['overnight_share'])}",
            f"Quietest hour: {hr(b['quietest_hour'])}   Busiest hour: {hr(b['busiest_hour'])}"]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Aggregate numbers about your coding-agent usage from local logs.")
    ap.add_argument("--since", type=parse_date, help="first local date to include, YYYY-MM-DD")
    ap.add_argument("--until", type=parse_date, help="last local date to include, YYYY-MM-DD")
    ap.add_argument("--tz", help="IANA timezone name (default: system local)")
    ap.add_argument("--claude-dir", default="~/.claude/projects")
    ap.add_argument("--codex-dir", default="~/.codex/sessions")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    a = ap.parse_args(argv)
    if a.tz:
        try:
            ZoneInfo(a.tz)
        except Exception:
            ap.error(f"unknown timezone {a.tz!r}")
    report = build_report(os.path.expanduser(a.claude_dir), os.path.expanduser(a.codex_dir), a.tz, a.since, a.until)
    print(json.dumps(report, indent=2) if a.json else render_table(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
