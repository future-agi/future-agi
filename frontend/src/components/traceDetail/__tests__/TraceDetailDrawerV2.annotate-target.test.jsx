import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  getSavedViews: vi.fn(() => ({ data: undefined })),
  getTraceDetail: vi.fn(() => ({
    isLoading: false,
    data: {
      trace: {
        id: "trace-1",
        name: "support_order_agent",
        session: "session-1",
        tags: [],
      },
      observation_spans: [
        {
          observation_span: {
            id: "span-root",
            trace: "trace-1",
            parent_span_id: null,
            name: "support_order_agent",
            observation_type: "agent",
            start_time: "2026-12-29T10:48:23Z",
          },
          children: [
            {
              observation_span: {
                id: "span-child",
                trace: "trace-1",
                parent_span_id: "span-root",
                name: "GenerateContent",
                observation_type: "llm",
                start_time: "2026-12-29T10:48:24Z",
              },
              children: [],
            },
          ],
        },
      ],
    },
  })),
  sharedIssueTrace: vi.fn(() => ({ isLoading: false, data: undefined })),
  useQueueItemsForSource: vi.fn(),
  bulkCreate: vi.fn(),
  spanPaneProps: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: (...args) => mocks.getSavedViews(...args),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
}));

vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));

vi.mock("src/api/shared-links", async (importOriginal) => ({
  ...(await importOriginal()),
  useSharedIssueTrace: (...args) => mocks.sharedIssueTrace(...args),
}));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: true, canDelete: true }),
}));

vi.mock("../DrawerToolbar", () => ({
  default: () => null,
}));

vi.mock("../DrawerHeader", () => ({
  default: () => null,
}));

vi.mock("../TraceLeftPanel", () => ({
  default: () => null,
}));

vi.mock("../SpanDetailPane", () => ({
  default: (props) => {
    mocks.spanPaneProps(props);
    return null;
  },
}));

vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({
    default: () => null,
  }),
);

vi.mock("src/components/traceDetailDrawer/AddLabelDrawer", () => ({
  default: () => null,
}));

vi.mock(
  "src/api/annotation-queues/annotation-queues",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useQueueItemsForSource: (...args) => mocks.useQueueItemsForSource(...args),
  }),
);

