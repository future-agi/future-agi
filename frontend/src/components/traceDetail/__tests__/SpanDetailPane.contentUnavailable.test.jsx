import { describe, it, expect, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";

vi.mock("src/components/ScoresListSection/ScoresListSection", () => ({
  default: ({ renderActions }) => (
    <div data-testid="scores-list">{renderActions}</div>
  ),
}));

vi.mock("../EvalsTabView", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => <div data-testid="evals-tab" />,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

const LABEL = "Full content unavailable — preview shown";

const makeEntry = (span) => ({
  observation_span: {
    id: "span-1",
    trace: "trace-1",
    name: "llm call",
    observation_type: "llm",
    start_time: "2026-11-20T12:00:00Z",
    tags: [],
    ...span,
  },
  children: [],
});

const renderPane = (entry, props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={entry}
        projectId="project-1"
        onClose={() => {}}
        {...props}
      />
    </QueryClientProvider>,
  );

describe("SpanDetailPane content_unavailable marker", () => {
  it("marks a span whose input is only the stored preview", () => {
    renderPane(
      makeEntry({ input: "[preview]", content_unavailable: ["input"] }),
    );
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
    expect(screen.getByText(LABEL)).toBeInTheDocument();
  });

  it("shows no marker for a span with its full content", () => {
    renderPane(makeEntry({ input: "full question", output: "full answer" }));
    expect(screen.queryByTestId("content-unavailable-chip")).toBeNull();
    expect(screen.queryByText(LABEL)).toBeNull();
  });

  it("marks only the unavailable span's row in the Log View", async () => {
    const user = userEvent.setup();
    const marked = makeEntry({
      id: "span-marked",
      name: "marked step",
      input: "[preview]",
      content_unavailable: ["output"],
    });
    const full = makeEntry({
      id: "span-full",
      name: "full step",
      input: "full question",
      start_time: "2026-11-20T12:00:01Z",
    });
    renderPane(full, { allSpans: [marked, full] });
    // The selected span has its content: no header chip.
    expect(screen.queryByText(LABEL)).toBeNull();

    await user.click(screen.getByText("Log View"));
    const markers = screen.getAllByTestId("content-unavailable-chip");
    expect(markers).toHaveLength(1);
    expect(markers[0]).toHaveAttribute("aria-label", LABEL);
  });
});
