import { beforeEach, describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

import ContinueFixingBanner from "../ContinueFixingBanner";
import {
  RETURN_TO_ISSUE_KEY,
  readReturnToIssue,
  saveReturnToIssue,
} from "../returnToIssue";

const appTheme = createTheme({
  palette: { ...palette("light"), mode: "light" },
});

function LocationEcho() {
  const loc = useLocation();
  return <div data-testid="loc">{`${loc.pathname}${loc.search}`}</div>;
}

function renderBanner(ready: boolean) {
  return render(
    <ThemeProvider theme={appTheme}>
      <MemoryRouter initialEntries={["/dashboard/simulate/environments/env-1"]}>
        <ContinueFixingBanner ready={ready} />
        <LocationEcho />
      </MemoryRouter>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  window.sessionStorage.clear();
});

describe("ContinueFixingBanner (C4)", () => {
  it("renders nothing when no return context is stored", () => {
    renderBanner(true);
    expect(
      screen.queryByTestId("continue-fixing-banner"),
    ).not.toBeInTheDocument();
  });

  it("renders nothing while the environment is not Ready", () => {
    saveReturnToIssue({
      clusterId: "S-1A2B3C4D",
      projectId: "proj-1",
      title: "Wrong region",
    });
    renderBanner(false);
    expect(
      screen.queryByTestId("continue-fixing-banner"),
    ).not.toBeInTheDocument();
  });

  it("navigates back to the issue with ?openEpoch=1 and clears storage when Continue fixing is clicked", async () => {
    const user = userEvent.setup();
    saveReturnToIssue({
      clusterId: "S-1A2B3C4D",
      projectId: "proj-1",
      title: "Wrong region",
    });
    renderBanner(true);

    const banner = screen.getByTestId("continue-fixing-banner");
    expect(banner).toHaveTextContent("Ready to fix:");
    expect(banner).toHaveTextContent("Wrong region");
    expect(banner).not.toHaveTextContent("S-1A2B3C4D");

    await user.click(screen.getByRole("button", { name: "Continue fixing" }));
    expect(screen.getByTestId("loc")).toHaveTextContent(
      "/dashboard/error-feed/S-1A2B3C4D?openEpoch=1",
    );
    expect(readReturnToIssue()).toBeNull();
    expect(window.sessionStorage.getItem(RETURN_TO_ISSUE_KEY)).toBeNull();
  });

  it("dismisses the banner and clears storage when Dismiss is clicked", async () => {
    const user = userEvent.setup();
    saveReturnToIssue({ clusterId: "S-1A2B3C4D" });
    renderBanner(true);

    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(
      screen.queryByTestId("continue-fixing-banner"),
    ).not.toBeInTheDocument();
    expect(readReturnToIssue()).toBeNull();
  });
});
