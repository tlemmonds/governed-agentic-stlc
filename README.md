# governed-agentic-stlc

A demo-grade **governed multi-agent STLC pipeline**, run against the fictional **EverDemo Lending**
application. TestMu AI tooling is the execution layer: **Kane CLI** authors the UI checks and
**HyperExecute** runs them across browsers, with the API matrix in parallel. On top sits a **scenario
confidence** layer: Covaric combinatorial coverage, a Requirements Traceability Matrix (RTM) and a
deterministic, config-driven confidence gate. A named human signs every verdict.

It is a reference architecture for a demo, not a production system.

## Non-negotiables

1. **Synthetic data only.** No real PII, credentials or secrets in the repo, logs, reports or prompts.
   Secrets come from `.env` (gitignored) and are redacted from every log and audit record.
2. **Every artifact is traceable.** An append-only, hash-chained audit log records each step, prompt
   hash, model, tool call and human decision (`stlc audit verify`).
3. **A human is always accountable.** Two checkpoints (HITL-1 before the work, HITL-2 before it
   counts). Both versions of anything a human edits are stored. Nothing is final on the system's
   authority: an auto-approved run prints **NOT HUMAN SIGNED** and its verdict is never final.
4. **No LLM in the verdict, and no LLM-authored expected values.** LLMs propose analysis, test
   designs and defect prose. Expected values come from a spec-derived deterministic **oracle**;
   pass/fail and the verdict come from deterministic rules over execution evidence.
5. **Missing evidence is never a pass.** Every gap fails closed or is declared, visibly.

## How it works

A LangGraph state machine is the only router; agents never call each other.

```text
ingest_brd → ingest_defects → analyse → hitl_1 → design → generation_checks
  → coverage_analysis ⇄ gap_fill → plan_readiness → hitl_2a
  → build_scenarios → readiness_gate → execute (API ∥ UI) → reconcile
  → classify_failures → build_rtm → confidence_gate → verdict
  → hitl_2b → publish_report
```

| Layer | What it does | Where |
| --- | --- | --- |
| Spec | BRD snapshot parsed into requirements keyed by the BRD's own IDs | `src/stlc/brd/`, `fixtures/brd/` |
| Open defects | Open tracker bugs mapped to requirements by rule; where they block a test route (D24) | `defects.py`, `config/dependencies.yaml` |
| Oracle | Underwriting and money math as pure `Decimal` functions | `src/stlc/oracle/`, `config/rules.yaml` |
| Design | LLM proposes parameter assignments (no expected values); checked, then gap-filled to t-way coverage | `src/stlc/agents/`, `src/stlc/coverage/` |
| Execution | API matrix and Kane-authored UI flows on HyperExecute (Chrome + WebKit), or recorded replay | `src/stlc/execution/` |
| Confidence | Readiness gate on the plan before execution (D21, open defects D24); then reconcile UI = API = oracle, classify, RTM, gate | `reconcile.py`, `findings.py`, `rtm.py`, `gating.py` |
| Governance | HITL gates, decisions file, attestations, audit log, report | `hitl.py`, `audit.py`, `src/stlc/report/` |

**The verdict.** The gate evaluates each dimension separately (requirement coverage, attestation,
combinatorial coverage, execution evidence, spec, stability, Kane/Playwright agreement, review,
generation checks). `config/gating.yaml` lists every trigger as a hard blocker or a soft threshold:
**RED** on any hard blocker, **YELLOW** on any soft threshold, **GREEN** only when every dimension
clears. A trigger the config does not list counts as hard.

**Failure classification** (deterministic):

| Class | Meaning | Effect on the verdict |
| --- | --- | --- |
| `PRODUCT_DEFECT` | The AUT disagrees with the oracle | RED |
| `SPEC_OR_ORACLE_DISCREPANCY` | The criterion disagrees with the oracle | YELLOW; goes to a human, never filed as a defect |
| `FLAKY` | A stability finding | YELLOW |
| `EVIDENCE_GAP` | UI evidence dropped but covered by the API | YELLOW |
| `MISSING_EVIDENCE` | Evidence that should exist does not | RED |
| `TOOL_DISAGREEMENT` | Kane and Playwright read different values | RED on critical requirements |

Defects are drafted, never filed. A finding that an open bug in the tracker already explains is labelled with
it (D24); the label never changes the class or the verdict.

## Quick start

