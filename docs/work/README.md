# Work register

Index of work items for the clusterfuzz farm (deploy glue).

## Items

- [US-001: Boot-time onboarding skips stale repos](items/US-001.md) — Done
- [US-002: Nightly mutation baseline worker](items/US-002.md) — In progress (implemented; live verification pending)
- [US-003: PR diff-scoped mutation score in the bot comment](items/US-003.md) — In progress (implemented; live verification pending)
- [US-004: LLM triage of surviving mutants](items/US-004.md) — In progress (implemented; live verification pending)
- [US-005: LLM mutant generation over PR diffs](items/US-005.md) — In progress (implemented; live verification pending)
- [US-006: Harness proposals carry mutation evidence](items/US-006.md) — In progress (implemented; live verification pending)
- [US-007: Quick PR pass with bounded runtime](items/US-007.md) — In progress (implemented; live verification partial)
- [US-008: Skip unchanged repos in the nightly schedule](items/US-008.md) — In progress (implemented; live verification partial)
- [US-009: Manual full-run trigger](items/US-009.md) — In progress (implemented; live verification partial)
- [US-010: Trigger deep runs from GitHub via /cf-mutation-full](items/US-010.md) — In progress (implemented; needs App `issue_comment` subscription + pilot)

## Epics / icebox

- **Fuzz-the-mutants corpus replay** — replay stored fuzzing corpora against mutant
  builds to prove harness killability (MOTIF / Goerz et al. USENIX Sec 2023 pattern
  in miniature). Deferred: research-grade, needs corpus storage plumbing; revisit
  after US-002..US-006 land.
- **LLM-proposed killing tests** — when a module's mutation score is low, have the
  bot open a test-improvement PR with pytest tests that kill measured survivors
  (Meta ACH pattern), gated on a verified killed-delta. Deferred until US-004
  triage proves reliable on real repos.

## Archive

`archive/` holds retired item files. Scan `items/` and `archive/` before minting
an id; ids are stable (`US-NNN`) and never reused.
