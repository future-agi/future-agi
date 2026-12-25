import { describe, it, expect, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const reads = vi.hoisted(() => ({ access: {} }));
const pending = () => ({ isPending: true });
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
  it.each([
    ["voice", true],
    ["not_locked", false],
    ["other", false],
    [null, false],
  ])("for the unavailable code %s, stops at voice: %s", (code, stops) => {
    reads.access = { data: { unavailableCode: code } };
    render(
      <MemoryRouter initialEntries={["/?rlSetup=1"]}>
        <ThemeProvider theme={theme}>
          <RlTrainingDrawer env={{ id: "env-1" }} />
        </ThemeProvider>
      </MemoryRouter>,
    );
    expect(Boolean(screen.queryByText(MESSAGE))).toBe(stops);
    expect(Boolean(screen.queryByText("setup steps"))).toBe(!stops);
  });
});
