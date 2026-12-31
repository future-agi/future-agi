import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { annotationQueueEndpoints } from "src/api/annotation-queues/annotation-queues";
import QueueSettingsTab from "../queue-settings-tab";

vi.mock("src/utils/axios", () => ({
  default: { patch: vi.fn(), post: vi.fn() },
}));
// The queue update's success toast must not throw here: a throw skips the
// label requests that follow it in the save.
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../../components/annotator-picker", () => ({ default: () => null }));
vi.mock("../../components/label-picker", () => ({
  default: ({ onChange, selectedIds }) => (
    <button type="button" onClick={() => onChange(["C"])}>
      Replace {selectedIds.join(",")} with C
    </button>
  ),
}));

it.each([false, true])(
  "preserves a label restored after settings opened (edit labels: %s)",
  async (editLabels) => {
    vi.clearAllMocks();
    const queue = {
      id: "queue-1",
      name: "Reviews",
      labels: [{ label_id: "A" }],
    };
    const members = new Set(["A"]);
    axios.patch.mockImplementation(async (_url, data) => {
      if (data.label_ids) {
        members.clear();
        data.label_ids.forEach((id) => members.add(id));
      }
      return {
        data: {
          ...queue,
          labels: [...members].map((id) => ({ label_id: id })),
        },
      };
    });
    axios.post.mockImplementation(async (url, { label_id }) => {
      if (url === annotationQueueEndpoints.addLabel(queue.id)) {
        members.add(label_id);
      } else if (url === annotationQueueEndpoints.removeLabel(queue.id)) {
        members.delete(label_id);
      } else {
        throw new Error(`Unexpected POST: ${url}`);
      }
      return { data: {} };
    });
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <QueueSettingsTab queue={queue} queueId={queue.id} />
      </QueryClientProvider>,
    );
    const picker = await screen.findByRole("button", {
      name: "Replace A with C",
    });
    members.add("B"); // Restored in another tab, after this form took its snapshot.
    if (editLabels) fireEvent.click(picker);
    fireEvent.change(screen.getByLabelText("Description"), {
      target: { value: "Updated description" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => {
      expect(axios.patch).toHaveBeenCalledWith(
        annotationQueueEndpoints.detail(queue.id),
        expect.objectContaining({ description: "Updated description" }),
      );
      expect(
        screen.getByRole("button", { name: "Save Changes" }),
      ).toBeEnabled();
      // Membership requests run after the queue update; wait for them too.
      expect(members).toEqual(new Set(editLabels ? ["B", "C"] : ["A", "B"]));
    });
    expect(axios.patch.mock.lastCall[1]).not.toHaveProperty("label_ids");
    expect(axios.post).toHaveBeenCalledTimes(editLabels ? 2 : 0);
  },
);

it("activates a pairwise queue, which has no labels to choose", async () => {
  vi.clearAllMocks();
  const queue = {
    id: "queue-1",
    name: "Compare",
    mode: "pairwise",
    status: "draft",
    labels: [],
  };
  axios.patch.mockResolvedValue({ data: queue });
  axios.post.mockResolvedValue({ data: { result: queue } });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <QueueSettingsTab queue={queue} queueId={queue.id} />
    </QueryClientProvider>,
  );
  expect(screen.queryByRole("button", { name: /with C/ })).toBeNull();
  expect(screen.queryByText("Labels")).toBeNull();

  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Status" }));
  const active = await screen.findByRole("option", { name: /Active/ });
  expect(active).not.toHaveAttribute("aria-disabled", "true");
  fireEvent.click(active);
  fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

  await waitFor(() =>
    expect(axios.post).toHaveBeenCalledWith(
      annotationQueueEndpoints.updateStatus(queue.id),
      { status: "active" },
    ),
  );
});
