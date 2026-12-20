import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import LivePill from "../LivePill";
import { BUILD_STATUS, ENV_STATUS } from "../../myEnvironments.constants";

const theme = createTheme();

describe("LivePill waiting_for_capacity status", () => {
  it("shows Waiting for capacity instead of Building when queued behind active builds", () => {
    render(
      <ThemeProvider theme={theme}>
        <LivePill
          env={{
            status: ENV_STATUS.WAITING_FOR_CAPACITY,
            buildStatus: BUILD_STATUS.BUILDING,
          }}
        />
      </ThemeProvider>,
    );

    expect(screen.getByText("Waiting for capacity")).toBeInTheDocument();
    expect(screen.queryByText("Building")).toBeNull();
  });
});
