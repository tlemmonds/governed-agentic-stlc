"""Suggested test changes for a user story, and the human decisions on them (D29).

The test-impact specialist (:mod:`stlc.agents.test_impact`) proposes new, modified and
obsolete tests. Everything after the model call is deterministic:

* :func:`check` keeps only actions whose ids, requirement IDs and criterion numbers exist in
  the input, and drops any action whose text asserts an expected value. Dropped actions are
  kept with the reason, never silently discarded.
* :class:`TestChangeLog` is one append-only, hash-chained log per story. It holds the model
  call (by hash), each stored proposal, and every accept / reject / defer by a named human.
  The current decision on an action is derived from that log; nothing else stores it.

Accepting an action writes nothing outside this log: it records the decision, and the
accepted backlog is shown wherever the story is tested (the run's focus card, at HITL-2a).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from stlc.agents import test_impact
from stlc.audit import AuditLog, read_records, sha256_json
from stlc.llm_gateway import LLMSettings, call_llm

Decision = Literal["accept", "reject", "defer"]
DECISIONS: tuple[str, ...] = ("accept", "reject", "defer")
MAX_ACTIONS = 20
_TEST_ID = re.compile(r"^(SC-\d{3,}|TC-\d+|kane:[\w./-]+|node:[\w.-]+#[\w-]+)$")
_STORY_ID = re.compile(r"[A-Z][A-Z0-9_]*-\d+|\d+")
# an expected value stated as fact: "expect(ed)/should be|show|return ... <amount, rate, number>"
_ASSERTS_VALUE = re.compile(
    r"\b(expect(?:ed|s)?|should\s+(?:be|equal|show|return|display|read)|must\s+(?:be|equal|show"
    r"|return|display))\b[^.;\n]{0,48}?(\$\s?\d|\d+(?:\.\d+)?\s?%|\b\d[\d,]*(?:\.\d+)?\b)",
    re.IGNORECASE,
)


def safe_story_id(story_id: int | str) -> int | str:
    """A number (Azure DevOps) or a key such as EVER-12 (Jira); it names the log file, so
    anything else is refused."""
    text = str(story_id)
    if not _STORY_ID.fullmatch(text):
        raise ValueError("not a story ID")
    return int(text) if text.isdigit() else text


def action_id(change: dict[str, Any]) -> str:
    """Stable id: the same proposed action keeps its id (and its decision) across proposals."""
    key = {
        "action": change["action"],
        "target": change.get("target"),
        "title": " ".join(str(change["title"]).lower().split()),
        "requirements": sorted(change.get("requirements") or []),
    }
    return sha256_json(key)[:12]


def check(
    result: test_impact.TestImpact,
    test_ids: set[str],
    brd_ids: set[str],
    n_criteria: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(kept, dropped): deterministic checks on the model's proposal."""
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in result.changes:
        row = c.model_dump()
        problems = []
        if c.action == "new" and c.target:
            problems.append("a new test cannot target an existing one")
        if c.action != "new":
            if not c.target or not _TEST_ID.match(c.target):
                problems.append(f"{c.action} needs the id of an existing test")
            elif c.target not in test_ids:
                problems.append(f"{c.target} is not one of the tests shown for this story")
        unknown = [r for r in c.requirements if r not in brd_ids]
        if unknown:
            problems.append(f"not in the BRD: {', '.join(unknown)}")
        bad_ac = [n for n in c.criteria if not 1 <= n <= n_criteria]
        if bad_ac:
            problems.append(f"no acceptance criterion {', '.join(map(str, bad_ac))}")
        if any(_ASSERTS_VALUE.search(t) for t in (c.title, c.change, c.reason)):
            problems.append("states an expected value; values come only from the oracle")
        row["id"] = action_id(row)
        if not problems and row["id"] in seen:
            problems.append("duplicate of another proposed action")
        if not problems and len(kept) >= MAX_ACTIONS:
            problems.append(f"more than {MAX_ACTIONS} actions proposed")
        if problems:
            dropped.append({**row, "problems": problems})
        else:
            seen.add(row["id"])
            kept.append(row)
    return kept, dropped


class Unavailable(RuntimeError):
    """No proposal could be made (no model access, no recording in replay mode)."""


