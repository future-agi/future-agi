/* eslint-disable react/prop-types */
import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";

const fakes = vi.hoisted(() => ({ estimate: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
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
}));

import { setInsightsHubOverride } from "src/sections/insights-hub/insightsHubFlag";
import { setWhyExplainerOverride } from "src/sections/insights-hub/why/whyExplainerFlag";
import { askSeed } from "src/sections/insights-hub/why/whyApi";
import {
  MODEL_EVENT,
  explanation,
} from "src/sections/insights-hub/why/__tests__/whyFixtures";
import AskComposer from "../AskComposer";
import { seedScope } from "../askScope";

const theme = createTheme({ palette: palette("light") });
const QUESTION = "Did replies change after Prompt v2.4?";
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

// Where Back lands.
function Landed() {
  const { pathname } = useLocation();
  return <div data-testid="landed">{pathname}</div>;
}

function renderComposer(seed) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <AuthContext.Provider
      value={{ authenticated: true, user: {}, role: "workspace_member" }}
    >
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={["/ask"]}>
            <Routes>
              <Route
                path="/ask"
                element={
                  <AskComposer
                    projectId="p1"
                    unit="traces"
                    seed={seed}
                    scope={seedScope(seed, "traces")}
                    onScopeChange={() => {}}
                    onAsk={() => {}}
                  />
                }
              />
              <Route path="*" element={<Landed />} />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
}

const flags = (on) => {
  setInsightsHubOverride(on);
  setWhyExplainerOverride(on);
};
const banner = () => screen.queryByTestId("from-explanation");

beforeEach(() => {
  fakes.estimate.mockReset();
  fakes.estimate.mockResolvedValue(ESTIMATE);
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("Ask opened from a change explanation", () => {
  it("names the explanation and the split by prompt version", async () => {
    flags(true);
    renderComposer(askSeed(explanation(), QUESTION));
    const question = await screen.findByRole("textbox", { name: "Question 1" });
    expect(question).toHaveValue(QUESTION);
    expect(banner()).toHaveTextContent(
      "From the explanation: Why did Task completion drop? · split by prompt version",
    );
  });

  it("names the split by model when a model leads", () => {
    flags(true);
    const leads = explanation({ result: { cause_event_id: MODEL_EVENT } });
    renderComposer(askSeed(leads, QUESTION));
    expect(banner()).toHaveTextContent(
      "From the explanation: Why did Task completion drop? · split by model",
    );
  });

  it("names the day it splits at when no version or model leads", () => {
    flags(true);
    const noLead = explanation({ result: { cause_event_id: null } });
    renderComposer(askSeed(noLead, QUESTION));
    expect(banner()).toHaveTextContent(
      "From the explanation: Why did Task completion drop? · split at Nov 24",
    );
  });

  it("goes back to the explanation", () => {
    flags(true);
    renderComposer(askSeed(explanation(), QUESTION));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByTestId("landed")).toHaveTextContent(
      "/dashboard/insights/p1/reports/why/e1",
    );
  });

  it("follows the seed's own back link when it has one", () => {
    flags(true);
    const seed = {
      ...askSeed(explanation(), QUESTION),
      back: { label: "Back", href: "/dashboard/insights/p1/reports" },
    };
    renderComposer(seed);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByTestId("landed")).toHaveTextContent(
      "/dashboard/insights/p1/reports",
    );
  });

  it("shows no banner with the explainer flag off", () => {
    flags(false);
    renderComposer(askSeed(explanation(), QUESTION));
    expect(banner()).toBeNull();
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
  });

  it("shows no banner for a seed from anywhere else", () => {
    flags(true);
    renderComposer({ unit: "traces", label: "Past 7D", source: "Traces" });
    expect(banner()).toBeNull();
  });
});