```bash
py -3.11 -m venv .venv && .venv/Scripts/activate      # Windows (source .venv/bin/activate elsewhere)
pip install -e ".[dev]"
pip install -e ../covaric                             # optional; a built-in fallback runs without it
cp .env.example .env                                  # fill in locally; never commit
pytest                                                # offline, no network
```

`AUT_BASE_URL` defaults to the dedicated demo service `https://everdemo-demo.onrender.com`, which has
bug injection enabled and is separate from the clean service.

## Demo script

Everything below runs **offline from recorded live evidence** (`fixtures/replay/<preset>/`) unless it
says `--mode live`. Replay is the rehearsal and the backup demo. Each run writes
`runs/<run-id>/report.html` (one self-contained page) and `bundle.json`.

### 0. Rehearse everything in one go

```bash
stlc demo suite
```

Replays the four scenarios below, prints their verdicts, then runs the impact demo. Add
`--approver "Your Name"` to sign each verdict yourself instead of auto-approving.

### 1. Happy path, human signed

```bash
stlc demo run --mode live --bugs none        # live: Kane + HyperExecute against the AUT
stlc demo run --bugs none                    # the same flow from the recording
```

Without `--auto-approve` the checkpoints are asked in the terminal.

1. **HITL-1:** live mode asks the one most blocking question (FR-S8: is a payment exactly equal to the
   accrued interest accepted?). Replay reuses the owner's recorded answer.
2. **HITL-2a:** approve, edit or reject the test set and the parameter model. The report shows coverage
   before and after gap-fill, with the uncovered tuples.
3. **HITL-2b:** read the gate's reasons, then sign or override with a recorded reason. NFR-04 (password
   hashing) can only be attested by a person.

Expected: **GREEN**, signed by you.

### 2. The spec is wrong, not the product

```bash
stlc demo run --spec-version pre_correction --auto-approve
```

This ingests the uncorrected BRD, where NEG-38 says $142.41. The oracle computes 142.4206834… → $142.42
and the AUT agrees with it, so the run reports a `SPEC_OR_ORACLE_DISCREPANCY`. It goes to a human with
the full-precision computation, no defect is filed, and the verdict is **YELLOW**.

### 3. Real defects, then the fix

```bash
stlc demo run --bugs demo-red --auto-approve     # RED
stlc demo run --bugs none --auto-approve         # GREEN: "fix deployed"
stlc demo run --bugs flaky --auto-approve        # YELLOW: stability
```

- **`demo-red`** turns on three AUT bugs (B01, B08, B09). The pipeline knows nothing about them and
  finds them from behaviour alone:
  - **B01** (NEG-03): a score-580 applicant is declined when the spec approves at tier C.
  - **B08** (AC-02, NEG-38): the UI and the API both show 921.33 / 142.41 against the oracle's
    921.34 / 142.42. A UI-to-API reconcile alone would miss this.
  - **B09** (AC-04): the balance after a payment shows 9,500.00 on screen against 8,642.41 from the API.
- **`flaky`** makes WebKit render decisions late. WebKit never shows the decision on two personas
  while Chrome, Kane and the API all match the oracle. That is a stability finding: **YELLOW**,
  with no defect.

With `--mode live`, the demo controller sets the AUT's bug flags, holds a lock for the whole run,
discards the evidence if the flags change mid-run, and always clears the flags afterwards. The
pipeline never sees which preset is active. It appears only in the report's collapsed run-metadata
footer.

### 4. Impact of a rule change

```bash
stlc impact --change INCOME_MULTIPLE_CAP=0.75
stlc impact --change INCOME_MULTIPLE_CAP=0.60 --verbose --json impact.json
```

This prints:

- the requirements that depend on the constant;
- the expected outcome flips: Marcus (C1002) goes from Counter-Offer at $20,000 to Approve at
  $30,000 at a cap of 0.75;
- the boundary cases that must be re-materialized;
- the incremental re-run set per tier. Every other scenario keeps its evidence.

### 5. The web console

```bash
stlc console                 # http://127.0.0.1:8765/  (add --allow-live for live runs)
```

The layout follows Gemini: a collapsible sidebar with **New chat**, **Search chats**, **Runs** and
**Recents** (your saved conversations, reopened as they were), and you at the bottom with a
settings menu holding **Architecture**. Conversations are saved per signed-in user under
`runs/_console/conversations/`; nobody else can list or open them (D23).