class TestChangeLog:
    """One story's proposals and decisions: an append-only, hash-chained log."""

    __test__ = False

    def __init__(self, root: Path, story_id: int | str):
        self.story_id = safe_story_id(story_id)
        self.path = Path(root) / f"story-{self.story_id}.jsonl"

    def _log(self) -> AuditLog:
        return AuditLog(self.path, f"story-{self.story_id}")

    def _records(self) -> list[Any]:
        return read_records(self.path) if self.path.exists() else []

    def latest(self) -> dict[str, Any] | None:
        """The newest stored proposal (its input hash, summary, actions, dropped)."""
        for r in reversed(self._records()):
            if r.event == "record" and r.step == "test_changes:proposal":
                return {**r.detail, "ts": r.ts}
        return None

    def newest(self, step: str) -> dict[str, Any] | None:
        """The detail of the newest record of ``step`` (D31: drafted files, pull requests)."""
        for r in reversed(self._records()):
            if r.step == step:
                return {**r.detail, "ts": r.ts, "actor": r.actor}
        return None

    def writer(self) -> AuditLog:
        return self._log()

    def accepted_actions(self) -> list[dict[str, Any]]:
        """The accept decisions on the newest proposal, each with its action's full text. A
        change accepted in an earlier proposal and no longer suggested is left out, so two
        wordings of one test can't both reach a pull request."""
        decisions = self.decisions()
        return [
            {**d, "action": a}
            for a in (self.latest() or {}).get("actions", [])
            if (d := decisions.get(a["id"])) and d["decision"] == "accept"
        ]

    def decisions(self) -> dict[str, dict[str, Any]]:
        """Action id -> its latest human decision (a later decision supersedes an earlier)."""
        out: dict[str, dict[str, Any]] = {}
        for r in self._records():
            if r.event == "hitl_resolved" and r.human_decision:
                d = r.human_decision
                out[d["action_id"]] = {**d, "ts": r.ts}
        return out

    def propose(
        self,
        story_input: dict[str, Any],
        settings: LLMSettings,
        test_ids: set[str],
        brd_ids: set[str],
    ) -> dict[str, Any]:
        """Ask the specialist, check its answer and store it (the model call is audited)."""
        log = self._log()
        try:
            result, call = call_llm(
                test_impact.TASK,
                test_impact.SYSTEM,
                json.dumps(story_input, indent=1, sort_keys=True),
                test_impact.TestImpact,
                settings,
                audit=log,
                brd_ids=sorted(brd_ids & set(story_input.get("story", {}).get("requirements", []))),
            )
        except Exception as exc:  # noqa: BLE001 - shown in the console, never a crash
            raise Unavailable(f"{type(exc).__name__}: {exc}") from exc
        kept, dropped = check(
            result, test_ids, brd_ids, len(story_input.get("story", {}).get("criteria", []))
        )
        proposal = {
            "input_hash": sha256_json(story_input),
            "model": call.model,
            "summary": result.summary,
            "actions": kept,
            "dropped": dropped,
        }
        rec = log.append(
            "test_changes:proposal",
            f"llm:{call.model}",
            event="record",
            input_hash=proposal["input_hash"],
            output_hash=call.output_hash,
            detail=proposal,
        )
        return {**proposal, "ts": rec.ts}

    def decide(
        self, action: dict[str, Any], decision: str, reason: str, actor: str
    ) -> dict[str, Any]:
        if decision not in DECISIONS:
            raise ValueError(f"decision must be one of {', '.join(DECISIONS)}")
        reason = reason.strip()[:1000]
        if decision != "accept" and not reason:
            raise ValueError(f"say why you {decision} it")
        if not actor.startswith("human:"):
            raise ValueError("only a named human decides on a test change")
        human = {
            "action_id": action["id"],
            "decision": decision,
            "reason": reason,
            "actor": actor,
            "action": {k: action[k] for k in ("action", "target", "title", "requirements")},
        }
        rec = self._log().append(
            f"test_changes:{decision}", actor, event="hitl_resolved", human_decision=human
        )
        return {**human, "ts": rec.ts}


def view(proposal: dict[str, Any], decisions: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A proposal with each action's current decision attached, and what is still open."""
    actions = [{**a, "decision": decisions.get(a["id"])} for a in proposal["actions"]]
    return {
        **proposal,
        "actions": actions,
        "open": sum(1 for a in actions if not a["decision"]),
    }


def accepted(root: Path, story_id: int | str) -> list[dict[str, Any]]:
    """The accepted backlog for a story: the actions a human accepted, newest decision last."""
    decisions = TestChangeLog(root, story_id).decisions()
    return [d for d in decisions.values() if d["decision"] == "accept"]
