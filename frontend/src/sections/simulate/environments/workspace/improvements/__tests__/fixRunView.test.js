import { describe, it, expect } from "vitest";

import { FIX_RUN_FIXTURES } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";

import {
  candidateGroups,
  candidateNumber,
  ceilingCards,
  checksLine,
  endingBroke,
  endingLabel,
  endingSentence,
  checkRunHref,
  endingSpent,
  fixName,
  formatCredits,
  formatWaitTime,
  ranVariations,
  headline,
  heldBackCountOf,
  heldToRows,
  identityLine,
  isShipped,
  listResult,
  noSafeHeadline,
  checkIcon,
  checkLabel,
  describeChecks,
  noSafeNumbers,
  originOf,
  outcomeLabel,
  queueBanner,
  rejectionChecks,
  shipLabel,
  STATE_LABEL,
  stageLabel,
  stageOf,
  stepRows,
  verdictCards,
  worksOnNewCases,
  resultSentence,
  checksSummary,
  winnerOf,
  measuredNotice,
} from "../fixRunView";

const byId = (id) => FIX_RUN_FIXTURES.find((f) => f.id === id);

describe("labels and identity", () => {
  it("calls a passing trial a finalist while live and Passed, not picked once finished", () => {
    expect(outcomeLabel("finalist", true)).toBe("Finalist");
    expect(outcomeLabel("finalist", false)).toBe("Passed, not picked");
    expect(outcomeLabel("winner", true)).toBe("Winner");
  });

  it("names the fix and its agent × environment, dropping unknown parts", () => {
    expect(fixName(byId("fix-ready-archive"))).toBe("Epoch 10");
    // The environment's name is the breadcrumb, not repeated here.
    expect(identityLine(byId("fix-ready-github"))).toBe(
      "agent v8 · main @ 0487e25 × environment v1",
    );
    expect(identityLine(byId("fix-ready-archive"))).toBe(
      "agent v8 × environment v1",
    );
    expect(fixName(byId("fix-unknown-identity"))).toBe("Epoch");
    expect(identityLine(byId("fix-unknown-identity"))).toBe("agent v8");
  });

  it("names where an epoch came from, in words, never by the issue's id", () => {
    const run = byId("fix-ready-archive");
    const issue = {
      job_id: "j",
      cluster_id: "S-1A2B",
      project_id: "p",
      title: "Refund quoted twice",
    };
    expect(originOf({ ...run, from_issue: true, issue })).toEqual({
      kind: "issue",
      label: "From issue: Refund quoted twice",
    });
    // An issue with no title yet still links, in words.
    for (const title of [null, "", "  "]) {
      expect(
        originOf({ ...run, from_issue: true, issue: { ...issue, title } }),
      ).toEqual({ kind: "issue", label: "From an issue" });
    }
    expect(originOf({ ...run, from_issue: true, issue: null })).toEqual({
      kind: null,
      label: "From a deleted issue",
    });
    expect(originOf({ ...run, from_issue: false })).toEqual({
      kind: "run",
      label: "From run: Run 1",
    });
    expect(
      originOf({ ...run, from_issue: false, source_run_id: null }),
    ).toEqual({ kind: null, label: "From a deleted run" });
  });

  it("is shipped when the winner's version is the environment default", () => {
    const shipped = byId("fix-ready-shipped");
    expect(isShipped(shipped, winnerOf(shipped))).toBe(true);
    const open = byId("fix-ready-archive");
    expect(isShipped(open, winnerOf(open))).toBe(false);
  });
});

