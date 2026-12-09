import { afterEach, expect, it, vi } from "vitest";
import { act, render, screen } from "src/utils/test-utils";
import LeftPanelSplit from "../TraceLeftPanel";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/LLMTracing/GraphSection/AgentGraph", () => ({
  default: () => null,
}));

const spans = [
  {
    observation_span: {
      id: "root",
      name: "Root span",
      observation_type: "agent",
    },
    children: Array.from({ length: 8 }, (_, index) => ({
      observation_span: { id: `s${index + 1}`, name: `Span ${index + 1}` },
      children: [],
    })),
  },
];

const HEADER = 53;
const ROW = 40;
const PANEL_HEIGHT = 700;
const CONTENT_HEIGHT = HEADER + (1 + spans[0].children.length) * ROW;

const box = (top, height) => ({ top, height, bottom: top + height });
const originalScroll = Object.getOwnPropertyDescriptor(
  Element.prototype,
  "scrollIntoView",
);

afterEach(() => {
  vi.unstubAllGlobals();
  if (originalScroll)
    Object.defineProperty(Element.prototype, "scrollIntoView", originalScroll);
  else delete Element.prototype.scrollIntoView;
});

it("keeps an initially selected span in view when the tree fits to fewer rows", () => {
  Element.prototype.scrollIntoView = vi.fn();
  let notifyResize;
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback) {
        notifyResize = callback;
      }

      observe() {}
      disconnect() {}
    },
  );
  render(
    <LeftPanelSplit
      viewMode="tree"
      spans={spans}
      selectedSpanId="s6"
      onSelectSpan={vi.fn()}
      showAgentGraph
    />,
  );
  const content = screen.getByRole("region", { name: "Trace Tree" });
  const pane = content.parentElement;
  const rows = screen.getAllByRole("treeitem");
  const selected = screen.getByRole("treeitem", { selected: true });
  const paneHeight = () => {
    const { height } = getComputedStyle(pane);
    return height.endsWith("%")
      ? (parseFloat(height) / 100) * PANEL_HEIGHT
      : parseFloat(height);
  };
  Object.defineProperty(pane.parentElement, "offsetHeight", {
    value: PANEL_HEIGHT,
  });
  Object.defineProperty(content, "offsetHeight", { value: CONTENT_HEIGHT });
  Object.defineProperties(pane, {
    scrollHeight: { value: CONTENT_HEIGHT },
    clientHeight: { get: paneHeight },
    scrollTo: {
      value: ({ top }) => {
        pane.scrollTop = Math.min(top, CONTENT_HEIGHT - paneHeight());
      },
    },
  });
  pane.getBoundingClientRect = () => box(0, paneHeight());
  content.getBoundingClientRect = () => box(-pane.scrollTop, CONTENT_HEIGHT);
  rows.forEach((row, index) => {
    row.getBoundingClientRect = () =>
      box(HEADER + index * ROW - pane.scrollTop, ROW);
  });

  expect(selected.getBoundingClientRect().bottom).toBeLessThanOrEqual(
    paneHeight(),
  );
  act(() => notifyResize());

  expect(paneHeight()).toBe(293);
  expect(screen.getByRole("treeitem", { selected: true })).toBe(selected);
  expect(selected.getBoundingClientRect().top).toBeGreaterThanOrEqual(0);
  expect(selected.getBoundingClientRect().bottom).toBeLessThanOrEqual(
    paneHeight(),
  );
});
