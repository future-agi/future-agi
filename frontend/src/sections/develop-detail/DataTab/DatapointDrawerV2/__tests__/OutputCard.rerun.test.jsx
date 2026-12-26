import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const { Null } = vi.hoisted(() => ({ Null: () => null }));

vi.mock("src/components/iconify", () => ({ default: Null }));
vi.mock("src/sections/common/ValueViewer/FieldCard", () => ({
  default: ({ actions, children, footer }) => (
    <div>
      {actions}
      {children}
      {footer}
    </div>
  ),
}));
vi.mock("src/sections/common/ValueViewer/ValueViewer", () => ({
  default: ({ value }) => <span>{String(value ?? "")}</span>,
}));
vi.mock("src/sections/common/ValueViewer/TextDiff", () => ({
  default: Null,
  TextDiffLegend: Null,
}));
vi.mock("src/sections/common/ux/oneview/OutlineToggle", () => ({
  default: Null,
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: Null,
}));
vi.mock("../EvalChip", () => ({ default: Null }));
vi.mock("../EvalDetail", () => ({ default: Null }));

import OutputCard from "../OutputCard";

const theme = createTheme({ palette: palette("light") });

function renderCard({
  column = {
    id: "col-1",
    name: "Prompt Output",
    origin_type: "run_prompt",
    data_type: "text",
  },
  cell = { status: "completed", cell_value: "Hello world" },
  canEdit = true,
  rerunning = false,
  onRerun = vi.fn(),
} = {}) {
  return {
    onRerun,
    ...render(
      <ThemeProvider theme={theme}>
        <OutputCard
          output={{ column, cell, evals: [] }}
          row={{}}
          mode="formatted"
          diffOn={false}
          expectedOptions={[]}
          onCompareWith={() => {}}
          onToggleEval={() => {}}
          canEdit={canEdit}
          onRerun={onRerun}
          rerunning={rerunning}
        />
      </ThemeProvider>,
    ),
  };
}

afterEach(() => {
  cleanup();
});

describe("OutputCard single-cell prompt re-run", () => {
  it("shows a Re-run button for a completed prompt column cell and calls onRerun(column)", () => {
    const column = {
      id: "col-1",
      name: "Prompt Output",
      origin_type: "run_prompt",
      data_type: "text",
    };
    const { onRerun } = renderCard({ column });
    const button = screen.getByRole("button", { name: "Re-run Prompt Output" });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    expect(onRerun).toHaveBeenCalledTimes(1);
    expect(onRerun).toHaveBeenCalledWith(column);
  });

  it("disables the Re-run button while rerunning", () => {
    renderCard({ rerunning: true });
    const button = screen.getByRole("button", { name: "Re-run Prompt Output" });
    expect(button).toBeDisabled();
    expect(button).toHaveTextContent("Re-running…");
  });

  it("hides the Re-run button when read-only, running, or conditional", () => {
    renderCard({ canEdit: false });
    expect(
      screen.queryByRole("button", { name: "Re-run Prompt Output" }),
    ).toBeNull();
    cleanup();

    renderCard({ cell: { status: "running", cell_value: "" } });
    expect(
      screen.queryByRole("button", { name: "Re-run Prompt Output" }),
    ).toBeNull();
    cleanup();

    renderCard({
      column: {
        id: "col-cond",
        name: "Conditional Output",
        origin_type: "conditional",
        data_type: "text",
      },
    });
    expect(
      screen.queryByRole("button", { name: "Re-run Conditional Output" }),
    ).toBeNull();
    cleanup();

    renderCard({
      column: {
        id: "col-rag",
        name: "Retrieval Output",
        origin_type: "vector_db",
        data_type: "text",
      },
    });
    expect(
      screen.queryByRole("button", { name: "Re-run Retrieval Output" }),
    ).toBeNull();
  });
});

describe("OutputCard response time", () => {
  const cell = {
    status: "pass",
    cell_value: "Hello world",
    value_infos: { metadata: { response_time: 1.5 } },
  };

  it("reads an old prompt cell's seconds, other columns as stored", () => {
    renderCard({ cell });
    expect(screen.getByText("1.5 s")).toBeInTheDocument();
    cleanup();

    renderCard({
      cell,
      column: {
        id: "col-api",
        name: "API Output",
        origin_type: "api_call",
        data_type: "text",
      },
    });
    expect(screen.getByText("2 ms")).toBeInTheDocument();
  });
});
