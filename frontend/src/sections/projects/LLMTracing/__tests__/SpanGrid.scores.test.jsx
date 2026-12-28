import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { act, render, waitFor } from "src/utils/test-utils";
import useToggleAnnotationsStore from "../../../agents/store";
import SpanGrid from "../SpanGrid";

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

afterEach(() => {
  vi.unstubAllGlobals();
  useToggleAnnotationsStore.getState().reset();
});

it("has one column for a score, which reads the value a span row holds", async () => {
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
  // Two people scored it, and the columns of the stars are opened out.
  const metric = {
    groupBy: "Annotation Metrics",
    isVisible: true,
    annotators: {
      asha: { user_id: "asha", user_name: "Asha" },
      ben: { user_id: "ben", user_name: "Ben" },
    },
  };
  const ref = React.createRef();
  render(
    <SpanGrid
      ref={ref}
      columns={[
        { id: "output", name: "Output", isVisible: true },
        { id: "wrong", name: "Wrong", annotationLabelType: "text", ...metric },
        { id: "stars", name: "Stars", annotationLabelType: "star", ...metric },
      ]}
      setColumns={vi.fn()}
      filters={[]}
      setLoading={vi.fn()}
      enabled={false}
    />,
  );
  act(() => useToggleAnnotationsStore.getState().toggleMetric("stars"));
  const cells = () =>
    (ref.current?.api?.getAllDisplayedColumns() ?? [])
      .map((column) => column.getColDef())
      .filter((column) => /^(wrong|stars)/.test(column.field))
      .map((column) =>
        column.valueGetter({ data: { wrong: "Too long", stars: 4 } }),
      );
  await waitFor(() => expect(cells()).toEqual(["Too long", 4]));
});