describe("headline", () => {
  it("is the server's words for the winner, never composed here", () => {
    expect(headline(byId("fix-ready-archive"))).toBe(
      "Held-back pass rate 17% → 83%. No must-pass scenario broke (1 moved within normal noise).",
    );
    expect(headline(byId("fix-ready-no-held"))).toBe(
      "Target pass rate 33% → 100%. No must-pass scenario broke.",
    );
    const fix = byId("fix-ready-archive");
    const winner = winnerOf(fix);
    winner.wording = { ...winner.wording, headline: "Said by the server." };
    expect(headline(fix)).toBe("Said by the server.");
  });

  it("reads the must-pass check and each candidate's change from the server", () => {
    const fix = byId("fix-ready-archive");
    const winner = winnerOf(fix);
    winner.wording = {
      ...winner.wording,
      must_pass: "The server's must-pass line.",
      changes: "The server's change line.",
    };
    const mustPass = describeChecks(
      winner.verdict.tiers,
      fix.request,
      winner.verdict,
      winner.wording,
    ).find((t) => t.name === "must-pass");
    expect(mustPass.detail).toBe("The server's must-pass line.");
    const [row] = candidateGroups(fix)[0].rows;
    expect(row).toMatchObject({
      changes: "The server's change line.",
      notes: winner.summary,
    });
  });

  // The list's read has no server wording; the page's headline is the server's.
  it("counts broken must-pass scenarios in the list, not the checks the verdict names", () => {
    const fix = structuredClone(byId("fix-ready-archive"));
    winnerOf(fix).verdict.must_pass_regressions = [
      "on-time-cancel: escalated",
      "on-time-cancel: polite",
    ];
    expect(listResult(fix).note).toBe("broke 1 must-pass");
  });

  it("says why every other ending ended and what to do next, never the engine's summary", () => {
    const stopped = byId("fix-stopped");
    expect(headline(stopped)).toBe(
      `You stopped this epoch after ${stopped.candidates.length} ${stopped.candidates.length === 1 ? "candidate" : "candidates"}. Nothing changed.`,
    );
    // Stopped before the first candidate: no "after 0 candidates".
    expect(headline({ ...stopped, candidates: [] })).toBe(
      "You stopped this epoch before any candidate ran. Nothing changed.",
    );
    const old = { ...byId("fix-no-improvement"), candidates: [] };
    // A no-safe fix whose trials hold no checks says so, not the engine's summary.
    expect(headline(old)).toBe(
      "No safe improvement: no candidate passed every check. Nothing changed.",
    );
    const ending = (state, failure) =>
      headline({
        ...byId("fix-failed"),
        state,
        failure,
        report: { summary: "engine text" },
      });
    expect(ending("not_reproduced")).toMatch(
      /^The chosen scenarios did not fail often enough/,
    );
    expect(ending("out_of_budget")).toMatch(
      /Run a new epoch with a larger budget\.$/,
    );
    expect(ending("out_of_time")).toMatch(
      /Run a new epoch with a longer time limit\.$/,
    );
    expect(
      headline({
        ...byId("fix-failed"),
        state: "out_of_time",
        continuable: true,
        report: { summary: "engine text" },
      }),
    ).toMatch(/Extend the time limit to continue this epoch/);
    expect(ending("failed", { code: "fix_deadline", message: "x" })).toMatch(
      /ran out of its time limit .* Run a new epoch with a longer time limit\.$/,
    );
    expect(
      ending("failed", {
        code: "fix_engine_died",
        message: "the engine exited 137",
      }),
    ).toBe(
      "This epoch stopped because of a problem on our side, not your agent. Nothing changed. Retry it.",
    );
    // Already retried once: no Retry button, so it does not say "Retry it".
    expect(
      headline({
        ...byId("fix-failed"),
        retryable: false,
        failure: { code: "fix_engine_died", message: "x" },
      }),
    ).toBe(
      "This epoch stopped because of a problem on our side, not your agent. Nothing changed. It was retried once already.",
    );
    // The retry itself, once it started: it was the one retry.
    const retry = {
      ...byId("fix-failed"),
      retryable: false,
      retried_from_id: "fix-earlier",
      failure: { code: "fix_engine_died", message: "x" },
    };
    expect(headline(retry)).toBe(
      "This epoch stopped because of a problem on our side, not your agent. Nothing changed. This epoch was the retry.",
    );
    // A retry that never started took no retry: another one did since.
    expect(
      headline({
        ...retry,
        started_at: null,
        failure: { code: "fix_queue_timeout", message: "x" },
      }),
    ).toBe(
      "Too many epochs were running, so this one could not start. Nothing changed. It was retried once already.",
    );
    // Without an issue or source run (no Run Epoch again button), keep the guidance.
    expect(
      headline({
        ...byId("fix-failed"),
        retryable: false,
        issue: null,
        source_run_id: null,
        failure: { code: "fix_engine_died", message: "x" },
      }),
    ).toBe(
      "This epoch stopped because of a problem on our side, not your agent. Nothing changed. It was retried once already. Run a new epoch from the run's Debug failures.",
    );
    for (const state of [
      "not_reproduced",
      "out_of_budget",
      "out_of_time",
      "stopped",
      "too_few_cases",
      "failed",
    ]) {
      expect(
        ending(state, { code: "fix_engine_failed", message: "x" }),
      ).not.toMatch(/engine text/);
    }
    expect(headline({ ...byId("fix-failed"), state: "too_few_cases" })).toBe(
      "The run had too few failing scenarios to fix. Pick more failing scenarios, or let the epoch write variations of them.",
    );
    const zeroVarMsg =
      "The run had 6 failing cases. The builder wrote no usable variations of them, and an epoch needs 12.";
    const tooFewMessage =
      "The run had 6 failing cases. The builder wrote 18 variations of them, and 3 failed on the current version: 9 failing cases, and an epoch needs 12.";
    expect(
      headline({
        ...byId("fix-failed"),
        state: "too_few_cases",
        failure: { code: "fix_variations_none", message: zeroVarMsg },
      }),
    ).toBe(zeroVarMsg);
    expect(
      headline({
        ...byId("fix-failed"),
        state: "too_few_cases",
        failure: { code: "fix_targets_too_few", message: tooFewMessage },
        check_runs: [{ label: "variations", state: "completed" }],
      }),
    ).toBe(tooFewMessage);
    for (const marker of [
      { failure: { code: "fix_variations_none", message: "" } },
      { check_runs: [{ label: "variations", state: "completed" }] },
      {
        request: {
          ...byId("fix-failed").request,
          variation_parents: { v1: "a" },
        },
      },
      {
        failure: {
          code: "fix_targets_too_few",
          message: "wrote 0 variations of them",
        },
      },
      {
        failure: {
          code: "fix_targets_too_few",
          message: "wrote 1 variation of them",
        },
      },
      {
        failure: {
          code: "fix_targets_too_few",
          message: "wrote no usable variations of them",
        },
      },
    ]) {
      const fixWithVariations = {
        ...byId("fix-failed"),
        failure: null,
        ...marker,
        state: "too_few_cases",
      };
      expect(ranVariations(fixWithVariations)).toBe(true);
      expect(headline(fixWithVariations)).not.toMatch(
        /let the epoch write variations/,
      );
    }
  });

  it("says in one sentence what stopped the trials of a no-safe fix", () => {
    // Both fixture trials were rejected at the target check.
    expect(headline(byId("fix-no-improvement"))).toBe(
      "No safe improvement: neither candidate improved the target scenarios.",
    );
    const atHeldBack = (attempt) => ({
      attempt,
      outcome: "rejected",
      verdict: {
        tiers: [
          { name: "target", status: "passed", detail: "62% vs 12%" },
          {
            name: "held-back",
            status: "failed",
            detail: "50% pass vs baseline 39% (p = 0.500)",
          },
        ],
        held_back_pass_rate: [0.39, 0.5],
      },
    });
    const real = {
      ...byId("fix-no-improvement"),
      candidates: [atHeldBack(1), atHeldBack(2)],
    };
    const said = headline(real);
    expect(said).toBe(
      "No safe improvement: both candidates improved the target scenarios but not the held-back scenarios.",
    );
    // No numbers, p-values, pipes or case keys in the headline itself.
    expect(said).not.toMatch(/\d|p =|\|/);
    // Each trial's result in plain words from its own numbers: never the engine's p-values.
    expect(noSafeNumbers(real)).toEqual({
      trials: [
        {
          attempt: 1,
          label: "Tests it never saw",
          detail:
            "39% → 50% on scenarios the epoch never saw, not a clear gain.",
        },
        {
          attempt: 2,
          label: "Tests it never saw",
          detail:
            "39% → 50% on scenarios the epoch never saw, not a clear gain.",
        },
      ],
    });
    const mixed = {
      ...real,
      candidates: [atHeldBack(1), byId("fix-no-improvement").candidates[1]],
    };
    expect(headline(mixed)).toBe(
      "No safe improvement: no candidate passed every check (Candidate 1 stopped at “Tests it never saw”, Candidate 2 at “Tests it practised on”).",
    );
  });

  it("leads a failed fix the user can unblock with the engine's reason, not the report's summary", () => {
    const fix = {
      ...byId("fix-failed"),
      report: { ending: "failed", summary: "The fix did not finish." },
      failure: {
        code: "engine_exited",
        message: "The engine stopped: the model provider refused the key.",
      },
    };
    expect(headline(fix)).toBe(
      "This epoch stopped on something only you can change: The engine stopped: the model provider refused the key.",
    );
  });

  it("treats sandbox launch and operator config failures as a problem on our side, not something only the user can change", () => {
    for (const [code, message] of [
      ["fix_sandbox_failed", "AGENT_FIX_E2B_TEMPLATE_REFERENCE is not set"],
      [
        "fix_sandbox_unavailable",
        "AGENT_FIX_E2B_TEMPLATE_REFERENCE is not set",
      ],
      ["public_base_url_missing", "HARNESS_PUBLIC_BASE_URL is required"],
      [
        "fix_verify_unavailable",
        "Verification could not be advanced after repeated errors.",
      ],
      [
        "fix_recheck_prepare_failed",
        "Could not prepare the saved change on the current agent version.",
      ],
    ]) {
      const text = headline({
        ...byId("fix-failed"),
        retryable: true,
        failure: { code, message },
      });
      expect(text).toBe(
        "This epoch stopped because of a problem on our side, not your agent. Nothing changed. Retry it.",
      );
      expect(text).not.toContain("something only you can change");
      expect(text).not.toContain("AGENT_FIX_E2B_TEMPLATE_REFERENCE");
    }

    // Verify-change workflow outage reads as our side, not the user's version.
    const verifyText = headline({
      ...byId("fix-failed"),
      request: {
        verify_change: {
          candidate_agent_version_id: "v-2",
          candidate_version_number: 2,
          number: 1,
        },
      },
      failure: {
        code: "fix_verify_unavailable",
        message: "Verification could not be advanced after repeated errors.",
      },
    });
    expect(verifyText).toBe(
      "This verification stopped because of a problem on our side, not your version. Nothing changed.",
    );

    // Outside coding-agent attempt with sandbox launch failure reads as our side.
    const attemptText = headline({
      ...byId("fix-failed"),
      request: { outside_candidate: { number: 1 } },
      failure: {
        code: "fix_sandbox_failed",
        message: "AGENT_FIX_E2B_TEMPLATE_REFERENCE is not set",
      },
    });
    expect(attemptText).toMatch(
      /^This attempt stopped because of a problem on our side, not your change\. Nothing changed\./,
    );
    expect(attemptText).not.toContain("AGENT_FIX_E2B_TEMPLATE_REFERENCE");
  });
});

