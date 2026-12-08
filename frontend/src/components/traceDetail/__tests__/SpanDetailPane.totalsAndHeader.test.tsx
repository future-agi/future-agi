import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";
import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const drawerState = vi.hoisted(() => ({
  data: undefined as Record<string, unknown> | undefined,
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: drawerState.data, isLoading: false }),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
  useReorderSavedViews: () => ({ mutate: vi.fn() }),
}));

vi.mock("src/api/shared-links", async (importOriginal) => ({
  ...(await importOriginal()),
  useSharedIssueTrace: () => ({ data: undefined, isLoading: false }),
}));

vi.mock("src/sections/skills/contexts/ContextTraceCaptureAction", () => ({
  default: () => <button type="button">Save as test case</button>,
}));

vi.mock("src/sections/skills/contexts/physical-capture-ref", () => ({
  physicalCaptureRef: (
    projectId: string | undefined,
    span: { id?: string } | null | undefined,
  ) =>
    projectId && span?.id ? { project_id: projectId, span_id: span.id } : null,
  contextHintFrom: () => null,
}));

vi.mock("src/sections/skills/runtime/skillTracesFlag", () => ({
  useSkillTracesEnabled: () => false,
}));

vi.mock("src/sections/projects/LLMTracing/GraphSection/AgentGraph", () => ({
  default: () => <div data-testid="agent-graph" />,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }: { icon: string }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

const rootSpan = {
  id: "23bfbf85d2144e17",
  trace: "a175bd95-b0a7-4c09-bc7f-a7cc769562e4",
  parent_span_id: null,
  name: "Crew.kickoff",
  observation_type: "chain",
  status: "OK",
  start_time: "2026-12-08T07:00:00Z",
  latency_ms: 51365,
  prompt_tokens: 106023,
  completion_tokens: 43560,
  total_tokens: 149583,
  cost: 0,
  tags: [],
};

const childLlmSpan = {
  id: "6ed44dcc7f924d88",
  trace: "a175bd95-b0a7-4c09-bc7f-a7cc769562e4",
  parent_span_id: "23bfbf85d2144e17",
  name: "Messages",
  observation_type: "llm",
  model: "claude-haiku-4-5-20251001",
  provider: "anthropic",
  status: "OK",
  start_time: "2026-12-08T07:00:05Z",
  latency_ms: 8100,
  prompt_tokens: 150,
  completion_tokens: 913,
  total_tokens: 1063,
  cost: 0.004715,
  tags: [],
};

const traceSummary = {
  total_spans: 16,
  total_duration_ms: 51365,
  total_tokens: 179401,
  total_prompt_tokens: 130160,
  total_completion_tokens: 49241,
  total_cost: 0.052542,
};

const rootEntry = {
  observation_span: rootSpan,
  children: [{ observation_span: childLlmSpan, children: [] }],
};

function renderWithQuery(node: React.ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{node}</QueryClientProvider>,
  );
}

describe("SpanDetailPane rolled-up totals and header layout", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
  });

  it("displays rolled-up trace summary tokens and cost on the root span instead of root-only values", () => {
    renderWithQuery(
      <SpanDetailPane
        entry={rootEntry}
        allSpans={[rootEntry]}
        isRootSpan
        traceSummary={traceSummary}
        projectId="project-1"
        onClose={vi.fn()}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getByText("Total tokens : 179.4K")).toBeInTheDocument();
    expect(screen.getByText("Prompt tokens : 130.2K")).toBeInTheDocument();
    expect(screen.getByText("Completion tokens : 49.2K")).toBeInTheDocument();
    expect(screen.getByText("Cost : $0.0525")).toBeInTheDocument();
    expect(screen.queryByText("Total tokens : 149.6K")).not.toBeInTheDocument();
    expect(screen.queryByText("Cost : $0.00")).not.toBeInTheDocument();
    // AgentPreview inline summary also reflects the rolled-up totals.
    expect(screen.getByText("179.4K tokens")).toBeInTheDocument();
    expect(screen.getByText("$0.0525")).toBeInTheDocument();
  });

  it("displays a child span's own tokens and cost without leaking the trace summary", () => {
    renderWithQuery(
      <SpanDetailPane
        entry={{ observation_span: childLlmSpan, children: [] }}
        allSpans={[rootEntry]}
        isRootSpan={false}
        traceSummary={traceSummary}
        projectId="project-1"
        onClose={vi.fn()}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getByText("Total tokens : 1,063")).toBeInTheDocument();
    expect(screen.getByText("Prompt tokens : 150")).toBeInTheDocument();
    expect(screen.getByText("Completion tokens : 913")).toBeInTheDocument();
    expect(screen.getByText("Cost : $0.0047")).toBeInTheDocument();
    expect(screen.queryByText("Total tokens : 179.4K")).not.toBeInTheDocument();
    expect(screen.queryByText("Cost : $0.0525")).not.toBeInTheDocument();
  });

  it("omits the Cost chip when root traceSummary total_cost is unknown (null)", () => {
    renderWithQuery(
      <SpanDetailPane
        entry={rootEntry}
        allSpans={[rootEntry]}
        isRootSpan
        traceSummary={{
          ...traceSummary,
          total_cost: null,
        }}
        projectId="project-1"
        onClose={vi.fn()}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getByText("Total tokens : 179.4K")).toBeInTheDocument();
    expect(screen.queryByText(/^Cost : /)).not.toBeInTheDocument();
  });

  it("wraps header actions separately from a protected identity block so the title and span ID cannot collide with Save as test case", () => {
    renderWithQuery(
      <SpanDetailPane
        entry={rootEntry}
        allSpans={[rootEntry]}
        isRootSpan
        traceSummary={traceSummary}
        projectId="project-1"
        onClose={vi.fn()}
        onAction={vi.fn()}
      />,
    );

    const titleEl = screen.getByTitle("Crew.kickoff");
    const spanIdEl = screen.getByTitle("23bfbf85d2144e17");
    const saveBtn = screen.getByRole("button", { name: "Save as test case" });
    const actionsBtn = screen.getByRole("button", { name: "Actions" });

    // Both title and span ID truncate cleanly rather than overflowing into sibling buttons.
    expect(window.getComputedStyle(titleEl).whiteSpace).toBe("nowrap");
    expect(window.getComputedStyle(titleEl).overflow).toBe("hidden");
    expect(window.getComputedStyle(spanIdEl).whiteSpace).toBe("nowrap");
    expect(window.getComputedStyle(spanIdEl).overflow).toBe("hidden");

    // Identity block and action controls live in distinct siblings of a wrapping row.
    const identityBlock = titleEl.closest("div")?.parentElement as HTMLElement;
    const actionsGroup = saveBtn.parentElement as HTMLElement;
    expect(actionsGroup).toContainElement(actionsBtn);
    expect(identityBlock).toContainElement(spanIdEl);
    expect(identityBlock).not.toBe(actionsGroup);

    const headerRow = actionsGroup.parentElement as HTMLElement;
    expect(headerRow).toContainElement(identityBlock);
    expect(window.getComputedStyle(headerRow).flexWrap).toBe("wrap");
    expect(window.getComputedStyle(identityBlock).overflow).toBe("hidden");
    expect(window.getComputedStyle(actionsGroup).flexShrink).toBe("0");
  });
});

