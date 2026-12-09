import { beforeEach, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import AddToQueueDialog from "../add-to-queue-dialog";

const mocks = vi.hoisted(() => ({ mutate: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/annotations/queues/create-queue-drawer", () => ({
  default: () => null,
}));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueuesList: () => ({
    data: {
      results: [
        {
          id: "q",
          name: "Review failures",
          status: "active",
          viewer_role: "manager",
        },
      ],
    },
  }),
  useAddQueueItems: () => ({ mutate: mocks.mutate, isPending: false }),
}));
beforeEach(() => vi.clearAllMocks());
function setup(props = {}) {
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  render(
    <AddToQueueDialog
      anchorEl={anchor}
      onClose={vi.fn()}
      sourceType="trace"
      sourceIds={["a", "b"]}
      requireConfirmation
      maxItems={1000}
      {...props}
    />,
  );
  return userEvent.setup();
}
it("destination click only opens a count-bearing confirmation; cancel writes nothing", async () => {
  const user = setup();
  await user.click(await screen.findByText("Review failures"));
  expect(mocks.mutate).not.toHaveBeenCalled();
  expect(
    screen.getByText(/Add 2 items to Review failures/),
  ).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(mocks.mutate).not.toHaveBeenCalled();
});
it("confirm sends the current filter and exclusions with the Observe cap", async () => {
  const filter = [
    {
      column_id: "status",
      filter_config: {
        filter_type: "text",
        filter_op: "equals",
        filter_value: "ERROR",
      },
    },
  ];
  const user = setup({
    selectionMode: "filter",
    sourceIds: ["excluded"],
    filter,
    projectId: "project",
    selectedCount: 1500,
  });
  await user.click(await screen.findByText("Review failures"));
  expect(mocks.mutate).not.toHaveBeenCalled();
  expect(screen.getByText(/up to 1,000/i)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Confirm add" }));
  expect(mocks.mutate).toHaveBeenCalledWith(
    expect.objectContaining({
      maxItems: 1000,
      selection: expect.objectContaining({
        filter,
        exclude_ids: ["excluded"],
        project_id: "project",
      }),
    }),
    expect.any(Object),
  );
});
