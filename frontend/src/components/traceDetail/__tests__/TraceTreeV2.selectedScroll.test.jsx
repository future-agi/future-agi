import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TraceTreeV2 from "../TraceTreeV2";
import { selectedRowScrollTop } from "../spanTreeKeyboard";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const ROW = 40;
const VIEWPORT = 300;

describe("selectedRowScrollTop", () => {
  it.each([
    { rootTop: 0, rowTop: 160, expected: 0, context: "from the root" },
    { rootTop: 44, rowTop: 160, expected: 0, context: "with the toolbar" },
    { rootTop: 44, rowTop: 284, expected: 44, context: "with just the root" },
    {
      rootTop: 0,
      rowTop: 600,
      expected: 470,
      context: "centred when the root cannot fit",
    },
  ])("shows the selected row $context", ({ rootTop, rowTop, expected }) => {
    expect(
      selectedRowScrollTop({
        rootTop,
        rowTop,
        rowHeight: ROW,
        viewportHeight: VIEWPORT,
      }),
    ).toBe(expected);
  });
});

const chain = (depth) => {
  let entry = null;
  for (let i = depth - 1; i >= 0; i -= 1) {
    entry = {
      observation_span: {
        id: `s${i}`,
        name: i === 0 ? "e2e-native-gemini-known" : `step_${i}`,
        observation_type: "chain",
        latency_ms: 100,
        status: "OK",
      },
      children: entry ? [entry] : [],
    };
  }
  return [entry];
};

const setUp = ({ outer = false } = {}) => {
  const spans = chain(20);
  const onSelectSpan = vi.fn();
  const tree = (selectedSpanId, keepRootInView = true) => (
    <div style={{ overflow: "auto" }}>
      <TraceTreeV2
        spans={spans}
        selectedSpanId={selectedSpanId}
        onSelectSpan={onSelectSpan}
        keepRootInView={keepRootInView}
      />
    </div>
  );
  const { rerender } = render(tree());
  const inner = screen.getByRole("tree");
  const scroller = outer
    ? screen.getByRole("region", { name: "Trace Tree" }).parentElement
    : inner;
  Object.defineProperties(scroller, {
    clientHeight: { value: VIEWPORT },
    scrollHeight: { value: 20 * ROW },
    scrollTo: { value: vi.fn() },
  });
  scroller.scrollTop = 80;
  inner.scrollLeft = 90;
  scroller.getBoundingClientRect = () => ({ top: 10 });
  const rows = screen.getAllByRole("treeitem");
  rows.forEach((row, i) => {
    row.getBoundingClientRect = () => ({
      top: 10 + (outer ? 44 : 0) + i * ROW - scroller.scrollTop,
      height: ROW,
    });
  });
  return {
    scroller,
    inner,
    rows,
    select: (i, keepRootInView) => rerender(tree(`s${i}`, keepRootInView)),
  };
};

describe("TraceTreeV2 selected row scroll", () => {
  it("scrolls back to the root and left edge when a deep span fits", () => {
    const { select, scroller, inner } = setUp();
    select(4);
    expect(scroller.scrollTo).toHaveBeenCalledWith({
      top: 0,
      left: 0,
      behavior: "smooth",
    });
    expect(inner.scrollLeft).toBe(0);
  });

  it("keeps the root in an outer scrolling pane even when the toolbar cannot fit", () => {
    const { select, scroller, inner } = setUp({ outer: true });
    select(6);
    expect(scroller.scrollTo).toHaveBeenCalledWith({
      top: 44,
      left: 0,
      behavior: "smooth",
    });
    expect(inner.scrollLeft).toBe(0);
  });

  it("centres a deep span too far down to show with the root", () => {
    const { select, scroller } = setUp();
    select(15);
    expect(scroller.scrollTo).toHaveBeenCalledWith({
      top: 15 * ROW - (VIEWPORT - ROW) / 2,
      left: 0,
      behavior: "smooth",
    });
  });

  it("keeps the existing nearest-row scroll when the drawer opts out", () => {
    const { select, scroller, rows } = setUp();
    rows[4].scrollIntoView = vi.fn();
    select(4, false);
    expect(scroller.scrollTo).not.toHaveBeenCalled();
    expect(rows[4].scrollIntoView).toHaveBeenCalledWith({
      behavior: "smooth",
      block: "nearest",
    });
  });
});
