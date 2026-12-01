# Handoff: Fix with your coding agent from a run (TH-11414)

## Goal

Ticket TH-11414. A person can hand a failed simulation run to their own coding agent (Claude Code, Cursor, Codex) only after an Epoch today. Add "Fix with your coding agent" at the start, next to Run Epoch, so a person can skip Epoch entirely. Product and design agreed this on 1 Dec.

## State

- Nothing built yet. This branch is origin/dev at 5c17e10f1b plus this note.
- Branch: feat/TH-11414-coding-agent-from-run, base dev. No PR yet.

## Decisions (do not re-argue)

- Frontend only. Dev already has everything the backend needs:
  - the per-run brief: `getCodingAgentBrief(source_run_id)` in `frontend/src/api/simulate-environments/codingAgent.ts`, used by `useCopyForCodingAgent(sourceRunId)` in `frontend/src/sections/simulate/environments/workspace/improvements/useCopyForCodingAgent.ts`;
  - attempts are checked as a verify-only Epoch on the run: `futureagi/simulate/services/agent_fix_outside.py` `submit_outside_attempt`.
    If you find the backend can't serve this, stop and say so in the PR. Change no backend file.
- Two entry points, both next to Run Epoch:
  - the run page header: `frontend/src/sections/simulate/environments/workspace/runs/detail/RunDetail.jsx` (Run Epoch at ~:529, Debug failures at ~:561). This one matters: opening Debug failures starts a paid diagnosis, so the header button lets a person skip that.
  - the Debug failures drawer: `.../runs/detail/fixmyagent/FixMyAgentDrawer.jsx` (Run Epoch at ~:218).
- The button opens a drawer that shows the brief before it is copied, says who pays for checking the attempts, and has "Copy brief". Follow the design prototype on branch `origin/feat/simulation-studio-v2`:
  - `frontend/src/sections/simulate-v2/run/fixmyagent/DiagnosisPane.jsx` lines 1690-1735 (the button "Fix with your coding agent", the helper text "Your coding agent (Claude Code, Codex) gets a brief, writes the fix in your repo, and sends each attempt back. We check every attempt and give a verdict.", the drawer);
  - `frontend/src/sections/simulate-v2/components/CodingAgentBriefDrawer.jsx` and `CopyBriefButton.jsx`.
    Read them with `git show origin/feat/simulation-studio-v2:<path>`. The prototype is a baseline, not law: build it with dev's design-system components.
- Reuse dev's pieces: `useCopyForCodingAgent`, `CopyForCodingAgentButton.tsx`, `codingAgentPrompt`, `codingAgentSetup`, `OUTSIDE_ATTEMPTS_MAX`, and the gate `useCodingAgentAttemptsEnabled()` in `codingAgent.ts`. Gate both entry points exactly as the Epoch page's "Copy for coding agent" is gated (`EpochMoreMenu.tsx`), and only on a finished run.
- Brief scope: the whole run (dev's brief). The prototype scopes it to the ticked fixes; name that as a Known limit, no backend change.
- Do not touch the Epochs page or New epoch files (another PR, TH-11398, owns them).
- New files are .ts/.tsx, never .js/.jsx. Do not convert existing .jsx files in this PR.
- User strings say "Epoch". Never "fix my agent", "FMA" or "RSI". No raw error codes in the UI.

## Next steps

1. `git rm .devflow/handoff.md` in your first commit.
2. Read the prototype files above and dev's coding-agent files; note dev's gating.
3. Build the drawer component (.tsx) and add both entry points.
4. Tests (vitest, next to the components): the header button and the drawer button render only when the gate allows and the run is finished; the drawer shows the brief; "Copy brief" copies it; a blocked brief shows the platform's reason and copies nothing. Each test must fail without the change: check by reverting the change once.
5. Run `yarn --cwd frontend lint` on changed files and the targeted vitest files.
6. Open the PR:
   - title `feat(simulate): fix a failed run with your coding agent from Debug failures and the run page`;
   - body: what, why, the deviations from the prototype (what it does, what we do, why), Known limits, tests run;
   - the line `Linear: TH-11414` (never Fix/Closes);
   - the line `Docs: future-agi/docs#1170`;
   - a "Screenshots" section that says light and dark shots are added by a follow-up commit from a session with hosted-dev access.
   - No personal or customer names anywhere (public repo).

## Open questions

None. If something blocks you, write it in the PR description under "Blocked".

## Local-only context the cloud session won't have

- Screenshots need hosted dev behind a login. Skip them; a local session adds them to the PR.
- Backend and E2E suites run in CI. Run only targeted frontend tests here.
