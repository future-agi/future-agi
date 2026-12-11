/* eslint-disable react/prop-types */
import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";

// Ask's ways into change explanations: the "Why did a number change?"
// suggestion in the composer and the template in the rail, both opening
// the list. Only in the Insights hub with the whyExplainer flag on, on a
// project with a Reports tab, with the Insights licence.

const fakes = vi.hoisted(() => ({ estimate: vi.fn(), denied: new Set() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: (feature) => ({
    allowed: !fakes.denied.has(feature),
    reasonCode: null,
    isLoading: false,
    isError: false,
  }),
  useFeatureDenied: (feature) => fakes.denied.has(feature),
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
}));
vi.mock("../../useJevAvailability", () => ({
  useJevAvailability: () => ({ available: true, isLoading: false }),
}));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  estimateAsk: fakes.estimate,
  useInstantEvals: () => ({ all: [], items: [], isLoading: false }),
  useInstantEvalHistory: () => ({
    runs: [],
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

import { CAPABILITY } from "src/hooks/useCapabilities";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { setInsightsHubOverride } from "src/sections/insights-hub/insightsHubFlag";
import { setWhyExplainerOverride } from "src/sections/insights-hub/why/whyExplainerFlag";
import AskComposer from "../AskComposer";
import AskRail from "../AskRail";

const theme = createTheme({ palette: palette("light") });
const PROJECT = "1b9823aa-866c-400e-b60e-d99ae498d72a";
const LIST = `/dashboard/insights/${PROJECT}/reports/why`;
const ESTIMATE = {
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

function Opened() {
  const location = useLocation();
  return (
    <div data-testid="opened" data-path={location.pathname}>
      {JSON.stringify(location.state ?? null)}
    </div>
  );
}

// The Ask tab of one project, in the hub or not. A voice project's hub has
// no Reports tab.
function renderAsk(ui, { inHub = true, hasReports = true } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const page = inHub ? (
    <InsightsHubContext.Provider
      value={{ inHub: true, projectId: PROJECT, hasReports, setProject() {} }}
    >
      {ui}
    </InsightsHubContext.Provider>
  ) : (
    ui
  );
  return render(
    <AuthContext.Provider
      value={{ authenticated: true, user: {}, role: "workspace_member" }}
    >
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={["/ask"]}>
            <Routes>
              <Route path="/ask" element={page} />
              <Route
                path="/dashboard/insights/:id/reports/*"
                element={<Opened />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
}

const rail = (
  <AskRail
    projectId={PROJECT}
    configsById={{}}
    onToggle={vi.fn()}
    onNew={vi.fn()}
    onOpen={vi.fn()}
  />
);

const composer = (
  <AskComposer
    projectId={PROJECT}
    unit="sessions"
    scope={{ filters: [], dateOption: "7D" }}
    onScopeChange={() => {}}
    onAsk={() => {}}
  />
);

beforeEach(() => {
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  fakes.denied = new Set();
  fakes.estimate.mockReset();
  fakes.estimate.mockResolvedValue(ESTIMATE);
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("Ask's rail, in the hub with the whyExplainer flag on", () => {
  it("offers the template, opening the list from Ask", () => {
    renderAsk(rail);
    const section = screen.getByTestId("why-ask-template");
    expect(
      within(section).getByRole("heading", { name: "Start from a template" }),
    ).toBeInTheDocument();
    const row = within(section).getByTestId("why-template");
    expect(row).toHaveTextContent("Why did a number change?");
    expect(row).toHaveAttribute("href", LIST);
    fireEvent.click(row);
    const opened = screen.getByTestId("opened");
    expect(opened).toHaveAttribute("data-path", LIST);
    expect(JSON.parse(opened.textContent)).toEqual({ from: "ask" });
  });

  it("hides the template while a search is typed", () => {
    renderAsk(rail);
    expect(screen.getByTestId("why-ask-template")).toBeInTheDocument();
    fireEvent.change(
      screen.getByRole("textbox", { name: "Search past questions" }),
      { target: { value: "refund" } },
    );
    expect(screen.queryByTestId("why-ask-template")).toBeNull();
  });
});

describe("Ask's composer, in the hub with the whyExplainer flag on", () => {
  it("offers the suggestion chip, opening the list", async () => {
    renderAsk(composer);
    await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
    const chip = screen.getByTestId("why-ask-chip");
    expect(chip).toHaveTextContent("Why did a number change?");
    expect(chip).toHaveAttribute("href", LIST);
  });

  it("opens the list from Ask when clicked", async () => {
    renderAsk(composer);
    await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
    fireEvent.click(screen.getByTestId("why-ask-chip"));
    const opened = screen.getByTestId("opened");
    expect(opened).toHaveAttribute("data-path", LIST);
    expect(JSON.parse(opened.textContent)).toEqual({ from: "ask" });
  });
});

describe("With the flag off, or outside the hub", () => {
  it.each([
    ["in the hub with the flag off", { inHub: true, flag: false }],
    ["in the hub with the hub flag off", { inHub: true, hub: false }],
    ["outside the hub with the flag on", { inHub: false, flag: true }],
  ])(
    "shows no template in the rail %s",
    (_label, { inHub, flag = true, hub = true }) => {
      setInsightsHubOverride(hub);
      setWhyExplainerOverride(flag);
      renderAsk(rail, { inHub });
      expect(screen.getByText("No questions yet")).toBeInTheDocument();
      expect(screen.queryByTestId("why-ask-template")).toBeNull();
      expect(screen.queryByText("Why did a number change?")).toBeNull();
    },
  );

  it.each([
    ["in the hub with the flag off", { inHub: true, flag: false }],
    ["in the hub with the hub flag off", { inHub: true, hub: false }],
    ["outside the hub with the flag on", { inHub: false, flag: true }],
  ])(
    "shows no chip in the composer %s",
    async (_label, { inHub, flag = true, hub = true }) => {
      setInsightsHubOverride(hub);
      setWhyExplainerOverride(flag);
      renderAsk(composer, { inHub });
      await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
      expect(screen.getByText("Try one")).toBeInTheDocument();
      expect(screen.queryByTestId("why-ask-chip")).toBeNull();
      expect(screen.queryByText("Why did a number change?")).toBeNull();
    },
  );
});

// The list is a page of the Reports tab: a project without that tab, or a
// plan without Insights, gets no way to it from Ask.
describe("Without a Reports tab, or without the Insights licence", () => {
  const cases = [
    ["a voice project, which has no Reports tab", { hasReports: false }],
    ["Ask allowed and Insights denied", { denied: [CAPABILITY.INSIGHTS] }],
  ];

  it.each(cases)(
    "shows no template in the rail for %s",
    (_label, { hasReports = true, denied = [] }) => {
      fakes.denied = new Set(denied);
      renderAsk(rail, { hasReports });
      expect(screen.getByText("No questions yet")).toBeInTheDocument();
      expect(screen.queryByTestId("why-ask-template")).toBeNull();
      expect(screen.queryByText("Why did a number change?")).toBeNull();
    },
  );

  it.each(cases)(
    "shows no chip in the composer for %s",
    async (_label, { hasReports = true, denied = [] }) => {
      fakes.denied = new Set(denied);
      renderAsk(composer, { hasReports });
      await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
      expect(screen.getByText("Try one")).toBeInTheDocument();
      expect(screen.queryByTestId("why-ask-chip")).toBeNull();
      expect(screen.queryByText("Why did a number change?")).toBeNull();
    },
  );
});
