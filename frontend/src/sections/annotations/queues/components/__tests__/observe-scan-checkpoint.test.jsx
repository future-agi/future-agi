import { beforeEach, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import AddToQueueDialog from "../add-to-queue-dialog";
import { useAddQueueItems } from "src/api/annotation-queues/annotation-queues";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/annotations/queues/create-queue-drawer", () => ({
  default: () => null,
}));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueuesList: () => ({
    data: { results: [{ id: "q", name: "Review", status: "active", viewer_role: "manager" }] },
  }),
  useAddQueueItems: vi.fn(),
}));

beforeEach(() => vi.clearAllMocks());

it.each([0, 2])("explains an incomplete scan with %i additions and keeps the selection", async (added) => {
  const user = userEvent.setup();
  const onSuccess = vi.fn(); // Observe clears its selected rows here.
  useAddQueueItems.mockReturnValue({
    mutate: (_variables, callbacks) => callbacks.onSuccess({
      data: { result: { added, duplicates: 0, has_more: true, limited: false, incompleteScan: true } },
    }),
  });
  render(
    <AddToQueueDialog
      anchorEl={document.body}
      onClose={vi.fn()}
      onSuccess={onSuccess}
      sourceType="trace"
      selectionMode="filter"
      maxItems={5}
      requireConfirmation
    />,
  );

  await user.click(await screen.findByText("Review"));
  await user.click(screen.getByRole("button", { name: "Confirm add" }));

  expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
  const [message, options] = enqueueSnackbar.mock.calls[0];
  expect(message).toMatch(new RegExp(`${added} items added to Review`));
  expect(message).toMatch(/scan/i);
  expect(message).toMatch(/narrow|refine/i);
  expect(message).not.toMatch(/cap|item limit|remaining matches/i);
  expect(options.variant).toBe("warning");
  expect(onSuccess).not.toHaveBeenCalled();
});
