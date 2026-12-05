#!/usr/bin/env python3
"""memory-rot: check what a coding agent's memory notes name against the live machine and GitHub.

Extracts file paths, scripts, PR numbers and GitHub repos from markdown notes, resolves each one
(filesystem, `gh`) and reports stale / resolved / uncheckable counts by note age.
Default output is aggregate numbers only: no note text, note names or paths.
Standard library only, Python 3.11+.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import re
import subprocess
import sys

KINDS = ("path", "script", "pr", "repo")
BANDS = ("<14d", "14-30d", ">30d")
SCRIPT_EXT = ("py", "sh", "js", "ts", "mjs")
FILE_EXT = SCRIPT_EXT + ("md", "json", "toml", "yaml", "yml", "txt", "csv", "html", "css", "sql",
                         "service", "timer", "png", "svg", "pdf", "tsx", "jsx", "lock", "cfg", "ini")
BARE_EXT = ("py", "md", "json", "toml", "sh", "yaml", "yml")
MONTHS = {m: i for i, m in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}
GH_TIMEOUT = 15

URL_RE = re.compile(r"https?://[^\s)>\]\"'`]+")
GH_RE = re.compile(r"(?<![\w/.-])(?:https?://)?(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)(?:/pull/(\d+))?")
OWNER_NAME_PR_RE = re.compile(r"(?<![\w/.-])([A-Za-z0-9][\w.-]*)/([A-Za-z0-9][\w.-]*)#(\d+)\b")
OWNER_NAME_RE = re.compile(r"(?<![\w/.~:@$-])([A-Za-z0-9][\w.-]*)/([A-Za-z0-9][\w.-]*)(?![\w/-])")
ABS_RE = re.compile(r"(?<![\w/.~:@$<{-])((?:/(?:home|tmp|etc|usr|opt|var|mnt|srv|root|data)|~)/[^\s`'\"<>()\[\]{}|,;*?$]+)")
REL_RE = re.compile(r"(?<![\w/.~:@$<{-])((?:\./)?(?:[\w.@+-]+/)+[\w.@+-]*\.(?:%s))(?![\w/<*{])" % "|".join(FILE_EXT))
BARE_RE = re.compile(r"(?<![\w/.~:@$<{-])([A-Za-z0-9_][\w+-]*(?:\.[\w+-]+)*\.(?:%s))(?![\w/<*{-])" % "|".join(BARE_EXT))
PR_WORD_RE = re.compile(r"\bPRs?\s*((?:#\d+(?:\s*(?:,|/|&|and)?\s*)?)+)")
BARE_PR_RE = re.compile(r"(?<![\w&/#])#([1-9]\d{0,4})\b")
HOST_RE = re.compile(r"[\w-]+(?:\.[\w-]+)*\.(?:com|io|org|net|dev|ai|app|co|edu|xyz|me|so)/")
HUB_RE = re.compile(r"\bhub\b", re.I)
ISO_RE = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
MD_RE = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? (\d{1,2})(?:, (20\d\d))?(?![\d])")


class FS:
    """Thin filesystem view so tests can substitute a fake."""

    def exists(self, p): return os.path.exists(p)
    def isdir(self, p): return os.path.isdir(p)

    def listdir(self, p):
        try:
            return os.listdir(p)
        except OSError:
            return []


def enc(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", name)


def decode_project_dir(folder: str, fs=None) -> str | None:
    """Decode a Claude project folder name back to a directory. None if unknown or ambiguous."""
    fs = fs or FS()
    if not folder.startswith("-"):
        return None
    found: list[str] = []

    def walk(base: str, rest: str):
        if len(found) > 1:
            return
        for entry in fs.listdir(base):
            e = enc(entry)
            full = os.path.join(base, entry)
            if rest == e and fs.isdir(full):
                found.append(full)
            elif rest.startswith(e + "-") and fs.isdir(full):
                walk(full, rest[len(e) + 1:])

    walk("/", folder[1:])
    return found[0] if len(found) == 1 else None


MAC_ONLY = ("/opt/homebrew", "~/Library")


def skip_path(p: str) -> bool:
    """Placeholders, ellipses and macOS-only locations that this machine cannot judge."""
    return ".." in p or "\u2026" in p or p.startswith(MAC_ONLY)


def clean_path(raw: str) -> str:
    p = re.sub(r":\d+(?:[-:]\d+)*$", "", raw.rstrip(".,;:!?)]'\""))
    return p.rstrip("/") if len(p) > 1 else p


def kind_of_path(p: str) -> str:
    return "script" if p.rsplit(".", 1)[-1].lower() in SCRIPT_EXT and "." in os.path.basename(p) else "path"


def strip_repo_name(name: str) -> str:
    name = name.rstrip(".")
    return name[:-4] if name.endswith(".git") else name


def corpus_owners(texts) -> set[str]:
    return {m.group(1).lower() for t in texts for m in GH_RE.finditer(t)}


def extract_refs(text: str, owners=(), hub_repo: str | None = None) -> list[dict]:
    """Return unique references as dicts: kind, value, and for PRs repo/explicit."""
    owners = {o.lower() for o in owners}
    refs: dict[tuple, dict] = {}

    def add(kind, value, **extra):
        refs.setdefault((kind, value, extra.get("repo")), {"kind": kind, "value": value, **extra})

    repos: set[str] = set()
    for m in GH_RE.finditer(text):
        name = strip_repo_name(m.group(2))
        if not name or name in ("pull", "issues"):
            continue
        repo = f"{m.group(1)}/{name}"
        repos.add(repo)
        add("repo", repo)
        if m.group(3):
            add("pr", m.group(3), repo=repo, explicit=True)
    text = GH_RE.sub(" ", text)
    text = URL_RE.sub(" ", text)
    for m in OWNER_NAME_PR_RE.finditer(text):
        if m.group(1).lower() in owners:
            repo = f"{m.group(1)}/{strip_repo_name(m.group(2))}"
            repos.add(repo)
            add("repo", repo)
            add("pr", m.group(3), repo=repo, explicit=True)
    for m in OWNER_NAME_RE.finditer(text):
        name = strip_repo_name(m.group(2))
        if m.group(1).lower() in owners and name and name.rsplit(".", 1)[-1].lower() not in FILE_EXT:
            repos.add(f"{m.group(1)}/{name}")
            add("repo", f"{m.group(1)}/{name}")
    text = OWNER_NAME_PR_RE.sub(" ", text)
    for m in ABS_RE.finditer(text):
        nxt = text[m.end():m.end() + 1]
        if nxt and nxt in "<*{$[":
            continue
        p = clean_path(m.group(1))
        if p and not skip_path(p) and (p.count("/") >= 2 or (p.startswith("~/") and len(p) > 2)):
            add(kind_of_path(p), p)
    text = ABS_RE.sub(" ", text)
    for m in REL_RE.finditer(text):
        dirs = m.group(1).split("/")[:-1]
        if HOST_RE.match(m.group(1)) or skip_path(m.group(1)) or any(
                d.rsplit(".", 1)[-1] in FILE_EXT and "." in d for d in dirs):
            continue
        add(kind_of_path(m.group(1)), clean_path(m.group(1)).removeprefix("./"))
    text = REL_RE.sub(" ", text)
    for m in BARE_RE.finditer(text):
        add(kind_of_path(m.group(1)), m.group(1))
    names = set(repos)
    if hub_repo and HUB_RE.search(text):
        names.add(hub_repo)
    target = next(iter(names)) if len(names) == 1 else None
    if not names:
        return list(refs.values())
    numbers = {m.group(1) for g in PR_WORD_RE.finditer(text) for m in re.finditer(r"#(\d+)", g.group(1))}
    for m in BARE_PR_RE.finditer(text):
        before = text[max(0, m.start() - 14):m.start()].lower()
        n = m.group(1)
        if len(n) == 3 and len(set(n)) == 1 or re.search(r"colou?r|hex|issues?\s*$|step\s*$|no\.?\s*$", before):
            continue
        numbers.add(n)
    for n in sorted(numbers, key=int):
        add("pr", n, repo=target, explicit=False)
    return list(refs.values())


def note_age(text: str, mtime: float, today: dt.date) -> tuple[int, str]:
    """Age in days from the latest dated mention not in the future, else from mtime."""
    dates = []
    for m in ISO_RE.finditer(text):
        try:
            dates.append(dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    for m in MD_RE.finditer(text):
        try:
            dates.append(dt.date(int(m.group(3) or today.year), MONTHS[m.group(1)], int(m.group(2))))
        except ValueError:
            pass
    past = [d for d in dates if d <= today]
    if past:
        return (today - max(past)).days, "text"
    return (today - dt.date.fromtimestamp(mtime)).days, "mtime"


def age_band(days: int) -> str:
    return BANDS[0] if days < 14 else BANDS[1] if days <= 30 else BANDS[2]


def run_gh(args: list[str], timeout: int = GH_TIMEOUT) -> tuple[int, str, str]:
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "GH_PROMPT_DISABLED": "1"})
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError:
        return 127, "", "gh not available"


class Resolver:
    def __init__(self, fs=None, gh=None, offline=False, home=None, roots=None):
        self.fs, self.gh, self.offline = fs or FS(), gh or run_gh, offline
        self.home = home or os.path.expanduser("~")
        self.roots = roots
        self.cache: dict[tuple, tuple] = {}
        self.pr_states: dict[str, int] = {}
        self.gh_calls = 0

    def gh_lookup(self, key, args, missing):
        if key not in self.cache:
            self.gh_calls += 1
            rc, out, err = self.gh(args)
            if rc == 0:
                self.cache[key] = ("resolved", out)
            elif any(s in err for s in missing):
                self.cache[key] = ("stale", "")
            else:
                self.cache[key] = ("uncheckable", "timeout" if rc == 124 else "gh_error")
        return self.cache[key]

    def repo(self, repo):
        if self.offline:
            return "uncheckable", "offline"
        s, r = self.gh_lookup(("repo", repo), ["repo", "view", repo, "--json", "nameWithOwner"],
                              ("Could not resolve to a Repository",))
        return s, ("" if s == "stale" else r if s == "uncheckable" else "")

    def pr(self, ref):
        if self.offline:
            return "uncheckable", "offline"
        if not ref.get("repo"):
            return "uncheckable", "ambiguous_repo"
        n, repo = ref["value"], ref["repo"]
        s, out = self.gh_lookup(("pr", repo, n), ["pr", "view", n, "-R", repo, "--json", "state"],
                                ("Could not resolve to a PullRequest", "no pull requests found"))
        if s == "stale" and not ref.get("explicit", True):
            s, out = self.gh_lookup(("issue", repo, n), ["issue", "view", n, "-R", repo, "--json", "state"],
                                    ("Could not resolve to an issue", "Could not resolve to an Issue"))
        if s == "resolved":
            try:
                st = json.loads(out).get("state", "UNKNOWN")
            except ValueError:
                st = "UNKNOWN"
            self.pr_states[st] = self.pr_states.get(st, 0) + 1
            return "resolved", ""
        return s, ("" if s == "stale" else out)

    def path(self, ref, roots):
        p = ref["value"]
        if p.startswith("~/"):
            p = os.path.join(self.home, p[2:])
        if p.startswith("/"):
            return ("resolved", "") if self.fs.exists(p) else ("stale", "")
        for root in roots:
            if self.fs.exists(os.path.join(root, p)):
                return "resolved", ""
        if "/" not in p:
            return "uncheckable", "bare_name"
        first = p.split("/")[0]
        if any(self.fs.exists(os.path.join(root, first)) for root in roots):
            return "stale", ""
        return "uncheckable", "no_anchor"

    def resolve(self, ref, roots):
        if ref["kind"] == "repo":
            return self.repo(ref["value"])
        if ref["kind"] == "pr":
            return self.pr(ref)
        return self.path(ref, roots)


def note_roots(refs, project_dir, home, fs, override=None):
    roots = list(override) if override else [d for d in (project_dir, home) if d]
    for r in refs:
        if r["kind"] in ("path", "script") and (r["value"].startswith("/") or r["value"].startswith("~/")):
            p = os.path.join(home, r["value"][2:]) if r["value"].startswith("~/") else r["value"]
            d = p if fs.isdir(p) else os.path.dirname(p)
            if fs.isdir(d) and d not in roots:
                roots.append(d)
    return roots


def blank_counts():
    return {"notes": 0, "notes_no_refs": 0, "notes_with_stale": 0, "refs": 0,
            "stale": 0, "resolved": 0, "uncheckable": 0}


def analyse(notes, resolver, owners, hub_repo, today, fs=None, root_override=None):
    """notes: iterable of dicts with text, mtime, project (folder name or None)."""
    fs = fs or resolver.fs
    res = {"notes": 0, "notes_no_refs": 0, "refs": {k: 0 for k in KINDS},
           "status": {"stale": 0, "resolved": 0, "uncheckable": 0},
           "status_by_kind": {k: {"stale": 0, "resolved": 0, "uncheckable": 0} for k in KINDS},
           "uncheckable_reasons": {}, "age_source": {"text": 0, "mtime": 0},
           "bands": {b: blank_counts() for b in BANDS}, "stale_refs": []}
    for note in notes:
        refs = extract_refs(note["text"], owners, hub_repo)
        days, src = note_age(note["text"], note["mtime"], today)
        band = res["bands"][age_band(days)]
        res["notes"] += 1
        band["notes"] += 1
        res["age_source"][src] += 1
        if not refs:
            res["notes_no_refs"] += 1
            band["notes_no_refs"] += 1
            continue
        pdir = note.get("root") or (decode_project_dir(note["project"], fs) if note.get("project") else None)
        roots = note_roots(refs, pdir, resolver.home, fs, root_override)
        had_stale = False
        for ref in refs:
            status, reason = resolver.resolve(ref, roots)
            res["refs"][ref["kind"]] += 1
            res["status"][status] += 1
            res["status_by_kind"][ref["kind"]][status] += 1
            band["refs"] += 1
            band[status] += 1
            if status == "uncheckable":
                res["uncheckable_reasons"][reason] = res["uncheckable_reasons"].get(reason, 0) + 1
            if status == "stale":
                had_stale = True
                res["stale_refs"].append({"note": note.get("name"), "kind": ref["kind"], "value": ref["value"],
                                          "repo": ref.get("repo"), "age_days": days})
        band["notes_with_stale"] += had_stale
    return res


def load_notes(memory_glob: str, extras=()):
    notes = []
    for path in sorted(glob.glob(os.path.expanduser(memory_glob), recursive=True)):
        if os.path.isfile(path):
            project = os.path.basename(os.path.dirname(os.path.dirname(path))) \
                if os.path.basename(os.path.dirname(path)) == "memory" else None
            notes.append(read_note(path, project))
    for path in extras:
        path = os.path.expanduser(path)
        if os.path.isfile(path):
            notes.append(read_note(path, None, os.path.dirname(os.path.abspath(path))))
    return notes


def read_note(path, project, root=None):
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    return {"name": os.path.basename(path), "text": text, "mtime": os.path.getmtime(path),
            "project": project, "root": root}


def build_report(notes, today, offline=False, owners=(), hub_repo=None, roots=None, fs=None, gh=None, home=None):
    owners = set(owners) | corpus_owners(n["text"] for n in notes)
    resolver = Resolver(fs=fs, gh=gh, offline=offline, home=home)
    if not offline and not owners:
        rc, out, _ = (gh or run_gh)(["api", "user", "--jq", ".login"])
        if rc == 0 and out.strip():
            owners.add(out.strip())
    if hub_repo:
        owners.add(hub_repo.split("/")[0])
    res = analyse(notes, resolver, owners, hub_repo, today, root_override=roots)
    res.update({"date": today.isoformat(), "offline": offline, "pr_states": resolver.pr_states,
                "gh_calls": resolver.gh_calls})
    return res


def share(num, den):
    return None if not den else round(num / den, 3)


def public_report(res: dict) -> dict:
    out = {k: v for k, v in res.items() if k != "stale_refs"}
    out["stale_share_of_checkable"] = share(res["status"]["stale"], res["status"]["stale"] + res["status"]["resolved"])
    return out


def render_table(res: dict, show_stale=False) -> str:
    s = res["status"]
    total = sum(res["refs"].values())
    out = [f"memory-rot ({res['date']}{', offline' if res['offline'] else ''})", "",
           f"Notes checked: {res['notes']} (no extractable references, so uncheckable: {res['notes_no_refs']})",
           f"Age source: {res['age_source']['text']} from a date in the note, {res['age_source']['mtime']} from file mtime",
           f"References found: {total}", "",
           f"{'kind':<8}{'n':>6}{'stale':>8}{'resolved':>10}{'uncheckable':>13}"]
    for k in KINDS:
        d = res["status_by_kind"][k]
        out.append(f"{k:<8}{res['refs'][k]:>6}{d['stale']:>8}{d['resolved']:>10}{d['uncheckable']:>13}")
    out.append(f"{'all':<8}{total:>6}{s['stale']:>8}{s['resolved']:>10}{s['uncheckable']:>13}")
    out += ["", f"{'note age':<9}{'notes':>6}{'no refs':>9}{'refs':>6}{'stale':>7}{'resolved':>10}{'uncheck.':>10}"
            f"{'stale of checkable':>20}"]
    for b in BANDS:
        d = res["bands"][b]
        sh = share(d["stale"], d["stale"] + d["resolved"])
        cell = "n/a" if sh is None else f"{sh * 100:.1f}% (n={d['stale'] + d['resolved']})"
        out.append(f"{b:<9}{d['notes']:>6}{d['notes_no_refs']:>9}{d['refs']:>6}{d['stale']:>7}"
                   f"{d['resolved']:>10}{d['uncheckable']:>10}{cell:>20}")
    sh = share(s["stale"], s["stale"] + s["resolved"])
    out.append(f"\nStale share of checkable references: {'n/a' if sh is None else f'{sh * 100:.1f}%'} "
               f"(n={s['stale'] + s['resolved']})")
    if res["uncheckable_reasons"]:
        out.append("Uncheckable reasons: " + ", ".join(f"{k} {v}" for k, v in sorted(res["uncheckable_reasons"].items())))
    if res["pr_states"]:
        out.append("PR states found: " + ", ".join(f"{k.lower()} {v}" for k, v in sorted(res["pr_states"].items())))
    if show_stale:
        out += ["", "Stale references (local use, contains note names and paths):"]
        out += [f"  {r['note']}  {r['kind']}  {r['value']}" + (f"  ({r['repo']})" if r["repo"] else "")
                + f"  age {r['age_days']}d" for r in res["stale_refs"]]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Check memory-note references against the machine and GitHub.")
    ap.add_argument("--memory-glob", default="~/.claude/projects/*/memory/*.md")
    ap.add_argument("--extra", action="append", default=[], help="extra instruction file (repeatable)")
    ap.add_argument("--root", action="append", default=None, help="root for relative paths (repeatable; replaces defaults)")
    ap.add_argument("--owner", action="append", default=[], help="GitHub owner whose Owner/name mentions count (repeatable)")
    ap.add_argument("--hub-repo", help="OWNER/NAME that a note's bare PR numbers refer to when it mentions 'hub'")
    ap.add_argument("--offline", action="store_true", help="skip gh: repos and PRs become uncheckable")
    ap.add_argument("--today", type=dt.date.fromisoformat, default=None, help="override today, YYYY-MM-DD")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    ap.add_argument("--out", help="directory for a dated JSON file")
    ap.add_argument("--show-stale", action="store_true", help="list stale references (local use only)")
    a = ap.parse_args(argv)
    today = a.today or dt.date.today()
    notes = load_notes(a.memory_glob, a.extra)
    res = build_report(notes, today, a.offline, a.owner, a.hub_repo, a.root)
    data = public_report(res)
    if a.show_stale:
        data["stale_refs"] = res["stale_refs"]
    if a.out:
        os.makedirs(os.path.expanduser(a.out), exist_ok=True)
        with open(os.path.join(os.path.expanduser(a.out), f"memory-rot-{today.isoformat()}.json"), "w") as fh:
            json.dump(data, fh, indent=2)
    print(json.dumps(data, indent=2) if a.json else render_table(res, a.show_stale))
    return 0


if __name__ == "__main__":
    sys.exit(main())
