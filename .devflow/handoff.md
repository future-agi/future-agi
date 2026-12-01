# Handoff: two Epoch follow-ups (TH-11442, TH-11443)

## Goal

Two Linear tickets, one session, TWO PRs (one per ticket), both against `dev`:

- **TH-11442:** Run Epoch again on the same import re-runs its kept cases.
- **TH-11443:** New epoch starts a baseline run when the environment has no run.
  Read both tickets in full first (Linear TH-11442, TH-11443); they are the spec.

## State

- This branch (`feat/TH-11442-epoch-rerun-and-baseline`) starts from #5103's head 31baa635fa (`feat/TH-10493-evidence-import-api`), which is NOT on dev yet. #5103 is approved and on auto-merge.
- Nothing is built yet.

## PR rule (binding)

- Open each PR against **dev** (never stacked on #5103's branch).
- The first body line is "Depends on #5103; queue after it merges". List the PR's own files, since #5103's changes show in the diff until it lands.
- When #5103 merges, merge origin/dev into each branch and push once.

## Order

1. **TH-11442 first**, on this branch. Backend: `simulate/services/agent_fix_issue.py`, plus a `kept_case_ids` field on `AgentFixIssueJob`.
   - A new migration, numbered after the current simulate leaf. Check dev and every open PR's simulate migrations; several open PRs already claim 0133.
   - Don't widen `RUNNABLE_CASES` (it drives `issue_job_phase` and `is_open`); use a separate "kept by an ended Epoch of this import" query.
   - `_nothing_to_run` refuses only when no kept case remains. A kept scenario removed from the suite gets a product-words refusal.
   - Tests:
     - a second Epoch after a COMPLETED Epoch;
     - a second Epoch after a failed baseline;
     - a removed kept scenario;
     - a double click (the import lock and `import_open_job`).
   - Update SIM-E2E-054 (`e2e/flows/simulate/evidence-import-epoch-api.spec.ts`): its last checks become "the second Run Epoch starts, job count 2, the new baseline keys equal the kept keys".
   - PR title `feat(simulate): run Epoch again on an import re-runs its kept cases`, `Linear: TH-11442`.
2. **TH-11443 second**, on a NEW branch `feat/TH-11443-new-epoch-baseline` from the same base (31baa635fa).
   - Before writing code, run a design review: spawn a subagent on the strongest model available (Fable if offered), read-only, comparing three options:
     - (a) make `AgentFixIssueJob.evidence_import` nullable and add `start_environment_epoch`;
     - (b) a new job type;
     - (c) a "measuring" phase on the Epoch run.
       Also: how the Epochs list shows a baseline that is still measuring or failed (`listed_epochs`, `simulate/selectors/agent_fix.py:1684`). Write the decision in the PR body.
   - Then build the backend (reuse `advance_issue_job`, `agent_fix_issue.py:510-583`) and the route.
   - The frontend part (New epoch's "no run" state starts the baseline) lives in `NewEpochDrawer.tsx` from #5133, which may not be on dev yet. If #5133 isn't merged, ship the backend + API in this PR and say the drawer change follows in a small FE PR after #5133 lands.
   - Also close TH-11420: start from the newest COMPLETED run when the newest is running or failed (one subquery beside `last_execution_id`, `simulate/services/harness_environment.py:167-171`).
   - PR title `feat(simulate): New epoch measures a baseline first when the environment has no run`, `Linear: TH-11443`.

## Decisions (don't re-argue)

- Kartik chose: TH-11442 later than #5103 (now), and TH-11443 as a follow-up to #5133, not folded in.
- User strings say "Epoch". No raw codes in the UI; refusals are product sentences.
- New frontend files are .ts/.tsx.
- Every new test must fail without its change: check by reverting the change once.
- Docs: each PR ends with exactly one line, `Docs: future-agi/docs#N` or `Docs: none needed (<reason>)`. Both change user-visible behaviour, so a docs PR in future-agi/docs (branched from main) is expected.

## Local-only context the cloud session won't have

- Backend and E2E suites run in CI, not here. Run targeted pytest only if the sandbox has Postgres; otherwise rely on CI and say so.
- No screenshots: a local session adds them after the PR opens.
- Public repo: no customer or personal names anywhere.
