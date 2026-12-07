import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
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

const ok = (result) => Promise.resolve({ data: { status: true, result } });

const postsTo = (url) =>
  mocks.post.mock.calls.filter(([called]) => called === url);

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
  vi.clearAllMocks();
});

describe("NewReport in the Insights hub", () => {
  it("labels the unit toggle 'Analyse each'", async () => {
    renderForm();
    expect(await screen.findByText("Analyse each")).toBeInTheDocument();
    expect(screen.queryByText("Read")).toBeNull();
  });

  it("gives the scope in one line, its count first", async () => {
    renderForm();
    await waitFor(() =>
      expect(screen.getByTestId("report-scope")).toHaveTextContent(
        "108 sessions · Past 7D",
      ),
    );
    // The count shows once: no second "match" total beside it.
    expect(screen.queryByText(/sessions match/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("button", { name: "Pick cost over 2" }));
    fireEvent.click(screen.getByRole("button", { name: "Close panel" }));
    await waitFor(() =>
      expect(screen.getByTestId("report-scope")).toHaveTextContent(
        "108 sessions · Past 7D · 1 filter",
      ),
    );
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

  it("picks the sample from one big number and runs with it", async () => {
    renderForm();
    const picker = await screen.findByRole("button", {
      name: "Sample size: 108 sessions",
    });
    expect(picker).toHaveTextContent("sessions · all");
    // The sentence beside the old select gives way to the tooltip.
    expect(screen.queryByRole("combobox", { name: "Sample size" })).toBeNull();
    fireEvent.click(picker);
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual(["50", "100", "300 · all", "500 · all", "1,000 · all"]);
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

  it("asks for a question before the report can run", async () => {
    renderForm();
    fireEvent.change(await screen.findByLabelText(/Question/), {
      target: { value: "" },
    });
    expect(
      await screen.findByText("Add a question to run the report"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run report" })).toBeDisabled();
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
