/* eslint-disable react/prop-types */
import React, { useState } from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { makeScope, withFilters } from "src/sections/projects/observeScope";
import { palette } from "src/theme/palette";

const fakes = vi.hoisted(() => ({ estimate: vi.fn(), project: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: () => false,
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: (...args) => fakes.project(...args),
}));
vi.mock("../../useJevAvailability", () => ({
  useJevAvailability: () => ({ available: true, isLoading: false }),
}));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  estimateAsk: fakes.estimate,
  useInstantEvals: () => ({ all: [], items: [], isLoading: false }),
}));

import AskComposer from "../AskComposer";

const theme = createTheme({ palette: palette("light") });

// A view of 4 rows: every one is read, with no confirm.
const SMALL = {
  population: 4,
  population_is_lower_bound: false,
  rows_to_read: 4,
  questions: 1,
  credits_estimate: null,
  seconds_estimate: 10,
  needs_confirm: false,
  max_rows: 100000,
  confirm_rows: 5000,
  default_sample_size: null,
  sessions_per_user: null,
  credits_per_answer: null,
  choices: [
    {
      sample_size: null,
      rows_to_read: 4,
      seconds_estimate: 10,
      needs_confirm: false,
      allowed: true,
    },
  ],
};

// A view of 20,000 billed rows: every one is past the confirm size, a
// sample of 1,000 is not.
const BIG = {
  ...SMALL,
  population: 20000,
  rows_to_read: 1000,
  default_sample_size: 1000,
  credits_per_answer: 0.05,
  credit_check: {},
  choices: [
    { sample_size: 1000, rows_to_read: 1000, seconds_estimate: 240 },
    { sample_size: 5000, rows_to_read: 5000, seconds_estimate: 1000 },
    { sample_size: null, rows_to_read: 20000, seconds_estimate: 4000 },
  ],
};

// What each date preset holds, as the server would count it.
const PRESET_COUNTS = {
  Today: 2,
  Yesterday: 3,
  "7D": 4,
  "30D": 900,
  "3M": 2500,
  "6M": 4100,
  "12M": 12000,
};

const scopeFor = (unit) => makeScope({ unit, dateOption: "7D" });
const SCOPES = {
  traces: scopeFor("traces"),
  sessions: scopeFor("sessions"),
};

const STATUS = {
  column_id: "status",
  filter_config: {
    filter_type: "text",
    filter_op: "equals",
    filter_value: "ERROR",
    col_type: "SYSTEM_METRIC",
  },
};

// The page's part: it keeps the scope, and "Narrow" adds a filter to it.
function Stateful({ unit, onAsk }) {
  const [scope, setScope] = useState(SCOPES[unit]);
  return (
    <>
      <button
        type="button"
        onClick={() => setScope((current) => withFilters(current, [STATUS]))}
      >
        Narrow
      </button>
      <AskComposer
        projectId="project-1"
        unit={unit}
        scope={scope}
        onScopeChange={setScope}
        onAsk={onAsk}
      />
    </>
  );
}

