# AUT observations

Behaviour of the EverDemo AUT found while building the pipeline, on the clean (`none`) preset.
None of these is one of the injected bugs B01-B15. The AUT is not modified from this repo; the
owner fixes AUT-side issues (decision D12).

| # | Found | Area | Observation | Effect on the pipeline | Status |
|---|---|---|---|---|---|
| OBS-01 | 2026-10-02 | Apply flow, persona C1002 (Marcus) | The UI has no annual-income field; it derives income from take-home × pay periods. Marcus is prefilled at $1,538 every two weeks = $39,988/yr, so the counter-offer on screen is $19,994.00. The BRD persona table and the API give $40,000 income and a $20,000 counter-offer. No pay frequency yields exactly $40,000 from a whole-cent paycheck. (Ava: $2,308 × 26 = $60,008; her decision does not change.) | UI ≠ API ≠ oracle on SC-002 `amount` on a clean AUT, so `none` cannot be GREEN until fixed. The oracle is deliberately not adjusted. | Closed 2026-10-04: fixed in AUT 95c68a0; BRD unchanged. Cause: the persona prefill rounded take-home to whole dollars ($1,538) before the form's × 26; it now prefills to the cent ($1,538.46 × 26 = $39,999.96, which rounds to $40,000). Verified on the demo service: Counter-Offer $20,000.00 on screen. |
| OBS-02 | 2026-10-02 | Apply flow, deep-linked persona | Clicking through the wizard with no pauses from `/apply?persona=<id>` produced RFAI "Missing required data: annualIncome, creditScore, monthlyDebt" (2 of 3 runs on the demo service). Cause (found AUT-side; this repo first guessed the submit path): the `?persona=` prefill read the URL only after the persona fetch returned, by which time the first Continue had moved to `/apply/review` and dropped the query string, so the prefill never ran and the income inputs were empty. | A fast replay could show a false UI-vs-API mismatch. Kane objectives also settle 2 s per page (D12); harmless now. | Closed 2026-10-04: fixed in AUT f92f455 (persona id read on load; `to-review` disabled until the deep-linked prefill lands). Regression spec `bugs/obs-02-apply-race.spec.js`. Verified here: no-wait Ava → Approve, Marcus → Counter-Offer on the demo service. |

Reproduce on builds before f92f455 (read-only, any Playwright): open `/apply?persona=ava-approve-clean`, click
`to-review`, `confirm-correct`, `consent-edisclosure`, `consent-obtain`, `review-continue`,
`prequal-continue`, `bank-continue`, `submit-income` with no waits, then read `decision-reasons`.
