import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import memory_rot as mr  # noqa: E402

TODAY = dt.date(2026, 12, 5)
SECRET = "zebra-quartz-fixture-sentence"


class FakeFS:
    def __init__(self, files=(), dirs=()):
        self.files, self.dirs = set(files), set(dirs)
        for f in list(self.files | self.dirs):
            d = os.path.dirname(f)
            while d and d != "/":
                self.dirs.add(d)
                d = os.path.dirname(d)

    def exists(self, p): return p in self.files or p in self.dirs
    def isdir(self, p): return p in self.dirs

    def listdir(self, p):
        p = p.rstrip("/")
        return sorted({q[len(p) + 1:].split("/")[0] for q in self.files | self.dirs
                       if q.startswith(p + "/") and len(q) > len(p) + 1})


class FakeGh:
    def __init__(self, repos=(), prs=None, fail=None):
        self.repos, self.prs, self.fail, self.calls = set(repos), prs or {}, fail, []

    def __call__(self, args):
        self.calls.append(args)
        if self.fail:
            return self.fail
        if args[:2] == ["repo", "view"]:
            return (0, "{}", "") if args[2] in self.repos else (1, "", "Could not resolve to a Repository")
        if args[:2] == ["pr", "view"]:
            st = self.prs.get((args[4], args[2]))
            return (0, json.dumps({"state": st}), "") if st else (1, "", "Could not resolve to a PullRequest")
        if args[:2] == ["issue", "view"]:
            return 1, "", "Could not resolve to an issue"
        return 1, "", "unknown"


def vals(refs, kind=None):
    return sorted(r["value"] for r in refs if kind is None or r["kind"] == kind)


class ExtractTests(unittest.TestCase):
    def test_true_positives(self):
        t = ("See /home/u/proj/a.py and ~/notes/b.md plus docs/guide.md, run scripts/go.sh. "
             "Also README.md. Repo https://github.com/Own/thing and Own/other.")
        refs = mr.extract_refs(t, owners={"own"})
        self.assertEqual(vals(refs, "script"), ["/home/u/proj/a.py", "scripts/go.sh"])
        self.assertEqual(vals(refs, "path"), ["README.md", "docs/guide.md", "~/notes/b.md"])
        self.assertEqual(vals(refs, "repo"), ["Own/other", "Own/thing"])

    def test_false_positives_skipped(self):
        t = ("and/or either/or, e.g. Node.js, v1.5.1, see https://example.com/a/b.md and example.com/page.html, "
             "/home/u/<id>/x.json, /tmp/run-*/out.txt, ~/glob/{a,b}.py, a color #333, Unknown/repo, "
             "desk.py/satmath.py, exports/.../x.md, ~/Library/Application, /opt/homebrew/bin/brew")
        refs = mr.extract_refs(t, owners={"own"})
        self.assertEqual(refs, [])

    def test_line_suffix_and_punctuation_stripped(self):
        refs = mr.extract_refs("Look at /home/u/x.py:42, then (~/dir/y.md).", owners=())
        self.assertEqual(vals(refs), ["/home/u/x.py", "~/dir/y.md"])

    def test_pr_needs_a_repo(self):
        self.assertEqual(mr.extract_refs("PR #12 merged and #13 open", owners=()), [])
        refs = mr.extract_refs("In https://github.com/Own/thing PR #12 merged, #13 open, #14.", owners=())
        self.assertEqual([(r["value"], r["repo"]) for r in refs if r["kind"] == "pr"],
                         [("12", "Own/thing"), ("13", "Own/thing"), ("14", "Own/thing")])

    def test_pr_hub_and_ambiguity(self):
        refs = mr.extract_refs("The hub PR #7 landed", owners=(), hub_repo="Own/hub")
        self.assertEqual([(r["value"], r["repo"]) for r in refs if r["kind"] == "pr"], [("7", "Own/hub")])
        refs = mr.extract_refs("The hub PR #7, repo github.com/Own/x", owners=(), hub_repo="Own/hub")
        self.assertEqual([r["repo"] for r in refs if r["kind"] == "pr"], [None])

    def test_pr_url_and_explicit_form(self):
        refs = mr.extract_refs("github.com/Own/a/pull/5 and Own/b#6", owners={"own"})
        prs = {(r["value"], r["repo"]) for r in refs if r["kind"] == "pr"}
        self.assertEqual(prs, {("5", "Own/a"), ("6", "Own/b")})

    def test_bare_hash_guards(self):
        refs = mr.extract_refs("repo Own/x issue #4, color #333, #111, item #9", owners={"own"})
        self.assertEqual([r["value"] for r in refs if r["kind"] == "pr"], ["9"])

    def test_dedupe(self):
        refs = mr.extract_refs("/home/u/a.py /home/u/a.py", owners=())
        self.assertEqual(len(refs), 1)


