import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import CreateQueueDrawer from "../create-queue-drawer";

const mockCreateQueue = vi.fn((_payload, opts) =>
  opts?.onSuccess?.({ data: { result: { id: "queue-copy-1" } } }),
);
const mockUpdateQueue = vi.fn();
const mockUpdateStatus = vi.fn();

vi.mock("src/api/annotation-queues/annotation-queues", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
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
  };
});

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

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

const DUPLICATE_STANDARD_QUEUE = {
  id: undefined,
  _isDuplicate: true,
  _sourceQueueId: "queue-orig-1",
  name: "Copy of Hallucination QA",
  description: "Duplicate test",
  status: "draft",
  mode: "standard",
  item_count: 2,
  annotations_required: 1,
  annotators: [{ user_id: "user-1", role: "manager", roles: ["manager", "annotator"] }],
  labels: [{ id: "label-1", name: "Sentiment" }],
};

describe("CreateQueueDrawer duplicate with items", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("copies items from the original queue by default when duplicating", async () => {
    const user = userEvent.setup();
    const getSpy = vi.spyOn(axios, "get").mockResolvedValueOnce({
      data: {
        result: {
          count: 2,
          results: [
            { source_type: "trace", source_id: "trace-1", metadata: { tag: "a" } },
            {
              source_type: "observation_span",
              source_id: "span-2",
              metadata: {},
            },
          ],
        },
      },
    });
    const postSpy = vi.spyOn(axios, "post").mockResolvedValueOnce({
      data: { result: { added: 2, duplicates: 0, errors: [] } },
    });
    const onClose = vi.fn();

    render(
      <CreateQueueDrawer
        open
        onClose={onClose}
        editQueue={DUPLICATE_STANDARD_QUEUE}
      />,
    );

    const checkbox = screen.getByRole("checkbox", {
      name: /include items from original queue \(2\)/i,
    });
    expect(checkbox).toBeChecked();

    await user.click(
      screen.getByRole("button", { name: /create annotation queue/i }),
    );

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        expect.stringContaining("/queue-copy-1/items/add-items/"),
        {
          items: [
            { source_type: "trace", source_id: "trace-1", metadata: { tag: "a" } },
            {
              source_type: "observation_span",
              source_id: "span-2",
              metadata: {},
            },
          ],
        },
      );
    });
    expect(getSpy).toHaveBeenCalledWith(
      expect.stringContaining("/queue-orig-1/items/"),
      { params: { page: 1, limit: 100, ordering: "created_at" } },
    );
    expect(onClose).toHaveBeenCalled();

    getSpy.mockRestore();
    postSpy.mockRestore();
  });

  it("skips copying items when the checkbox is unchecked", async () => {
    const user = userEvent.setup();
    const getSpy = vi.spyOn(axios, "get");
    const postSpy = vi.spyOn(axios, "post");
    const onClose = vi.fn();

    render(
      <CreateQueueDrawer
        open
        onClose={onClose}
        editQueue={DUPLICATE_STANDARD_QUEUE}
      />,
    );

    const checkbox = screen.getByRole("checkbox", {
      name: /include items from original queue/i,
    });
    await user.click(checkbox);
    expect(checkbox).not.toBeChecked();

    await user.click(
      screen.getByRole("button", { name: /create annotation queue/i }),
    );

    await waitFor(() => {
      expect(onClose).toHaveBeenCalled();
    });
    expect(getSpy).not.toHaveBeenCalled();
    expect(postSpy).not.toHaveBeenCalled();

    getSpy.mockRestore();
    postSpy.mockRestore();
  });

  it("does not show the include-items checkbox when creating a brand new queue", () => {
    render(<CreateQueueDrawer open onClose={vi.fn()} />);
    expect(
      screen.queryByRole("checkbox", { name: /include items from original queue/i }),
    ).toBeNull();
  });

  it("copies pairwise queue items without metadata and preserves project_id", async () => {
    const user = userEvent.setup();
    const getSpy = vi.spyOn(axios, "get").mockResolvedValueOnce({
      data: {
        result: {
          count: 1,
          results: [
            {
              source_type: "pairwise",
              source_a: {
                source_type: "observation_span",
                source_id: "span-a",
                project_id: "proj-1",
              },
              source_b: {
                source_type: "observation_span",
                source_id: "span-b",
              },
              metadata: { ignored: true },
            },
          ],
        },
      },
    });
    const postSpy = vi.spyOn(axios, "post").mockResolvedValueOnce({
      data: { result: { added: 1 } },
    });
    const onClose = vi.fn();

    render(
      <CreateQueueDrawer
        open
        onClose={onClose}
        editQueue={{
          ...DUPLICATE_STANDARD_QUEUE,
          mode: "pairwise",
          item_count: 1,
        }}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: /create annotation queue/i }),
    );

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        expect.stringContaining("/queue-copy-1/items/add-pairs/"),
        {
          pairs: [
            {
              source_a: {
                source_type: "observation_span",
                source_id: "span-a",
                project_id: "proj-1",
              },
              source_b: {
                source_type: "observation_span",
                source_id: "span-b",
              },
            },
          ],
        },
      );
    });

    getSpy.mockRestore();
    postSpy.mockRestore();
  });

  it("displays item_count in the include-items label and omits count when 0 or absent", () => {
    const { rerender } = render(
      <CreateQueueDrawer
        open
        onClose={vi.fn()}
        editQueue={{ ...DUPLICATE_STANDARD_QUEUE, item_count: 3 }}
      />,
    );

    expect(
      screen.getByRole("checkbox", {
        name: /^include items from original queue \(3\)$/i,
      }),
    ).toBeInTheDocument();

    rerender(
      <CreateQueueDrawer
        open
        onClose={vi.fn()}
        editQueue={{ ...DUPLICATE_STANDARD_QUEUE, item_count: 0 }}
      />,
    );

    expect(
      screen.getByRole("checkbox", {
        name: /^include items from original queue$/i,
      }),
    ).toBeInTheDocument();

    rerender(
      <CreateQueueDrawer
        open
        onClose={vi.fn()}
        editQueue={{ ...DUPLICATE_STANDARD_QUEUE, item_count: undefined }}
      />,
    );

    expect(
      screen.getByRole("checkbox", {
        name: /^include items from original queue$/i,
      }),
    ).toBeInTheDocument();
  });
});