vi.mock("src/api/scores/scores", async (importOriginal) => ({
  ...(await importOriginal()),
  useBulkCreateScores: () => ({
    mutate: mocks.bulkCreate,
    isPending: false,
  }),
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const makeQueueResponse = ({
  item = null,
  existingScores = {},
  existingLabelNotes = {},
} = {}) => ({
  data: [
    {
      queue: {
        id: "queue-default",
        name: "Default - qa2-1229-agents",
        instructions: "",
        is_default: true,
      },
      item,
      labels: [
        {
          id: "label-cat",
          name: "qa2-1229-cat",
          type: "categorical",
          settings: { options: ["Good", "Needs work", "Wrong"] },
          allow_notes: true,
        },
      ],
      existing_scores: existingScores,
      existing_notes: "",
      existing_label_notes: existingLabelNotes,
    },
  ],
  isLoading: false,
  isError: false,
  isFetching: false,
  refetch: vi.fn(),
});

const renderDrawer = (props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
        {...props}
      />
    </QueryClientProvider>,
  );

describe("TraceDetailDrawerV2 inline annotation target", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    vi.clearAllMocks();
    mocks.useQueueItemsForSource.mockReturnValue(makeQueueResponse());
  });

  it("targets the selected child span as observation_span instead of overwriting the root trace", async () => {
    const user = userEvent.setup();
    renderDrawer();

    const onSelectSpan = mocks.spanPaneProps.mock.lastCall[0].onSelectSpan;
    act(() => {
      onSelectSpan("span-child");
    });

    const onAction = mocks.spanPaneProps.mock.lastCall[0].onAction;
    act(() => {
      onAction("annotate");
    });

    expect(mocks.useQueueItemsForSource).toHaveBeenLastCalledWith(
      [
        {
          sourceType: "observation_span",
          sourceId: "span-child",
          projectId: "project-1",
        },
      ],
      { projectId: "project-1" },
    );

    const queueHeader = screen.getByText(
      "Default - qa2-1229-agents",
    ).parentElement;
    expect(within(queueHeader).getByText("Span")).toBeInTheDocument();
    expect(within(queueHeader).queryByText("Trace")).not.toBeInTheDocument();

    await user.click(screen.getByText("Good"));
    await user.type(
      screen.getByPlaceholderText("Add notes for this label..."),
      "QA2 inline child span note",
    );
    await user.click(screen.getByRole("button", { name: /save/i }));

    expect(mocks.bulkCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        sourceType: "observation_span",
        sourceId: "span-child",
        spanNotesSourceId: "span-child",
        projectId: "project-1",
        scores: [
          {
            label_id: "label-cat",
            value: { selected: ["Good"] },
            notes: "QA2 inline child span note",
          },
        ],
      }),
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  it("targets the trace when the root span is selected from the traces view", async () => {
    const user = userEvent.setup();
    renderDrawer();

    const onAction = mocks.spanPaneProps.mock.lastCall[0].onAction;
    act(() => {
      onAction("annotate");
    });

    expect(mocks.useQueueItemsForSource).toHaveBeenLastCalledWith(
      [
        {
          sourceType: "trace",
          sourceId: "trace-1",
          spanNotesSourceId: "span-root",
          projectId: "project-1",
        },
        {
          sourceType: "observation_span",
          sourceId: "span-root",
          projectId: "project-1",
        },
        {
          sourceType: "trace_session",
          sourceId: "session-1",
          spanNotesSourceId: "span-root",
          projectId: "project-1",
        },
      ],
      { projectId: "project-1" },
    );

    const queueHeader = screen.getByText(
      "Default - qa2-1229-agents",
    ).parentElement;
    expect(within(queueHeader).getByText("Trace")).toBeInTheDocument();

    await user.click(screen.getByText("Needs work"));
    await user.type(
      screen.getByPlaceholderText("Add notes for this label..."),
      "QA2 inline root trace note",
    );
    await user.click(screen.getByRole("button", { name: /save/i }));

    expect(mocks.bulkCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        sourceType: "trace",
        sourceId: "trace-1",
        spanNotesSourceId: "span-root",
        projectId: "project-1",
        scores: [
          {
            label_id: "label-cat",
            value: { selected: ["Needs work"] },
            notes: "QA2 inline root trace note",
          },
        ],
      }),
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  it("targets observation_span when opened from spans with initialSpanId set to the root span", async () => {
    const user = userEvent.setup();
    renderDrawer({ initialSpanId: "span-root" });

    const onAction = mocks.spanPaneProps.mock.lastCall[0].onAction;
    act(() => {
      onAction("annotate");
    });

    expect(mocks.useQueueItemsForSource).toHaveBeenLastCalledWith(
      [
        {
          sourceType: "observation_span",
          sourceId: "span-root",
          projectId: "project-1",
        },
      ],
      { projectId: "project-1" },
    );

    const queueHeader = screen.getByText(
      "Default - qa2-1229-agents",
    ).parentElement;
    expect(within(queueHeader).getByText("Span")).toBeInTheDocument();

    await user.click(screen.getByText("Good"));
    await user.click(screen.getByRole("button", { name: /save/i }));

    expect(mocks.bulkCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        sourceType: "observation_span",
        sourceId: "span-root",
        projectId: "project-1",
      }),
      expect.anything(),
    );
  });

  it("targets observation_span when opened directly with initialAnnotate on a child span", () => {
    renderDrawer({ initialSpanId: "span-child", initialAnnotate: true });

    expect(mocks.useQueueItemsForSource).toHaveBeenLastCalledWith(
      [
        {
          sourceType: "observation_span",
          sourceId: "span-child",
          projectId: "project-1",
        },
      ],
      { projectId: "project-1" },
    );

    const queueHeader = screen.getByText(
      "Default - qa2-1229-agents",
    ).parentElement;
    expect(within(queueHeader).getByText("Span")).toBeInTheDocument();
  });

  it("updates an existing child span queue item without targeting the root trace", async () => {
    const user = userEvent.setup();
    mocks.useQueueItemsForSource.mockReturnValue(
      makeQueueResponse({
        item: {
          id: "item-child",
          status: "completed",
          source_type: "observation_span",
          source_id: "span-child",
        },
        existingScores: { "label-cat": { selected: ["Good"] } },
        existingLabelNotes: { "label-cat": "existing child note" },
      }),
    );

    renderDrawer();

    const onSelectSpan = mocks.spanPaneProps.mock.lastCall[0].onSelectSpan;
    act(() => {
      onSelectSpan("span-child");
    });

    const onAction = mocks.spanPaneProps.mock.lastCall[0].onAction;
    act(() => {
      onAction("annotate");
    });

    const queueHeader = screen.getByText(
      "Default - qa2-1229-agents",
    ).parentElement;
    expect(within(queueHeader).getByText("Span")).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /update/i })).toBeEnabled();
    });
    await user.click(screen.getByRole("button", { name: /update/i }));

    expect(mocks.bulkCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        sourceType: "observation_span",
        sourceId: "span-child",
        queueItemId: "item-child",
        projectId: "project-1",
        scores: [
          {
            label_id: "label-cat",
            value: { selected: ["Good"] },
            notes: "existing child note",
          },
        ],
      }),
      expect.anything(),
    );
  });
});
