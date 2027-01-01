import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  actionCredits: vi.fn(),
  collect: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: (...args) =>
      args[1]?.action ? mocks.actionCredits(...args) : mocks.post(...args),
    patch: vi.fn(),
    delete: vi.fn(),
  },
  readQuery: vi.fn(),
  endpoints: {
    project: {
      insightsDraft: () => "/tracer/insights/draft/",
      insightsPreview: () => "/tracer/insights/preview/",
      insightsRuns: () => "/tracer/insights/runs/",
      insightsEstimate: () => "/tracer/insights/estimate/",
    },
  },
}));

// The views' filter panel: here it applies a cost filter, as a pick in it
// would.
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ onApply, onClose, currentFilters }) => (
    <div>
      <button
        type="button"
        onClick={() =>
          onApply([
            ...(currentFilters || []),
            {
              field: "total_cost",
              fieldCategory: "system",
              fieldType: "number",
              apiColType: "SYSTEM_METRIC",
              operator: "greater_than",
              value: "2",
            },
          ])
        }
      >
        Pick cost over 2
      </button>
      <button type="button" onClick={onClose}>
        Close panel
      </button>
    </div>
  ),
}));

vi.mock("src/sections/projects/observePopulation", async (importOriginal) => ({
  ...(await importOriginal()),
  collectPopulation: (...args) => mocks.collect(...args),
}));

import NewReport from "../NewReport";

const PROJECT = "1b9823aa-866c-400e-b60e-d99ae498d72a";

// NewReport's scope debounce (useDebouncedValue(countScope, 350) there).
const SCOPE_DEBOUNCE_MS = 350;

const ok = (result) => Promise.resolve({ data: { status: true, result } });

const postsTo = (url) =>
  mocks.post.mock.calls.filter(([called]) => called === url);

const deferred = () => {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
};

const hub = { inHub: true, projectId: PROJECT, setProject: () => {} };

