# governed-agentic-stlc

A demo-grade **governed multi-agent STLC pipeline** run against the fictional **EverDemo Lending** AUT.
It uses TestMu AI tooling (KaneAI / Kane CLI for UI verification, HyperExecute for parallel execution) as
the execution layer and adds a **scenario confidence** layer: Covaric combinatorial coverage, a
Requirements Traceability Matrix, and deterministic confidence gating.

It is a reference architecture for a demo, not a production system.

## Non-negotiables

1. **Synthetic data only.** No real PII, credentials or secrets in the repo, logs, reports or prompts.
2. **Every artifact is traceable.** An append-only, hash-chained audit log records each step, prompt hash, model, tool call and human decision.
3. **A human is always accountable.** Two HITL checkpoints; nothing becomes final on the system's authority.
4. **No LLM in the verdict.** Expected values come from a spec-derived deterministic oracle; pass/fail and the release verdict come from deterministic rules.
5. **Missing evidence is never a pass.** Fail closed.

## Quick start

```bash
py -3.11 -m venv .venv && .venv/Scripts/activate      # Windows
pip install -e ".[dev]"
pip install -e ../covaric                             # optional; built-in fallback otherwise
cp .env.example .env                                  # fill in locally; never commit
pytest
```

`AUT_BASE_URL` defaults to the dedicated demo service `https://everdemo-demo.onrender.com`, which has bug
injection enabled and is separate from the clean service.

## Demo script

_Filled in during Phase 6._

## Roadmap (described, not built)

- RAG over the BRD with explicit abstain
- Input/output guardrail services
- Perimeter / on-prem deployment profile
- SmartUI visual regression checks
- Accessibility gates
