import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import CreateQueueDrawer from "../create-queue-drawer";

// Auto-invoke onSuccess so the drawer's chained status update can fire.
const mockCreateQueue = vi.fn((_payload, opts) => opts?.onSuccess?.());
const mockUpdateQueue = vi.fn((_payload, opts) => opts?.onSuccess?.());
const mockUpdateStatus = vi.fn((_payload, opts) => opts?.onSuccess?.());

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useCreateAnnotationQueue: () => ({
    mutate: mockCreateQueue,
    isPending: false,
  }),
  useUpdateAnnotationQueue: () => ({
    mutate: mockUpdateQueue,
    isPending: false,
  }),
  useUpdateAnnotationQueueStatus: () => ({
    mutate: mockUpdateStatus,
    isPending: false,
  }),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

// Return a STABLE user object. The drawer's reset effect lists `user` in its
// deps; a fresh object each render would re-run the effect → reset() → re-render
// in an infinite loop (the real auth context is memoized, so it stays stable).
vi.mock("src/auth/hooks", () => {
  const user = { id: "user-1" };
  return { useAuthContext: () => ({ user }) };
});

vi.mock("../components/label-picker", () => ({
  default: () => <div data-testid="label-picker" />,
}));

vi.mock("../components/annotator-picker", () => ({
  default: () => <div data-testid="annotator-picker" />,
}));

// A row of the queue list, as AnnotationQueueSerializer returns it
// (model_hub/serializers/annotation_queues.py). A label row's own `id` is not
// the label's: that one is `label_id`.
const ACTIVE_QUEUE = {
  id: "queue-1",
  name: "Hallucination QA",
  description: "",
  instructions: "",
  mode: "standard",
  status: "active",
  assignment_strategy: "manual",
  annotations_required: 1,
  reservation_timeout_minutes: 60,
  requires_review: false,
  auto_assign: false,
  organization: "org-1",
  project: null,
  dataset: null,
  agent_definition: null,
  is_default: false,
  labels: [
    {
      id: "queue-label-1",
      label_id: "label-1",
      name: "Sentiment",
      type: "categorical",
      required: true,
      order: 0,
    },
  ],
  annotators: [],
  label_count: 1,
  annotator_count: 0,
  item_count: 0,
  completed_count: 0,
  created_by: "user-1",
  created_by_name: "Avery",
  viewer_role: "manager",
  viewer_roles: ["manager"],
  deleted: false,
  created_at: "2026-01-05T09:00:00Z",
};

const PAIRWISE_QUEUE = {
  ...ACTIVE_QUEUE,
  mode: "pairwise",
  labels: [],
  label_count: 0,
};

// The same fields annotation-queues-view.jsx sets when a queue is duplicated.
const duplicateOf = (queue) => ({
  ...queue,
  id: undefined,
  name: `Copy of ${queue.name}`,
  status: "draft",
  _isDuplicate: true,
  _sourceQueueId: queue.id,
});

describe("CreateQueueDrawer status update", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("routes a changed status through the dedicated update-status endpoint", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(
      <CreateQueueDrawer open onClose={onClose} editQueue={ACTIVE_QUEUE} />,
    );

    // active -> paused is a valid transition; pick it from the Status select.
    await user.click(screen.getByRole("combobox", { name: /status/i }));
    await user.click(await screen.findByRole("option", { name: "Paused" }));

    await user.click(screen.getByRole("button", { name: /save changes/i }));

    await waitFor(() => {
      // Status must NOT ride the general queue update (it's read-only there and
      // is silently dropped — the bug). It goes through update-status instead.
      expect(mockUpdateStatus).toHaveBeenCalledWith(
        expect.objectContaining({ id: "queue-1", status: "paused" }),
        expect.any(Object),
      );
    });
    expect(mockUpdateQueue).toHaveBeenCalledWith(
      expect.not.objectContaining({ status: expect.anything() }),
      expect.any(Object),
    );
  });

  it("does not call update-status when the status is unchanged", async () => {
    const user = userEvent.setup();
    render(
      <CreateQueueDrawer open onClose={vi.fn()} editQueue={ACTIVE_QUEUE} />,
    );

    // Save without touching the Status select. A same-status transition is
    // rejected by the state machine, so it must be skipped entirely.
    await user.click(screen.getByRole("button", { name: /save changes/i }));

    await waitFor(() => {
      expect(mockUpdateQueue).toHaveBeenCalledOnce();
    });
    expect(mockUpdateStatus).not.toHaveBeenCalled();
  });

  it("does not offer an unreachable status target (no transition leads to draft)", async () => {
    const user = userEvent.setup();
    render(
      <CreateQueueDrawer open onClose={vi.fn()} editQueue={ACTIVE_QUEUE} />,
    );

    await user.click(screen.getByRole("combobox", { name: /status/i }));

    expect(screen.getByRole("option", { name: "Paused" })).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Completed" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Draft" })).toBeNull();
  });
});