describe("verdict", () => {
  it("shows tests it never saw, tests it practised on and works on new cases", () => {
    const cards = verdictCards(byId("fix-ready-archive"));
    expect(cards.map((c) => c.id)).toEqual(["held", "target", "new-cases"]);
    expect(cards[0]).toMatchObject({
      label: "Tests it never saw",
      from: 17,
      to: 83,
      delta: 66,
    });
    expect(cards[1]).toMatchObject({
      label: "Tests it practised on",
      from: 33,
      to: 100,
      delta: 67,
    });
    expect(cards[2]).toMatchObject({
      label: "Works on new cases?",
      value: "No",
      ok: false,
    });
  });

  it("answers works on new cases: yes unless the practised tests did better", () => {
    const withRates = (target, held) => {
      const fix = structuredClone(byId("fix-ready-archive"));
      const winner = fix.candidates.find((c) => c.outcome === "winner");
      winner.verdict.target_pass_rate = target;
      winner.verdict.held_back_pass_rate = held;
      return worksOnNewCases(fix);
    };
    expect(withRates([0.3, 0.71], [0.2, 0.8])).toEqual({
      value: "Yes",
      ok: true,
      note: "Unseen tests did 9 pts better than practised ones.",
    });
    expect(withRates([0.3, 0.8], [0.2, 0.8])).toMatchObject({
      value: "Yes",
      note: "Unseen and practised tests did the same.",
    });
    expect(withRates([0.3, 0.9], [0.2, 0.8])).toEqual({
      value: "No",
      ok: false,
      note: "Practised tests did 10 pts better: it may not work on new cases.",
    });
    // A drop on the tests it never saw reads as a negative change.
    const fix = structuredClone(byId("fix-ready-archive"));
    fix.candidates.find(
      (c) => c.outcome === "winner",
    ).verdict.held_back_pass_rate = [0.6, 0.4];
    expect(verdictCards(fix)[0].delta).toBe(-20);
  });

  it("shows only the practised-on card when nothing was held back", () => {
    const cards = verdictCards(byId("fix-ready-no-held"));
    expect(cards.map((c) => c.id)).toEqual(["target"]);
    expect(worksOnNewCases(byId("fix-ready-no-held"))).toBeNull();
  });

  it("says the result in one plain line: better or worse, and what must-pass did", () => {
    const fix = structuredClone(byId("fix-ready-archive"));
    expect(resultSentence(fix)).toBe(
      "Better on tests it never saw. No must-pass test broke.",
    );
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.verdict.held_back_pass_rate = [0.6, 0.4];
    winner.wording = { ...winner.wording, must_pass_broken: 2 };
    expect(resultSentence(fix)).toBe(
      "Worse on tests it never saw. 2 must-pass tests broke.",
    );
    // With nothing held back, the line reads off the tests it practised on.
    expect(resultSentence(byId("fix-ready-no-held"))).toMatch(
      / on tests it practised on\. /,
    );
    // Not ready: no line of its own; the strip keeps the ending's words.
    expect(resultSentence(byId("fix-no-improvement"))).toBeNull();
  });

  it("counts passed checks and leaves skipped ones out", () => {
    const fix = byId("fix-ready-archive");
    expect(checksLine(winnerOf(fix).verdict.tiers)).toBe(
      "Checks · 5 of 5 passed",
    );
    const rejected = fix.candidates.find((c) => c.outcome === "rejected");
    expect(checksLine(rejected.verdict.tiers)).toBe("Checks · 1 of 2 passed");
  });

  it("says how many checks could not be measured on a verdict that failed none", () => {
    const tiers = [
      { name: "repeats", status: "passed" },
      { name: "ceilings", status: "skipped" },
      { name: "model-lock", status: "skipped" },
    ];
    expect(checksLine(tiers)).toBe("Checks · 1 of 1 passed · 2 unknown");
    // The strip's footer shows the same count after its own Checks label.
    expect(checksSummary(tiers)).toBe("1 of 1 passed · 2 unknown");
    // After a failed check the rest were not run, not unverified.
    expect(
      checksLine([{ name: "target", status: "failed" }, ...tiers.slice(1)]),
    ).toBe("Checks · 0 of 1 passed");
  });

  it("names each check in words, never by the engine's id", () => {
    const names = [
      "static",
      "target",
      "held-back",
      "must-pass",
      "repeats",
      "ceilings",
      "model-lock",
    ];
    expect(names.map((n) => checkLabel(n))).toEqual([
      "Change is valid",
      "Tests it practised on",
      "Tests it never saw",
      "Must-pass scenarios",
      "Holds over repeats",
      "Latency and cost",
      "Model unchanged",
    ]);
    expect(
      checkLabel("model-lock", { allowed_models: ["model-a", "model-b"] }),
    ).toBe("Approved models");
    // A check this page does not know yet is still said in words.
    expect(checkLabel("new-check_kind")).toBe("New check kind");
  });

  it("gives a check that could not measure its own icon, apart from one not run", () => {
    const unmeasured = checkIcon({ status: "skipped" });
    const notRun = checkIcon({ status: "skipped", notRun: true });
    expect(unmeasured).not.toBe(notRun);
    expect([unmeasured, notRun]).not.toContain(checkIcon({ status: "passed" }));
  });

  it("says which earlier check stopped a check that was not run", () => {
    const tiers = [
      { name: "repeats", status: "passed" },
      { name: "ceilings", status: "skipped" },
      { name: "model-lock", status: "failed" },
    ];
    // Skipped before any failure: it ran and could not measure.
    expect(describeChecks(tiers).map((t) => t.notRun)).toEqual([
      false,
      false,
      false,
    ]);
    expect(
      describeChecks([
        { name: "held-back", status: "failed" },
        ...tiers.slice(1),
      ]).map((t) => [t.label, t.notRun, t.notRunBecause]),
    ).toEqual([
      ["Tests it never saw", false, undefined],
      ["Latency and cost", true, "Tests it never saw"],
      ["Model unchanged", false, undefined],
    ]);
  });

  it("shows the numbers a ceiling was decided on, within or over", () => {
    const tiers = [
      {
        name: "ceilings",
        status: "failed",
        parts: [
          { name: "reply latency", status: "passed", detail: "within" },
          { name: "agent cost", status: "failed", detail: "over" },
        ],
        latency: {
          baseline: 13.22,
          candidate: 10.87,
          allowed: 16.53,
          limit: null,
        },
        cost: {
          baseline: 0.0096,
          candidate: 0.012,
          allowed: 0.0144,
          limit: 0.005,
        },
      },
    ];

    expect(
      describeChecks(tiers, { meters_agent_cost: true })[0].parts.map(
        (p) => p.detail,
      ),
    ).toEqual([
      "Within the limit: 10.87 s against 13.22 s on the current version, allowed up to 16.53 s.",
      "Over the limit: $0.012 against $0.0096 on the current version, allowed up to $0.0144, limit $0.005.",
    ]);
  });

  it("says a ceiling it could not measure is unknown, and why for an untraced agent", () => {
    const ceilings = (cost) => [
      {
        name: "ceilings",
        status: "skipped",
        parts: [
          { name: "reply latency", status: "passed", detail: "within" },
          cost,
        ],
      },
    ];
    const unmeasured = {
      name: "agent cost",
      status: "skipped",
      detail:
        "median agent cost per conversation not verified: the agent's model calls are not traced",
    };
    const parts = (request, cost = unmeasured) =>
      describeChecks(ceilings(cost), request)[0].parts.map((p) => [
        p.label,
        p.unknown,
        p.detail,
      ]);

    // Never traced: the cost is unknown and the line says the agent isn't traced.
    expect(parts({ meters_agent_cost: false })).toEqual([
      ["Latency", undefined, "Within the limit."],
      [
        "Cost per run",
        "Cost unknown",
        "This agent's model calls weren't measured. Epoch measures calls made through the OpenAI or Anthropic Python SDK on its own. For other agents, add traceAI tracing.",
      ],
    ]);
    // Traced, but this cost did not come through: why, and what makes it known.
    expect(parts({ meters_agent_cost: true })[1]).toEqual([
      "Cost per run",
      "Cost unknown",
      "Some conversations returned no model-call record. Run again to measure them.",
    ]);
    // A reply time the conversations did not carry is unknown too.
    expect(
      describeChecks(
        [
          {
            name: "ceilings",
            status: "skipped",
            parts: [{ name: "reply latency", status: "skipped", detail: "x" }],
          },
        ],
        { meters_agent_cost: true },
      )[0].parts[0].unknown,
    ).toBe("Latency unknown");
  });

  it("calls a check after a failed must-pass unknown when it ran, not run only when the engine skipped it", () => {
    const tiers = [
      { name: "must-pass", status: "failed", detail: "1 down" },
      { name: "repeats", status: "passed", detail: "held" },
      {
        name: "ceilings",
        status: "skipped",
        detail: "median agent cost per conversation unknown: x",
      },
      {
        name: "model-lock",
        status: "skipped",
        detail: "not run: an earlier tier failed",
      },
    ];
    const [, , ceilings, lock] = describeChecks(tiers);
    expect([ceilings.notRun, ceilings.unknown]).toEqual([false, "Unknown"]);
    expect([lock.notRun, lock.notRunBecause]).toEqual([
      true,
      "Must-pass scenarios",
    ]);
  });

  it("puts the check that rejected a trial first and keeps the rest in order", () => {
    const tiers = [
      { name: "static", status: "passed" },
      { name: "target", status: "passed" },
      { name: "held-back", status: "failed" },
      { name: "must-pass", status: "skipped" },
      { name: "ceilings", status: "skipped" },
    ];
    expect(rejectionChecks(tiers).map((t) => [t.name, t.notRun])).toEqual([
      ["held-back", false],
      ["static", false],
      ["target", false],
      ["must-pass", true],
      ["ceilings", true],
    ]);
    // A verdict that failed nothing keeps its order.
    expect(rejectionChecks(tiers.slice(0, 2)).map((t) => t.name)).toEqual([
      "static",
      "target",
    ]);
  });
});