It opens on **"What would you like to test today?"**. Type something like *"I would like to test
EVER-12"*, and the console:

1. fetches that issue from Jira (set `JIRA_BASE_URL`, `JIRA_PROJECT`, `JIRA_EMAIL`,
   `JIRA_API_TOKEN` in `.env`) and shows it as a card in four numbered sections. Azure DevOps
   still works with `TRACKER=ado` and the `ADO_*` settings (D25);
2. **User story**: title, description, tags, acceptance criteria and the BRD requirements they link
   to. Links come from BRD IDs named in the story, or from `config/story_links.yaml` for stories
   that don't name them;
3. **Current test cases in this area**: first, the application's own tests, read-only from its
   repo at one commit (set `AUT_REPO_PATH` to a local clone; D30). These are its Kane tests (each
   with its Test Manager case) and its unit and contract tests (`node --test`, one row per test
   case), each saying why it is listed: an acceptance criterion cites its suite, it names one of
   the story's BRD IDs, or (weakest, marked) it shares the story's topic. GATE and the application
   stay in separate repositories, and GATE writes to the application's only through step 6. Then, under each acceptance criterion, the scenarios (`SC-###`)
   already in this repo for the requirements it links to, with expected values, tier and latest
   result (labelled with that run's bug preset). Then the **TestMu AI Test Manager** cases the story
   cites (`TC-#####`), and the ones it doesn't cite whose title or tags share at least two of the
   story title's words, labelled as a keyword match. Test Manager is read-only and never decides
   the verdict (D22);
4. **Open defects in this area**: the tracker's open Bugs on the story's requirements, what each
   blocks, and any that map to nothing (D24);
5. **Suggested test changes**: new tests to add, existing tests to modify and tests the story makes
   obsolete, each with the criteria and requirements it serves and a reason (D29). A model
   proposes them; GATE's rules drop any that name a test or requirement not shown, or state an
   expected value, and list what they dropped. Each suggestion waits for you to **Accept**,
   **Reject** or **Defer** it (a reason is required to reject or defer). Decisions go in a
   hash-chained log per story under `runs/_console/test_changes/`, and a banner at the top of the
   card counts what is still undecided. Nothing is written to the tracker, Test Manager or the
   scenario catalog: accepted changes are listed on the story's runs for review at HITL-2a. The
   proposal is stored and reused until the story's inputs change, or you click **Ask again**;
6. turns accepted changes into a **draft pull request** on the application's repository (D31; off
   unless `AUT_REPO_PULL_REQUESTS=1`). GATE drafts the Kane test files, you review the differences,
   and your click opens the pull request. It needs `gh` signed in, and GATE never merges it;
7. offers **Test this story**: a governed run that puts that story's requirements and findings first.

With `ANTHROPIC_API_KEY` in `.env`, the box is a chat with **GATE**, the intake agent (Claude Opus 5.5).
Ask it things like *"what does EVER-12 cover and did it pass last time?"* or *"what should I run
to check the cash-advance fee?"*. It can only read: tracker stories, Test Manager cases,
BRD requirements and past runs. It acts through one tool, *propose a run*, which renders as a card that you start
yourself. It cannot start runs, answer checkpoints, sign or override verdicts, or change rules or
AUT flags. Each conversation has its own hash-chained audit log under `runs/_console/`. Without
a key, the box falls back to a pattern match on story numbers. Person fields (assigned to, created by) are never
fetched into the console, and a story that names no BRD requirement is flagged as untraceable.

Runs live on their own page (**Runs** in the header). The console also lets you:

- start a run and follow its event stream (the hash-chained audit log) as it happens;
- answer HITL-1, HITL-2a (approve, edit as JSON, or reject) and HITL-2b (sign or override,
  attest NFR-04) in the browser, as the signed-in user;
- open the report when the run completes.

A run waits at a checkpoint for up to 90 minutes, then parks. Answering a parked run resumes it,
even after the console restarts. An answer applies only to the checkpoint it was written for
(matched by hash). A live run executes only under the demo controller, including when it resumes.

The approver is the signed-in user, shown in the header, never a name typed into the page.
EverDemo has no company directory, so the demo spoofs SSO: set `GATE_DEMO_USER` (a login such
as `qa.engineer@everdemo.example`) and optionally `GATE_DEMO_NAME` in `.env`. The header marks
it "demo SSO" and each run records the identity as unverified. Without a login GATE is
read-only. It binds to localhost; a real deployment swaps in the company identity provider
(D20).

