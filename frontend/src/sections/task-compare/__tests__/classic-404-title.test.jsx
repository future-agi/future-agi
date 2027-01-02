import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { expect, it, vi } from "vitest";
import TopBar from "../TopBar";

function mount(props) {
  const noop = vi.fn();
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter>
        <TopBar
          backLabel="Experiments"
          onBack={noop}
          onCopyLink={noop}
          onAskFalcon={noop}
          {...props}
        />
      </MemoryRouter>
    </ThemeProvider>,
  );
  return screen.getByRole("banner");
}

it("shows Task as the title when every lane is Classic and the task read is 404", () => {
  mount({
    row: undefined,
    rowId: "row-1",
    noExample: true,
    classicNotice: "missing",
  });
  expect(screen.getByTestId("tc-task-title").textContent).toBe("Task");
});

it("shows Task as the title on a phone when the task read is 404", () => {
  mount({
    row: undefined,
    rowId: "row-1",
    noExample: true,
    classicNotice: "missing",
    phone: true,
  });
  expect(screen.getByTestId("tc-task-title").textContent).toBe("Task");
});

it("shows the task name when the all-Classic task is known", () => {
  mount({
    row: { id: "row-1", label: "", title: "Where is my parcel?" },
    rowId: "row-1",
    classicNotice: "missing",
  });
  expect(screen.getByTestId("tc-task-title").textContent).toBe(
    "Where is my parcel?",
  );
});