describe("step rows", () => {
  it("marks the current stage and fills its lines", () => {
    const rows = stepRows(byId("fix-search"));
    expect(rows.map((r) => [r.id, r.label, r.state])).toEqual([
      ["reproduce", "Reproducing", "done"],
      ["diagnose", "Diagnosing", "done"],
      ["search", "Proposing", "now"],
      ["verify", "Checking", "todo"],
    ]);
    expect(rows[0].lines).toEqual([
      "Starts from Run 1 on v8",
      "The current version varied by 17 pts between repeats.",
    ]);
    // The diagnosis leads its own stage, never the search's.
    expect(rows[1].lines).toEqual([
      "Starts from its diagnosis: The instructions never ask the agent to escalate cancellations.",
    ]);
    expect(rows[2].lines).toEqual([
      "2 of up to 4 candidates · best so far 67% on 6 target scenarios",
    ]);
    expect(rows[3].lines).toEqual([
      "Checks the best candidate on 2 held-back scenarios it never saw and 9 must-pass scenarios, including the 1 you marked must-pass",
    ]);
  });

  it("counts must-pass scenarios alone when none were protected or held back", () => {
    const fix = byId("fix-search");
    const rows = stepRows({ ...fix, plan: { ...fix.plan, protected: 0 } });
    expect(rows[3].lines).toEqual([
      "Checks the best candidate on 2 held-back scenarios it never saw and 9 must-pass scenarios",
    ]);
    const none = stepRows({
      ...fix,
      plan: { ...fix.plan, protected: 0, held_back: 0 },
    });
    expect(none[3].lines).toEqual([
      "Checks the best candidate on 9 must-pass scenarios",
    ]);
  });

  it("omits counts that have not arrived, and says what Checking does before its plan", () => {
    const rows = stepRows(byId("fix-unknown-identity"));
    expect(rows[0].lines).toEqual([]);
    expect(rows[3].lines).toEqual([
      "Checks the best candidate on scenarios it never saw and on the must-pass scenarios",
    ]);
    // Proposing, running with no plan yet, says what it does, without counts.
    const proposing = stepRows({
      ...byId("fix-unknown-identity"),
      diagnosis: { causes: [] },
    });
    expect(proposing[2]).toMatchObject({
      id: "search",
      state: "now",
      lines: [
        "Tries changes one at a time; stops early once candidates stop beating the best",
      ],
    });
    // A queued epoch has no plan yet either: its Checking row is never blank.
    const queued = stepRows(byId("fix-queued"));
    expect(queued.find((r) => r.id === "verify").lines).toEqual([
      "Checks the best candidate on scenarios it never saw and on the must-pass scenarios",
    ]);
  });

  it("says a ceilings rejection in the group heading's words", () => {
    const fix = structuredClone(byId("fix-no-improvement"));
    fix.candidates = [fix.candidates[0]];
    fix.candidates[0].verdict.tiers = [
      { name: "static", status: "passed", detail: "" },
      { name: "ceilings", status: "failed", detail: "" },
    ];
    expect(headline(fix)).toBe(
      "No safe improvement: the only candidate went over the reply-time or cost limit.",
    );
    expect(candidateGroups(fix).map((g) => g.label)).toEqual([
      "Went over the reply-time or cost limit",
    ]);
  });

  it("is diagnosing until the diagnosis or a candidate arrives, then proposing", () => {
    const fix = byId("fix-unknown-identity");
    expect(fix.diagnosis).toBeNull();
    expect(stageOf(fix)).toBe("diagnose");
    expect(stageLabel(fix)).toBe("Diagnosing");
    const diagnosing = stepRows(fix);
    expect(diagnosing.map((r) => r.state)).toEqual([
      "done",
      "now",
      "todo",
      "todo",
    ]);
    expect(diagnosing[1].lines).toEqual([
      "Reads the failures to find what to change",
    ]);
    expect(diagnosing[2].lines).toEqual([
      "Tries changes one at a time; stops early once candidates stop beating the best",
    ]);

    // A diagnosis that named no cause has still run.
    const empty = { ...fix, diagnosis: { causes: [] } };
    expect(stageOf(empty)).toBe("search");
    expect(stepRows(empty)[1]).toMatchObject({
      state: "done",
      lines: [
        "Named no single cause, so the candidates start from the failures",
      ],
    });

    // The report's diagnosis is optional: a candidate means it has moved on,
    // and the finished stage says none was recorded.
    const proposing = {
      ...fix,
      candidates: byId("fix-search").candidates.slice(0, 1),
    };
    expect(stageOf(proposing)).toBe("search");
    expect(stageLabel(proposing)).toBe("Proposing");
    expect(stepRows(proposing)[1]).toMatchObject({
      state: "done",
      lines: [
        "No diagnosis was recorded, so the candidates start from the failures",
      ],
    });
    // The issue job's summary carries no diagnosis: it reads as the search.
    expect(stageOf({ ...fix, summary: true })).toBe("search");
    // An engine that skipped its diagnosis names its next stage: no diagnosis
    // and no candidate yet still reads as the search, never Diagnosing.
    const skipped = { ...fix, stage: "Propose · attempt 1" };
    expect(stageOf(skipped)).toBe("search");
    expect(stageLabel(skipped)).toBe("Proposing");
    expect(stepRows(skipped).map((r) => r.state)).toEqual([
      "done",
      "done",
      "now",
      "todo",
    ]);
  });

  it("lists every cause the diagnosis found", () => {
    const rows = stepRows({
      ...byId("fix-search"),
      diagnosis: {
        causes: [
          "the instructions never ask it to escalate",
          "it replies before it looks the order up",
        ],
      },
    });
    expect(rows[1].lines).toEqual([
      "Starts from its diagnosis: The instructions never ask it to escalate.",
      "It replies before it looks the order up.",
    ]);
  });

  it("reads Queued in Reproducing's place, and Stopping on the stage it interrupts", () => {
    const queued = stepRows(byId("fix-queued"));
    expect(queued[0]).toMatchObject({
      id: "reproduce",
      label: "Queued",
      state: "now",
    });
    // An epoch that writes variations first is queued on that stage.
    const variations = stepRows({
      ...byId("fix-queued"),
      step: "variations",
      request: {
        ...byId("fix-queued").request,
        variations_pending: true,
        variation_parents: {},
      },
    });
    expect(variations.slice(0, 2).map((r) => [r.id, r.label])).toEqual([
      ["variations", "Queued"],
      ["reproduce", "Reproducing"],
    ]);
    const stopping = stepRows(byId("fix-stopping"));
    expect(stopping.map((r) => [r.id, r.label])).toEqual([
      ["reproduce", "Reproducing"],
      ["diagnose", "Diagnosing"],
      ["search", "Stopping"],
      ["verify", "Checking"],
    ]);
  });

  it("names each stage for the header", () => {
    expect(stageLabel(byId("fix-reproduce"))).toBe("Reproducing");
    expect(stageLabel(byId("fix-search"))).toBe("Proposing");
    expect(stageLabel(byId("fix-verify"))).toBe("Checking");
  });

  it("starts with writing variations when the run had too few failing cases", () => {
    const fix = byId("fix-search");
    const pending = {
      ...fix,
      step: "variations",
      plan: null,
      request: {
        ...fix.request,
        target_scenario_keys: ["a", "b", "c", "d"],
        variations_pending: true,
        variation_parents: {},
      },
    };
    const rows = stepRows(pending);
    expect(rows.map((r) => [r.id, r.label, r.state])).toEqual([
      ["variations", "Writing variations", "now"],
      ["reproduce", "Reproducing", "todo"],
      ["diagnose", "Diagnosing", "todo"],
      ["search", "Proposing", "todo"],
      ["verify", "Checking", "todo"],
    ]);
    expect(rows[0].lines).toEqual([
      "Writes variations of the 4 failing cases, then keeps those the current version also fails",
    ]);

    const settled = stepRows({
      ...fix,
      request: {
        ...pending.request,
        target_scenario_keys: ["a", "b", "c", "d", "a-v1", "b-v2"],
        variations_pending: false,
        variation_parents: { "a-v1": "a", "b-v2": "b" },
      },
    });
    expect(settled.map((r) => [r.id, r.state]).slice(0, 4)).toEqual([
      ["variations", "done"],
      ["reproduce", "done"],
      ["diagnose", "done"],
      ["search", "now"],
    ]);
    expect(settled[0].lines).toEqual([
      "Kept 2 variations the current version failed: 6 failing cases",
    ]);

    const writingRows = stepRows({
      ...pending,
      variations_progress: {
        phase: "writing",
        target_count: 18,
        submitted_count: 7,
        written_count: 0,
        checked_count: 0,
        check_total: 0,
        elapsed_seconds: 185,
      },
    });
    expect(writingRows[0].lines).toEqual([
      "Writing variations · 7 of 18 drafted",
      "3 min elapsed",
    ]);
    const writingEarly = stepRows({
      ...pending,
      variations_progress: {
        phase: "writing",
        target_count: 18,
        submitted_count: 0,
        written_count: 0,
        checked_count: 0,
        check_total: 0,
        elapsed_seconds: 25,
      },
    });
    expect(writingEarly[0].lines).toEqual([
      "Writing variations · 0 of 18 drafted",
      "under 1 min elapsed",
    ]);
    const writingRetried = stepRows({
      ...pending,
      variations_progress: {
        phase: "writing",
        target_count: 18,
        submitted_count: 19,
        written_count: 0,
        checked_count: 0,
        check_total: 0,
        elapsed_seconds: 240,
      },
    });
    expect(writingRetried[0].lines).toEqual([
      "Writing variations · 18 of 18 drafted",
      "4 min elapsed",
    ]);

    const checkingRows = stepRows({
      ...pending,
      agent: { ...fix.agent, version_number: 4 },
      variations_progress: {
        phase: "checking",
        target_count: 18,
        submitted_count: 0,
        written_count: 16,
        checked_count: 9,
        check_total: 22,
        elapsed_seconds: 300,
      },
    });
    expect(checkingRows[0].lines).toEqual([
      "Checking 9 of 22 scenarios on v4",
      "Wrote 16 variations · 5 min elapsed",
    ]);
    expect(
      checkRunHref(
        {
          environment_id: "env-1",
          check_runs: [
            { label: "variations", run_id: "rt-v", test_execution_id: "te-v" },
          ],
        },
        "variations",
      ),
    ).toBe("/dashboard/simulate/environments/env-1/runs/rt-v/te-v");
    expect(
      checkRunHref({ environment_id: "env-1", check_runs: [] }, "variations"),
    ).toBeNull();
  });

  it("names the ending of a fix with too few failing cases", () => {
    expect(STATE_LABEL.too_few_cases).toBe("Too few failing scenarios");
    expect(STATE_LABEL.out_of_time).toBe("Stopped at time limit");
  });

  it("marks every step done once the fix is done", () => {
    expect(
      stepRows(byId("fix-ready-archive")).every((r) => r.state === "done"),
    ).toBe(true);
  });
});

