# TestMu tooling notes

Gaps between TestMu components found while wiring Phase 4, how this repo bridges each, and
what to report upstream. Versions: kane-cli 0.8.16, testmuai-playwright-bindings 0.1.42
(0.1.44 checked: same behaviour), HyperExecute CLI 0.2.342.
Re-checked 2026-12-15 (D26): kane-cli 0.10.16, bindings 0.1.66, HyperExecute CLI 0.2.373.

| # | Component | Gap | Bridge in this repo |
|---|---|---|---|
| T1 | kane-cli → bindings | The code export writes a branch condition's observed value as `stored_value`; the bindings' `evaluate_branch` reads only `extracted_value`, so every exported branch evaluates `""` against its expected value and takes the false path on replay. | `ui_harness._read_stored_branch_values` copies `stored_value` into a missing `extracted_value`. The export is not edited. |
| T2 | kane-cli | `run_end.final_state` omits variables stored inside an if-branch. | `kane_adapter.session_values` reads them from the session's `execution.json`, from the resolved branch only. |
| T3 | kane-cli (local browser) | Two concurrent local runs drive one shared browser: one run reads the other's tab, or the browser closes under it (`TargetClosedError`). | Kane authoring runs one flow at a time (`kane_workers=1`). |
| T4 | kane-cli | A crashed runner can leave kane-cli alive with children holding its stdout open, so a pipe-based wait never returns. | `kane_adapter._run_tree`: output to files, whole process tree killed on timeout, one retry for a tool failure. |
| T5 | kane-cli | An untaken "otherwise store X" branch is exported as `testmu.execute_kane_cli(...)`, i.e. a Kane call at replay time. | Objectives never ask for a fallback branch (D11). |
| T6 | bindings | The local launcher is Chromium-only; the cloud path goes through a relay proxy that does not connect from every host; positional `sys.argv` is read as capability overrides. | `ui_harness` launches the Playwright engine itself and clears argv (D11). |
