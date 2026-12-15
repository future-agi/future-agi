import { describe, it, expect, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import { render, screen } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import SimulationScenarioEmptyScreen from "../SimulationScenarioEmptyScreen";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Viewer" }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const dark = createTheme({ palette: palette("dark") });

describe("Scenarios empty screen, dark theme", () => {
  it("draws a disabled Add scenario in the secondary text colour", () => {
    render(<SimulationScenarioEmptyScreen underHeader />, { theme: dark });
    const add = screen.getByRole("button", { name: "Add scenario" });
    expect(add).toBeDisabled();
    const hex = dark.palette.text.secondary.replace("#", "");
    const rgb = [0, 2, 4].map((i) => parseInt(hex.slice(i, i + 2), 16));
    expect(getComputedStyle(add).color).toBe(`rgb(${rgb.join(", ")})`);
    expect(add.className).toMatch(/Mui-disabled/);
  });
});
