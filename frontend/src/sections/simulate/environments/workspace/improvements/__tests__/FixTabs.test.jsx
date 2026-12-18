import { describe, it, expect, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

import { FIX_RUN_FIXTURES } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";
import axios from "src/utils/axios";

import FixChangesTab from "../FixChangesTab";
import FixCostTab from "../FixCostTab";
import FixScenariosTab from "../FixScenariosTab";

vi.mock("src/utils/axios", async (importOriginal) => {
  const { withFakeFixRunsApi } = await import(
    "src/api/simulate-environments/__tests__/fixtures/fixRunsApi"
  );
  return withFakeFixRunsApi(await importOriginal());
});

const byId = (id) => ({
  ...FIX_RUN_FIXTURES.find((f) => f.id === id),
  environment_id: "env-1",
});
// The Scenarios tab's badges and states read the theme's status colours.
const appTheme = createTheme({ palette: palette("light") });
const wrap = (ui) =>
  render(
    <ThemeProvider theme={appTheme}>
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <MemoryRouter>{ui}</MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );

describe("Changes tab", () => {
  it("shows the winner's change as a diff", async () => {
    wrap(<FixChangesTab fix={byId("fix-ready-archive")} />);
    expect(await screen.findByText("instructions.md")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Escalate the cancellation to the front desk and say you have done so.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Cancel the booking and confirm the refund."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Download patch" }),
    ).toBeInTheDocument();
  });

  it("shows the trial it was asked to review", async () => {
    wrap(
      <FixChangesTab
        fix={byId("fix-ready-archive")}
        candidateId="fix-ready-archive-c2"
      />,
    );
    expect(
      await screen.findByText("<!-- fix-ready-archive-c2 -->"),
    ).toBeInTheDocument();
  });

  it("shows a loading state and an error state with Retry when patch fetch fails", async () => {
    const user = userEvent.setup();
    const real = axios.get.getMockImplementation();
    let fail = true;
    axios.get.mockImplementation((url, config) =>
      /\/patch\//.test(url) && fail
        ? Promise.reject(new Error("network"))
        : real(url, config),
    );
    try {
      wrap(<FixChangesTab fix={byId("fix-ready-archive")} />);
      expect(
        screen.getByRole("progressbar", { name: "Loading the change" }),
      ).toBeInTheDocument();
      expect(
        await screen.findByText("Could not load the change"),
      ).toBeInTheDocument();
      fail = false;
      await user.click(screen.getByRole("button", { name: "Retry" }));
      expect(await screen.findByText("instructions.md")).toBeInTheDocument();
    } finally {
      axios.get.mockImplementation(real);
    }
  });
});

describe("Cost tab", () => {
  it("shows spent, committed and the budget as the server sends them", () => {
    render(<FixCostTab fix={byId("fix-ready-archive")} />);
    const cell = (label) => within(screen.getByTestId(`cost-${label}`));
    expect(cell("Spent").getByText("412 credits")).toBeInTheDocument();
    expect(cell("Committed").getByText("520 credits")).toBeInTheDocument();
    expect(cell("Budget").getByText("1,500 credits")).toBeInTheDocument();
    expect(screen.queryByTestId("cost-Reserved")).toBeNull();
    expect(
      screen.getByText(
        "Spent includes the engine's model calls and billed evaluations on its check runs. Committed adds a worst-case hold for each check run still running.",
      ),
    ).toBeInTheDocument();
  });
});

