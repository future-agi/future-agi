import { describe, it, expect, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const reads = vi.hoisted(() => ({ enabled: [], access: {} }));
const pending = (_id, { enabled }) => {
  reads.enabled.push(enabled);
  return { isPending: true };
};
vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: () => reads.access,
}));
vi.mock("src/api/rl-training/trainingRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useTrainingRuns: pending,
}));
vi.mock("src/api/simulate-environments/versions", () => ({
  useEnvironmentVersions: pending,
  useLockPreview: pending,
}));
vi.mock("../RlTrainingGuide", () => ({
  default: () => <div>setup steps</div>,
  TextLink: () => null,
}));

const { default: RlTrainingDrawer } = await import("../RlTrainingDrawer");

const theme = createTheme({ palette: palette("light") });
const MESSAGE = "RL training isn't available for voice environments";

describe("RlTrainingDrawer", () => {
  const renderDrawer = ({ surface, rlAvailable, detailRead = {} }) => {
    reads.enabled = [];
    reads.access = { data: { rlAvailable } };
    render(
      <MemoryRouter initialEntries={["/?rlSetup=1"]}>
        <ThemeProvider theme={theme}>
          <RlTrainingDrawer
            env={{ id: "env-1", surface }}
            detailRead={detailRead}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
  };

  it("shows a voice environment only that RL training isn't available", () => {
    renderDrawer({ surface: "voice" });
    expect(screen.getByText(MESSAGE)).toBeInTheDocument();
    expect(screen.queryByText("setup steps")).toBeNull();
    expect(reads.enabled.some(Boolean)).toBe(false);
  });

  it.each([
    [{ surface: "chat", rlAvailable: false }, true],
    [{ rlAvailable: true, detailRead: { isPending: true } }, true],
    [{ rlAvailable: false, detailRead: { isPending: true } }, false],
    [{ rlAvailable: false, detailRead: { isSuccess: true } }, true],
  ])("for %o, reads the setup once it isn't voice: %s", (state, ready) => {
    renderDrawer(state);
    expect(screen.getByText("setup steps")).toBeInTheDocument();
    expect(reads.enabled.every((enabled) => enabled === ready)).toBe(true);
  });

  it("offers Try again, not the setup steps, when the environment's details fail", async () => {
    const refetch = vi.fn();
    renderDrawer({
      rlAvailable: false,
      detailRead: { isLoadingError: true, refetch },
    });
    expect(screen.queryByText("setup steps")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });
});