class DecodeTests(unittest.TestCase):
    def fs(self):
        return FakeFS(dirs=["/home/x/.t3/projects/main", "/home/x/mecg-website", "/home/x/mecg/website"])

    def test_decodes_dot_dir(self):
        self.assertEqual(mr.decode_project_dir("-home-x--t3-projects-main", self.fs()), "/home/x/.t3/projects/main")

    def test_ambiguous_is_none(self):
        # mecg-website and mecg/website encode identically
        self.assertIsNone(mr.decode_project_dir("-home-x-mecg-website", self.fs()))

    def test_unique_dash_name(self):
        fs = FakeFS(dirs=["/home/x/mecg-website"])
        self.assertEqual(mr.decode_project_dir("-home-x-mecg-website", fs), "/home/x/mecg-website")

    def test_missing_and_malformed(self):
        self.assertIsNone(mr.decode_project_dir("-home-x-gone", self.fs()))
        self.assertIsNone(mr.decode_project_dir("home-x", self.fs()))


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.fs = FakeFS(files=["/home/x/proj/src/a.py", "/home/x/proj/README.md", "/home/x/data/f.json"])
        self.r = mr.Resolver(fs=self.fs, gh=FakeGh(), home="/home/x")

    def path(self, v, roots=("/home/x/proj", "/home/x")):
        return self.r.path({"kind": "path", "value": v}, list(roots))

    def test_absolute(self):
        self.assertEqual(self.path("/home/x/data/f.json")[0], "resolved")
        self.assertEqual(self.path("/home/x/data/gone.json")[0], "stale")
        self.assertEqual(self.path("~/data/f.json")[0], "resolved")
        self.assertEqual(self.path("~/data/gone.json")[0], "stale")

    def test_relative(self):
        self.assertEqual(self.path("src/a.py")[0], "resolved")
        self.assertEqual(self.path("src/gone.py")[0], "stale")        # parent dir known
        self.assertEqual(self.path("nowhere/gone.py"), ("uncheckable", "no_anchor"))
        self.assertEqual(self.path("README.md")[0], "resolved")
        self.assertEqual(self.path("OTHER.md"), ("uncheckable", "bare_name"))

    def test_note_roots_use_named_dirs(self):
        refs = mr.extract_refs("~/proj/src/a.py then a.py", owners=())
        roots = mr.note_roots(refs, None, "/home/x", self.fs)
        self.assertIn("/home/x/proj/src", roots)
        self.assertEqual(self.r.path({"kind": "path", "value": "a.py"}, roots)[0], "resolved")

    def test_repo_and_pr_via_gh(self):
        gh = FakeGh(repos={"O/r"}, prs={("O/r", "5"): "MERGED"})
        r = mr.Resolver(fs=self.fs, gh=gh)
        self.assertEqual(r.repo("O/r")[0], "resolved")
        self.assertEqual(r.repo("O/gone")[0], "stale")
        self.assertEqual(r.pr({"value": "5", "repo": "O/r"})[0], "resolved")
        self.assertEqual(r.pr({"value": "6", "repo": "O/r"})[0], "stale")
        self.assertEqual(r.pr({"value": "6", "repo": None}), ("uncheckable", "ambiguous_repo"))
        self.assertEqual(r.pr_states, {"MERGED": 1})

    def test_bare_number_falls_back_to_issue_miss(self):
        r = mr.Resolver(fs=self.fs, gh=FakeGh())
        self.assertEqual(r.pr({"value": "9", "repo": "O/r", "explicit": False})[0], "stale")

    def test_gh_cache_one_call_per_ref(self):
        gh = FakeGh(repos={"O/r"})
        r = mr.Resolver(fs=self.fs, gh=gh)
        for _ in range(3):
            r.repo("O/r")
        self.assertEqual(len(gh.calls), 1)

    def test_offline_and_errors_uncheckable(self):
        gh = FakeGh(repos={"O/r"})
        off = mr.Resolver(fs=self.fs, gh=gh, offline=True)
        self.assertEqual(off.repo("O/r"), ("uncheckable", "offline"))
        self.assertEqual(off.pr({"value": "1", "repo": "O/r"}), ("uncheckable", "offline"))
        self.assertEqual(gh.calls, [])
        self.assertEqual(mr.Resolver(gh=FakeGh(fail=(124, "", "timeout"))).repo("O/r"), ("uncheckable", "timeout"))
        self.assertEqual(mr.Resolver(gh=FakeGh(fail=(1, "", "auth required"))).repo("O/r"), ("uncheckable", "gh_error"))


