/* eslint-disable react/prop-types */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { cleanup, render, screen } from "src/utils/test-utils";
import AddToQueueDialog from "../add-to-queue-dialog";
import {
  useAddQueueItems,
  useAnnotationQueuesList,
} from "src/api/annotation-queues/annotation-queues";

const createDrawerProps = vi.hoisted(() => ({ current: null }));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/sections/annotations/queues/create-queue-drawer", () => ({
  default: (props) => {
    createDrawerProps.current = props;
    return props.open ? (
      <button
        type="button"
        onClick={() =>
          props.onCreated?.({ id: "q-new", name: "Created Queue" })
        }
      >
        Complete inline create
      </button>
    ) : null;
  },
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueuesList: vi.fn(),
  useAddQueueItems: vi.fn(),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const addItems = vi.fn();

const EXP_METADATA = {
  example_id: "22222222-2222-4222-8222-222222222222",
  run_id: "run-b",
  experiment_id: "exp-b",
  input: { prompt: "Repeat GREEN" },
  output: "GREEN",
  scores: { exact_match: { value: 1, status: "passed" } },
};

function renderDialog(extraProps = {}) {
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  render(
    <AddToQueueDialog
      anchorEl={anchor}
      onClose={vi.fn()}
      sourceType="dataset_row"
      sourceIds={["11111111-1111-4111-8111-111111111111"]}
      {...extraProps}
    />,
  );
}

describe("AddToQueueDialog itemMetadata forwarding", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    createDrawerProps.current = null;
    useAddQueueItems.mockReturnValue({ mutate: addItems, isPending: false });
    useAnnotationQueuesList.mockReturnValue({
      data: {
        results: [
          {
            id: "q-1",
            name: "Review queue",
            status: "active",
            viewer_role: "manager",
            viewer_roles: ["manager"],
          },
        ],
      },
      isLoading: false,
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("includes metadata on each item when adding to an existing queue", async () => {
    renderDialog({ itemMetadata: EXP_METADATA });

    await userEvent.click(screen.getByText("Review queue"));

    expect(addItems).toHaveBeenCalledTimes(1);
    expect(addItems.mock.calls[0][0]).toEqual({
      queueId: "q-1",
      items: [
        {
          source_type: "dataset_row",
          source_id: "11111111-1111-4111-8111-111111111111",
          metadata: EXP_METADATA,
        },
      ],
    });
  });

  it("includes metadata on each item when creating a queue inline", async () => {
    renderDialog({ itemMetadata: EXP_METADATA });

    await userEvent.click(screen.getByText(/create new queue/i));
    await userEvent.click(screen.getByText("Complete inline create"));

    expect(addItems).toHaveBeenCalledTimes(1);
    expect(addItems.mock.calls[0][0]).toEqual({
      queueId: "q-new",
      items: [
        {
          source_type: "dataset_row",
          source_id: "11111111-1111-4111-8111-111111111111",
          metadata: EXP_METADATA,
        },
      ],
    });
  });

  it("omits metadata when itemMetadata is not provided", async () => {
    renderDialog();

    await userEvent.click(screen.getByText("Review queue"));

    expect(addItems).toHaveBeenCalledTimes(1);
    expect(addItems.mock.calls[0][0]).toEqual({
      queueId: "q-1",
      items: [
        {
          source_type: "dataset_row",
          source_id: "11111111-1111-4111-8111-111111111111",
        },
      ],
    });
  });
});
