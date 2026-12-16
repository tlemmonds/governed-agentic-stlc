"""The AUT's own repository as a read-only source of test cases (D30).

GATE and the AUT stay in separate repositories (the judge does not live with what it judges).
GATE reads, from the AUT repo:

* its Kane tests (``.testmuai/tests/**/*_test.md``) and the Playwright code exported from them
  (``exports/playwright/<slug>/test.py``, which names the Test Manager case);
* its unit and contract tests (``test/*.test.js``, run by ``node --test``), one row per
  ``test('...')`` case; a ``*.contract.test.js`` file holds contract tests, any other unit tests;

and matches them to a user story.

Read-only by construction: only ``git rev-parse``, ``git ls-tree`` and ``git cat-file`` run,
which read the object store and never write (not even the index). Only committed files are
read, at one commit that is recorded with every result, so what GATE saw can be reproduced.
The ``bugs/`` tree and ``test/bugs.*`` (the AUT's bug-injection specs) are never read: the
pipeline must not learn the bug preset.

A test is matched to a story in three ways, strongest first, and each row says which:
``cited`` (an acceptance criterion names its suite, e.g. ``Svc-CashAdv-Validate: reject-below``),
``requirement`` (it names one of the story's BRD IDs), ``area`` (a heuristic, labelled as such:
a Kane test's tags or suite folders carry every topic in the story's tags; a unit or contract
test's name mentions one of them, e.g. "cash advance").
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from pydantic import BaseModel, Field

TESTS_ROOT = ".testmuai/tests"
EXPORTS_ROOT = "exports/playwright"
CASE_MAP = ".testmuai/case-map.json"  # file -> Test Manager case, kept by the AUT's team
NODE_ROOT = "test"
MAX_FILES = 2000
MAX_BYTES = 200_000
GENERIC_TAGS = frozenset(
    {"everdemo", "regression", "api", "ui", "positive", "negative", "smoke", "boundary"}
)
_BRD_ID = re.compile(r"\b(?:FR-[A-Z]{1,3}\d+|NFR-\d+|AC-\d+|NEG-\d+|BR-\d+)\b", re.IGNORECASE)
_TC = re.compile(r"""\btc_id\s*=\s*["'](TC-\d+)["']""")
_NAME = re.compile(r"""\bname\s*=\s*"((?:[^"\\]|\\.)*)\"""")
_REF = re.compile(r"^\s*([A-Za-z][\w-]*)\s*(?::\s*(.+))?$")
_NODE_TEST = re.compile(r"""^\s*(?:test|it|t\.test)\(\s*(['"`])(.+?)(?<!\\)\1""")


class AutRepoError(RuntimeError):
    pass


class AutRepoNotConfigured(AutRepoError):
    pass


class RepoTest(BaseModel):
    id: str  # "kane:<suite path>/<slug>" or "node:<file stem>#<name slug>"
    kind: str = "kane"  # kane | unit | contract
    path: str  # repo-relative
    line: int | None = None  # unit/contract: the line of its test(...) call
    slug: str
    suite: str  # Kane: folder path under .testmuai/tests; node: the file's stem
    title: str = ""
    tags: list[str] = Field(default_factory=list)
    requirements: list[str] = Field(default_factory=list)  # BRD IDs it names (known ones)
    tc_id: str | None = None  # Test Manager case, from its Playwright export
    export: str | None = None  # repo-relative path of the exported Playwright test


def topics(words: list[str]) -> set[str]:
    """Normalised topics: 'CashAdvance' and 'cash-advance' both become 'cash-advance'."""
    out = set()
    for w in words:
        w = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", w.strip()).lower().replace("_", "-")
        w = re.sub(r"[^a-z0-9-]+", "-", w).strip("-")
        if w and w.replace("-", "") not in GENERIC_TAGS:
            out.add(w)
    return out


def _front_matter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text
    meta = {}
    for line in text[3:end].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, text[end + 4 :]


def _tags(raw: str) -> list[str]:
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    return [t.strip().strip("'\"") for t in raw.split(",") if t.strip()]


def _slug(text: str, n: int = 60) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].rstrip("-")