### Verify the audit trail

```bash
stlc audit verify <run-id>
```

## Commands

| Command | Purpose |
| --- | --- |
| `stlc demo run [--bugs P] [--mode replay\|live] [--spec-version V] [--auto-approve]` | One governed run (default: replay, `none`) |
| `stlc demo suite [--approver NAME]` | Replay all four demo scenarios, then the impact demo |
| `stlc demo record --bugs P` | Run live under a preset and save the evidence as replay fixtures |
| `stlc demo seed-defects` | Create the `[SYNTHETIC]` demo bugs in Azure DevOps (D24; `TRACKER=ado` only; PAT needs Read & Write) |
| `stlc console [--port N] [--allow-live]` | Web console: runs, event stream, checkpoints, reports |
| `stlc impact --change K=V [--run ID] [--verbose] [--json PATH]` | Rule-change impact and re-run set |
| `stlc run …` / `stlc resume <run-id>` | Low-level run; resume a run parked at a human checkpoint |
| `stlc audit verify <run-id\|path>` | Check the audit log's hash chain |
| `stlc brd snapshot` / `stlc brd show` | Re-snapshot / inspect the BRD |
| `stlc coverage` | Coverage before/after for the seed design |

`--auto-approve` exists for CI and replay only. It stamps `auto-approve (non-human)` on every
record, and the verdict it produces is never final.

## Live mode

Live runs need, in `.env`:

- `AUT_BASE_URL`
- `LT_USERNAME` / `LT_ACCESS_KEY` (TestMu / LambdaTest)
- `STLC_APPROVER` (optional; otherwise you are asked for your name)

Live runs also need:

- **kane-cli 0.8.16**, logged in (`kane-cli login`). Authoring uses its stored login, so no key goes
  on a command line or in a URL.
- **The HyperExecute CLI**, at `~/.stlc/hyperexecute[.exe]` or wherever `HYPEREXECUTE_BIN` points.
- **The live extras:** `pip install -e ".[live]"` and `playwright install chromium webkit`.

The Render service may cold-start, so runs warm it up first. Kane authors one flow at a time.

To refresh the replay fixtures after an AUT change, run `stlc demo record --bugs <none|demo-red|flaky>`.
It refuses to save a baseline with missing evidence.

## Repository map

```text
config/      rules.yaml (oracle constants) · gating.yaml · scope.yaml · criteria.yaml · model.yaml · scenarios.yaml
             dependencies.yaml (testability paths) · story_links.yaml
fixtures/    brd/ snapshots · replay/<preset>/ recorded evidence · decisions/ owner decisions · llm/ fixtures
scenarios/   registry.json: immutable SC-### IDs (append-only)
src/stlc/    graph.py · state.py · hitl.py · audit.py · llm_gateway.py · findings.py · rtm.py · gating.py · impact.py
             brd/ · oracle/ · agents/ · coverage/ · execution/ · report/ · console/ (web UI)
             demo/ (the only code that touches AUT bug flags; launch.py starts/resumes runs under it)
docs/        DECISIONS.md (owner decisions D1–D31) · AUT_OBSERVATIONS.md · TOOLING_NOTES.md
vendor/      vendored Kane/HyperExecute stages + tracked patches (PROVENANCE.md)
```

`tests/expected_findings.yaml` holds the AUT's bug signatures and the expected demo outcomes. It is
test-only, and a test enforces that pipeline code never reads it. Another test fails if any module
outside `demo/` imports the bug-control client.

## Roadmap (described, not built)

- **RAG over the BRD with explicit abstain:** answer only from retrieved requirement text, cite IDs,
  refuse when retrieval is weak.
- **Input/output guardrail services:** PII and secret screening on every prompt and response at the
  LLM gateway, beyond today's regex redaction.
- **Perimeter / on-prem profile:** a self-hosted model endpoint behind the same gateway seam, plus a
  self-hosted execution grid.
- **SmartUI visual checks:** visual regression as a further evidence type in the RTM.
- **Accessibility gates:** automated WCAG scans as a gate dimension (today AC-07/08 and NEG-54–56 are
  declared out of scope).
- **The deferred requirement backlog (D14):** origination, sign-in and admin flows, input
  validation, and the NFRs.
- **Console identity:** a real identity provider in place of demo SSO (D20), role-based
  sign-off, and a hosted deployment of the console.
