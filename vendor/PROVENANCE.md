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

## vendor/patches/ (applied to per-run COPIES, never to vendor/agentic_stlc)

Applied in filename order by `src/stlc/execution/vendor_stage.py` (`git apply -p1`). Each is
opt-in by an environment switch, so the patched code behaves exactly like upstream unless our
adapter turns the switch on. Decision D3: no credential on a command line or in a URL.

| Patch | Files | Switch | Effect |
|---|---|---|---|
| `0001-kane-stored-auth.patch` | `ci/kane_replay.py`, `ci/kane_record.py` | `KANE_AUTH_MODE=stored` | kane-cli uses its stored login and a local browser: no `--username`/`--access-key`, no `--ws-endpoint` (whose caps JSON embedded `accessKey`). Skips the Automate session lookup that needs basic auth. |
| `0002-hyperexecute-env-auth.patch` | `ci/agent.py` (`run_hyperexecute`) | `HE_AUTH_MODE=env` | The HyperExecute CLI reads `LT_USERNAME`/`LT_ACCESS_KEY` from the environment (verified 2026-10-02), so `--user`/`--key` are dropped. |
| `0003-kane-record-max-steps.patch` | `ci/kane_record.py` | `KANE_RECORD_MAX_STEPS=<n>` | Kane's step budget when recording, set per flow by the adapter. Unset, it stays upstream's 30, which cut SC-005 off in three attempts out of three (D26). |

Not used from the base repo's Stage 5: `tests/playwright/native/run_with_junit.py` hard-codes
Chrome and cannot read Kane's stored values, so `src/stlc/execution/ui_harness.py` runs each
Kane export, unmodified, per browser engine (decision D11).