describe("Scenarios tab", () => {
  const rowIds = () =>
    screen.getAllByTestId(/^scenario-/).map((el) => el.dataset.testid);

  it("lists each scenario with its set and what the winner did, Broke first", async () => {
    wrap(<FixScenariosTab fix={byId("fix-ready-archive")} />);
    const row = within(await screen.findByTestId("scenario-late-cancel"));
    expect(row.getByText("Tests it practised on")).toBeInTheDocument();
    expect(row.getByText("Fixed")).toBeInTheDocument();
    expect(row.getByText("3/3 trials")).toBeInTheDocument();
    // Held-back cases stay marked; the protected case reads Must-pass, and no
    // other row is guessed into it.
    expect(
      within(screen.getByTestId("scenario-late-cancel-3")).getByText(
        "Tests it never saw",
      ),
    ).toBeInTheDocument();
    const broke = within(screen.getByTestId("scenario-on-time-cancel"));
    expect(broke.getByText("Broke")).toBeInTheDocument();
    expect(broke.getByText("Must-pass")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("scenario-refund-window")).queryByText(
        "Must-pass",
      ),
    ).toBeNull();
    expect(rowIds()).toEqual([
      "scenario-on-time-cancel",
      "scenario-late-cancel",
      "scenario-late-cancel-2",
      "scenario-late-cancel-3",
      "scenario-refund-window",
    ]);
  });

  it("names each scenario by its stored name, never its key, in the row and its compare", async () => {
    const user = userEvent.setup();
    const fix = structuredClone(byId("fix-ready-archive"));
    // The read stores no name for the refund case.
    delete fix.scenario_names["refund-window"];
    wrap(<FixScenariosTab fix={fix} />);
    const row = within(await screen.findByTestId("scenario-late-cancel"));
    expect(row.getByText("Late cancellation")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("scenario-refund-window")).getByText(
        "Unnamed scenario",
      ),
    ).toBeInTheDocument();
    for (const key of ["late-cancel", "on-time-cancel", "refund-window"])
      expect(screen.queryByText(key)).toBeNull();
    await user.click(screen.getByTestId("scenario-on-time-cancel"));
    const drawer = within(await screen.findByTestId("scenario-compare"));
    expect(drawer.getByText("Cancellation with notice")).toBeInTheDocument();
    expect(drawer.queryByText("on-time-cancel")).toBeNull();
  });

  it("reads a drop the verdict counted within noise as Flaky with a trial-count tooltip, never Broke", async () => {
    const user = userEvent.setup();
    const fix = structuredClone(byId("fix-ready-archive"));
    const winner = fix.candidates.find((c) => c.outcome === "winner");
    winner.verdict.must_pass_regressions = [];
    winner.verdict.must_pass_within_noise = ["on-time-cancel: escalated"];
    wrap(<FixScenariosTab fix={fix} />);
    const row = within(await screen.findByTestId("scenario-on-time-cancel"));
    const flaky = row.getByText("Flaky");
    expect(flaky).toBeInTheDocument();
    expect(screen.queryByText("Broke")).toBeNull();
    expect(screen.queryByText("Moved within noise")).toBeNull();
    await user.hover(flaky);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /within normal noise/,
    );
    // Not sorted as Broke: it leads only because nothing broke.
    expect(rowIds()[0]).toBe("scenario-on-time-cancel");
  });

  it("keeps a scenario with no measured call, and says how many trials were measured", async () => {
    const real = axios.get.getMockImplementation();
    // Every candidate call of the refund case, and one of the late
    // cancellation's, errored on our side.
    const unmeasured = (row) =>
      row.source_scenario_key === "refund-window" ||
      (row.source_scenario_key === "late-cancel" && row.trial_index === 3);
    axios.get.mockImplementation(async (url, config) => {
      const res = await real(url, config);
      if (!/te-fix-ready-archive-c3\/calls\/$/.test(url)) return res;
      return {
        data: {
          ...res.data,
          results: res.data.results.map((row) =>
            unmeasured(row) ? { ...row, outcome: "inconclusive" } : row,
          ),
        },
      };
    });
    try {
      wrap(<FixScenariosTab fix={byId("fix-ready-archive")} />);
      const refund = within(
        await screen.findByTestId("scenario-refund-window"),
      );
      expect(refund.getByText("Not measured")).toBeInTheDocument();
      expect(refund.getByText("3 trials not measured")).toBeInTheDocument();
      expect(
        within(screen.getByTestId("scenario-late-cancel")).getByText(
          "2 of 2 measured, 1 not measured",
        ),
      ).toBeInTheDocument();
      // It counts in All and in its set; the chips still add up.
      expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual([
        "All 5",
        "Tests it practised on 1",
        "Tests it never saw 2",
        "Other 2",
      ]);
      expect(rowIds().at(-1)).toBe("scenario-refund-window");
    } finally {
      axios.get.mockImplementation(real);
    }
  });

  it("filters to one set and back, and puts Broke last on a second sort", async () => {
    const user = userEvent.setup();
    wrap(<FixScenariosTab fix={byId("fix-ready-archive")} />);
    await user.click(
      await screen.findByRole("tab", { name: "Tests it never saw 2" }),
    );
    expect(rowIds()).toEqual([
      "scenario-late-cancel-2",
      "scenario-late-cancel-3",
    ]);
    await user.click(screen.getByRole("tab", { name: "All 5" }));
    expect(rowIds()).toHaveLength(5);
    expect(
      screen.getByRole("tab", { name: "Tests it practised on 1" }),
    ).toBeInTheDocument();
    // No Must-pass chip: the read does not list the must-pass scenarios, so
    // the rest are Other, and All is always the sum of the chips.
    const chips = screen.getAllByRole("tab").map((t) => t.textContent);
    expect(chips).toEqual([
      "All 5",
      "Tests it practised on 1",
      "Tests it never saw 2",
      "Other 2",
    ]);
    const [all, ...sets] = chips.map((c) => Number(c.split(" ").at(-1)));
    expect(sets.reduce((a, b) => a + b, 0)).toBe(all);
    await user.click(screen.getByRole("tab", { name: "Other 2" }));
    expect(rowIds().sort()).toEqual([
      "scenario-on-time-cancel",
      "scenario-refund-window",
    ]);
    await user.click(screen.getByRole("tab", { name: "All 5" }));

    await user.click(screen.getByRole("button", { name: "Result" }));
    expect(rowIds().at(-1)).toBe("scenario-on-time-cancel");
  });

  it("falls back to All when the chosen set is left with no scenario", async () => {
    const user = userEvent.setup();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const tab = (fix) => (
      <ThemeProvider theme={appTheme}>
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <FixScenariosTab fix={fix} />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>
    );
    const fix = byId("fix-ready-archive");
    const { rerender } = render(tab(fix));
    await user.click(
      await screen.findByRole("tab", { name: "Tests it never saw 2" }),
    );
    expect(rowIds()).toHaveLength(2);

    // The same calls, read with nothing held back: no Tests it never saw tab.
    rerender(
      tab({ ...fix, request: { ...fix.request, held_back_scenario_keys: [] } }),
    );
    expect(
      screen.queryByRole("tab", { name: /Tests it never saw/ }),
    ).toBeNull();
    expect(screen.getByRole("tab", { name: "All 5" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    // The two held-back cases are Other now; the sum still adds up.
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual([
      "All 5",
      "Tests it practised on 1",
      "Other 4",
    ]);
    expect(rowIds()).toHaveLength(5);
  });

  it("numbers each side's trials 1 to n, though each check run starts its own at 1", async () => {
    const user = userEvent.setup();
    const fix = byId("fix-ready-archive");
    wrap(
      <FixScenariosTab
        fix={{
          ...fix,
          check_runs: [
            ...fix.check_runs,
            {
              run_id: "rt-fix-ready-archive",
              test_execution_id: "te-fix-ready-archive-baseline2",
              label: "baseline-r2",
              state: "completed",
            },
          ],
        }}
      />,
    );
    await user.click(await screen.findByTestId("scenario-on-time-cancel"));
    const drawer = within(await screen.findByTestId("scenario-compare"));
    expect(
      drawer.getAllByText(/^Trial \d+$/).map((t) => t.textContent),
    ).toEqual([
      "Trial 1",
      "Trial 2",
      "Trial 3",
      "Trial 4",
      "Trial 5",
      "Trial 6",
      "Trial 1",
      "Trial 2",
      "Trial 3",
    ]);
  });

  it("opens a scenario's calls before the change beside the candidate's", async () => {
    const user = userEvent.setup();
    wrap(<FixScenariosTab fix={byId("fix-ready-archive")} />);
    await user.click(await screen.findByTestId("scenario-on-time-cancel"));
    const drawer = within(await screen.findByTestId("scenario-compare"));
    expect(
      drawer.getByText("Broke · before the change and with Candidate 3"),
    ).toBeInTheDocument();
    expect(drawer.getByText("Before the change")).toBeInTheDocument();
    expect(drawer.getByText("With Candidate 3")).toBeInTheDocument();
    const before = within(
      drawer.getByTestId(
        "compare-call-te-fix-ready-archive-baseline-on-time-cancel-1",
      ),
    );
    expect(before.getByText("Passed")).toBeInTheDocument();
    const after = within(
      drawer.getByTestId(
        "compare-call-te-fix-ready-archive-c3-on-time-cancel-1",
      ),
    );
    expect(after.getByText("Failed")).toBeInTheDocument();
    expect(after.getByRole("link", { name: "Open call" })).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/env-1/runs/rt-fix-ready-archive/te-fix-ready-archive-c3?rowId=te-fix-ready-archive-c3-on-time-cancel-1",
    );
  });

  it("says the results could not load, and why", async () => {
    const real = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) =>
      /\/calls\/$/.test(url)
        ? Promise.reject({ statusCode: 500 })
        : real(url, config),
    );
    try {
      wrap(<FixScenariosTab fix={byId("fix-ready-archive")} />);
      expect(
        await screen.findByText("Could not load the scenario results"),
      ).toBeInTheDocument();
    } finally {
      axios.get.mockImplementation(real);
    }
  });
});

