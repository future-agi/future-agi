import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import Findings from "../Findings";
import { ReportProvider } from "../reportContext";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../insightsApi", () => ({ useRunUnit: vi.fn(() => ({})) }));

const theme = createTheme({ palette: palette("light"), typography });

const report = {
  runId: "run-1",
  categoriesById: new Map(),
  refIndex: new Map(),
  previews: new Map(),
  colorOf: () => "gray",
  openCategory: () => {},
  openExample: () => {},
};

const renderFindings = ({ inHub, data, engine }) =>
  render(
    <ThemeProvider theme={theme}>
      <InsightsHubContext.Provider
        value={{ inHub, projectId: "project-1", setProject: () => {} }}
      >
        <ReportProvider value={report}>
          <Findings summary={data} engine={engine} />
        </ReportProvider>
      </InsightsHubContext.Provider>
    </ThemeProvider>,
  );

describe("Findings unverified empty state", () => {
  it.each([true, false])(
    "shows could-not-be-verified copy with held-back count when v2 verification fails (inHub=%s)",
    (inHub) => {
      renderFindings({
        inHub,
        engine: { kind: "omega", contract: "insights-agent/v2" },
        data: {
          title: "t",
          findings: [],
          key_points: [],
          status: "unverified",
          verification: { status: "failed", reason: "claims_rejected" },
          unverified: {
            status: "failed",
            findings: [
              { headline: "Checkout fails for 40% of users", severity: "high" },
              { headline: "Timeouts spike on retry", severity: "medium" },
            ],
          },
        },
      });

      expect(
        screen.getByText(/could not be verified \(2 held back\)/i),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/found nothing it could state with numbers/i),
      ).toBeNull();
    },
  );

  it("shows could-not-be-verified copy without count when verification failed with no unverified list", () => {
    renderFindings({
      inHub: true,
      engine: { kind: "omega", contract: "insights-agent/v2" },
      data: {
        findings: [],
        key_points: [],
        status: "unverified",
        verification: { status: "failed" },
      },
    });

    expect(
      screen.getByText(/the summary findings could not be verified\./i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/held back/i)).toBeNull();
  });

  it("keeps the found-nothing empty state for genuinely empty verified summaries", () => {
    renderFindings({
      inHub: true,
      engine: { kind: "omega", contract: "insights-agent/v2" },
      data: {
        findings: [],
        key_points: [],
        status: "verified",
        verification: { status: "verified" },
      },
    });

    expect(
      screen.getByText(/the summary found nothing it could state with numbers/i),
    ).toBeInTheDocument();
  });
});
