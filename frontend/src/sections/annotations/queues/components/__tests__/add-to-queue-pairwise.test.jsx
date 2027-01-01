import { beforeEach, describe, expect, it, vi } from "vitest";
import { useState } from "react";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";
import AddToQueueDialog from "../add-to-queue-dialog";

const mocks = vi.hoisted(() => ({
  addItems: vi.fn(),
  addPairs: vi.fn(),
  created: null,
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/annotations/queues/create-queue-drawer", () => ({
  default: ({ open, onCreated }) =>
    open ? (
      <button type="button" onClick={() => onCreated(mocks.created)}>
        Finish creating the queue
      </button>
    ) : null,
}));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  extractErrorMessage: (error, fallback) => error?.result || fallback,
  useAddQueueItems: () => ({ mutate: mocks.addItems, isPending: false }),
  useAddQueuePairs: () => ({ mutate: mocks.addPairs, isPending: false }),
  useAnnotationQueuesList: () => ({
    data: {
      results: [
        {
          id: "pairs",
          name: "Compare answers",
          mode: "pairwise",
          status: "active",
          viewer_role: "manager",
        },
        {
          id: "items",
          name: "Label answers",
          mode: "standard",
          status: "active",
          viewer_role: "manager",
        },
      ],
    },
    isLoading: false,
  }),
}));

// Some screens render the dialog only while it is open, as the dataset page does.
function Screen(props) {
  const [anchorEl, setAnchorEl] = useState(document.body);
  if (!anchorEl) return <p>Closed</p>;
  return (
    <AddToQueueDialog
      anchorEl={anchorEl}
      onClose={() => setAnchorEl(null)}
      sourceType="trace"
      projectId="project-1"
      itemName="Trace"
      {...props}
    />
  );
}

const source = (source_id) => ({
  source_type: "trace",
  source_id,
  project_id: "project-1",
});

beforeEach(() => vi.clearAllMocks());

describe("adding a selection to a pairwise queue", () => {
  it("adds exactly two selected traces as one pair", async () => {
    const user = userEvent.setup();
    const onSuccess = vi.fn();
    render(<Screen sourceIds={["trace-a", "trace-b"]} onSuccess={onSuccess} />);

    await user.click(screen.getByText("Compare answers"));
    expect(
      screen.getByRole("dialog", { name: "Add pair to Compare answers" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Add pair" }));

    const [payload, callbacks] = mocks.addPairs.mock.calls[0];
    expect(payload).toEqual({
      queueId: "pairs",
      pairs: [{ source_a: source("trace-a"), source_b: source("trace-b") }],
    });
    act(() =>
      callbacks.onSuccess({ data: { result: { added: 1, duplicates: 0 } } }),
    );
    expect(onSuccess).toHaveBeenCalledOnce();
    expect(screen.getByText("Closed")).toBeInTheDocument();
    expect(mocks.addItems).not.toHaveBeenCalled();
  });

  it.each([
    ["one trace", { sourceIds: ["trace-a"] }],
    ["three traces", { sourceIds: ["a", "b", "c"] }],
    // Here the two ids are the ones left out of the selection.
    [
      "all matching traces",
      { selectionMode: "filter", sourceIds: ["trace-a", "trace-b"] },
    ],
  ])("does not offer the queue for %s", async (_case, props) => {
    render(<Screen {...props} />);

    const item = screen.getByText("Compare answers").closest("li");
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveTextContent("Select exactly two");
    expect(
      screen.getByRole("menuitem", { name: "Label answers" }),
    ).not.toHaveAttribute("aria-disabled");
  });

  it("puts the pair in a queue that was just created", async () => {
    const user = userEvent.setup();
    mocks.created = { id: "new", name: "New pairs", mode: "pairwise" };
    render(<Screen sourceIds={["trace-a", "trace-b"]} />);

    await user.click(screen.getByText("Create new queue"));
    await user.click(screen.getByText("Finish creating the queue"));
    await user.click(await screen.findByRole("button", { name: "Add pair" }));

    expect(mocks.addPairs.mock.calls[0][0].queueId).toBe("new");
    expect(mocks.addItems).not.toHaveBeenCalled();
  });

  it("still adds items to a standard queue that was just created", async () => {
    const user = userEvent.setup();
    mocks.created = { id: "new", name: "New items", mode: "standard" };
    render(<Screen sourceIds={["trace-a", "trace-b"]} />);

    await user.click(screen.getByText("Create new queue"));
    await user.click(screen.getByText("Finish creating the queue"));

    const [payload, callbacks] = mocks.addItems.mock.calls[0];
    expect(payload.queueId).toBe("new");
    expect(payload.items).toHaveLength(2);
    // The list of queues does not come back while the items are being added.
    expect(screen.queryByText("Label answers")).toBeNull();
    act(() => callbacks.onSuccess({ data: { result: { added: 2 } } }));
    await waitFor(() => expect(screen.getByText("Closed")).toBeInTheDocument());
  });

  it("closes without a selection lost when that add fails", async () => {
    const user = userEvent.setup();
    const onSuccess = vi.fn();
    mocks.created = { id: "new", name: "New items", mode: "standard" };
    render(<Screen sourceIds={["trace-a"]} onSuccess={onSuccess} />);

    await user.click(screen.getByText("Create new queue"));
    await user.click(screen.getByText("Finish creating the queue"));
    act(() => mocks.addItems.mock.calls[0][1].onError(new Error("offline")));

    await waitFor(() => expect(screen.getByText("Closed")).toBeInTheDocument());
    expect(onSuccess).not.toHaveBeenCalled();
  });
});
