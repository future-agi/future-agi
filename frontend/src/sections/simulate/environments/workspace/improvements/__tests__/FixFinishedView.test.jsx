import { describe, it, expect, beforeEach, vi } from "vitest";
import {
  act,
  render as rtlRender,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";

import {
  fixtureFixRun,
  mustPassRefused,
  resetFixRunFixtures,
  updateFixtureFixRun,
} from "src/api/simulate-environments/__tests__/fixtures/fixRuns";

// The trials table reads theme.palette.data, so render with the app theme.
const appTheme = createTheme({ palette: palette("light") });
// eslint-disable-next-line react/prop-types
const AppTheme = ({ children }) => (
  <ThemeProvider theme={appTheme}>{children}</ThemeProvider>
);
const render = (ui, options) =>
  rtlRender(ui, { wrapper: AppTheme, ...options });

vi.mock("src/utils/axios", async (importOriginal) => {
  const { withFakeFixRunsApi } = await import(
    "src/api/simulate-environments/__tests__/fixtures/fixRunsApi"
  );
  return withFakeFixRunsApi(await importOriginal());
});

const navigate = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => navigate,
}));

// The real ship hook over the fake API unless a test makes it fail.
const hooks = vi.hoisted(() => ({ ship: null }));
vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useShipCandidate: (fix) => hooks.ship ?? actual.useShipCandidate(fix),
  };
});

// The launch form has its own tests; here it only shows which run and environment it opens on.
// It stays mounted and toggles `open` (so the drawer slides); closed, it shows nothing.
vi.mock("../LaunchFixDialog", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ open, envId, sourceRunId }) =>
    open && (
      <div
        data-testid="launch-fix-dialog"
        data-env={envId}
        data-source={sourceRunId}
      />
    ),
}));

const axios = (await import("src/utils/axios")).default;
// Mocked for every test in setupTests.js; a viewer case overrides it.
const { default: useSimulationAccess } = await import(
  "../../../hooks/useSimulationAccess"
);
const { headline, listResult } = await import("../fixRunView");
const { default: FixRunPage } = await import("../FixRunPage");
const { default: FixFinishedView, FinishedActions } = await import(
  "../FixFinishedView"
);
const { default: FixVerdict } = await import("../FixVerdict");
const { default: FixDecisionDrawer } = await import("../FixDecisionDrawer");
const { default: CandidatesTable } = await import("../CandidatesTable");
const { default: EpochEnding } = await import("../EpochEnding");
const { default: TrialChart } = await import("../TrialChart");

const fixOf = (id, extra = {}) => ({
  ...structuredClone(fixtureFixRun(id)),
  environment_id: "env-1",
  ...extra,
});

const wrap = (ui) => (
  <QueryClientProvider
    client={
      new QueryClient({
        defaultOptions: {
          queries: { retry: false },
          mutations: { retry: false },
        },
      })
    }
  >
    <SnackbarProvider>
      <MemoryRouter>{ui}</MemoryRouter>
    </SnackbarProvider>
  </QueryClientProvider>
);
const renderUi = (ui) => render(wrap(ui));
const renderPage = (fixId) => renderUi(<FixRunPage fixId={fixId} />);

const shipPosts = () =>
  axios.post.mock.calls.filter(([url]) =>
    /make-default|pull-request/.test(url),
  );

// The ship trigger says "Ship Candidate N"; inside the drawer, confirm says Open pull request or Make default.
async function confirmShip(user, confirmButton) {
  await user.click(
    await screen.findByRole("button", { name: /^Ship Candidate \d+$/ }),
  );
  const dialog = await screen.findByRole("dialog");
  return {
    dialog,
    confirm: within(dialog).getByRole("button", { name: confirmButton }),
  };
}

beforeEach(() => {
  resetFixRunFixtures();
  hooks.ship = null;
  navigate.mockReset();
  axios.post.mockClear();
});

