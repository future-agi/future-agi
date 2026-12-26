// Two evals judged one output. "Possible error" of the first must not carry
// over to the second when its chip is clicked. The answers are those of
// CellErrorLocalizerView (separate_evals.py): a cell without a task answers
// with an object whose status is null.
import React, { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const h = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: h.get, post: h.post },
}));

import OutputCard from "../OutputCard";
import { buildRowModel } from "../rowModel";

const PROMPT = {
  id: "col-prompt",
  name: "Reply",
  data_type: "text",
  origin_type: "run_prompt",
};
const evalColumn = (name) => ({
  id: `col-${name}`,
  name,
  data_type: "float",
  origin_type: "evaluation",
  source_id: `metric-${name}`,
  metadata: { run_prompt: true, run_prompt_id: [PROMPT.id] },
});
const evalCell = (name) => ({
  cell_id: `cell-${name}`,
  cell_value: "0.41",
  status: "pass",
  value_infos: { output: "score", reason: `Reason of ${name}.` },
});
const ROW = {
  row_id: "r1",
  "col-prompt": {
    cell_id: "cell-prompt",
    cell_value: "Hello",
    status: "pass",
    value_infos: {},
  },
  "col-Tone": evalCell("Tone"),
  "col-Length": evalCell("Length"),
};
const [OUTPUT] = buildRowModel(
  [PROMPT, evalColumn("Tone"), evalColumn("Length")],
  ROW,
).outputs;

const cellIdOf = (url) => url.match(/cells\/([^/]+)\//)[1];

// The panel's state, as RowFieldsTab keeps it.
const Card = () => {
  const [openEval, setOpenEval] = useState(null);
  return (
    <OutputCard
      output={OUTPUT}
      row={ROW}
      mode="formatted"
      diffOn={false}
      expectedOptions={[]}
      onCompareWith={() => {}}
      openEvalId={openEval}
      onToggleEval={(id) => setOpenEval((cur) => (cur === id ? null : id))}
      canEdit
    />
  );
};

const open = (name) =>
  fireEvent.click(screen.getByRole("button", { name: `${name} · 0.41` }));
const run = async () =>
  fireEvent.click(await screen.findByRole("button", { name: "Run" }));

beforeEach(() => {
  h.get.mockImplementation(async (url) => ({
    data: {
      status: true,
      result: {
        cell_id: cellIdOf(url),
        status: null,
        error_analysis: null,
        selected_input_key: null,
        input_data: null,
        input_types: null,
        error_message: null,
      },
    },
  }));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <Card />
      </ThemeProvider>
    </QueryClientProvider>,
  );
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Possible error, from one eval of an output to the other", () => {
  it("a run on the first is not running on the second", async () => {
    h.post.mockImplementation(async (url) => ({
      data: {
        status: true,
        result: {
          task_id: "task-1",
          cell_id: cellIdOf(url),
          status: "pending",
          error_message: null,
        },
      },
    }));
    open("Tone");
    await run();
    expect(
      await screen.findByText("Error localization running…"),
    ).toBeInTheDocument();
    expect(cellIdOf(h.post.mock.calls[0][0])).toBe("cell-Tone");

    open("Length");
    expect(screen.getByText("Reason of Length.")).toBeInTheDocument();
    expect(screen.queryByText("Error localization running…")).toBeNull();
    await run();
    await vi.waitFor(() => expect(h.post).toHaveBeenCalledTimes(2));
    expect(cellIdOf(h.post.mock.calls[1][0])).toBe("cell-Length");
  });

  it("an error of the first is not shown under the second", async () => {
    // What the axios layer rejects with: the server's body, flat.
    h.post.mockRejectedValue({
      status: false,
      result: "Error localization could not be started",
      message: "Error localization could not be started",
      statusCode: 400,
    });
    open("Tone");
    await run();
    expect(
      await screen.findByText("Error localization could not be started"),
    ).toBeInTheDocument();

    open("Length");
    expect(screen.getByText("Reason of Length.")).toBeInTheDocument();
    expect(
      screen.queryByText("Error localization could not be started"),
    ).toBeNull();
  });
});
