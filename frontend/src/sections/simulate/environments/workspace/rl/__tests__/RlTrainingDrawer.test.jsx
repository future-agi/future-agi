import { describe, it, expect, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const reads = vi.hoisted(() => ({ enabled: [] }));
const pending = (_id, { enabled }) => {
  reads.enabled.push(enabled);
  return { isPending: true };
};
vi.mock("src/api/rl-training/rlAccess", () => ({ useRlAccess: pending }));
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
  const renderDrawer = (surface, channelLoading) => {
    reads.enabled = [];
    render(
      <MemoryRouter initialEntries={["/?rlSetup=1"]}>
        <ThemeProvider theme={theme}>
          <RlTrainingDrawer
            env={{ id: "env-1", surface }}
            channelLoading={channelLoading}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
  };

  it("reads nothing until it knows whether the environment is voice", () => {
    renderDrawer(undefined, true);
    expect(reads.enabled.some(Boolean)).toBe(false);
  });

  it.each([
    ["voice", false],
    ["chat", true],
    [undefined, true],
  ])("for a %s environment, shows the setup steps: %s", (surface, steps) => {
    renderDrawer(surface, false);
    expect(Boolean(screen.queryByText("setup steps"))).toBe(steps);
    expect(Boolean(screen.queryByText(MESSAGE))).toBe(!steps);
    expect(reads.enabled.every((enabled) => enabled === steps)).toBe(true);
  });
});
