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

  it("keeps a clean finished run grey and tints one with unfinished calls amber", () => {
    const { rerender } = renderChip({ status: "finished" });
    const dotOf = () => screen.getByText("Completed").parentElement;
    const clean = getComputedStyle(dotOf()).color;
    rerender(
      <ThemeProvider theme={createTheme()}>
        <StatusChip status="finished" attention />
      </ThemeProvider>,
    );
    expect(screen.getByText("Completed")).toBeInTheDocument();
    expect(getComputedStyle(dotOf()).color).not.toBe(clean);
  });

  it.each(["stopped", "cancelled"])(
    "gives %s a square dot so it differs from Completed",
    (status) => {
      renderChip({ status });
      expect(screen.getByTestId("square-dot")).toBeInTheDocument();
    },
  );

  it("keeps the round dot on Completed", () => {
    renderChip({ status: "finished" });
    expect(screen.queryByTestId("square-dot")).not.toBeInTheDocument();
  });

  it("renders waiting_for_capacity with custom queue position label", () => {
    renderChip({
      status: "waiting_for_capacity",
      label: "Waiting for capacity · 3rd in line",
    });
    expect(
      screen.getByText("Waiting for capacity · 3rd in line"),
    ).toBeInTheDocument();
  });
});
