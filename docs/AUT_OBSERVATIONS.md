# AUT observations

Behaviour of the EverDemo AUT found while building the pipeline, on the clean (`none`) preset.
None of these is one of the injected bugs B01-B15. The AUT is not modified from this repo; the
owner fixes AUT-side issues (decision D12).

| # | Found | Area | Observation | Effect on the pipeline | Status |
|---|---|---|---|---|---|
| OBS-01 | 2026-10-02 | Apply flow, persona C1002 (Marcus) | The UI has no annual-income field; it derives income from take-home × pay periods. Marcus is prefilled at $1,538 every two weeks = $39,988/yr, so the counter-offer on screen is $19,994.00. The BRD persona table and the API give $40,000 income and a $20,000 counter-offer. No pay frequency yields exactly $40,000 from a whole-cent paycheck. (Ava: $2,308 × 26 = $60,008; her decision does not change.) | UI ≠ API ≠ oracle on SC-002 `amount` on a clean AUT, so `none` cannot be GREEN until fixed. The oracle is deliberately not adjusted. | Owner to fix in AUT/BRD (v1.0.1) |
| OBS-02 | 2026-10-02 | Apply flow, income step | Clicking `submit-income` as soon as the income page renders submits without the prefilled income, credit score and monthly debt; the decision is RFAI "Missing required data: annualIncome, creditScore, monthlyDebt". With ~1.5 s between steps every persona decides correctly. | A fast replay can show a false UI-vs-API mismatch. Kane objectives settle 2 s per page (D12). | Reported; owner to fix or adopt as an injectable bug |

Reproduce (read-only, any Playwright): open `/apply?persona=ava-approve-clean`, click
`to-review`, `confirm-correct`, `consent-edisclosure`, `consent-obtain`, `review-continue`,
`prequal-continue`, `bank-continue`, `submit-income` with no waits, then read `decision-reasons`.
