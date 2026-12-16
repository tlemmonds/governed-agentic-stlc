"""The web console (Phase 7, D10): watch runs, follow the event stream, answer the human
checkpoints and open the report, in a browser.

A local, single-user tool built on the D10 seams:

* runs are started and resumed through ``stlc.demo.launch`` (a live run executes only under
  the demo controller), with a :class:`~stlc.hitl.WebHumanGate` as the human gate;
* the event stream is the run's hash-chained ``audit.jsonl``, read-only;
* checkpoints come from ``pending.json`` (a run waiting in this process) or ``parked.json`` (a
  run that parked, possibly before a restart); an answer is accepted only for the checkpoint
  whose payload hash it names, from a named human, and is re-validated by the graph;
* the report is the run's own ``report.html``, rendered from ``bundle.json``.

Standard library HTTP only. It binds to 127.0.0.1 by default. The person recorded on every
answer, chat turn and run is the signed-in identity from :mod:`stlc.console.identity`, resolved
on the server; the page cannot name someone else. This demo signs in through ``DemoSso``, a
stand-in for company SSO that is shown as unverified everywhere. State-changing requests must
be same-origin JSON carrying the ``X-STLC-Console`` header, which a cross-site page cannot send
without a preflight.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from stlc import test_pr
from stlc.audit import AuditLog
from stlc.config import REPO_ROOT, SPEC_OVERLAYS, spec_overlay
from stlc.console.conversations import ConversationStore, NotYours, new_id
from stlc.console.identity import DemoSso, Identity, IdentityProvider
from stlc.demo.launch import launch, relaunch
from stlc.hitl import DECISIONS_PATH, WebHumanGate, validate_answer
from stlc.redact import redact_text
from stlc.runner import RUNS_ROOT, RunConfig, new_run_id
from stlc.stories import tracker
from stlc.stories.ado import Story, StoryError, StoryNotConfigured, StoryNotFound
from stlc.stories.links import apply_links, load_links
from stlc.stories.testmanager import TestManager, TestManagerError, tc_ids
from stlc.test_changes import TestChangeLog, Unavailable, accepted, safe_story_id, view

STATIC = Path(__file__).parent / "static"
DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"
PRESETS = ("none", "demo-red", "flaky")
SPEC_VERSIONS = ("current", "pre_correction", "ever-30")
# Names for versions with their own rules; the others show as they are.
SPEC_LABELS = {v: spec_overlay(v)["label"] for v in SPEC_OVERLAYS}
RUN_ID = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
# expected-value fields worth showing for a test case, in display order
_SHOWN_EXPECTED = (
    "decision",
    "status",
    "amount",
    "apr",
    "fee",
    "draw",
    "new_balance",
    "first_payment",
    "rejection",
    "confirm_control",
    "interest",
    "principal",
    "first_interest",
    "decision_after_plaid",
)


def _quiet(_msg: str) -> None:
    return None


class ConsoleError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class Handle:
    """A run this console process is driving."""

    gate: WebHumanGate
    thread: threading.Thread | None = None
    log: list[str] = field(default_factory=list)
    error: str | None = None
    outcome: dict[str, Any] | None = None


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class Console:
    def __init__(
        self,
        runs_root: Path = RUNS_ROOT,
        *,
        allow_live: bool = False,
        wait_timeout_s: float = 5400,  # under the AUT lock's 2 h staleness window
        registry_path: Path | None = None,
        replay_decisions: Path = DEMO_DECISIONS,
        live_decisions: Path = DECISIONS_PATH,
        stories: Any = None,  # a tracker's story source (D25); from .env on first use
        llm_client: Any = None,  # Anthropic client for the intake agent (tests: a fake)
        agent_enabled: bool | None = None,  # default: on when a key is configured
        story_links: dict[int | str, dict] | None = None,  # default: config/story_links.yaml
        identity: IdentityProvider | None = None,  # default: demo SSO from .env
        test_manager: Any = None,  # a TestManager-like source; from .env on first use
        defects: Any = None,  # a DefectSource (D24); the tracker's bugs, from .env on first use
        impact_settings: Any = None,  # LLMSettings for test-change proposals (D29); from .env
        aut_repo: Any = None,  # an AutRepo (D30): the AUT's own tests; AUT_REPO_PATH on first use
    ):
        tracker.kind()  # a misspelt TRACKER stops the console here, not mid-demo
        self.runs_root = Path(runs_root)
        self.allow_live = allow_live
        self.wait_timeout_s = wait_timeout_s
        self.registry_path = registry_path
        self.replay_decisions = replay_decisions
        self.live_decisions = live_decisions
        self.handles: dict[str, Handle] = {}
        self._lock = threading.Lock()
        self._stories = stories
        self._story_cache: dict[int | str, Story] = {}
        self._known_ids: set[str] | None = None
        self.llm_client = llm_client
        self.story_links = story_links
        self.agent_enabled = (
            agent_enabled
            if agent_enabled is not None
            else bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
        )
        self.chats: dict[str, Any] = {}
        self.identity = identity if identity is not None else DemoSso.from_env()
        self._tm = test_manager
        self._defects = defects
        self._defect_cache: tuple[float, Any] | None = None
        self.conv_store = ConversationStore(self.runs_root / "_console" / "conversations")
        self.impact_settings = impact_settings
        self.test_changes_root = self.runs_root / "_console" / "test_changes"
        self._impact_locks: dict[int | str, threading.Lock] = {}
        self._aut_repo = aut_repo

    # --- reading -------------------------------------------------------------------------

    def signed_in(self) -> Identity:
        """The signed-in user, or a refusal: nothing is recorded against nobody."""
        who = self.identity.current()
        if who is None:
            raise ConsoleError(
                HTTPStatus.UNAUTHORIZED,
                "nobody is signed in: set GATE_DEMO_USER in .env (demo SSO) and restart GATE",
            )
        return who

    def _dir(self, run_id: str) -> Path:
        if not RUN_ID.match(run_id) or not (self.runs_root / run_id / "run.json").exists():
            raise ConsoleError(HTTPStatus.NOT_FOUND, f"no run {run_id!r}")
        return self.runs_root / run_id

    def _alive(self, run_id: str) -> Handle | None:
        h = self.handles.get(run_id)
        return h if h and h.thread and h.thread.is_alive() else None

    def state(self, run_id: str) -> dict[str, Any]:
        if run_id in self.handles and not (self.runs_root / run_id / "run.json").exists():
            h = self.handles[run_id]
            return {
                "run_id": run_id,
                "status": "error" if h.error else "starting",
                "checkpoint": None,
                "has_report": False,
                "controller_log": h.log[-50:],
                "error": h.error,
                "metadata": {},
            }
        d = self._dir(run_id)
        cfg = _read_json(d / "run.json") or {}
        bundle = _read_json(d / "bundle.json")
        pending = _read_json(d / "pending.json")
        parked = _read_json(d / "parked.json")
        handle = self.handles.get(run_id)
        if self._alive(run_id):
            status = "waiting_for_human" if pending else "running"
        elif parked:
            status, pending = "parked", parked
        elif bundle:
            status = bundle["run"]["status"]
        elif handle and handle.error:
            status = "error"
        else:
            status = "in_progress_or_interrupted"
        verdict = (bundle or {}).get("verdict") or {}
        return {
            "run_id": run_id,
            "status": status,
            "mode": cfg.get("mode"),
            "spec_version": cfg.get("spec_version"),
            "auto_approve": cfg.get("auto_approve"),
            "started": run_id[4:19] if run_id.startswith("run-") else None,
            "verdict": verdict.get("proposed"),
            "final": verdict.get("final"),
            "signed_by": verdict.get("signed_by"),
            "human_signed": verdict.get("human_signed"),
            "halt_reason": (bundle or {}).get("run", {}).get("halt_reason"),
            "checkpoint": pending,
            "has_report": (d / "report.html").exists(),
            "controller_log": handle.log[-50:] if handle else [],
            "error": handle.error if handle else None,
            # presenter-only; the UI shows it collapsed, as the report does
            "metadata": cfg.get("metadata", {}),
        }

    def runs(self) -> list[dict[str, Any]]:
        if not self.runs_root.exists():
            return []
        ids = sorted(
            (p.parent.name for p in self.runs_root.glob("*/run.json")),
            key=lambda r: (self.runs_root / r / "run.json").stat().st_mtime,
            reverse=True,
        )
        out = []
        for rid in ids[:200]:
            s = self.state(rid)
            s.pop("checkpoint", None)
            s.pop("controller_log", None)
            out.append(s)
        return out

    def events(self, run_id: str, after: int = -1) -> list[dict[str, Any]]:
        if run_id in self.handles and not (self.runs_root / run_id).exists():
            return []
        path = self._dir(run_id) / "audit.jsonl"
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r["seq"] <= after:
                continue
            detail = r.get("detail") or r.get("human_decision") or {}
            out.append(
                {
                    "seq": r["seq"],
                    "ts": r["ts"],
                    "event": r["event"],
                    "step": r["step"],
                    "actor": r["actor"],
                    "summary": json.dumps(detail, default=str)[:280] if detail else "",
                }
            )
        return out

    def report_path(self, run_id: str) -> Path:
        path = self._dir(run_id) / "report.html"
        if not path.exists():
            raise ConsoleError(HTTPStatus.NOT_FOUND, "no report yet")
        return path

    # --- stories ("What would you like to test today?") ----------------------------------

    def _brd_ids(self) -> set[str]:
        if self._known_ids is None:
            from stlc.brd import ingest

            self._known_ids = set(ingest("current").ids())
        return self._known_ids

    def _latest_bundle(self) -> tuple[str, dict[str, Any]] | None:
        """The newest completed run on the current spec: the RTM a story is shown against.
        A run on proposed rules (D32) never stands in for it."""
        best = None
        for b in self.runs_root.glob("*/bundle.json"):
            data = _read_json(b)
            run = (data or {}).get("run") or {}
            brd = run.get("brd") or {}
            other = ("pre_correction", *SPEC_OVERLAYS)
            if run.get("status") != "complete" or brd.get("spec_version") in other:
                continue
            if best is None or b.stat().st_mtime > best[0]:
                best = (b.stat().st_mtime, run["run_id"], data)
        return (best[1], best[2]) if best else None

    def story(self, work_item_id: int | str) -> Story:
        work_item_id = tracker.story_ref(work_item_id)
        if work_item_id not in self._story_cache:
            if self._stories is None:
                self._stories = tracker.stories()
            story = self._stories.get(work_item_id, self._brd_ids())
            self._story_cache[work_item_id] = apply_links(
                story,
                self._brd_ids(),
                load_links() if self.story_links is None else self.story_links,
            )
        return self._story_cache[work_item_id]

    def requirement_rows(
        self, ids: list[str], bundle: dict[str, Any] | None, spec_version: str = "current"
    ) -> list[dict]:
        from stlc.brd import ingest

        rows = {r["requirement"]: r for r in ((bundle or {}).get("rtm") or {}).get("rows", [])}
        reqs = ingest(spec_version).requirements
        out = []
        for rid in ids:
            r = rows.get(rid, {})
            req = reqs.get(rid)
            out.append(
                {
                    "requirement": rid,
                    "text": req.text if req else "",
                    "in_scope": req.in_scope if req else None,
                    "scope_reason": req.out_of_scope_reason if req else None,
                    "status": r.get("status"),
                    "classification": r.get("classification"),
                    "evidence": r.get("evidence", []),
                    "scenarios": r.get("scenarios", []),
                    "kane": r.get("kane"),
                    "api": r.get("api"),
                }
            )
        return out

    def ask(self, text: str, progress: Any = None) -> dict[str, Any]:
        (progress or _quiet)("Reading your request")
        wid = tracker.parse_request(text)
        if wid is None:
            return {
                "kind": "help",
                "message": f"I can pull a user story from {tracker.label()} and test it. Try "
                f"'I would like to test {tracker.example()}' or just '{tracker.example()}'.",
            }
        return {"kind": "story", **self.ask_story(wid, progress=progress)}

    # --- read-only views the intake agent's tools use ----------------------------------

    def latest_bundle_data(self) -> dict[str, Any] | None:
        latest = self._latest_bundle()
        return latest[1] if latest else None

    def _story_or_error(self, work_item_id: int | str) -> Story:
        try:
            return self.story(work_item_id)
        except StoryNotConfigured as exc:
            raise ConsoleError(HTTPStatus.SERVICE_UNAVAILABLE, str(exc)) from exc
        except StoryNotFound as exc:
            raise ConsoleError(HTTPStatus.NOT_FOUND, str(exc)) from exc
        except StoryError as exc:
            raise ConsoleError(HTTPStatus.BAD_GATEWAY, str(exc)) from exc

    def ask_story(self, work_item_id: int | str, progress: Any = None) -> dict[str, Any]:
        """The story card: (1) the story, (2) the tests that touch its requirements (repo
        scenarios, Test Manager cases it cites or that match it by keyword), (3) the open
        defects on them. The suggested test changes (4) load separately because they need a
        model call. Raises ConsoleError for the HTTP layer."""
        say = progress or _quiet
        say(f"Searching {tracker.label()} for {work_item_id}")
        story = self._story_or_error(work_item_id)
        say("Matching the acceptance criteria to BRD requirements")
        latest = self._latest_bundle()
        say("Finding this repo's test cases for each criterion")
        cases = self.test_cases(story, latest)
        say(f"Checking {tracker.label()} for open defects on these requirements")
        defects = self.open_defects(story.requirements) if story.requirements else None
        tc = tc_ids(" ".join([story.description, *story.acceptance_criteria]))
        if tc:
            say(
                "Checking TestMu Test Manager for "
                + ", ".join(tc[:3])
                + ("…" if len(tc) > 3 else "")
            )
        return {
            "tracker": tracker.info(),
            "story": story.model_dump(),
            "requirements": self.requirement_rows(story.requirements, latest and latest[1]),
            "test_cases": cases,
            "change": self.change(story, latest),
            "test_manager": self.test_manager_cases(tc),
            "test_manager_related": self.related_test_manager_cases(story, tc),
            "aut_repo_tests": self.aut_repo_tests(story),
            "open_defects": defects,
            "latest_run": latest[0] if latest else None,
            # demo runs inject AUT defects on purpose: statuses from such a run say so
            "latest_run_aut_bug_preset": self._preset(latest[0] if latest else None),
        }

    def change(self, story: Story, latest: tuple[str, dict] | None) -> dict[str, Any] | None:
        """D27: what the rule change a story states would do to the latest completed run's
        tests. Read-only analysis; None when the story states no rule change."""
        from stlc.change import change_analysis, stated_change
        from stlc.config import rules_for
        from stlc.scenarios import REGISTRY_PATH, Scenario, ScenarioRegistry

        stated = stated_change(" ".join([story.description, *story.acceptance_criteria]))
        if not stated:
            return None
        if not latest:
            why = "No completed run yet, so there are no tests to compare with."
            return {"change": stated, "available": False, "reason": why}
        run_id, bundle = latest
        run = bundle["run"]
        spec_version = (run.get("brd") or {}).get("spec_version", "current")
        return change_analysis(
            stated,
            run_id,
            spec_version,
            [Scenario.model_validate(s) for s in bundle.get("scenarios") or []],
            rules_for(spec_version).with_overrides(run.get("rules_overrides") or {}),
            ScenarioRegistry(self.registry_path or REGISTRY_PATH),
        )

    def _defect_source(self) -> Any:
        if self._defects is None:
            self._defects = tracker.defects(self._stories, self.story_links)
        return self._defects

    def open_defects(self, requirements: list[str] | None = None) -> dict[str, Any]:
        """D24: open defects and where they block testability, as a run would compute it.
        Read-only. With ``requirements``, only the defects on them (and the unmapped ones,
        which could be on anything). A snapshot is reused for a minute."""
        import time

        from stlc.defects import analyse, load_paths
        from stlc.gating import load_gating

        now_ = time.monotonic()
        if self._defect_cache is None or now_ - self._defect_cache[0] > 60:
            from stlc.brd import ingest

            brd = ingest("current")
            try:
                snap = self._defect_source().snapshot(set(brd.requirements))
            except Exception as exc:  # noqa: BLE001 - the story still shows, "not checked"
                from stlc.defects import not_checked

                snap = not_checked(tracker.source(), f"defect lookup failed: {type(exc).__name__}")
            cfg = load_gating()["dimensions"].get("open_defects") or {}
            an = analyse(
                snap,
                {r.id for r in brd.requirements.values() if r.in_scope},
                load_paths(),
                int(cfg.get("blocker_max_severity", 2)),
            )
            self._defect_cache = (now_, (snap, an))
        snap, an = self._defect_cache[1]
        impact = {i.defect: i for i in an.impacts}
        want = set(requirements or [])
        rows = []
        for d in snap.defects:
            i = impact[d.id]
            if want and not (want & set(d.requirements)) and not i.unmapped:
                continue
            rows.append(
                {
                    **d.model_dump(exclude={"unknown_ids"}),
                    "blocker": i.blocker,
                    "blocks": [an.path_labels.get(p, p) for p in i.paths] if i.blocker else [],
                    "on_paths": [an.path_labels.get(p, p) for p in i.paths],
                    "known_on": i.requirements,
                    "unmapped": i.unmapped,
                }
            )
        return {
            "status": snap.status,
            "source": snap.source,
            "reason": snap.reason,
            "taken_at": snap.taken_at,
            "blocker_max_severity": an.blocker_max_severity,
            "defects": rows,
        }

    def _test_manager(self) -> Any:
        if self._tm is None:
            self._tm = TestManager.from_env()
        return self._tm

    def test_manager_cases(self, ids: list[str]) -> dict[str, Any]:
        """The TestMu Test Manager cases a story cites (TC-#####). Read-only, and never fatal:
        if Test Manager is unreachable the story still shows, with the reason."""
        if not ids:
            return {"available": True, "project": None, "cases": [], "missing": []}
        try:
            tm = self._test_manager()
            found, missing = tm.find(ids)
        except TestManagerError as exc:
            return {"available": False, "error": str(exc), "ids": ids}
        return {
            "available": True,
            "project": tm.project,
            "cases": [c.model_dump() for c in found],
            "missing": missing,
        }

    def test_manager_lookup(self, ids: list[str], query: str | None) -> dict[str, Any]:
        """For the intake agent: named cases in full, and/or a keyword search of titles/tags."""
        tm = self._test_manager()
        found, missing = tm.find([i.strip().upper() for i in ids][:30]) if ids else ([], [])
        hits = tm.search(query) if query else []
        return {
            "project": tm.project,
            "cases": [c.model_dump() for c in found],
            "not_found": missing,
            "search": [
                c.model_dump(include={"id", "title", "status", "automation_status", "tags"})
                for c in hits
            ],
        }

    _STOP = frozenset(
        {"the", "and", "for", "with", "that", "this", "from", "into", "when", "then", "than"}
        | {"they", "their", "have", "will", "user", "users", "story", "able", "want", "should"}
        | {"must", "page", "shows", "show"}
    )

    def related_test_manager_cases(self, story: Story, cited: list[str]) -> dict[str, Any]:
        """Test Manager cases the story does not cite but whose title or tags share at least
        two of the story title's words (or its one word). A keyword match, labelled as such:
        a human (or the proposal's checks) decides whether it is really related."""
        words = sorted(
            {
                w
                for w in re.findall(r"[a-z0-9]+", f"{story.title} {' '.join(story.tags)}".lower())
                if len(w) > 3 and w not in self._STOP
            }
        )
        if not words:
            return {"available": True, "cases": [], "words": []}
        need = min(2, len(words))
        try:
            all_cases = self._test_manager().cases()
        except Exception as exc:  # noqa: BLE001 - a keyword search never blocks the card
            msg = str(exc) if isinstance(exc, TestManagerError) else type(exc).__name__
            return {"available": False, "error": msg, "cases": [], "words": words}
        cited_up = {c.upper() for c in cited}
        scored = []
        for c in all_cases:
            if c.id.upper() in cited_up:
                continue
            hay = " ".join([c.title, *c.tags]).lower()
            hits = [w for w in words if w in hay]
            if len(hits) >= need:
                scored.append((-len(hits), c.id, c, hits))
        scored.sort(key=lambda t: (t[0], t[1]))
        return {
            "available": True,
            "words": words,
            "cases": [{**c.model_dump(), "matched": hits} for *_, c, hits in scored[:8]],
        }

    def aut_repo_tests(self, story: Story) -> dict[str, Any]:
        """The AUT repo's own tests for this story (D30), read-only at one commit. Never
        fatal: an unconfigured or unreadable repo is shown as such."""
        from stlc.stories.aut_repo import AutRepo, AutRepoError, match

        try:
            if self._aut_repo is None:
                self._aut_repo = AutRepo.from_env()
            commit, tests = self._aut_repo.tests(self._brd_ids())
        except AutRepoError as exc:
            return {"available": False, "error": str(exc), "tests": []}
        refs = [it.refs for it in story.layout.criteria]
        return {
            "available": True,
            "repo": self._aut_repo.path.name,
            "commit": commit,
            "total": len(tests),
            "tests": match(tests, story.requirements, story.tags, refs),
        }

    # --- suggested test changes (D29) ----------------------------------------------------

    def _change_ref(self, story_id: int | str) -> int | str:
        """The story's ID as its change log is named. A bare number is an Azure DevOps story; with
        Jira it is refused, so a card saved before the move never opens the Jira issue that
        happens to have the same number."""
        text = str(story_id)
        if tracker.kind() == "jira" and text.isdigit():
            raise ConsoleError(
                HTTPStatus.CONFLICT,
                f"story {text} came from Azure DevOps, and GATE now reads {tracker.label()}",
            )
        try:
            return safe_story_id(tracker.story_ref(text))
        except (StoryError, ValueError) as exc:
            raise ConsoleError(HTTPStatus.NOT_FOUND, "no such story") from exc

    def _impact_settings(self) -> Any:
        if self.impact_settings is None:
            from stlc.llm_gateway import LLMSettings

            return LLMSettings.from_env(effort=os.environ.get("CONSOLE_IMPACT_EFFORT") or "medium")
        return self.impact_settings

    def _impact_input(self, story_id: int | str) -> tuple[dict[str, Any], set[str], set[str]]:
        """What the test-impact specialist sees (no expected values in it) and the ids its
        answer may use. Built only from stable fields, so an unchanged story reuses its stored
        proposal instead of calling the model again."""
        from stlc.brd import ingest

        story = self._story_or_error(story_id)
        brd = ingest("current")
        repo: dict[str, dict[str, Any]] = {}
        cases = self.test_cases(story, self._latest_bundle())
        groups = [*cases.get("criteria", []), *([cases["other"]] if cases.get("other") else [])]
        for g in groups:
            for t in g["test_cases"]:
                row = repo.setdefault(
                    t["id"],
                    {
                        "id": t["id"],
                        "title": t["title"],
                        "kind": t["kind"],
                        "tiers": t["tiers"],
                        "covers": [],
                    },
                )
                row["covers"] = sorted(set(row["covers"]) | set(t["covers"]))
        cited = tc_ids(" ".join([story.description, *story.acceptance_criteria]))
        tm = self.test_manager_cases(cited)
        related = self.related_test_manager_cases(story, cited)
        tm_rows = [
            {k: c.get(k) for k in ("id", "title", "status", "tags", "description")}
            | {"cited_by_story": True}
            for c in tm.get("cases", [])
        ] + [
            {k: c.get(k) for k in ("id", "title", "status", "tags")} | {"cited_by_story": False}
            for c in related.get("cases", [])
        ]
        aut = self.aut_repo_tests(story)
        in_repo = {t["tc_id"] for t in aut["tests"] if t["tc_id"]}
        # a Test Manager case exported from an AUT-repo test is that test: list it once
        tm_rows = [r for r in tm_rows if r["id"] not in in_repo]
        aut_rows = [
            {
                k: t[k]
                for k in ("id", "kind", "title", "suite", "tags", "requirements", "tc_id", "match")
            }
            | {"cited_by_criteria": t["criteria"]}
            for t in aut["tests"]
        ]
        od = self.open_defects(story.requirements) if story.requirements else None
        defects = [
            {k: d[k] for k in ("id", "title", "severity", "requirements")}
            for d in (od or {}).get("defects", [])
            if not d["unmapped"]
        ]
        criteria = [
            {
                "number": i + 1,
                "text": text,
                "requirements": story.criteria_links[i] if i < len(story.criteria_links) else [],
            }
            for i, text in enumerate(story.acceptance_criteria)
        ]
        inp = {
            "story": {
                "id": story.id,
                "title": story.title,
                "description": story.description,
                "criteria": criteria,
                "requirements": story.requirements,
            },
            "requirements": [
                {"id": r, "text": req.text, "in_scope": req.in_scope}
                for r in story.requirements
                if (req := brd.requirements.get(r))
            ],
            "repo_tests": sorted(repo.values(), key=lambda r: r["id"]),
            "aut_repo": {"commit": aut.get("commit"), "tests": aut_rows},
            "test_manager_cases": tm_rows,
            "open_defects": defects,
        }
        ids = set(repo) | {r["id"] for r in tm_rows} | {r["id"] for r in aut_rows}
        return inp, ids, set(brd.requirements)

    def test_changes(self, story_id: int | str, refresh: bool = False) -> dict[str, Any]:
        """The suggested test changes for a story, each with its current decision. The model is
        asked only when the story's inputs changed (or on ``refresh``); otherwise the stored
        proposal is reused. Never fatal: without a model the card says why."""
        from stlc.audit import sha256_json

        story_id = self._change_ref(story_id)
        lock = self._impact_locks.setdefault(story_id, threading.Lock())
        with lock:
            inp, test_ids, brd_ids = self._impact_input(story_id)
            log = TestChangeLog(self.test_changes_root, story_id)
            latest = log.latest()
            current = bool(latest and latest["input_hash"] == sha256_json(inp))
            if current and not refresh:
                proposal = latest
            else:
                try:
                    proposal = log.propose(inp, self._impact_settings(), test_ids, brd_ids)
                except Unavailable as exc:
                    return {
                        "status": "unavailable",
                        "reason": redact_text(str(exc))[:400],
                        "previous": view(latest, log.decisions()) if latest else None,
                    }
            return {
                "status": "ok",
                "story_id": story_id,
                "tests_considered": len(test_ids),
                **view(proposal, log.decisions()),
                "pull_request": self._pull_request_state(log),
            }

    # --- accepted changes as a draft pull request (D31) ----------------------------------

    def _pull_request_state(self, log: TestChangeLog) -> dict[str, Any] | None:
        """What the card shows under the suggestions; None when the feature is off."""
        if not test_pr.enabled():
            return None
        yes = log.accepted_actions()
        made = log.newest("test_changes:draft_files")
        fresh = made if made and made["accepted_hash"] == test_pr.accepted_hash(yes) else None
        return {
            "accepted": len(yes),
            "draft": fresh,
            "opened": log.newest("test_changes:pull_request"),
        }

    def _pull_request_input(self, story_id: int | str) -> tuple[Any, ...]:
        if not test_pr.enabled():
            raise ConsoleError(
                HTTPStatus.FORBIDDEN, "pull requests are off: set AUT_REPO_PULL_REQUESTS=1 in .env"
            )
        who = self.signed_in()
        story_id = self._change_ref(story_id)
        story = self._story_or_error(story_id)
        aut = self.aut_repo_tests(story)
        if not aut["available"]:
            raise ConsoleError(HTTPStatus.SERVICE_UNAVAILABLE, aut["error"])
        return who, story, aut, TestChangeLog(self.test_changes_root, story_id)

    def draft_test_files(self, story_id: int | str) -> dict[str, Any]:
        """Draft the application's Kane files for the accepted changes. Writes only GATE's log."""
        _, story, aut, log = self._pull_request_input(story_id)
        with self._impact_locks.setdefault(story.id, threading.Lock()):
            yes = log.accepted_actions()
            if not yes:
                raise ConsoleError(HTTPStatus.BAD_REQUEST, "accept at least one change first")
            info = {
                "id": story.id,
                "title": story.title,
                "description": story.description,
                "criteria": story.acceptance_criteria,
                "requirements": story.requirements,
                "tags": story.tags,
            }
            try:
                test_pr.draft(
                    info,
                    yes,
                    self._aut_repo,
                    self._brd_ids(),
                    [t["id"] for t in aut["tests"]],
                    self._impact_settings(),
                    log.writer(),
                )
            except test_pr.PullRequestError as exc:
                raise ConsoleError(HTTPStatus.BAD_GATEWAY, str(exc)) from exc
            return self._pull_request_state(log) or {}

    def open_pull_request(
        self, story_id: int | str, draft_id: str, values_checked: bool
    ) -> dict[str, Any]:
        """A named human turns the draft they reviewed into a draft pull request, once."""
        who, story, _, log = self._pull_request_input(story_id)
        with self._impact_locks.setdefault(story.id, threading.Lock()):
            state = self._pull_request_state(log) or {}
            made, opened = state.get("draft"), state.get("opened")
            if not made or made["draft_id"] != draft_id:
                raise ConsoleError(
                    HTTPStatus.CONFLICT, "the accepted changes or the draft changed; draft again"
                )
            if opened and opened["draft_id"] == draft_id:
                raise ConsoleError(HTTPStatus.CONFLICT, f"already opened: {opened['url']}")
            if any(f["check_values"] for f in made["files"]) and not values_checked:
                raise ConsoleError(HTTPStatus.BAD_REQUEST, "confirm the marked values first")
            info = {"id": story.id, "title": story.title, "url": story.url}
            try:
                pr = test_pr.open_pull_request(
                    info, made, self._aut_repo, who.actor.removeprefix("human:")
                )
            except (test_pr.PullRequestError, test_pr.AutRepoError) as exc:
                raise ConsoleError(HTTPStatus.BAD_GATEWAY, str(exc)) from exc
            log.writer().append(
                "test_changes:pull_request",
                who.actor,
                detail={**pr, "draft_id": draft_id, "values_checked": bool(values_checked)},
            )
            return self._pull_request_state(log) or {}

    def decide_test_change(
        self, story_id: int | str, action_id: str, decision: str, reason: str
    ) -> dict[str, Any]:
        """A named human accepts, rejects or defers one proposed action. Logged, never applied
        anywhere else."""
        who = self.signed_in()
        story_id = self._change_ref(story_id)
        log = TestChangeLog(self.test_changes_root, story_id)
        latest = log.latest()
        action = next((a for a in (latest or {}).get("actions", []) if a["id"] == action_id), None)
        if action is None:
            raise ConsoleError(HTTPStatus.NOT_FOUND, "no such suggested test change; reload")
        try:
            return log.decide(action, decision, reason, who.actor)
        except ValueError as exc:
            raise ConsoleError(HTTPStatus.BAD_REQUEST, str(exc)) from exc

    def test_cases(self, story: Story, latest: tuple[str, dict] | None) -> dict[str, Any]:
        """The repo's existing scenarios for each acceptance criterion, via the BRD IDs the
        criterion links to. Read-only: nothing is created. Definitions and latest results come
        from the newest completed run (its bug preset is reported with them)."""
        if not latest:
            return {"available": False, "criteria": [], "other": None}
        run_id, bundle = latest
        scenarios = bundle.get("scenarios") or []
        result = {r["scenario_id"]: r["status"] for r in bundle.get("reconciliation") or []}

        def cases(ids: list[str]) -> list[dict[str, Any]]:
            want = set(ids)
            return [
                {
                    "id": sc["id"],
                    "title": sc["title"],
                    "kind": sc["kind"],
                    "tiers": sc["tiers"],
                    "covers": [r for r in sc["covers"] if r in want],
                    "expected": {
                        k: sc["expected"][k]
                        for k in _SHOWN_EXPECTED
                        if sc["expected"].get(k) not in (None, "")
                    },
                    "result": result.get(sc["id"]),
                }
                for sc in scenarios
                if want & set(sc["covers"])
            ]

        groups = []
        in_criteria: set[str] = set()
        for i, text in enumerate(story.acceptance_criteria):
            ids = story.criteria_links[i] if i < len(story.criteria_links) else []
            in_criteria |= set(ids)
            groups.append(
                {"index": i + 1, "text": text, "requirements": ids, "test_cases": cases(ids)}
            )
        rest = [r for r in story.requirements if r not in in_criteria]
        distinct = {tc["id"] for g in groups for tc in g["test_cases"]}
        other = {"requirements": rest, "test_cases": cases(rest)} if rest else None
        if other:
            distinct |= {tc["id"] for tc in other["test_cases"]}
        return {
            "available": True,
            "run_id": run_id,
            "aut_bug_preset": self._preset(run_id),
            "link_source": story.link_source,
            "criteria": groups,
            "other": other,
            "total": len(distinct),
        }

    def search_requirements(self, query: str, limit: int = 15) -> list[dict[str, Any]]:
        """Requirements ranked by how many query words they contain (text, BRD section
        heading or ID). Any-word, not all-words: a requirement about the advance minimum need
        not repeat 'cash'. Each row carries ``matched`` so the agent can judge relevance."""
        from stlc.brd import ingest

        stop = {"the", "and", "for", "with", "that", "this", "test", "what", "are", "any"}
        words = [
            w for w in re.findall(r"[\w$.%-]+", query.lower()) if len(w) > 1 and w not in stop
        ][:10]
        if not words:
            return []
        scored = []
        for order, (rid, r) in enumerate(ingest("current").requirements.items()):
            hay = " ".join([r.text, r.subsection or "", r.section]).lower()
            matched = [w for w in words if w in hay or w == rid.lower()]
            if matched:
                scored.append((-len(matched), order, rid, matched))
        scored.sort()
        top = scored[:limit]
        rows = self.requirement_rows([rid for *_, rid, _ in top], self.latest_bundle_data())
        for row, (*_, matched) in zip(rows, top, strict=True):
            row["matched"] = matched
        return rows

    def _preset(self, run_id: str | None) -> str | None:
        if not run_id:
            return None
        cfg = _read_json(self.runs_root / run_id / "run.json") or {}
        return (cfg.get("metadata") or {}).get("aut_bug_preset")

    def run_summary(self, run_id: str) -> dict[str, Any]:
        d = self._dir(run_id)
        st = self.state(run_id)
        bundle = _read_json(d / "bundle.json") or {}
        gate = bundle.get("gate") or {}
        counts: dict[str, int] = {}
        for f in bundle.get("findings") or []:
            counts[f["classification"]] = counts.get(f["classification"], 0) + 1
        return {
            "run_id": run_id,
            "aut_bug_preset": (st.get("metadata") or {}).get("aut_bug_preset"),
            "status": st["status"],
            "mode": st.get("mode"),
            "spec_version": st.get("spec_version"),
            "verdict_proposed": st.get("verdict"),
            "verdict_final": st.get("final"),
            "signed_by": st.get("signed_by"),
            "hard_blockers": gate.get("hard_blockers", []),
            "soft_thresholds": gate.get("soft", []),
            "reasons": [r[:400] for r in gate.get("reasons", [])[:8]],
            "finding_counts": counts,
            "story": (st.get("metadata") or {}).get("story"),
        }

    def validate_proposal(self, args: dict[str, Any]) -> dict[str, Any]:
        bugs, spec, mode = args.get("bugs"), args.get("spec_version"), args.get("mode")
        if bugs not in PRESETS or spec not in SPEC_VERSIONS or mode not in ("replay", "live"):
            raise ValueError("unknown preset, spec version or mode")
        if mode == "live" and not self.allow_live:
            raise ValueError("live runs are off in this console; propose a replay run")
        story_id = args.get("story_id")
        title = None
        if story_id is not None:
            story = self.story(story_id)
            story_id, title = story.id, story.title
        return {
            "bugs": bugs,
            "spec_version": spec,
            "mode": mode,
            "story_id": story_id,
            "story_title": title,
            "reason": str(args.get("reason", ""))[:500],
        }

    # --- chat --------------------------------------------------------------------------

    def conversations(self) -> list[dict[str, Any]]:
        who = self.identity.current()
        return self.conv_store.list(who.login) if who else []

    def conversation(self, sid: str) -> dict[str, Any]:
        try:
            conv = self.conv_store.get(sid, self.signed_in().login)
        except (NotYours, ValueError):
            conv = None  # someone else's conversation is simply not there
        if conv is None:
            raise ConsoleError(HTTPStatus.NOT_FOUND, "no such conversation")
        return conv

    def delete_conversation(self, sid: str) -> None:
        """Delete from the user's history. The chat's audit log is append-only and stays,
        with the deletion recorded in it."""
        who = self.signed_in()
        with self._lock:
            try:
                conv = self.conv_store.delete(sid, who.login)
            except (NotYours, ValueError):
                conv = None  # someone else's conversation is simply not there
            if conv is None:
                raise ConsoleError(HTTPStatus.NOT_FOUND, "no such conversation")
            self.chats.pop(sid, None)
            AuditLog(self.runs_root / "_console" / f"{sid}.jsonl", sid).append(
                "conversation_deleted",
                who.actor,
                event="record",
                detail={"title": conv.get("title"), "turns": len(conv.get("turns", []))},
            )

    def _agent_session(self, sid: str, turns: list[dict[str, Any]]) -> Any:
        """The live chat session, or one rebuilt from the saved turns (text only) after a
        restart, so GATE keeps the conversation's context. Its audit log continues."""
        from stlc.agents.intake import ChatSession

        session = self.chats.get(sid)
        if session is None:
            log = AuditLog(self.runs_root / "_console" / f"{sid}.jsonl", sid)
            session = self.chats[sid] = ChatSession(id=sid, audit=log)
            for t in turns:
                reply = (t.get("reply") or {}).get("text") or "(shown as a card)"
                session.messages += [
                    {"role": "user", "content": t["user"]},
                    {"role": "assistant", "content": reply},
                ]
            session.busy = threading.Lock()
        return session

    def chat_precheck(self, text: str) -> None:
        """Refusals that come before a reply starts streaming (identity, empty text)."""
        self.signed_in()
        if not text.strip():
            raise ConsoleError(HTTPStatus.BAD_REQUEST, "say something first")

    def chat(self, session_id: str | None, text: str, progress: Any = None) -> dict[str, Any]:
        who = self.signed_in()
        text = text.strip()[:4000]
        if not text:
            raise ConsoleError(HTTPStatus.BAD_REQUEST, "say something first")
        with self._lock:
            conv = self.conversation(session_id) if session_id else None
            sid = conv["id"] if conv else new_id()
            turns = conv["turns"] if conv else []
        if not self.agent_enabled:
            res = self.ask(text, progress)
            reply: dict[str, Any] = {
                "mode": "pattern",
                "text": res.get("message", ""),
                "cards": [{"type": "story", **res}] if res["kind"] == "story" else [],
                "tools_used": [],
            }
        else:
            from stlc.agents.intake import IntakeAgent
            from stlc.llm_gateway import LLMError, LLMSettings

            with self._lock:
                session = self._agent_session(sid, turns)
            if not session.busy.acquire(blocking=False):
                raise ConsoleError(HTTPStatus.CONFLICT, "still answering your last message")
            try:
                settings = LLMSettings.from_env(
                    effort=os.environ.get("CONSOLE_AGENT_EFFORT") or "medium"
                )
                result = IntakeAgent(self, settings, self.llm_client, progress).turn(
                    session, text, who.actor
                )
            except LLMError as exc:
                raise ConsoleError(
                    HTTPStatus.BAD_GATEWAY, f"the agent is unavailable: {exc}"
                ) from exc
            finally:
                session.busy.release()
            reply = {
                "mode": "agent",
                "model": settings.model,
                "text": result.text,
                "cards": result.cards,
                "tools_used": result.tools_used,
            }
        story = next((c["story"] for c in reply["cards"] if c.get("type") == "story"), None)
        title = f"Story {story['id']} · {story.get('title', '')}" if story else None
        with self._lock:
            saved = self.conv_store.append(sid, who.login, redact_text(text), reply, title)
        return {**reply, "session_id": sid, "title": saved["title"]}

    def focus(self, run_id: str) -> dict[str, Any]:
        d = self._dir(run_id)
        cfg = _read_json(d / "run.json") or {}
        story = (cfg.get("metadata") or {}).get("story")
        if not story:
            return {"story": None}
        spec = cfg.get("spec_version")  # proposed rules show their own wording (D32)
        bundle = _read_json(d / "bundle.json")
        ids = set(story.get("requirements", []))
        findings = [f for f in (bundle or {}).get("findings") or [] if ids & set(f["requirements"])]
        return {
            "story": story,
            "requirements": self.requirement_rows(
                story.get("requirements", []), bundle, spec if spec in SPEC_OVERLAYS else "current"
            ),
            "findings": findings,
            # D29: the test changes a human accepted for this story, shown while it is tested
            "test_changes": accepted(self.test_changes_root, story["id"]),
        }

    # --- acting --------------------------------------------------------------------------

    def _drive(self, run_id: str, handle: Handle, fn) -> None:
        def body() -> None:
            try:
                handle.outcome = fn().model_dump()
            except Exception as exc:  # noqa: BLE001 - shown in the console, never swallowed
                handle.error = f"{type(exc).__name__}: {exc}"
                handle.log.append(f"ERROR {handle.error}")

        handle.thread = threading.Thread(target=body, name=f"run-{run_id}", daemon=True)
        handle.thread.start()

    def start_run(
        self,
        bugs: str,
        mode: str,
        spec_version: str,
        story_id: int | str | None = None,
        proposal: dict[str, Any] | None = None,
    ) -> str:
        who = self.signed_in()
        if bugs not in PRESETS or spec_version not in SPEC_VERSIONS:
            raise ConsoleError(HTTPStatus.BAD_REQUEST, "unknown preset or spec version")
        if mode not in ("replay", "live"):
            raise ConsoleError(HTTPStatus.BAD_REQUEST, "mode must be replay or live")
        if mode == "live" and not self.allow_live:
            raise ConsoleError(
                HTTPStatus.BAD_REQUEST, "live runs are off: start the console with --allow-live"
            )
        metadata: dict[str, Any] = {"aut_bug_preset": bugs, "mode": mode, "channel": "web-console"}
        metadata["started_by"] = who.actor
        metadata["identity"] = {"provider": who.provider, "verified": who.verified}
        if proposal:
            # the agent proposed it; the human above started it (D18)
            metadata["proposed_by"] = {
                "agent": "intake",
                "chat_session": str(proposal.get("session_id", ""))[:40],
                "reason": str(proposal.get("reason", ""))[:500],
            }
        if story_id is not None:
            try:
                st = self.story(story_id)
            except StoryError as exc:
                raise ConsoleError(HTTPStatus.BAD_GATEWAY, str(exc)) from exc
            # presenter-only focus: the governed run itself covers the whole approved set
            metadata["story"] = {
                "source": tracker.source(),
                "tracker": tracker.label(),
                "id": st.id,
                "type": st.type,
                "title": st.title,
                "url": st.url,
                "requirements": st.requirements,
            }
        run_id = new_run_id()
        cfg = RunConfig(
            run_id=run_id,
            mode=mode,
            spec_version=spec_version,
            fixture_set=bugs if mode == "replay" else None,
            decisions_path=str(self.replay_decisions if mode == "replay" else self.live_decisions),
            metadata=metadata,
            **({"registry_path": str(self.registry_path)} if self.registry_path else {}),
        )
        handle = Handle(WebHumanGate(self.runs_root / run_id, self.wait_timeout_s))
        with self._lock:
            self.handles[run_id] = handle
        self._drive(
            run_id, handle, lambda: launch(cfg, handle.gate, self.runs_root, log=handle.log.append)
        )
        return run_id

    def answer(self, run_id: str, payload_hash: str, answer: dict[str, Any]) -> str:
        # the signed-in user answers; an actor sent by the page is overwritten, never trusted
        answer = {**answer, "actor": self.signed_in().actor}
        d = self._dir(run_id)
        with self._lock:
            live = self._alive(run_id)
            pending = _read_json(d / "pending.json") if live else None
            parked = None if live else _read_json(d / "parked.json")
            current = pending or parked
            if not current or current.get("payload_hash") != payload_hash:
                raise ConsoleError(
                    HTTPStatus.CONFLICT, "that checkpoint is no longer pending; reload the run"
                )
            try:
                clean = validate_answer(current["kind"], answer)
            except ValueError as exc:
                raise ConsoleError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
            if live:
                live.gate.submit(payload_hash, clean)
                return "delivered"
            # Parked (possibly before a restart): resume with this answer for that checkpoint.
            handle = Handle(
                WebHumanGate(d, self.wait_timeout_s, seed=(payload_hash, clean)),
                log=list(self.handles[run_id].log) if run_id in self.handles else [],
            )
            self.handles[run_id] = handle
        self._drive(
            run_id,
            handle,
            lambda: relaunch(run_id, handle.gate, self.runs_root, log=handle.log.append),
        )
        return "resumed"


# --- HTTP ------------------------------------------------------------------------------------


def make_handler(console: Console) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "stlc-console"

        def log_message(self, *args: Any) -> None:  # quiet: the console is the UI
            return

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj: Any, status: int = 200) -> None:
            self._send(status, json.dumps(obj, default=str).encode(), "application/json")

        def _error(self, status: HTTPStatus, message: str) -> None:
            self._json({"error": message}, status)

        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            parts = [p for p in url.path.split("/") if p]
            try:
                if url.path == "/":
                    page = (STATIC / "console.html").read_bytes()
                    self._send(200, page, "text/html; charset=utf-8")
                elif parts == ["api", "config"]:
                    self._json(
                        {
                            "agent": console.agent_enabled,
                            "user": u.public() if (u := console.identity.current()) else None,
                            "allow_live": console.allow_live,
                            "presets": PRESETS,
                            "tracker": tracker.info(),
                            "spec_versions": SPEC_VERSIONS,
                            "spec_labels": SPEC_LABELS,
                        }
                    )
                elif parts == ["api", "chats"]:
                    self._json(console.conversations())
                elif len(parts) == 3 and parts[:2] == ["api", "chats"]:
                    self._json(console.conversation(parts[2]))
                elif parts == ["api", "runs"]:
                    self._json(console.runs())
                elif len(parts) == 3 and parts[:2] == ["api", "runs"]:
                    self._json(console.state(parts[2]))
                elif len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "focus":
                    self._json(console.focus(parts[2]))
                elif len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "events":
                    after = int(parse_qs(url.query).get("after", ["-1"])[0])
                    self._json(console.events(parts[2], after))
                elif len(parts) == 3 and parts[0] == "runs" and parts[2] == "report.html":
                    body = console.report_path(parts[1]).read_bytes()
                    self._send(200, body, "text/html; charset=utf-8")
                else:
                    self._error(HTTPStatus.NOT_FOUND, "not found")
            except ConsoleError as exc:
                self._error(exc.status, str(exc))
            except ValueError:
                self._error(HTTPStatus.BAD_REQUEST, "bad request")

        def _chat_stream(self, body: dict[str, Any]) -> None:
            """/api/chat streams NDJSON: {"status": ...} lines while GATE works (what it is
            searching), then one {"done": reply} or {"error", "code"} line."""
            text = str(body.get("text", ""))
            console.chat_precheck(text)  # ConsoleError here is an ordinary JSON error
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def emit(obj: dict[str, Any]) -> None:
                self.wfile.write((json.dumps(obj, default=str) + "\n").encode())
                self.wfile.flush()

            try:
                res = console.chat(
                    body.get("session_id"), text, lambda m: emit({"status": redact_text(m)})
                )
                emit({"done": res})
            except ConsoleError as exc:
                emit({"error": str(exc), "code": int(exc.status)})
            except (BrokenPipeError, ConnectionResetError):
                pass  # the page went away; the turn (if it finished) is saved anyway

        def _same_origin(self) -> bool:
            if self.headers.get("X-STLC-Console") != "1":
                return False
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return False
            origin = self.headers.get("Origin")
            return origin is None or urlparse(origin).netloc == self.headers.get("Host")

        def do_POST(self) -> None:  # noqa: N802
            if not self._same_origin():
                self._error(HTTPStatus.FORBIDDEN, "cross-origin or non-console request refused")
                return
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 2_000_000:
                    raise ConsoleError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body too large")
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
                if parts == ["api", "chat"]:
                    self._chat_stream(body)
                    return
                if len(parts) == 4 and parts[:2] == ["api", "chats"] and parts[3] == "delete":
                    console.delete_conversation(parts[2])
                    self._json({"deleted": parts[2]})
                    return
                if parts[:2] == ["api", "stories"] and len(parts) in (4, 6):
                    if len(parts) == 4 and parts[3] == "test-files":
                        self._json(console.draft_test_files(parts[2]))
                        return
                    if len(parts) == 4 and parts[3] == "pull-request":
                        self._json(
                            console.open_pull_request(
                                parts[2],
                                str(body.get("draft_id", "")),
                                body.get("values_checked") is True,
                            )
                        )
                        return
                    if len(parts) == 4 and parts[3] == "test-changes":
                        self._json(console.test_changes(parts[2], bool(body.get("refresh"))))
                        return
                    if len(parts) == 6 and parts[3] == "test-changes" and parts[5] == "decide":
                        decided = console.decide_test_change(
                            parts[2],
                            parts[4][:40],
                            str(body.get("decision", "")),
                            str(body.get("reason", "")),
                        )
                        self._json(decided)
                        return
                if parts == ["api", "ask"]:
                    self._json(console.ask(str(body.get("text", ""))[:500]))
                    return
                if parts == ["api", "runs"]:
                    story = body.get("story_id")
                    rid = console.start_run(
                        str(body.get("bugs", "none")),
                        str(body.get("mode", "replay")),
                        str(body.get("spec_version", "current")),
                        str(story)[:40] if story is not None else None,
                        proposal=body.get("proposal")
                        if isinstance(body.get("proposal"), dict)
                        else None,
                    )
                    self._json({"run_id": rid}, HTTPStatus.CREATED)
                elif len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "answer":
                    result = console.answer(
                        parts[2], str(body.get("payload_hash", "")), body.get("answer") or {}
                    )
                    self._json({"result": result})
                else:
                    self._error(HTTPStatus.NOT_FOUND, "not found")
            except ConsoleError as exc:
                self._error(exc.status, str(exc))
            except ValueError:
                self._error(HTTPStatus.BAD_REQUEST, "malformed JSON body")

    return Handler


def serve(console: Console, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    """Create the server (the caller runs ``serve_forever``)."""
    httpd = ThreadingHTTPServer((host, port), make_handler(console))
    httpd.daemon_threads = True
    return httpd
