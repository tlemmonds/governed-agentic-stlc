"""Accepted test changes as a draft pull request on the application's repository (D31).

D30 keeps GATE out of the application's repository. This is the one exception, and it is narrow:

* off unless ``AUT_REPO_PULL_REQUESTS=1``;
* only Kane test files (``.testmuai/tests/**/*_test.md``): added, changed or deleted;
* only changes a named human accepted, and only when a named human asks for the pull request;
* a new branch and a **draft** pull request, never a push to an existing branch, never a merge.

The local clone's checkout, index and branches are never touched: the commit is made in a
temporary clone that borrows its objects, from the current tip of the base branch.

Files are drafted by a model (:mod:`stlc.agents.test_author`). :func:`unsupported_values` then
compares every number in a changed expectation with the story, the area's existing tests and the
oracle's fee arithmetic. Anything else is shown to the person, who must confirm it.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

from stlc.agents import test_author
from stlc.audit import AuditLog, sha256_json
from stlc.llm_gateway import LLMSettings, call_llm
from stlc.oracle.money import cash_advance_fee
from stlc.redact import redact_text
from stlc.stories.aut_repo import TESTS_ROOT, AutRepo, AutRepoError, topics

MAX_FILES = 12
MAX_CHARS = 12_000
MAX_EXAMPLES = 12
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{2,70}")
_PATH = re.compile(re.escape(TESTS_ROOT) + r"/(?:[\w-]+/)+[\w-]+_test\.md")
_GITHUB = re.compile(r"(?:git@github\.com:|https://github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?$")
_URL = re.compile(r"https?://", re.IGNORECASE)
_EXPECTS = re.compile(r"\b(assert|verif\w+|expect\w*|reads?|contains?|shows?|equals?)\b", re.I)
_NUMBER = re.compile(r"(?<![\w.\-])\$?(\d[\d,]*(?:\.\d+)?)(?![\w\-])")
# what a test asks for: {"amount":"50"} in a request, or a value typed into a field
_AMOUNT = re.compile(r"""(?:"amount"\s*:\s*"?|\b[Ee]nter\s+['"]?\$?)(\d[\d,]*(?:\.\d+)?)""")
_LIST_NUMBER = re.compile(r"^\s*\d+\.\s+")
_HTTP_STATUS = {Decimal(200), Decimal(400)}  # the application's accepted / rejected convention
# what git and gh need from the environment; GATE's own keys are not passed on
_ENV = ("PATH", "HOME", "USER", "LANG", "TMPDIR", "SSH_AUTH_SOCK", "GH_TOKEN", "GH_CONFIG_DIR")


class PullRequestError(RuntimeError):
    """The pull request was not made; the message says why."""


def enabled() -> bool:
    return os.environ.get("AUT_REPO_PULL_REQUESTS", "").strip() == "1"


def base_branch() -> str:
    return os.environ.get("AUT_REPO_BASE", "").strip() or "main"


def plan(decisions: list[dict[str, Any]], repo_tests: list[Any]) -> dict[str, Any]:
    """What the accepted changes mean for the application's Kane files. ``decisions`` are the
    accept records; a Test Manager case counts as the file it was made from."""
    by_id = {t.id: t for t in repo_tests if t.kind == "kane"}
    by_tc = {t.tc_id: t for t in by_id.values() if t.tc_id}
    out: dict[str, Any] = {"new": [], "modify": [], "delete": [], "follow_up": []}
    taken: set[str] = set()
    for d in decisions:
        a = {"id": d["action_id"], **d["action"]}
        if a["action"] == "new":
            out["new"].append(a)
            continue
        test = by_id.get(a["target"]) or by_tc.get(a["target"])
        if test is None:  # GATE's own scenarios, unit tests, Test Manager cases with no file
            out["follow_up"].append(a)
        elif test.path not in taken:
            taken.add(test.path)
            kind = "delete" if a["action"] == "obsolete" else "modify"
            out[kind].append({**a, "path": test.path, "tc_id": test.tc_id, "export": test.export})
    return out


def _numbers(text: str) -> set[Decimal]:
    return {Decimal(m.replace(",", "")) for m in _NUMBER.findall(text)}


def unsupported_values(content: str, old: str, story_text: str, area_text: str = "") -> list[str]:
    """Changed expectation lines holding a number with no known source. Known sources: the
    story (or one cent either side), the old file, the area's existing tests (``area_text``:
    seeded balances), an amount the test itself requests, and the fee rule applied to that
    amount: the fee, the draw, and a known balance after one or two such draws."""
    story, seeded = _numbers(story_text), _numbers(old) | _numbers(area_text)
    cent = Decimal("0.01")
    asked = {Decimal(m.replace(",", "")) for m in _AMOUNT.findall(content)} - {Decimal(0)}
    known = story | seeded | asked | _HTTP_STATUS | {n + d for n in story for d in (cent, -cent)}
    for n in asked | {n for n in story if n > 0}:
        fee = cash_advance_fee(n)
        draw = n + fee
        known |= {fee, draw}
        known |= {b + k * draw for b in seeded if b >= 1000 for k in (-2, -1, 1, 2)}
    old_lines = {ln.strip() for ln in old.splitlines()}
    out = []
    for ln in content.splitlines():
        text = _LIST_NUMBER.sub("", ln.strip())
        if ln.strip() in old_lines or not _EXPECTS.search(text):
            continue
        odd = sorted(_numbers(text) - known)
        if odd:
            out.append(f"{', '.join(str(n) for n in odd)} in: {text[:200]}")
    return out


def _problems(path: str, content: str, old: str | None, names: set[str]) -> list[str]:
    out = []
    if not _PATH.fullmatch(path):
        out.append("not a Kane test path")
    if old is None and path in names:
        out.append("a file with that name already exists")
    if len(content) > MAX_CHARS:
        out.append("too long")
    if not content.startswith("---\n") or "\n---\n" not in content[4:]:
        out.append("no front matter")
    if not re.search(r"^# \S", content, re.M) or not re.search(r"^## \S", content, re.M):
        out.append("no title or steps")
    if "{{everdemo_base_url}}" not in content:
        out.append("does not use the base URL variable")
    if _URL.search(content):
        out.append("contains a fixed web address")
    if redact_text(content) != content:
        out.append("contains something that looks like a secret")
    return out


def diff(path: str, old: str, new: str) -> str:
    lines = difflib.unified_diff(
        old.splitlines(), new.splitlines(), f"a/{path}", f"b/{path}", lineterm="", n=2
    )
    return "\n".join(lines)


def draft(
    story: dict[str, Any],
    decisions: list[dict[str, Any]],
    repo: AutRepo,
    known_ids: set[str],
    area_ids: list[str],
    settings: LLMSettings,
    log: AuditLog,
) -> dict[str, Any]:
    """Draft the files for a story's accepted changes and record the draft. Nothing is written
    to the application's repository. ``area_ids`` are the story's tests."""
    commit, tests = repo.tests(known_ids)
    p = plan(decisions, tests)
    if not (p["new"] or p["modify"] or p["delete"]):
        raise PullRequestError(
            "none of the accepted changes is to a Kane test in the application's repository"
        )
    if len(p["new"]) + len(p["modify"]) + len(p["delete"]) > MAX_FILES:
        raise PullRequestError(f"more than {MAX_FILES} files in one pull request; accept fewer")
    kane = {t.id: t for t in tests if t.kind == "kane"}
    # examples: the story's own tests, then the ones sharing most of its topics, so the model
    # sees real endpoints and test users instead of guessing them
    want = topics(story.get("tags", []))
    ranked = sorted(
        (-len(want & (topics(t.tags) | topics(t.suite.split("/")))), t.id) for t in kane.values()
    )
    near = [*area_ids, *(i for n, i in ranked if n)]
    area = [kane[i] for i in dict.fromkeys(near) if i in kane][:MAX_EXAMPLES]
    examples = [t.path for t in area]
    touched = [a["path"] for a in p["modify"] + p["delete"]]
    old = repo.read(commit, sorted({*examples, *touched}))
    missing = [x for x in touched if x not in old]
    if missing:
        raise PullRequestError(f"could not read {missing[0]}")

    story_text = " ".join([story["title"], story["description"], *story["criteria"]])
    area_text = "\n".join(old.values())
    written: dict[str, test_author.FileDraft] = {}
    model = None
    if p["new"] or p["modify"]:
        inp = {
            "story": story,
            "changes": [
                {k: a.get(k) for k in ("id", "action", "title", "change", "criteria")}
                | {"requirements": a["requirements"], "current_file": old.get(a.get("path", ""))}
                for a in p["new"] + p["modify"]
            ],
            "suites": sorted({t.suite for t in area}),
            "examples": {x: old[x] for x in examples if x in old and x not in touched},
        }
        try:
            result, call = call_llm(
                test_author.TASK,
                test_author.SYSTEM,
                json.dumps(inp, indent=1, sort_keys=True),
                test_author.TestDrafts,
                settings,
                audit=log,
                brd_ids=story["requirements"],
            )
        except Exception as exc:  # noqa: BLE001 - shown in the console, never a crash
            raise PullRequestError(f"couldn't draft the files: {redact_text(str(exc))}") from exc
        model = call.model
        for f in result.files:
            written.setdefault(f.change_id, f)
        suites = set(inp["suites"])

    names = {t.path for t in tests}
    files: list[dict[str, Any]] = []
    for a in p["new"] + p["modify"]:
        f = written.get(a["id"])
        is_new = a["action"] == "new"
        if f is None:
            raise PullRequestError(f"no file was drafted for '{a['title']}'; try again")
        if is_new and (f.suite not in suites or not _SLUG.fullmatch(f.slug)):
            raise PullRequestError(f"the draft for '{a['title']}' has no valid place; try again")
        path = f"{TESTS_ROOT}/{f.suite}/{f.slug}_test.md" if is_new else a["path"]
        content = f.content.replace("\r\n", "\n").rstrip() + "\n"
        before = None if is_new else old[path]
        if bad := _problems(path, content, before, names):
            raise PullRequestError(f"the draft for '{a['title']}' {'; '.join(bad)}; try again")
        if content == before:
            raise PullRequestError(f"the draft for '{a['title']}' changes nothing; try again")
        names.add(path)
        files.append(
            {
                "status": "added" if is_new else "modified",
                "path": path,
                "title": a["title"],
                "change_id": a["id"],
                "content": content,
                "before_hash": None if is_new else sha256_json(before),
                "diff": diff(path, before or "", content),
                "check_values": unsupported_values(content, before or "", story_text, area_text),
                "open_questions": [q.strip()[:400] for q in f.open_questions if q.strip()],
                "tc_id": a.get("tc_id"),
                "export": a.get("export"),
            }
        )
    for a in p["delete"]:
        files.append(
            {
                "status": "deleted",
                "path": a["path"],
                "title": a["title"],
                "change_id": a["id"],
                "content": None,
                "before_hash": sha256_json(old[a["path"]]),
                "diff": diff(a["path"], old[a["path"]], ""),
                "check_values": [],
                "open_questions": [],
                "tc_id": a.get("tc_id"),
                "export": a.get("export"),
            }
        )
    out = {
        "accepted_hash": accepted_hash(decisions),
        "commit": commit,
        "model": model,
        "files": files,
        "follow_up": [{k: a[k] for k in ("action", "target", "title")} for a in p["follow_up"]],
    }
    out["draft_id"] = sha256_json(out)[:12]
    actor = f"llm:{model}" if model else "system"
    rec = log.append("test_changes:draft_files", actor, output_hash=sha256_json(files), detail=out)
    return {**out, "ts": rec.ts}


def accepted_hash(decisions: list[dict[str, Any]]) -> str:
    """Which accepted changes a draft was made from; a changed decision makes it stale."""
    return sha256_json(sorted(d["action_id"] for d in decisions))


def body(story: dict[str, Any], d: dict[str, Any], human: str) -> str:
    """The pull request's description, from the record alone."""
    word = {"added": "New", "modified": "Changed", "deleted": "Removed"}
    out = [
        f"Test changes for [{story['id']}]({story['url']}): {story['title']}"
        if story.get("url")
        else f"Test changes for {story['id']}: {story['title']}",
        "",
        "**Don't merge this before the feature.** The tests describe what the story asks for, so "
        "they fail against the current application. They have not been run.",
        "",
        "| | Test | File |",
        "|---|---|---|",
    ]
    for f in d["files"]:
        title = f["title"].replace("|", "\\|")
        out.append(f"| {word[f['status']]} | {title} | `{f['path'].split('/', 2)[2]}` |")
    questions = [(f["title"], q) for f in d["files"] for q in f["open_questions"]]
    if questions:
        out += ["", "### To settle before these tests can run", ""]
        out += [f"- {t}: {q}" for t, q in questions]
    checks = [(f["title"], v) for f in d["files"] for v in f["check_values"]]
    if checks:
        out += ["", "### Values the reviewer confirmed by hand", ""]
        out += [f"- {t}: {v}" for t, v in checks]
    rest = [f"- {a['action']}: {a['target']} ({a['title']})" for a in d["follow_up"]]
    rest += [
        f"- Test Manager case {f['tc_id']} "
        + ("is still there" if f["status"] == "deleted" else "still has the old steps")
        + f" ({f['title']})"
        for f in d["files"]
        if f["tc_id"]
    ]
    rest += [
        f"- `{f['export']}` is the old version's exported code" for f in d["files"] if f["export"]
    ]
    if rest:
        out += ["", "### Not changed here", ""] + rest
    by = f"Drafted by GATE with {d['model']}. " if d["model"] else "Prepared by GATE. "
    out += [
        "",
        "---",
        f"{by}Each change was accepted, and this pull request requested, by {human}.",
    ]
    return "\n".join(out) + "\n"


