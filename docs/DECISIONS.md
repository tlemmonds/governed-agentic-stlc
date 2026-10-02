# Decision log

Owner decisions that shape the build. Newest last. Code and config cite these by number.

| # | Date | Decision |
|---|---|---|
| D1 | 2026-10-02 | Vendor the Kane/HyperExecute stage scripts from `tlemmonds/agentic-stlc@591a305` under `vendor/agentic_stlc/` (see `vendor/PROVENANCE.md`). No submodule. |
| D2 | 2026-10-02 | Phase-0 deviations approved: (1) HyperExecute YAML is rendered from a template by our adapter; (2) the release verdict comes from `gating.py`, and "Kane AND Playwright must pass" carries over as the `kane_playwright_disagreement_on_critical` hard blocker; (3) everything is keyed by BRD IDs and immutable `SC-###`, with the BRD ID passed to the base repo as `brd_ref`; (4) the UI tier checks the draw as cash delivered + fee, and tier evidence is API-only; (5) RFAI dominance is modelled with `N/A` values plus explicit two-parameter constraints. |
| D3 | 2026-10-02 | Credentials: never edit vendored files silently. Prefer env vars or config files supported by Kane CLI / HyperExecute CLI. Otherwise add a tracked patch layer (`vendor/patches/*.patch`, listed in PROVENANCE.md). Keep `accessKey` out of URL query strings if any alternative exists. Redact in all logs and audit records regardless. |
| D4 | 2026-10-02 | Demo controller: before clearing flags, read `GET /api/admin/bugs`. If flags are on that the controller did not set, refuse unless `--force`. |
| D5 | 2026-10-02 | AC-03: the oracle follows FR-S6 as amended (ceiling on the draw). The owner is fixing `brd.html` in the AUT repo (v1.0.1). The pipeline supports re-snapshotting to a new spec version and records version and hash in the audit log. |
| D6 | 2026-10-02 | FR-S8 (payment exactly equal to accrued interest) stays `unresolved` in `rules.yaml`. It is the HITL-1 question. The human's answer goes in a human-decisions file, recorded in the audit log and reused on later runs. Demo answer: the payment must **exceed** accrued interest (equal is rejected). |
| D7 | 2026-10-02 | Impact demo uses `INCOME_MULTIPLE_CAP=0.75`, where Marcus flips to Approve exactly at the boundary. Analysis only for now. |
| D8 | 2026-10-02 | Evidence type `ATTESTATION` covers requirements that can't be tested from outside the app (e.g. NFR-04). It never counts as covered and never forces RED; it is listed as residual risk. GREEN requires either a recorded, named human attestation at HITL-2b or an exclusion in `scope.yaml`. |
| D9 | 2026-10-02 | The published BRD HTML is the spec source. FR-C1–C6 and NFR-06 exist only in the AUT repo's `.txt` copy and are not ingested. |