def _node_tests(path: str, text: str, known: set[str]) -> list[RepoTest]:
    """One row per ``test('name', ...)`` in a node:test file. Its BRD IDs are those in its name
    or its body (the lines up to the next test)."""
    lines = text.splitlines()
    starts = [(i, m.group(2)) for i, ln in enumerate(lines) if (m := _NODE_TEST.match(ln))]
    stem = path.split("/")[-1][: -len(".test.js")]
    kind = "contract" if ".contract" in stem else "unit"
    out, seen = [], set()
    for k, (i, name) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else len(lines)
        body = "\n".join(lines[i:end])
        slug = _slug(name)
        sid = f"node:{stem}#{slug}"
        if sid in seen:
            sid = f"{sid}-{i + 1}"
        seen.add(sid)
        out.append(
            RepoTest(
                id=sid,
                kind=kind,
                path=path,
                line=i + 1,
                slug=slug,
                suite=stem,
                title=name,
                requirements=sorted({m.upper() for m in _BRD_ID.findall(body)} & known),
            )
        )
    return out


class AutRepo:
    """Read one AUT repository's committed tests at its current HEAD (cached per commit)."""

    def __init__(self, path: Path | str, ref: str = "HEAD", timeout: float = 20.0):
        self.path = Path(path)
        self.ref = ref
        self.timeout = timeout
        self._cache: tuple[str, list[RepoTest]] | None = None
        if not (self.path / ".git").exists():
            raise AutRepoNotConfigured(f"AUT_REPO_PATH is not a git repository: {self.path}")

    @classmethod
    def from_env(cls) -> AutRepo:
        path = os.environ.get("AUT_REPO_PATH", "").strip()
        if not path:
            raise AutRepoNotConfigured(
                "the AUT repo is not configured: set AUT_REPO_PATH to its local clone"
            )
        return cls(path, os.environ.get("AUT_REPO_REF", "").strip() or "HEAD")

    def _git(self, *args: str, stdin: bytes | None = None) -> bytes:
        try:
            r = subprocess.run(  # noqa: S603 - fixed argv, no shell; read-only plumbing only
                ["git", "-C", str(self.path), *args],  # noqa: S607
                input=stdin,
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AutRepoError(f"git failed: {type(exc).__name__}") from exc
        if r.returncode != 0:
            raise AutRepoError(f"git {args[0]} failed: {r.stderr.decode(errors='replace')[:200]}")
        return r.stdout

    def commit(self) -> str:
        return self._git("rev-parse", "--verify", f"{self.ref}^{{commit}}").decode().strip()

    def read(self, commit: str, paths: list[str]) -> dict[str, str]:
        """Committed Kane tests by path (D31 drafts from them); other paths are refused."""
        if any(not p.startswith(TESTS_ROOT + "/") or ".." in p or "\n" in p for p in paths):
            raise AutRepoError("only Kane tests can be read this way")
        return self._read(commit, paths)

    def _case_map(self, text: str) -> dict[str, str]:
        """Test file -> its current Test Manager case. It outranks the case an export names,
        which goes stale when the cases are recreated (as in a new TestMu organisation)."""
        try:
            rows = json.loads(text or "{}").get("cases", [])
            return {r["file"]: r["tc"] for r in rows if r.get("file") and r.get("tc")}
        except (ValueError, AttributeError, KeyError, TypeError):
            return {}

    def _read(self, commit: str, paths: list[str]) -> dict[str, str]:
        """Blob contents at ``commit`` via one ``git cat-file --batch`` (no checkout, no write)."""
        if not paths:
            return {}
        stdin = "".join(f"{commit}:{p}\n" for p in paths).encode()
        out = self._git("cat-file", "--batch", stdin=stdin)
        files, i = {}, 0
        for p in paths:
            nl = out.index(b"\n", i)
            header = out[i:nl].decode()
            i = nl + 1
            if header.endswith(" missing"):
                continue
            size = int(header.rsplit(" ", 1)[1])
            if size <= MAX_BYTES:
                files[p] = out[i : i + size].decode("utf-8", errors="replace")
            i += size + 1
        return files

    def tests(self, known_ids: set[str]) -> tuple[str, list[RepoTest]]:
        """(commit, tests). ``known_ids`` are the BRD's IDs: only those count as links."""
        commit = self.commit()
        if self._cache and self._cache[0] == commit:
            return self._cache
        names = self._git(
            "ls-tree", "-r", "--name-only", "-z", commit, "--", TESTS_ROOT, EXPORTS_ROOT, NODE_ROOT
        )
        paths = [p for p in names.decode().split("\0") if p][:MAX_FILES]
        kane = [p for p in paths if p.startswith(TESTS_ROOT + "/") and p.endswith("_test.md")]
        exports = [p for p in paths if p.startswith(EXPORTS_ROOT + "/") and p.endswith("/test.py")]
        node = [
            p
            for p in paths
            if p.startswith(NODE_ROOT + "/")
            and p.endswith(".test.js")
            and not p.split("/")[-1].startswith("bugs.")
        ]
        blobs = self._read(commit, [*kane, *exports, *node, CASE_MAP])
        cases = self._case_map(blobs.get(CASE_MAP, ""))
        by_slug: dict[str, tuple[str, str | None]] = {}
        for p in exports:
            tc = _TC.search(blobs.get(p, ""))
            by_slug[p.split("/")[-2]] = (p, tc.group(1) if tc else None)
        known = {k.upper() for k in known_ids}
        out = []
        for p in kane:
            meta, body = _front_matter(blobs.get(p, ""))
            rel = p[len(TESTS_ROOT) + 1 :]
            suite, file = rel.rsplit("/", 1) if "/" in rel else ("", rel)
            slug = file[: -len("_test.md")]
            title = next((ln[2:].strip() for ln in body.splitlines() if ln.startswith("# ")), slug)
            ids = {m.upper() for m in _BRD_ID.findall(f"{slug} {title} {body}")}
            export, tc = by_slug.get(slug, (None, None))
            out.append(
                RepoTest(
                    id=f"kane:{rel[: -len('_test.md')]}",
                    path=p,
                    slug=slug,
                    suite=suite,
                    title=title,
                    tags=_tags(meta.get("tags", "")),
                    requirements=sorted(ids & known),
                    tc_id=cases.get(p) or tc,
                    export=export,
                )
            )
        for p in node:
            out += _node_tests(p, blobs.get(p, ""), known)
        out.sort(key=lambda t: t.id)
        self._cache = (commit, out)
        return self._cache


def match(
    tests: list[RepoTest],
    requirements: list[str],
    story_tags: list[str],
    criterion_refs: list[list[str]],
) -> list[dict]:
    """The story's tests: each row is a test plus how it matched (``cited`` / ``requirement``
    / ``area``), the criterion numbers that cite it, and the shared IDs or topics."""
    reqs = set(requirements)
    want = topics(story_tags)
    cites: dict[str, set[int]] = {}
    for n, refs in enumerate(criterion_refs, 1):
        for ref in refs:
            m = _REF.match(ref)
            if not m:
                continue
            suite, words = m.group(1).lower(), (m.group(2) or "").lower()
            parts = [w for w in re.split(r"[^a-z0-9]+", words) if w]
            for t in tests:
                if (
                    t.kind == "kane"
                    and suite in [s.lower() for s in t.suite.split("/")]
                    and all(w in t.slug for w in parts)
                ):
                    cites.setdefault(t.id, set()).add(n)
    rows = []
    for t in tests:
        shared = sorted(reqs & set(t.requirements))
        if t.kind == "kane":
            have = topics(t.tags) | topics(t.suite.replace("/", " ").replace("-", " ").split())
            on_topic = sorted(want & have)
            in_area = bool(want) and set(on_topic) == want
        else:  # no tags: the test's name mentions a topic ("cash advance")
            name = t.title.lower()
            on_topic = sorted(w for w in want if w in name or w.replace("-", " ") in name)
            in_area = bool(on_topic)
        if t.id in cites:
            how = "cited"
        elif shared:
            how = "requirement"
        elif in_area:
            how = "area"
        else:
            continue
        rows.append(
            {
                **t.model_dump(),
                "match": how,
                "criteria": sorted(cites.get(t.id, ())),
                "shared_requirements": shared,
                "shared_topics": on_topic,
            }
        )
    order = {"cited": 0, "requirement": 1, "area": 2}
    kinds = {"kane": 0, "contract": 1, "unit": 2}
    rows.sort(key=lambda r: (kinds.get(r["kind"], 3), order[r["match"]], r["id"]))
    return rows
