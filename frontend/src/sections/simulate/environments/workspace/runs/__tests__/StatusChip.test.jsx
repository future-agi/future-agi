import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import StatusChip from "../StatusChip";

const renderChip = (props) =>
  render(
    <ThemeProvider theme={createTheme()}>
      <StatusChip {...props} />
    </ThemeProvider>,
  );

describe("StatusChip", () => {
  it("shows a known status by its label", () => {
    renderChip({ status: "grading" });
    expect(screen.getByText("Grading")).toBeInTheDocument();
  });

  it("calls a finished run Completed", () => {
    renderChip({ status: "finished" });
    expect(screen.getByText("Completed")).toBeInTheDocument();
  });

  it("shows a missing status as Queued", () => {
    renderChip({});
    expect(screen.getByText("Queued")).toBeInTheDocument();
  });

  it("shows an unknown status by its own name, not as Queued", () => {
    renderChip({ status: "timed_out_somewhere" });
    expect(screen.getByText("Timed out somewhere")).toBeInTheDocument();
    expect(screen.queryByText("Queued")).not.toBeInTheDocument();
  });
});