function renderComposer({ hub = false, unit = "sessions", onAsk = vi.fn() }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const composer = <Stateful unit={unit} onAsk={onAsk} />;
  render(
    <AuthContext.Provider
      value={{ authenticated: true, user: {}, role: "workspace_member" }}
    >
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            {hub ? (
              <InsightsHubContext.Provider
                value={{
                  inHub: true,
                  projectId: "project-1",
                  setProject: () => {},
                }}
              >
                {composer}
              </InsightsHubContext.Provider>
            ) : (
              composer
            )}
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  return onAsk;
}

// Found again each time: a menu just closed may still hide the page.
const typeQuestion = async (text = "Was it resolved?") =>
  fireEvent.change(
    await screen.findByRole("textbox", { name: "Question 1" }),
    { target: { value: text } },
  );

const clickAsk = async (name) => {
  const ask = await screen.findByRole("button", { name });
  await waitFor(() => expect(ask).toBeEnabled());
  fireEvent.click(ask);
};

const settle = () => new Promise((resolve) => setTimeout(resolve, 400));

beforeEach(() => {
  fakes.estimate.mockReset();
  fakes.estimate.mockResolvedValue(SMALL);
  fakes.project.mockReset();
  fakes.project.mockReturnValue({ data: undefined });
});

describe("date preset counts", () => {
  beforeEach(() => {
    fakes.estimate.mockImplementation(async ({ datePreset }) => ({
      ...SMALL,
      population: PRESET_COUNTS[datePreset] ?? 4,
    }));
  });

  it("are read in the hub only once the date menu opens", async () => {
    renderComposer({ hub: true });
    await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
    await settle();
    // Only the scope's own count so far.
    expect(fakes.estimate).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Past 7D" }));
    await waitFor(() => {
      expect(
        screen.getByRole("menuitem", { name: /Past 30D/ }),
      ).toHaveTextContent("Past 30D900");
      expect(
        screen.getByRole("menuitem", { name: /Past 12M/ }),
      ).toHaveTextContent("Past 12M12,000");
    });
    // One count per preset; a custom range has none.
    expect(fakes.estimate).toHaveBeenCalledTimes(8);
    expect(
      screen.getByRole("menuitem", { name: "Custom range" }),
    ).toHaveTextContent(/^Custom range$/);
    // Each is counted over its own window, with the scope's filters.
    const month = fakes.estimate.mock.calls
      .map(([args]) => args)
      .find((args) => args.datePreset === "30D");
    expect(month).toMatchObject({ projectId: "project-1", unit: "sessions" });
    expect(month.filters).toEqual([
      expect.objectContaining({ column_id: "created_at" }),
    ]);
  });

  it("stop being read once the menu closes, until it opens again", async () => {
    renderComposer({ hub: true });
    await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
    fireEvent.click(screen.getByRole("button", { name: "Past 7D" }));
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalledTimes(8));

    // Picking a preset closes the menu: only the new scope is counted.
    fireEvent.click(screen.getByRole("menuitem", { name: /Past 30D/ }));
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalledTimes(9));
    await settle();
    expect(fakes.estimate).toHaveBeenCalledTimes(9);
    expect(fakes.estimate.mock.calls[8][0].datePreset).toBe("30D");

    // A filter added with the menu closed reads no preset either.
    fireEvent.click(await screen.findByRole("button", { name: "Narrow" }));
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalledTimes(10));
    await settle();
    expect(fakes.estimate).toHaveBeenCalledTimes(10);

    // Opened again, each preset is counted with the new filter.
    fireEvent.click(await screen.findByRole("button", { name: "Past 30D" }));
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalledTimes(17));
    fakes.estimate.mock.calls
      .slice(10)
      .forEach(([args]) => expect(args.filters).toContainEqual(STATUS));
  });

  it("are never read on Observe, whose menu is unchanged", async () => {
    renderComposer({ hub: false });
    await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
    fireEvent.click(screen.getByRole("button", { name: "Past 7D" }));
    await settle();
    expect(fakes.estimate).toHaveBeenCalledTimes(1);
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual([
      "Today",
      "Yesterday",
      "Past 7D",
      "Past 30D",
      "Past 3M",
      "Past 6M",
      "Past 12M",
      "Custom range",
    ]);
  });
});

describe("Categories label presets", () => {
  it("fill a hub question turned to Categories, as chips that can be removed", async () => {
    renderComposer({ hub: true });
    await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
    fireEvent.click(screen.getByRole("button", { name: "Categories" }));

    const labels = ["Resolved", "Handed to a human", "Abandoned", "Unclear"];
    labels.forEach((label) => {
      expect(screen.getByText(label)).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: `Remove ${label}` }),
      ).toBeInTheDocument();
    });
    // Each keeps its definition.
    expect(
      screen.getByRole("textbox", { name: "Definition of Abandoned" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("textbox", { name: "Add a label" }),
    ).toHaveAttribute("placeholder", "Add a label, then Enter");

    fireEvent.click(screen.getByRole("button", { name: "Remove Resolved" }));
    expect(screen.queryByText("Resolved")).toBeNull();
    expect(screen.getByText("Abandoned")).toBeInTheDocument();
  });

  it("are not offered on Observe", async () => {
    renderComposer({ hub: false });
    await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
    fireEvent.click(screen.getByRole("button", { name: "Categories" }));
    expect(screen.queryByText("Resolved")).toBeNull();
    expect(
      screen.getByPlaceholderText("Type a category and press Enter"),
    ).toBeInTheDocument();
  });
});