describe("held to", () => {
  it("lists the limits the search is held to, with locked files when there are some", () => {
    const value = (fix, label) =>
      heldToRows(fix).find((r) => r.label === label)?.value;
    const archive = byId("fix-ready-archive");
    expect(value(archive, "Allowed changes")).toBe("Instructions");
    expect(value(archive, "Time cap")).toBe("2 h 30 min");
    expect(value(archive, "Budget")).toBe("1,500 credits");
    expect(value(archive, "Must-pass cases")).toBe("1 must-pass");
    expect(value(archive, "Locked files")).toBeUndefined();
    const github = byId("fix-ready-github");
    expect(value(github, "Allowed changes")).toBe("Instructions, Code");
    expect(value(github, "Locked files")).toBe("spec.json");
  });

  it("shows the spend against the budget only while the fix is live", () => {
    const rows = heldToRows(byId("fix-search"));
    const budget = rows.findIndex((r) => r.label === "Budget");
    expect(rows[budget + 1]).toEqual({
      label: "Spent",
      value: "412 of 1,500 credits",
    });
    expect(
      heldToRows(byId("fix-ready-archive")).some((r) => r.label === "Spent"),
    ).toBe(false);
  });

  const valueOf = (request, label) =>
    heldToRows({
      ...byId("fix-search"),
      request: { ...byId("fix-search").request, ...request },
    }).find((r) => r.label === label)?.value;

  it("shows every model the fix allows and the ceilings it was set to", () => {
    const traced = {
      allowed_models: ["vertex_ai/gemini-3.8-flash", "openai/gpt-6-luna"],
      observes_models: true,
      meters_agent_cost: true,
      reply_latency_margin_pct: 40,
      cost_margin_pct: 10,
      cost_limit_usd: 0.02,
    };
    expect(valueOf(traced, "Models")).toBe(
      "vertex_ai/gemini-3.8-flash, openai/gpt-6-luna",
    );
    expect(valueOf(traced, "Reply time")).toBe("+40%");
    expect(valueOf(traced, "Agent's cost")).toBe(
      "+10% · at most $0.02 a conversation",
    );
    expect(valueOf(traced, "Model")).toBeUndefined();
  });

  it("says the lock and the cost limit can't be measured for an untraced agent", () => {
    const untraced = {
      allowed_models: [],
      observes_models: false,
      meters_agent_cost: false,
      reply_latency_margin_pct: 25,
      cost_margin_pct: 25,
      cost_limit_usd: null,
    };
    expect(valueOf(untraced, "Models")).toBe(
      "unknown: this agent's model calls weren't measured. Add traceAI tracing to check them",
    );
    expect(valueOf(untraced, "Reply time")).toBe("+25%");
    expect(valueOf(untraced, "Agent's cost")).toBe(
      "+25% · unknown: this agent's model calls weren't measured. Add traceAI tracing to check them",
    );
  });

  it("still lists what a fix from before these limits is held to", () => {
    const rows = heldToRows(byId("fix-search"));
    expect(rows.find((r) => r.label === "Models")?.value).toBe(
      "unknown: this agent's model calls weren't measured. Add traceAI tracing to check them",
    );
    expect(rows.some((r) => r.label === "Model")).toBe(false);
    expect(rows.find((r) => r.label === "Must-pass")).toBeDefined();
  });
});

