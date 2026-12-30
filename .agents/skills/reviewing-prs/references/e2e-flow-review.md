# Reviewing a change under `e2e/`

Read this when any file under `e2e/` is in the diff. It is the checklist for flow specs, the
generated catalog, and the quarantine file — not for the product code the flow exercises.

A flow is **one user goal, start to finish, asserted in the UI and in the backend state behind it**.
Everything below follows from that sentence. When a new flow arrives without a plan behind it, the
shape it should have had is the flow-plan template in the authoring skill
(`references/flow-plan-template.md` under `writing-e2e-flows`).

## The annotation is a contract

The flow catalog is generated from the annotation, so the annotation is documentation the team will trust
without opening the spec. Review it as strictly as an assertion.

- **Every `steps` entry is actually performed** by the spec body, in that order. A step listing a UI
  action the spec never takes is a false catalog entry.
- **Every `backendChecks` entry is actually asserted.** A check the spec merely polls for, or reads
  and discards, is not asserted.
- Nothing the spec does that matters is **missing** from the annotation.
- The `@flow` tag is present. Without it the test never reaches the catalog, whatever the annotation
  says.
- `id` matches `<AREA>-E2E-<nnn>`, is unique across the suite, and `area` equals the `flows/<area>/`
  directory the file lives in.
- The test title **starts with the id** (`"OBS-E2E-001: …"`), because quarantine matches on a
  substring of the composed title.
- `userGoal` names a user's goal, not a mechanism. "A developer sends a trace and inspects it" is a
  goal; "exercise the span list endpoint" is not.

## The customer's journey

Every new test, and every existing test whose body the diff touches, follows the journey rule in
`writing-e2e-flows` ("The journey rule"): in through the sign-in page, then clicks and typing. Run,
from the repository root:

```
node e2e/scripts/journey-check.mjs --base origin/<base>
```

- A `FOUND` line is a finding: a `page.goto` other than the sign-in page, script in the page, a faked
  request, an injected session (the test's fixtures, `addCookies`, `storageState`, a `storageState`
  fixture or `test.use` value), or a browser test
  that never signs in through the page.
- An `allowed` line carries a `// journey: <reason>`. Read each one: it must be one of the skill's
  three exceptions, and a link the flow follows must come from where the customer gets it, not be
  built in the spec.
- The check reads every added or changed file under `e2e/flows/` and `e2e/lib/` (`.spec.ts` or not).
  A test is touched when the diff reaches its body, a hook, `test.use`, fixture or in-file function it
  runs with, or deletes or replaces a hook it ran with; for each it reads the hooks, the fixtures the
  test runs, the functions called or passed by name (also through `import * as`, default exports and
  `export *`), and the methods called (matched by name in the e2e files imported). A changed line
  outside a test is judged by its whole call; a changed path constant or import binding (new name or switched module) counts where it is used. It does not follow a value built at run
  time: open those helpers yourself, and treat a jump or injected session there as a finding.
- Methods never count as the sign-in. A test on `lib/fixtures` or a fixture built on it, or on a
  `scopeActors.openContext` context, is an injected session; a browserless test needs no sign-in.
- Exit 2 is an error, not a pass: the check did not read the change (or found no test in a spec).
- Tests the diff does not touch are not reviewed for this, and a changed `e2e/lib/` helper does not
  make the specs that import it touched.

## Assertions that can fail

An assertion that cannot fail is worse than no assertion, because it reads as coverage.

- **Exact sets, not substrings.** `toHaveText([alpha])` proves the filter excluded the other row;
  `toContainText` passes with the filter broken.
- **Anchored on a minted value** that exists nowhere else — a name or token this test generated —
  rather than on "the first row" or "the count".
- **Deltas** where a pre-existing row would satisfy the check: count before, act, require growth.
- **A state, not a count**, wherever failure has a state: poll for the terminal status so a row that
  arrived and failed is distinguishable from one that has not arrived.
- Every column a TrajectDB read names exists in `futureagi/tracer/services/trajectdb/schema` (or in the
  mirrored Postgres table). An unknown column reads as NULL without an error, so an assertion that
  expects `null`, an empty string or no rows can pass on a typing error.
