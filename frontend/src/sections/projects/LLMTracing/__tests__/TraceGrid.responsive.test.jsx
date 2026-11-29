import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { render, waitFor } from "src/utils/test-utils";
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
          : ["trace_name", "input", "output", "status", "latency"],
      );
    });
    expect(setColumns).not.toHaveBeenCalled();
  },
);
