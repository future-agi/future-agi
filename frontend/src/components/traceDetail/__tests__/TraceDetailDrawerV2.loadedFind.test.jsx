import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({ getTraceDetail: vi.fn() }));
vi.mock("src/api/project/saved-views", async (original) => ({
  ...(await original()),
  useGetSavedViews: () => ({ data: undefined }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));
vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../TraceDisplayPanel", async (original) => ({
  ...(await original()),
  default: () => null,
}));
import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const entry = (id, fields, children = []) => ({
  observation_span: {
    id,
    trace: "trace-1",
    name: id,
    observation_type: "tool",
    ...fields,
  },
  children,
});
const trace = () => ({
  isLoading: false,
  data: {
    trace: { id: "trace-1", tags: [] },
    observation_spans: [
      entry("root", { name: "Needle root", input: "needle NEEDLE" }, [
        entry("child", {
          parent_span_id: "root",
          output: { text: "needle" },
          span_attributes: { nested: { value: "NEEDLE" } },
          metadata: { source: "needle" },
        }),
      ]),
    ],
  },
});
function mount() {
  const onClose = vi.fn();
  const client = new QueryClient();
  const ui = (traceId = "trace-1") => (
    <QueryClientProvider client={client}>
      <input aria-label="Outside editor" />
      <TraceDetailDrawerV2
        traceId={traceId}
        open
        onClose={onClose}
        projectId="project-1"
      />
    </QueryClientProvider>
  );
  const view = render(ui());
  const drawer = document.querySelector(".MuiDrawer-paper");
  drawer.tabIndex = -1;
  return { drawer, onClose, refresh: (id) => view.rerender(ui(id)) };
}
function openFind(drawer, modifier = "ctrlKey") {
  drawer.focus();
  fireEvent.keyDown(drawer, { key: "f", [modifier]: true });
  return screen.getByRole("textbox", { name: /Find in (this )?trace/ });
}
function search(drawer, query = "needle") {
  const input = openFind(drawer);
  fireEvent.change(input, { target: { value: query } });
  return input;
}
const activeRanges = () => [
  ...(CSS.highlights.get("trace-search-active") || []),
];

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem(
    "trace-view-default-project-1",
    JSON.stringify({ showAgentGraph: false, filters: [] }),
  );
  mocks.getTraceDetail.mockReturnValue(trace());
  Element.prototype.scrollIntoView = vi.fn();
  vi.stubGlobal("CSS", { ...globalThis.CSS, highlights: new Map() });
  vi.stubGlobal("Highlight", class Highlight extends Set {});
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("loaded trace find", () => {
  it("counts occurrences across unselected spans, names, inputs, outputs and nested attributes case-insensitively", async () => {
    const { drawer } = mount();
    search(drawer, "nEeDlE");
    expect(screen.getByText("Searching loaded spans")).toBeInTheDocument();
    expect(screen.getByText("1 of 6")).toBeInTheDocument();
    await waitFor(() =>
      expect(activeRanges().map((r) => r.toString())).toContain("Needle"),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next match" }));
    expect(screen.getByText("2 of 6")).toBeInTheDocument();
    await waitFor(() =>
      expect(activeRanges().map((r) => r.toString())).toContain("needle"),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next match" }));
    await waitFor(() =>
      expect(activeRanges().map((r) => r.toString())).toContain("NEEDLE"),
    );
  });

  it("next/previous wrap and reveal a filtered, collapsed child in the tree and detail pane", async () => {
    localStorage.setItem(
      "trace-view-default-project-1",
      JSON.stringify({
        showAgentGraph: false,
        spanTypeFilter: ["llm"],
        filters: [],
      }),
    );
    const { drawer } = mount();
    const input = search(drawer);
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(screen.getByText("6 of 6")).toBeInTheDocument();
    await waitFor(() =>
      expect(drawer.querySelector('[aria-selected="true"]')).toHaveTextContent(
        "child",
      ),
    );
    expect(screen.getByTestId("trace-find-field")).toHaveTextContent("source");
    await waitFor(() =>
      expect(activeRanges().map((r) => r.toString())).toContain("needle"),
    );
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByText("1 of 6")).toBeInTheDocument();
    await waitFor(() =>
      expect(drawer.querySelector('[aria-selected="true"]')).toHaveTextContent(
        "Needle root",
      ),
    );
  });

  it("opens only with drawer focus for both modifiers and Esc closes find, not the drawer", () => {
    const { drawer, onClose } = mount();
    const outside = screen.getByRole("textbox", { name: "Outside editor" });
    outside.focus();
    expect(fireEvent.keyDown(outside, { key: "f", ctrlKey: true })).toBe(true);
    expect(
      screen.queryByRole("textbox", { name: /Find in (this )?trace/ }),
    ).not.toBeInTheDocument();
    const input = openFind(drawer, "metaKey");
    fireEvent.keyDown(input, { key: "Escape" });
    expect(
      screen.queryByRole("textbox", { name: /Find in (this )?trace/ }),
    ).not.toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    openFind(drawer);
    fireEvent.keyDown(drawer, { key: "Escape" });
    expect(
      screen.queryByRole("textbox", { name: /Find in (this )?trace/ }),
    ).not.toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("reveals an ancestor collapsed before searching and clears the tree's local name filter", async () => {
    const { drawer } = mount();
    fireEvent.click(screen.getByRole("button", { name: "Collapse" }));
    fireEvent.change(screen.getAllByPlaceholderText("Search")[0], {
      target: { value: "root" },
    });
    const input = search(drawer);
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    await waitFor(() =>
      expect(
        drawer.querySelector('[role="treeitem"][aria-selected="true"]'),
      ).toHaveTextContent("child"),
    );
  });

  it("retains the active match on data rerender and clears search on a different trace", async () => {
    const { drawer, refresh } = mount();
    const input = search(drawer);
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    mocks.getTraceDetail.mockReturnValue(trace());
    refresh();
    expect(screen.getByText("6 of 6")).toBeInTheDocument();
    await waitFor(() =>
      expect(activeRanges().map((r) => r.toString())).toContain("needle"),
    );
    refresh("trace-2");
    expect(
      screen.queryByRole("textbox", { name: /Find in (this )?trace/ }),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("trace-find-field")).not.toBeInTheDocument();
  });

  it("owns drawer shortcuts before a containing generic document Find listener", () => {
    const generic = vi.fn();
    document.addEventListener("keydown", generic, true);
    try {
      const { drawer } = mount();
      openFind(drawer);
      expect(generic).not.toHaveBeenCalled();
    } finally {
      document.removeEventListener("keydown", generic, true);
    }
  });

  it("does not hijack shortcuts in a detail editor and clears matches for blank or missing queries", () => {
    const { drawer } = mount();
    const editor = screen.getAllByPlaceholderText("Search")[0];
    editor.focus();
    expect(fireEvent.keyDown(editor, { key: "f", ctrlKey: true })).toBe(true);
    expect(
      screen.queryByRole("textbox", { name: /Find in (this )?trace/ }),
    ).not.toBeInTheDocument();
    const input = search(drawer, "absent");
    expect(screen.getByText("0 of 0")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next match" })).toBeDisabled();
    fireEvent.change(input, { target: { value: "  " } });
    expect(screen.queryByTestId("trace-find-field")).not.toBeInTheDocument();
  });
});