def _run(args: list[str], stdin: str | None = None, timeout: float = 90) -> str:
    env = {k: os.environ[k] for k in _ENV if k in os.environ}
    env |= {"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
    try:
        r = subprocess.run(  # noqa: S603 - fixed argv, no shell
            args, input=stdin, capture_output=True, text=True, timeout=timeout, env=env, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PullRequestError(f"{args[0]} failed: {type(exc).__name__}") from exc
    if r.returncode != 0:
        why = redact_text(r.stderr.strip())[-300:]
        raise PullRequestError(f"{args[0]} failed: {why or r.returncode}")
    return r.stdout.strip()


def open_pull_request(
    story: dict[str, Any], d: dict[str, Any], repo: AutRepo, human: str
) -> dict[str, Any]:
    """Commit the drafted files on a new branch and open a draft pull request for it."""
    base = base_branch()
    url = _run(["git", "-C", str(repo.path), "remote", "get-url", "origin"])
    m = _GITHUB.fullmatch(url)
    if not m:
        raise PullRequestError("the application's repository is not on GitHub")
    branch = f"gate/{story['id']}-tests-{d['draft_id'][:8]}"
    title = f"{story['id']}: test changes for {story['title']}"[:200]
    with tempfile.TemporaryDirectory(prefix="gate-pr-") as tmp:
        work = str(Path(tmp) / "repo")
        _run(["git", "clone", "-q", "--shared", "--no-checkout", str(repo.path.resolve()), work])
        git = ["git", "-C", work]
        _run([*git, "fetch", "-q", "--no-tags", url, f"refs/heads/{base}"])
        tip = _run([*git, "rev-parse", "FETCH_HEAD"])
        if _run([*git, "ls-remote", "--heads", url, branch]):
            raise PullRequestError(f"the branch {branch} already exists on GitHub")
        _run([*git, "read-tree", tip])
        now = AutRepo(work).read(tip, [f["path"] for f in d["files"]])
        for f in d["files"]:
            current = now.get(f["path"])
            if (sha256_json(current) if current is not None else None) != f["before_hash"]:
                raise PullRequestError(
                    f"{f['path']} is different on {base} now; draft the files again"
                )
            if f["status"] == "deleted":
                _run([*git, "update-index", "--force-remove", "--", f["path"]])
            else:
                blob = _run([*git, "hash-object", "-w", "--stdin"], stdin=f["content"])
                info = f"100644,{blob},{f['path']}"
                _run([*git, "update-index", "--add", "--cacheinfo", info])
        tree = _run([*git, "write-tree"])
        message = f"{title}\n\nDrafted by GATE; changes accepted by {human}.\n"
        commit = _run([*git, "commit-tree", tree, "-p", tip, "-F", "-"], stdin=message)
        _run([*git, "push", "-q", url, f"{commit}:refs/heads/{branch}"])
        try:
            link = _run(
                ["gh", "pr", "create", "--repo", m.group(1), "--draft", "--base", base]
                + ["--head", branch, "--title", title, "--body-file", "-"],
                stdin=body(story, d, human),
            )
        except PullRequestError as exc:
            raise PullRequestError(f"the branch {branch} was pushed, but {exc}") from exc
    found = re.search(r"https://github\.com/\S+/pull/\d+", link)
    if not found:
        raise PullRequestError(f"the branch {branch} was pushed, but GitHub gave no link")
    return {"url": found.group(0), "branch": branch, "base": base, "commit": commit}


__all__ = ["AutRepoError", "PullRequestError", "draft", "open_pull_request", "plan"]