class AgeTests(unittest.TestCase):
    def test_iso_and_month_day(self):
        mtime = dt.datetime(2026, 12, 4).timestamp()
        self.assertEqual(mr.note_age("saved 2026-11-20", mtime, TODAY), (15, "text"))
        self.assertEqual(mr.note_age("on Nov 14 we", mtime, TODAY), (21, "text"))
        self.assertEqual(mr.note_age("Oct 3, 2025 and Nov 4", mtime, TODAY), (31, "text"))

    def test_latest_past_date_wins_and_future_ignored(self):
        mtime = dt.datetime(2026, 12, 4).timestamp()
        self.assertEqual(mr.note_age("Nov 1, plan to Dec 24 and 2027-01-01, Dec 2", mtime, TODAY), (3, "text"))
        self.assertEqual(mr.note_age("sprint until Dec 24", mtime, TODAY), (1, "mtime"))

    def test_no_false_dates(self):
        mtime = dt.datetime(2026, 11, 5).timestamp()
        self.assertEqual(mr.note_age("grad May 2029, may 5 items, Mar 40", mtime, TODAY), (30, "mtime"))

    def test_bands(self):
        self.assertEqual([mr.age_band(d) for d in (0, 13, 14, 30, 31)],
                         ["<14d", "<14d", "14-30d", "14-30d", ">30d"])


class EndToEndTests(unittest.TestCase):
    def make(self, tmp):
        mem = os.path.join(tmp, ".claude", "projects", "-home-x-proj", "memory")
        os.makedirs(mem)
        notes = {
            "a.md": f"{SECRET} 2026-12-01 /home/x/proj/src/a.py /home/x/proj/gone.py Own/thing Own/missing",
            "b.md": f"{SECRET} 2026-10-01 PR #5 and PR #6 in Own/thing",
            "c.md": f"{SECRET} 2026-11-10 just prose",
        }
        for n, t in notes.items():
            with open(os.path.join(mem, n), "w") as fh:
                fh.write(t)
        return os.path.join(tmp, ".claude", "projects", "*", "memory", "*.md")

    def report(self, tmp, offline=False):
        fs = FakeFS(files=["/home/x/proj/src/a.py"])
        gh = FakeGh(repos={"Own/thing"}, prs={("Own/thing", "5"): "OPEN"})
        notes = mr.load_notes(self.make(tmp))
        return mr.build_report(notes, TODAY, offline=offline, owners={"Own"}, fs=fs, gh=gh, home="/home/x")

    def test_counts_and_bands(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self.report(tmp)
        self.assertEqual(res["notes"], 3)
        self.assertEqual(res["notes_no_refs"], 1)
        self.assertEqual(res["refs"], {"path": 0, "script": 2, "pr": 2, "repo": 3})
        self.assertEqual(res["status"], {"stale": 3, "resolved": 4, "uncheckable": 0})
        self.assertEqual(res["bands"]["<14d"]["stale"], 2)
        self.assertEqual(res["bands"]["14-30d"]["notes_no_refs"], 1)
        self.assertEqual(res["bands"][">30d"]["stale"], 1)
        self.assertEqual(res["bands"][">30d"]["refs"], 3)
        self.assertEqual(res["bands"][">30d"]["notes_with_stale"], 1)
        self.assertEqual(res["age_source"], {"text": 3, "mtime": 0})

    def test_offline_marks_remote_uncheckable(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self.report(tmp, offline=True)
        self.assertEqual(res["status"], {"stale": 1, "resolved": 1, "uncheckable": 5})
        self.assertEqual(res["uncheckable_reasons"], {"offline": 5})

    def test_default_output_has_no_note_text_or_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self.report(tmp)
            table = mr.render_table(res)
            blob = json.dumps(mr.public_report(res))
        for out in (table, blob):
            for banned in (SECRET, "/home/x", "gone.py", "Own/", "a.md", "proj"):
                self.assertNotIn(banned, out)

    def test_show_stale_lists_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self.report(tmp)
        table = mr.render_table(res, show_stale=True)
        self.assertIn("/home/x/proj/gone.py", table)
        self.assertIn("Own/missing", table)

    def test_cli_writes_dated_json_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            glob_ = self.make(tmp)
            out = os.path.join(tmp, "out")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = mr.main(["--memory-glob", glob_, "--offline", "--today", "2026-12-05", "--out", out, "--json"])
            self.assertEqual(rc, 0)
            with open(os.path.join(out, "memory-rot-2026-12-05.json")) as fh:
                saved = json.load(fh)
            self.assertEqual(saved["notes"], 3)
            self.assertNotIn("stale_refs", saved)
            self.assertNotIn(SECRET, buf.getvalue())


if __name__ == "__main__":
    unittest.main()