function renderForm({ inHub = true, seed, initialLens = "failures" } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const theme = createTheme({ palette: palette("light"), typography });
  const form = (
    <NewReport
      projectId={PROJECT}
      seed={seed}
      initialLens={initialLens}
      configs={[]}
      onCancel={() => {}}
      onStarted={() => {}}
    />
  );
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          {inHub ? (
            <InsightsHubContext.Provider value={hub}>
              {form}
            </InsightsHubContext.Provider>
          ) : (
            form
          )}
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mocks.actionCredits.mockImplementation(() => ok({ credits_estimate: null }));
  mocks.collect.mockImplementation(({ limit }) =>
    Promise.resolve({
      items: Array.from({ length: Math.min(limit, 108) }, (_, i) => ({
        id: `s${i}`,
      })),
      total: 108,
      totalIsLowerBound: false,
      truncated: false,
    }),
  );
  // The server counts a scope; a run is created with its config.
  mocks.post.mockImplementation((url, body) =>
    url === "/tracer/insights/estimate/"
      ? ok({
          population: body.population_size || 108,
          population_is_lower_bound: false,
          sample_size: Math.min(
            body.sample_size || 300,
            body.population_size || 108,
          ),
        })
      : ok({ run_id: "run-1", config_id: "config-1" }),
  );
});

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe("NewReport in the Insights hub", () => {
  it("labels the unit toggle 'Analyse each'", async () => {
    renderForm();
    expect(await screen.findByText("Analyse each")).toBeInTheDocument();
    expect(screen.queryByText("Read")).toBeNull();
  });

  it("gives the scope in one line, its count first", async () => {
    // The filtered scope holds 7 sessions, counted only when the test says.
    const filtered = deferred();
    const isFiltered = (body) =>
      JSON.stringify(body?.scope || {}).includes("total_cost");
    mocks.post.mockImplementation((url, body) => {
      if (url !== "/tracer/insights/estimate/")
        return ok({ run_id: "run-1", config_id: "config-1" });
      const population = isFiltered(body) ? 7 : 108;
      const answer = () =>
        ok({
          population,
          population_is_lower_bound: false,
          sample_size: Math.min(body.sample_size || 300, population),
        });
      return isFiltered(body) ? filtered.promise.then(answer) : answer();
    });
    renderForm();
    await waitFor(() =>
      expect(screen.getByTestId("report-scope")).toHaveTextContent(
        "108 sessions · Past 7D",
      ),
    );
    // The count shows once: no second "match" total beside it.
    expect(screen.queryByText(/sessions match/)).toBeNull();
    const filteredSent = () =>
      postsTo("/tracer/insights/estimate/").some(([, body]) =>
        isFiltered(body),
      );
    // Until the filtered scope is counted, the previous count is not paired
    // with it: no headline, and the picker keeps its size without "all".
    const expectNoCount = () => {
      expect(screen.queryByTestId("report-scope")).toBeNull();
      expect(screen.getByText("Counting…")).toBeInTheDocument();
      const picker = screen.getByRole("button", {
        name: "Sample size: 300 sessions",
      });
      expect(picker).toBeEnabled();
      expect(picker).not.toHaveTextContent("all");
    };
    // The scope's debounce runs on these timers, so the pause before the
    // filtered scope is counted can be checked. A debounce still pending from
    // the first render is cleared for real, so it cannot fire later.
    vi.useFakeTimers({
      toFake: ["setTimeout", "clearTimeout"],
      shouldClearNativeTimers: true,
    });
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("button", { name: "Pick cost over 2" }));
    fireEvent.click(screen.getByRole("button", { name: "Close panel" }));
    expect(filteredSent()).toBe(false);
    expectNoCount();
    act(() => {
      vi.advanceTimersByTime(SCOPE_DEBOUNCE_MS);
    });
    vi.useRealTimers();
    await waitFor(() => expect(filteredSent()).toBe(true));
    expectNoCount();
    await act(async () => {
      filtered.resolve();
    });
    await waitFor(() =>
      expect(screen.getByTestId("report-scope")).toHaveTextContent(
        "7 sessions · Past 7D · 1 filter",
      ),
    );
    expect(
      screen.getByRole("button", { name: "Sample size: 7 sessions" }),
    ).toHaveTextContent("sessions · all");
  });

  it("reads rows from a topic as sessions in that topic", async () => {
    renderForm({
      seed: {
        population: [{ id: "s1" }, { id: "s2" }, { id: "s3" }],
        unit: "sessions",
        question: "Why do refunds stall?",
        source: "Topics: Refunds",
      },
    });
    expect(await screen.findByTestId("report-scope")).toHaveTextContent(
      "3 sessions in topic Refunds",
    );
    expect(screen.queryByText(/handed over$/)).toBeNull();
  });

  it("forwards sourceWindow into fixed scope for handed-over users and sessions, and ignores topic window", async () => {
    const sourceWindow = ["2026-12-16T00:00:00Z", "2026-12-23T00:00:00Z"];
    const normalized = [
      "2026-12-16T00:00:00.000Z",
      "2026-12-23T00:00:00.000Z",
    ];

    for (const unit of ["users", "sessions"]) {
      const { unmount } = renderForm({
        seed: {
          unit,
          population: [{ id: unit === "users" ? "U1" : "S1" }],
          sourceWindow,
          source: "Weekly",
        },
      });
      const run = await screen.findByRole("button", { name: "Run report" });
      await waitFor(() => expect(run).toBeEnabled());
      const before = postsTo("/tracer/insights/runs/").length;
      fireEvent.click(run);
      await waitFor(() =>
        expect(postsTo("/tracer/insights/runs/")).toHaveLength(before + 1),
      );
      const [, body] = postsTo("/tracer/insights/runs/").at(-1);
      expect(body.scope.preset).toBe("fixed");
      expect(body.scope.window).toEqual(normalized);
      unmount();
    }

    renderForm({
      seed: {
        unit: "sessions",
        population: [{ id: "S2" }],
        window: sourceWindow,
        dateOption: "Custom",
        source: "Topics: Refunds",
      },
    });
    const run = await screen.findByRole("button", { name: "Run report" });
    await waitFor(() => expect(run).toBeEnabled());
    const before = postsTo("/tracer/insights/runs/").length;
    fireEvent.click(run);
    await waitFor(() =>
      expect(postsTo("/tracer/insights/runs/")).toHaveLength(before + 1),
    );
    const [, body] = postsTo("/tracer/insights/runs/").at(-1);
    expect(body.scope.preset).toBe("fixed");
    expect(body.scope).not.toHaveProperty("window");
  });

  it("picks the sample from one big number and runs with it", async () => {
    renderForm();
    const picker = await screen.findByRole("button", {
      name: "Sample size: 108 sessions",
    });
    expect(picker).toHaveTextContent("sessions · all");
    // The sentence beside the old select gives way to the tooltip.
    expect(screen.queryByRole("combobox", { name: "Sample size" })).toBeNull();
    fireEvent.click(picker);
    // As the design lists the sizes: "all" sits beside each that reads all.
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual(["50", "100", "300all", "500all", "1,000all"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "50" }));
    expect(
      await screen.findByRole("button", { name: "Sample size: 50 sessions" }),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(
        postsTo("/tracer/insights/estimate/").some(
          ([, body]) => body.sample_size === 50,
        ),
      ).toBe(true),
    );
    const run = screen.getByRole("button", { name: "Run report" });
    await waitFor(() => expect(run).toBeEnabled());
    fireEvent.click(run);
    await waitFor(() =>
      expect(postsTo("/tracer/insights/runs/")).toHaveLength(1),
    );
    const [[, body]] = postsTo("/tracer/insights/runs/");
    expect(body.sample_size).toBe(50);
    expect(body.config.sample_size).toBe(50);
  });

  it("gives the focused picker the share it reads as its description", async () => {
    const user = userEvent.setup();
    renderForm();
    fireEvent.click(
      await screen.findByRole("button", { name: "Sample size: 108 sessions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "50" }));
    const picker = await screen.findByRole("button", {
      name: "Sample size: 50 sessions",
    });
    // The new size is priced before the picker is reached by keyboard.
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Run report" })).toBeEnabled(),
    );
    act(() => document.activeElement?.blur());
    for (let step = 0; step < 40; step += 1) {
      if (document.activeElement === picker) break;
      await user.tab();
    }
    expect(picker).toHaveFocus();
    await waitFor(() =>
      expect(screen.getByRole("tooltip")).toHaveTextContent(
        "Reads 46% of them, picked at random",
      ),
    );
    expect(picker).toHaveAccessibleDescription(
      "Reads 46% of them, picked at random",
    );
  });

  it("asks for a question before the report can run", async () => {
    renderForm();
    const run = screen.getByRole("button", { name: "Run report" });
    // Runnable with the lens's question, so only clearing it disables Run.
    await waitFor(() => expect(run).toBeEnabled());
    const question = screen.getByLabelText(/Question/);
    fireEvent.change(question, { target: { value: "" } });
    expect(
      await screen.findByText("Add a question to run the report"),
    ).toBeInTheDocument();
    expect(run).toBeDisabled();
    fireEvent.change(question, {
      target: { value: "Where do users get stuck?" },
    });
    await waitFor(() => expect(run).toBeEnabled());
    expect(screen.queryByText("Add a question to run the report")).toBeNull();
  });

  it("keeps Sessions and Users off on a project without sessions", async () => {
    mocks.collect.mockImplementation(({ unit, limit }) =>
      Promise.resolve({
        items:
          unit === "sessions"
            ? []
            : Array.from({ length: Math.min(limit, 5) }, (_, i) => ({
                id: `t${i}`,
              })),
        total: unit === "sessions" ? 0 : 5,
        totalIsLowerBound: false,
        truncated: false,
      }),
    );
    renderForm({ initialLens: "usage" });
    const group = await screen.findByRole("group", { name: "Analyse each" });
    await waitFor(() =>
      expect(
        within(group).getByRole("button", { name: "Sessions" }),
      ).toBeDisabled(),
    );
    expect(within(group).getByRole("button", { name: "Users" })).toBeDisabled();
    expect(
      within(group).getByRole("button", { name: "Traces" }),
    ).not.toBeDisabled();
  });

  it("reads users only for Personas", async () => {
    renderForm({ initialLens: "personas" });
    const group = await screen.findByRole("group", { name: "Analyse each" });
    expect(
      within(group).getByRole("button", { name: "Traces" }),
    ).toBeDisabled();
    expect(
      within(group).getByRole("button", { name: "Sessions" }),
    ).toBeDisabled();
    expect(
      within(group).getByRole("button", { name: "Users" }),
    ).not.toBeDisabled();
  });

  it("runs a before/after report with the two groups it compares", async () => {
    const compare = {
      a: {
        label: "Prompt v2.4",
        window: ["2026-11-25T00:00:00.000Z", "2026-11-28T00:00:00.000Z"],
      },
      b: {
        label: "earlier versions",
        window: ["2026-11-22T00:00:00.000Z", "2026-11-25T00:00:00.000Z"],
      },
    };
    renderForm({
      seed: {
        unit: "sessions",
        source: "Change explanation",
        title: "Why did Refund status drop?",
        question:
          "What do Prompt v2.4 sessions do differently from earlier versions?",
        dateOption: "Custom",
        window: ["2026-11-22T00:00:00.000Z", "2026-11-28T00:00:00.000Z"],
        compare,
      },
    });
    expect(await screen.findByTestId("report-groups")).toHaveTextContent(
      /^Compares Prompt v2\.4 \(.+\) with earlier versions \(.+\)$/,
    );
    const run = screen.getByRole("button", { name: "Run report" });
    await waitFor(() => expect(run).toBeEnabled());
    fireEvent.click(run);
    await waitFor(() =>
      expect(postsTo("/tracer/insights/runs/")).toHaveLength(1),
    );
    const [[, body]] = postsTo("/tracer/insights/runs/");
    expect(body.scope.compare).toEqual(compare);
  });

  it("keeps Run report off, saying why, where reports can't run", async () => {
    const reason =
      "Insights couldn't use Future AGI's managed models: they need an Enterprise license.";
    mocks.post.mockImplementation((url, body) =>
      url === "/tracer/insights/estimate/"
        ? ok({
            population: 108,
            population_is_lower_bound: false,
            sample_size: Math.min(body.sample_size || 300, 108),
            setup_problem: { code: "license", message: reason },
          })
        : ok({ run_id: "run-1", config_id: "config-1" }),
    );
    renderForm();
    expect(await screen.findByText(reason)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run report" })).toBeDisabled();
    // What the run would take still shows beside the reason, as the
    // design's footer keeps its time line.
    await waitFor(() =>
      expect(screen.getByTestId("report-blocked-estimate")).toHaveTextContent(
        /^about \d+ minutes · it keeps running if you leave$/,
      ),
    );
    // The reason stands even with the question cleared: it is what keeps
    // Run report off. The empty question then says so under the field
    // (it was hidden behind the reason before), so both show.
    fireEvent.change(screen.getByLabelText(/Question/), {
      target: { value: "" },
    });
    expect(screen.getByText(reason)).toBeInTheDocument();
    expect(
      screen.getByText("Add a question to run the report"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/Question/)).toHaveAttribute(
      "aria-invalid",
      "true",
    );
    // No run was started.
    expect(postsTo("/tracer/insights/runs/")).toHaveLength(0);
  });

  // As the prototype: a project with no sessions or users reads traces,
  // Personas included, so the locked units and the count agree.
  it("keeps Personas on Traces on a project without sessions", async () => {
    mocks.collect.mockImplementation(({ unit, limit }) =>
      Promise.resolve({
        items:
          unit === "sessions"
            ? []
            : Array.from({ length: Math.min(limit, 5) }, (_, i) => ({
                id: `t${i}`,
              })),
        total: unit === "sessions" ? 0 : 5,
        totalIsLowerBound: false,
        truncated: false,
      }),
    );
    renderForm({ initialLens: "personas" });
    const group = await screen.findByRole("group", { name: "Analyse each" });
    // Read afresh each time: a locked unit's button is remounted once its
    // lock (and the tooltip around it) goes.
    const traces = () => within(group).getByRole("button", { name: "Traces" });
    await waitFor(() =>
      expect(traces()).toHaveAttribute("aria-pressed", "true"),
    );
    expect(traces()).not.toBeDisabled();
    expect(within(group).getByRole("button", { name: "Users" })).toBeDisabled();
    expect(
      within(group).getByRole("button", { name: "Sessions" }),
    ).toBeDisabled();
    await waitFor(() =>
      expect(postsTo("/tracer/insights/estimate/").length).toBeGreaterThan(0),
    );
    // Never counted as users the project doesn't have.
    expect(
      postsTo("/tracer/insights/estimate/").map(([, body]) => body.unit),
    ).not.toContain("users");
  });

  it("explains when none of the sampled examples could be read during Draft with AI", async () => {
    mocks.post.mockImplementation((url, body) => {
      if (url === "/tracer/insights/estimate/") {
        return ok({
          population: body.population_size || 108,
          population_is_lower_bound: false,
          sample_size: Math.min(
            body.sample_size || 300,
            body.population_size || 108,
          ),
        });
      }
      if (url === "/tracer/insights/draft/") {
        return ok({
          name: "Generic draft",
          question: "What are users asking?",
          attributes: [],
          examples_read: 0,
        });
      }
      return ok({ run_id: "run-1", config_id: "config-1" });
    });
    renderForm();
    const draftButton = await screen.findByRole("button", {
      name: "Draft with AI",
    });
    await waitFor(() => expect(draftButton).toBeEnabled());
    fireEvent.click(draftButton);
    expect(
      await screen.findByText(
        "None of the sampled examples could be read, so this draft is generic. Review the fields before running.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Drafted from 5/)).toBeNull();
  });

  it("shows the server examples_read count after Draft with AI", async () => {
    mocks.post.mockImplementation((url, body) => {
      if (url === "/tracer/insights/estimate/") {
        return ok({
          population: body.population_size || 108,
          population_is_lower_bound: false,
          sample_size: Math.min(
            body.sample_size || 300,
            body.population_size || 108,
          ),
        });
      }
      if (url === "/tracer/insights/draft/") {
        return ok({
          name: "Sampled draft",
          question: "Where did the agent fail?",
          attributes: [],
          examples_read: 3,
        });
      }
      return ok({ run_id: "run-1", config_id: "config-1" });
    });
    renderForm();
    const draftButton = await screen.findByRole("button", {
      name: "Draft with AI",
    });
    await waitFor(() => expect(draftButton).toBeEnabled());
    fireEvent.click(draftButton);
    expect(
      await screen.findByText(
        "Drafted from 3 real examples. Review the fields before running.",
      ),
    ).toBeInTheDocument();
  });

  it("falls back to DRAFT_EXAMPLES when examples_read is omitted", async () => {
    mocks.post.mockImplementation((url, body) => {
      if (url === "/tracer/insights/estimate/") {
        return ok({
          population: body.population_size || 108,
          population_is_lower_bound: false,
          sample_size: Math.min(
            body.sample_size || 300,
            body.population_size || 108,
          ),
        });
      }
      if (url === "/tracer/insights/draft/") {
        return ok({
          name: "Legacy draft",
          question: "Where did the agent fail?",
          attributes: [],
        });
      }
      return ok({ run_id: "run-1", config_id: "config-1" });
    });
    renderForm();
    const draftButton = await screen.findByRole("button", {
      name: "Draft with AI",
    });
    await waitFor(() => expect(draftButton).toBeEnabled());
    fireEvent.click(draftButton);
    expect(
      await screen.findByText(
        "Drafted from 5 real examples. Review the fields before running.",
      ),
    ).toBeInTheDocument();
  });
});

describe("NewReport on the Observe page", () => {
  it("keeps the Read label, the sample select and its blocker copy", async () => {
    renderForm({ inHub: false });
    expect(await screen.findByText("Read")).toBeInTheDocument();
    expect(screen.queryByText("Analyse each")).toBeNull();
    expect(
      screen.getByRole("combobox", { name: "Sample size" }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("report-scope")).toBeNull();
    expect(
      (await screen.findAllByText(/Analysing all 108 sessions/)).length,
    ).toBeGreaterThan(0);
    fireEvent.change(screen.getByLabelText(/Question/), {
      target: { value: "" },
    });
    expect(
      await screen.findByText("Write the question this report should answer."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Add a question to run the report")).toBeNull();
  });
});
