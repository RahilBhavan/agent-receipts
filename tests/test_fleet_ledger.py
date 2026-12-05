import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import fleet_ledger as fl  # noqa: E402
from test_agent_receipts import asst, codex_msg, write  # noqa: E402

SECRET = "SECRET-proj-name-4242"
UTC = dt.timezone.utc


def ns(s):
    return int(dt.datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp() * 1e9)


def receipt(rdir, ticket, queued, queue_seconds, code=0, project=SECRET):
    os.makedirs(rdir, exist_ok=True)
    with open(os.path.join(rdir, ticket + ".json"), "w") as fh:
        json.dump({"schema": 1, "ticket": ticket, "project": project, "argv0": SECRET, "queued_at": ns(queued),
                   "queue_seconds": queue_seconds, "exit_code": code, "run_seconds": 3.0}, fh)


def steward(path, samples):
    with open(path, "w") as fh:
        json.dump([{"observed_at": dt.datetime.fromisoformat(t).replace(tzinfo=UTC).timestamp(),
                    "memory_kib": {"MemAvailable": a, "MemTotal": 100}, "health": {}} for t, a in samples], fh)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        r = self.tmp.name
        self.claude, self.codex = os.path.join(r, "c"), os.path.join(r, "x")
        self.state, self.hist = os.path.join(r, "state"), os.path.join(r, "h.json")

    def rep(self, since="2026-12-01", until="2026-12-07"):
        return fl.build_report(self.claude, self.codex, self.state, self.hist, "UTC",
                               dt.date.fromisoformat(since), dt.date.fromisoformat(until))

    def day(self, r, d):
        return next(x for x in r["days"] if x["date"] == d)


class SessionTests(Base):
    def test_concurrency_definition(self):
        # hour 10: claude s1, claude s2 (+ its subagent), codex -> 3. hour 11: s1 only -> 1.
        write(os.path.join(self.claude, "p", "s1.jsonl"), [asst("a", "2026-12-02T10:05:00Z"), asst("b", "2026-12-02T11:05:00Z")])
        write(os.path.join(self.claude, "p", "s2.jsonl"), [asst("c", "2026-12-02T10:30:00Z")])
        write(os.path.join(self.claude, "p", "s2", "subagents", "agent-1.jsonl"), [asst("d", "2026-12-02T10:31:00Z")])
        write(os.path.join(self.codex, "2026", "r.jsonl"), [codex_msg("2026-12-02T10:59:00Z"),
                                                            codex_msg("2026-12-02T10:59:30Z", role="user")])
        d = self.day(self.rep(), "2026-12-02")
        self.assertEqual((d["active_hours"], d["sessions_max"], d["sessions_median"]), (2, 3, 2.0))

    def test_user_only_session_not_active_and_tz(self):
        write(os.path.join(self.codex, "r.jsonl"), [codex_msg("2026-12-02T10:00:00Z", role="user")])
        write(os.path.join(self.claude, "p", "s.jsonl"), [asst("a", "2026-12-02T23:30:00Z")])
        r = fl.build_report(self.claude, self.codex, self.state, self.hist, "America/Detroit",
                            dt.date(2026, 12, 2), dt.date(2026, 12, 3))
        self.assertEqual(self.day(r, "2026-12-02")["active_hours"], 1)  # 18:30 local on the 2nd
        self.assertEqual(self.day(r, "2026-12-03")["active_hours"], 0)
        self.assertIsNone(self.day(r, "2026-12-03")["sessions_max"])


class GateTests(Base):
    def test_receipts_aggregate(self):
        rd = os.path.join(self.state, "receipts")
        receipt(rd, "a", "2026-12-02T10:00:00", 0.0005)
        receipt(rd, "b", "2026-12-02T11:00:00", 6.0, code=1)
        receipt(rd, "c", "2026-12-02T12:00:00", 1.0, code=130)
        receipt(rd, "d", "2026-12-03T12:00:00", 0.2)
        open(os.path.join(rd, "bad.json"), "w").write("{nope")
        open(os.path.join(rd, "list.json"), "w").write("[]")
        r = self.rep()
        d = self.day(r, "2026-12-02")
        self.assertEqual((d["jobs_admitted"], d["jobs_queued"], d["jobs_nonzero_exit"]), (3, 2, 2))
        self.assertEqual(self.day(r, "2026-12-03")["jobs_admitted"], 1)
        self.assertEqual(r["receipts"], 4)
        self.assertIsNone(r["refused"])

    def test_steward_means(self):
        steward(self.hist, [("2026-12-02T01:00:00", 20), ("2026-12-02T02:00:00", 40), ("2026-12-09T00:00:00", 90)])
        d = self.day(self.rep(), "2026-12-02")
        self.assertEqual((d["host_samples"], d["mem_available_share_mean"]), (2, 0.3))

    def test_missing_sources(self):
        r = self.rep()
        self.assertEqual(r["receipts"], 0)
        self.assertTrue(all(d["jobs_admitted"] == 0 and d["host_samples"] == 0 for d in r["days"]))


class KillTests(Base):
    def test_warns_short_and_never_queued(self):
        receipt(os.path.join(self.state, "receipts"), "a", "2026-12-02T10:00:00", 0.0)
        w = " ".join(self.rep()["warnings"])
        self.assertIn("1 continuous day", w)
        self.assertIn("no heavy job was queued", w)

    def test_no_warning_for_seven_days_with_queueing(self):
        rd = os.path.join(self.state, "receipts")
        for i in range(7):
            receipt(rd, f"t{i}", f"2026-12-0{i + 1}T10:00:00", 5.0 if i == 3 else 0.0)
        r = self.rep()
        self.assertEqual((r["longest_receipt_run_days"], r["warnings"]), (7, []))

    def test_gap_breaks_run(self):
        rd = os.path.join(self.state, "receipts")
        for i in (1, 2, 3, 5, 6, 7, 8):
            receipt(rd, f"t{i}", f"2026-12-0{i}T10:00:00", 5.0)
        self.assertEqual(fl.build_report(self.claude, self.codex, self.state, self.hist, "UTC",
                                         dt.date(2026, 12, 1), dt.date(2026, 12, 8))["longest_receipt_run_days"], 4)


class PrivacyAndCli(Base):
    def test_no_private_strings_in_output(self):
        write(os.path.join(self.claude, SECRET, "s.jsonl"), [asst("a", "2026-12-02T10:00:00Z", text=SECRET)])
        receipt(os.path.join(self.state, "receipts"), "a", "2026-12-02T10:00:00", 9.0)
        steward(self.hist, [("2026-12-02T01:00:00", 20)])
        for extra in ([], ["--json"]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = fl.main(["--claude-dir", self.claude, "--codex-dir", self.codex, "--state-dir", self.state,
                              "--steward-history", self.hist, "--since", "2026-12-01", "--until", "2026-12-03",
                              "--tz", "UTC"] + extra)
            self.assertEqual(rc, 0)
            self.assertNotIn(SECRET, buf.getvalue())
            self.assertNotIn(self.tmp.name, buf.getvalue())
        self.assertIn("2026-12-02", buf.getvalue())

    def test_bad_args(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            fl.main(["--tz", "Not/AZone"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            fl.main(["--since", "2026-12-05", "--until", "2026-12-01"])


if __name__ == "__main__":
    unittest.main()
