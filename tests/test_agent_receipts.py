import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import agent_receipts as ar  # noqa: E402

SECRET = "sk-SECRET-do-not-print-4242"


def write(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        for r in rows:
            fh.write((r if isinstance(r, str) else json.dumps(r)) + "\n")


def asst(mid, ts, inp=1, cw=0, cr=0, out=1, side=None, text="hi"):
    j = {"type": "assistant", "timestamp": ts,
         "message": {"id": mid, "content": [{"type": "text", "text": text}],
                     "usage": {"input_tokens": inp, "cache_creation_input_tokens": cw,
                               "cache_read_input_tokens": cr, "output_tokens": out}}}
    if side is not None:
        j["isSidechain"] = side
    return j


def codex_msg(ts, role="assistant", text="x"):
    return {"timestamp": ts, "type": "response_item",
            "payload": {"type": "message", "role": role, "content": [{"type": "output_text", "text": text}]}}


def codex_tok(ts, i, c, o):
    return {"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": i, "cached_input_tokens": c, "output_tokens": o,
                              "reasoning_output_tokens": 0, "total_tokens": i + o}}}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.claude = os.path.join(self.tmp.name, "claude")
        self.codex = os.path.join(self.tmp.name, "codex")

    def report(self, **kw):
        kw.setdefault("tz_name", "UTC")
        return ar.build_report(self.claude, self.codex, **kw)


class ClaudeTests(Base):
    def test_dedupe_and_sums(self):
        write(os.path.join(self.claude, "p", "s.jsonl"), [
            asst("a", "2026-10-01T10:00:00Z", inp=1, cw=10, cr=100, out=5),
            asst("a", "2026-10-01T10:00:01Z", inp=1, cw=10, cr=100, out=9),  # streamed copy, larger output
            asst("b", "2026-10-01T11:00:00Z", inp=2, cw=0, cr=50, out=1),
            {"type": "user", "timestamp": "2026-10-01T11:00:00Z"},
            "not json",
        ])
        c = self.report()["claude"]
        self.assertEqual(c["replies"], 2)
        self.assertEqual(c["tokens"], {"input_tokens": 3, "cache_creation_input_tokens": 10,
                                       "cache_read_input_tokens": 150, "output_tokens": 10, "total": 173})
        self.assertAlmostEqual(c["cache_read_share"], 150 / 173, places=4)

    def test_subagent_split(self):
        write(os.path.join(self.claude, "p", "s.jsonl"), [asst("m", "2026-10-01T10:00:00Z", cr=10, side=False)])
        write(os.path.join(self.claude, "p", "s", "subagents", "agent-1.jsonl"),
              [asst("s1", "2026-10-01T10:00:00Z", cr=70, side=True)])
        write(os.path.join(self.claude, "p", "s2.jsonl"), [asst("s2", "2026-10-01T10:00:00Z", cr=5, side=True)])
        self.assertEqual(self.report()["claude"]["cache_read_by_role"], {"main": 10, "subagent": 75})

    def test_hour_bucketing_with_timezone(self):
        write(os.path.join(self.claude, "s.jsonl"), [asst("a", "2026-10-01T03:30:00Z")])
        self.assertEqual(self.report(tz_name="UTC")["claude"]["replies_by_hour"][3], 1)
        h = self.report(tz_name="America/Detroit")["claude"]["replies_by_hour"]  # UTC-4 in October
        self.assertEqual(h[23], 1)
        self.assertEqual(sum(h), 1)

    def test_since_until_filter_uses_local_date(self):
        write(os.path.join(self.claude, "s.jsonl"), [
            asst("a", "2026-09-30T10:00:00Z"), asst("b", "2026-10-02T10:00:00Z"), asst("c", "2026-10-05T10:00:00Z"),
            asst("d", "2026-10-02T02:00:00Z")])  # Oct 1 22:00 in Detroit
        self.assertEqual(self.report(since=ar.parse_date("2026-10-02"))["claude"]["replies"], 3)
        self.assertEqual(self.report(since=ar.parse_date("2026-10-02"), tz_name="America/Detroit")["claude"]["replies"], 2)
        r = self.report(since=ar.parse_date("2026-10-01"), until=ar.parse_date("2026-10-02"))
        self.assertEqual(r["claude"]["replies"], 2)


