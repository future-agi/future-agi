import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import TraceGrid from "../TraceGrid";
import BookmarkCell from "../Renderers/BookmarkCell";

let currentRole = "Viewer";

vi.mock("../LLMTracingTraceDetailDrawer", () => ({ default: () => null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: currentRole }),
}));
vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: () => ["day", vi.fn(), vi.fn()],
}));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({ default: () => null }),
);

describe("TraceGrid bookmark role gating", () => {
  it.each([
    ["Viewer", false],
    ["workspace_viewer", false],
    ["Member", true],
    ["workspace_member", true],
    ["Admin", true],
  ])(
    "sets gridContext.canBookmark for role %s to %s",
    async (role, expected) => {
      currentRole = role;
      const ref = React.createRef();
      render(
        <TraceGrid
          ref={ref}
          columns={[{ id: "trace_name", name: "Name", isVisible: true }]}
          setColumns={vi.fn()}
          filters={[]}
          setLoading={vi.fn()}
          enabled={false}
          hideDetailDrawer
        />,
      );
      await waitFor(() => {
        expect(ref.current?.api?.getGridOption("context")?.canBookmark).toBe(
          expected,
        );
      });
    },
  );

  it("disables the bookmark button in BookmarkCell when canBookmark is false", () => {
    render(
      <BookmarkCell
        data={{ trace_id: "trace-1", project_id: "proj-1", bookmarked: false }}
        context={{ canBookmark: false }}
      />,
    );
    expect(screen.getByRole("button")).toBeDisabled();
  });

  it("enables the bookmark button in BookmarkCell when canBookmark is true", () => {
    render(
      <BookmarkCell
        data={{ trace_id: "trace-1", project_id: "proj-1", bookmarked: false }}
        context={{ canBookmark: true }}
      />,
    );
    expect(screen.getByRole("button")).not.toBeDisabled();
  });
});