describe("measuredNotice", () => {
  it("shows only when the platform says it measured the agent's calls", () => {
    const fix = { request: { measured_automatically: true } };
    expect(measuredNotice(fix)).toBe(
      "Measured automatically: model, tokens and timing only. Prompts and replies are never recorded.",
    );
    expect(measuredNotice({ request: {} })).toBeNull();
    expect(
      measuredNotice({ request: { measured_automatically: false } }),
    ).toBeNull();
    expect(measuredNotice({})).toBeNull();
  });
});

describe("ceilingCards", () => {
  const withCeilings = (parts, numbers = {}) => {
    const fix = structuredClone(byId("fix-ready-archive"));
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.verdict.tiers.push({
      name: "ceilings",
      status: "passed",
      detail: "",
      parts,
      ...numbers,
    });
    return fix;
  };

  it("has no card without a ceilings check", () => {
    expect(ceilingCards(byId("fix-ready-archive"))).toEqual([]);
  });

  it("reads cost and reply time against the current version, or why it could not", () => {
    const fix = withCeilings(
      [
        { name: "reply latency", status: "passed", detail: "" },
        { name: "agent cost", status: "skipped", detail: "" },
      ],
      {
        latency: { baseline: 1, candidate: 1.1, allowed: 1.25, limit: null },
        cost: { baseline: null, candidate: null, allowed: null, limit: null },
      },
    );
    expect(ceilingCards(fix)).toEqual([
      {
        id: "cost",
        label: "Cost per run",
        value: "Not measured",
        note: "This agent's model calls weren't measured. Epoch measures calls made through the OpenAI or Anthropic Python SDK on its own. For other agents, add traceAI tracing.",
      },
      {
        id: "latency",
        label: "Latency",
        value: "+10%",
        note: "1.10 s against 1.00 s on the current version",
      },
    ]);
  });

  it("signs a drop, says within the limit without a baseline, and skips a part it lacks", () => {
    const cheaper = withCeilings(
      [{ name: "agent cost", status: "passed", detail: "" }],
      { cost: { baseline: 0.002, candidate: 0.0019 } },
    );
    expect(ceilingCards(cheaper)).toEqual([
      {
        id: "cost",
        label: "Cost per run",
        value: "−5%",
        note: "$0.0019 against $0.002 on the current version",
      },
    ]);
    const noBaseline = withCeilings(
      [{ name: "reply latency", status: "passed", detail: "" }],
      { latency: { baseline: null, candidate: 1.1 } },
    );
    expect(ceilingCards(noBaseline)).toEqual([
      {
        id: "latency",
        label: "Latency",
        value: "Within the limit",
        note: "against the current version",
      },
    ]);
  });

  it("reads a part that has not been decided as not checked, never within the limit", () => {
    const pending = withCeilings([
      { name: "reply latency", status: "pending", detail: "" },
    ]);
    expect(ceilingCards(pending)).toEqual([
      {
        id: "latency",
        label: "Latency",
        value: "Not checked yet",
        note: "the check has not run on this candidate",
      },
    ]);
  });
});