- API-lane reads go through the same list endpoint the UI calls, and the response is typed against
  the one real envelope. **No `||` or `??` fallback chains on response fields**: read the serializer,
  or capture a live request, and code against what it actually returns.
- The flow does not assert on unfiltered eval graphs. That surface reads a table the stack's schema
  flag removes and is expected to fail locally and on the open build.
- **The PR body shows the flow failing.** The authoring skill's definition of done is a fallibility
  proof per `backendCheck`: the anchor perturbed on **one side only**, the run re-run, and the
  resulting failure quoted. Ask for it if it is absent, and check that what is quoted is a real
  assertion failure naming the minted value — not a timeout, and not a perturbation of a constant
  that feeds both the input and the assertion, which moves expected and actual together and leaves
  the run green. A green run and a passing catalog check say the spec is well-formed; only this says
  the assertion can fail. An author who says which of the runs they skipped, and why, has met the
  bar; silence about it has not.

## Waiting

- Waits on a store or an async job use the shared `POLL` budgets from `lib/state-probe.ts`, chosen by
  **what is being waited on** — collector writes, an eval task's own status, any mirrored `pg_` table,
  generic async work — not by which flow is being written. A literal timeout on one of _those_ waits
  is a finding: it means a budget was retuned for one flow instead of at its source.
- Browser waits are the exception, and they have their own convention: every `expect`, `toHaveURL`
  and `waitForResponse` passes `{ timeout: UI_READY }`, where `UI_READY` is a named per-spec constant
  (60 s in the observe flows). The number appearing once, at the constant's declaration, is correct;
  the finding is a bare literal at the call site, or a `UI_READY` whose value drifts from its
  siblings without a reason next to it.
- A flow whose chained budgets can outrun the per-test timeout raises its **own** ceiling with
  `test.setTimeout(...)`, never the project default. The value should be justified as the sum of the
  budgets it chains plus seeding and UI time; if the arithmetic is not stated next to the call, ask
  for it.

## Isolation

- Anything the spec creates is named uniquely per worker and per run — the minted `e2e-<flow>-…`
  shape — and the assertions anchor on that minted value.
- No spec deletes anything global or tears down another flow's data. Isolation comes from the
  per-worker organization plus unique names.
- A spec that tests the login or signup UI itself must **not** import the authenticated fixtures from
  `lib/fixtures`; it uses Playwright's base test, because the shared fixture arrives already signed
  in and would make the assertion vacuous.
- Seeded identifiers are attached with `testInfo.attach` so a CI failure is diagnosable from the
  report alone, without re-running anything.

## Locators

Role, label and text first. `data-testid` only where the semantics are genuinely ambiguous — grid
cells, chart toolbars, option lists — and a new `data-testid` in product code ships as **its own
small PR**, not bundled into the flow PR.

## The catalog

- `FLOWS.md` is generated by `yarn catalog` and is not committed. A diff that adds `e2e/FLOWS.md`
  is an error: it is gitignored, so someone forced it in.
- `yarn catalog:check` validates every annotation and fails when a flow id is not a quoted string
  literal or an area is not an `area:` literal, because `e2e-coverage` reads ids from spec text.

## Flake policy and quarantine

- **No retries beyond the config's one in CI.** `playwright.config.ts` retries a failed test once in
  CI, and the report job lists each test that passed on retry. A retry count in a spec or a
  command, or a change that hides that list, throws away the signal the flake carries.
- **No `test.only`**, and no `--grep-invert` on the command line: the config builds its exclusions
  from one function, and a command-line invert replaces the whole value, silently un-quarantining
  everything.
- Every quarantine entry carries `id`, `reason`, `owner`, `issue`, `added` and `expires`, with
  `expires` **within 45 days** of `added`. Quarantine is a countdown, not a parking space.
- A quarantine entry added in the same PR as the flow it disables needs an explanation in the body;
  shipping a flow already quarantined is shipping nothing.
- Removing a quarantine entry should come with evidence the flow now passes.

## Harness changes

A change under `e2e/lib/`, `e2e/stack/` or `bin/e2e` affects every flow. Check that the harness
self-tests under `e2e/harness/` still cover the primitive that changed, and that a new primitive
arrives with one. A flow that needed a harness extension should show that extension as its own
reviewable change, not hacked into the spec.