describe("a run past the confirm size", () => {
  beforeEach(() => fakes.estimate.mockResolvedValue(BIG));

  const askForEveryRow = async () => {
    fireEvent.click(await screen.findByRole("radio", { name: /^All 20,000/ }));
    await typeQuestion();
    await clickAsk("Ask Jev about 20,000 sessions");
  };

  it("is confirmed in a drawer in the hub, with its cost and a sample's", async () => {
    const onAsk = renderComposer({ hub: true });
    await askForEveryRow();
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    expect(
      within(drawer).getByRole("heading", { name: "Read all 20,000 sessions?" }),
    ).toBeInTheDocument();
    expect(within(drawer).getByText(/about 1,000 credits/)).toBeInTheDocument();
    expect(
      within(drawer).getByText(
        "A sample of 1,000: about 50 credits · about 4 min. You can pause or stop it while it runs.",
      ),
    ).toBeInTheDocument();
    // No inline confirm beside the drawer.
    expect(screen.queryByText(/Read 20,000 sessions\?/)).toBeNull();
    expect(onAsk).not.toHaveBeenCalled();

    fireEvent.click(
      within(drawer).getByRole("button", { name: "Read all 20,000" }),
    );
    expect(onAsk).toHaveBeenCalledTimes(1);
    expect(onAsk.mock.calls[0][0]).toMatchObject({
      sampleSize: null,
      confirm: true,
      rows: 20000,
    });
  });

  it("starts a sample from the drawer instead", async () => {
    const onAsk = renderComposer({ hub: true });
    await askForEveryRow();
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    fireEvent.click(
      within(drawer).getByRole("button", { name: "Read a sample" }),
    );
    expect(onAsk).toHaveBeenCalledTimes(1);
    expect(onAsk.mock.calls[0][0]).toMatchObject({
      sampleSize: 1000,
      confirm: false,
      rows: 1000,
    });
  });

  it("goes back without starting", async () => {
    const onAsk = renderComposer({ hub: true });
    await askForEveryRow();
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    fireEvent.click(within(drawer).getByRole("button", { name: "Back" }));
    await waitFor(() =>
      expect(screen.queryByTestId("ask-confirm-drawer")).toBeNull(),
    );
    expect(onAsk).not.toHaveBeenCalled();
  });

  it("stays an inline confirm on Observe", async () => {
    const onAsk = renderComposer({ hub: false });
    await askForEveryRow();
    const start = await screen.findByRole("button", { name: "Start" });
    expect(screen.queryByTestId("ask-confirm-drawer")).toBeNull();
    expect(screen.getByText(/Read 20,000 sessions\?/)).toBeInTheDocument();
    fireEvent.click(start);
    expect(onAsk.mock.calls[0][0]).toMatchObject({
      sampleSize: null,
      confirm: true,
    });
  });
});

describe("what Jev reads", () => {
  const pickRead = async (name) => {
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Jev reads/ }));
    fireEvent.click(await screen.findByRole("option", { name }));
  };

  it("is worded for a call in a hub voice project, with the same payload", async () => {
    fakes.project.mockReturnValue({ data: { source: "simulator" } });
    const onAsk = renderComposer({ hub: true, unit: "traces" });
    await screen.findByRole("button", { name: "Ask Jev about 4 traces" });
    expect(fakes.project).toHaveBeenCalledWith("project-1", true);
    await pickRead(/The whole call/);
    await typeQuestion();
    await clickAsk("Ask Jev about 4 traces");
    expect(onAsk.mock.calls[0][0].reads).toBe("trace_tree");
  });

  it("offers a voice session's transcript only", async () => {
    fakes.project.mockReturnValue({ data: { source: "simulator" } });
    const onAsk = renderComposer({ hub: true, unit: "sessions" });
    await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
    await pickRead(/The transcript only/);
    await typeQuestion();
    await clickAsk("Ask Jev about 4 sessions");
    expect(onAsk.mock.calls[0][0].reads).toBe("transcript");
  });

  it("keeps its own words on Observe, and reads no project there", async () => {
    fakes.project.mockReturnValue({ data: { source: "simulator" } });
    const onAsk = renderComposer({ hub: false, unit: "traces" });
    await screen.findByRole("button", { name: "Ask Jev about 4 traces" });
    expect(fakes.project).toHaveBeenCalledWith("project-1", false);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Jev reads/ }));
    const whole = await screen.findByRole("option", {
      name: /The whole trace/,
    });
    expect(screen.queryByRole("option", { name: /The whole call/ })).toBeNull();
    fireEvent.click(whole);
    await typeQuestion();
    await clickAsk("Ask Jev about 4 traces");
    expect(onAsk.mock.calls[0][0].reads).toBe("trace_tree");
  });
});
