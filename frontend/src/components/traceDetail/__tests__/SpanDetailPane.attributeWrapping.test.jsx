import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, userEvent } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

// Keep the real Attributes card and Preview's search without the I/O cards.
vi.mock("../SmartPreview", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ attributes, AttributesCard, searchQuery }) => (
    <AttributesCard
      attributes={attributes}
      searchQuery={searchQuery}
      hideInlineSearch
      spanId="span-a"
      traceId="trace-a"
    />
  ),
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  document.getElementById("trace-search-highlight-styles")?.remove();
});

const entry = {
  observation_span: {
    id: "span-a",
    trace: "trace-a",
    name: "agent run",
    observation_type: "agent",
    span_attributes: {
      "session.id": "legacy-session",
      "gen_ai.conversation.id": "conv-1",
      "fi.conversation.id": "gemini-known-session",
      "fi.thread.ref": "thread:alpha/run_2:alpha/run_3",
      nested: { id: "thread:observation/span" },
    },
  },
};

const renderPane = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={entry}
        projectId="project-1"
        onClose={() => {}}
        readOnly
      />
    </QueryClientProvider>,
  );

function expectSegmentBreaks(text) {
  const cell = screen.getByText(text);
  // Copied text stays the same, including the pane's string quotes.
  expect(cell.textContent).toBe(text);
  const style = getComputedStyle(cell);
  expect(style.whiteSpace).not.toBe("nowrap");
  expect(style.textOverflow).not.toBe("ellipsis");
  expect(style.wordBreak).toBe("normal");
  expect(style.overflowWrap).toBe("anywhere");
  const breaks = cell.querySelectorAll("wbr");
  expect(breaks).toHaveLength(text.match(/[._/:-]+/g).length);
  breaks.forEach((wbr) => {
    expect(wbr.previousSibling.textContent).toMatch(/[._/:-]$/);
  });
}

describe("SpanDetailPane attribute wrapping", () => {
  it("wraps attribute paths between segments instead of clipping them", () => {
    renderPane();
    expectSegmentBreaks("session.id");
    expectSegmentBreaks("gen_ai.conversation.id");
  });

  it("offers separator breaks before breaking long string values mid-word", () => {
    renderPane();
    expectSegmentBreaks('"legacy-session"');
    expectSegmentBreaks('"gemini-known-session"');
    expectSegmentBreaks('"thread:alpha/run_2:alpha/run_3"');
  });

  it("finds every search match that crosses an attribute separator", async () => {
    vi.stubGlobal("CSS", { ...globalThis.CSS, highlights: new Map() });
    vi.stubGlobal("Highlight", class Highlight extends Set {});
    renderPane();

    await userEvent
      .setup()
      .type(screen.getByPlaceholderText("Search"), "alpha/run");

    expect(await screen.findByText("1 of 2")).toBeInTheDocument();
    const highlights = CSS.highlights.get("trace-search");
    expect([...highlights].map(String)).toEqual(["alpha/run", "alpha/run"]);
    const value = [...highlights][0].commonAncestorContainer.parentElement;
    expect(value.parentElement).toHaveTextContent(
      '"thread:alpha/run_2:alpha/run_3"',
    );
    expect(value.parentElement.querySelector("wbr")).toBeInTheDocument();
  });

  it("keeps matches in expanded nested values navigable", async () => {
    vi.stubGlobal("CSS", { ...globalThis.CSS, highlights: new Map() });
    vi.stubGlobal("Highlight", class Highlight extends Set {});
    renderPane();
    const user = userEvent.setup();
    await user.click(screen.getByText("1 items"));
    await user.type(screen.getByPlaceholderText("Search"), "observation/span");
    expect(await screen.findByText("1 of 1")).toBeInTheDocument();
  });
});
