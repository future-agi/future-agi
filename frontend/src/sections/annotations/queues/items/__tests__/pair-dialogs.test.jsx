import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import AddPairDialog from "../add-pair-dialog";
import ConfirmPairDialog from "../confirm-pair-dialog";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

const ADD_PAIRS = "/model-hub/annotation-queues/queue-1/items/add-pairs/";
// The answer of the add-pairs action (QueueAddPairsResponseSerializer).
const answer = ({ added, duplicates }) => ({
  data: {
    status: true,
    result: { added, duplicates, queue_status: "active", items: [] },
  },
});

const mount = (dialog) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      {dialog}
    </QueryClientProvider>,
  );

beforeEach(() => vi.clearAllMocks());

describe("Add pair by ID", () => {
  const fill = async (user, a, b) => {
    await user.type(screen.getByLabelText(/Source A ID/), a);
    await user.type(screen.getByLabelText(/Source B ID/), b);
  };

  it("sends the two sources in the order they were entered", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    axios.post.mockResolvedValue(answer({ added: 1, duplicates: 0 }));
    mount(
      <AddPairDialog
        queueId="queue-1"
        queue={{ id: "queue-1", mode: "pairwise" }}
        onClose={onClose}
      />,
    );

    await fill(user, " row-a ", "row-b");
    await user.click(screen.getByRole("button", { name: "Add pair" }));

    expect(axios.post).toHaveBeenCalledWith(ADD_PAIRS, {
      pairs: [
        {
          source_a: { source_type: "dataset_row", source_id: "row-a" },
          source_b: { source_type: "dataset_row", source_id: "row-b" },
        },
      ],
    });
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
  });

  it("pins traces to the project of the queue", async () => {
    const user = userEvent.setup();
    axios.post.mockResolvedValue(answer({ added: 1, duplicates: 0 }));
    mount(
      <AddPairDialog
        queueId="queue-1"
        queue={{ id: "queue-1", mode: "pairwise", project: "project-1" }}
        onClose={vi.fn()}
      />,
    );

    await fill(user, "trace-a", "trace-b");
    await user.click(screen.getByRole("button", { name: "Add pair" }));

    expect(axios.post.mock.calls[0][1].pairs[0].source_b).toEqual({
      source_type: "trace",
      source_id: "trace-b",
      project_id: "project-1",
    });
  });

  it("does not take the same source twice", async () => {
    const user = userEvent.setup();
    mount(<AddPairDialog queueId="queue-1" onClose={vi.fn()} />);

    await fill(user, "row-a", "row-a");

    expect(
      screen.getByText("Choose a different source for B."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add pair" })).toBeDisabled();
  });

  it("stays open and says that the pair is already there", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    axios.post.mockResolvedValue(answer({ added: 0, duplicates: 1 }));
    mount(<AddPairDialog queueId="queue-1" onClose={onClose} />);

    await fill(user, "row-a", "row-b");
    await user.click(screen.getByRole("button", { name: "Add pair" }));

    expect(
      await screen.findByText("This pair is already in the queue."),
    ).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("shows the reason of a refusal and keeps the ids", async () => {
    const user = userEvent.setup();
    axios.post.mockRejectedValue({
      statusCode: 400,
      result: "Source B is missing or not accessible.",
    });
    mount(<AddPairDialog queueId="queue-1" onClose={vi.fn()} />);

    await fill(user, "row-a", "row-b");
    await user.click(screen.getByRole("button", { name: "Add pair" }));

    expect(
      await screen.findByText("Source B is missing or not accessible."),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/Source A ID/)).toHaveValue("row-a");
  });
});

describe("Add pair from a selection", () => {
  const sources = [
    { source_type: "dataset_row", source_id: "row-first" },
    { source_type: "dataset_row", source_id: "row-second" },
  ];

  it("adds the sources as shown, also after a swap", async () => {
    const user = userEvent.setup();
    const onAdded = vi.fn();
    axios.post.mockResolvedValue(answer({ added: 1, duplicates: 0 }));
    mount(
      <ConfirmPairDialog
        queueId="queue-1"
        queueName="Compare answers"
        sources={sources}
        onAdded={onAdded}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByTestId("pair-source-A")).toHaveAttribute(
      "title",
      "row-first",
    );

    await user.click(screen.getByRole("button", { name: "Swap A and B" }));
    expect(screen.getByTestId("pair-source-A")).toHaveAttribute(
      "title",
      "row-second",
    );
    await user.click(screen.getByRole("button", { name: "Add pair" }));

    expect(axios.post).toHaveBeenCalledWith(ADD_PAIRS, {
      pairs: [{ source_a: sources[1], source_b: sources[0] }],
    });
    await waitFor(() => expect(onAdded).toHaveBeenCalledOnce());
  });
});
