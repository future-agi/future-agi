import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { act, render, waitFor } from "src/utils/test-utils";
import TraceGrid from "../TraceGrid";

vi.mock("../LLMTracingTraceDetailDrawer", () => ({ default: () => null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: () => ["day", vi.fn(), vi.fn()],
}));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({ default: () => null }),
);

afterEach(() => vi.unstubAllGlobals());

it("restores annotation metrics when the same grid grows from 390px to 1440px", async () => {
  let width = 390;
  const listeners = new Set();
  vi.stubGlobal("matchMedia", (query) => ({
    get matches() {
      return width <= Number(/max-width:\s*([\d.]+)px/.exec(query)?.[1]);
    },
    addListener: (listener) => listeners.add(listener),
    removeListener: (listener) => listeners.delete(listener),
    addEventListener: (_, listener) => listeners.add(listener),
    removeEventListener: (_, listener) => listeners.delete(listener),
  }));
  const ref = React.createRef();
  render(
    <TraceGrid
      ref={ref}
      columns={[
        { id: "trace_name", name: "Name", isVisible: true },
        {
          id: "quality",
          name: "Quality",
          groupBy: "Annotation Metrics",
          isVisible: true,
        },
      ]}
      setColumns={vi.fn()}
      filters={[]}
      setLoading={vi.fn()}
      enabled={false}
      hideDetailDrawer
    />,
  );
  await waitFor(() =>
    expect(ref.current?.api?.getColumn("quality")?.isVisible()).toBe(false),
  );
  const api = ref.current.api;
  act(() => {
    width = 1440;
    for (const notify of [...listeners]) notify();
  });
  await waitFor(() => expect(api.getColumn("quality").isVisible()).toBe(true));
});

it("shows the score a list is narrowed to beside the output", async () => {
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
  const ref = React.createRef();
  const setColumns = vi.fn();
  const metric = { groupBy: "Annotation Metrics", isVisible: true };
  const props = {
    columns: [
      { id: "input", name: "Input", isVisible: true },
      { id: "output", name: "Output", isVisible: true },
      { id: "status", name: "Status", isVisible: true },
      { id: "tone", name: "Tone", ...metric },
      { id: "helpful", name: "Helpful", ...metric },
    ],
    setColumns,
    filters: [],
    setLoading: vi.fn(),
    enabled: false,
    hideDetailDrawer: true,
  };
  const score = {
    column_id: "helpful",
    filter_config: { filter_type: "score", filter_value: {} },
  };
  const { rerender } = render(
    <TraceGrid ref={ref} {...props} extraFilters={[score]} />,
  );
  const shown = () =>
    ref.current?.api
      ?.getAllDisplayedColumns()
      .map((column) => column.getColId())
      .slice(-5);
  await waitFor(() =>
    expect(shown()).toEqual(["input", "output", "helpful", "status", "tone"]),
  );
  // Without it the list has its own order again, and none was saved.
  rerender(<TraceGrid ref={ref} {...props} extraFilters={[]} />);
  await waitFor(() =>
    expect(shown()).toEqual(["input", "output", "status", "tone", "helpful"]),
  );
  expect(setColumns).not.toHaveBeenCalled();
});

it.each([390, 1440])(
  "shows the configured trace columns for a %ipx viewport",
  async (width) => {
    vi.stubGlobal("matchMedia", (query) => ({
      matches: width <= Number(/max-width:\s*([\d.]+)px/.exec(query)?.[1]),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    const ref = React.createRef();
    const setColumns = vi.fn();
    const columns = [
      "trace_name",
      "input",
      "output",
      "status",
      "latency",
      "model",
    ].map((id) => ({
      id,
      name: id,
      isVisible: id !== "model",
    }));
    render(
      <TraceGrid
        ref={ref}
        columns={columns}
        setColumns={setColumns}
        filters={[]}
        setLoading={vi.fn()}
        enabled={false}
        hideDetailDrawer
      />,
    );
    await waitFor(() => {
      const visible = ref.current?.api
        ?.getAllDisplayedColumns()
        .map((column) => column.getColId())
        .filter((id) => id !== "ag-Grid-SelectionColumn");
      expect(visible).toEqual(
        width === 390
          ? ["trace_name", "status", "latency"]
          : ["bookmark", "trace_name", "input", "output", "status", "latency"],
      );
    });
    expect(setColumns).not.toHaveBeenCalled();
  },
);
