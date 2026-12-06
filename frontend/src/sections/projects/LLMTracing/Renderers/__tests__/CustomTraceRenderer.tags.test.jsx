import { describe, it, expect, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import CustomTraceRenderer from "../CustomTraceRenderer";

// Stub the real popover (react-query / network) so these tests focus on the
// renderer's wiring: which entity it targets, and that a save reloads the
// server-side grid via its own list reload (which the cache invalidation
// can't do). The real popover calls onCloseSettled after close, once its
// saves have landed; the stub does so when closed.
vi.mock("src/components/traceDetail/AddTagsPopover", () => ({
  default: ({
    open,
    traceId,
    spanId,
    projectId,
    currentTags,
    onClose,
    onCloseSettled,
  }) => (
    <div
      data-testid="add-tags-popover"
      data-open={String(open)}
      data-trace-id={traceId ?? ""}
      data-span-id={spanId ?? ""}
      data-project-id={projectId ?? ""}
      data-current-tags={JSON.stringify(currentTags ?? [])}
    >
      {open && (
        <button
          type="button"
          data-testid="popover-close"
          onClick={() => {
            onClose?.();
            onCloseSettled?.();
          }}
        >
          close
        </button>
      )}
    </div>
  ),
}));

const renderTagsColumn = (overrides = {}) => {
  const refreshServerSide = vi.fn();
  const reloadList = vi.fn();
  const api = {
    refreshServerSide,
    getGridOption: (key) => (key === "context" ? { reloadList } : undefined),
  };
  const params = {
    // The grid identifies a column via colDef.context.sourceColumn; the
    // grid-level context carries entityType.
    colDef: { context: { sourceColumn: { id: "tags" } } },
    value: ["production"],
    data: { trace_id: "trace-1", span_id: "span-root", project_id: "p-1" },
    api,
    context: { entityType: "trace" },
    ...overrides,
  };
  const utils = render(<CustomTraceRenderer {...params} />);
  const rerenderWith = (next) =>
    utils.rerender(<CustomTraceRenderer {...params} {...next} />);
  return { ...utils, refreshServerSide, reloadList, rerenderWith };
};

describe("CustomTraceRenderer — tags column", () => {
  it("targets the trace on the trace grid even when the row carries a root span_id", async () => {
    const user = userEvent.setup();
    const { container } = renderTagsColumn();

    await user.click(container.firstChild);

    const popover = screen.getByTestId("add-tags-popover");
    expect(popover).toHaveAttribute("data-trace-id", "trace-1");
    expect(popover).toHaveAttribute("data-span-id", "");
    expect(popover).toHaveAttribute("data-project-id", "p-1");
  });

  it("targets the span when the grid context is 'span'", async () => {
    const user = userEvent.setup();
    const { container } = renderTagsColumn({
      value: ["latency"],
      data: { trace_id: "trace-1", span_id: "span-9" },
      context: { entityType: "span" },
    });

    await user.click(container.firstChild);

    const popover = screen.getByTestId("add-tags-popover");
    expect(popover).toHaveAttribute("data-span-id", "span-9");
    expect(popover).toHaveAttribute("data-trace-id", "");
  });

  it("reloads the list (not the cached page) when the popover closes (not mid-edit)", async () => {
    const user = userEvent.setup();
    const { container, refreshServerSide, reloadList } = renderTagsColumn();

    await user.click(container.firstChild);
    expect(reloadList).not.toHaveBeenCalled();

    await user.click(screen.getByTestId("popover-close"));
    expect(reloadList).toHaveBeenCalledTimes(1);
    // A bare refreshServerSide() is answered from the cursor page memory.
    expect(refreshServerSide).not.toHaveBeenCalled();
  });

  // Add `vip` to a row tagged `prod`, close, reopen and add `urgent`: the
  // second edit must merge into the reloaded row, not the pre-edit one.
  it("reopens a cell on the reloaded row for a second edit", async () => {
    const user = userEvent.setup();
    const { container, reloadList, rerenderWith } = renderTagsColumn({
      value: ["prod"],
    });

    await user.click(container.firstChild);
    await user.click(screen.getByTestId("popover-close"));
    expect(reloadList).toHaveBeenCalledTimes(1);

    // The reload answers with the saved list.
    rerenderWith({ value: ["prod", "vip"] });

    await user.click(container.firstChild);
    expect(screen.getByTestId("add-tags-popover")).toHaveAttribute(
      "data-current-tags",
      JSON.stringify(["prod", "vip"]),
    );

    await user.click(screen.getByTestId("popover-close"));
    expect(reloadList).toHaveBeenCalledTimes(2);
  });
});
