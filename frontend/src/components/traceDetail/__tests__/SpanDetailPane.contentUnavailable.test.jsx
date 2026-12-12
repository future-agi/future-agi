import { describe, it, expect, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";

// A span whose full input/output could not be loaded carries
// `content_unavailable`; the pane must say the text shown is only a preview.
const { toast } = vi.hoisted(() => ({ toast: vi.fn() }));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toast,
}));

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

const CHIP = "content-unavailable-chip";
const LABEL = "Full content unavailable — preview shown";

const makeEntry = (overrides = {}) => ({
  observation_span: {
    id: "span-1",
    trace: "trace-1",
    name: "llm call",
    observation_type: "llm",
    start_time: "2026-12-01T10:00:00Z",
    tags: [],
    ...overrides,
  },
  children: [],
});

const renderPane = (props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane projectId="project-1" onClose={() => {}} {...props} />
    </QueryClientProvider>,
  );

const markedEntry = makeEntry({
  id: "span-marked",
  name: "marked call",
  start_time: "2026-12-01T10:00:00Z",
  latency_ms: 120,
  cost: 0.002,
  input: "What is the weather?",
  output: "[preview]",
  content_unavailable: ["output"],
});

// latency_ms and cost are set so every copied key survives JSON.stringify.
const fullEntry = makeEntry({
  id: "span-full",
  name: "full call",
  start_time: "2026-12-01T10:00:01Z",
  latency_ms: 80,
  cost: 0.001,
  input: "Hello there",
  output: "Hi, how can I help?",
});

describe("SpanDetailPane content_unavailable", () => {
  it("marks the span header when the full input could not be loaded", () => {
    renderPane({
      entry: makeEntry({
        input: "[preview]",
        output: "Sunny",
        content_unavailable: ["input"],
      }),
    });

    expect(screen.getAllByTestId(CHIP)).toHaveLength(1);
    expect(screen.getByText(LABEL)).toBeInTheDocument();
  });

  it("shows no marker for a span with full content", () => {
    renderPane({
      entry: makeEntry({ input: "Hello there", output: "Hi" }),
    });

    expect(screen.queryByTestId(CHIP)).toBeNull();
    expect(screen.queryByText(LABEL)).toBeNull();
  });

  it("marks only the marked span's row in the Log View", async () => {
    const user = userEvent.setup();
    renderPane({ entry: fullEntry, allSpans: [markedEntry, fullEntry] });

    expect(screen.queryByTestId(CHIP)).toBeNull();

    await user.click(screen.getByText("Log View"));

    const chips = screen.getAllByTestId(CHIP);
    expect(chips).toHaveLength(1);
    expect(chips[0]).toHaveAttribute("aria-label", LABEL);
    expect(chips[0].parentElement).toHaveTextContent("marked call");
    expect(chips[0].parentElement).not.toHaveTextContent("full call");
  });

  it("copies content_unavailable for the marked span only", async () => {
    const user = userEvent.setup();
    renderPane({ entry: fullEntry, allSpans: [markedEntry, fullEntry] });

    await user.click(screen.getByText("Log View"));
    const writeText = vi.spyOn(navigator.clipboard, "writeText");
    await user.click(screen.getByRole("button", { name: "Copy all" }));

    expect(writeText).toHaveBeenCalledTimes(1);
    const rows = JSON.parse(writeText.mock.calls[0][0]);
    const marked = rows.find((row) => row.name === "marked call");
    const full = rows.find((row) => row.name === "full call");

    expect(marked.content_unavailable).toEqual(["output"]);
    expect(marked.output).toBe("[preview]");
    expect(full).not.toHaveProperty("content_unavailable");
    expect(Object.keys(full)).toEqual([
      "name",
      "type",
      "depth",
      "latency_ms",
      "cost",
      "input",
      "output",
    ]);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Log data copied",
        expect.objectContaining({ variant: "info" }),
      ),
    );
  });
});