class CodexTests(Base):
    def test_reply_counting(self):
        write(os.path.join(self.codex, "2026", "r.jsonl"), [
            codex_msg("2026-10-01T05:00:00Z"), codex_msg("2026-10-01T05:10:00Z"),
            codex_msg("2026-10-01T06:00:00Z", role="user"),
            {"timestamp": "2026-10-01T07:00:00Z", "type": "response_item", "payload": {"type": "reasoning"}}])
        x = self.report()["codex"]
        self.assertEqual(x["replies"], 2)
        self.assertEqual(x["replies_by_hour"][5], 2)

    def test_token_deltas_and_reset(self):
        write(os.path.join(self.codex, "r.jsonl"), [
            codex_tok("2026-10-01T05:00:00Z", 100, 40, 10),
            codex_tok("2026-10-02T05:00:00Z", 250, 100, 30),
            {"timestamp": "2026-10-02T06:00:00Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": None}}])
        x = self.report()["codex"]["tokens"]
        self.assertEqual((x["input_tokens"], x["cached_input_tokens"], x["output_tokens"]), (250, 100, 30))
        x = self.report(since=ar.parse_date("2026-10-02"))["codex"]["tokens"]
        self.assertEqual((x["input_tokens"], x["output_tokens"]), (150, 20))


class DerivedAndRobustness(Base):
    def test_derived(self):
        write(os.path.join(self.claude, "s.jsonl"), [
            asst("a", "2026-10-01T01:00:00Z"), asst("b", "2026-10-01T01:30:00Z"),
            asst("c", "2026-10-01T12:00:00Z"), asst("d", "2026-10-01T12:05:00Z"), asst("e", "2026-10-01T12:06:00Z")])
        b = self.report()["combined"]
        self.assertEqual(b["overnight_share"], 0.4)
        self.assertEqual(b["busiest_hour"], 12)
        self.assertEqual(b["quietest_hour"], 0)

    def test_missing_dirs(self):
        r = self.report()
        self.assertEqual(r["claude"]["replies"], 0)
        self.assertIsNone(r["combined"]["busiest_hour"])
        self.assertIn("Claude Code", ar.render_table(r))

    def test_cli_runs_with_missing_dirs(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ar.main(["--claude-dir", self.claude, "--codex-dir", self.codex, "--tz", "UTC", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["claude"]["replies"], 0)


class PrivacyTests(Base):
    def test_content_never_in_output(self):
        write(os.path.join(self.claude, "proj-" + SECRET, "s.jsonl"), [
            asst("a", "2026-10-01T10:00:00Z", text=SECRET),
            {"type": "user", "timestamp": "2026-10-01T10:00:00Z", "cwd": "/home/x/" + SECRET,
             "message": {"content": SECRET}},
            {"type": "assistant", "timestamp": "2026-10-01T10:00:00Z", "cwd": SECRET,
             "message": {"id": "z", "content": [{"type": "tool_use", "input": {"path": SECRET}}],
                         "usage": {"input_tokens": 1, "output_tokens": 1}}}])
        write(os.path.join(self.codex, "r.jsonl"), [codex_msg("2026-10-01T10:00:00Z", text=SECRET),
                                                    codex_tok("2026-10-01T10:00:00Z", 5, 0, 5)])
        r = self.report()
        for text in (json.dumps(r), ar.render_table(r)):
            self.assertNotIn(SECRET, text)
            self.assertNotIn("proj-", text)
        for argv in (["--json"], []):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ar.main(["--claude-dir", self.claude, "--codex-dir", self.codex, *argv])
            self.assertNotIn(SECRET, buf.getvalue())


if __name__ == "__main__":
    unittest.main()
