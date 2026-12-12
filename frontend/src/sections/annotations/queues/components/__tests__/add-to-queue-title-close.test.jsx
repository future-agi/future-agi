import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import AddToQueueDialog from "../add-to-queue-dialog";
import {
  useAddQueueItems,
  useAnnotationQueuesList,
} from "src/api/annotation-queues/annotation-queues";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/sections/annotations/queues/create-queue-drawer", () => ({
  default: () => null,
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueuesList: vi.fn(),
  useAddQueueItems: vi.fn(),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const addItems = vi.fn();

function renderPopover(onClose = vi.fn()) {
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  render(
    <AddToQueueDialog
      anchorEl={anchor}
      onClose={onClose}
      sourceType="dataset_row"
      sourceIds={["row-1"]}
    />,
  );
  return onClose;
}

describe("Add to queue popover: title and close", () => {
  beforeEach(() => {
    vi.clearAllMocks();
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

  it("is named by its 'Annotation Queues' heading", () => {
    renderPopover();
    const popover = screen.getByRole("dialog", { name: "Annotation Queues" });
    expect(
      within(popover).getByRole("heading", { name: "Annotation Queues" }),
    ).toBeInTheDocument();
  });

  it("has a visible Close button inside it that closes the popover", async () => {
    const onClose = renderPopover();
    const popover = screen.getByRole("dialog", { name: "Annotation Queues" });
    const close = within(popover).getByRole("button", { name: /close/i });
    await userEvent.click(close);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(addItems).not.toHaveBeenCalled();
  });

  it("Enter on Close closes without adding to the highlighted queue", async () => {
    const onClose = renderPopover();
    const popover = screen.getByRole("dialog", { name: "Annotation Queues" });
    // Search still takes focus when the popover opens.
    await waitFor(() =>
      expect(
        within(popover).getByPlaceholderText("Search queues..."),
      ).toHaveFocus(),
    );
    within(popover).getByRole("button", { name: /close/i }).focus();
    await userEvent.keyboard("{Enter}");
    expect(onClose).toHaveBeenCalled();
    expect(addItems).not.toHaveBeenCalled();
  });
});