describe("TraceDetailDrawerV2 rolled-up totals integration", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    drawerState.data = {
      trace: { id: rootSpan.trace, tags: [] },
      observation_spans: [rootEntry],
      summary: traceSummary,
      graph: { nodes: [], edges: [] },
    };
  });

  it("shows rolled-up totals when opening on the root span and switches to child metrics when a child span is clicked", async () => {
    const user = userEvent.setup();
    renderWithQuery(
      <TraceDetailDrawerV2
        open
        traceId={rootSpan.trace}
        projectId="project-1"
        onClose={vi.fn()}
      />,
    );

    // Root auto-selected: chips and tree root show rolled-up totals, never $0.00 / 149.6K.
    expect(screen.getByText("Total tokens : 179.4K")).toBeInTheDocument();
    expect(screen.getByText("Prompt tokens : 130.2K")).toBeInTheDocument();
    expect(screen.getByText("Completion tokens : 49.2K")).toBeInTheDocument();
    expect(screen.getByText("Cost : $0.0525")).toBeInTheDocument();
    expect(screen.getByText("179.4K")).toBeInTheDocument();
    expect(screen.queryByText("149.6K")).not.toBeInTheDocument();
    expect(screen.queryByText("Cost : $0.00")).not.toBeInTheDocument();

    // Selecting a child LLM span switches the detail pane to that span's own metrics.
    await user.click(screen.getByText("Messages"));
    expect(screen.getByText("Total tokens : 1,063")).toBeInTheDocument();
    expect(screen.getByText("Cost : $0.0047")).toBeInTheDocument();
    expect(screen.queryByText("Total tokens : 179.4K")).not.toBeInTheDocument();
  });
});
