import type { ReactElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

import { fixtureFixRun } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";
import type { AgentFixRunDetailApi } from "src/generated/api-contracts/api.schemas";

const amendMock = vi.hoisted(() => ({
  mutateAsync: vi.fn(),
  isPending: false,
}));

vi.mock("src/api/simulate-environments/scenariosHooks", () => ({
  useAmendScenarios: () => amendMock,
}));

const { default: KeepAsMustPassBar } = await import("../KeepAsMustPassBar");

const appTheme = createTheme({
  palette: { ...palette("light"), mode: "light" },
});

function renderBar(ui: ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <ThemeProvider theme={appTheme}>
      <QueryClientProvider client={client}>
        <SnackbarProvider>{ui}</SnackbarProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  amendMock.mutateAsync.mockReset().mockResolvedValue({
    receipts: [{ scenario: "late-cancel", outcome: "applied" }],
  });
  amendMock.isPending = false;
});

describe("KeepAsMustPassBar (C7)", () => {
  it("renders nothing when the winner is not shipped yet", () => {
    const fix = structuredClone(
      fixtureFixRun("fix-ready-github"),
    ) as AgentFixRunDetailApi;
    const { container } = renderBar(<KeepAsMustPassBar fix={fix} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("offers Keep as must-pass after PR opened, amends scenarios with must_pass=true, and shows confirmed state", async () => {
    const user = userEvent.setup();
    const fix = structuredClone(
      fixtureFixRun("fix-ready-github"),
    ) as AgentFixRunDetailApi;
    fix.request = {
      ...fix.request,
      target_scenario_keys: ["late-cancel", "refund-window"],
    };
    const winner = fix.candidates!.find((c) => c.outcome === "winner")!;
    winner.pull_request_url = "https://github.com/acme/agent/pull/42";

    renderBar(<KeepAsMustPassBar fix={fix} />);
    expect(screen.getByTestId("keep-as-must-pass-bar")).toHaveTextContent(
      "Keep 2 scenarios from this Epoch as must-pass",
    );

    await user.click(screen.getByRole("button", { name: "Keep as must-pass" }));
    await waitFor(() => expect(amendMock.mutateAsync).toHaveBeenCalledTimes(1));
    expect(amendMock.mutateAsync).toHaveBeenCalledWith({
      rework: false,
      changes: [
        {
          op: "set_field",
          scenarios: ["late-cancel", "refund-window"],
          field: "must_pass",
          value: true,
        },
      ],
    });
    expect(
      await screen.findByText("Kept 2 scenarios from this Epoch as must-pass"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Keep as must-pass" }),
    ).not.toBeInTheDocument();
  });

  it("also appears when an uploaded agent winner is made default", () => {
    const fix = structuredClone(
      fixtureFixRun("fix-ready-shipped"),
    ) as AgentFixRunDetailApi;
    renderBar(<KeepAsMustPassBar fix={fix} />);
    expect(screen.getByTestId("keep-as-must-pass-bar")).toBeInTheDocument();
  });
});