describe("candidateGroups", () => {
  const cand = (attempt, outcome, verdict) => ({
    id: `c${attempt}`,
    attempt,
    outcome,
    summary: `Change ${attempt}`,
    verdict,
  });
  const rejectedAt = (name, extra = {}) => ({
    target_pass_rate: [0.33, 0.33],
    held_back_pass_rate: null,
    must_pass_regressions: [],
    tiers: [
      { name: "static", status: "passed", detail: "" },
      { name, status: "failed", detail: "" },
    ],
    ...extra,
  });

  it("puts the winner first, then the ones not picked, then each check that rejected one", () => {
    const groups = candidateGroups(byId("fix-ready-archive"));
    expect(groups.map((g) => [g.id, g.label, g.open])).toEqual([
      ["winner", "Winner", true],
      ["finalist", "Passed, not picked", true],
      ["target", "Didn't improve the target scenarios", false],
    ]);
    expect(groups[0].rows).toEqual([
      expect.objectContaining({
        attempt: 3,
        target: { score: 100, delta: 67 },
        held: { score: 83, delta: 66 },
        result: "Winner",
      }),
    ]);
    expect(groups[2].rows[0]).toMatchObject({
      attempt: 1,
      target: { score: 0, delta: 0 },
      held: null,
      result: "Not a clear gain.",
      broke: false,
    });
  });

  it("heads each rejecting check's group in plain words, whatever the model lock is called", () => {
    const fix = {
      ...structuredClone(byId("fix-no-improvement")),
      request: {
        ...byId("fix-no-improvement").request,
        allowed_models: ["a", "b"],
      },
      candidates: [
        cand(1, "rejected", rejectedAt("repeats")),
        cand(2, "rejected", rejectedAt("ceilings")),
        cand(3, "rejected", rejectedAt("model-lock")),
      ],
    };
    expect(candidateGroups(fix).map((g) => g.label)).toEqual([
      "Didn't hold over repeat runs",
      "Went over the reply-time or cost limit",
      // The lock fails on what the change names too, so the heading claims no call.
      "Didn't keep to the approved models",
    ]);
    expect(
      noSafeHeadline({ ...fix, candidates: fix.candidates.slice(2) }),
    ).toBe(
      "No safe improvement: the only candidate didn't keep to the approved models.",
    );
  });

  it("orders the furthest check first, opens held back with no winner, and keeps every candidate", () => {
    const fix = {
      ...structuredClone(byId("fix-no-improvement")),
      candidates: [
        cand(
          1,
          "rejected",
          rejectedAt("held-back", {
            target_pass_rate: [0.33, 0.67],
            held_back_pass_rate: [0.17, 0.33],
          }),
        ),
        {
          ...cand(
            2,
            "rejected",
            // Two scenarios, one of them named for two of its checks.
            rejectedAt("must-pass", {
              must_pass_regressions: ["a: polite", "a: refunded", "b: polite"],
            }),
          ),
          wording: { must_pass: "2 must-pass scenarios broke." },
        },
        cand(3, "rejected", rejectedAt("sandbox-fit")),
        cand(4, "rejected", null),
        cand(5, "pending", null),
        cand(
          6,
          "rejected",
          rejectedAt("static", {
            tiers: [{ name: "static", status: "failed", detail: "" }],
          }),
        ),
        cand(7, "rejected", rejectedAt("target")),
        cand(
          8,
          "rejected",
          rejectedAt("target", { target_pass_rate: [0.33, 0.67] }),
        ),
      ],
    };
    const groups = candidateGroups(fix);
    expect(groups.map((g) => [g.id, g.label, g.open])).toEqual([
      ["must-pass", "Broke a must-pass scenario", true],
      ["held-back", "Didn't hold on the held-back scenarios", true],
      ["target", "Didn't improve the target scenarios", false],
      // A check without its own heading reads by its name.
      ["sandbox-fit", "Stopped at “Sandbox fit”", false],
      ["static", "The change wasn't valid", false],
      ["rejected", "Rejected", false],
      ["pending", "Did not run", false],
    ]);
    const byGroup = Object.fromEntries(groups.map((g) => [g.id, g.rows]));
    // The server's must-pass line, never one written here.
    expect(byGroup["must-pass"][0]).toMatchObject({
      result: "2 must-pass scenarios broke.",
      broke: true,
    });
    expect(byGroup["held-back"][0].result).toBe("Not a clear gain.");
    // High to low on target inside a group.
    expect(byGroup.target.map((r) => r.attempt)).toEqual([8, 7]);
    expect(byGroup.rejected[0]).toMatchObject({
      result: "",
      target: null,
    });
    expect(groups.flatMap((g) => g.rows)).toHaveLength(8);
  });
});

describe("ending", () => {
  it("badges the ending with the epoch and its status", () => {
    expect(endingLabel(byId("fix-stopped"))).toBe("Epoch 3 · Stopped");
    expect(endingLabel(byId("fix-no-improvement"))).toBe(
      "Epoch 6 · No safe improvement",
    );
  });

  it("says what it spent, and on what", () => {
    expect(endingSpent(byId("fix-stopped"))).toBe(
      "Spent 412 credits before it stopped.",
    );
    expect(endingSpent(byId("fix-out-of-budget"))).toBe(
      "Spent 1,500 credits before it stopped.",
    );
    expect(endingSpent(byId("fix-not-reproduced"))).toBe(
      "Spent 412 credits on this check.",
    );
    expect(endingSpent(byId("fix-no-improvement"))).toBe("Spent 412 credits.");
    expect(
      endingSpent({ ...byId("fix-stopped"), state: "too_few_cases" }),
    ).toBe("Spent 412 credits reproducing the failing scenarios.");
  });

  it("says nothing about spend for an epoch that never started or spent nothing", () => {
    expect(endingSpent({ ...byId("fix-failed"), started_at: null })).toBeNull();
    expect(
      endingSpent({ ...byId("fix-stopped"), spent_credits: 0 }),
    ).toBeNull();
  });

  it("drops the badge's words from a no-safe sentence, and keeps every other one", () => {
    expect(endingSentence(byId("fix-no-improvement"))).toBe(
      "Neither candidate improved the target scenarios.",
    );
    expect(endingSentence(byId("fix-stopped"))).toBe(
      headline(byId("fix-stopped")),
    );
  });

  it("is red only when a candidate broke a must-pass scenario", () => {
    const fix = structuredClone(byId("fix-no-improvement"));
    expect(endingBroke(fix)).toBe(false);
    fix.candidates[0].verdict.tiers = [
      { name: "static", status: "passed", detail: "" },
      { name: "must-pass", status: "failed", detail: "" },
    ];
    expect(endingBroke(fix)).toBe(true);
    expect(endingBroke(byId("fix-failed"))).toBe(false);
  });
});

