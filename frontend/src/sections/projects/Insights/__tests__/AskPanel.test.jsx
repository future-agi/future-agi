import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/runPermission", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanStartRuns: () => true,
}));
// Questions can be asked here; pricing is covered in InsightsView.test.jsx.
vi.mock("../insightsApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useActionCredits: () => ({ isSuccess: true, isFetching: false, data: {} }),
}));
vi.mock("../ActionCreditNote", () => ({ default: () => null }));

import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import AskPanel from "../AskPanel";
import { ReportProvider } from "../reportContext";

const theme = createTheme({ palette: palette("light") });
const RUN = {
  id: "ask-panel-run",
  project_id: "p1",
  unit: "sessions",
  analysed_count: 40,
  result: { totals: { count: 40 } },
};
const REPORT = {
  refIndex: new Map(),
  categoriesById: new Map(),
  colorOf: () => undefined,
  openCategory: vi.fn(),
};

function renderPanel(inHub) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <InsightsHubContext.Provider
          value={{ inHub, projectId: "p1", hasReports: true }}
        >
          <ReportProvider value={REPORT}>
            <AskPanel run={RUN} lens="failures" />
          </ReportProvider>
        </InsightsHubContext.Provider>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  globalThis.sessionStorage?.clear();
});

describe("the suggested questions", () => {
  it("are pills in the hub", () => {
    renderPanel(true);
    expect(
      screen.getByRole("button", { name: "Which users are hit hardest?" }),
    ).toHaveStyle({ borderRadius: "999px" });
  });

  it("keep their corners in Observe", () => {
    renderPanel(false);
    expect(
      screen.getByRole("button", { name: "Which users are hit hardest?" }),
    ).toHaveStyle({ borderRadius: "6px" });
  });
});

describe("the composer", () => {
  // As the design's composer says: the answers come from the report alone.
  it("says its answers come from this report only", async () => {
    renderPanel(true);
    fireEvent.mouseOver(
      screen.getByRole("img", { name: "Where answers come from" }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Answered from this report only. To check one thing in every session, use the Ask tab.",
    );
  });
});
