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
python3 -m unittest discover -s tests -v   # 10 tests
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

## Memory rot

`memory_rot.py` checks what a coding agent's persistent memory notes name against the live machine and GitHub. It reads markdown notes, pulls out file paths, scripts, PR numbers and GitHub repos, resolves each one and reports how many are stale, resolved or uncheckable, split by note age.

```
python3 memory_rot.py --hub-repo OWNER/NAME
python3 memory_rot.py --offline --json --out reports/
```

How it decides:

- Stale: an absolute or `~` path that does not exist, a relative path whose top folder exists under a root but whose file does not, a repo `gh` cannot find, a PR number `gh` cannot find in the repo.
- Resolved: the path exists, or `gh` finds the repo or PR. A PR counts as resolved whatever its state (open, merged or closed); the table lists the state counts separately. The tool does not read what the note claims about the PR, so a merged PR that a note still calls open is not flagged.
- Uncheckable: a bare file name such as `README.md` that is not found directly under a root, a relative path with no known top folder, a PR number whose repo is unclear (the note names two repos, or a repo and the hub), any repo or PR under `--offline`, and any `gh` error or timeout. A note with no extractable references also counts as uncheckable.
- Extraction is conservative. Paths need a known file extension or an absolute prefix. Placeholders (`<id>`, `*`, `{a,b}`, `...`), URLs and macOS-only locations are skipped. `Owner/name` counts only for owners seen in `github.com` links in the notes, given with `--owner`, or the signed-in `gh` user. A PR number counts only when the note names one repo, or says "hub" and `--hub-repo` is set.
- Relative paths are tried against the note's project folder (decoded from the folder name, `/` and `.` both becoming `-`, and left out if more than one directory fits), your home, and every folder named by an absolute path in the same note. `--root` replaces the defaults.
- Note age is the latest date written in the note (`2026-11-14` or `Nov 14`, year taken from today) that is not in the future, else the file's modification time. The table says how many came from each. Bands are under 14 days, 14 to 30, over 30.

Flags: `--memory-glob` (default `~/.claude/projects/*/memory/*.md`), `--extra FILE` (repeatable, for an `AGENTS.md`), `--root DIR`, `--owner NAME`, `--hub-repo OWNER/NAME`, `--offline`, `--today YYYY-MM-DD`, `--json`, `--out DIR` (writes `memory-rot-DATE.json`), `--show-stale`. Each `gh` call has a 15 second timeout and is cached for the run.

Privacy: the table and JSON hold counts only, with no note text, note names or paths. `--show-stale` adds a list of stale references with note names for local use; do not publish it. The tests use synthetic notes in a temp folder.

Limits:

- One store, one machine, one day. The tool has no history, so it cannot say how fast notes rot, only how many references are broken now. Age bands are small samples; read the `n` in each row.
- A path that lives on another machine (a laptop folder named in a note) shows as stale. A private repo your `gh` login cannot see also shows as stale. Placeholder file names without an obvious marker, such as `SML-03x.md`, can show as stale.
- A bare `#123` in a note that names a repo is assumed to belong to that repo. If the note means a different repo, the number may show as stale or resolve to the wrong item.
- Bare file names are the largest uncheckable group because the tool will not guess which folder they live in.

## Privacy

The tool parses each log line as JSON and uses only these fields: `type`, `timestamp`, `message.id`, `message.usage` counters, `isSidechain`, and for Codex the payload `type` and `role` and the `token_count` totals. It never stores or prints message text, prompts, tool output, file paths from inside logs or project names. Output holds aggregate numbers only. The tool makes no network calls. A test writes a secret-looking string into message text, working directories, tool input and a project folder name, then checks that it appears in neither the table nor the JSON. Read the short source file before you run it on logs you care about.

## Repository layout

- `agent_receipts.py`: the usage tool.
- `memory_rot.py`: the memory-note checker, a separate entry point with the same rules (standard library only).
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