describe("verify-change candidate grouping and verdict cards", () => {
  it("marks only the latest accepted attempt as Winner in a multi-winner verify chain", () => {
    const base = structuredClone(byId("fix-ready-archive"));
    const winner = base.candidates.find((c) => c.outcome === "winner");
    const fix = {
      ...base,
      request: {
        ...base.request,
        verify_change: { candidate_agent_version_id: "ver-3", number: 2 },
      },
      candidates: [
        { ...winner, id: "cand-1", attempt: 1, outcome: "winner" },
        { ...winner, id: "cand-2", attempt: 2, outcome: "winner" },
      ],
    };
    const groups = candidateGroups(fix);
    const byGroup = Object.fromEntries(groups.map((g) => [g.id, g.rows]));
    expect(byGroup.winner.map((r) => r.id)).toEqual(["cand-2"]);
    expect(byGroup.winner[0].result).toBe("Winner");
    expect(byGroup.finalist.map((r) => r.id)).toEqual(["cand-1"]);
    expect(byGroup.finalist[0].result).toBe("Passed, not picked");
  });

  it("shows both rate cards for a version check, with no works-on-new-cases answer", () => {
    const base = structuredClone(byId("fix-ready-archive"));
    const fix = {
      ...base,
      request: {
        ...base.request,
        verify_change: { candidate_agent_version_id: "ver-3", number: 1 },
      },
    };
    const cards = verdictCards(fix);
    expect(cards.map((c) => c.id)).toEqual(["held", "target"]);
    expect(cards[0].note).toBe("unseen tests on this version");
    expect(cards[1].note).toBe("the baseline's failing tests");
    expect(worksOnNewCases(fix)).toBeNull();
  });

  it("returns 0 from heldBackCountOf when request.held_back_scenario_keys is explicitly empty", () => {
    const base = structuredClone(byId("fix-ready-archive"));
    const fix = {
      ...base,
      plan: { ...base.plan, held_back: 4 },
      request: { ...base.request, held_back_scenario_keys: [] },
    };
    expect(heldBackCountOf(fix)).toBe(0);
  });
});

describe("queue banner helpers", () => {
  it("formats estimated wait times", () => {
    expect(formatWaitTime(null)).toBeNull();
    expect(formatWaitTime(-1)).toBeNull();
    expect(formatWaitTime(30)).toBe("Est. <1 min wait");
    expect(formatWaitTime(900)).toBe("Est. ~15 min wait");
  });

  it("builds queueBanner for queued runs and returns null otherwise", () => {
    expect(queueBanner(byId("fix-search"))).toBeNull();
    expect(
      queueBanner({
        ...byId("fix-queued"),
        queue: {
          position: 1,
          ahead: 0,
          reason: "platform_capacity",
          estimated_wait_seconds: 900,
        },
      }),
    ).toEqual({
      headline: "Next in line",
      subline:
        "Waiting for platform capacity. Your epoch starts automatically when a slot opens.",
      wait: "Est. ~15 min wait",
    });
    expect(
      queueBanner({
        ...byId("fix-queued"),
        queue: {
          position: 3,
          ahead: 2,
          reason: "org_limit",
          estimated_wait_seconds: null,
        },
      }),
    ).toEqual({
      headline: "Queued · #3 in line",
      subline: "Waiting for one of your running epochs to finish.",
      wait: null,
    });
  });
});

describe("formatCredits", () => {
  it("delegates to the shared run-credit formatter rules", () => {
    expect(formatCredits(null)).toBe("0 credits");
    expect(formatCredits(1)).toBe("1 credit");
    expect(formatCredits(4.5)).toBe("4.5 credits");
    expect(formatCredits(23.93)).toBe("24 credits");
    expect(formatCredits(278.08)).toBe("278 credits");
    expect(formatCredits(1234.5)).toBe("1,235 credits");
  });
});

describe("sequential candidate display numbers after sandbox relaunch", () => {
  const relaunchedCandidates = (withDisplayNumber) => {
    const attempts = [1, 102, 104];
    const base = structuredClone(byId("fix-ready-archive"));
    return base.candidates.map((c, idx) => ({
      ...c,
      id: `cand-${attempts[idx]}`,
      attempt: attempts[idx],
      ...(withDisplayNumber ? { display_number: idx + 1 } : {}),
    }));
  };

  it("prefers display_number and falls back to 1-based attempt order", () => {
    const withServer = relaunchedCandidates(true);
    expect(candidateNumber(withServer[1], [withServer[1]])).toBe(2);

    const withoutServer = relaunchedCandidates(false);
    expect(
      [withoutServer[2], withoutServer[0], withoutServer[1]].map((c) =>
        candidateNumber(c, withoutServer),
      ),
    ).toEqual([3, 1, 2]);
    expect(candidateNumber({ attempt: 102 })).toBe(102);
  });

  it.each([true, false])(
    "uses sequential display numbers across shipLabel, endingText, noSafeHeadline, noSafeNumbers, and candidateGroups (display_number=%s)",
    (withDisplayNumber) => {
      const candidates = relaunchedCandidates(withDisplayNumber);
      const readyFix = {
        ...structuredClone(byId("fix-ready-archive")),
        candidates,
      };
      expect(shipLabel(readyFix)).toBe("Ship Candidate 3");

      const groups = candidateGroups(readyFix);
      const rows = groups.flatMap((g) => g.rows);
      expect(rows.find((r) => r.id === "cand-104")).toMatchObject({
        attempt: 104,
        displayNumber: 3,
      });
      expect(rows.find((r) => r.id === "cand-102")).toMatchObject({
        attempt: 102,
        displayNumber: 2,
      });

      const budgetFix = {
        ...structuredClone(byId("fix-out-of-budget")),
        candidates: [candidates[0], { ...candidates[1], outcome: "finalist" }],
      };
      expect(headline(budgetFix)).toContain("Candidate 2 passed its screens");
      expect(headline(budgetFix)).not.toContain("Candidate 102");

      const noSafeFix = {
        ...structuredClone(byId("fix-no-improvement")),
        candidates: [
          {
            ...byId("fix-no-improvement").candidates[0],
            id: "r1",
            attempt: 1,
            ...(withDisplayNumber ? { display_number: 1 } : {}),
          },
          {
            ...byId("fix-no-improvement").candidates[1],
            id: "r2",
            attempt: 102,
            ...(withDisplayNumber ? { display_number: 2 } : {}),
            verdict: {
              ...byId("fix-no-improvement").candidates[1].verdict,
              tiers: [
                { name: "static", status: "passed", detail: "" },
                { name: "target", status: "passed", detail: "" },
                { name: "held-back", status: "failed", detail: "" },
              ],
            },
          },
          {
            ...byId("fix-no-improvement").candidates[1],
            id: "r3",
            attempt: 104,
            ...(withDisplayNumber ? { display_number: 3 } : {}),
          },
        ],
      };
      expect(noSafeHeadline(noSafeFix)).toBe(
        "No safe improvement: no candidate passed every check (Candidate 1 stopped at “Tests it practised on”, Candidate 2 at “Tests it never saw”, Candidate 3 at “Tests it practised on”).",
      );
      expect(noSafeNumbers(noSafeFix).trials.map((t) => t.attempt)).toEqual([
        1, 2, 3,
      ]);
    },
  );
});
