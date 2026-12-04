import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { SnackbarProvider } from "notistack";
import { palette } from "src/theme/palette";

const reliabilityHook = vi.hoisted(() => ({
  data: undefined as unknown,
}));

const matchingCalls = vi.hoisted(() => vi.fn());

vi.mock("src/api/simulate-environments/runAnalytics", () => ({
  useRunReliability: () => ({ data: reliabilityHook.data }),
}));

vi.mock("src/api/simulate-environments/rerunScenarios", async (orig) => {
  const actual =
    await orig<typeof import("src/api/simulate-environments/rerunScenarios")>();
  return {
    ...actual,
    listMatchingCalls: (...args: unknown[]) => matchingCalls(...args),
  };
});

const { default: RunAgainMenu } = await import("../RunAgainMenu");

const appTheme = createTheme({
  palette: { ...palette("light"), mode: "light" },
});

function renderMenu(props: Partial<Parameters<typeof RunAgainMenu>[0]> = {}) {
  const onStartRun = props.onStartRun ?? vi.fn();
  render(
    <ThemeProvider theme={appTheme}>
      <SnackbarProvider>
        <RunAgainMenu
          executionId="ex-1"
          canRun
          trials={3}
          scenarioIds={["s1", "s2", "s3"]}
          onStartRun={onStartRun}
          {...props}
        />
      </SnackbarProvider>
    </ThemeProvider>,
  );
  return { onStartRun };
}

beforeEach(() => {
  reliabilityHook.data = {
    flaky: 1,
    rows: [
      { scenario_key: "s1", verdict: "failed" },
      { scenario_key: "s2", verdict: "flaky" },
      { scenario_key: "s3", verdict: "passed" },
    ],
  };
  matchingCalls.mockReset();
});

describe("RunAgainMenu (A1)", () => {
  it("lists Re-run failed, Re-run flaky, and Re-run all with counts and invokes onStartRun", async () => {
    const user = userEvent.setup();
    const { onStartRun } = renderMenu();

    await user.click(screen.getByRole("button", { name: "Run again" }));
    const items = screen.getAllByRole("menuitem");
    expect(items.map((el) => el.textContent)).toEqual([
      expect.stringContaining("Re-run failed (1)"),
      expect.stringContaining("Re-run flaky (1)"),
      expect.stringContaining("Re-run all"),
    ]);

    await user.click(screen.getByRole("menuitem", { name: /Re-run failed/ }));
    expect(onStartRun).toHaveBeenCalledWith(["s1"], 3);

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await user.click(screen.getByRole("menuitem", { name: /Re-run flaky/ }));
    expect(onStartRun).toHaveBeenCalledWith(["s2"], 3);

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await user.click(screen.getByRole("menuitem", { name: /Re-run all/ }));
    expect(onStartRun).toHaveBeenCalledWith(["s1", "s2", "s3"], 3);
  });

  it("disables Re-run failed and Re-run flaky with plain reasons when counts are 0", async () => {
    const user = userEvent.setup();
    reliabilityHook.data = {
      flaky: 0,
      rows: [{ scenario_key: "s3", verdict: "passed" }],
    };
    renderMenu({ trials: 1 });

    await user.click(screen.getByRole("button", { name: "Run again" }));
    const failed = screen.getByRole("menuitem", { name: /Re-run failed/ });
    const flaky = screen.getByRole("menuitem", { name: /Re-run flaky/ });
    expect(failed).toHaveAttribute("aria-disabled", "true");
    expect(failed).toHaveTextContent("No failed scenarios in this run");
    expect(flaky).toHaveAttribute("aria-disabled", "true");
    expect(flaky).toHaveTextContent(
      "Needs repeat trials to detect flaky scenarios",
    );
  });
});