describe("Relaunched candidates in Cost and Scenarios tabs", () => {
  it.each([true, false])(
    "renders sequential candidate numbers in Cost tab even when candidate 1 has null cost (display_number=%s)",
    (withDisplayNumber) => {
      const fix = byId("fix-ready-archive");
      fix.candidates = [1, 102, 104].map((attempt, idx) => ({
        ...fix.candidates[idx],
        id: `cost-${attempt}`,
        attempt,
        ...(withDisplayNumber ? { display_number: idx + 1 } : {}),
        cost_credits: idx === 0 ? null : (idx + 1) * 10,
      }));
      render(<FixCostTab fix={fix} />);
      const costTable = within(screen.getByTestId("cost-by-candidate"));
      expect(costTable.getByText(/Candidate 2/)).toBeInTheDocument();
      expect(costTable.getByText(/Candidate 3/)).toBeInTheDocument();
      expect(costTable.queryByText(/Candidate 102|Candidate 104/)).toBeNull();
    },
  );

  it.each([true, false])(
    "renders sequential candidate numbers in Scenarios tab compare drawer (display_number=%s)",
    async (withDisplayNumber) => {
      const user = userEvent.setup();
      const fix = structuredClone(byId("fix-ready-archive"));
      fix.candidates = [1, 102, 104].map((attempt, idx) => ({
        ...fix.candidates[idx],
        attempt,
        ...(withDisplayNumber ? { display_number: idx + 1 } : {}),
      }));
      wrap(<FixScenariosTab fix={fix} candidateId={fix.candidates[1].id} />);
      await user.click(await screen.findByTestId("scenario-on-time-cancel"));
      const drawer = within(await screen.findByTestId("scenario-compare"));
      expect(
        drawer.getByText("Unchanged · before the change and with Candidate 2"),
      ).toBeInTheDocument();
      expect(drawer.getByText("With Candidate 2")).toBeInTheDocument();
    },
  );
});