describe("CreateQueueDrawer pairwise mode", () => {
  beforeEach(() => vi.clearAllMocks());

  it("creates a pairwise queue without asking for labels", async () => {
    const user = userEvent.setup();
    render(<CreateQueueDrawer open onClose={vi.fn()} />);
    const modeField = screen.getByRole("combobox", { name: /queue mode/i });
    expect(modeField).toHaveTextContent("Standard");
    expect(screen.getByText("Annotation Labels")).toBeInTheDocument();

    await user.type(screen.getByLabelText(/queue name/i), "Compare answers");
    await user.click(modeField);
    await user.click(screen.getByRole("option", { name: "Pairwise" }));

    expect(screen.queryByText("Annotation Labels")).toBeNull();
    expect(screen.getByText(/vote A, B or tie/i)).toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: /create annotation queue/i }),
    );

    await waitFor(() => expect(mockCreateQueue).toHaveBeenCalledOnce());
    expect(mockCreateQueue.mock.calls[0][0]).toMatchObject({
      name: "Compare answers",
      mode: "pairwise",
    });
    // The server refuses labels for such a queue.
    expect(mockCreateQueue.mock.calls[0][0]).not.toHaveProperty("label_ids");
  });

  it("creates a standard queue from a copy of a standard one", async () => {
    const user = userEvent.setup();
    render(
      <CreateQueueDrawer
        open
        onClose={vi.fn()}
        editQueue={duplicateOf(ACTIVE_QUEUE)}
      />,
    );
    // The copied items are single items, so the copy keeps the mode.
    const modeField = screen.getByRole("combobox", { name: /queue mode/i });
    expect(modeField).toHaveTextContent("Standard");
    expect(modeField).toHaveAttribute("aria-disabled", "true");

    await user.click(
      screen.getByRole("button", { name: /create annotation queue/i }),
    );

    await waitFor(() => expect(mockCreateQueue).toHaveBeenCalledOnce());
    expect(mockCreateQueue.mock.calls[0][0]).toMatchObject({
      name: "Copy of Hallucination QA",
      mode: "standard",
      label_ids: ["label-1"],
    });
  });

  it("still shows the mode in a copy of a pairwise queue", async () => {
    const user = userEvent.setup();
    render(
      <CreateQueueDrawer
        open
        onClose={vi.fn()}
        editQueue={duplicateOf(PAIRWISE_QUEUE)}
      />,
    );
    expect(
      screen.getByRole("combobox", { name: /queue mode/i }),
    ).toHaveTextContent("Pairwise");

    await user.click(
      screen.getByRole("button", { name: /create annotation queue/i }),
    );

    await waitFor(() => expect(mockCreateQueue).toHaveBeenCalledOnce());
    expect(mockCreateQueue.mock.calls[0][0]).toMatchObject({
      name: "Copy of Hallucination QA",
      mode: "pairwise",
    });
    expect(mockCreateQueue.mock.calls[0][0]).not.toHaveProperty("label_ids");
    expect(mockCreateQueue.mock.calls[0][0]).not.toHaveProperty("status");
    expect(mockUpdateStatus).not.toHaveBeenCalled();
  });

  it("keeps pairwise mode immutable when editing and does not require labels", async () => {
    const user = userEvent.setup();
    render(
      <CreateQueueDrawer open onClose={vi.fn()} editQueue={PAIRWISE_QUEUE} />,
    );
    const modeField = screen.getByRole("combobox", { name: /queue mode/i });
    expect(modeField).toHaveTextContent("Pairwise");
    expect(modeField).toHaveAttribute("aria-disabled", "true");
    await user.click(screen.getByRole("button", { name: /save changes/i }));
    await waitFor(() => expect(mockUpdateQueue).toHaveBeenCalledOnce());
    expect(mockUpdateQueue.mock.calls[0][0]).not.toHaveProperty("mode");
    expect(mockUpdateQueue.mock.calls[0][0]).not.toHaveProperty("label_ids");
  });
});

describe("CreateQueueDrawer label requirement", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("blocks create and shows an inline error when no label is selected", async () => {
    const user = userEvent.setup();
    render(<CreateQueueDrawer open onClose={vi.fn()} />);

    await user.type(screen.getByLabelText(/queue name/i), "Hallucination QA");
    await user.click(
      screen.getByRole("button", { name: /create annotation queue/i }),
    );

    expect(
      await screen.findByText(/at least one label is required/i),
    ).toBeInTheDocument();
    expect(mockCreateQueue).not.toHaveBeenCalled();
  });
});

describe("CreateQueueDrawer automatic assignment", () => {
  beforeEach(() => vi.clearAllMocks());

  it("keeps the queue's strategy, and refuses more than one submission per item with it", async () => {
    const user = userEvent.setup();
    render(
      <CreateQueueDrawer
        open
        onClose={vi.fn()}
        editQueue={{ ...ACTIVE_QUEUE, assignment_strategy: "round_robin" }}
      />,
    );
    await user.click(screen.getByText("Advanced settings"));
    expect(screen.getByRole("radio", { name: "Round Robin" })).toBeChecked();
    expect(screen.queryByRole("radio", { name: "Load Balanced" })).toBeNull();

    const count = screen.getByLabelText("Submissions per item");
    await user.clear(count);
    await user.type(count, "2");
    await user.click(screen.getByRole("button", { name: /save changes/i }));
    expect(
      await screen.findByText(/Set this to 1, or choose the Manual strategy/),
    ).toBeInTheDocument();
    expect(mockUpdateQueue).not.toHaveBeenCalled();

    await user.click(screen.getByRole("radio", { name: "Manual" }));
    await user.click(screen.getByRole("button", { name: /save changes/i }));
    await waitFor(() => expect(mockUpdateQueue).toHaveBeenCalledOnce());
    expect(mockUpdateQueue.mock.calls[0][0]).toMatchObject({
      assignment_strategy: "manual",
      annotations_required: 2,
    });
  });
});

describe("CreateQueueDrawer header close button", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders an accessible non-shrinking Close button that invokes onClose", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<CreateQueueDrawer open onClose={onClose} />);

    const closeBtn = screen.getByRole("button", { name: "Close" });
    expect(closeBtn).toBeVisible();
    await user.click(closeBtn);
    expect(onClose).toHaveBeenCalledOnce();
  });
});
