# agent-receipts: numbers about your own coding-agent usage, from local logs

**License:** MIT, see [LICENSE](LICENSE).

A single-file Python CLI that reads the session logs Claude Code and Codex already write on your machine. It prints token totals, cache-read share, replies by hour of day and an overnight share. Standard library only. Nothing leaves your machine.

## What it does

- **Claude Code tokens.** Input, cache write, cache read and output tokens, the total and the cache-read share of the total. Cache reads are split into main sessions and subagents.
- **Replies by local hour.** Assistant replies for Claude Code and Codex in 24 hourly buckets.
- **Codex tokens.** Input (with the cached part shown), output and total, when the logs contain `token_count` events.
- **Derived.** Overnight share (00:00 to 05:59 local), quietest hour and busiest hour.

## How it works

`agent_receipts.py` walks `~/.claude/projects/**/*.jsonl` and `~/.codex/sessions/**/*.jsonl`.

- Claude Code: lines with `type == "assistant"` are deduplicated by `message.id`. One reply is written to the log several times while it streams, so usage for an id is the per-field maximum across its copies and the timestamp is the first copy's. A reply counts as subagent work if its line has `isSidechain: true` or its file sits under a `subagents/` folder (both held for every reply in the author's logs).
- Codex: replies are `response_item` lines with payload type `message` and role `assistant`. The `token_count` events hold running totals for a session, so the tool takes the difference between consecutive events and assigns it to the later event's timestamp. That keeps `--since` and `--until` correct.

## Run it

Requires Python 3.11 or newer.

```bash
python3 agent_receipts.py
python3 agent_receipts.py --since 2026-10-01 --tz America/Detroit
python3 agent_receipts.py --json > receipts.json
python3 -m unittest discover -s tests -v   # 20 tests
```

| Flag | Meaning |
| --- | --- |
| `--since YYYY-MM-DD` | First local date to include. |
| `--until YYYY-MM-DD` | Last local date to include. |
| `--tz NAME` | IANA timezone, for example `Europe/London`. Default: system local. |
| `--claude-dir PATH` | Default `~/.claude/projects`. |
| `--codex-dir PATH` | Default `~/.codex/sessions`. |
| `--json` | Print JSON instead of a table. |

A missing directory counts as zero logs. It does not fail. A large history takes tens of seconds to read.

## Sample output

This is a made-up sample from a three-reply synthetic fixture. It is not real usage. The hourly rows are trimmed to the non-empty hours.

```text
agent-receipts (start to now, timezone UTC)

Claude Code: 1 log files, 3 replies
  input                        9
  cache write              1,200
  cache read             190,000
  output                   1,600
  total                  192,809
  cache-read share         98.5%
  cache read, main 130,000; subagent 60,000

Codex: 0 log files, 0 replies
  tokens: no token_count events found

  03:00       1       0
  14:00       2       0

Overnight share (00:00-05:59): 33.3%
Quietest hour: 00:00   Busiest hour: 14:00
```

## Fleet ledger

`fleet_ledger.py` is a second, separate entry point. It answers one question about running many agent sessions on one machine: how many were active at once, and what the heavy-job gate and the host did on the same days. It reads three local sources and prints one table per day. Aggregates only: no project names, paths, commands or session ids.

```bash
python3 fleet_ledger.py --since 2026-11-28 --until 2026-12-04 --tz America/Detroit
python3 fleet_ledger.py --json
```

| Flag | Meaning |
| --- | --- |
| `--since`, `--until` | First and last local date. Default: the last 7 days. |
| `--tz NAME` | IANA timezone. Default: system local. |
| `--state-dir PATH` | Workload gate state, read only. Default `~/.local/state/host-workload` (uses `receipts/*.json`). |
| `--steward-history PATH` | Host samples JSON list. Default `~/.local/state/machine-steward/history.json`. |
| `--claude-dir`, `--codex-dir` | Session logs, as in `agent_receipts.py`. |
| `--json` | Print JSON instead of a table. |

Definitions:

- **Session.** One Claude Code or Codex log file. A Claude Code subagent log counts with its parent session. A session is running in an hour if it has at least one assistant reply in that local hour. Thinking time and tool runs without a reply do not count, so this undercounts.
- **Sessions per hour.** Median and max, per day, over the hours that have at least one running session. `n_hrs` is the number of such hours. Hours with none are left out, so the median is not a share of the day.
- **Admitted.** Gate receipts whose request time falls on that day. The gate writes a receipt when a job finishes, so only participating jobs are seen.
- **Queued.** Admitted jobs that waited 1 second or more for a slot. Most admissions take well under a millisecond.
- **Refused.** Not shown. A job that times out or is cancelled while queued writes no receipt, so the source cannot tell refusals from jobs never started.
- **Nonzero exit.** Receipts with an exit code other than 0, for every heavy job. The receipts do not say which jobs were browser batches, so this is not a failed-browser-launch count.
- **Host memory.** Mean MemAvailable over MemTotal from the steward samples, with the sample count. The history holds no load average, so there is no load column.

It prints a warning when receipts in the range cover fewer than 7 continuous days, or when no job was ever queued.

Limits:

- One person's machine. Nothing here generalizes to other setups.
- The gate's policy changed during November (a second slot on Nov 10, memory limits on Dec 2), which confounds any comparison across days. Receipts are also kept only for the most recent files, so older days show zero admitted, which means no receipts, not no jobs.
- Session counts come from logs that tools may rotate or delete.

## Privacy

The tool parses each log line as JSON and uses only these fields: `type`, `timestamp`, `message.id`, `message.usage` counters, `isSidechain`, and for Codex the payload `type` and `role` and the `token_count` totals. It never stores or prints message text, prompts, tool output, file paths from inside logs or project names. Output holds aggregate numbers only. The tool makes no network calls. A test writes a secret-looking string into message text, working directories, tool input and a project folder name, then checks that it appears in neither the table nor the JSON. Read the short source file before you run it on logs you care about.

## Repository layout

- `agent_receipts.py`: the token and reply counter.
- `fleet_ledger.py`: the fleet ledger (imports helpers from `agent_receipts.py`).
- `tests/`: `unittest` suite with small synthetic fixtures written at test time.

## Scope and limits

- Local logs only. Usage on other machines, in the web apps or in deleted logs is not counted. Logs that a tool rotates or cleans up are missing from the totals.
- Tokens are not dollars. Providers price input, cache write, cache read and output differently, and plans differ. The tool does no cost estimate.
- Cache-read totals count every turn that re-reads the cached context, so they are far larger than the text you wrote. A high cache-read share is how long sessions work. It is not waste or a savings figure.
- Claude Code streams one reply into several log lines with growing counters. Taking the maximum per id is a judgement. Totals can differ a little from other tools that keep the first or last copy, or that read a database.
- Codex `input_tokens` already includes the cached part, so do not add the two. Codex tokens are omitted automatically when a log has no `token_count` events. Reasoning tokens are tracked in the code but not printed.
- Log formats are not a public contract. A tool update can change them. Verified against logs from October 2026.
- Each timestamp is converted with the timezone rules for its own date, so daylight saving is handled.
- Independent project, not affiliated with Anthropic or OpenAI.

## License

MIT, see [LICENSE](LICENSE).

Part of [Rahil Bhavan's projects](https://github.com/RahilBhavan).
