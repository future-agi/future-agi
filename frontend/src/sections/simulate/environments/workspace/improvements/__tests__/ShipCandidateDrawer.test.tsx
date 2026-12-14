import type { ReactElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

import { fixtureFixRun } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";
import type { AgentFixRunDetailApi } from "src/generated/api-contracts/api.schemas";

const patchApi = vi.hoisted(() => ({
  fetch: vi.fn(),
  download: vi.fn(),
}));

vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => {
  const actual =
    await importOriginal<
      typeof import("src/api/simulate-environments/fixRuns")
    >();
  return {
    ...actual,
    fetchCandidatePatch: (...args: unknown[]) => patchApi.fetch(...args),
  };
});

vi.mock("../downloadText", () => ({
  downloadText: (...args: unknown[]) => patchApi.download(...args),
}));

const { default: ShipCandidateDrawer } = await import("../ShipCandidateDrawer");

const appTheme = createTheme({
  palette: { ...palette("light"), mode: "light" },
});

function renderDrawer(ui: ReactElement) {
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

const SAMPLE_DIFF = [
  "--- a/instructions.md",
  "+++ b/instructions.md",
  "@@ -1,2 +1,3 @@",
  "-Old line",
  "+New line 1",
  "+New line 2",
].join("\n");

beforeEach(() => {
  patchApi.fetch.mockReset().mockResolvedValue(SAMPLE_DIFF);
  patchApi.download.mockReset();
});

describe("ShipCandidateDrawer", () => {
  it("shows candidate title, destination, file diff summary, and Or ship it yourself patch download", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const fix = structuredClone(
      fixtureFixRun("fix-ready-github"),
    ) as AgentFixRunDetailApi & {
      agent: NonNullable<AgentFixRunDetailApi["agent"]> & {
        repository?: string;
      };
    };
    fix.agent = { ...fix.agent, repository: "acme/support-agent" };
    const winner = fix.candidates!.find((c) => c.outcome === "winner")!;

    renderDrawer(
      <ShipCandidateDrawer
        fix={fix}
        winner={winner}
        open
        onClose={vi.fn()}
        onConfirm={onConfirm}
      />,
    );

    const drawer = screen.getByTestId("ship-candidate-drawer");
    expect(within(drawer).getByText("Ship Candidate 3")).toBeInTheDocument();
    expect(within(drawer).getByText("acme/support-agent")).toBeInTheDocument();
    expect(
      await within(drawer).findByText("instructions.md"),
    ).toBeInTheDocument();
    expect(within(drawer).getByText("Or ship it yourself")).toBeInTheDocument();

    await user.click(
      within(drawer).getByRole("button", { name: "Download patch" }),
    );
    await waitFor(() => expect(patchApi.download).toHaveBeenCalledTimes(1));
    expect(patchApi.download).toHaveBeenCalledWith(
      `fix-${fix.id}-attempt-3.patch`,
      SAMPLE_DIFF,
    );

    await user.click(
      within(drawer).getByRole("button", { name: "Open pull request" }),
    );
    expect(onConfirm).toHaveBeenCalledWith(undefined);
  });

  it("requires an override reason when shipping an overridable must-pass refusal", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const fix = structuredClone(
      fixtureFixRun("fix-ready-archive"),
    ) as AgentFixRunDetailApi;
    const winner = fix.candidates!.find((c) => c.outcome === "winner")!;
    winner.override = {
      allowed: true,
      regressions: ["on-time-cancel: escalated"],
      reason: "",
      by: null,
      at: null,
    };

    renderDrawer(
      <ShipCandidateDrawer
        fix={fix}
        winner={winner}
        open
        onClose={vi.fn()}
        onConfirm={onConfirm}
      />,
    );

    const drawer = screen.getByTestId("ship-candidate-drawer");
    expect(
      within(drawer).getByTestId("ship-override-section"),
    ).toBeInTheDocument();
    expect(
      within(drawer).getByText("on-time-cancel: escalated"),
    ).toBeInTheDocument();

    const submit = within(drawer).getByRole("button", { name: "Make default" });
    expect(submit).toBeDisabled();

    await user.type(
      within(drawer).getByRole("textbox", { name: "Override reason" }),
      "Known flaky scenario, safe to ship",
    );
    expect(submit).toBeEnabled();

    await user.click(submit);
    expect(onConfirm).toHaveBeenCalledWith(
      "Known flaky scenario, safe to ship",
    );
  });

  it.each([true, false])(
    "uses sequential display number for relaunched winner candidate (display_number=%s)",
    async (withDisplayNumber) => {
      const user = userEvent.setup();
      const baseFix = structuredClone(
        fixtureFixRun("fix-ready-archive"),
      ) as AgentFixRunDetailApi;
      const attempts = [1, 102, 104];
      const candidates = baseFix.candidates!.map((c, idx) => ({
        ...c,
        attempt: attempts[idx],
        ...(withDisplayNumber ? { display_number: idx + 1 } : {}),
      }));
      const fix = {
        ...baseFix,
        candidates,
      } as AgentFixRunDetailApi;
      const winner = candidates.find((c) => c.outcome === "winner")!;

      renderDrawer(
        <ShipCandidateDrawer
          fix={fix}
          winner={winner}
          open
          onClose={vi.fn()}
          onConfirm={vi.fn()}
        />,
      );

      const drawer = screen.getByTestId("ship-candidate-drawer");
      expect(within(drawer).getByText("Ship Candidate 3")).toBeInTheDocument();
      expect(
        within(drawer).getByText(
          "Makes Candidate 3's version the environment's default.",
        ),
      ).toBeInTheDocument();
      expect(within(drawer).queryByText(/Candidate 104/)).toBeNull();

      await user.click(
        within(drawer).getByRole("button", { name: "Download patch" }),
      );
      await waitFor(() => expect(patchApi.download).toHaveBeenCalledTimes(1));
      expect(patchApi.download).toHaveBeenCalledWith(
        `fix-${fix.id}-attempt-104.patch`,
        SAMPLE_DIFF,
      );
    },
  );
});
