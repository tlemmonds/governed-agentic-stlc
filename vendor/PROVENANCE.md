# Vendored code provenance

## vendor/agentic_stlc/

| Field | Value |
|---|---|
| Source | `tlemmonds/agentic-stlc` (fork of `lambdapro/agentic-stlc-kane-hyperexecute`) |
| Branch | `main` (= local worktree `feature/many-to-one`) |
| Commit | `591a305` (2026-08-27) |
| Extracted with | `git show 591a305:<path>`: committed tree only, no uncommitted local edits |
| License | MIT, Copyright (c) 2026 LambdaTest (see `agentic_stlc/LICENSE`) |

Files: `ci/{stage_utils, project_config, replay_policy, kane_record, kane_replay, kane_dispatch,
analyze_requirements, collect_kane_exports, agent, run_selected, fetch_he_artifacts,
normalize_artifacts, build_traceability, release_recommendation}.py`,
`tests/playwright/conftest.py`, `tests/playwright/native/run_with_junit.py`, `hyperexecute.yaml`.

### Rules
- **Do not hand-edit.** These scripts are wrapped by `src/stlc/execution/{kane,hyperexecute}_adapter.py`,
  which run them as subprocesses in an isolated per-run workdir (they use cwd-relative paths and
  module-level env reads). To change behaviour, change the adapter. To update, re-extract at a new
  pinned SHA and record it here.
- Not used: `release_recommendation.verdict_for` (pass-rate thresholds). The release verdict comes
  from `src/stlc/gating.py`. The base repo's "Kane AND Playwright must pass" rule
  (`build_traceability.py`) is preserved there as the `kane_playwright_disagreement_on_critical`
  hard blocker.
- Excluded on purpose: the base repo's LLM agent layer (`astlc/agents/*`, `skills/`), its demo data,
  and the tracked `hyperexecute` binary. The adapter downloads the binary at runtime.