describe("FixVerdict", () => {
  it("says it was proven on the targets only when nothing was held back", () => {
    renderUi(<FixVerdict fix={fixOf("fix-ready-no-held")} />);
    expect(screen.getByText("Proven on the targets only")).toBeInTheDocument();
    expect(screen.queryByTestId("verdict-card-held")).toBeNull();
    expect(screen.getByTestId("verdict-card-target")).toBeInTheDocument();
    expect(screen.queryByText(/new cases/)).toBeNull();
    expect(screen.queryByText("Limited validation")).toBeNull();
    expect(listResult(fixOf("fix-ready-no-held")).note).toMatch(
      /^Proven on the targets only · /,
    );
  });

  it("does not say proven on the targets only when cases were held back but have no rate", () => {
    renderUi(
      <FixVerdict
        fix={fixOf("fix-ready-no-held", {
          request: {
            ...fixOf("fix-ready-no-held").request,
            held_back_scenario_keys: ["a", "b", "c", "d"],
          },
        })}
      />,
    );
    expect(screen.queryByText("Proven on the targets only")).toBeNull();
    expect(screen.queryByText("Limited validation")).toBeNull();
  });

  it("shows the server's headline and caveats as written", async () => {
    const fix = fixOf("fix-ready-archive");
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.wording = {
      ...winner.wording,
      headline: "Held-back pass rate 17% → 83%. Said by the server.",
      caveats: [
        "Platform evals did not finish on this candidate, so their results are missing. Review it closely.",
        "A second caveat.",
      ],
    };
    renderUi(<FixVerdict fix={fix} />);
    // The line says the result plainly; the server's sentence reads on hover.
    const sentence = screen.getByTestId("verdict-sentence");
    expect(sentence).toHaveTextContent(
      "Better on tests it never saw. No must-pass test broke.",
    );
    await userEvent.setup().hover(sentence);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Held-back pass rate 17% → 83%. Said by the server.",
    );
    // Caveats show as a count on the checks line; their text under Show all.
    expect(screen.getByTestId("verdict-caveat-count")).toHaveTextContent(
      "2 notes",
    );
    act(() => {
      screen.getByRole("button", { name: "Show all" }).click();
    });
    const caveats = within(screen.getByTestId("verdict-caveats"));
    winner.wording.caveats.forEach((caveat) =>
      expect(caveats.getByText(caveat)).toBeInTheDocument(),
    );
  });

  it("shows no caveats when the server gives none", () => {
    const fix = fixOf("fix-ready-archive");
    fix.candidates.forEach((c) => {
      c.wording = { ...c.wording, caveats: [] };
    });
    renderUi(<FixVerdict fix={fix} />);
    expect(screen.queryByTestId("verdict-caveats")).toBeNull();
  });

  it("marks a check the fix could not measure as Unknown, with its own icon", () => {
    const fix = fixOf("fix-ready-archive");
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.verdict.tiers = [
      ...winner.verdict.tiers,
      {
        name: "model-lock",
        status: "skipped",
        detail: "static check only: no added line names a model",
      },
    ];
    renderUi(<FixDecisionDrawer fix={fix} open onClose={vi.fn()} />);

    expect(
      screen.getByText("Checks · 5 of 5 passed · 1 unknown"),
    ).toBeInTheDocument();
    const row = screen.getByText("Model unchanged").parentElement;
    expect(within(row).getByText("Unknown")).toBeInTheDocument();
    expect(row.getAttribute("data-check")).toBe("unmeasured");
    expect(screen.getAllByText("Unknown")).toHaveLength(1);
    expect(screen.queryByText("model-lock")).toBeNull();
  });

  const withCeilingParts = () => {
    const fix = fixOf("fix-ready-archive");
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.verdict.tiers = [
      ...winner.verdict.tiers.filter((t) => t.name !== "ceilings"),
      {
        name: "ceilings",
        status: "skipped",
        detail: "reply latency within; agent cost not verified",
        parts: [
          {
            name: "reply latency",
            status: "passed",
            detail: "median 1.1 s, baseline 1 s: within",
          },
          {
            name: "agent cost",
            status: "skipped",
            detail: "the agent's model calls are not traced",
          },
        ],
        latency: { baseline: 1, candidate: 1.1, allowed: 1.25, limit: null },
        cost: { baseline: null, candidate: null, allowed: null, limit: null },
      },
    ];
    return fix;
  };

  it("shows the winner's cost per run and latency as cards, and none without a ceilings check", async () => {
    const { unmount } = renderUi(<FixVerdict fix={withCeilingParts()} />);
    const latency = within(screen.getByTestId("verdict-card-latency"));
    expect(latency.getByText("Latency")).toBeInTheDocument();
    expect(latency.getByText("+10%")).toBeInTheDocument();
    // Two lines a card; what the number was decided on reads on hover.
    expect(
      latency.queryByText("1.10 s against 1.00 s on the current version"),
    ).toBeNull();
    await userEvent.setup().hover(screen.getByTestId("verdict-card-latency"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "1.10 s against 1.00 s on the current version",
    );
    const cost = within(screen.getByTestId("verdict-card-cost"));
    expect(cost.getByText("Cost per run")).toBeInTheDocument();
    expect(cost.getByText("Not measured")).toBeInTheDocument();
    // The old names are gone.
    expect(screen.queryByText(/Reply time|Cost \/ conversation/)).toBeNull();
    unmount();

    renderUi(<FixVerdict fix={fixOf("fix-ready-archive")} />);
    expect(screen.queryByTestId("verdict-card-latency")).toBeNull();
    expect(screen.queryByTestId("verdict-card-cost")).toBeNull();
    expect(screen.getByTestId("verdict-card-held")).toBeInTheDocument();
  });

  it("shows each ceiling's own status in the verdict's full list of checks", async () => {
    renderUi(<FixVerdict fix={withCeilingParts()} />);

    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Show all" }));

    const checks = within(screen.getByTestId("verdict-checks"));
    // The footer names them too; the expanded list's rows carry data-check.
    const rowOf = (label) =>
      checks
        .getAllByText(label)
        .find((el) => el.parentElement.hasAttribute("data-check"))
        .parentElement;
    const latency = rowOf("Latency");
    const cost = rowOf("Cost per run");
    expect(within(latency).queryByText("Latency unknown")).toBeNull();
    expect(
      within(latency).getByText(
        "Within the limit: 1.10 s against 1.00 s on the current version, allowed up to 1.25 s.",
      ),
    ).toBeInTheDocument();
    // An untraced agent's cost is unknown, said plainly, never "not verified".
    expect(within(cost).getByText("Cost unknown")).toBeInTheDocument();
    expect(
      within(cost).getByText(
        "This agent's model calls weren't measured. Epoch measures calls made through the OpenAI or Anthropic Python SDK on its own. For other agents, add traceAI tracing.",
      ),
    ).toBeInTheDocument();
  });

  it("shows each ceiling's own status in the decision drawer", () => {
    const fix = fixOf("fix-ready-archive");
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.verdict.tiers = [
      ...winner.verdict.tiers.filter((t) => t.name !== "ceilings"),
      {
        name: "ceilings",
        status: "skipped",
        detail: "reply latency within; agent cost not verified",
        parts: [
          {
            name: "reply latency",
            status: "passed",
            detail: "median 1.1 s, baseline 1 s: within",
          },
          {
            name: "agent cost",
            status: "skipped",
            detail: "the agent's model calls are not traced",
          },
        ],
        latency: { baseline: 1, candidate: 1.1, allowed: 1.25, limit: null },
        cost: { baseline: null, candidate: null, allowed: null, limit: null },
      },
    ];
    renderUi(<FixDecisionDrawer fix={fix} open onClose={vi.fn()} />);

    const latency = screen.getByText("Latency").parentElement;
    const cost = screen.getByText("Cost per run").parentElement;
    expect(within(latency).queryByText("Latency unknown")).toBeNull();
    expect(
      within(latency).getByText(
        "Within the limit: 1.10 s against 1.00 s on the current version, allowed up to 1.25 s.",
      ),
    ).toBeInTheDocument();
    expect(within(cost).getByText("Cost unknown")).toBeInTheDocument();
    // Only the tier reads Unknown; its unmeasured cost says Cost unknown and why.
    expect(screen.getAllByText("Unknown")).toHaveLength(1);
  });

  it("renders a verdict without tiers, here and in the decision drawer", () => {
    const fix = fixOf("fix-ready-archive");
    fix.candidates.forEach((c) => delete c.verdict.tiers);
    const { unmount } = renderUi(<FixVerdict fix={fix} />);
    expect(screen.getByTestId("verdict-sentence")).toHaveTextContent(
      "Better on tests it never saw.",
    );
    expect(screen.queryByText(/^Checks ·/)).toBeNull();
    unmount();
    renderUi(<FixDecisionDrawer fix={fix} open onClose={vi.fn()} />);
    expect(screen.getByText("How it was decided")).toBeInTheDocument();
  });

  it.each([
    [7, " — it takes 7 or more to tell."],
    [undefined, "."],
  ])("labels limited validation (minimum: %s)", async (minimum, end) => {
    const fix = fixOf("fix-ready-archive", {
      limited_validation: true,
      held_back_verified_min: minimum,
    });
    renderUi(<FixVerdict fix={fix} />);
    expect(screen.getByText("Limited validation")).toBeInTheDocument();
    expect(
      await screen.findByText(
        `Too few to tell · Fixed 1 of 2 failing scenarios it never saw${end}`,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Proven on the targets only")).toBeNull();
    expect(listResult(fix).note).toMatch(/^Limited validation · /);
  });

  it("shows a positive Verified badge when ready with enough held back, the count on hover", async () => {
    const fix = fixOf("fix-ready-archive", {
      limited_validation: false,
      request: {
        ...fixOf("fix-ready-archive").request,
        held_back_scenario_keys: ["h1", "h2", "h3", "h4"],
      },
    });
    renderUi(<FixVerdict fix={fix} />);
    expect(screen.getByTestId("verified-held-back-badge")).toHaveTextContent(
      /^Verified$/,
    );
    // What Verified means, with the count, reads on hover.
    await userEvent
      .setup()
      .hover(screen.getByTestId("verified-held-back-badge"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "run again on the 4 tests it never saw and the must-pass tests",
    );
    expect(screen.queryByText("Limited validation")).toBeNull();
  });

  it("hides the Verified badge when held-back count is below minimum or limited_validation is true", () => {
    const { unmount } = renderUi(
      <FixVerdict
        fix={fixOf("fix-ready-archive", {
          limited_validation: false,
          request: {
            ...fixOf("fix-ready-archive").request,
            held_back_scenario_keys: ["h1", "h2", "h3"],
          },
        })}
      />,
    );
    expect(screen.queryByTestId("verified-held-back-badge")).toBeNull();
    unmount();

    renderUi(
      <FixVerdict
        fix={fixOf("fix-ready-archive", {
          limited_validation: true,
          held_back_verified_min: 7,
          request: {
            ...fixOf("fix-ready-archive").request,
            held_back_scenario_keys: ["h1", "h2", "h3", "h4"],
          },
        })}
      />,
    );
    expect(screen.queryByTestId("verified-held-back-badge")).toBeNull();
    expect(screen.getByText("Limited validation")).toBeInTheDocument();
  });

  it("warns with each platform eval's rate pair, and says nothing when the field is absent", () => {
    const { unmount } = renderUi(
      <FixVerdict
        fix={fixOf("fix-ready-archive", {
          eval_warnings: [
            {
              name: "Politeness",
              pass_rate: 0.6,
              base_pass_rate: 0.85,
              trials: 6,
              base_trials: 6,
            },
            {
              name: "Tone",
              pass_rate: 0.5,
              base_pass_rate: 0.75,
              trials: 4,
              base_trials: 8,
            },
          ],
        })}
      />,
    );
    expect(screen.getByText("Politeness")).toBeInTheDocument();
    expect(screen.getByText("60% vs 85% · 6 trials vs 6")).toBeInTheDocument();
    expect(screen.getByText("50% vs 75% · 4 trials vs 8")).toBeInTheDocument();
    unmount();
    renderUi(
      <FixVerdict
        fix={fixOf("fix-ready-archive", { eval_warnings: undefined })}
      />,
    );
    expect(screen.queryByText(/platform eval/)).toBeNull();
  });
});

describe("finished trial presentation", () => {
  function showTrials(fix) {
    renderUi(
      <FixFinishedView
        fix={fix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    const plot = screen.getByRole("img", {
      name: "Target pass rate per candidate",
    });
    return within(plot.parentElement.parentElement);
  }

  it("plots rejected candidates without a lead", () => {
    const fix = fixOf("fix-no-improvement");
    fix.candidates[0].verdict.target_pass_rate = [0, 0.9];
    const chart = showTrials(fix);
    expect(chart.getAllByTestId("trial-point")).toHaveLength(2);
    expect(chart.queryByText(/best so far|winner/i)).toBeNull();
  });

  it("highlights the latest winner in a multi-winner verify chain", () => {
    const fix = fixOf("fix-ready-github");
    const base = fix.candidates[0];
    fix.candidates = [
      {
        ...base,
        id: "cand-1",
        attempt: 1,
        outcome: "winner",
        verdict: { ...base.verdict, target_pass_rate: [0, 0.33] },
      },
      {
        ...base,
        id: "cand-2",
        attempt: 2,
        outcome: "winner",
        verdict: { ...base.verdict, target_pass_rate: [0, 1] },
      },
    ];
    const chart = showTrials(fix);
    expect(
      chart.getByText(
        /pass rate on the target scenarios · Candidate 2 · winner/,
      ),
    ).toBeInTheDocument();
  });

  it("explains rejections in product words without displaying engine text", async () => {
    const fix = fixOf("fix-no-improvement");
    const [first, second] = fix.candidates;
    first.verdict = {
      target_pass_rate: [0, 0.9],
      reason: "INTERNAL_VERDICT_A",
    };
    second.verdict.reason = "INTERNAL_VERDICT_B";
    showTrials(fix);
    // Rejected groups start folded: open both, so the rows are on the page.
    const user = userEvent.setup();
    await user.click(screen.getByTestId("candidate-group-rejected"));
    await user.click(screen.getByTestId("candidate-group-target"));
    const firstRow = within(screen.getByTestId("candidate-1"));
    const secondRow = within(screen.getByTestId("candidate-2"));
    expect(firstRow.queryByText(first.verdict.reason)).not.toBeInTheDocument();
    expect(
      secondRow.queryByText(second.verdict.reason),
    ).not.toBeInTheDocument();
    // Rejected without checks shows "—" in Result without repeating "Rejected.".
    expect(firstRow.queryByText(/Rejected\./)).toBeNull();
    expect(firstRow.getAllByText("—")).toHaveLength(2);
    expect(screen.getByTestId("candidate-group-target")).toHaveTextContent(
      "Didn't improve the target scenarios",
    );
    expect(secondRow.getByText("Not a clear gain.")).toBeVisible();
  });

  it("leads with the kept candidate even when a rejected candidate scored higher", () => {
    const fix = fixOf("fix-ready-archive");
    fix.candidates.find(
      (c) => c.outcome === "rejected",
    ).verdict.target_pass_rate = [0, 1];
    const kept = fix.candidates.find((c) => c.outcome === "winner");
    kept.verdict.target_pass_rate = [0.1, 0.7];
    const chart = showTrials(fix);
    expect(chart.getByText(/Candidate 3 · winner ▲ 60 pts/)).toBeVisible();
    const points = chart.getAllByTestId("trial-point");
    const filled = points.filter((point) => {
      const dot = point.querySelector("circle");
      return dot.getAttribute("fill") === dot.getAttribute("stroke");
    });
    expect(filled).toHaveLength(1);
    expect(filled[0].textContent).toBe(String(kept.attempt));
  });
});

describe("FixFinishedView, no safe improvement", () => {
  it("says what stopped the trials in one sentence, the numbers behind a toggle", async () => {
    renderUi(
      <FixFinishedView
        fix={fixOf("fix-no-improvement")}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );

    // The badge names the ending; the sentence says what stopped the candidates.
    const ending = within(screen.getByTestId("epoch-ending"));
    expect(
      ending.getByText("Epoch 6 · No safe improvement"),
    ).toBeInTheDocument();
    expect(
      ending.getByText("Neither candidate improved the target scenarios."),
    ).toBeInTheDocument();
    expect(ending.getByText("Spent 412 credits.")).toBeInTheDocument();
    // The engine's summary is not the headline any more.
    expect(
      screen.queryByText(
        "No safe improvement: every candidate broke a must-pass scenario.",
      ),
    ).toBeNull();

    await userEvent
      .setup()
      .click(
        screen.getByRole("button", { name: "Show each candidate's result" }),
      );
    const numbers = within(screen.getByTestId("no-safe-numbers"));
    // Each trial's result in plain words from its own numbers; the engine's text is never shown.
    expect(
      numbers.getByText(
        "Candidate 1 · Tests it practised on: 0% → 0%, not a clear gain.",
      ),
    ).toBeInTheDocument();
    expect(
      numbers.queryByText(/Engine's note|target scenarios passed/),
    ).toBeNull();
  });
});

describe("FixFinishedView, what to try next", () => {
  const view = (fix, onTab = vi.fn()) =>
    renderUi(
      <FixFinishedView
        fix={fix}
        tab="trials"
        onTab={onTab}
        renderTab={() => null}
      />,
    );

  it("offers the next steps on a fix with no safe improvement", async () => {
    const user = userEvent.setup();
    const onTab = vi.fn();
    view(fixOf("fix-no-improvement"), onTab);
    const next = within(screen.getByTestId("what-to-try-next"));
    expect(
      next.getByText(
        "Keep the current version. This epoch changed nothing: your agent changes only when you ship a candidate.",
      ),
    ).toBeInTheDocument();

    await user.click(next.getByRole("button", { name: "See the candidates" }));
    expect(onTab).toHaveBeenCalledWith("trials");
    await user.click(next.getByRole("button", { name: "How it was decided" }));
    expect(await screen.findByTestId("fix-decision")).toBeInTheDocument();
  });

  it("starts a new fix from the same run, through the launch form", async () => {
    view(fixOf("fix-no-improvement"));
    expect(screen.queryByTestId("launch-fix-dialog")).toBeNull();

    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Run a new epoch" }));
    const dialog = screen.getByTestId("launch-fix-dialog");
    expect(dialog).toHaveAttribute("data-env", "env-1");
    expect(dialog).toHaveAttribute("data-source", "te-source-run-1");
  });

  it("offers no new fix when the run it started from was deleted", () => {
    view(fixOf("fix-no-improvement", { source_run_id: null }));
    expect(screen.getByTestId("what-to-try-next")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Run a new epoch" }),
    ).toBeNull();
  });

  it.each([
    ["a verified fix", "fix-ready-archive", {}],
    [
      "a limited validation fix",
      "fix-ready-archive",
      { limited_validation: true },
    ],
    ["a failed fix", "fix-failed", {}],
  ])("says nothing about what to try next on %s", (_, id, extra) => {
    view(fixOf(id, extra));
    expect(screen.queryByTestId("what-to-try-next")).toBeNull();
  });
});

describe("FixFinishedView, protected cases it could not be held to", () => {
  it("shows the server's sentences as written, and nothing without them", () => {
    const said = [
      "Protected scenario “Escalate a large order” is flaky on the current version, so this epoch wasn't held to it: a check passed 2 of 3 runs.",
      "1 protected scenario is flaky on the current version, so this epoch wasn't held to it.",
    ];
    const fix = fixOf("fix-no-improvement", { flaky_protected_text: said });
    const { unmount } = renderUi(
      <FixFinishedView
        fix={fix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    const flaky = within(screen.getByTestId("flaky-protected"));
    said.forEach((line) => expect(flaky.getByText(line)).toBeInTheDocument());
    unmount();

    renderUi(
      <FixFinishedView
        fix={fixOf("fix-no-improvement")}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    expect(screen.queryByTestId("flaky-protected")).toBeNull();
  });
});

describe("FixDecisionDrawer, must-pass scenarios broken", () => {
  it("shows the server's count of scenarios, not of checks", () => {
    const fix = fixOf("fix-ready-archive");
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    // Two broken checks on one scenario: one scenario broke.
    winner.verdict.must_pass_regressions = [
      "refund-flow: greeted",
      "refund-flow: refunded",
    ];
    winner.wording = { ...winner.wording, must_pass_broken: 1 };
    renderUi(<FixDecisionDrawer fix={fix} open onClose={vi.fn()} />);
    const row = screen.getByText("Must-pass scenarios broken").parentElement;
    expect(within(row).getByText("1")).toBeInTheDocument();
  });
});

describe("FixDecisionDrawer without a kept trial", () => {
  const checkNames = (trial) =>
    trial
      .getAllByText(
        /^(Change is valid|Tests it practised on|Tests it never saw|Must-pass scenarios)$/,
      )
      .map((el) => el.textContent);

  it("shows each rejected trial with the check that rejected it first", () => {
    renderUi(
      <FixDecisionDrawer
        fix={fixOf("fix-no-improvement")}
        open
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText("Rejected candidates")).toBeInTheDocument();
    for (const attempt of [1, 2]) {
      const trial = within(screen.getByTestId(`rejected-${attempt}`));
      expect(trial.getByText(`Candidate ${attempt}`)).toBeInTheDocument();
      expect(checkNames(trial)).toEqual([
        "Tests it practised on",
        "Change is valid",
        "Must-pass scenarios",
      ]);
      // The rejecting check in plain words, from the trial's own numbers.
      expect(trial.getByText("0% → 0%, not a clear gain.")).toBeInTheDocument();
    }
  });

  it("says why a check after the rejecting one was not run, never passed or unmeasured", () => {
    renderUi(
      <FixDecisionDrawer
        fix={fixOf("fix-no-improvement")}
        open
        onClose={vi.fn()}
      />,
    );

    const trial = within(screen.getByTestId("rejected-1"));
    const row = trial.getByText("Must-pass scenarios").parentElement;
    expect(
      within(row).getByText(
        "Not run: an earlier check failed (Tests it practised on)",
      ),
    ).toBeInTheDocument();
    expect(row.getAttribute("data-check")).toBe("not-run");
    expect(trial.queryByText("Unknown")).toBeNull();
    expect(within(row).queryByText(/passed|held/)).toBeNull();
  });

  it("leaves a fix with a kept trial as it was", () => {
    renderUi(
      <FixDecisionDrawer
        fix={fixOf("fix-ready-archive")}
        open
        onClose={vi.fn()}
      />,
    );

    expect(screen.queryByText("Rejected candidates")).toBeNull();
    expect(screen.queryByTestId("rejected-1")).toBeNull();
    expect(screen.getByText("Checks · 5 of 5 passed")).toBeInTheDocument();
  });

  it("still shows a rejected trial whose verdict predates recorded checks", () => {
    const fix = fixOf("fix-no-improvement");
    delete fix.candidates[0].verdict.tiers;
    renderUi(<FixDecisionDrawer fix={fix} open onClose={vi.fn()} />);

    const trial = within(screen.getByTestId("rejected-1"));
    expect(
      trial.getByText("Rejected. Tests it practised on 0% → 0%."),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("rejected-2")).getByText(
        "Tests it practised on",
      ),
    ).toBeInTheDocument();
  });
});

describe("FixFinishedView", () => {
  it("leads a failed fix with why it failed and offers no Ship", () => {
    const fix = fixOf("fix-failed", {
      report: { ending: "failed", summary: "The fix did not finish." },
      failure: {
        code: "engine_exited",
        message: "The engine stopped: the model provider refused the key.",
      },
    });
    renderUi(
      <FixFinishedView
        fix={fix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    expect(
      screen.getByText(
        "This epoch stopped on something only you can change: The engine stopped: the model provider refused the key.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("The fix did not finish.")).toBeNull();
    expect(
      screen.queryByRole("button", {
        name: /^(Open pull request|Make default)$/,
      }),
    ).toBeNull();
  });

  it("shows a problem-on-our-side banner for fix_sandbox_failed instead of blaming the user", () => {
    const fix = fixOf("fix-failed", {
      retryable: true,
      failure: {
        code: "fix_sandbox_failed",
        message: "AGENT_FIX_E2B_TEMPLATE_REFERENCE is not set",
      },
    });
    const terminalLog = {
      kind: "engine",
      steps: [
        {
          id: "failure",
          label: "Failure",
          status: "failed",
          lines: [
            {
              id: "ep-failure",
              level: "error",
              text: "AGENT_FIX_E2B_TEMPLATE_REFERENCE is not set",
            },
          ],
        },
      ],
    };
    renderUi(
      <FixFinishedView
        fix={fix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
        fixLog={terminalLog}
      />,
    );
    expect(
      screen.getByText(
        "This epoch stopped because of a problem on our side, not your agent. Nothing changed. Retry it.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/something only you can change/i)).toBeNull();
    expect(
      screen.queryByText(/AGENT_FIX_E2B_TEMPLATE_REFERENCE/),
    ).toBeNull();
    expect(screen.queryByTestId("log-excerpt")).toBeNull();
  });

  it("preserves the inline log excerpt and View full log for pre-existing OUR_FAILURES such as fix_engine_died", () => {
    const engineDiedFix = fixOf("fix-failed", {
      retryable: true,
      failure: {
        code: "fix_engine_died",
        message: "the engine stopped 3 times before it finished",
      },
    });
    renderUi(
      <FixFinishedView
        fix={engineDiedFix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
        fixLog={{
          kind: "engine",
          steps: [
            {
              id: "failure",
              label: "Failure",
              status: "failed",
              lines: [
                {
                  id: "ep-failure",
                  level: "error",
                  text: "the engine stopped 3 times before it finished",
                },
              ],
            },
          ],
        }}
      />,
    );
    expect(screen.getByTestId("log-excerpt-terminal")).toHaveTextContent(
      "The engine stopped 3 times before it finished",
    );
    expect(
      screen.getByRole("button", { name: "View full log" }),
    ).toBeInTheDocument();
  });

  it("keeps the inline failure message for a user-owned failure (fix_agent_crashed) and keeps View full log for uncoded failures", () => {
    const userFix = fixOf("fix-failed", {
      retryable: true,
      failure: {
        code: "fix_agent_crashed",
        message: "the agent exited on start",
      },
    });
    const { unmount } = renderUi(
      <FixFinishedView
        fix={userFix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    expect(
      screen.getByText(
        "This epoch stopped on something only you can change: The agent exited on start.",
      ),
    ).toBeInTheDocument();
    unmount();

    const uncodedFix = fixOf("fix-failed", {
      retryable: true,
      failure: { code: "", message: "unexpected error" },
    });
    renderUi(
      <FixFinishedView
        fix={uncodedFix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
        fixLog={{
          kind: "engine",
          steps: [
            {
              id: "failure",
              label: "Failure",
              status: "failed",
              lines: [
                { id: "ep-failure", level: "error", text: "unexpected error" },
              ],
            },
          ],
        }}
      />,
    );
    expect(screen.getByTestId("log-excerpt-terminal")).toHaveTextContent(
      "Unexpected error",
    );
    expect(
      screen.getByRole("button", { name: "View full log" }),
    ).toBeInTheDocument();
  });

  it("shows a problem-on-our-side banner for fix_verify_unavailable and fix_recheck_prepare_failed", () => {
    const verifyFix = fixOf("fix-failed", {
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
    const { unmount } = renderUi(
      <FixFinishedView
        fix={verifyFix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    expect(
      screen.getByText(
        "This verification stopped because of a problem on our side, not your version. Nothing changed.",
      ),
    ).toBeInTheDocument();
    unmount();

    const recheckFix = fixOf("fix-failed", {
      retryable: false,
      failure: {
        code: "fix_recheck_prepare_failed",
        message: "Could not prepare the saved change on the current agent version.",
      },
    });
    renderUi(
      <FixFinishedView
        fix={recheckFix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    expect(
      screen.getByText(
        /This epoch stopped because of a problem on our side, not your agent\. Nothing changed\./,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/something only you can change/i)).toBeNull();
  });

  const view = (fix) =>
    renderUi(
      <FixFinishedView
        fix={fix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );

  const variationsRun = {
    label: "variations",
    run_id: "rt-variations",
    test_execution_id: "te-variations",
  };
  const tooFew = (parents, run = variationsRun) => {
    const fix = fixOf("fix-not-reproduced");
    return {
      ...fix,
      state: "too_few_cases",
      request: { ...fix.request, variation_parents: parents },
      scenario_names: {
        a: "Refund",
        b: "Exchange",
        v1: "Late refund",
        v2: "Partial refund",
        v3: "Gift exchange",
      },
      check_runs: [...fix.check_runs, run],
    };
  };
  const runLink = { name: "Open variations run" };

  it("shows post-variations count and guidance instead of suggesting writing variations again", () => {
    const serverMsg =
      "The run had 9 failing cases. The builder wrote no usable variations of them, and an epoch needs 12.";
    const { unmount } = view({
      ...tooFew({}),
      check_runs: [],
      failure: { code: "fix_variations_none", message: serverMsg },
    });
    const ending = within(screen.getByTestId("epoch-ending"));
    expect(ending.getByText(serverMsg)).toBeInTheDocument();
    expect(ending.getByTestId("too-few-variations-guidance")).toHaveTextContent(
      "Add more failing scenarios to the environment or run again.",
    );
    expect(ending.queryByText(/let the epoch write variations/)).toBeNull();
    unmount();

    view(tooFew({ v1: "a" }));
    const fallbackEnding = within(screen.getByTestId("epoch-ending"));
    expect(
      fallbackEnding.getByText(/wrote variations and still found too few/i),
    ).toBeInTheDocument();
    expect(
      fallbackEnding.queryByText(/let the epoch write variations/),
    ).toBeNull();
    expect(
      fallbackEnding.queryByTestId("too-few-variations-guidance"),
    ).toBeNull();
  });

  it("pairs each kept variation with its original case only in the too-few ending", () => {
    const fix = tooFew({ v1: "a", v2: "a", v3: "b" });
    const { unmount } = view(fix);
    const ending = within(screen.getByTestId("epoch-ending"));
    const rows = ending.getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Late refund — variation of Refund",
      "Partial refund — variation of Refund",
      "Gift exchange — variation of Exchange",
    ]);
    unmount();
    view({ ...fix, state: "not_reproduced" });
    expect(screen.queryByText("Kept variations")).toBeNull();
    expect(screen.queryByRole("link", runLink)).toBeNull();
  });

  it("links to the variations check, not the baseline, even when nothing was kept", () => {
    view(tooFew({}));
    const ending = within(screen.getByTestId("epoch-ending"));
    expect(ending.queryByRole("list")).toBeNull();
    expect(ending.getByRole("link", runLink)).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/env-1/runs/rt-variations/te-variations",
    );
  });

  it.each(["run_id", "test_execution_id"])(
    "shows the kept variation without a broken link when %s is absent",
    (field) => {
      view(tooFew({ v1: "a" }, { ...variationsRun, [field]: null }));
      const ending = within(screen.getByTestId("epoch-ending"));
      expect(ending.getByRole("listitem")).toHaveTextContent(
        "Late refund — variation of Refund",
      );
      expect(ending.queryByRole("link", runLink)).toBeNull();
    },
  );

  it("offers Retry Epoch N as the ending's one way on, and opens the new fix", async () => {
    const user = userEvent.setup();
    view(fixOf("fix-failed"));
    const ending = within(screen.getByTestId("epoch-ending"));
    expect(ending.getByText("Epoch 2 · Failed")).toBeInTheDocument();
    expect(
      ending.getByText("Spent 412 credits before it stopped."),
    ).toBeInTheDocument();
    expect(
      ending.queryByRole("button", { name: "Run Epoch again" }),
    ).toBeNull();
    await user.click(ending.getByRole("button", { name: "Retry Epoch 2" }));
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(navigate.mock.calls[0][0]).toMatch(
      /^\/dashboard\/simulate\/environments\/env-1\/improvements\/fix-new-\d+$/,
    );
  });

  it("keeps Retry out of the header, so the ending's is the one primary", () => {
    renderUi(<FinishedActions fix={fixOf("fix-failed")} onReview={vi.fn()} />);
    expect(screen.queryByRole("button", { name: /^Retry/ })).toBeNull();
  });

  it("runs a new epoch from the same run once a failed fix was retried", async () => {
    view(fixOf("fix-failed", { retryable: false }));
    const ending = within(screen.getByTestId("epoch-ending"));
    expect(ending.queryByRole("button", { name: /^Retry/ })).toBeNull();
    await userEvent
      .setup()
      .click(ending.getByRole("button", { name: "Run Epoch again" }));
    expect(screen.getByTestId("launch-fix-dialog")).toHaveAttribute(
      "data-source",
      "te-source-run-1",
    );
  });

  it.each([
    [
      "fix-stopped",
      "Epoch 3 · Stopped",
      "Spent 412 credits before it stopped.",
    ],
    [
      "fix-out-of-budget",
      "Epoch 4 · Stopped at budget",
      "Spent 1,500 credits before it stopped.",
    ],
    [
      "fix-not-reproduced",
      "Epoch 5 · Could not reproduce",
      "Spent 412 credits on this check.",
    ],
  ])(
    "reads %s in the one ending layout: badge, sentence, spent, one way on",
    (id, label, spent) => {
      const fix = fixOf(id);
      view(fix);
      const ending = within(screen.getByTestId("epoch-ending"));
      expect(ending.getByText(label)).toBeInTheDocument();
      expect(ending.getByText(headline(fix))).toBeInTheDocument();
      expect(ending.getByText(spent)).toBeInTheDocument();
      expect(
        ending.getAllByRole("button", { name: "Run Epoch again" }),
      ).toHaveLength(1);
    },
  );

  it("says nothing about spend for an epoch that never started", () => {
    view(
      fixOf("fix-failed", {
        started_at: null,
        failure: { code: "fix_queue_timeout", message: "" },
      }),
    );
    const ending = within(screen.getByTestId("epoch-ending"));
    expect(ending.getByText(/could not start/)).toBeInTheDocument();
    expect(ending.queryByText(/^Spent/)).toBeNull();
  });

  it("runs an issue's epoch again from its issue", () => {
    view(
      fixOf("fix-stopped", {
        issue: { job_id: "j", cluster_id: "S-1A2B3C4D", project_id: "p" },
      }),
    );
    expect(
      within(screen.getByTestId("epoch-ending")).getByRole("link", {
        name: "Run Epoch again",
      }),
    ).toHaveAttribute("href", "/dashboard/error-feed/S-1A2B3C4D");
  });

  it("keeps an issue's rerun on an epoch that found no safe improvement", () => {
    view(
      fixOf("fix-no-improvement", {
        issue: { job_id: "j", cluster_id: "S-1A2B3C4D", project_id: "p" },
      }),
    );
    expect(
      within(screen.getByTestId("epoch-ending")).getAllByRole("link", {
        name: "Run Epoch again",
      }),
    ).toHaveLength(1);
    // From a run, What to try next has the one way on.
    expect(
      screen.getAllByRole("button", {
        name: /^Run (Epoch again|a new epoch)$/,
      }),
    ).toHaveLength(1);
  });

  it.each([
    ["a failed epoch's Retry", "fix-failed", {}, /^Retry Epoch/],
    ["a stopped epoch's rerun", "fix-stopped", {}, "Run Epoch again"],
    [
      "a no-safe epoch's new epoch",
      "fix-no-improvement",
      {},
      "Run a new epoch",
    ],
  ])("locks %s for a viewer, with why", async (_, id, extra, name) => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    try {
      view(fixOf(id, extra));
      const button = screen.getByRole("button", { name });
      expect(button).toBeDisabled();
      await userEvent.setup().hover(button.parentElement);
      expect(
        await screen.findByText("You don't have permission to start runs."),
      ).toBeInTheDocument();
    } finally {
      vi.mocked(useSimulationAccess).mockReturnValue({
        canEdit: true,
        canRun: true,
      });
    }
  });

  it("locks a ready epoch's Ship for a viewer, with why", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    try {
      renderUi(
        <FinishedActions fix={fixOf("fix-ready-archive")} onReview={vi.fn()} />,
      );
      const button = screen.getByRole("button", { name: /^Ship / });
      expect(button).toBeDisabled();
      await userEvent.setup().hover(button.parentElement);
      expect(
        await screen.findByText("You don't have permission to start runs."),
      ).toBeInTheDocument();
    } finally {
      vi.mocked(useSimulationAccess).mockReturnValue({
        canEdit: true,
        canRun: true,
      });
    }
  });

  it("offers no way on when the run it started from is gone", () => {
    view(fixOf("fix-stopped", { source_run_id: null }));
    const ending = within(screen.getByTestId("epoch-ending"));
    expect(
      ending.queryByRole("button", { name: "Run Epoch again" }),
    ).toBeNull();
    expect(ending.getByText(/You stopped this epoch/)).toBeInTheDocument();
  });
});

describe("FixFinishedView, candidates", () => {
  const view = (id) =>
    renderUi(
      <FixFinishedView
        fix={fixOf(id)}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );

  it("groups the candidates by where they stopped, the closest calls open", async () => {
    view("fix-ready-archive");
    expect(screen.getByTestId("candidate-group-winner")).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(
      within(screen.getByTestId("candidate-3")).getByText("Winner"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("candidate-2")).getByText("Passed, not picked"),
    ).toBeInTheDocument();
    // A rejected group starts folded.
    const rejected = screen.getByTestId("candidate-group-target");
    expect(rejected).toHaveTextContent("Didn't improve the target scenarios");
    expect(screen.queryByTestId("candidate-1")).toBeNull();
    await userEvent.setup().click(rejected);
    const row = within(screen.getByTestId("candidate-1"));
    expect(row.getByText("Not a clear gain.")).toBeInTheDocument();
    expect(row.getByText("Not run")).toBeInTheDocument();
  });

  it("shows a candidate's change line, clamped to two lines", () => {
    const said =
      "Changes agent.py, config.py, instructions.md and 3 more files: 108 lines added, 30 removed.";
    const fix = fixOf("fix-ready-archive");
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.wording = { ...winner.wording, changes: said };
    renderUi(
      <FixFinishedView
        fix={fix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    const line = within(screen.getByTestId("candidate-3")).getByTestId(
      "candidate-changes",
    );
    expect(line).toHaveTextContent(said);
    expect(line).not.toHaveClass("MuiTypography-noWrap");
  });

  it("opens each candidate's own check run, and keeps the pass-rate chart below", () => {
    view("fix-ready-archive");
    expect(
      within(screen.getByTestId("candidate-3")).getByRole("link", {
        name: "Open run",
      }),
    ).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/env-1/runs/rt-fix-ready-archive/te-fix-ready-archive-c3",
    );
    expect(screen.getAllByTestId("trial-point")).toHaveLength(3);
  });

  it("folds a finished epoch's diagnosis into one line that opens to every cause", async () => {
    const fix = fixOf("fix-ready-archive", {
      diagnosis: {
        causes: [
          "the instructions never ask it to escalate",
          "it replies before it looks the order up",
        ],
      },
    });
    renderUi(
      <FixFinishedView
        fix={fix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    const diagnosis = within(screen.getByTestId("finished-diagnosis"));
    const toggle = diagnosis.getByRole("button");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent(
      "The instructions never ask it to escalate. · 1 more",
    );
    await userEvent.setup().click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(
      diagnosis.getByText("It replies before it looks the order up."),
    ).toBeInTheDocument();
    // Open, each cause shows once: the folded summary does not repeat the first.
    expect(
      diagnosis.getAllByText(/The instructions never ask it to escalate\./),
    ).toHaveLength(1);
    expect(diagnosis.queryByText(/· 1 more/)).toBeNull();
  });

  it("labels a failed epoch's diagnosis as from before it stopped, beside not your agent", () => {
    const view = (fix) =>
      renderUi(
        <FixFinishedView
          fix={fix}
          tab="trials"
          onTab={vi.fn()}
          renderTab={() => null}
        />,
      );
    const failed = fixOf("fix-failed", {
      failure: { code: "fix_engine_died", message: "" },
    });
    const { unmount } = view(failed);
    expect(screen.getByText(/not your agent/)).toBeInTheDocument();
    expect(
      within(screen.getByTestId("finished-diagnosis")).getByText(
        "Diagnosis before it stopped",
      ),
    ).toBeInTheDocument();
    unmount();

    // Nothing found before it failed: no line at all.
    view({ ...failed, diagnosis: { causes: [] } });
    expect(screen.queryByTestId("finished-diagnosis")).toBeNull();
  });

  it("shows each pass rate as a card from live to proposed, in the new words", () => {
    renderUi(<FixVerdict fix={fixOf("fix-ready-archive")} />);
    const held = within(screen.getByTestId("verdict-card-held"));
    expect(held.getByText("Tests it never saw")).toBeInTheDocument();
    expect(held.getByText("17% → 83%")).toBeInTheDocument();
    expect(held.getByText("↑ 66 pts")).toBeInTheDocument();
    const target = within(screen.getByTestId("verdict-card-target"));
    expect(target.getByText("Tests it practised on")).toBeInTheDocument();
    expect(target.getByText("33% → 100%")).toBeInTheDocument();
    // Two lines a card: no note repeating the label or the Verified badge.
    expect(screen.queryByText(/tuned on|re-run after the pick/)).toBeNull();
    // None of the old names are left on the strip.
    expect(screen.queryByText(/Held back|Overfit gap|^Target$/)).toBeNull();
  });

  it("answers works on new cases, and warns when it may not", async () => {
    const fix = fixOf("fix-ready-archive");
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.verdict.target_pass_rate = [0.3, 0.71];
    winner.verdict.held_back_pass_rate = [0.2, 0.8];
    const { unmount } = renderUi(<FixVerdict fix={fix} />);
    const answer = within(screen.getByTestId("verdict-card-new-cases"));
    expect(answer.getByText("Works on new cases?")).toBeInTheDocument();
    expect(answer.getByText("Yes")).toBeInTheDocument();
    await userEvent.setup().hover(screen.getByTestId("verdict-card-new-cases"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Unseen tests did 9 pts better than practised ones.",
    );
    unmount();

    // A drop reads down, and practised tests doing better answers No.
    winner.verdict.target_pass_rate = [0.3, 0.9];
    winner.verdict.held_back_pass_rate = [0.6, 0.4];
    renderUi(<FixVerdict fix={fix} />);
    expect(
      within(screen.getByTestId("verdict-card-held")).getByText("↓ 20 pts"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("verdict-card-new-cases")).getByText("No"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("verdict-sentence")).toHaveTextContent(
      "Worse on tests it never saw.",
    );
  });

  it("says nothing about a diagnosis a finished epoch never ran", () => {
    renderUi(
      <FixFinishedView
        fix={fixOf("fix-stopped", { diagnosis: null })}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    expect(screen.queryByTestId("finished-diagnosis")).toBeNull();
  });

  it("opens a group that appears on a later read as its default says, and keeps a person's fold", async () => {
    const before = fixOf("fix-ready-archive");
    before.candidates = before.candidates.filter((c) => c.outcome !== "winner");
    const { rerender } = renderUi(<CandidatesTable fix={before} />);
    expect(screen.queryByTestId("candidate-group-winner")).toBeNull();
    // The person folds Passed, not picked.
    await userEvent
      .setup()
      .click(screen.getByTestId("candidate-group-finalist"));
    expect(screen.getByTestId("candidate-group-finalist")).toHaveAttribute(
      "aria-expanded",
      "false",
    );

    rerender(wrap(<CandidatesTable fix={fixOf("fix-ready-archive")} />));
    expect(screen.getByTestId("candidate-group-winner")).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(screen.getByTestId("candidate-3")).toBeInTheDocument();
    expect(screen.getByTestId("candidate-group-finalist")).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });

  it("opens a candidate's change beside the page", async () => {
    const user = userEvent.setup();
    view("fix-no-improvement");
    await user.click(screen.getByTestId("candidate-group-target"));
    await user.click(
      within(screen.getByTestId("candidate-2")).getByRole("button", {
        name: "See its change",
      }),
    );
    const drawer = within(await screen.findByTestId("candidate-change"));
    expect(drawer.getByText("Candidate 2's change")).toBeInTheDocument();
    expect(
      await drawer.findByText("<!-- fix-no-improvement-c2 -->"),
    ).toBeInTheDocument();
  });
});

describe("Ship, while the evals grade the winner", () => {
  const shipButton = () =>
    screen.findByRole("button", {
      name: /^Ship Candidate \d+$/,
    });

  it("waits until grading finishes, and says why", async () => {
    updateFixtureFixRun("fix-ready-github", (f) => ({
      ...f,
      eval_grading: "pending",
    }));
    renderPage("fix-ready-github");
    expect(await shipButton()).toBeDisabled();
    expect(screen.getByTestId("ship-grading-note")).toHaveTextContent(
      "Platform evals are still scoring this candidate. You can ship it once they finish.",
    );
  });

  it("ships a trial the evals could not finish grading; the verdict's caveat says so", async () => {
    const said =
      "Platform evals did not finish on this candidate, so their results are missing. Review it closely.";
    updateFixtureFixRun("fix-ready-archive", (f) => ({
      ...f,
      eval_grading: "incomplete",
      candidates: f.candidates.map((c) =>
        c.outcome === "winner"
          ? { ...c, wording: { ...c.wording, caveats: [said] } }
          : c,
      ),
    }));
    renderPage("fix-ready-archive");
    expect(await shipButton()).toBeEnabled();
    // Said once, in the words the pull request uses.
    expect(screen.queryByTestId("ship-grading-note")).toBeNull();
    expect(screen.getByTestId("verdict-caveat-count")).toHaveTextContent(
      "1 note",
    );
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Show all" }));
    expect(
      within(screen.getByTestId("verdict-caveats")).getByText(said),
    ).toBeInTheDocument();
  });

  it("says nothing once grading is done", async () => {
    updateFixtureFixRun("fix-ready-github", (f) => ({
      ...f,
      eval_grading: "done",
    }));
    renderPage("fix-ready-github");
    expect(await shipButton()).toBeEnabled();
    expect(screen.queryByTestId("ship-grading-note")).toBeNull();
  });
});

describe("Ship", () => {
  it("asks before it acts: where a pull request goes and what it changes, or which version becomes the default", async () => {
    const user = userEvent.setup();
    const github = renderPage("fix-ready-github");
    let { dialog, confirm } = await confirmShip(user, "Open pull request");
    expect(within(dialog).getByText("main @ 0487e25")).toBeInTheDocument();
    expect(
      await within(dialog).findByText("instructions.md"),
    ).toBeInTheDocument();
    // Added and removed lines read as two aligned columns.
    expect(within(dialog).getByText("+3")).toBeInTheDocument();
    expect(within(dialog).getByText("−1")).toBeInTheDocument();
    expect(within(dialog).queryByText("Repo")).toBeNull();
    expect(shipPosts()).toHaveLength(0);
    await user.click(confirm);
    expect(
      await screen.findByRole("link", { name: "View pull request" }),
    ).toHaveAttribute("href", "https://github.com/acme/dispatch-agent/pull/42");
    expect(shipPosts()).toHaveLength(1);
    github.unmount();

    resetFixRunFixtures();
    updateFixtureFixRun("fix-ready-github", (f) => ({
      ...f,
      agent: { ...f.agent, repository: "acme/dispatch-agent" },
    }));
    const repo = renderPage("fix-ready-github");
    ({ dialog } = await confirmShip(user, "Open pull request"));
    expect(within(dialog).getByText("acme/dispatch-agent")).toBeInTheDocument();
    expect(within(dialog).getByText("Repo")).toBeInTheDocument();
    repo.unmount();

    axios.post.mockClear();
    renderPage("fix-ready-archive");
    ({ dialog, confirm } = await confirmShip(user, "Make default"));
    expect(within(dialog).getByText("Ship Candidate 3")).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "Makes Candidate 3's version the environment's default.",
      ),
    ).toBeInTheDocument();
    expect(shipPosts()).toHaveLength(0);
    await user.click(confirm);
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Candidate 3 is the default" }),
      ).toBeDisabled(),
    );
    expect(shipPosts()[0][0]).toMatch(/make-default\/$/);
  });

  it.each([
    [
      "a pull request with nothing held back",
      "fix-ready-github",
      "Open pull request",
      { held_back_scenario_keys: [] },
      false,
      "Proven on the targets only: it opens as a draft pull request, marked Proven on the targets only in its title and body.",
    ],
    [
      "a version with nothing held back",
      "fix-ready-archive",
      "Make default",
      { held_back_scenario_keys: [] },
      false,
      "Proven on the targets only: nothing was held back to prove this change.",
    ],
    [
      "a pull request with too few held back",
      "fix-ready-github",
      "Open pull request",
      {},
      true,
      "Limited validation: it opens as a draft pull request, marked Limited validation in its title and body.",
    ],
  ])(
    "says how strong the result is before it ships %s",
    async (_, id, button, request, limited, note) => {
      const user = userEvent.setup();
      updateFixtureFixRun(id, (f) => ({
        ...f,
        request: { ...f.request, ...request },
        limited_validation: limited,
      }));
      renderPage(id);
      const { dialog } = await confirmShip(user, button);
      expect(within(dialog).getByText(note)).toBeInTheDocument();
    },
  );

  it("shows the server's message when the version cannot be activated", async () => {
    hooks.ship = {
      isPending: false,
      mutateAsync: vi.fn().mockRejectedValue({
        statusCode: 409,
        error: "fix_candidate_not_activated",
        message: "Could not activate v11",
      }),
    };
    const user = userEvent.setup();
    renderPage("fix-ready-archive");
    await user.click((await confirmShip(user, "Make default")).confirm);
    expect(
      await screen.findByText("Could not activate v11"),
    ).toBeInTheDocument();
    // Wait for the drawer to close, then the trigger button stays enabled.
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(
      await screen.findByRole("button", { name: "Ship Candidate 3" }),
    ).toBeEnabled();
  });

  it("says a winner waiting for its check becomes the default once it passes", async () => {
    hooks.ship = {
      isPending: false,
      mutateAsync: vi.fn().mockResolvedValue({ kind: "validating" }),
    };
    const user = userEvent.setup();
    renderPage("fix-ready-archive");
    await user.click((await confirmShip(user, "Make default")).confirm);
    expect(
      await screen.findByText(
        "It becomes the default once it passes a check with this environment",
      ),
    ).toBeInTheDocument();
  });

  it("says there are no file changes when the patch is empty", async () => {
    const user = userEvent.setup();
    const real = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, ...rest) =>
      /\/patch\//.test(url)
        ? Promise.resolve({ data: "" })
        : real(url, ...rest),
    );
    try {
      renderPage("fix-ready-github");
      const { dialog } = await confirmShip(user, "Open pull request");
      expect(
        await within(dialog).findByText("No file changes."),
      ).toBeInTheDocument();
    } finally {
      axios.get.mockImplementation(real);
    }
  });

  it("offers the patch when the repository cannot take a pull request", async () => {
    hooks.ship = {
      isPending: false,
      mutateAsync: vi.fn().mockRejectedValue({
        statusCode: 422,
        error: "fix_github_not_connected",
        message: "Not connected through the GitHub App",
      }),
    };
    const user = userEvent.setup();
    renderPage("fix-ready-github");
    await user.click((await confirmShip(user, "Open pull request")).confirm);
    expect(
      await screen.findByRole("button", { name: "Download patch" }),
    ).toBeInTheDocument();
  });
});

describe("Ship anyway", () => {
  // Candidate 2 of the no-improvement fix fixed its targets but broke a
  // must-pass check on a case nobody protected, so it may ship on a reason.
  beforeEach(() => {
    updateFixtureFixRun("fix-no-improvement", (f) => ({
      ...f,
      candidates: [
        f.candidates[0],
        mustPassRefused("fix-no-improvement", 2, ["on-time-cancel: escalated"]),
      ],
    }));
  });

  it("ships a trial only its must-pass check refused, on a required reason, and says who shipped it", async () => {
    const user = userEvent.setup();
    renderPage("fix-no-improvement");
    expect(
      await screen.findByText("Broke must-pass: on-time-cancel: escalated"),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Ship anyway" }));
    const dialog = await screen.findByRole("dialog");
    const confirm = within(dialog).getByRole("button", {
      name: "Make default",
    });
    expect(confirm).toBeDisabled();
    await user.type(
      within(dialog).getByLabelText(/Why ship it anyway/),
      "The escalation copy changed on purpose",
    );
    await user.click(confirm);
    expect(shipPosts()[0]).toEqual([
      expect.stringMatching(/fix-no-improvement-c2\/make-default\/$/),
      { override_reason: "The escalation copy changed on purpose" },
    ]);
    expect(
      await screen.findByText(
        /Shipped anyway by Test User · .*: The escalation copy changed on purpose/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Candidate 2 is the default" }),
    ).toBeDisabled();
  });

  it("lets one Ship cover the winner and a trial only must-pass refused", async () => {
    updateFixtureFixRun("fix-ready-archive", (f) => ({
      ...f,
      candidates: f.candidates.map((c) =>
        c.attempt === 1
          ? {
              ...c,
              override: {
                ...c.override,
                allowed: true,
                regressions: ["late-fee: waived"],
              },
            }
          : c,
      ),
    }));
    const user = userEvent.setup();
    renderPage("fix-ready-archive");
    expect(screen.queryByRole("button", { name: "Ship anyway" })).toBeNull();
    const { dialog, confirm } = await confirmShip(user, "Make default");
    // The winner leads and ships without a reason.
    expect(within(dialog).queryByLabelText(/Why ship it anyway/)).toBeNull();
    await user.click(
      within(dialog).getByRole("combobox", { name: "Candidate to ship" }),
    );
    await user.click(
      await screen.findByRole("option", {
        name: "Candidate 1 · Broke must-pass checks",
      }),
    );
    expect(
      within(dialog).getByText("Must-pass late-fee: waived"),
    ).toBeInTheDocument();
    expect(confirm).toBeDisabled();
    await user.type(within(dialog).getByLabelText(/Why ship it anyway/), "ok");
    await user.click(confirm);
    expect(shipPosts()[0]).toEqual([
      expect.stringMatching(/fix-ready-archive-c1\/make-default\/$/),
      { override_reason: "ok" },
    ]);
  });

  it.each([
    [
      "fix_override_reason_required",
      422,
      "Give a reason to ship this candidate anyway.",
    ],
    [
      "fix_override_not_needed",
      422,
      "This candidate passed every check. Ship it without a reason.",
    ],
    [
      "fix_candidate_not_proven",
      422,
      "This candidate can't ship: it failed more than a must-pass check.",
    ],
    ["fix_run_active", 409, "Wait for the epoch to finish, then ship."],
  ])(
    "says why the platform refused it: %s",
    async (error, statusCode, copy) => {
      hooks.ship = {
        isPending: false,
        mutateAsync: vi
          .fn()
          .mockRejectedValue({ statusCode, error, message: error }),
      };
      const user = userEvent.setup();
      renderPage("fix-no-improvement");
      await user.click(
        await screen.findByRole("button", { name: "Ship anyway" }),
      );
      const dialog = await screen.findByRole("dialog");
      await user.type(
        within(dialog).getByLabelText(/Why ship it anyway/),
        "ok",
      );
      await user.click(
        within(dialog).getByRole("button", { name: "Make default" }),
      );
      expect(await screen.findByText(copy)).toBeInTheDocument();
    },
  );
});

describe("Epoch UI polish regressions", () => {
  it("keeps raw notes out of the table tooltip and renders Notes from Epoch with code spans in the drawer", async () => {
    const user = userEvent.setup();
    const fix = fixOf("fix-ready-archive");
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.summary = "Update `prompts/system.md`\nAdd `## Leave` section.";
    winner.wording = {
      ...winner.wording,
      changes: "Changes prompts/system.md: 4 lines added.",
    };
    renderUi(<CandidatesTable fix={fix} />);

    const cellText = within(screen.getByTestId("candidate-3")).getByTestId(
      "candidate-changes",
    );
    await user.hover(cellText);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Changes prompts/system.md: 4 lines added.");
    expect(tip).not.toHaveTextContent(/Notes from Epoch/);
    expect(tip).not.toHaveTextContent(/## Leave/);

    await user.click(
      within(screen.getByTestId("candidate-3")).getByRole("button", {
        name: "See its change",
      }),
    );
    const drawer = await screen.findByTestId("candidate-change");
    expect(
      within(drawer).getByText("Against the version the epoch started from"),
    ).toBeInTheDocument();
    const notes = within(drawer).getByTestId("candidate-notes");
    expect(within(notes).getByText("Notes from Epoch")).toBeInTheDocument();
    expect(
      [...notes.querySelectorAll("code")].map((el) => el.textContent),
    ).toEqual(["prompts/system.md", "## Leave"]);
  });

  it("right-aligns Held back with sign-aware delta color and omits redundant Rejected text", async () => {
    const user = userEvent.setup();
    const fix = fixOf("fix-no-improvement");
    fix.candidates[0].verdict = {
      target_pass_rate: [0.2, 0.5],
      held_back_pass_rate: [0.44, 0.33],
      tiers: [
        { name: "target", status: "passed", detail: "" },
        { name: "held-back", status: "failed", detail: "" },
      ],
    };
    renderUi(<CandidatesTable fix={fix} />);
    const row = within(screen.getByTestId("candidate-1"));
    expect(row.getByText("33%")).toBeInTheDocument();
    const drop = row.getByText("↓ 11 pts");
    expect(drop).toBeInTheDocument();
    expect(getComputedStyle(drop).color).toBe("rgb(185, 28, 28)");
    expect(row.getByText("Not a clear gain.")).toBeInTheDocument();

    // Candidate 2 has no held-back run -> right-aligned Not run
    await user.click(screen.getByTestId("candidate-group-target"));
    expect(
      within(screen.getByTestId("candidate-2")).getByText("Not run"),
    ).toBeInTheDocument();
  });

  it("embeds FinishedDiagnosis in EpochEnding, renders code spans, and uses an ordered list when open", async () => {
    const user = userEvent.setup();
    const fix = fixOf("fix-failed", {
      diagnosis: {
        causes: [
          "the agent skips `lookup_order`",
          "missing `## Leave` section in `prompts/system.md`",
        ],
      },
    });
    renderUi(
      <FixFinishedView
        fix={fix}
        tab="trials"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    const ending = within(screen.getByTestId("epoch-ending"));
    const diagnosis = ending.getByTestId("finished-diagnosis");
    expect(
      within(diagnosis).getByText("Diagnosis before it stopped"),
    ).toBeInTheDocument();
    expect(within(diagnosis).getByText(/· 1 more/)).toBeInTheDocument();
    expect(
      [...diagnosis.querySelectorAll("code")].map((el) => el.textContent),
    ).toEqual(["lookup_order"]);

    await user.click(within(diagnosis).getByRole("button"));
    const list = diagnosis.querySelector("ol");
    expect(list).not.toBeNull();
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    expect(
      [...list.querySelectorAll("code")].map((el) => el.textContent),
    ).toEqual(["lookup_order", "## Leave", "prompts/system.md"]);
  });

  it("hides finished TrialChart when fewer than two candidates have target rates, and shows legend for 2+", () => {
    const single = fixOf("fix-no-improvement").candidates.slice(0, 1);
    const { container, rerender } = renderUi(
      <TrialChart candidates={single} finished />,
    );
    expect(container.querySelector("svg")).toBeNull();

    // Still renders when not finished (running view)
    rerender(wrap(<TrialChart candidates={single} finished={false} />));
    expect(container.querySelector("svg")).not.toBeNull();
    expect(screen.getByText("Target pass rate")).toBeInTheDocument();
    expect(screen.getByText(/^Before the change ·/)).toBeInTheDocument();
    expect(screen.queryByText("Candidate")).toBeNull();
  });

  it("colors negative deltas in FixDecisionDrawer with status.danger.fg and positive with status.success.fg", () => {
    const fix = fixOf("fix-ready-archive");
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.verdict.held_back_pass_rate = [0.5, 0.35];
    winner.verdict.target_pass_rate = [0.2, 0.6];
    renderUi(<FixDecisionDrawer fix={fix} open onClose={vi.fn()} />);

    const drop = screen.getByText("↓ 15 pts");
    const gain = screen.getByText("↑ 40 pts");
    expect(getComputedStyle(drop).color).toBe("rgb(185, 28, 28)");
    expect(getComputedStyle(gain).color).toBe("rgb(21, 128, 61)");
  });

  it("renders a quiet inline row for terminal-only ep-failure logs inside EpochEnding", () => {
    renderUi(
      <EpochEnding
        label="Epoch 2 · Failed"
        sentence="Stopped on our side."
        fixLog={{
          kind: "engine",
          steps: [
            {
              id: "failure",
              label: "Failure",
              status: "failed",
              lines: [
                {
                  id: "ep-failure",
                  level: "error",
                  text: "the engine hit an error it could not recover from",
                },
              ],
            },
          ],
        }}
        onOpenLogs={vi.fn()}
      />,
    );
    expect(screen.queryByText("Failed at Failure")).toBeNull();
    expect(screen.queryByTestId("log-excerpt-detail")).toBeNull();
    expect(screen.getByTestId("log-excerpt-terminal")).toHaveTextContent(
      "The engine hit an error it could not recover from",
    );
    expect(
      screen.getByRole("button", { name: "View full log" }),
    ).toBeInTheDocument();
  });
});

describe("Relaunched candidates sequential display numbering", () => {
  const relaunchedReadyFix = (withDisplayNumber) => {
    const base = fixOf("fix-ready-archive");
    const attempts = [1, 102, 104];
    return {
      ...base,
      candidates: base.candidates.map((c, idx) => ({
        ...c,
        id: `rel-${attempts[idx]}`,
        attempt: attempts[idx],
        ...(withDisplayNumber ? { display_number: idx + 1 } : {}),
      })),
    };
  };

  it.each([true, false])(
    "displays sequential Candidate 1, 2, 3 across table, chart, decision drawer, and actions (display_number=%s)",
    async (withDisplayNumber) => {
      const user = userEvent.setup();
      const fix = relaunchedReadyFix(withDisplayNumber);
      // Drop target_pass_rate on candidate 1 to verify chart ticks still number 102->2, 104->3.
      fix.candidates[0].verdict.target_pass_rate = null;

      const { unmount } = renderUi(
        <>
          <FinishedActions fix={fix} onReview={vi.fn()} />
          <FixFinishedView
            fix={fix}
            tab="trials"
            onTab={vi.fn()}
            renderTab={() => null}
          />
        </>,
      );

      expect(
        screen.getByRole("button", { name: "Review Candidate 3" }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Ship Candidate 3" }),
      ).toBeInTheDocument();

      // Keeps data-testid anchored to internal attempt while rendering sequential label.
      expect(
        within(screen.getByTestId("candidate-104")).getByText("Candidate 3"),
      ).toBeInTheDocument();
      expect(
        within(screen.getByTestId("candidate-102")).getByText("Candidate 2"),
      ).toBeInTheDocument();
      expect(screen.queryByText(/Candidate 102|Candidate 104/)).toBeNull();

      const chartTicks = screen
        .getAllByTestId("trial-point")
        .map((point) => point.textContent);
      expect(chartTicks).toEqual(["2", "3"]);
      expect(
        screen.getByText(
          /pass rate on the target scenarios · Candidate 3 · winner/,
        ),
      ).toBeInTheDocument();

      await user.click(
        screen.getAllByRole("button", { name: "How it was decided" })[0],
      );
      const decision = within(await screen.findByTestId("fix-decision"));
      expect(decision.getByText(/· Candidate 3 kept/)).toBeInTheDocument();
      expect(
        within(decision.getByTestId("finalist-102")).getByText("Candidate 2"),
      ).toBeInTheDocument();
      expect(
        within(decision.getByTestId("finalist-104")).getByText("Candidate 3"),
      ).toBeInTheDocument();
      expect(decision.queryByText(/Candidate 102|Candidate 104/)).toBeNull();

      unmount();

      // Also verify rejected candidates in NoSafeNumbers and FixDecisionDrawer.
      const noSafe = fixOf("fix-no-improvement");
      noSafe.candidates = [1, 102, 104].map((attempt, idx) => ({
        ...noSafe.candidates[idx % noSafe.candidates.length],
        id: `ns-${attempt}`,
        attempt,
        ...(withDisplayNumber ? { display_number: idx + 1 } : {}),
      }));
      renderUi(
        <FixFinishedView
          fix={noSafe}
          tab="trials"
          onTab={vi.fn()}
          renderTab={() => null}
        />,
      );
      await user.click(
        screen.getByRole("button", { name: "Show each candidate's result" }),
      );
      const numbers = within(screen.getByTestId("no-safe-numbers"));
      expect(numbers.getByText(/^Candidate 1 ·/)).toBeInTheDocument();
      expect(numbers.getByText(/^Candidate 2 ·/)).toBeInTheDocument();
      expect(numbers.getByText(/^Candidate 3 ·/)).toBeInTheDocument();
      expect(numbers.queryByText(/Candidate 102|Candidate 104/)).toBeNull();

      await user.click(
        screen.getByRole("button", { name: "How it was decided" }),
      );
      const noSafeDecision = within(await screen.findByTestId("fix-decision"));
      expect(
        within(noSafeDecision.getByTestId("rejected-102")).getByText(
          "Candidate 2",
        ),
      ).toBeInTheDocument();
      expect(
        within(noSafeDecision.getByTestId("rejected-104")).getByText(
          "Candidate 3",
        ),
      ).toBeInTheDocument();
      expect(
        noSafeDecision.queryByText(/Candidate 102|Candidate 104/),
      ).toBeNull();
    },
  );
});
